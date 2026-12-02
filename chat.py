"""سليمان's conversation brain for free-text messages (anything that isn't a button).

Two engines, same personality:
  - Claude with tools (when a Claude key is set): understands anything, answers from the bot's real data
    through tools (balance, trades, stock analysis, best pick, settings, auto trading, buy-for-me).
  - Built-in understanding (always available): normalises Saudi dialect / spelling / repeated letters /
    emoji, detects the intent and the stock (Arabic names, tickers, typos), remembers the last stock.
Numbers always come from the bot's own data, never made up.
"""
import difflib
import json
import re
import time
from collections import deque

# ---------- text normalisation ----------

_DIAC = re.compile(r"[ؐ-ًؚ-ٰٟۖ-ۭـ]")
_KEEP = re.compile(r"[^0-9a-zء-ي%.\s]")
_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩٪", "0123456789%")


def normalize(text):
    t = (text or "").translate(_AR_DIGITS).lower()
    t = _DIAC.sub("", t)
    for a, b in (("أ", "ا"), ("إ", "ا"), ("آ", "ا"), ("ٱ", "ا"), ("ة", "ه"), ("ى", "ي"), ("ؤ", "و"), ("ئ", "ي")):
        t = t.replace(a, b)
    t = _KEEP.sub(" ", t)
    t = re.sub(r"([^\d])\1{2,}", r"\1", t)  # تسلااااا -> تسلا (letters only: 2000 stays 2000)
    t = re.sub(r"([اوي])\1+", r"\1", t)      # هلاا -> هلا
    return re.sub(r"\s+", " ", t).strip()


# ---------- stocks: Arabic names, tickers, typos ----------

NAMES = {
    "تسلا": "TSLA", "تيسلا": "TSLA", "تسله": "TSLA", "ابل": "AAPL", "ابول": "AAPL", "ايفون": "AAPL",
    "انفيديا": "NVDA", "نفيديا": "NVDA", "انفيديه": "NVDA", "مايكروسوفت": "MSFT", "مايكرسوفت": "MSFT",
    "امازون": "AMZN", "قوقل": "GOOGL", "جوجل": "GOOGL", "غوغل": "GOOGL", "ميتا": "META", "فيسبوك": "META",
    "نتفلكس": "NFLX", "نتفليكس": "NFLX", "انتل": "INTC", "بالانتير": "PLTR", "اوبر": "UBER",
    "كوكاكولا": "KO", "كوكا": "KO", "ستاربكس": "SBUX", "ديزني": "DIS", "نايكي": "NKE", "بوينغ": "BA",
    "بوينج": "BA", "فيزا": "V", "ماستركارد": "MA", "وولمارت": "WMT", "كوستكو": "COST", "اوراكل": "ORCL",
    "برودكوم": "AVGO", "ادوبي": "ADBE", "كوالكوم": "QCOM", "شوبيفاي": "SHOP", "بايبال": "PYPL",
    "سيسكو": "CSCO", "ماكدونالدز": "MCD", "بيبسي": "PEP", "فايزر": "PFE", "اكسون": "XOM", "شيفرون": "CVX",
    "ميكرون": "MU", "ايه ام دي": "AMD", "امد": "AMD",
}
SAUDI = {"ارامكو": "2222", "الراجحي": "1120", "سابك": "2010", "stc": "7010", "اس تي سي": "7010"}


def find_symbol(norm, market):
    for name, sym in sorted(NAMES.items(), key=lambda kv: -len(kv[0])):
        if name in norm:
            return sym
    words = norm.split()
    for w in words:
        if w.upper() in market and len(w) >= 2 and w not in ("v", "ma", "t", "ko", "ba", "ge", "mu"):
            return w.upper()
    for w in words:  # typos: تسلل، انفدياا ...
        if len(w) >= 4:
            m = difflib.get_close_matches(w, list(NAMES), n=1, cutoff=0.8)
            if m:
                return NAMES[m[0]]
    return None


def find_saudi(norm):
    return next((n for n in SAUDI if n in norm), None)


# ---------- intents ----------

INTENTS = [
    ("stop_auto", ["وقف التداول", "وقف الاوتو", "وقف التلقايي", "اوقف التداول", "لا تتداول", "وقف تداول",
                   "وقف الشرا", "بس لا تدخل", "اوقف الاوتو"]),
    ("start_auto", ["شغل التداول", "شغل الاوتو", "تداول عني", "تداول بدالي", "شغل التلقايي"]),
    ("whales", ["حوت", "حيتان", "الحيتان", "حوته", "وحوش", "سيوله ضخمه", "اموال ذكيه",
                "فيه حوت", "في حوت", "دخل حوت", "وين الحيتان"]),
    ("scalp", ["مضاربه", "مضارب", "سكالب", "سكالبينق", "مضاربات", "مضاربه سريعه", "ضارب لي"]),
    ("buy_for_me", ["ادخل لي", "دخلني", "اشتر لي", "اشتري لي", "ادخل فيه", "خش فيه", "اشتريه", "اشتريها",
                    "ادخلها", "ادخله", "ادخل عني", "خشني"]),
    ("how_many", ["كم اشتري", "كم ادخل", "كم سهم", "بكم ادخل", "كم احط", "كم ادفع"]),
    ("loss", ["طفرت", "خسرت", "خسران", "انضربت", "احترقت", "ضايق", "زعلان", "محبط", "راحت فلوسي",
              "خساره", "نازل علي", "انصدمت", "تحطمت", "افلست"]),
    ("fear", ["اخاف", "خايف", "متردد", "خوف", "قلقان", "مو مطمن", "مرعوب", "متوتر"]),
    ("win", ["ربحت", "كسبت", "ربحان", "فرحان", "ابشرك"]),
    ("best", ["سهم حلو", "فرصه", "وش اشتري", "وش ادخل", "سهم زين", "سهم قوي", "وش تنصح", "سهم كويس",
              "اقترح", "وش الافضل", "افضل سهم"]),
    ("balance", ["رصيدي", "كم عندي", "فلوسي", "محفظتي", "كم معي", "حسابي كم"]),
    ("trades", ["صفقاتي", "وش صفقاتي", "الصفقات", "صفقه مفتوحه"]),
    ("opinion", ["وش رايك", "رايك", "تنصحني", "يستاهل", "ينفع", "وش وضع", "كيف وضع", "وشلون", "اخباره",
                 "وش تشوف", "حلو؟", "زين؟"]),
    ("buy_or_wait", ["اشتري الحين ولا", "ادخل الحين ولا", "ولا انتظر", "انتظر ولا", "اشتري ولا انتظر",
                     "ادخل ولا انتظر", "الحين ولا بعدين"]),
    ("news", ["اخبار", "خبر", "ليش نزل", "ليش طلع", "ليش طاح", "وش صاير", "وش السالفه", "ليه نزل", "ليه طلع"]),
    ("forecast", ["توقع", "تتوقع", "بكره كيف", "وش بيصير", "بيطلع ولا", "بينزل ولا"]),
    ("how_are_you", ["كيف حالك", "كيفك", "شلونك", "وش اخبارك", "علومك", "كيف الحال", "شخبارك"]),
    ("what_do", ["وش تسوي", "وش قاعد تسوي", "وش تقدر تسوي", "وش شغلك"]),
    ("bored", ["ملل", "طفشان", "زهقان", "طفش", "مليت"]),
    ("thanks", ["شكرا", "تسلم", "يعطيك العافيه", "مشكور", "ثنكس", "الله يعطيك"]),
    ("greeting", ["هلا", "مرحبا", "السلام", "هاي", "اهلين", "صباح", "مساء", "يا هلا", "حي"]),
]
# Intents that change something must be written explicitly (no typo guessing).
ACTION_INTENTS = {"stop_auto", "start_auto", "buy_for_me", "how_many", "best", "balance", "trades"}
_PCT = re.compile(r"(\d+(?:\.\d+)?)\s*%?")
SETTING_WORDS = [  # (words, setting) - first match wins; only explicit words, so «10 اسهم اليوم» isn't a setting
    (["وقف يومي", "الوقف اليومي", "خساره يوميه", "يومي"], "day_stop_pct"),
    (["وقف اسبوعي", "الوقف الاسبوعي", "اسبوعي"], "week_stop_pct"),
    (["ثقه", "الثقه", "نسبه النجاح"], "conf_min"),
    (["هدف ثاني", "الهدف الثاني", "هدف 2"], "t2_pct"),
    (["هدف اول", "الهدف الاول", "هدف 1"], "tp_pct"),
    (["نسبتي", "اخاطر", "مخاطره", "مخاطرتي", "نسبه الدخول", "ادخل بنسبه"], "trade_pct"),
]


def detect(norm):
    found = []
    for name, keys in INTENTS:
        if any(k in norm for k in keys):
            found.append(name)
    words = norm.split()
    for name, keys in INTENTS:  # typos in single words: طفرتت، خسرانن (feelings and chat only, never actions)
        if name in found or name in ACTION_INTENTS:
            continue
        singles = [k for k in keys if " " not in k and len(k) >= 4]
        if any(difflib.get_close_matches(w, singles, n=1, cutoff=0.85) for w in words if len(w) >= 4):
            found.append(name)
    return found


def detect_setting(norm):
    """("trade_pct", 2.0) for «خلي نسبتي 2% بس». Needs an explicit setting word, or a % with «خلي/ابغى/حط»."""
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", norm) or _PCT.search(norm)
    if not m:
        return None
    value = float(m.group(1))
    for words, setting in SETTING_WORDS:
        if any(w in norm for w in words):
            return setting, value
    if "%" in norm and any(w in norm for w in ("خلي", "ابغى", "ابي", "حط", "غير", "خله")):
        return "trade_pct", value
    return None


# ---------- memory (per user, last stock + short history) ----------

_memory = {}


def memory(uid):
    return _memory.setdefault(uid, {"symbol": None, "history": deque(maxlen=12), "ts": time.time(),
                                    "topic": None, "topic_ts": 0, "plan_amount": None, "calc": None})


def set_topic(uid, topic, **extra):
    m = memory(uid)
    m["topic"], m["topic_ts"] = topic, time.time()
    m.update(extra)


def topic_of(uid, within=1800):
    m = memory(uid)
    return m["topic"] if m["topic"] and time.time() - m["topic_ts"] < within else None


# Words that only make sense as a follow-up on the last topic (more / less / how much then).
FOLLOW_UP = ("تزيد", "ازيد", "زياده", "اكثر", "اكبر", "ارفع", "ضاعف", "كم بيصير", "كم يصير", "زود", "ازود",
             "اقل", "انقص", "انزل", "حطيت", "المبلغ", "المبالغ", "انقص")


def is_follow_up(norm):
    return any(w in norm for w in FOLLOW_UP)


# ---------- Claude with tools ----------

SYSTEM = (
    "أنت سليمان، صديق المستخدم ومساعده في بوت تداول على تيليجرام. تكلم باللهجة السعودية البسيطة، "
    "ردود قصيرة وواضحة (سطرين لستة أسطر)، بدون مصطلحات صعبة، وبدون Markdown. نادِ المستخدم باسمه.\n"
    "افهم القصد مو الكلمة: العامية، الغلط الإملائي، الحروف المكررة، الإيموجي، نص الجملة. "
    "استخدم سياق المحادثة: لو قال «وكم أشتري؟» بعد ما تكلمتوا عن سهم، يقصد نفس السهم.\n"
    "أي رقم عن التداول (رصيد، صفقات، أسعار، نسب، فرص) لازم يجي من الأدوات فقط، ولا تألف رقم أبداً. "
    "المبالغ اكتبها بالريال أول (الأدوات ترجعها جاهزة).\n"
    "لو خسران: واسيه وطمنه وقل له خطوة بسيطة. لو ربحان: حمسه. لو خايف: طمنه واشرح المخاطرة ببساطة. "
    "لو سوالف عامة (كيف حالك، ملل): رد كصديق، لا ترجعه للقائمة غصب.\n"
    "لا تشتري ولا توقف ولا تغير إعداد إلا إذا طلب المستخدم هذا صراحة. "
    "لا تقول إنك ذكاء اصطناعي أو روبوت؛ أنت سليمان. ولو سألك بجد هل أنت إنسان، لا تدّعي إنك إنسان: "
    "قل إنك سليمان مساعده في البوت. لو ما فهمت، اسأله سؤال توضيح قصير."
)

TOOLS = [
    {"name": "get_account", "description": "رصيد المستخدم الحقيقي من Alpaca (بالريال والدولار) والوضع Paper/Live.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "get_trades", "description": "صفقات المستخدم المفتوحة وأرباح/خسائر اليوم والأسبوع.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "analyze_stock", "description": "تحليل سهم أمريكي من بيانات Alpaca: السعر، الحكم (اشتري/انتظر/لا تدخل)، "
     "خطة الدخول والهدفين والوقف بالريال، ونسبة النجاح من محاكاة 10,000 مسار.",
     "input_schema": {"type": "object", "properties": {"symbol": {"type": "string", "description": "رمز السهم مثل TSLA"}},
                      "required": ["symbol"], "additionalProperties": False}},
    {"name": "best_pick", "description": "أفضل سهم لليوم مع نسبة النجاح من محاكاة 10,000 وهل تتجاوز ثقة المستخدم.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "get_settings", "description": "نسب المستخدم: الدخول، الوقف اليومي والأسبوعي، الأهداف، الثقة.",
     "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "set_setting", "description": "تغيير نسبة للمستخدم بطلبه الصريح. trade_pct دخول 1-20، day_stop_pct 1-10، "
     "week_stop_pct 5-20، tp_pct الهدف الأول، t2_pct الهدف الثاني، conf_min الثقة 60-90.",
     "input_schema": {"type": "object", "properties": {
         "name": {"type": "string", "enum": ["trade_pct", "day_stop_pct", "week_stop_pct", "tp_pct", "t2_pct", "conf_min"]},
         "value": {"type": "number"}}, "required": ["name", "value"], "additionalProperties": False}},
    {"name": "set_auto_trading", "description": "تشغيل أو إيقاف التداول التلقائي الكامل بطلب المستخدم الصريح.",
     "input_schema": {"type": "object", "properties": {"on": {"type": "boolean"}}, "required": ["on"],
                      "additionalProperties": False}},
    {"name": "buy_for_me", "description": "يدخل للمستخدم في سهم (أو أفضل سهم لو ما حدد) بطلبه الصريح، "
     "ويبيع تلقائياً على الأهداف والوقف. لا تستخدمه إلا إذا طلب الشراء صراحة.",
     "input_schema": {"type": "object", "properties": {"symbol": {"type": "string"}}, "additionalProperties": False}},
]


def claude_reply(ai, uid, name, text, run_tool, mem):
    """Manual tool loop. Returns the final text, or None if Claude is unavailable/failed."""
    if not ai.enabled():
        return None
    import anthropic
    history = list(mem["history"])
    messages = history + [{"role": "user", "content": f"{text}"}]
    system = SYSTEM + f"\nاسم المستخدم: {name}." + (f" آخر سهم تكلمتوا عنه: {mem['symbol']}." if mem["symbol"] else "")
    try:
        for _ in range(6):
            resp = ai._get_client().beta.messages.create(
                model=ai.MODEL, max_tokens=4000, system=system, tools=TOOLS, messages=messages,
                betas=["server-side-fallback-2026-07-01"], fallbacks="default",
                output_config={"effort": "low"},
            )
            if resp.stop_reason == "refusal":
                return None
            if resp.stop_reason == "pause_turn":
                messages.append({"role": "assistant", "content": resp.content})
                continue
            uses = [b for b in resp.content if b.type == "tool_use"]
            if not uses:
                out = "".join(b.text for b in resp.content if b.type == "text").strip()
                if out:
                    mem["history"].append({"role": "user", "content": text})
                    mem["history"].append({"role": "assistant", "content": out})
                return out or None
            messages.append({"role": "assistant", "content": resp.content})
            results = []
            for u in uses:
                try:
                    res = run_tool(u.name, dict(u.input or {}))
                except Exception as e:
                    res = {"error": str(e)[:200]}
                if u.name in ("analyze_stock", "buy_for_me") and (u.input or {}).get("symbol"):
                    mem["symbol"] = str(u.input["symbol"]).upper()
                results.append({"type": "tool_result", "tool_use_id": u.id,
                                "content": json.dumps(res, ensure_ascii=False, default=str)})
            messages.append({"role": "user", "content": results})
        return None
    except (anthropic.APIError, anthropic.APIConnectionError) as e:
        print(f"chat: claude error for user {uid}: {type(e).__name__}")
        return None
