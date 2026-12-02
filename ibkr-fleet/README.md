# أسطول بوابات IBKR — بوابة لكل مستخدم على سيرفرك

كل مستخدم له **بوابة IBKR خاصة فيه** على سيرفر LightNode حقك. المستخدم يفتح رابطه،
يسجّل دخوله في IBKR **بنفسه**، وحسابه يتربط بالبوت تلقائياً. **ما نخزّن باسوورد أحد.**

```
المستخدم (تليجرام) ──"اربط IBKR"──> البوت ──> مدير الأسطول (سيرفرك) ──> حاوية بوابة خاصة به
        │                                                                      │
        └── يفتح https://<token>.gw.<دومينك> ويسجّل دخول IBKR بنفسه ───────────┘
```

- **الواجهة (البوت):** على Render كالعادة (BOT_TOKEN فقط).
- **الأسطول:** كله على سيرفرك (LightNode، Riyadh 1). Render ما يدخل فيه.
- **الفلوس:** تبقى في حساب كل مستخدم في IBKR. البوت يتداول من حسابه هو فقط.

> ⚠️ **قبل ما تبدأ:** هذا إصدار أول (scaffolding). سلوك بوابة IBKR خلف reverse proxy
> ومسارات تسجيل الدخول **لازم تُختبر على السيرفر بحساب حقيقي**. أنا ما أقدر أختبرها لأن
> مواقع IBKR محجوبة عن بيئتي. راجع قسم «اختبار» تحت. تأكد أيضاً من شروط IBKR بخصوص
> تشغيل البوابات، وأمّن سيرفرك (يمسك جلسات حيّة).

---

## المتطلبات

1. **سيرفرك** (عندك: LightNode، Riyadh 1، Running) مع Ubuntu/Debian.
2. **دومين** تتحكم فيه، وسجل DNS:
   - `*.gw.example.com  A  <IP سيرفرك>`
   - `gw.example.com    A  <IP سيرفرك>`
   (بدّل `example.com` بدومينك، و`gw` بأي اسم تبيه.)
3. منافذ 80 و443 مفتوحة في جدار الحماية.

---

## 1) ثبّت Docker و Caddy

```bash
# Docker
curl -fsSL https://get.docker.com | sh

# Caddy (منفذ الحزمة الرسمي)
sudo apt install -y debian-keyring debian-archive-keyring apt-transport-https curl
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | sudo tee /etc/apt/sources.list.d/caddy-stable.list
sudo apt update && sudo apt install -y caddy
```

## 2) نزّل ملفات الأسطول على السيرفر

```bash
sudo mkdir -p /opt/ibkr-fleet && cd /opt/ibkr-fleet
# انسخ محتوى مجلد ibkr-fleet/ من المستودع إلى هنا (git clone أو scp)
#   gw_manager.py  Dockerfile.gateway  start-gateway.sh  requirements.txt
#   Caddyfile  gw-manager.service
```

## 3) ابنِ صورة البوابة (مرة وحدة)

```bash
cd /opt/ibkr-fleet
sudo docker build -f Dockerfile.gateway -t ibkr-gw:latest .
```
> لو فشل التحميل: تأكد من رابط CPAPI من موقع IBKR، وأعد البناء:
> `sudo docker build -f Dockerfile.gateway --build-arg CPAPI_URL='<الرابط الصحيح>' -t ibkr-gw:latest .`

## 4) جهّز Caddy

```bash
sudo mkdir -p /etc/caddy/sites
sudo cp Caddyfile /etc/caddy/Caddyfile
sudo sed -i 's/you@example.com/بريدك@example.com/' /etc/caddy/Caddyfile
sudo systemctl enable --now caddy
```

## 5) شغّل مدير الأسطول

```bash
cd /opt/ibkr-fleet
python3 -m venv venv && ./venv/bin/pip install -r requirements.txt

# ولّد مفتاح سري قوي (يربط البوت بالمدير):
openssl rand -hex 32            # انسخ الناتج -> GW_MANAGER_KEY

sudo cp gw-manager.service /etc/systemd/system/gw-manager.service
sudo nano /etc/systemd/system/gw-manager.service   # عدّل GW_MANAGER_KEY و GW_DOMAIN
sudo mkdir -p /var/lib/ibkr-fleet

# المدير يحتاج يشغّل docker و caddy reload: خليه يشتغل كـ root (أبسط) أو اضبط الصلاحيات.
sudo systemctl daemon-reload && sudo systemctl enable --now gw-manager
curl -s http://127.0.0.1:9000/healthz    # لازم يرجع ok
```

## 6) اربط البوت بالمدير

البوت (على Render) يحتاج متغيّرين فقط عشان يكلّم سيرفرك:

- `GW_MANAGER_URL` = رابط المدير كما يوصله البوت. المدير يستمع على `127.0.0.1:9000`
  فقط (آمن). عشان البوت (خارج السيرفر) يوصله، افتح له نفقاً آمناً بدل ما تعرّضه للنت:
  - **الأبسط:** شغّل نسخة البوت نفسها على سيرفرك (بدل Render)، ويصير `GW_MANAGER_URL=http://127.0.0.1:9000`.
  - **أو** نفق SSH / WireGuard بين Render والسيرفر (لا تفتح 9000 للعالم).
- `GW_MANAGER_KEY` = نفس المفتاح اللي حطّيته في الخدمة.

> **توصية:** بما إن الأسطول كله على سيرفرك، الأنظف تشغّل البوت نفسه على السيرفر، ويصير كل
> شي محلي وآمن (`127.0.0.1`)، وما تفتح أي منفذ للنت غير 80/443 حق Caddy.

لو الاثنين (`GW_MANAGER_URL`, `GW_MANAGER_KEY`) مو موجودين، البوت يرجع للطريقة اليدوية
(لصق الرابط) تلقائياً — ما ينكسر شي.

---

## كيف تصير التجربة للمستخدم

1. المستخدم يفتح البوت، يختار IBKR، يضغط **🔗 اربط IBKR**.
2. البوت يطلب من المدير يجهّز بوابته → يطلع رابط خاص فيه `https://xxxx.gw.<دومينك>`.
3. يفتح الرابط، يسجّل دخول IBKR **بنفسه** (باسوورده ما يوصل البوت)، يوافق 2FA من جواله.
4. يرجع للبوت، يضغط **🔄 تحقّق من الجلسة** → 🟢 ويبدأ يتداول من حسابه هو.
5. أي وقت يضغط **❌ إلغاء الربط** → المدير يوقف حاويته ويحذف بياناته.

> IBKR يفرض إعادة تسجيل دخول كل ~24 ساعة؛ المستخدم يفتح رابطه ويسجّل من جديد.

---

## اختبار (مهم — سوِّه بحساب Paper أول)

على السيرفر، جرّب يدوياً قبل ما تعتمد عليه:

```bash
KEY=<GW_MANAGER_KEY>
# جهّز مستخدم تجريبي:
curl -s -X POST http://127.0.0.1:9000/provision -H "X-Manager-Key: $KEY" \
     -H 'Content-Type: application/json' -d '{"uid":"123456"}'
# -> يرجع {"url":"https://xxxx.gw.<دومين>","secret":"..."}
```
1. افتح الـ `url` في المتصفح → لازم تطلع صفحة دخول IBKR. سجّل دخول حساب **Paper**.
   (مسارات الدخول مفتوحة عشان المتصفح يكمّل تسجيل الدخول و 2FA بدون عوائق.)
2. تأكد إن **أوامر التداول** محمية فقط: `curl -k <url>/v1/api/iserver/account/X/orders`
   بدون الهيدر = **403**، ومع `-H "X-Gateway-Secret: <secret>"` = يمر للبوابة.
   (بقية المسارات مثل auth/status مفتوحة بقصد — الحماية على التداول فقط.)
3. لو صفحة الدخول ما اشتغلت خلف البروكسي (IBKR أحياناً يعاند reverse proxy):
   راجع ملاحظات IBKR عن reverse proxy، أو جرّب توجيه نطاق فرعي مباشرة للبورت.

**أبلغني بنتيجة الاختبار** وأنا أضبط أي شي ما مشى (خصوصاً مسارات الدخول والحماية).

---

## أمان (لأن السيرفر يمسك جلسات حيّة)

- لا تفتح منفذ المدير (9000) ولا منافذ البوابات (7001+) للنت — كلها `127.0.0.1`. Caddy بس هو الواجهة.
- خلّ `GW_MANAGER_KEY` طويل وعشوائي وسري.
- حدّث السيرفر، فعّل جدار حماية (ufw: اسمح 22/80/443 فقط)، وخذ نسخ احتياطية لـ `state.json`.
- اختراق السيرفر = وصول لجلسات كل المستخدمين الحيّة. عاملـه كخدمة حسّاسة.
