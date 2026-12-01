# ربط IBKR عبر OAuth — دليل التقديم والتشغيل

> ⚠️ هذي أرقام وخطوات **من المعرفة العامة**، لأن مواقع IBKR محجوبة عن بيئة التطوير وما قدرت أتحقق
> منها مباشرة. **تأكد من كل تفصيل من وثائق IBKR الرسمية الحالية** قبل التقديم:
> https://www.interactivebrokers.com/campus/ibkr-api-page/web-api-oauth/

## الفكرة (الطريقة الشرعية الوحيدة لبوت متعدد المستخدمين)

- IBKR **ما يعطي OAuth مفتوح** مثل جوجل. لازم **تتقدم لـ IBKR ويعتمدك كمزوّد OAuth**.
- بعد الاعتماد: IBKR يعطيك **consumer key**، وتسجّل عندهم **رابط callback** و**مفتاح توقيع RSA**.
- وقتها كل مستخدم يسجّل دخوله في **موقع IBKR نفسه** ويضغط Allow، و IBKR يرجّع توكن لـ callback.
- **البوت ما يشوف باسوورد ولا رمز 2FA أبداً** — يستلم توكن OAuth بس، ويخزّنه مشفّر AES-256.

## خطوات التقديم لـ IBKR

1. حساب IBKR (أو مؤسسي) فعّال.
2. قدّم طلب **Third-Party / OAuth access** لـ Web API من بوابة IBKR (Client Portal → Settings → API، أو عبر ممثل حسابك المؤسسي).
3. IBKR يطلب عادةً (تأكد من قائمتهم الحالية):
   - **اسم التطبيق ووصفه** وكيف يستخدم الـ API.
   - **رابط الـ callback / redirect**: `https://<نطاق-البوت>/ibkr/callback`
   - **مفتاح RSA العام** (public key) لتوقيع الطلبات — تولّد زوج مفاتيح وترفع العام.
   - **مفتاح Diffie-Hellman العام** (لتوليد live session token).
   - نوع التفويض المطلوب (قراءة/تداول).
4. بعد الاعتماد، IBKR يعطيك **consumer key** (ومعرّفات أخرى حسب نظامهم).

## المفاتيح اللي تحطها في Render (Environment) — مو في الكود أبداً

| المتغير | الوصف |
|---|---|
| `VAULT_KEY` | مفتاح تشفير التوكنات (AES-256). نص طويل عشوائي سري. **إلزامي** لتشغيل خزنة IBKR |
| `IBKR_OAUTH_CONSUMER_KEY` | consumer key اللي يعطيك إياه IBKR بعد الاعتماد |
| `IBKR_OAUTH_CALLBACK` | `https://<نطاق-البوت>/ibkr/callback` (نفس اللي سجّلته عند IBKR) |
| `IBKR_OAUTH_REALM` | عادةً `limited_poa` أو حسب تعليمات IBKR |
| `IBKR_OAUTH_SIGNING_KEY` | مفتاح RSA الخاص (PEM) لتوقيع الطلبات، بصيغة سطر واحد |
| `IBKR_OAUTH_BASE` | رابط IBKR OAuth الأساسي من وثائقهم |
| `IBKR_OAUTH_AUTHORIZE_URL` | صفحة IBKR اللي يسجّل فيها المستخدم ويضغط Allow |
| `IBKR_OAUTH_DH_PRIME` | (إن طلبه IBKR) عدد Diffie-Hellman لاشتقاق live session token |

مرحلتان في البوت:
- `configured()` = `IBKR_OAUTH_CONSUMER_KEY` + `IBKR_OAUTH_CALLBACK` موجودين (يكفي لمعرفة إنك مسجّل).
- `verified()` = فوقها `IBKR_OAUTH_SIGNING_KEY` + `IBKR_OAUTH_BASE` (يكفي لتنفيذ المصافحة الموقّعة).

قبل `verified()`، زر «اربط حساب IBKR» يقول «⏳ قيد التجهيز» وما يعطي رابط ولا يزيّف نجاح.

> ملاحظة اختبار: توقيع OAuth (RSA-SHA256، وبناء نص التوقيع) **مختبَر** بمفاتيح تجريبية في البوت.
> لكن نقاط نهاية IBKR الفعلية (request_token / access_token / live_session_token) **لازم تُختبر مرة
> واحدة مقابل خوادم IBKR بعد ما تجيك المفاتيح المعتمدة** — ما قدرت أختبرها بدون اعتماد حقيقي.

## ملفات التوقيع (تولّدها أنت، وتحتفظ بالخاص سري)

```bash
# زوج RSA للتوقيع (ترفع العام لـ IBKR، وتحط الخاص في IBKR_OAUTH_SIGNING_KEY)
openssl genrsa -out ibkr_signing_private.pem 2048
openssl rsa -in ibkr_signing_private.pem -pubout -out ibkr_signing_public.pem

# معاملات Diffie-Hellman (حسب طلب IBKR)
openssl dhparam -out ibkr_dhparam.pem 2048
```

> لا ترفع المفاتيح الخاصة لـ git. هذا المجلد للتوثيق فقط.

## تسلسل OAuth 1.0a عند IBKR (للمرجع — تأكد منه)

1. **request token**: طلب موقّع بـ RSA-SHA256 → تستلم request token.
2. **authorize**: ترسل المستخدم لصفحة IBKR، يسجّل دخول ويضغط Allow.
3. **access token**: تبادل الـ verifier → access token + secret.
4. **live session token**: تشتقه عبر Diffie-Hellman لتوقيع طلبات التداول.

وحدة `ibkr_oauth.py` في البوت تمسك إدارة هذا التدفق (ربط المستخدم بالـ state،
واستقبال callback، وتخزين التوكن مشفّر). خطوات التوقيع RSA نفسها **لازم تُختبر
مقابل خوادم IBKR بعد ما تجيك المفاتيح المعتمدة** — ما قدرت أختبرها بدون اعتماد حقيقي.

## السوق السعودي (تداول / Tadawul)

- تداول الأسهم السعودية عبر IBKR يحتاج إن **حسابك ومستخدميك عندهم صلاحية تداول في تداول (Saudi Exchange)**،
  وإن بيانات أسعاره متوفّرة في اشتراكك.
- **ما قدرت أتحقق** إن IBKR يفتح Tadawul لكل أنواع الحسابات — تأكد من IBKR.

## تنبيه نظامي

تشغيل خدمة **تتداول بأموال الآخرين وتأخذ اشتراكات** نشاط **منظّم** في السعودية (هيئة السوق المالية)
وفي معظم الدول. اعتماد IBKR بوابة تقنية، والترخيص المحلي بوابة قانونية منفصلة — **مسؤوليتك تتأكد منها**.
