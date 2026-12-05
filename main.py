import os
import re
import sys
import threading
import time
from datetime import datetime, timezone

# Render pipes stdout (not a TTY), so print() is block-buffered and never shows
# up in the logs. Line-buffer it so every print appears immediately.
sys.stdout.reconfigure(line_buffering=True)
sys.stderr.reconfigure(line_buffering=True)

from flask import Flask

import json

import ai
import alpaca_service as alp
import chat
import discipline
import modes
import news
import news_source
import translate
import ibkr_oauth
import ibkr_gateway
import ibkr_fleet
import crypto_vault
import picks
import sim
import smart
import storage
import telegram_bot as tg
import trading
from plan import (GREEN, RED, SAR_RATE, SEP, VERDICT_LABEL, YELLOW, both, fmt_qty, make_plan, plan_text,
                  sar_amount, signed_both, verdict, verdict_text)

app = Flask(__name__)


@app.route('/')
def home():
    return "Bot is alive!"


def run_web():
    app.run(host='0.0.0.0', port=int(os.environ.get("PORT", 10000)))


# NOTE: the web server is started at the very end, after ALL @app.route handlers
# (including /ibkr/callback) are registered, so Flask never locks routing mid-startup.

WATCH_SYMBOL = "AAPL"
ALERT_HIGH = 280.0
ALERT_LOW = 240.0
ALERT_EVERY = 300        # AAPL alerts: every 5 minutes
MANAGE_EVERY = 60        # open trades and pending orders: every minute
SIGNAL_EVERY = 900       # buy/sell signals and AUTO entries: every 15 minutes

backend = storage.init()
print(
    "config: "
    f"BOT_TOKEN set={bool(tg.get_token())}, ANTHROPIC_API_KEY set={ai.enabled()}, "
    f"ENCRYPTION_KEY set={bool((os.environ.get('ENCRYPTION_KEY') or '').strip())}, storage={backend}"
)
if not backend.startswith("postgres"):
    print("config: WARNING no DATABASE_URL - linked accounts are lost when Render restarts the service")


def notify(uid, text, buttons=None):
    try:
        tg.send_message(uid, text, buttons=buttons)
    except Exception as e:
        print(f"notify: user {uid}: {e}")


ADMIN_IDS = {int(x) for x in re.findall(r"\d+", os.environ.get("ADMIN_TELEGRAM_IDS", ""))}
print(f"config: admins configured={len(ADMIN_IDS)}")


def is_admin(uid):
    return int(uid) in ADMIN_IDS


def notify_admins(text):
    for a in ADMIN_IDS:
        notify(a, text)


def confirm(ctx, text):
    """Every change sends its own confirmation message (stays in the chat as a record)."""
    ctx.reply("✅ " + text)


# ---------- main menu (reply keyboard, two buttons per row) ----------

BTN_FULL_AUTO = "🤖 تداول تلقائي كامل"
BTN_TODAY = "🏆 أفضل سهم اليوم"
BTN_DIP = "📉 سهم نازل اشتري الحين"
BTN_AI = "🤖 تحليل AI"
BTN_BEST = "🎯 أفضل فرصة AI"
BTN_SELL = "💸 بيع اسهمي"
BTN_PORTFOLIO = "💼 محفظتي"
BTN_REPORT = "📊 التقرير"
BTN_TOP3 = "🏆 افضل 3 فرص"
BTN_SETTINGS = "⚙️ الاعدادات"
BTN_PNL = "📒 سجل الارباح"
BTN_ACCOUNT = "👤 حسابي"
BTN_PCT = "⚙️ إعدادات نسبي"
BTN_SIGNUP = "🌐 التسجيل في Alpaca"
BTN_FUND = "💰 شحن الرصيد"
BTN_LINK = "🔗 ربط حساب Alpaca"
BTN_REGISTER = BTN_LINK

# Alpaca's own pages. The bot never takes money or sign-ups itself: users sign up and fund at Alpaca.
ALPACA_SIGNUP_URL = os.environ.get("ALPACA_SIGNUP_URL") or "https://app.alpaca.markets/signup"
ALPACA_FUNDING_URL = os.environ.get("ALPACA_FUNDING_URL") or "https://app.alpaca.markets/"
ALPACA_KEYS_URL = os.environ.get("ALPACA_KEYS_URL") or "https://app.alpaca.markets/"


def mode_of(uid):
    return (storage.get_user(uid) or {}).get("mode") or "paper"


def mode_name(mode):
    return trading.mode_label(mode)


def mode_word(mode):
    return "Paper (تجريبي)" if mode == "paper" else "Live (حقيقي)"


def style_of(u):
    return "AUTO" if u.get("auto_trade") else "MANUAL"


def keyboard_for(uid):
    u = storage.get_user(uid) or {}
    if u.get("beginner_on"):
        return [[BTN_B_BUY], [BTN_B_BAL], [BTN_B_HELP], [BTN_B_AUTO]]
    auto = bool(u.get("auto_trade"))
    mode = u.get("mode") or "paper"
    return [
        [BTN_FULL_AUTO],
        [BTN_STATUS, BTN_KILL],
        [BTN_WHALES, BTN_SCALP],
        [BTN_TODAY, BTN_DIP],
        [BTN_AI, BTN_BEST],
        [BTN_SELL, BTN_PORTFOLIO],
        [BTN_REPORT, BTN_TOP3],
        [BTN_SETTINGS, BTN_PNL],
        [BTN_PCT],
        [BTN_BEGINNER, BTN_BEAST + (" ✅" if u.get("beast_on") else "")],
        *([[BTN_BEAST_AUTO]] if u.get("beast_on") else []),
        ["MANUAL ✅" if not auto else "MANUAL", "AUTO ✅" if auto else "AUTO"],
        [f"الوضع: {'Paper' if mode == 'paper' else 'Live'}", BTN_ACCOUNT],
        [BTN_SIGNUP, BTN_FUND],
        [BTN_LINK],
        [BTN_NEWS],
        [BTN_IBKR, "🇸🇦/🇺🇸 السوق"],
    ]


def not_linked_text(mode):
    return f"🔗 لازم تربط حساب Alpaca {mode_name(mode)} حقك أول.\nاضغط «{BTN_REGISTER}»"


def is_stock_symbol(sym):
    return bool(re.fullmatch(r"[A-Z]{1,5}", sym or ""))


def user_alpaca(ctx):
    """Alpaca client for THIS user in their current mode, or None (and a reply) if not linked."""
    mode = mode_of(ctx.user_id)
    ua = trading.user_client(ctx.user_id, mode)
    if not ua:
        user = storage.get_user(ctx.user_id) or {}
        col = "api_key_enc" if mode == "paper" else "live_key_enc"
        extra = "⚠️ ما قدرت أقرأ مفاتيحك المحفوظة، اربط من جديد.\n" if user.get(col) else ""
        ctx.reply(extra + not_linked_text(mode), buttons=[[("🔗 اربط الحين", f"link:{mode}")]])
        return None
    return ua


def keys_rejected(ctx):
    mode = mode_of(ctx.user_id)
    ctx.reply(f"❌ Alpaca رفض مفاتيح {mode_name(mode)} حقتك (401). اربط من جديد.",
              buttons=[[("🔗 ربط من جديد", f"link:{mode}")]])


def account_numbers(acct):
    equity = float(acct.equity)
    return {"equity": equity, "cash": float(acct.cash), "buying_power": float(acct.buying_power),
            "day_change": round(equity - float(acct.last_equity), 2)}


def t2_of(u, entry):
    """Target 2 from the user's own «هدف ثاني» %, or twice target 1 if that is not above target 1."""
    t1, t2 = float(u["tp_pct"]), float(u.get("t2_pct") or 0)
    return round(entry * (1 + (t2 if t2 > t1 else 2 * t1) / 100), 4)


def user_plan(uid, symbol, entry, equity=None, **overrides):
    u = storage.get_user(uid)
    overrides.setdefault("target2", t2_of(u, entry))
    return make_plan(symbol, entry, float(u["trade_sar"]), float(u["sl_pct"]), float(u["tp_pct"]),
                     equity=equity, **overrides)


def user_verdict(uid, ind):
    return verdict(ind, float(storage.get_user(uid)["buy_dip_pct"]))


# ---------- plan drafts: edit entry/stop/targets/qty/amount before buying ----------

drafts = {}  # (user id, symbol) -> {"entry": float, "equity": float, "overrides": {...}, "amount_sar": float|None}


def draft_plan(uid, sym):
    d = drafts.get((uid, sym))
    if not d:
        return None
    u = storage.get_user(uid)
    amount = d.get("amount_sar") or float(u["trade_sar"])
    ov = dict(d["overrides"])
    ov.setdefault("target2", t2_of(u, d["entry"]))
    return make_plan(sym, d["entry"], amount, float(u["sl_pct"]), float(u["tp_pct"]), equity=d.get("equity"), **ov)


def new_draft(uid, sym, entry, equity, market, overrides=None):
    drafts[(uid, sym)] = {"entry": round(entry, 2), "equity": equity, "market": market,
                          "overrides": dict(overrides or {}), "amount_sar": None}
    return draft_plan(uid, sym)


def plan_buttons(sym):
    return [
        [("🛒 اشتري حسب الخطة", f"buy:{sym}"), ("✏️ تعديل سعر الدخول", f"de:{sym}")],
        [("🛑 الوقف", f"da:{sym}:stop"), ("🎯 الهدف 1", f"da:{sym}:target1"), ("🏁 الهدف 2", f"da:{sym}:target2")],
        [("🔢 الكمية", f"da:{sym}:qty"), ("💵 المبلغ", f"da:{sym}:amount")],
    ]


def show_draft(ctx, sym, header="", new=True):
    p = draft_plan(ctx.user_id, sym)
    if not p:
        return
    d = drafts[(ctx.user_id, sym)]
    market = d.get("market")
    note = ""
    if market and p["entry"] < market * 0.999:
        note = f"\n\n⏳ سعر الدخول أقل من السعر الحالي {both(market)}: بيكون أمر شراء محدد ينتظر السعر."
    text = (header + "\n\n" if header else "") + plan_text(p) + note
    if new or not ctx.callback:
        ctx.reply(text, buttons=plan_buttons(sym))
    else:
        ctx.show(text, plan_buttons(sym))


# ---------- multi-step input (linking keys, typed numbers) ----------

pending = {}  # user id -> {"kind": "link"|"edit"|"entry"|"setting", ...}
INPUT_TIMEOUT = 600
KEY_RE = re.compile(r"^[A-Z0-9]{16,40}$")
SECRET_RE = re.compile(r"^[A-Za-z0-9/+=_-]{20,80}$")
CANCEL_WORDS = ("/cancel", "/الغاء", "/إلغاء", "إلغاء", "الغاء")


def cmd_link(ctx):
    if ctx.chat_type != "private":
        return "🔒 التسجيل يكون في محادثة خاصة مع البوت بس، عشان ما يشوف أحد مفاتيحك."
    paper = "✅ مربوط" if storage.has_keys(ctx.user_id, "paper") else "❌ مو مربوط"
    live = "✅ مربوط" if storage.has_keys(ctx.user_id, "live") else "❌ مو مربوط"
    ctx.reply(f"🔗 ربط حساب Alpaca\nPaper 🧪: {paper}\nLive 💰: {live}\n\n"
              "اختر الحساب (لو مربوط، الربط الجديد يبدّله).\n"
              "المفاتيح تنحفظ مشفّرة، وما يشوفها أحد غيرك.",
              buttons=[[("🧪 Paper", "link:paper"), ("💰 Live", "link:live")],
                       [("🌐 ما عندي حساب Alpaca", ALPACA_SIGNUP_URL)]])


def cb_link(ctx, mode):
    if mode not in ("paper", "live"):
        return None
    if ctx.chat_type != "private":
        return "🔒 الربط يكون في محادثة خاصة مع البوت بس."
    pending[ctx.user_id] = {"kind": "link", "mode": mode, "step": "key", "ts": time.time()}
    prefix = "PK" if mode == "paper" else "AK"
    where = "Paper Trading" if mode == "paper" else "Live Trading"
    ctx.reply(
        f"🔗 ربط حساب {mode_name(mode)}\n\n"
        f"1) افتح لوحة Alpaca (الزر تحت) وبدّل لـ {where}\n"
        "2) من API Keys اضغط Generate New Keys\n"
        f"3) الصق لي هنا الـ Key ID (يبدأ بـ {prefix})\n\n"
        "بحذف رسائل المفاتيح من المحادثة بعد ما أقرأها، وأحفظها مشفّرة.",
        buttons=[[("🌐 افتح لوحة Alpaca", ALPACA_KEYS_URL)], [("↩️ إلغاء", "cancel")]])


def _link_step(ctx, state):
    mode = state["mode"]
    text = ctx.text.strip()
    tg.delete_message(ctx.chat_id, ctx.message_id)
    if state["step"] == "key":
        if mode == "paper" and text.startswith("AK"):
            ctx.reply("⚠️ هذا Key ID حق Live (يبدأ بـ AK). أنت تربط Paper، الصق Key ID اللي يبدأ بـ PK.",
                      buttons=[[("💰 أبي أربط Live", "link:live"), ("↩️ إلغاء", "cancel")]])
            return
        if mode == "live" and text.startswith("PK"):
            ctx.reply("⚠️ هذا Key ID حق Paper (يبدأ بـ PK). أنت تربط Live، الصق Key ID اللي يبدأ بـ AK.",
                      buttons=[[("🧪 أبي أربط Paper", "link:paper"), ("↩️ إلغاء", "cancel")]])
            return
        if not KEY_RE.match(text):
            ctx.reply("هذا ما يشبه Key ID. انسخه كامل من Alpaca (حروف إنجليزية كبيرة وأرقام) والصقه.",
                      buttons=[[("↩️ إلغاء", "cancel")]])
            return
        state.update(step="secret", key=text, ts=time.time())
        ctx.reply("✅ استلمت Key ID.\nالحين الصق الـ Secret Key.", buttons=[[("↩️ إلغاء", "cancel")]])
        return
    if not SECRET_RE.match(text):
        ctx.reply("هذا ما يشبه Secret Key. انسخه كامل من Alpaca والصقه.", buttons=[[("↩️ إلغاء", "cancel")]])
        return
    pending.pop(ctx.user_id, None)
    ctx.typing()
    try:
        acct = alp.verify_keys(state["key"], text, paper=(mode == "paper"))
    except alp.AuthError:
        if mode == "paper":
            ctx.reply("❌ المفاتيح مرفوضة (401)، تأكد إنها Paper مو Live.",
                      buttons=[[("🔁 جرب مرة ثانية", "link:paper")]])
        else:
            ctx.reply("❌ المفاتيح مرفوضة (401)، تأكد إنها Live مو Paper، وإن حساب Live مفعّل.",
                      buttons=[[("🔁 جرب مرة ثانية", "link:live")]])
        return
    except Exception as e:
        print(f"link: verify error for user {ctx.user_id}: {type(e).__name__}: {e}")
        ctx.reply("ما قدرت أتحقق من المفاتيح الحين (مشكلة اتصال مع Alpaca). جرب بعد شوي.",
                  buttons=[[("🔁 جرب مرة ثانية", f"link:{mode}")]])
        return
    user = storage.get_user(ctx.user_id) or {}
    old_number = user.get("paper_account" if mode == "paper" else "live_account")
    had_keys = storage.has_keys(ctx.user_id, mode)
    detached = 0
    if old_number and old_number != acct.account_number:
        detached = storage.detach_trades(ctx.user_id, mode)
    storage.save_keys(ctx.user_id, state["key"], text, mode)
    storage.set_account_number(ctx.user_id, mode, acct.account_number)
    print(f"link: user {ctx.user_id} linked Alpaca {mode} account")
    if not is_admin(ctx.user_id):
        notify_admins(f"🔗 {ctx.first_name or '-'} ({'@' + ctx.username if ctx.username else ctx.user_id}) "
                      f"ربط حساب {mode_name(mode)} {acct.account_number}")
    if had_keys and old_number and old_number != acct.account_number:
        confirm(ctx, f"تم تبديل حساب {mode_name(mode)} من {old_number} إلى {acct.account_number}"
                + (f"\n{detached} صفقة من الحساب القديم انحفظت في السجل وما عاد البوت يديرها "
                   "(وقف الخسارة حقها باقي عند Alpaca في الحساب القديم)." if detached else ""))
    switch = []
    if mode_of(ctx.user_id) != mode:
        switch = [[(f"🔁 انتقل لـ {mode_name(mode)}", f"mode:{mode}")]]
    ctx.reply(
        f"تم الربط بنجاح ✅ ({mode_name(mode)})\n"
        f"رقم الحساب: {acct.account_number}\n"
        f"القيمة: {both(acct.equity)}\n"
        f"الكاش: {both(acct.cash)}\n\n"
        f"الحين جرّب «{BTN_AI}» أو «{BTN_BEST}».",
        buttons=switch or None,
    )


def parse_number(text):
    raw = (text or "").replace(",", "").replace("$", "").replace("٫", ".").replace("ر.س", "").replace("%", "")
    raw = raw.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")).strip()
    return float(raw)


EDIT_FIELDS = {
    "stop": "وقف الخسارة (بالريال)",
    "target1": "الهدف الأول (بالريال)",
    "target2": "الهدف الثاني (بالريال)",
    "qty": "الكمية الجديدة (عدد أسهم أقل من الحالي)",
}


def _typed_step(ctx, state):
    if state["kind"] == "nickname":
        pending.pop(ctx.user_id, None)
        nick = ctx.text.strip()[:30]
        old = name_of(ctx.user_id, ctx)
        storage.set_setting(ctx.user_id, "nickname", nick)
        confirm(ctx, f"تم تغيير اسمك من {old} إلى {nick}. هلا {nick} 👋")
        return
    try:
        value = parse_number(ctx.text)
    except ValueError:
        ctx.reply("أرسل رقم بس.", buttons=[[("↩️ إلغاء", "cancel")]])
        return
    kind = state["kind"]
    pending.pop(ctx.user_id, None)
    if kind == "entry":
        sym = state["symbol"]
        if value <= 0:
            ctx.reply("السعر لازم يكون أكبر من صفر.")
            return
        value = value / SAR_RATE  # the user types the price in SAR
        old = draft_plan(ctx.user_id, sym)
        d = drafts.get((ctx.user_id, sym))
        if not d:
            ctx.reply("انتهت الخطة، افتح السهم من جديد.")
            return
        d["entry"] = round(value, 4)
        d["overrides"] = {}  # recompute shares, stop and targets from the new entry
        p = draft_plan(ctx.user_id, sym)
        confirm(ctx, f"تم تعديل سعر الدخول لـ {sym} من {both(old['entry'])} إلى {both(p['entry'])}\n"
                     f"وحسبت من جديد: {fmt_qty(p['qty'])} سهم بمبلغ {both(p['amount_usd'])}، "
                     f"الوقف {both(p['stop'])}، الأهداف {both(p['target1'])} و {both(p['target2'])}")
        show_draft(ctx, sym)
        return
    if kind == "setting":
        apply_setting(ctx, state["field"], value)
        return
    if kind == "edit":
        field, tid = state["field"], state["trade_id"]
        if field != "qty":
            value = value / SAR_RATE  # typed in SAR
        old = storage.get_trade(tid, ctx.user_id)
        try:
            trading.edit_trade(ctx.user_id, tid, field, value, notify)
        except (trading.TradeError, alp.AuthError) as e:
            ctx.reply(f"❌ ما تعدلت: {e}", buttons=[[("↩️ رجوع للصفقة", f"trd:{tid}")]])
            return
        shown = (lambda v: f"{fmt_qty(v)} سهم") if field == "qty" else both
        confirm(ctx, f"تم تغيير {FIELD_NAMES[field]} لـ {old['symbol']} #{tid} من {shown(old[field])} إلى {shown(value)}")
        ctx.reply("↩️", buttons=[[("📂 رجوع للصفقة", f"trd:{tid}")]])


def intercept(ctx):
    if storage.touch_user(ctx.user_id, ctx.username, ctx.first_name) and not is_admin(ctx.user_id):
        name = " ".join(x for x in (ctx.first_name, ctx.last_name) if x) or "-"
        notify_admins(f"🆕 مستخدم جديد سجل في البوت\nالاسم: {name}\n"
                      f"المعرف: {'@' + ctx.username if ctx.username else '-'}\nTelegram ID: {ctx.user_id}\n"
                      f"عدد المسجلين الحين: {len(storage.all_users())}")
    state = pending.get(ctx.user_id)
    if not state:
        return False
    if time.time() - state["ts"] > INPUT_TIMEOUT:
        pending.pop(ctx.user_id, None)
        return False
    if ctx.text.split()[0].lower() in CANCEL_WORDS:
        pending.pop(ctx.user_id, None)
        ctx.reply("تم الإلغاء.")
        return True
    typed_key = (state["kind"] in ("aikey", "fhkey", "newssym") or
                 state["kind"] == "link" and (KEY_RE.match(ctx.text.strip()) or SECRET_RE.match(ctx.text.strip())))
    if ctx.text.startswith("/") or (not typed_key and tg.match(ctx.text, ROUTES)):
        pending.pop(ctx.user_id, None)  # pressed another button: leave the flow
        return False
    if state["kind"] == "link":
        _link_step(ctx, state)
    elif state["kind"] == "aikey":
        _ai_key_step(ctx)
    elif state["kind"] == "fhkey":
        _fh_key_step(ctx)
    elif state["kind"] == "newssym":
        _news_sym_step(ctx)
    else:
        _typed_step(ctx, state)
    return True


def cb_cancel(ctx, arg):
    if pending.pop(ctx.user_id, None):
        return "تم الإلغاء."
    return "ما فيه شي جاري تلغيه."


def cmd_cancel(ctx):
    return cb_cancel(ctx, "")


# ---------- Alpaca sign-up and funding (on Alpaca's own site) ----------

def cmd_signup(ctx):
    ctx.reply("🌐 التسجيل في Alpaca\n"
              "التسجيل يكون في موقع Alpaca الرسمي (البوت ما يسجل ولا يستلم فلوس).\n\n"
              "1) اضغط الزر تحت وسجّل حسابك في Alpaca\n"
              "2) بعد التسجيل، من لوحة Alpaca افتح API Keys واضغط Generate New Keys\n"
              "   (Paper Trading للتجربة، أو Live لحسابك الحقيقي)\n"
              f"3) ارجع هنا واضغط «{BTN_LINK}» والصق المفاتيح",
              buttons=[[("🌐 افتح التسجيل في Alpaca", ALPACA_SIGNUP_URL)],
                       [("🔗 ربط حساب Alpaca", "linkmenu")]])


def cmd_fund(ctx):
    mode = mode_of(ctx.user_id)
    lines = ["💰 شحن الرصيد",
             "الشحن يكون من داخل حسابك في Alpaca (Banking / Transfers)، بطرق الدفع اللي Alpaca يدعمها لبلدك.",
             "البوت ما يستلم فلوس، ورصيدك الجديد يطلع هنا تلقائي أول ما يوصل حسابك في Alpaca.", ""]
    ua = trading.user_client(ctx.user_id, mode)
    if ua:
        try:
            acct = ua.account()
            lines += [f"رصيدك الحين ({mode_name(mode)}):",
                      f"القيمة: {both(acct.equity)}",
                      f"الكاش: {both(acct.cash)}",
                      f"القوة الشرائية: {both(acct.buying_power)}"]
        except alp.AuthError:
            lines.append("❌ Alpaca رفض مفاتيحك، اربط من جديد.")
    else:
        lines.append(f"حسابك مو مربوط بعد، اضغط «{BTN_LINK}».")
    if mode == "paper":
        lines += ["", "ℹ️ حساب Paper فلوس وهمية، ما ينشحن. تقدر تغيّر رصيده من لوحة Alpaca (Reset Account). "
                      "الشحن الحقيقي يكون لحساب Live."]
    ctx.reply("\n".join(lines), buttons=[[("💰 افتح Alpaca للشحن", ALPACA_FUNDING_URL)],
                                          [("🔄 حدّث رصيدي", "fund")]])


def cb_fund(ctx, arg):
    cmd_fund(ctx)
    return None


# ---------- welcome / account ----------

def cmd_start(ctx):
    u = storage.get_user(ctx.user_id) or {}
    mode = u.get("mode") or "paper"
    style = "🤖 البوت يتداول عني (AUTO)" if u.get("auto_trade") else "🔔 نبهني وانا اقرر"
    ai_line = "🤖 الذكاء الاصطناعي جاهز"
    lines = [f"هلا {name_of(ctx.user_id, ctx)} 👋 أنا {BOT_NAME}، صاحبك في التداول",
             f"وضعك: {mode_word(mode)}",
             f"نمط التداول: {style}",
             ai_line]
    if not storage.has_keys(ctx.user_id, mode):
        lines += ["", SEP, "تبدأ بثلاث خطوات:",
                  f"1) {BTN_SIGNUP}: سجّل في موقع Alpaca الرسمي",
                  f"2) {BTN_FUND}: اشحن رصيدك من Alpaca (لحساب Live)",
                  f"3) {BTN_LINK}: الصق الـ API Key والـ Secret هنا"]
        ctx.reply("\n".join(lines), buttons=[[("🌐 التسجيل في Alpaca", ALPACA_SIGNUP_URL)],
                                              [("🔗 ربط حساب Alpaca", "linkmenu")]])
        return None
    return "\n".join(lines)


def cmd_account(ctx):
    u = storage.get_user(ctx.user_id) or {}
    mode = u.get("mode") or "paper"
    name = " ".join(x for x in (ctx.first_name, ctx.last_name) if x) or "-"
    lines = [
        "👤 حسابي",
        f"الاسم: {name}",
        f"المعرف: @{ctx.username}" if ctx.username else "المعرف: -",
        f"Telegram ID: {ctx.user_id}",
        f"الوضع: {mode_word(mode)} | النمط: {style_of(u)}",
        f"Paper 🧪: {'✅ ' + (u.get('paper_account') or 'مربوط') if storage.has_keys(ctx.user_id, 'paper') else '❌ مو مربوط'}",
        f"Live 💰: {'✅ ' + (u.get('live_account') or 'مربوط') if storage.has_keys(ctx.user_id, 'live') else '❌ مو مربوط'}",
    ]
    ua = trading.user_client(ctx.user_id, mode)
    if ua:
        try:
            acct = ua.account()
            n = account_numbers(acct)
            lines += ["", f"رقم حساب Alpaca: {acct.account_number}",
                      f"الحالة: {getattr(acct.status, 'value', acct.status)}",
                      f"القيمة: {both(n['equity'])}", f"الكاش: {both(n['cash'])}"]
        except alp.AuthError:
            lines += ["", "❌ Alpaca رفض مفاتيحك (401) - اربط من جديد"]
    else:
        lines += ["", not_linked_text(mode)]
    ctx.reply("\n".join(lines), buttons=[[("🔁 Paper / Live", "modemenu"), ("📝 تسجيل جديد", "linkmenu")]])


# ---------- portfolio / sell my stocks / report / profit log ----------

def position_lines(p):
    pl = float(p.unrealized_pl)
    return (f"• {p.symbol}: {fmt_qty(p.qty)} سهم | السعر {both(p.current_price)}\n"
            f"  القيمة {both(p.market_value)} | {signed_both(pl)} ({float(p.unrealized_plpc) * 100:+.2f}%)")


def cmd_portfolio(ctx):
    ua = user_alpaca(ctx)
    if not ua:
        return None
    mode = mode_of(ctx.user_id)
    try:
        acct = ua.account()
        positions = ua.positions()
    except alp.AuthError:
        return keys_rejected(ctx)
    n = account_numbers(acct)
    lines = [f"💼 محفظتي ({mode_name(mode)})",
             f"القيمة: {both(n['equity'])}",
             f"الكاش: {both(n['cash'])}",
             f"القوة الشرائية: {both(n['buying_power'])}",
             f"تغير اليوم: {signed_both(n['day_change'])}", ""]
    if positions:
        lines.append("📈 أسهمي:")
        lines += [position_lines(p) for p in positions]
    else:
        lines.append("ما عندك أسهم الحين.")
    open_n = len(storage.open_trades(ctx.user_id, mode))
    pend_n = len([t for t in storage.pending_entries(ctx.user_id) if t["mode"] == mode])
    lines.append(f"\n📂 صفقات يديرها البوت: {open_n} | ⏳ أوامر شراء تنتظر: {pend_n}")
    ctx.reply("\n".join(lines), buttons=[[("📂 صفقاتي", "trades"), ("📈 الأسهم", "stocks")],
                                          [("💸 بيع اسهمي", "sellmenu")]])


def sell_view_for_position(uid, p):
    u = storage.get_user(uid)
    gain = float(p.unrealized_plpc) * 100
    tp, sl = float(u["tp_pct"]), float(u["sl_pct"])
    if gain >= tp:
        v = f"🔴 حان وقت البيع: ربحك {gain:+.2f}% وصل نسبة جني الربح (+{tp:g}%)"
    elif gain <= -sl:
        v = f"🔴 حان وقت البيع: خسارتك {gain:+.2f}% وصلت وقف الخسارة (-{sl:g}%)"
    else:
        avg = float(p.avg_entry_price)
        v = (f"🟡 خليها: {gain:+.2f}%\n"
             f"بيع على الربح عند {both(avg * (1 + tp / 100))} | بيع على الوقف عند {both(avg * (1 - sl / 100))}")
    return (f"💸 {p.symbol}\n"
            f"الكمية: {fmt_qty(p.qty)} سهم | متوسط الشراء: {both(p.avg_entry_price)}\n"
            f"السعر الحين: {both(p.current_price)} | القيمة: {both(p.market_value)}\n"
            f"الربح/الخسارة: {signed_both(p.unrealized_pl)} ({gain:+.2f}%)\n\n{v}")


def cmd_sell(ctx):
    ua = user_alpaca(ctx)
    if not ua:
        return None
    try:
        positions = ua.positions()
    except alp.AuthError:
        return keys_rejected(ctx)
    if not positions:
        text, rows = "💸 ما عندك أسهم تبيعها الحين.", [[("🎯 أفضل فرصة", "best:1")]]
    else:
        text = "💸 بيع اسهمي - اختر السهم:"
        rows = [[(f"{p.symbol} | {fmt_qty(p.qty)} سهم | {float(p.unrealized_plpc) * 100:+.1f}%", f"sp:{p.symbol}")]
                for p in positions]
    if ctx.callback:
        ctx.show(text, rows)
    else:
        ctx.reply(text, buttons=rows)


def _position(ua, sym):
    return next((p for p in ua.positions() if p.symbol == sym), None)


def cb_sell_pos(ctx, sym):
    ua = user_alpaca(ctx)
    if not ua:
        return None
    p = _position(ua, sym)
    if not p:
        ctx.show(f"ما عندك {sym} الحين.", [[("💸 بيع اسهمي", "sellmenu")]])
        return None
    ctx.show(sell_view_for_position(ctx.user_id, p),
             [[("💸 بيع الكل", f"spx:{sym}:all"), ("💸 بيع النص", f"spx:{sym}:half")],
              [("↩️ رجوع", "sellmenu")]])
    return None


def cb_sell_pos_confirm(ctx, arg):
    sym, _, part = arg.partition(":")
    ua = user_alpaca(ctx)
    if not ua:
        return None
    p = _position(ua, sym)
    if not p:
        return f"ما عندك {sym} الحين."
    qty = float(p.qty) if part == "all" else (float(p.qty) // 2 if float(p.qty) >= 2 else round(float(p.qty) / 2, 4))
    est = qty * float(p.current_price)
    ctx.show(f"متأكد تبيع {fmt_qty(qty)} سهم من {sym} بسعر السوق؟\nتقريباً {both(est)}",
             [[("✅ بيع", f"spok:{sym}:{part}"), ("↩️ لا", f"sp:{sym}")]])
    return None


def cb_sell_pos_ok(ctx, arg):
    sym, _, part = arg.partition(":")
    ua = user_alpaca(ctx)
    if not ua:
        return None
    mode = mode_of(ctx.user_id)
    trade = next((t for t in storage.open_trades(ctx.user_id, mode) if t["symbol"] == sym), None)
    try:
        if trade:  # managed by the bot: sell through the trade so the stop order is cancelled too
            q = float(trade["qty"])
            qty = None if part == "all" else (q // 2 if q >= 2 else round(q / 2, 4))
            trading.close_trade(ctx.user_id, trade["id"], "manual", notify, qty=qty)
            return None
        if not ua.clock().is_open:
            return "السوق الأمريكي مقفل الحين، البيع يكون وقت التداول."
        p = _position(ua, sym)
        if not p:
            return f"ما عندك {sym} الحين."
        q = float(p.qty)
        qty = q if part == "all" else (q // 2 if q >= 2 else round(q / 2, 4))
        avg = float(p.avg_entry_price)
        order = trading._wait_fill(ua, ua.sell_market(sym, qty).id)
        if trading._val(order.status) != "filled":
            return f"❌ أمر البيع ما تنفذ ({trading._val(order.status)})"
        fill = float(order.filled_avg_price)
        pnl = (fill - avg) * float(order.filled_qty)
        notify(ctx.user_id, f"📕 بعت {fmt_qty(order.filled_qty)} سهم من {sym} بسعر {both(fill)}\n"
                            f"النتيجة: {'ربح ✅' if pnl >= 0 else 'خسارة 🔻'} {signed_both(pnl)}")
    except (trading.TradeError, alp.AuthError) as e:
        return f"❌ ما بعت: {e}"
    return None


def cmd_report(ctx):
    ua = user_alpaca(ctx)
    if not ua:
        return None
    mode = mode_of(ctx.user_id)
    try:
        acct = ua.account()
        positions = ua.positions()
        aapl = ua.last_price(WATCH_SYMBOL)
    except alp.AuthError:
        return keys_rejected(ctx)
    n = account_numbers(acct)
    u = storage.get_user(ctx.user_id)
    day_start = time.time() - (time.time() % 86400)
    today = storage.closed_trades(ctx.user_id, mode, since=day_start)
    today_pnl = sum(float(t["realized_pnl"] or 0) for t in today)
    unreal = sum(float(p.unrealized_pl) for p in positions)
    open_t = storage.open_trades(ctx.user_id, mode)
    pend = [t for t in storage.pending_entries(ctx.user_id) if t["mode"] == mode]
    lines = [f"📊 التقرير ({mode_name(mode)} | {style_of(u)})",
             f"قيمة المحفظة: {both(n['equity'])}",
             f"تغير اليوم: {signed_both(n['day_change'])}",
             f"أرباح مقفلة اليوم: {signed_both(today_pnl)} ({len(today)} صفقة)",
             f"ربح/خسارة مفتوحة: {signed_both(unreal)}",
             f"صفقات يديرها البوت: {len(open_t)} | أوامر شراء تنتظر: {len(pend)}",
             f"{WATCH_SYMBOL}: {both(aapl)}"]
    if u["auto_trade"]:
        loss = trading.realized_loss_today_usd(ctx.user_id, mode)
        lines.append(f"خسارة اليوم مقابل الحد (AUTO): {both(loss)} من {sar_amount(u['max_loss_sar'])}")
    for t in open_t:
        lines.append(f"• #{t['id']} {t['symbol']} {fmt_qty(t['qty'])} سهم | وقف {both(t['stop'])} | "
                     f"هدف {both(t['target1'])}")
    for t in pend:
        lines.append(f"⏳ #{t['id']} {t['symbol']} شراء محدد عند {both(t['entry_price'])}")
    rows = [[("📂 صفقاتي", "trades"), ("📒 سجل الارباح", "pnl")]]
    rows += [[(f"❌ ألغِ أمر الشراء #{t['id']} {t['symbol']}", f"cxp:{t['id']}")] for t in pend]
    ctx.reply("\n".join(lines), buttons=rows)


def cb_cancel_pending(ctx, arg):
    if not arg.isdigit():
        return None
    try:
        t = trading.cancel_pending(ctx.user_id, int(arg))
    except (trading.TradeError, alp.AuthError) as e:
        return f"❌ {e}"
    confirm(ctx, f"تم إلغاء أمر الشراء على {t['symbol']} #{t['id']} عند {both(t['entry_price'])}")
    return None


def cmd_pnl(ctx):
    mode = mode_of(ctx.user_id)
    now = time.time()
    closed = storage.closed_trades(ctx.user_id, mode)

    def total(since):
        return sum(float(t["realized_pnl"] or 0) for t in closed if (t["closed_at"] or 0) >= since)
    wins = [t for t in closed if float(t["realized_pnl"] or 0) > 0]
    losses = [t for t in closed if float(t["realized_pnl"] or 0) < 0]
    lines = [f"📒 سجل الارباح ({mode_name(mode)})",
             f"اليوم: {signed_both(total(now - now % 86400))}",
             f"آخر 7 أيام: {signed_both(total(now - 7 * 86400))}",
             f"آخر 30 يوم: {signed_both(total(now - 30 * 86400))}",
             f"الكل: {signed_both(total(0))}",
             f"صفقات رابحة: {len(wins)} | خاسرة: {len(losses)}"
             + (f" | نسبة النجاح: {len(wins) / len(closed) * 100:.0f}%" if closed else ""), ""]
    if closed:
        lines.append("آخر الصفقات:")
        for t in closed[:10]:
            day = datetime.fromtimestamp(t["closed_at"], timezone.utc).strftime("%m-%d")
            r = float(t["realized_pnl"] or 0)
            lines.append(f"{'✅' if r >= 0 else '🔻'} {day} {t['symbol']} #{t['id']}: {signed_both(r)}")
    else:
        lines.append("ما فيه صفقات مقفلة لسا.")
    if ctx.callback:
        ctx.show("\n".join(lines), [[("📊 التقرير", "report")]])
    else:
        ctx.reply("\n".join(lines))


# ---------- Paper / Live, MANUAL / AUTO ----------

def mode_menu(ctx, new=False):
    mode = mode_of(ctx.user_id)
    text = (f"🔁 وضعك الحين: {mode_word(mode)}\n\n"
            f"Paper 🧪 (فلوس وهمية): {'✅ مربوط' if storage.has_keys(ctx.user_id, 'paper') else '❌ مو مربوط'}\n"
            f"Live 💰 (فلوس حقيقية): {'✅ مربوط' if storage.has_keys(ctx.user_id, 'live') else '❌ مو مربوط'}\n\n"
            "اختر الوضع:")
    buttons = [[(("✅ " if mode == "paper" else "") + "🧪 Paper", "mode:paper"),
                (("✅ " if mode == "live" else "") + "💰 Live", "mode:live")]]
    if new or not ctx.callback:
        ctx.reply(text, buttons=buttons)
    else:
        ctx.show(text, buttons)


def cmd_mode(ctx):
    mode_menu(ctx, new=True)


def cb_mode(ctx, arg):
    target = arg.rstrip("!")
    if target not in ("paper", "live"):
        return None
    if not storage.has_keys(ctx.user_id, target):
        ctx.show(f"حساب {mode_name(target)} مو مربوط. اربطه أول:", [[("🔗 اربط الحين", f"link:{target}")]])
        return None
    before = mode_of(ctx.user_id)
    if before == target:
        ctx.show(f"أنت أصلاً على {mode_word(target)}.", [[("⚙️ الاعدادات", "settings")]])
        return None
    if target == "live" and not arg.endswith("!"):
        warn = ("\n⚠️ النمط AUTO شغال، يعني البوت بيدخل صفقات بفلوس حقيقية."
                if storage.get_user(ctx.user_id)["auto_trade"] else "")
        ctx.show("💰 Live يعني فلوس حقيقية: كل الأوامر تتنفذ في حسابك الحقيقي." + warn + "\n\nمتأكد؟",
                 [[("✅ نعم، انتقل لـ Live", "mode:live!"), ("↩️ لا", "modemenu")]])
        return None
    storage.set_setting(ctx.user_id, "mode", target)
    print(f"mode: user {ctx.user_id} {before} -> {target}")
    ctx.show(f"وضعك الحين: {mode_word(target)}", [[("⚙️ الاعدادات", "settings")]])
    ua = trading.user_client(ctx.user_id, target)
    extra = ""
    try:
        extra = f"\nقيمة الحساب: {both(ua.account().equity)}" if ua else ""
    except Exception:
        pass
    confirm(ctx, f"تم التبديل من {mode_name(before)} إلى {mode_name(target)}{extra}")
    return None


def set_style(ctx, auto, confirmed=False):
    mode = mode_of(ctx.user_id)
    u = storage.get_user(ctx.user_id)
    if bool(u["auto_trade"]) == auto:
        ctx.reply(f"أنت أصلاً على {'AUTO 🤖' if auto else 'MANUAL 🔔'}.")
        return
    if auto:
        if not storage.has_keys(ctx.user_id, mode):
            ctx.reply(not_linked_text(mode), buttons=[[("🔗 اربط الحين", f"link:{mode}")]])
            return
        if not confirmed:
            ctx.reply(f"🤖 AUTO: البوت يشتري لحاله لما يجي وقت الشراء حسب نسبك، ويبيع على الأهداف والوقف، "
                      f"ويرسل لك إشعار قبل الدخول وبعد الإقفال.\n"
                      f"الوضع: {mode_word(mode)}{' ⚠️ فلوس حقيقية' if mode == 'live' else ''}\n"
                      f"مبلغ كل صفقة: {sar_amount(u['trade_sar'])} | أقصى خسارة باليوم: {sar_amount(u['max_loss_sar'])}\n\n"
                      "متأكد؟", buttons=[[("✅ شغّل AUTO", "style:auto!"), ("↩️ لا", "noop")]])
            return
    storage.set_setting(ctx.user_id, "auto_trade", 1 if auto else 0)
    print(f"style: user {ctx.user_id} -> {'AUTO' if auto else 'MANUAL'} ({mode})")
    if auto:
        confirm(ctx, f"تم التبديل من MANUAL 🔔 إلى AUTO 🤖 ({mode_name(mode)})\n"
                     f"مبلغ كل صفقة: {sar_amount(u['trade_sar'])} | أقصى خسارة (AUTO): {sar_amount(u['max_loss_sar'])}")
    else:
        confirm(ctx, "تم التبديل من AUTO 🤖 إلى MANUAL 🔔\nأرسل لك «حان وقت الشراء/البيع» وأنت تقرر. "
                     "الصفقات المفتوحة يبقى وقف الخسارة حقها شغال.")


def cmd_manual(ctx):
    set_style(ctx, False)


def cmd_auto(ctx):
    set_style(ctx, True)


def cb_style(ctx, arg):
    if arg in ("auto", "auto!"):
        set_style(ctx, True, confirmed=arg.endswith("!"))
    elif arg == "manual":
        set_style(ctx, False)
    elif arg == "toggle":
        set_style(ctx, not storage.get_user(ctx.user_id)["auto_trade"])
    return None


# ---------- settings ----------

def settings_view(uid):
    u = storage.get_user(uid)
    style = "AUTO 🤖" if u["auto_trade"] else "MANUAL 🔔"
    text = (f"⚙️ اعداداتك ({style})\n"
            f"الشراء لو السعر نزل: -{float(u['buy_dip_pct']):g}%\n"
            f"البيع لو السعر طلع: +{float(u['tp_pct']):g}%\n"
            f"وقف الخسارة: -{float(u['sl_pct']):g}%\n"
            f"مبلغ كل صفقة: {float(u['trade_sar']):,.2f} ر.س\n"
            f"اقصى خسارة (AUTO): {float(u['max_loss_sar']):,.2f} ر.س\n"
            f"───────────\n"
            f"الوضع: {mode_word(u['mode'])} | الإشعارات: {'🔔 شغالة' if u['notify_on'] else '🔕 موقفة'}\n"
            f"🤖 محرك التحليل: {engine_name()}")
    buttons = [
        [("📉 نسبة الشراء", "set:buy_dip_pct"), ("📈 نسبة جني الربح", "set:tp_pct")],
        [("🛑 نسبة وقف الخسارة", "set:sl_pct"), ("💰 المبالغ", "amounts")],
        [(f"🔁 {'Live' if u['mode'] == 'paper' else 'Paper'}", f"mode:{'live' if u['mode'] == 'paper' else 'paper'}"),
         ("🔔 الإشعارات: " + ("إيقاف" if u["notify_on"] else "تشغيل"), "notify:toggle")],
        [("🤖 AUTO" if not u["auto_trade"] else "🔔 MANUAL", "style:toggle"),
         ("📝 تسجيل / تبديل حساب", "linkmenu")],
        [(f"👤 اسمي: {name_of(uid)}", "nick:set")],
        [("🔓 افصل Paper", "unlink:paper") if storage.has_keys(uid, "paper") else None,
         ("🔓 افصل Live", "unlink:live") if storage.has_keys(uid, "live") else None],
    ]
    return text, [[b for b in row if b] for row in buttons]


def show_settings(ctx, new=False):
    text, buttons = settings_view(ctx.user_id)
    if ctx.callback and not new:
        ctx.show(text, buttons)
    else:
        ctx.reply(text, buttons=buttons)


def cmd_settings(ctx):
    show_settings(ctx, new=True)


def cb_settings(ctx, arg):
    show_settings(ctx)


PRESETS = {
    "trade_pct": [1, 2, 3, 5, 10, 15, 20],
    "day_stop_pct": [1, 2, 3, 5, 7, 10],
    "week_stop_pct": [5, 7, 10, 15, 20],
    "t2_pct": [4, 6, 8, 10, 12, 15],
    "conf_min": [60, 65, 70, 75, 80, 85, 90],
    "buy_dip_pct": [1, 2, 3, 5, 7, 10],
    "tp_pct": [2, 3, 5, 8, 10, 15],
    "sl_pct": [2, 3, 5, 7, 10, 15],
    "trade_sar": [100, 250, 500, 1000, 2500, 5000],
    "max_loss_sar": [100, 250, 500, 1000, 2000, 5000],
}
SETTING_NAMES = {"trade_pct": "نسبة الدخول", "day_stop_pct": "الوقف اليومي", "week_stop_pct": "الوقف الأسبوعي",
                 "t2_pct": "الهدف الثاني", "conf_min": "الثقة",
                 "buy_dip_pct": "نسبة الشراء (لو السعر نزل)", "tp_pct": "نسبة جني الربح",
                 "sl_pct": "نسبة وقف الخسارة", "trade_sar": "مبلغ كل صفقة", "max_loss_sar": "اقصى خسارة (AUTO)"}
SETTING_LIMITS = {"trade_pct": (1, 20), "day_stop_pct": (1, 10), "week_stop_pct": (5, 20), "t2_pct": (0.2, 100),
                  "conf_min": (60, 90),
                  "buy_dip_pct": (0.1, 50), "tp_pct": (0.1, 100), "sl_pct": (0.1, 50),
                  "trade_sar": (10, 10_000_000), "max_loss_sar": (10, 10_000_000)}


def setting_shown(field, v):
    v = float(v)
    if field in ("trade_pct", "conf_min"):
        return f"{v:g}%"
    if field in ("day_stop_pct", "week_stop_pct"):
        return f"-{v:g}%"
    if field == "t2_pct":
        return f"+{v:g}%"
    if field == "buy_dip_pct" or field == "sl_pct":
        return f"-{v:g}%"
    if field == "tp_pct":
        return f"+{v:g}%"
    return sar_amount(v)


PCT_FIELDS = ("trade_pct", "day_stop_pct", "week_stop_pct", "tp_pct", "t2_pct", "sl_pct", "conf_min")


def pct_view(uid):
    u = storage.get_user(uid)
    text = (f"⚙️ إعدادات نسبي (لك أنت بس)\n{SEP}\n"
            f"💰 الدخول: {float(u['trade_pct']):g}% من رصيدك في كل صفقة\n"
            f"🛑 الوقف اليومي: لو خسرت {float(u['day_stop_pct']):g}% في يوم، يوقف لين بكرة\n"
            f"🛡️ الوقف الأسبوعي: لو خسرت {float(u['week_stop_pct']):g}% في أسبوع، يوقف كلياً\n"
            f"🎯 الهدف الأول: +{float(u['tp_pct']):g}%\n"
            f"🏁 الهدف الثاني: +{float(u['t2_pct']):g}%\n"
            f"⛔ وقف الخسارة للصفقة: -{float(u['sl_pct']):g}%\n"
            f"🎲 الثقة: ما أشتري إلا إذا نسبة النجاح فوق {float(u['conf_min']):g}%\n{SEP}\n"
            "تقدر تغيرها من الأزرار، أو تكتب لي مثل: «خلي نسبتي 2% بس» أو «الثقة 80%».")
    rows = [[("💰 الدخول", "set:trade_pct"), ("🎲 الثقة", "set:conf_min")],
            [("🛑 الوقف اليومي", "set:day_stop_pct"), ("🛡️ الوقف الأسبوعي", "set:week_stop_pct")],
            [("🎯 الهدف الأول", "set:tp_pct"), ("🏁 الهدف الثاني", "set:t2_pct")],
            [("⛔ وقف الخسارة", "set:sl_pct")]]
    return text, rows


def cmd_pct(ctx):
    text, rows = pct_view(ctx.user_id)
    if ctx.callback:
        ctx.show(text, rows)
    else:
        ctx.reply(text, buttons=rows)
    return None


def cb_amounts(ctx, arg):
    u = storage.get_user(ctx.user_id)
    ctx.show(f"💰 المبالغ\nمبلغ كل صفقة: {sar_amount(u['trade_sar'])}\n"
             f"اقصى خسارة (AUTO) باليوم: {sar_amount(u['max_loss_sar'])}",
             [[("💵 مبلغ كل صفقة", "set:trade_sar"), ("🧯 اقصى خسارة", "set:max_loss_sar")],
              [("↩️ رجوع", "settings")]])
    return None


def cb_set(ctx, field):
    if field not in PRESETS:
        return None
    rows = [[(setting_shown(field, v), f"setv:{field}:{v}") for v in PRESETS[field][i:i + 3]]
            for i in range(0, len(PRESETS[field]), 3)]
    rows.append([("✏️ اكتب رقم ثاني", f"seti:{field}"), ("↩️ رجوع", "pct" if field in PCT_FIELDS else "settings")])
    u = storage.get_user(ctx.user_id)
    ctx.show(f"{SETTING_NAMES[field]}\nالحالي: {setting_shown(field, u[field])}\nاختر:", rows)
    return None


def apply_setting(ctx, field, v, show=True):
    lo, hi = SETTING_LIMITS[field]
    if not lo <= v <= hi:
        ctx.reply(f"يا {name_of(ctx.user_id, ctx)}، {SETTING_NAMES[field]} لازم تكون بين {lo:g}% و {hi:g}%. "
                  "قول لي رقم بينهم 👌")
        return False
    u = storage.get_user(ctx.user_id)
    if field == "t2_pct" and v <= float(u["tp_pct"]):
        ctx.reply(f"الهدف الثاني لازم يكون أكبر من الهدف الأول (+{float(u['tp_pct']):g}%).")
        return False
    before = u[field]
    storage.set_setting(ctx.user_id, field, v)
    _mc_cache.clear()
    if show:
        cmd_pct(ctx) if field in PCT_FIELDS else show_settings(ctx)
    if float(before) != float(v):
        confirm(ctx, f"تم تغيير {SETTING_NAMES[field]} من {setting_shown(field, before)} إلى {setting_shown(field, v)}")
    return True


def cb_set_value(ctx, arg):
    field, _, value = arg.partition(":")
    if field not in PRESETS:
        return None
    apply_setting(ctx, field, float(value))
    return None


def cb_set_input(ctx, field):
    if field not in PRESETS:
        return None
    pending[ctx.user_id] = {"kind": "setting", "field": field, "ts": time.time()}
    unit = "ر.س" if field in ("trade_sar", "max_loss_sar") else "%"
    ctx.reply(f"✏️ اكتب {SETTING_NAMES[field]} ({unit}):", buttons=[[("↩️ إلغاء", "cancel")]])
    return None


def cb_nick(ctx, arg):
    pending[ctx.user_id] = {"kind": "nickname", "ts": time.time()}
    ctx.reply(f"وش تحب أناديك؟ اكتب اسمك (مثلاً ادريس):", buttons=[[("↩️ إلغاء", "cancel")]])
    return None


def cb_notify(ctx, arg):
    on = 0 if storage.get_user(ctx.user_id)["notify_on"] else 1
    storage.set_setting(ctx.user_id, "notify_on", on)
    show_settings(ctx)
    confirm(ctx, "تم تشغيل الإشعارات 🔔 (حان وقت الشراء/البيع وتنبيهات الأسعار)" if on else
            "تم إيقاف الإشعارات 🔕 (حان وقت الشراء وتنبيهات الأسعار). "
            "إشعارات الدخول والإقفال ووقت البيع لصفقاتك تبقى توصلك دايماً.")
    return None


def cb_unlink(ctx, arg):
    mode = arg.rstrip("!")
    if mode not in ("paper", "live") or not storage.has_keys(ctx.user_id, mode):
        return "هذا الحساب مو مربوط."
    open_n = len(storage.open_trades(ctx.user_id, mode))
    if not arg.endswith("!"):
        warn = (f"\n⚠️ عندك {open_n} صفقة مفتوحة: بتنحفظ في السجل، والوقف حقها يبقى عند Alpaca، "
                "بس البوت ما عاد يديرها.") if open_n else ""
        ctx.show(f"🔓 فصل حساب {mode_name(mode)}\nيحذف المفاتيح بس. إعداداتك وسجل أرباحك يبقون.{warn}\n\nمتأكد؟",
                 [[("✅ افصل", f"unlink:{mode}!"), ("↩️ لا", "settings")]])
        return None
    u = storage.get_user(ctx.user_id) or {}
    number = u.get("paper_account" if mode == "paper" else "live_account")
    detached = storage.detach_trades(ctx.user_id, mode) if open_n else 0
    storage.delete_keys(ctx.user_id, mode)
    extra = ""
    if u.get("mode") == mode:
        if u.get("auto_trade"):
            storage.set_setting(ctx.user_id, "auto_trade", 0)
            extra += "\nرجعتك MANUAL لأن الحساب انفصل."
        if mode == "live":
            storage.set_setting(ctx.user_id, "mode", "paper")
            extra += "\nرجعتك على Paper 🧪"
    show_settings(ctx)
    confirm(ctx, f"تم فصل حساب {mode_name(mode)}{' ' + number if number else ''}. الإعدادات والسجل محفوظة."
                 + (f"\n{detached} صفقة انحفظت في السجل." if detached else "") + extra
                 + f"\nتقدر تربط حساب ثاني من «{BTN_REGISTER}».")
    return None


# ---------- AI helpers ----------

def engine_name():
    return "Claude" if ai.enabled() else "المحلل المدمج"


def ai_opinion(ctx, task, data, fallback):
    """Claude's analysis on top of the real numbers; the built-in analyst when Claude isn't set up or fails.
    The verdict and the plan stay deterministic either way."""
    text = None
    if ai.enabled():
        try:
            text = ai.ask(task, data)
        except ai.AIError as e:
            print(f"ai: error for user {ctx.user_id}: {e}")
    return f"\n{SEP}\n🤖 تحليل الذكاء الاصطناعي:\n" + (text or fallback)


AI_RULES = ("اكتب 5 إلى 8 أسطر تحليل ذكي: الاتجاه، الزخم، RSI، الحجم، الدعم والمقاومة، والعائد للمخاطرة، "
            "وليش الحكم (verdict) منطقي ووش المخاطر عليه، واختم بسطر «الخلاصة». أي مبلغ اكتبه بالريال أول "
            "(الدولار × 3.75) والدولار بين قوسين. لا تعيد الخطة كاملة (تنعرض تحت ردك)، ولا تغيّر الحكم.")


def fmt_ind(i):
    return (f"{both(i['close'])} | اليوم {i['ret_1d_pct']:+.1f}% | 5 أيام {i['ret_5d_pct']:+.1f}% | "
            f"20 يوم {i['ret_20d_pct']:+.1f}% | RSI {i['rsi14']:.0f}")


def stock_block(uid, ind, equity, market=None):
    """Verdict + reason + plan for one stock; also opens a draft the user can edit."""
    v, reason, buy_price = user_verdict(uid, ind)
    entry = ind["close"] if v == GREEN else buy_price if v == YELLOW else ind["close"]
    p = new_draft(uid, ind["symbol"], entry, equity, market or ind["close"])
    head = f"📈 {ind['symbol']}\n{fmt_ind(ind)}\n{SEP}\n{verdict_text(v, reason)}"
    if v == YELLOW:
        head += f"\n(الخطة تحت على سعر الشراء {both(buy_price)} - أمر محدد)"
    return v, reason, p, head


def position_dict(p):
    return {"symbol": p.symbol, "qty": float(p.qty), "avg_entry_price": float(p.avg_entry_price),
            "current_price": float(p.current_price), "unrealized_pl": float(p.unrealized_pl),
            "unrealized_pl_pct": round(float(p.unrealized_plpc) * 100, 2)}


# ---------- AI analysis / best opportunities / stock view ----------

def cmd_ai_analysis(ctx):
    ua = user_alpaca(ctx)
    if not ua:
        return None
    ctx.reply("⏳ أحلل محفظتك وأسهمك من بيانات Alpaca...")
    ctx.typing()
    try:
        acct = ua.account()
        positions = ua.positions()
        held = [p.symbol for p in positions if is_stock_symbol(p.symbol)]
        bars = ua.daily_bars(list(dict.fromkeys(held + [WATCH_SYMBOL])))
    except alp.AuthError:
        return keys_rejected(ctx)
    n = account_numbers(acct)
    u = storage.get_user(ctx.user_id)
    head = [f"🤖 تحليل AI ({mode_name(mode_of(ctx.user_id))})",
            f"المحفظة: {both(n['equity'])} | الكاش: {both(n['cash'])} | اليوم: {signed_both(n['day_change'])}"]
    for p in positions:
        gain = float(p.unrealized_plpc) * 100
        tp, sl = float(u["tp_pct"]), float(u["sl_pct"])
        tag = "🔴 بيع (وصل الربح)" if gain >= tp else "🔴 بيع (وصل الوقف)" if gain <= -sl else "🟡 خليها"
        head.append(f"• {p.symbol}: {signed_both(p.unrealized_pl)} ({gain:+.2f}%) ← {tag}")
    ctx.reply("\n".join(head) + ai_opinion(
        ctx, "حلل محفظة المستخدم: توزيعها، الكاش، وأي سهم يحتاج قرار الحين. " + AI_RULES,
        {"account": n, "positions": [position_dict(p) for p in positions],
         "user_rules": {"take_profit_pct": u["tp_pct"], "stop_pct": u["sl_pct"]}},
        smart.portfolio_analysis(n, positions, float(u["tp_pct"]), float(u["sl_pct"]))),
        buttons=[[("💸 بيع اسهمي", "sellmenu"), ("🎯 أفضل فرصة", "best:1")]])
    for sym, b in bars.items():
        ind = alp.indicators(b)
        if not ind:
            continue
        ind["symbol"] = sym
        v, reason, p, block = stock_block(ctx.user_id, ind, n["equity"])
        opinion = ai_opinion(ctx, f"حلل سهم {sym} للمستخدم. " + AI_RULES,
                             {"indicators": ind, "verdict": VERDICT_LABEL[v], "reason": reason, "plan": p},
                             smart.stock_analysis(ind, v, p))
        ctx.reply(block + opinion + f"\n{SEP}\n" + plan_text(p), buttons=plan_buttons(sym))


def best_opportunities(ctx, n):
    ua = user_alpaca(ctx)
    if not ua:
        return None
    ctx.reply(f"⏳ أفحص {len(alp.UNIVERSE)} سهم من بيانات Alpaca الحقيقية...")
    ctx.typing()
    try:
        acct = ua.account()
        positions = ua.positions()
        ranked = alp.scan(ua, [p.symbol for p in positions if is_stock_symbol(p.symbol)])
    except alp.AuthError:
        return keys_rejected(ctx)
    if not ranked:
        return "ما رجعت بيانات أسعار من Alpaca الحين، جرب بعد شوي."
    order = {GREEN: 0, YELLOW: 1, RED: 2}
    scored = sorted(ranked, key=lambda i: (order[user_verdict(ctx.user_id, i)[0]], -i["score"]))
    top = scored[:n]
    equity = float(acct.equity)
    title = "🎯 أفضل فرصة AI" if n == 1 else f"🏆 افضل {n} فرص"
    ctx.reply(f"{title} (من {len(ranked)} سهم)")
    for ind in top:
        v, reason, p, block = stock_block(ctx.user_id, ind, equity)
        opinion = ai_opinion(ctx, f"حلل سهم {ind['symbol']} كفرصة للمستخدم. " + AI_RULES,
                             {"indicators": ind, "verdict": VERDICT_LABEL[v], "reason": reason, "plan": p},
                             smart.stock_analysis(ind, v, p))
        ctx.reply(block + opinion + f"\n{SEP}\n" + plan_text(p), buttons=plan_buttons(ind["symbol"]))


_mc_cache = {}  # user id -> (time, result)


def mc_for(uid, sym, bars, price, equity):
    """Plan with the user's percentages + 10,000-path simulation for one stock."""
    ind = alp.indicators(bars)
    if not ind:
        return None
    ind["symbol"] = sym
    if price and price > 0:
        ind["close"] = price
    v, reason, _ = user_verdict(uid, ind)
    p = user_plan(uid, sym, ind["close"], equity)
    p = make_plan(sym, ind["close"], pct_amount_sar(uid, equity), 0, 0, equity=equity,
                  stop=p["stop"], target1=p["target1"], target2=p["target2"])
    mc = sim.simulate([b.close for b in bars], p["entry"], p["stop"], p["target1"], p["target2"])
    if not mc:
        return None
    return {"symbol": sym, "price": ind["close"], "ind": ind, "verdict": v, "reason": reason, "plan": p, "mc": mc}


def mc_best(uid, ua, exclude=(), ttl=900):
    """Best US stock today by the simulated chance of reaching target 1 before the stop (cached 15 min)."""
    key = (uid, tuple(sorted(exclude)))
    hit = _mc_cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    equity = _equity(ua)
    best = None
    for sym, b in ua.daily_bars(alp.MARKET).items():
        if sym in exclude or len(b) < 30:
            continue
        r = mc_for(uid, sym, b, 0, equity)
        if not r or r["verdict"] == RED:
            continue
        if not best or r["mc"]["p_target1"] > best["mc"]["p_target1"]:
            best = r
    if best:
        try:
            live = ua.last_price(best["symbol"])
            if live > 0:
                best = mc_for(uid, best["symbol"], ua.daily_bars([best["symbol"]])[best["symbol"]], live, equity) or best
        except Exception:
            pass
    _mc_cache[key] = (time.time(), best)
    return best


def mc_lines(r, conf):
    mc = r["mc"]
    if r.get("verdict") == RED:
        return (f"🎲 نسبة النجاح (محاكاة 10,000 مسار): {mc['p_target1']}% بس ⚠️ الاتجاه سلبي، "
                "فما أعتمد عليها وما أدخل فيه")
    ok = mc["p_target1"] >= conf
    return (f"🎲 نسبة النجاح (محاكاة 10,000 مسار): {mc['p_target1']}% "
            f"{'✅ فوق' if ok else '⚠️ تحت'} ثقتك {conf:g}%\n"
            f"   يوصل الهدف الثاني: {mc['p_target2']}% | يضرب الوقف: {mc['p_stop']}% (خلال {mc['horizon_days']} أيام تداول)")


def stage_mc_draft(uid, r, equity):
    """Make the plan from a simulation result editable/buyable with the usual plan buttons."""
    p = r["plan"]
    new_draft(uid, r["symbol"], p["entry"], equity, r["price"])
    d = drafts[(uid, r["symbol"])]
    d["amount_sar"] = pct_amount_sar(uid, equity)
    return draft_plan(uid, r["symbol"])


def cmd_best(ctx):
    """«🎯 أفضل فرصة AI»: one stock for today with entry, targets, stop and the simulated success rate."""
    ua = user_alpaca(ctx)
    if not ua:
        return None
    ctx.reply(f"⏳ {BOT_NAME} يفحص {len(alp.MARKET)} سهم ويسوي محاكاة 10,000 مسار لكل واحد...")
    ctx.typing()
    try:
        r = mc_best(ctx.user_id, ua)
        equity = _equity(ua)
    except alp.AuthError:
        return keys_rejected(ctx)
    if not r:
        return "ما رجعت بيانات من Alpaca الحين، جرب بعد شوي."
    conf = conf_of(ctx.user_id)
    p = stage_mc_draft(ctx.user_id, r, equity)
    head = (f"🎯 أفضل فرصة AI اليوم: {r['symbol']}\n💵 سعره الحين: {both(r['price'])}\n{SEP}\n"
            f"{verdict_text(r['verdict'], r['reason'])}\n{mc_lines(r, conf)}")
    if r["mc"]["p_target1"] < conf:
        ctx.reply(head + f"\n{SEP}\n😐 لا تدخل اليوم: أفضل نسبة لقيتها أقل من ثقتك {conf:g}%.\n"
                  "⚠️ النسبة تقدير من حركة السهم الحقيقية، مو ضمان.",
                  buttons=[[("⚙️ إعدادات نسبي", "pct"), (f"📈 {r['symbol']}", f"stk:{r['symbol']}")]])
        return None
    opinion = ai_opinion(ctx, f"قيّم سهم {r['symbol']} كأفضل فرصة اليوم للمستخدم. " + AI_RULES,
                         {"indicators": r["ind"], "verdict": VERDICT_LABEL[r["verdict"]], "simulation": r["mc"],
                          "plan": p}, smart.stock_analysis(r["ind"], r["verdict"], p))
    ctx.reply(head + opinion + f"\n{SEP}\n" + plan_text(p) + "\n⚠️ النسبة تقدير من حركة السهم الحقيقية، مو ضمان.",
              buttons=[[("🤖 ادخل لي فيه تلقائي", f"pick:{r['symbol']}")]] + plan_buttons(r["symbol"]))
    return None


def cmd_top3(ctx):
    return best_opportunities(ctx, 3)


def cb_best(ctx, arg):
    return best_opportunities(ctx, 3) if arg == "3" else cmd_best(ctx)


def stock_list(uid):
    ua = trading.user_client(uid, mode_of(uid))
    held = []
    if ua:
        try:
            held = [p.symbol for p in ua.positions() if is_stock_symbol(p.symbol)]
        except Exception:
            pass
    return list(dict.fromkeys(held + alp.UNIVERSE))


def cmd_stocks(ctx):
    if not user_alpaca(ctx):
        return None
    syms = stock_list(ctx.user_id)
    rows = [[(s, f"stk:{s}") for s in syms[i:i + 4]] for i in range(0, len(syms), 4)]
    text = "📈 اختر سهم تشوف: اشتري ولا انتظر، وكم سهم وكم تدخل:"
    if ctx.callback:
        ctx.show(text, rows)
    else:
        ctx.reply(text, buttons=rows)


def cb_stock(ctx, sym):
    sym = sym.upper()
    if not is_stock_symbol(sym):
        return None
    ua = user_alpaca(ctx)
    if not ua:
        return None
    try:
        acct = ua.account()
        bars = ua.daily_bars([sym])
        price = ua.last_price(sym)
    except alp.AuthError:
        return keys_rejected(ctx)
    ind = alp.indicators(bars.get(sym, [])) if bars.get(sym) else None
    syms = stock_list(ctx.user_id)
    idx = syms.index(sym) if sym in syms else 0
    nav = [(f"◀ {syms[idx - 1]}", f"stk:{syms[idx - 1]}"),
           (f"{syms[(idx + 1) % len(syms)]} ▶", f"stk:{syms[(idx + 1) % len(syms)]}")]
    if not ind:
        ctx.show(f"ما فيه بيانات كافية لـ {sym} الحين.", [nav, [("📋 كل الأسهم", "stocks")]])
        return None
    ind["symbol"] = sym
    if price > 0:
        ind["close"] = price
    v, reason, p, block = stock_block(ctx.user_id, ind, float(acct.equity), price)
    ctx.show(f"({idx + 1}/{len(syms)}) " + block + f"\n{SEP}\n🤖 تحليل الذكاء الاصطناعي:\n"
             + smart.stock_analysis(ind, v, p) + f"\n{SEP}\n" + plan_text(p),
             [nav] + plan_buttons(sym) + [[("🤖 رأي AI", f"ais:{sym}"), ("📋 كل الأسهم", "stocks")]])
    return None


def cb_ai_stock(ctx, sym):
    sym = sym.upper()
    ua = user_alpaca(ctx)
    if not ua or not is_stock_symbol(sym):
        return None
    ctx.typing()
    try:
        bars = ua.daily_bars([sym])
        acct = ua.account()
    except alp.AuthError:
        return keys_rejected(ctx)
    ind = alp.indicators(bars.get(sym, [])) if bars.get(sym) else None
    if not ind:
        return f"ما فيه بيانات كافية لـ {sym}."
    ind["symbol"] = sym
    v, reason, buy_price = user_verdict(ctx.user_id, ind)
    p = draft_plan(ctx.user_id, sym) or user_plan(ctx.user_id, sym, ind["close"], float(acct.equity))
    return f"📈 {sym} - {VERDICT_LABEL[v]}" + ai_opinion(
        ctx, f"حلل سهم {sym} للمستخدم. " + AI_RULES,
        {"indicators": ind, "verdict": VERDICT_LABEL[v], "reason": reason, "plan": p},
        smart.stock_analysis(ind, v, p))


# ---------- editing a plan before buying ----------

def cb_draft_entry(ctx, sym):
    p = draft_plan(ctx.user_id, sym)
    if not p:
        return "افتح السهم من جديد (📈) عشان أجهز الخطة."
    market = drafts[(ctx.user_id, sym)].get("market") or p["entry"]
    pending[ctx.user_id] = {"kind": "entry", "symbol": sym, "ts": time.time()}
    rows = [[(f"{s:+g}% ({market * (1 + s / 100) * SAR_RATE:,.2f} ر.س)", f"dev:{sym}:{s}") for s in (-1, -2, -3)],
            [(f"{s:+g}% ({market * (1 + s / 100) * SAR_RATE:,.2f} ر.س)", f"dev:{sym}:{s}") for s in (-5, -7, -10)],
            [(f"السعر الحالي {market * SAR_RATE:,.2f} ر.س", f"dev:{sym}:0"), ("↩️ إلغاء", "cancel")]]
    ctx.reply(f"✏️ تعديل سعر الدخول لـ {sym}\nالحالي في الخطة: {both(p['entry'])}\nالسعر الحين: {both(market)}\n\n"
              "اختر من الأزرار، أو اكتب السعر الجديد بالريال (مثلاً 450):", buttons=rows)
    return None


def cb_draft_entry_value(ctx, arg):
    sym, _, step = arg.partition(":")
    d = drafts.get((ctx.user_id, sym))
    if not d:
        return "افتح السهم من جديد (📈) عشان أجهز الخطة."
    pending.pop(ctx.user_id, None)
    old = draft_plan(ctx.user_id, sym)
    market = d.get("market") or d["entry"]
    d["entry"] = round(market * (1 + float(step) / 100), 2)
    d["overrides"] = {}
    p = draft_plan(ctx.user_id, sym)
    confirm(ctx, f"تم تعديل سعر الدخول لـ {sym} من {both(old['entry'])} إلى {both(p['entry'])}\n"
                 f"وحسبت من جديد: {fmt_qty(p['qty'])} سهم بمبلغ {both(p['amount_usd'])}، "
                 f"الوقف {both(p['stop'])}، الأهداف {both(p['target1'])} و {both(p['target2'])}")
    show_draft(ctx, sym)
    return None


DRAFT_STEPS = {
    "stop": ["-2", "-1", "-0.5", "+0.5", "+1", "+2"],
    "target1": ["-2", "-1", "-0.5", "+0.5", "+1", "+2"],
    "target2": ["-3", "-2", "-1", "+1", "+2", "+3"],
    "qty": ["-10", "-1", "+1", "+10"],
    "amount": ["-50", "-25", "+25", "+50", "+100"],
}
FIELD_NAMES = {"stop": "وقف الخسارة", "target1": "الهدف الأول", "target2": "الهدف الثاني", "qty": "الكمية",
               "amount": "المبلغ"}


def _draft_label(field, st):
    if field == "qty":
        return f"{st} سهم"
    return f"{st}%"


def cb_draft_adj(ctx, arg):
    sym, _, field = arg.partition(":")
    p = draft_plan(ctx.user_id, sym)
    if not p or field not in DRAFT_STEPS:
        return "افتح السهم من جديد (📈) عشان أجهز الخطة."
    cur = {"qty": f"{fmt_qty(p['qty'])} سهم", "amount": both(p["amount_usd"])}.get(field) or both(p.get(field, 0))
    steps = DRAFT_STEPS[field]
    rows = [[(_draft_label(field, st), f"dav:{sym}:{field}:{st}") for st in steps[i:i + 3]]
            for i in range(0, len(steps), 3)]
    rows.append([("↩️ رجوع للخطة", f"dshow:{sym}")])
    ctx.show(f"{sym} - {FIELD_NAMES[field]}\nالحالي: {cur}\nاختر التعديل:", rows)
    return None


def cb_draft_adj_value(ctx, arg):
    parts = arg.split(":")
    if len(parts) != 3 or parts[1] not in DRAFT_STEPS or parts[2] not in DRAFT_STEPS[parts[1]]:
        return None
    sym, field, step = parts
    d = drafts.get((ctx.user_id, sym))
    p = draft_plan(ctx.user_id, sym)
    if not d or not p:
        return "افتح السهم من جديد (📈) عشان أجهز الخطة."
    s = float(step)
    if field == "qty":
        new = max(0.0, (int(p["qty"]) if p["qty"] >= 1 else 0) + s)
        old_shown, new_shown = f"{fmt_qty(p['qty'])} سهم", f"{fmt_qty(new)} سهم"
        d["overrides"]["qty"] = new
        d["amount_sar"] = None
    elif field == "amount":
        old_amount = p["amount_usd"] * SAR_RATE if p["amount_usd"] else (d.get("amount_sar") or 0)
        base = d.get("amount_sar") or float(storage.get_user(ctx.user_id)["trade_sar"])
        new_sar = max(10.0, base * (1 + s / 100))
        d["amount_sar"] = round(new_sar, 2)
        d["overrides"].pop("qty", None)
        np_ = draft_plan(ctx.user_id, sym)
        old_shown, new_shown = both(old_amount / SAR_RATE), both(np_["amount_usd"])
    else:
        old = p[field]
        new = round(old * (1 + s / 100), 2)
        if field == "stop" and new >= p["entry"]:
            ctx.reply("❌ الوقف لازم يكون تحت سعر الدخول.")
            return None
        if field == "target1" and (new <= p["entry"] or new >= p["target2"]):
            ctx.reply("❌ الهدف الأول لازم يكون فوق سعر الدخول وتحت الهدف الثاني.")
            return None
        if field == "target2" and new <= p["target1"]:
            ctx.reply("❌ الهدف الثاني لازم يكون فوق الهدف الأول.")
            return None
        d["overrides"][field] = new
        old_shown, new_shown = both(old), both(new)
    confirm(ctx, f"تم تغيير {FIELD_NAMES[field]} لـ {sym} من {old_shown} إلى {new_shown}")
    show_draft(ctx, sym)
    return None


def cb_draft_show(ctx, sym):
    show_draft(ctx, sym, new=False)
    return None


# ---------- buying from a plan ----------

def cb_buy(ctx, sym):
    sym = sym.upper()
    p = draft_plan(ctx.user_id, sym)
    if not p:
        return "افتح السهم من جديد (📈) عشان أجهز الخطة."
    mode = mode_of(ctx.user_id)
    if p["qty"] <= 0:
        ctx.reply(plan_text(p), buttons=[[("💵 المبلغ", f"da:{sym}:amount"), ("⚙️ الاعدادات", "settings")]])
        return None
    market = drafts[(ctx.user_id, sym)].get("market") or p["entry"]
    kind = "أمر شراء محدد (ينتظر السعر)" if p["entry"] < market * 0.999 else "شراء بسعر السوق"
    ctx.reply(f"🛒 تأكيد الشراء ({mode_name(mode)}) - {kind}\n\n{plan_text(p)}",
              buttons=[[(f"✅ نفذ {fmt_qty(p['qty'])} سهم", f"buyok:{sym}"), ("↩️ إلغاء", "noop")]])
    return None


def cb_buy_ok(ctx, sym):
    sym = sym.upper()
    p = draft_plan(ctx.user_id, sym)
    if not p:
        return "افتح السهم من جديد (📈) عشان أجهز الخطة."
    try:
        guarded_open(ctx.user_id, mode_of(ctx.user_id), p, "manual", notify,
                     market_price=drafts[(ctx.user_id, sym)].get("market"), reason="طلبك اليدوي حسب الخطة",
                     user_initiated=True)
    except alp.AuthError:
        return keys_rejected(ctx)
    except trading.TradeError as e:
        return f"❌ ما دخلت: {e}"
    drafts.pop((ctx.user_id, sym), None)
    ctx.reply("📂 تقدر تعدّل الصفقة من هنا:", buttons=[[("📂 صفقاتي", "trades"), ("📊 التقرير", "report")]])
    return None


def cb_noop(ctx, arg):
    return "تمام 👍"


# ---------- open trades: browse, edit with buttons, sell ----------

def trade_text(trade, price):
    qty = float(trade["qty"])
    entry = float(trade["entry_price"])
    pl = (price - entry) * qty if price else 0
    return (f"📂 صفقة #{trade['id']} - {trade['symbol']} ({mode_name(trade['mode'])}, "
            f"{'AUTO' if trade['source'] == 'auto' else 'يدوي'})\n"
            f"الكمية: {fmt_qty(qty)} سهم\n"
            f"الدخول: {both(entry)} | المبلغ: {both(entry * qty)}\n"
            f"السعر الحالي: {both(price) if price else '-'}\n"
            f"الربح/الخسارة الحين: {signed_both(pl)}"
            + (f" ({(price / entry - 1) * 100:+.2f}%)" if price and entry else "") + "\n"
            f"المحقق من بيع سابق: {signed_both(trade['realized_pnl'] or 0)}\n"
            f"🛑 وقف الخسارة: {both(trade['stop'])}{' (عند Alpaca)' if trade['stop_order_id'] else ' (يراقبه البوت)'}\n"
            f"🎯 الهدف الأول: {both(trade['target1'])}{' ✅ تحقق' if trade['t1_hit'] else ''}\n"
            f"🏁 الهدف الثاني: {both(trade['target2'])}")


def cmd_trades(ctx):
    mode = mode_of(ctx.user_id)
    trades = storage.open_trades(ctx.user_id, mode)
    if not trades:
        text = f"📂 ما عندك صفقات مفتوحة في {mode_name(mode)}."
        buttons = [[("🎯 أفضل فرصة", "best:1"), ("📈 الأسهم", "stocks")]]
    else:
        text = f"📂 صفقاتك المفتوحة ({mode_name(mode)}): {len(trades)}\nاختر صفقة:"
        buttons = [[(f"#{t['id']} {t['symbol']} - {fmt_qty(t['qty'])} سهم", f"trd:{t['id']}")] for t in trades]
    if ctx.callback:
        ctx.show(text, buttons)
    else:
        ctx.reply(text, buttons=buttons)


def cb_trade(ctx, arg):
    trade = storage.get_trade(int(arg), ctx.user_id) if arg.isdigit() else None
    if not trade or trade["status"] != "open":
        ctx.show("هذي الصفقة مقفلة أو مو موجودة.", [[("📂 صفقاتي", "trades")]])
        return None
    ua = trading.user_client(ctx.user_id, trade["mode"])
    price = 0
    try:
        price = ua.last_price(trade["symbol"]) if ua else 0
    except Exception:
        pass
    ids = [t["id"] for t in storage.open_trades(ctx.user_id, trade["mode"])]
    i = ids.index(trade["id"]) if trade["id"] in ids else 0
    nav = [("◀ السابقة", f"trd:{ids[i - 1]}"), ("التالية ▶", f"trd:{ids[(i + 1) % len(ids)]}")] if len(ids) > 1 else []
    tid = trade["id"]
    ctx.show(trade_text(trade, price), [
        nav,
        [("🛑 الوقف", f"adj:{tid}:stop"), ("🔢 الكمية", f"adj:{tid}:qty")],
        [("🎯 الهدف 1", f"adj:{tid}:target1"), ("🏁 الهدف 2", f"adj:{tid}:target2")],
        [("💸 بيع النص", f"sellh:{tid}"), ("💸 بيع الكل", f"sella:{tid}")],
        [("📂 كل الصفقات", "trades")],
    ])
    return None


ADJ_STEPS = {
    "stop": ["-2", "-1", "-0.5", "+0.5", "+1", "be"],
    "target1": ["-2", "-1", "-0.5", "+0.5", "+1", "+2"],
    "target2": ["-2", "-1", "+1", "+2", "+3", "+5"],
    "qty": ["-1", "-25p", "-50p"],
}


def _step_label(field, step):
    if step == "be":
        return "= سعر الدخول"
    if field == "qty":
        return {"-1": "-1 سهم", "-25p": "-25%", "-50p": "-50%"}[step]
    return f"{step}%"


def adj_menu(ctx, trade, field):
    tid = trade["id"]
    cur = f"{fmt_qty(trade['qty'])} سهم" if field == "qty" else both(trade[field])
    steps = ADJ_STEPS[field]
    rows = [[(_step_label(field, st), f"adjv:{tid}:{field}:{st}") for st in steps[i:i + 3]]
            for i in range(0, len(steps), 3)]
    rows.append([("✏️ اكتب رقم", f"ed:{tid}:{field}"), ("↩️ رجوع للصفقة", f"trd:{tid}")])
    note = "\n(تقليل الكمية يبيع الفرق بسعر السوق)" if field == "qty" else "\n(النسبة من القيمة الحالية)"
    ctx.show(f"{trade['symbol']} #{tid} - {FIELD_NAMES[field]}\nالحالي: {cur}{note}\nاختر التعديل:", rows)


def cb_adj(ctx, arg):
    tid, _, field = arg.partition(":")
    trade = storage.get_trade(int(tid), ctx.user_id) if tid.isdigit() else None
    if not trade or trade["status"] != "open" or field not in ADJ_STEPS:
        ctx.show("هذي الصفقة مقفلة أو مو موجودة.", [[("📂 صفقاتي", "trades")]])
        return None
    adj_menu(ctx, trade, field)
    return None


def cb_adj_value(ctx, arg):
    parts = arg.split(":")
    if len(parts) != 3 or not parts[0].isdigit() or parts[1] not in ADJ_STEPS or parts[2] not in ADJ_STEPS[parts[1]]:
        return None
    tid, field, step = int(parts[0]), parts[1], parts[2]
    trade = storage.get_trade(tid, ctx.user_id)
    if not trade or trade["status"] != "open":
        ctx.show("هذي الصفقة مقفلة أو مو موجودة.", [[("📂 صفقاتي", "trades")]])
        return None
    if field == "qty":
        qty = float(trade["qty"])
        if step == "-1":
            cut = 1 if qty > 1 else qty / 2
        else:
            cut = qty * (25 if step == "-25p" else 50) / 100
            cut = max(1, int(cut)) if trading.is_whole(qty) and qty >= 2 else round(cut, 4)
        new = round(qty - cut, 4)
        old_shown = f"{fmt_qty(qty)} سهم"
    else:
        old = float(trade[field])
        new = float(trade["entry_price"]) if step == "be" else round(old * (1 + float(step) / 100), 2)
        old_shown = both(old)
    try:
        trading.edit_trade(ctx.user_id, tid, field, new, notify)
    except (trading.TradeError, alp.AuthError) as e:
        ctx.reply(f"❌ ما تعدل: {e}")
        return None
    trade = storage.get_trade(tid, ctx.user_id)
    if trade and trade["status"] == "open":
        adj_menu(ctx, trade, field)
    new_shown = f"{fmt_qty(new)} سهم" if field == "qty" else both(new)
    confirm(ctx, f"تم تغيير {FIELD_NAMES[field]} لـ {trade['symbol'] if trade else ''} #{tid} "
                 f"من {old_shown} إلى {new_shown}")
    return None


def cb_edit_typed(ctx, arg):
    tid, _, field = arg.partition(":")
    trade = storage.get_trade(int(tid), ctx.user_id) if tid.isdigit() else None
    if not trade or trade["status"] != "open" or field not in EDIT_FIELDS:
        return "هذي الصفقة مقفلة أو مو موجودة."
    pending[ctx.user_id] = {"kind": "edit", "trade_id": trade["id"], "field": field, "ts": time.time()}
    ctx.reply(f"✏️ {trade['symbol']} #{trade['id']}: اكتب {EDIT_FIELDS[field]}", buttons=[[("↩️ إلغاء", "cancel")]])
    return None


def _sell_trade(ctx, arg, half):
    trade = storage.get_trade(int(arg), ctx.user_id) if arg.isdigit() else None
    if not trade or trade["status"] != "open":
        return "هذي الصفقة مقفلة أو مو موجودة."
    q = float(trade["qty"])
    qty = (q // 2 if q >= 2 and trading.is_whole(q) else round(q / 2, 4)) if half else None
    shown = fmt_qty(qty) if qty else fmt_qty(q)
    ctx.show(f"متأكد تبيع {shown} سهم من {trade['symbol']} #{trade['id']} بسعر السوق؟",
             [[("✅ بيع", f"sellok:{trade['id']}:{'h' if half else 'a'}"), ("↩️ لا", f"trd:{trade['id']}")]])
    return None


def cb_sell_half(ctx, arg):
    return _sell_trade(ctx, arg, True)


def cb_sell_all(ctx, arg):
    return _sell_trade(ctx, arg, False)


def cb_sell_ok(ctx, arg):
    tid, _, part = arg.partition(":")
    if not tid.isdigit():
        return None
    trade = storage.get_trade(int(tid), ctx.user_id)
    if not trade or trade["status"] != "open":
        return "هذي الصفقة مقفلة أو مو موجودة."
    q = float(trade["qty"])
    qty = (q // 2 if q >= 2 and trading.is_whole(q) else round(q / 2, 4)) if part == "h" else None
    try:
        trading.close_trade(ctx.user_id, int(tid), "manual", notify, qty=qty)
    except (trading.TradeError, alp.AuthError) as e:
        return f"❌ ما بعت: {e}"
    return None


# ---------- سليمان: full auto for beginners, best stock today, falling stocks ----------

BOT_NAME = "سليمان"
MAX_TRADE_PCT = 5.0      # never more than 5% of the balance in one trade (full auto)
DAY_LOSS_PCT = 2.0       # -2% in a day: stop until tomorrow
WEEK_LOSS_PCT = 10.0     # -10% in a week: switch full auto off
PAPER_WEEK = 7 * 86400   # the first week of full auto must be on Paper
PROPOSAL_DELAY = 120     # seconds the user has to edit/stop an automatic entry
BEST_TTL = 3600          # «أفضل سهم اليوم» refreshes every hour
CONF_MIN = 70

proposals = {}           # user id -> {"symbol", "due", "source", "when_open"}
_best_cache = {}         # user id -> (time, pick)


def name_of(uid, ctx=None):
    u = storage.get_user(uid) or {}
    return u.get("nickname") or (ctx.first_name if ctx else None) or u.get("first_name") or "صديقي"


def _blocked_today(u):
    today = _today()
    return {x.split(":")[0] for x in (u.get("blocked_symbols") or "").split(",") if x.endswith(":" + today)}


def block_today(uid, sym):
    u = storage.get_user(uid)
    today = _today()
    keep = [x for x in (u.get("blocked_symbols") or "").split(",") if x.endswith(":" + today)]
    storage.set_setting(uid, "blocked_symbols", ",".join(keep + [f"{sym}:{today}"]))


def _midnight_utc_tomorrow():
    now = time.time()
    return now - now % 86400 + 86400


def full_auto_view(uid):
    u = storage.get_user(uid)
    on = bool(u["full_auto"])
    mode = u["mode"]
    paused = float(u["auto_paused_until"] or 0) > time.time()
    since = u["full_auto_since"]
    week_left = max(0, PAPER_WEEK - (time.time() - since)) if since else PAPER_WEEK
    lines = [f"🤖 تداول تلقائي كامل - {'✅ شغال' if on else '⏸️ موقف'}",
             f"الوضع: {mode_word(mode)}", SEP,
             f"أنا {BOT_NAME} 👋 لما تشغلني، أنا أختار السهم، وأقرر متى أشتري ومتى أبيع وكم أدخل.",
             "أنت ما تسوي شي، بس يوصلك: دخلت سهم كذا، ربحت كذا ر.س، ورصيدك الحين كذا ر.س.", SEP,
             "🛡️ حماية فلوسك:",
             f"• أدخل بـ {float(u['trade_pct']):g}% من رصيدك في الصفقة (نسبة الدخول حقتك)",
             f"• ما أشتري إلا إذا نسبة النجاح من محاكاة 10,000 فوق ثقتك {float(u['conf_min']):g}%",
             f"• لو خسرت {float(u['day_stop_pct']):g}% في يوم، أوقف لين بكرة",
             f"• لو خسرت {float(u['week_stop_pct']):g}% في أسبوع، أوقف كلياً حماية لراس مالك",
             "• أبيع لحالي على الهدف الأول والثاني ووقف الخسارة، وتقدر توقفني بكلمة «وقف التداول»",
             "• أول أسبوع تجريبي على Paper، وما أحول لـ Live من نفسي أبداً"]
    if on and since and mode == "paper" and week_left > 0:
        lines.append(f"⏳ باقي على نهاية الأسبوع التجريبي: {int(week_left // 86400)} يوم")
    if paused:
        until = datetime.fromtimestamp(float(u["auto_paused_until"]), timezone.utc).astimezone(
            __import__("zoneinfo").ZoneInfo("Asia/Riyadh")).strftime("%H:%M")
        lines.append(f"⏸️ موقف الدخول مؤقتاً لين الساعة {until} (بتوقيت السعودية)")
    rows = [[("⏸️ أوقف التداول التلقائي", "fa:off") if on else ("▶️ شغّل التداول التلقائي الكامل", "fa:on")]]
    if on:
        rows.append([("⏸️ انتظر ساعة", "fa:pause1h"), ("⏸️ لا تدخل اليوم", "fa:pausetoday")])
        if paused:
            rows.append([("▶️ كمل الحين", "fa:resume")])
    rows.append([("💵 المبلغ", "set:trade_sar"), ("📉 نسبة الدخول", "set:buy_dip_pct")])
    rows.append([("🛑 الوقف", "set:sl_pct"), ("📈 الربح", "set:tp_pct")])
    rows.append([("📂 صفقاتي", "trades"), ("🏆 أفضل سهم اليوم", "today:show")])
    rows.append([("⚙️ إعدادات نسبي", "pct")])
    return "\n".join(lines), rows


def cmd_full_auto(ctx):
    if not user_alpaca(ctx):
        return None
    text, rows = full_auto_view(ctx.user_id)
    ctx.reply(text, buttons=rows)
    return None


def cb_full_auto(ctx, arg):
    uid = ctx.user_id
    u = storage.get_user(uid)
    name = name_of(uid, ctx)
    if arg == "on":
        mode = u["mode"]
        since = u["full_auto_since"]
        if mode == "live" and (not since or time.time() - since < PAPER_WEEK):
            ctx.reply(f"🧪 {name}، أول أسبوع لازم يكون تجريبي على Paper عشان تشوف النتيجة بدون مخاطرة.\n"
                      "بدّل الوضع لـ Paper وشغلني من هناك.", buttons=[[("🧪 بدّل لـ Paper", "mode:paper")]])
            return None
        if not storage.has_keys(uid, mode):
            ctx.reply(not_linked_text(mode), buttons=[[("🔗 اربط الحين", f"link:{mode}")]])
            return None
        storage.set_setting(uid, "full_auto", 1)
        storage.set_setting(uid, "auto_trade", 1)
        storage.set_setting(uid, "auto_paused_until", 0)
        if not since:
            storage.set_setting(uid, "full_auto_since", time.time())
        print(f"fullauto: user {uid} ON ({mode})")
        confirm(ctx, f"تمام {name}! شغلت التداول التلقائي الكامل ({mode_name(mode)}) 🤖\n"
                     f"من الحين أنا أدور الفرص وأدخل وأطلع عنك، وأرسل لك كل شي أول بأول.\n"
                     f"قبل كل دخول أعطيك دقيقتين تعدّل أو توقفني لو تبي.")
    elif arg == "off":
        storage.set_setting(uid, "full_auto", 0)
        storage.set_setting(uid, "auto_trade", 0)
        proposals.pop(uid, None)
        print(f"fullauto: user {uid} OFF")
        confirm(ctx, f"تم {name}، وقفت التداول التلقائي. الصفقات المفتوحة يبقى وقف الخسارة حقها شغال.")
    elif arg == "pause1h":
        storage.set_setting(uid, "auto_paused_until", time.time() + 3600)
        proposals.pop(uid, None)
        confirm(ctx, "تمام، ما بدخل أي صفقة جديدة لمدة ساعة. الصفقات المفتوحة أكمل إدارتها.")
    elif arg == "pausetoday":
        storage.set_setting(uid, "auto_paused_until", _midnight_utc_tomorrow())
        proposals.pop(uid, None)
        confirm(ctx, "تمام، ما بدخل أي صفقة جديدة اليوم. بكرة أرجع أشتغل.")
    elif arg == "resume":
        storage.set_setting(uid, "auto_paused_until", 0)
        confirm(ctx, "رجعت أدور فرص الحين 👀")
    text, rows = full_auto_view(uid)
    ctx.show(text, rows) if ctx.callback else ctx.reply(text, buttons=rows)
    return None


def _equity(ua):
    try:
        return float(ua.account().equity)
    except Exception:
        return 0.0


def conf_of(uid):
    return float((storage.get_user(uid) or {}).get("conf_min") or CONF_MIN)


def capped_amount_sar(uid, equity):
    """Full auto: the user's «نسبة الدخول» of the balance. Otherwise the fixed amount from settings."""
    u = storage.get_user(uid)
    if u["full_auto"] and equity:
        return equity * float(u["trade_pct"]) / 100 * SAR_RATE
    return float(u["trade_sar"])


def pct_amount_sar(uid, equity):
    """Amount from «نسبة الدخول» (used by أفضل فرصة AI and سليمان)."""
    u = storage.get_user(uid)
    return equity * float(u["trade_pct"]) / 100 * SAR_RATE if equity else float(u["trade_sar"])


def make_proposal(uid, sym, entry, equity, market, why, conf=None, delay=PROPOSAL_DELAY, source="auto",
                  overrides=None):
    """Prepare an automatic entry the user can edit or stop; it runs by itself after `delay` seconds."""
    new_draft(uid, sym, entry, equity, market, overrides)
    drafts[(uid, sym)]["amount_sar"] = capped_amount_sar(uid, equity)
    proposals[uid] = {"symbol": sym, "due": time.time() + delay, "source": source, "why": why}
    p = draft_plan(uid, sym)
    conf_txt = f"\n🎯 نسبة الثقة: {conf}%" if conf is not None else ""
    mins = max(1, delay // 60)
    notify(uid,
           f"🤖 {BOT_NAME}: لقيت فرصة يا {name_of(uid)}!\n"
           f"بدخل سهم {sym} بعد {mins} دقيقة لو ما قلت لي شي.\nليش: {why}{conf_txt}\n{SEP}\n" + plan_text(p),
           buttons=plan_buttons(sym) + [[("✅ ادخل الحين", f"pgo:{sym}"), ("⏸️ انتظر ساعة", "fa:pause1h")],
                                        [("🔄 غير السهم", f"pskip:{sym}"), ("❌ لا تدخل", f"pno:{sym}")]])


def execute_proposal(uid, user_initiated=False):
    prop = proposals.pop(uid, None)
    if not prop:
        return
    sym = prop["symbol"]
    p = draft_plan(uid, sym)
    if not p:
        return
    mode = mode_of(uid)
    try:
        guarded_open(uid, mode, p, prop["source"], notify, market_price=drafts[(uid, sym)].get("market"),
                     reason=prop.get("why") or "فرصة من سليمان حسب نسبك", user_initiated=user_initiated)
        drafts.pop((uid, sym), None)
    except trading.TradeError as e:
        msg = str(e)
        if ("منعت" in msg or ALERT_ONLY in msg or "موقوف" in msg or "سقف المخاطرة" in msg):
            return  # the gate/halt/risk-cap already told the user why
        if "مقفل" in str(e):
            prop["due"] = time.time() + 60
            proposals[uid] = prop  # wait for the market to open
            return
        notify(uid, f"🤖 {BOT_NAME}: ما قدرت أدخل {sym}: {e}")
    except alp.AuthError:
        notify(uid, "❌ Alpaca رفض مفاتيحك، اربط من جديد.")


def run_proposals_once():
    for uid, prop in list(proposals.items()):
        if time.time() >= prop["due"]:
            try:
                execute_proposal(uid)
            except Exception as e:
                print(f"proposals: user {uid}: {type(e).__name__}: {e}")


def cb_prop_go(ctx, sym):
    prop = proposals.get(ctx.user_id)
    if not prop or prop["symbol"] != sym:
        proposals[ctx.user_id] = {"symbol": sym, "due": 0, "source": "auto"}
    proposals[ctx.user_id]["due"] = 0
    execute_proposal(ctx.user_id, user_initiated=True)   # المستخدم ضغط «ادخل الحين»
    return None


def cb_prop_skip(ctx, sym):
    proposals.pop(ctx.user_id, None)
    block_today(ctx.user_id, sym)
    confirm(ctx, f"تمام، ما بدخل {sym} اليوم. بدور لك سهم ثاني 🔎")
    threading.Thread(target=lambda: _safe(full_auto_user, ctx.user_id), daemon=True).start()
    return None


def cb_prop_no(ctx, sym):
    proposals.pop(ctx.user_id, None)
    block_today(ctx.user_id, sym)
    confirm(ctx, f"تمام، ألغيت الدخول في {sym}. لو تبي أوقف الدخول كله اضغط «⏸️ انتظر ساعة» أو «لا تدخل اليوم».")
    return None


def _safe(fn, *a):
    try:
        fn(*a)
    except Exception as e:
        print(f"{fn.__name__}: {type(e).__name__}: {e}")


def protection_check(uid, ua, u, equity):
    """Daily -2% -> pause until tomorrow; weekly -10% -> full auto off. Returns True if entries may continue."""
    if not equity:
        return False
    mode = u["mode"]
    name = name_of(uid)
    day_loss = trading.realized_loss_today_usd(uid, mode)
    week = storage.closed_trades(uid, mode, since=time.time() - 7 * 86400)
    week_pnl = sum(float(t["realized_pnl"] or 0) for t in week)
    week_pct, day_pct = float(u["week_stop_pct"]), float(u["day_stop_pct"])
    if week_pnl < 0 and -week_pnl >= equity * week_pct / 100:
        storage.set_setting(uid, "full_auto", 0)
        storage.set_setting(uid, "auto_trade", 0)
        notify(uid, f"🛡️ {name}، وقفت التداول التلقائي حماية لراس مالك.\n"
                    f"خسارة الأسبوع {signed_both(week_pnl)} وصلت {week_pct:g}% من رصيدك.\n"
                    "الصفقات المفتوحة يبقى وقفها شغال. لما تبي ترجع شغلني من «🤖 تداول تلقائي كامل».")
        return False
    if discipline.losses_in_a_row_today(uid, mode) >= 2:
        key = f"cb2:{_today()}"
        if not storage.signal_sent_recently(uid, key, 86400):
            storage.mark_signal(uid, key)
            notify(uid, f"🛑 {name}، خسرنا مرتين ورا بعض اليوم، فوقفت التداول لين بكرة. نرتاح ونرجع أقوى 💪")
        return False
    if day_loss >= equity * day_pct / 100:
        storage.set_setting(uid, "auto_paused_until", _midnight_utc_tomorrow())
        notify(uid, f"🛡️ {name}، خسرنا اليوم {both(day_loss)} ({day_pct:g}% من رصيدك)، "
                    "فوقفت الدخول لين بكرة. لا تزعل، بكرة نعوضها إن شاء الله 💪")
        return False
    return True


# ===== محرك الاتجاه الجديد: يستبدل بوابة المونتي كارلو الميتة =====
# الدخول: اختراق أعلى قمة 50 يوم في اتجاه صاعد مؤكد + سوق عام صاعد + استبعاد الأسهم عالية التذبذب.
# الخروج (وقف متحرك 4×ATR) يُدار في trading.manage_user لصفقات المصدر "auto-trend" فقط.
def _sma_tail(vals, n):
    return sum(vals[-n:]) / n if len(vals) >= n else None


def _regime_bull(bars_map):
    """السوق العام صاعد: مؤشر متساوي الوزن للأسهم فوق متوسط 200 يوم."""
    series = [[float(b.close) for b in bb] for bb in bars_map.values() if len(bb) >= 200]
    if len(series) < 5:
        return False
    m = min(len(s) for s in series)
    arr = [s[-m:] for s in series]
    idx = [1.0]
    for t in range(1, m):
        rr = sum(s[t] / s[t - 1] - 1 for s in arr) / len(arr)
        idx.append(idx[-1] * (1 + rr))
    s200 = _sma_tail(idx, 200)
    return s200 is not None and idx[-1] > s200


def trend_best(uid, ua, exclude=()):
    """أفضل مرشّح حسب محرك الاتجاه، أو None لو السوق هابط أو ما فيه مرشّح.
    نفس منطق الباك تست المثبّت (+7.89%)."""
    bars_map = ua.daily_bars(alp.MARKET, days=400)
    if not bars_map or not _regime_bull(bars_map):
        return None
    inds, vols = {}, []
    for s, b in bars_map.items():
        if len(b) < 200:
            continue
        ind = alp.indicators(b)
        if ind:
            inds[s] = ind
            vols.append((s, ind["volatility_20d_pct"]))
    hivol = set(s for s, _ in sorted(vols, key=lambda x: -x[1])[:10])  # فلتر التذبذب: استبعاد أعلى 10
    best = None
    for s, ind in inds.items():
        if s in exclude or s in hivol:
            continue
        atr = ind.get("atr14")
        if not atr:
            continue
        closes = [float(x.close) for x in bars_map[s]]
        s200 = _sma_tail(closes, 200)
        s50 = ind["sma50"]
        price = ind["close"]
        if s200 is None or s50 is None or price <= 0:
            continue
        if atr / price > 0.025:                        # فلتر التذبذب لكل سهم
            continue
        if not (price > s200 and s50 > s200):          # اتجاه صاعد مؤكد
            continue
        if price < max(closes[-50:]) - 1e-9:           # اختراق أعلى قمة 50 يوم
            continue
        mom = closes[-1] / closes[-50] - 1
        if best is None or mom > best["mom"]:
            best = {"symbol": s, "price": price, "atr": atr, "mom": mom}
    return best


def full_auto_user(uid):
    u = storage.get_user(uid)
    if not u or not u["full_auto"]:
        return
    mode = u["mode"]
    ua = trading.user_client(uid, mode)
    if not ua or uid in proposals:
        return
    if float(u["auto_paused_until"] or 0) > time.time():
        return
    if not ua.clock().is_open:
        return
    equity = _equity(ua)
    if not protection_check(uid, ua, u, equity):
        return
    open_now = storage.open_trades(uid, mode)
    if len(open_now) >= int(u["max_open"]):
        return
    held = {p.symbol for p in ua.positions()}
    busy = held | {t["symbol"] for t in open_now} | {t["symbol"] for t in storage.pending_entries(uid)}
    best = trend_best(uid, ua, exclude=busy | _blocked_today(u))
    if not best:
        return
    sym = best["symbol"]
    price = best["price"]
    atr = best["atr"]
    stop = round(price - 3 * atr, 2)              # وقف ابتدائي 3×ATR، يتبع بعدها القمة بـ4×ATR
    why = f"اختراق أعلى قمة 50 يوم في اتجاه صاعد (زخم {best['mom'] * 100:+.1f}%)، والسوق العام صاعد"
    print(f"fullauto(trend): user {uid} proposing {sym} mom={best['mom']:.3f} atr={atr}")
    make_proposal(uid, sym, price, equity, price, why, source="auto-trend",
                  overrides={"stop": stop,
                             "target1": round(price + 6 * atr, 2),
                             "target2": round(price + 8 * atr, 2)})


# ----- 🏆 أفضل سهم اليوم -----

def best_pick_for(uid, ua, refresh=False):
    cached = _best_cache.get(uid)
    if cached and not refresh and time.time() - cached[0] < BEST_TTL:
        return cached[1], cached[0]
    u = storage.get_user(uid)
    pick = picks.best_today(ua, float(u["buy_dip_pct"]))
    _best_cache[uid] = (time.time(), pick)
    return pick, _best_cache[uid][0]


def cmd_today(ctx, refresh=False):
    ua = user_alpaca(ctx)
    if not ua:
        return None
    ctx.reply(f"⏳ {BOT_NAME} يفحص {len(alp.MARKET)} سهم من السوق...")
    ctx.typing()
    try:
        pick, ts = best_pick_for(ctx.user_id, ua, refresh)
        equity = _equity(ua)
    except alp.AuthError:
        return keys_rejected(ctx)
    if not pick:
        return "ما رجعت بيانات من Alpaca الحين، جرب بعد شوي."
    ind = pick["ind"]
    sym = ind["symbol"]
    try:
        price = ua.last_price(sym) or ind["close"]
    except Exception:
        price = ind["close"]
    updated = datetime.fromtimestamp(ts, timezone.utc).astimezone(
        __import__("zoneinfo").ZoneInfo("Asia/Riyadh")).strftime("%H:%M")
    if pick["confidence"] < conf_of(ctx.user_id):
        ctx.reply(f"🏆 أفضل سهم اليوم\n{SEP}\n😐 اليوم ما فيه سهم قوي، لا تدخل.\n"
                  f"أقرب واحد: {sym} بسعر {both(price)} ونسبة ثقة {pick['confidence']}% (أقل من {conf_of(ctx.user_id):g}%).\n"
                  f"{SEP}\nآخر تحديث: {updated} (يتحدث كل ساعة)",
                  buttons=[[("🔄 حدّث الحين", "today:refresh"), (f"📈 {sym}", f"stk:{sym}")]])
        return None
    new_draft(ctx.user_id, sym, price, equity, price)
    drafts[(ctx.user_id, sym)]["amount_sar"] = capped_amount_sar(ctx.user_id, equity)
    p = draft_plan(ctx.user_id, sym)
    exp_usd = price * pick["expected_pct"] / 100
    text = (f"🏆 أفضل سهم اليوم: {sym}\n"
            f"💵 سعره الحين: {both(price)}\n{SEP}\n"
            f"ليش هو الأفضل: {picks.why_best(pick)}\n"
            f"📈 المتوقع اليوم (تقدير): +{both(exp_usd)} للسهم (+{pick['expected_pct']:.2f}%)"
            + (f" ← على كميتك تقريباً +{both(exp_usd * p['qty'])}" if p["qty"] else "") + "\n"
            f"🎯 نسبة الثقة: {pick['confidence']}%\n"
            f"{VERDICT_LABEL[pick['verdict']]}")
    opinion = ai_opinion(ctx, f"قيّم سهم {sym} كأفضل سهم لليوم للمستخدم المبتدئ، بكلام بسيط. " + AI_RULES,
                         {"indicators": ind, "confidence": pick["confidence"], "plan": p},
                         smart.stock_analysis(ind, pick["verdict"], p))
    ctx.reply(text + opinion + f"\n{SEP}\n" + plan_text(p) +
              f"\n{SEP}\n⚠️ التوقع تقدير من حركة السعر، مو مضمون.\nآخر تحديث: {updated} (يتحدث كل ساعة)",
              buttons=[[("🤖 ادخل لي فيه تلقائي", f"pick:{sym}")]] + plan_buttons(sym)
              + [[("🔄 حدّث الحين", "today:refresh")]])
    return None


def cb_today(ctx, arg):
    return cmd_today(ctx, refresh=(arg == "refresh"))


def cb_pick(ctx, sym):
    """«🤖 ادخل لي فيه تلقائي»: the bot enters now (or at the open) and sells by itself at the targets/stop."""
    ua = user_alpaca(ctx)
    if not ua or not is_stock_symbol(sym):
        return None
    try:
        equity = _equity(ua)
        price = ua.last_price(sym)
    except alp.AuthError:
        return keys_rejected(ctx)
    if not draft_plan(ctx.user_id, sym):
        new_draft(ctx.user_id, sym, price, equity, price)
        drafts[(ctx.user_id, sym)]["amount_sar"] = capped_amount_sar(ctx.user_id, equity)
    proposals[ctx.user_id] = {"symbol": sym, "due": 0, "source": "autopick"}
    open_now = ua.clock().is_open
    p = draft_plan(ctx.user_id, sym)
    if not open_now and p["entry"] >= price * 0.999:
        ctx.reply(f"👍 تمام، السوق مقفل الحين. بدخل لك {sym} أول ما يفتح، وأبيع لحالي على الأهداف والوقف.\n"
                  "تقدر تعدّل السعر والوقف والهدف قبلها من الأزرار.", buttons=plan_buttons(sym))
        return None
    execute_proposal(ctx.user_id, user_initiated=True)   # المستخدم ضغط «ادخل لي فيه»
    return None


# ----- 📉 سهم نازل اشتري الحين -----

ACTION_TEXT = {"now": "🟢 اشتري الحين", "wait": "🟡 انتظر", "no": "🔴 لا تشتري، بيكمل نزول"}


def dip_block(ctx, d, equity, ua):
    ind = d["ind"]
    sym = d["symbol"]
    drop_usd = d["prev"] - d["now"]
    entry = d["now"] if d["action"] == "now" else round(d["now"] * 0.99, 2)
    new_draft(ctx.user_id, sym, entry, equity, d["now"])
    drafts[(ctx.user_id, sym)]["amount_sar"] = capped_amount_sar(ctx.user_id, equity)
    p = draft_plan(ctx.user_id, sym)
    rise = "إيه، ممكن يرتفع" if d["action"] != "no" else "لا، الأغلب يكمل نزول"
    when = {"now": "الحين", "wait": f"انتظر لين ينزل لـ {both(entry)} (أمر محدد)", "no": "لا تشتري"}[d["action"]]
    news = news_source.get_news(sym, 24, 2)
    head = (f"📉 {sym}\n"
            f"نزل {d['label']}: -{both(drop_usd)} ({d['change_pct']:.2f}%)\n"
            f"💵 سعره الحين: {both(d['now'])}\n{SEP}\n"
            f"{ACTION_TEXT[d['action']]}\n"
            f"هل بيرتفع؟ {rise}\n"
            f"ليش: {d['why']}\n"
            f"📊 نسبة توقع الارتفاع: {d['prob']}%\n"
            + (f"📈 كم تتوقع يرتفع: +{both(d['expected_usd'])} (+{d['expected_pct']:.2f}%)\n" if d["action"] != "no"
               else "📈 كم تتوقع يرتفع: ما أتوقع ارتفاع قريب\n")
            + f"⏰ متى تشتري: {when}")
    if news:
        head += "\n📰 آخر خبر: " + translate.arabic_title(news[0], sym)
    opinion = ""
    if ai.enabled():
        opinion = ai_opinion(ctx, f"سهم {sym} نزل {d['change_pct']:.1f}%. هل النزول خوف مؤقت ولا الشركة فيها مشكلة؟ "
                                  "قول رأيك بكلام بسيط للمبتدئ، واعتمد على الأخبار والأرقام. " + AI_RULES,
                             {"drop": d, "indicators": ind, "news": news, "plan": p}, d["why"])
    buttons = ([[("🤖 ادخل لي فيه تلقائي", f"pick:{sym}")]] if d["action"] != "no" else []) + plan_buttons(sym)
    ctx.reply(head + opinion + (f"\n{SEP}\n" + plan_text(p) if d["action"] != "no" else ""), buttons=buttons)


def cmd_dip(ctx):
    ua = user_alpaca(ctx)
    if not ua:
        return None
    ctx.reply(f"⏳ {BOT_NAME} يدور الأسهم اللي نزلت كثير...")
    ctx.typing()
    try:
        cands = picks.dip_candidates(ua)
        equity = _equity(ua)
    except alp.AuthError:
        return keys_rejected(ctx)
    if not cands:
        return "👍 ما فيه أسهم كبيرة نازلة كثير الحين (أكثر من 2%). أرسل لك تنبيه لو سهم قوي نزل فجأة."
    ctx.reply(f"📉 أفضل {min(3, len(cands))} أسهم نازلة ممكن ترتفع")
    for d in cands[:3]:
        dip_block(ctx, d, equity, ua)
    ctx.reply("⚠️ التوقعات تقدير من حركة السعر والحجم، مو مضمونة.")
    return None


def dip_alerts_once():
    """A strong stock suddenly down more than 5% today -> «تبي ادخل لك فيه؟» (once per stock per day)."""
    users = [uid for uid in storage.linked_user_ids() if (storage.get_user(uid) or {}).get("notify_on", 1)]
    if not users:
        return
    ua = trading.user_client(users[0], mode_of(users[0])) or trading.user_client(users[0], "paper")
    if not ua or not ua.clock().is_open:
        return
    strong = [d for d in picks.dip_candidates(ua, min_drop=5.0) if d["healthy"] and d["kind"] != "crash"
              and d["label"] == "اليوم"]
    for d in strong[:3]:
        for uid in users:
            key = f"dipalert:{d['symbol']}:{_today()}"
            if storage.signal_sent_recently(uid, key, 86400):
                continue
            storage.mark_signal(uid, key)
            notify(uid, f"📉 {name_of(uid)}، سهم {d['symbol']} نزل فجأة {d['change_pct']:.1f}% "
                        f"(-{both(d['prev'] - d['now'])})\nسعره الحين: {both(d['now'])}\n"
                        f"سهم قوي ونزوله يشبه خوف مؤقت (نسبة توقع الارتفاع {d['prob']}%).\nتبي ادخل لك فيه؟",
                   buttons=[[("✅ نعم ادخل", f"pick:{d['symbol']}"), ("❌ لا", "noop")]])


# ----- daily messages: morning report 9:00 KSA, market open, market close -----

_market_state = {"open": None}


def _yesterday_pnl(uid, mode):
    now = time.time()
    start_today = now - now % 86400
    return sum(float(t["realized_pnl"] or 0) for t in storage.closed_trades(uid, mode, since=start_today - 86400)
               if (t["closed_at"] or 0) < start_today)


def morning_once():
    riyadh = datetime.now(__import__("zoneinfo").ZoneInfo("Asia/Riyadh"))
    if riyadh.hour != 9 or storage.get_app_setting(f"morning:{riyadh.date()}"):
        return
    storage.set_app_setting(f"morning:{riyadh.date()}", "1")
    for uid in storage.linked_user_ids():
        u = storage.get_user(uid)
        if not u["notify_on"]:
            continue
        ua = trading.user_client(uid, u["mode"])
        if not ua:
            continue
        try:
            y = _yesterday_pnl(uid, u["mode"])
            bal = _equity(ua)
            pick, _ = best_pick_for(uid, ua, refresh=True)
        except Exception as e:
            print(f"morning: user {uid}: {type(e).__name__}")
            continue
        if y > 0:
            ytxt = f"أمس ربحت {signed_both(y)} 🎉"
        elif y < 0:
            ytxt = f"أمس خسرنا {signed_both(y)}، لا تزعل بنعوضها 💪"
        else:
            ytxt = "أمس ما قفلنا صفقات"
        try:
            text = morning_news_text(uid, ua)
        except Exception as e:
            print(f"morning news: user {uid}: {type(e).__name__}")
            text = f"☀️ صباح الخير {name_of(uid)}!\n{ytxt}\n💼 رصيدك: {both(bal)}"
        notify(uid, text, buttons=[[("🏆 أفضل سهم اليوم", "today:show")]])


def market_events_once():
    users = storage.linked_user_ids()
    if not users:
        return
    ua = trading.user_client(users[0], mode_of(users[0])) or trading.user_client(users[0], "paper")
    if not ua:
        return
    is_open = bool(ua.clock().is_open)
    was = _market_state["open"]
    _market_state["open"] = is_open
    today = _today()
    if is_open and was is not True and not storage.get_app_setting(f"open:{today}"):
        storage.set_app_setting(f"open:{today}", "1")
        for uid in users:
            u = storage.get_user(uid)
            if not u["notify_on"]:
                continue
            uua = trading.user_client(uid, u["mode"])
            pick = None
            try:
                pick, _ = best_pick_for(uid, uua) if uua else (None, 0)
            except Exception:
                pass
            chance = (f"اليوم فيه فرصة: {pick['ind']['symbol']} (ثقة {pick['confidence']}%)"
                      if pick and pick["confidence"] >= CONF_MIN else "للحين ما فيه فرصة قوية، بتابع لك")
            notify(uid, f"🔔 هلا {name_of(uid)}، السوق فتح!\n{chance}"
                        + ("\n🤖 التداول التلقائي شغال، أنا أتابع عنك." if u["full_auto"] else ""),
                   buttons=[[("🏆 أفضل سهم اليوم", "today:show")]])
    if was is True and not is_open and not storage.get_app_setting(f"close:{today}"):
        storage.set_app_setting(f"close:{today}", "1")
        start = time.time() - time.time() % 86400
        for uid in users:
            u = storage.get_user(uid)
            if not u["notify_on"]:
                continue
            uua = trading.user_client(uid, u["mode"])
            closed = storage.closed_trades(uid, u["mode"], since=start)
            pnl = sum(float(t["realized_pnl"] or 0) for t in closed)
            open_n = len(storage.open_trades(uid, u["mode"]))
            mood = "يوم حلو 🎉" if pnl > 0 else "يوم صعب، بكرة أحسن 💪" if pnl < 0 else "يوم هادي"
            if u.get("beast_on"):
                br = beast_report_text(uid, u["mode"])
                if br:
                    notify(uid, br)
            notify(uid, f"🌙 السوق قفل يا {name_of(uid)}، ملخص اليوم:\n"
                        f"صفقات قفلت: {len(closed)} | النتيجة: {signed_both(pnl)} - {mood}\n"
                        f"صفقات مفتوحة: {open_n}\n💼 رصيدك: {both(_equity(uua)) if uua else '-'}")


# ---------- discipline: every entry passes the 5 checks first ----------

# الخطوة 2 — ربط بوابة MANUAL/AUTO بنقطة التنفيذ الوحيدة (guarded_open).
# مصدر كل دخول تلقائي -> المهارة اللي يتبع لها، عشان نسأل modes.may_autotrade.
# (الحيتان/الذهب/المضاربة تنربط بمصادرها في الخطوة 3؛ هنا المسار العام فقط.)
# مصدر واحد للخريطة (نفسه يستخدمه trading.py لإدارة الخروج) — الذهب = IBKR فقط، غير مبني.
AUTO_SOURCE_SKILL = modes.SKILL_BY_SOURCE
ALERT_ONLY = "تنبيه فقط — التداول التلقائي موقف"   # علامة داخلية: البوت نبّه وما نفّذ


def guarded_open(uid, mode, p, source, notify_fn, market_price=None, reason="", ind=None, verdict_value=None,
                 user_initiated=False):
    """Discipline gate -> open -> remember why/pattern. The IBKR-only subscription gate and price
    filter apply ONLY when the user's broker is IBKR; the Alpaca path is left exactly as it was.

    بوابة MANUAL/AUTO (الخطوة 2): لو الدخول تلقائي (من البوت) وما المهارة AUTO ولا التداول
    التلقائي شغّال، البوت ينبّه فقط وما ينفّذ. الدخول اللي يطلبه المستخدم بنفسه
    (user_initiated=True، مثل زر «ادخل» أو «ادخل لي فيه») يمر دايماً."""
    u = storage.get_user(uid) or {}
    # الخطوة 5: Kill Switch — يوقف كل دخول جديد (تلقائي + يدوي) لين يُلغى.
    if u.get("halted"):
        print(f"halt: user {uid} blocked {p['symbol']} ({source})")
        notify_fn(uid, f"🛑 {p['symbol']}: التداول موقوف (Kill Switch). ما بأدخل أي صفقة لين تلغي الإيقاف من «📊 الحالة».")
        raise trading.TradeError("التداول موقوف — Kill Switch")
    if not user_initiated:
        skill = AUTO_SOURCE_SKILL.get(source)
        # auto_trade = مفتاح الأوتو العام الموجود أصلاً (زر التداول الكامل يشغّله لكل المهارات).
        auto_ok = bool(u.get("auto_trade")) or (skill is not None and modes.may_autotrade(u, skill))
        if skill is not None and not auto_ok:
            print(f"gate: user {uid} alert-only {p['symbol']} ({source})")
            notify_fn(uid, modes.mode_header(u) + "\n"
                      f"🔔 لقيت فرصة في {p['symbol']} ({modes.SKILL_AR.get(skill, skill)}) بس التداول التلقائي موقف — "
                      "تنبيه فقط، ما دخلت.\nلو تبي أدخلها اضغط «✅ ادخل الحين»، أو شغّل «🤖 تداول تلقائي كامل».")
            raise trading.TradeError(ALERT_ONLY)
    if (u.get("broker") or "alpaca") == "ibkr":   # new IBKR track only — never affects Alpaca
        if not (is_admin(uid) or storage.is_subscribed(uid)):
            raise trading.TradeError("يحتاج اشتراك فعّال")
        price = float(p.get("entry") or 0)
        if price > float(u.get("max_price_usd") or 300) or price < float(u.get("min_price_usd") or 1):
            raise trading.TradeError(f"سعر {p['symbol']} خارج النطاق المسموح ({float(u.get('min_price_usd') or 1):g}-"
                                     f"{float(u.get('max_price_usd') or 300):g}$)")
    ua = trading.user_client(uid, mode)
    if not ua:
        raise trading.TradeError("حسابك مو مربوط لهذا الوضع")
    equity = _equity(ua)
    # الخطوة 4: سقف خسارة موحّد لكل صفقة. الخطوة 5: أول صفقة Live تجريبية صغيرة.
    cap_pct = float(u.get("risk_cap_pct") or modes.RISK_CAP_PCT_DEFAULT)
    capped = modes.risk_capped_qty(p.get("qty"), p.get("entry"), p.get("stop"), equity, cap_pct)
    probation = bool(mode == "live" and u.get("live_probation"))
    if probation:
        capped = modes.probation_qty(capped, p.get("entry"),
                                     float(u.get("live_test_sar") or modes.LIVE_TEST_SAR), SAR_RATE)
    if capped <= 0:
        notify_fn(uid, f"🛡️ ما دخلت {p['symbol']}: الوقف بعيد وخسارته تتجاوز سقف {cap_pct:g}% من رصيدك "
                       "حتى بأصغر كمية. قرّب الوقف أو اختر سهم ثاني.")
        raise trading.TradeError("تجاوز سقف المخاطرة الموحّد")
    if capped < float(p.get("qty") or 0) - 1e-9:
        old_qty = float(p["qty"])
        p = make_plan(p["symbol"], p["entry"], 0, 0, 0, qty=capped, stop=p["stop"],
                      target1=p["target1"], target2=p["target2"], equity=equity)
        print(f"riskcap: user {uid} {p['symbol']} qty {old_qty:g}->{capped:g} (cap {cap_pct:g}%, probation={probation})")
        why_small = ("صفقة تجربة صغيرة أول Live، و" if probation else "")
        notify_fn(uid, f"🛡️ صغّرت كمية {p['symbol']} ({why_small}الخسارة لو ضرب الوقف تبقى تحت سقف {cap_pct:g}% من رصيدك) "
                       f"— أقصى خسارة ≈ {both(p['risk_usd'])}.")
    positions = ua.positions()
    ok, checks = discipline.gate(uid, mode, p, equity, positions, ind=ind, verdict_value=verdict_value,
                                 source=source, reason=reason or "خطة")
    if not ok:
        print(f"gate: user {uid} blocked {p['symbol']} ({source})")
        notify_fn(uid, f"🚫 ما دخلت {p['symbol']}، ما بدخل غصب:\n" + discipline.gate_text(checks))
        raise trading.TradeError("الأسئلة الخمسة منعت الصفقة")
    tid = trading.open_trade(uid, mode, p, source, notify_fn, market_price=market_price)
    storage.update_trade(tid, reason=(reason or "")[:300],
                         tags=",".join(discipline.tags_for(ind, source, verdict_value)))
    if probation:   # الخطوة 5: نجحت صفقة التجربة الأولى في Live -> نرجع للمبلغ العادي للصفقات الجاية
        storage.set_setting(uid, "live_probation", 0)
        notify_fn(uid, "✅ تمت صفقة التجربة الأولى في Live. الصفقات الجاية بتكون بمبلغك العادي حسب نسبك.")
    return tid


# ---------- الخطوة 3: مهارات الحيتان / المضاربة (Alpaca فقط) ----------
# الذهب والنفط = IBKR فقط، و IBKR مو مربوط للتداول بعد → ما نبنيها (لا على Alpaca ولا وهمية).
BTN_WHALES = "🐋 الحيتان"
BTN_SCALP = "⚡ مضاربة سريعة"
# ---------- الخطوة 5: أزرار التحكّم من التلجرام ----------
BTN_STATUS = "📊 الحالة"
BTN_KILL = "🛑 إيقاف الكل (Kill)"
BTN_LIVE = "🔴 تشغيل Live"


def _today_trades(uid, mode):
    """صفقات اليوم (مفتوحة + مقفلة) — لحساب حدود المضاربة اليومية."""
    start = time.time() - time.time() % 86400
    try:
        return list(storage.open_trades(uid, mode)) + list(storage.closed_trades(uid, mode, since=start))
    except Exception:
        return []


def _skill_toggle_row(u, skill):
    """زر «أوتو»/«عني» لكل مهارة."""
    if modes.full_auto_on(u):
        return [("🤖 التداول التلقائي الكامل شغّال", "fa:")]
    if modes.skill_auto_on(u, skill):
        return [(f"🔔 رجّع {modes.SKILL_AR[skill]} عني", f"skauto:{skill}:off")]
    return [(f"🤖 خلّ {modes.SKILL_AR[skill]} أوتو", f"skauto:{skill}:on")]


def offer_skill(uid, skill, source, sym, entry, equity, market, why, overrides=None, amount_sar=None):
    """يعرض فرصة مهارة ويحترم عني/أوتو:
      • أوتو (أو تداول كامل): اقتراح يدخل لحاله بعد المهلة (البوابة بتمر).
      • عني (MANUAL): تنبيه فقط مع زر «✅ ادخل الحين» — ما يدخل إلا لو ضغطت.
    يحافظ على خطة المهارة (overrides) مثل وقف/هدف المضاربة الضيّقين."""
    u = storage.get_user(uid)
    if skill == "scalp" and modes.may_autotrade(u, skill):
        n, losses = modes.scalp_today(_today_trades(uid, mode_of(uid)))
        if n >= modes.SCALP_MAX_TRADES or losses >= modes.SCALP_MAX_LOSSES:
            notify(uid, f"⚡ خلصت حد المضاربة اليوم ({n} صفقات، {losses} خسارة). أوقف المضاربة لليوم حماية لك 💪")
            return
    new_draft(uid, sym, entry, equity, market)
    d = drafts[(uid, sym)]
    d["amount_sar"] = amount_sar if amount_sar is not None else capped_amount_sar(uid, equity)
    if overrides:
        d["overrides"] = dict(overrides)
    p = draft_plan(uid, sym)
    if not p:
        return
    head = modes.mode_header(u) + f"\n{modes.SKILL_AR[skill]}: فرصة في {sym}\nليش: {why}\n{SEP}\n" + plan_text(p)
    if modes.may_autotrade(u, skill):
        mins = max(1, PROPOSAL_DELAY // 60)
        proposals[uid] = {"symbol": sym, "due": time.time() + PROPOSAL_DELAY, "source": source, "why": why}
        notify(uid, f"🤖 {head}\n(بدخل لحالي بعد {mins} دقيقة لو ما وقفتني)",
               buttons=plan_buttons(sym) + [[("✅ ادخل الحين", f"pgo:{sym}"), ("⏸️ انتظر ساعة", "fa:pause1h")],
                                            [("🔄 غيّر السهم", f"pskip:{sym}"), ("❌ لا تدخل", f"pno:{sym}")]])
    else:
        notify(uid, f"🔔 {head}\n(تنبيه فقط — أنت تقرر)",
               buttons=plan_buttons(sym) + [[("✅ ادخل الحين", f"pgo:{sym}")],
                                            [("🔄 غيّر السهم", f"pskip:{sym}"), ("❌ تجاهل", f"pno:{sym}")],
                                            _skill_toggle_row(u, skill)])


def cmd_whales(ctx):
    """🐋 الحيتان: أسهم عليها قفزة حجم ضخمة اليوم (تقدير سيولة من بيانات Alpaca الحقيقية)."""
    ua = user_alpaca(ctx)
    if not ua:
        return None
    u = storage.get_user(ctx.user_id)
    ctx.reply(modes.mode_header(u) + "\n🐋 أدوّر على سيولة ضخمة دخلت الأسهم اليوم...")
    ctx.typing()
    try:
        cands = modes.whale_scan(ua)
        equity = _equity(ua)
    except alp.AuthError:
        return keys_rejected(ctx)
    if not cands:
        ctx.reply("🐋 ما فيه سهم عليه سيولة ضخمة واضحة الحين. أراقب وأنبهك أول ما يتحرك حوت.\n"
                  "(أرصد قفزات حجم التداول الحقيقية، مو تتبّع مؤسسات — Alpaca ما يوفّره للتجزئة.)",
                  buttons=[_skill_toggle_row(u, "whales")])
        return None
    lines = ["🐋 سيولة ضخمة دخلت الأسهم التالية اليوم:"]
    for c in cands:
        lines.append(f"• {c['symbol']}: {c['change_pct']:+.1f}% وحجم {c['vol']:.1f}× المعتاد")
    lines.append("(تقدير من حجم التداول الحقيقي، مو تتبّع مؤسسات)")
    ctx.reply("\n".join(lines))
    top = cands[0]
    why = f"سيولة ضخمة {top['vol']:.1f}× المعتاد مع صعود {top['change_pct']:+.1f}% اليوم"
    offer_skill(ctx.user_id, "whales", "whale", top["symbol"], top["price"], equity, top["price"], why)
    return None


def cmd_scalp(ctx):
    """⚡ مضاربة سريعة: زخم يومي بهدف ~1.5% ووقف 0.5%، وحد يومي 3 صفقات / خسارتين."""
    ua = user_alpaca(ctx)
    if not ua:
        return None
    uid = ctx.user_id
    u = storage.get_user(uid)
    mode = mode_of(uid)
    n, losses = modes.scalp_today(_today_trades(uid, mode))
    if n >= modes.SCALP_MAX_TRADES or losses >= modes.SCALP_MAX_LOSSES:
        ctx.reply(f"⚡ خلصت حد المضاربة اليوم ({n} صفقات، {losses} خسارة). نوقف لليوم حماية لك، نرجع بكرة 💪")
        return None
    ctx.reply(modes.mode_header(u) +
              f"\n⚡ أدوّر فرص مضاربة سريعة (هدف ~{modes.SCALP_TP_PCT:g}% ووقف {modes.SCALP_SL_PCT:g}%)...")
    ctx.typing()
    try:
        cands = modes.scalp_scan(ua)
        equity = _equity(ua)
    except alp.AuthError:
        return keys_rejected(ctx)
    if not cands:
        ctx.reply("⚡ ما فيه فرصة مضاربة واضحة الحين (ما فيه زخم + حجم كافي). أراقب وأنبهك.",
                  buttons=[_skill_toggle_row(u, "scalp")])
        return None
    top = cands[0]
    amount = capped_amount_sar(uid, equity)
    p = modes.scalp_plan(top["symbol"], top["price"], amount)
    why = f"زخم قوي {top['change_pct']:+.1f}% وحجم {top['vol']:.1f}× المعتاد — مضاربة سريعة"
    ctx.reply(f"⚡ أفضل فرصة مضاربة: {top['symbol']} ({top['change_pct']:+.1f}% اليوم)",
              buttons=[_skill_toggle_row(u, "scalp")])
    offer_skill(uid, "scalp", "scalp", top["symbol"], top["price"], equity, top["price"], why,
                overrides={"stop": p["stop"], "target1": p["target1"], "target2": p["target2"]},
                amount_sar=amount)
    return None


def cb_skill_auto(ctx, arg):
    """تبديل أوتو/عني لمهارة وحدة (الحيتان/الذهب/المضاربة ...)."""
    skill, _, state = arg.partition(":")
    if skill not in modes.SKILLS:
        return None
    on = state == "on"
    storage.set_setting(ctx.user_id, "auto_" + skill, 1 if on else 0)
    u = storage.get_user(ctx.user_id)
    name = modes.SKILL_AR.get(skill, skill)
    if on:
        confirm(ctx, f"🤖 تمام، {name} صار أوتو — أدخل لحالي أول ما تجي فرصة.\n{modes.mode_header(u)}")
    else:
        confirm(ctx, f"🔔 تمام، {name} رجع عني — أنبهك بس وأنت تقرر.\n{modes.mode_header(u)}")
    return None


# ---------- الخطوة 5: تحكّم التلجرام (الحالة / Kill / تشغيل Live) ----------
def _status_controls_row(u):
    if u.get("halted"):
        return [("▶️ ألغِ الإيقاف", "unkill"), ("📊 تحديث", "status")]
    return [(BTN_KILL, "kill"), ("📊 تحديث", "status")]


def cmd_status(ctx):
    """📊 الحالة: شغّال/موقوف، الوضع، الرصيد، الصفقات المفتوحة."""
    uid = ctx.user_id
    u = storage.get_user(uid)
    if not u:
        return None
    mode = u["mode"]
    halted = bool(u.get("halted"))
    auto_on = bool(u.get("full_auto") or u.get("auto_trade"))
    if halted:
        state = "🛑 موقوف (Kill Switch)"
    elif auto_on:
        state = "🟢 شغّال — أتداول عنك"
    else:
        state = "🟡 جاهز — ما أتداول تلقائي (تنبيه بس)"
    bal = "—"
    open_n = "—"
    ua = trading.user_client(uid, mode)
    if ua:
        try:
            bal = both(float(ua.account().equity))
        except Exception:
            bal = "ما قدرت أجيب الرصيد الحين"
        try:
            open_n = str(len(storage.open_trades(uid, mode)))
        except Exception:
            open_n = "—"
    else:
        bal = f"🔗 حساب {mode_name(mode)} مو مربوط"
    live_note = ""
    if mode == "live" and u.get("live_probation"):
        live_note = f"\n🧪 أول صفقة Live بتكون تجريبية صغيرة (~{sar_amount(u.get('live_test_sar') or modes.LIVE_TEST_SAR)})"
    lines = [f"📊 حالة {BOT_NAME}",
             f"الحالة: {state}",
             f"الوضع: {mode_name(mode)}",
             f"رصيدك: {bal}",
             f"صفقات مفتوحة: {open_n}",
             SEP,
             modes.mode_header(u),
             f"🛡️ سقف الخسارة لكل صفقة: {float(u.get('risk_cap_pct') or modes.RISK_CAP_PCT_DEFAULT):g}% من رصيدك"
             + live_note]
    rows = [_status_controls_row(u)]
    if mode != "live" and not halted:
        rows.append([(BTN_LIVE, "golive")])
    rows.append([("🧪 رجّعني Paper", "mode:paper")] if mode == "live" else [])
    rows = [r for r in rows if r]
    ctx.reply("\n".join(lines), buttons=rows)
    return None


def cmd_kill(ctx):
    """🛑 Kill Switch: يوقف كل الدخول (تلقائي + يدوي) فوراً."""
    uid = ctx.user_id
    name = name_of(uid, ctx)
    storage.set_setting(uid, "halted", 1)
    storage.set_setting(uid, "full_auto", 0)
    storage.set_setting(uid, "auto_trade", 0)
    for s in ("whales", "scalp"):
        storage.set_setting(uid, "auto_" + s, 0)
    proposals.pop(uid, None)
    for key in [k for k in beast_offers if k[0] == uid]:
        beast_offers.pop(key, None)
    print(f"kill: user {uid} HALTED")
    ctx.reply(f"🛑 تم الإيقاف يا {name} (Kill Switch).\n"
              "ما بأدخل أي صفقة جديدة — لا تلقائي ولا يدوي — لين تلغي الإيقاف.\n"
              "الصفقات المفتوحة: وقف الخسارة حقها باقي شغّال وأنا أتابعها.",
              buttons=[[("▶️ ألغِ الإيقاف", "unkill")], [("📊 الحالة", "status")]])
    return None


def cb_unkill(ctx, arg=None):
    uid = ctx.user_id
    storage.set_setting(uid, "halted", 0)
    confirm(ctx, "▶️ ألغيت الإيقاف. رجعت جاهز.\n"
                 "ملاحظة: التداول التلقائي يبقى موقف لين تشغّله بنفسك من «🤖 تداول تلقائي كامل».")
    return cmd_status(ctx)


def cmd_go_live(ctx):
    """🔴 تشغيل Live: يتطلب مفاتيح Live مربوطة، ويبدأ بصفقة تجربة صغيرة."""
    uid = ctx.user_id
    name = name_of(uid, ctx)
    if not storage.has_keys(uid, "live"):
        ctx.reply(f"🔴 عشان أشغّل Live (فلوس حقيقية) لازم تربط مفاتيح Alpaca Live حقك أول يا {name}.",
                  buttons=[[("🔗 اربط Live", "link:live")]])
        return None
    ctx.reply(f"🔴 تأكيد تشغيل Live (فلوس حقيقية) يا {name}:\n"
              "• أول صفقة بتكون صغيرة للتجربة 🧪\n"
              f"• سقف الخسارة {float((storage.get_user(uid) or {}).get('risk_cap_pct') or modes.RISK_CAP_PCT_DEFAULT):g}% لكل صفقة شغّال\n"
              "• تقدر توقف كل شي بزر «🛑 إيقاف الكل» في أي لحظة\n"
              "• التحويل ما يبدأ تداول — أنت اللي تشغّل الأوتو أو تدخل يدوي\n"
              "متأكد؟",
              buttons=[[("✅ نعم، شغّل Live", "golive:yes")], [("🧪 لا، خلّني Paper", "mode:paper")]])
    return None


def cb_golive(ctx, arg):
    uid = ctx.user_id
    name = name_of(uid, ctx)
    if arg != "yes":
        return cmd_go_live(ctx)
    if not storage.has_keys(uid, "live"):
        ctx.reply("🔴 لازم تربط مفاتيح Live أول.", buttons=[[("🔗 اربط Live", "link:live")]])
        return None
    storage.set_setting(uid, "mode", "live")
    storage.set_setting(uid, "halted", 0)
    storage.set_setting(uid, "live_probation", 1)   # أول صفقة صغيرة للتجربة
    print(f"golive: user {uid} switched to LIVE (probation)")
    confirm(ctx, f"🔴 تم التحويل لـ Live يا {name}.\n"
                 "🧪 أول صفقة بتكون صغيرة للتجربة، وبعد ما تنجح نرجع لمبلغك العادي.\n"
                 "التداول التلقائي يبقى موقف لين تشغّله بنفسك. تقدر توقف بأي لحظة بـ «🛑 إيقاف الكل».")
    return cmd_status(ctx)


# ---------- 🌱 وضع المبتدئين ----------

BTN_BEGINNER = "🌱 وضع المبتدئين"
BTN_BEAST = "🔥 وضع الوحش"
BTN_B_BUY = "🛒 وش اشتري اليوم؟"
BTN_B_BAL = "💰 كم رصيدي؟"
BTN_B_HELP = "🆘 ساعدني"
plan_flow = {}      # user id -> {"amount": float}
beast_offers = {}   # (user id, symbol) -> plan


def is_beginner(uid):
    return bool((storage.get_user(uid) or {}).get("beginner_on"))


def beginner_view(uid):
    on = is_beginner(uid)
    text = (f"🌱 وضع المبتدئين - {'✅ شغال' if on else '⏸️ طافي'}\n"
            "ردود قصيرة بالريال بس: وش السهم، أدخل ولا لا، ليه، ووش أسوي. بدون نسب ولا مصطلحات.\n"
            "القائمة تصير 3 أزرار: وش اشتري اليوم؟ / كم رصيدي؟ / ساعدني"
            + ("\n⚠️ تشغيله يطفي وضع الوحش" if not on else ""))
    rows = [[("⏸️ طفّي وضع المبتدئين", "beg:off") if on else ("▶️ شغّل وضع المبتدئين", "beg:on")]]
    return text, rows


def cmd_beginner(ctx):
    text, rows = beginner_view(ctx.user_id)
    ctx.reply(text, buttons=rows)
    return None


def cb_beginner(ctx, arg):
    uid = ctx.user_id
    name = name_of(uid, ctx)
    if arg == "on":
        was_beast = (storage.get_user(uid) or {}).get("beast_on")
        storage.set_setting(uid, "beginner_on", 1)
        storage.set_setting(uid, "beast_on", 0)
        ctx.reply(f"✅ تم يا {name}، شغلت وضع المبتدئين 🌱" + ("\n(وطفيت وضع الوحش)" if was_beast else "")
                  + "\nاضغط «🛒 وش اشتري اليوم؟» وأقول لك بكلام بسيط.")
    elif arg == "off":
        storage.set_setting(uid, "beginner_on", 0)
        ctx.reply(f"✅ تم يا {name}، طفيت وضع المبتدئين ورجعت لك القائمة الكاملة.")
    return None


def _beginner_stock(ctx, sym, r=None):
    ua = user_alpaca(ctx)
    if not ua:
        return None
    try:
        equity = _equity(ua)
        if r is None:
            r = mc_for(ctx.user_id, sym, ua.daily_bars([sym]).get(sym) or [], ua.last_price(sym), equity)
    except alp.AuthError:
        return keys_rejected(ctx)
    if not r:
        ctx.reply(f"ما لقيت بيانات كافية لـ {sym} 🤔")
        return None
    v = r["verdict"]
    if v == GREEN and r["mc"]["p_target1"] < conf_of(ctx.user_id):
        v = YELLOW
    _, _, buy_price = user_verdict(ctx.user_id, r["ind"])
    amount = pct_amount_sar(ctx.user_id, equity)
    _, news_a = recent_news(ua, r["symbol"])
    card = modes.beginner_card(name_of(ctx.user_id, ctx), r["symbol"], r["price"], v, r["ind"], amount, buy_price,
                               news_a)
    chat.memory(ctx.user_id)["symbol"] = r["symbol"]
    chat.set_topic(ctx.user_id, "stock")
    buttons = None
    if v == GREEN:
        stage_mc_draft(ctx.user_id, r, equity)
        buttons = [[("🛒 اشتريه لي", f"pick:{r['symbol']}")]]
    ctx.reply(card, buttons=buttons)
    return None


def cmd_b_buy(ctx):
    ua = user_alpaca(ctx)
    if not ua:
        return None
    try:
        r = mc_best(ctx.user_id, ua)
    except alp.AuthError:
        return keys_rejected(ctx)
    if not r:
        return "ما رجعت بيانات الحين، جرب بعد شوي 🙏"
    return _beginner_stock(ctx, r["symbol"], r)


def cmd_b_bal(ctx):
    ua = user_alpaca(ctx)
    if not ua:
        return None
    try:
        a = ua.account()
    except alp.AuthError:
        return keys_rejected(ctx)
    day = float(a.equity) - float(a.last_equity)
    open_n = len(storage.open_trades(ctx.user_id, mode_of(ctx.user_id)))
    ctx.reply(f"💰 رصيدك يا {name_of(ctx.user_id, ctx)}: {modes.riyals(a.equity)}\n"
              f"{'🟢 اليوم ربحت' if day >= 0 else '🔴 اليوم خسرت'} {modes.riyals(abs(day))}\n"
              f"📂 عندك {open_n} صفقة مفتوحة")
    return None


def cmd_b_help(ctx):
    ctx.reply(f"أبشر يا {name_of(ctx.user_id, ctx)} 🤝 وش تبي؟ أو اكتب لي سؤالك بكلامك.",
              buttons=[[("🧮 حاسبة الربح", "calc:help"), ("📅 خطة شهرية", "plan:start")],
                       [("⏸️ طفّي وضع المبتدئين", "beg:off")]])
    return None


def cb_calc(ctx, arg):
    return "اكتب لي مثلاً: «بشتري بـ 50 في آبل» وأقول لك كم ممكن تربح وكم ممكن تخسر بالريال 👌"


_CALC = re.compile(r"(\d+(?:\.\d+)?)\s*(?:ريال|ر\.?س)?\s*(?:في|ب|على|من)?\s")


def try_calculator(ctx, norm, sym):
    words = ("بشتري", "ابي اشتري", "ابغي اشتري", "لو اشتريت", "لو حطيت", "بحط", "ابي احط", "ابغي احط", "اشتري ب")
    if not sym or not any(w in norm for w in words):
        return False
    m = _CALC.search(norm + " ")
    if not m:
        return False
    amount = float(m.group(1))
    if amount <= 0:
        return False
    return run_calculator(ctx, sym, amount)


def cb_plan(ctx, arg):
    uid = ctx.user_id
    name = name_of(uid, ctx)
    if arg == "start":
        chat.set_topic(uid, "plan")
        ctx.reply(f"📅 خطة شهرية يا {name}: كم تقدر تحط كل شهر؟",
                  buttons=[[("100 ريال", "plan:amt:100"), ("250 ريال", "plan:amt:250"), ("500 ريال", "plan:amt:500")],
                           [("1000 ريال", "plan:amt:1000"), ("2000 ريال", "plan:amt:2000")]])
    elif arg.startswith("set:"):
        _, amt, risk = arg.split(":")
        plan_flow[uid] = {"amount": float(amt)}
        return cb_plan(ctx, f"risk:{risk}")
    elif arg.startswith("amt:"):
        amount = float(arg.split(":")[1])
        plan_flow[uid] = {"amount": amount}
        chat.set_topic(uid, "plan", plan_amount=amount)
        ctx.reply(modes.plan_options_text(name, amount),
                  buttons=[[("🛡️ آمنة", "plan:risk:safe"), ("⚖️ متوازنة (أنصحك)", "plan:risk:balanced")],
                           [("🔥 جريئة", "plan:risk:bold")]])
    elif arg.startswith("risk:"):
        risk = arg.split(":")[1]
        amount = (plan_flow.pop(uid, None) or {}).get("amount")
        if not amount or risk not in modes.PLAN_RISK:
            return cb_plan(ctx, "start")
        storage.set_setting(uid, "plan_amount_sar", amount)
        storage.set_setting(uid, "plan_risk", risk)
        storage.set_setting(uid, "plan_since", time.time())
        chat.set_topic(uid, "plan", plan_amount=amount)
        label, lo, hi, loss = modes.plan_ranges(amount, risk)
        ctx.reply(f"✅ تم يا {name}! خطتك: {amount:,.0f} ريال كل شهر - {label}\n"
                  f"المتوقع {lo}-{hi} ريال بالشهر، وممكن تخسر لين {loss} ريال في شهر سيء. توقع مو أكيد.\n"
                  "كل شهر أرسل لك تقرير. توقفها بكلمة «وقف الخطة».\n"
                  "(الإيداع نفسه تسويه أنت من Alpaca، أنا ما أسحب فلوس)")
    elif arg == "stop":
        return stop_plan(ctx)
    return None


def stop_plan(ctx):
    u = storage.get_user(ctx.user_id) or {}
    if not u.get("plan_risk"):
        ctx.reply("ما عندك خطة شهرية شغالة 👍")
        return None
    storage.set_setting(ctx.user_id, "plan_amount_sar", None)
    storage.set_setting(ctx.user_id, "plan_risk", None)
    ctx.reply(f"✅ تم يا {name_of(ctx.user_id, ctx)}، وقفت الخطة الشهرية.")
    return None


def monthly_plan_once():
    riyadh = datetime.now(__import__("zoneinfo").ZoneInfo("Asia/Riyadh"))
    key = f"planreport:{riyadh.strftime('%Y-%m')}"
    if riyadh.day != 1 or riyadh.hour != 10 or storage.get_app_setting(key):
        return
    storage.set_app_setting(key, "1")
    for u in storage.all_users():
        if not u.get("plan_risk") or not u.get("plan_amount_sar"):
            continue
        uid = u["telegram_id"]
        month = storage.closed_trades(uid, u["mode"], since=time.time() - 31 * 86400)
        pnl = sum(float(t["realized_pnl"] or 0) for t in month)
        ua = trading.user_client(uid, u["mode"])
        label, lo, hi, _ = modes.plan_ranges(float(u["plan_amount_sar"]), u["plan_risk"])
        notify(uid, f"📅 تقرير خطتك الشهرية يا {name_of(uid)} ({label})\n"
                    f"{'🟢 ربحت' if pnl >= 0 else '🔴 خسرت'} الشهر اللي فات {modes.riyals(abs(pnl))} "
                    f"(المتوقع كان {lo}-{hi} ريال)\n"
                    f"💼 رصيدك: {modes.riyals(_equity(ua)) if ua else '-'}\n"
                    f"لا تنسى تحط {float(u['plan_amount_sar']):,.0f} ريال هالشهر من Alpaca 👌 (توقفها بـ «وقف الخطة»)")


# ---------- 🔥 وضع الوحش ----------

def beast_view(uid):
    u = storage.get_user(uid)
    on = bool(u["beast_on"])
    amt = float(u["beast_amount_sar"] or 500)
    bt = storage.get_app_setting("bt:beast:::")
    try:
        bt_line = discipline.backtest_text(json.loads(bt)) if bt else "🧪 أجرب الاستراتيجية على سنين من البيانات أول ما تشغله"
    except ValueError:
        bt_line = ""
    text = (f"🔥 وضع الوحش - {'✅ شغال' if on else '⏸️ طافي'} ({'AUTO' if u['auto_trade'] else 'MANUAL'})\n{SEP}\n"
            "• كل صباح أدور 2-3 أسهم تتحرك بقوة اليوم، بحجم عالي وأخبار\n"
            f"• أدخل بـ {amt:,.0f} ريال (وما أتعدى 20% من رصيدك في صفقة)\n"
            "• هدف 5-10% بنفس اليوم وأبيع أول ما يوصل، ووقف 3% أبيع فوراً\n"
            "• 3 صفقات باليوم بالكثير، ولو خسرنا مرتين نوقف باقي اليوم\n"
            "• AUTO: أدخل وأطلع لحالي. MANUAL: أسألك قبل كل صفقة\n"
            f"{bt_line}" + ("\n⚠️ تشغيله يطفي وضع المبتدئين" if not on else ""))
    rows = [[("⏸️ طفّي وضع الوحش", "beast:off") if on else ("🔥 شغّل وضع الوحش", "beast:ask")]]
    rows.append([(f"{a} ريال" + (" ✅" if a == amt else ""), f"beastamt:{a}") for a in (250, 500, 1000, 2000)])
    return text, rows


def cmd_beast(ctx):
    text, rows = beast_view(ctx.user_id)
    ctx.reply(text, buttons=rows)
    ua = trading.user_client(ctx.user_id, mode_of(ctx.user_id))
    if ua and not storage.get_app_setting("bt:beast:::"):
        threading.Thread(target=lambda: _safe(discipline.cached_backtest, ua, "beast"), daemon=True).start()
    return None


def cb_beast(ctx, arg):
    uid = ctx.user_id
    name = name_of(uid, ctx)
    if arg == "ask":
        ctx.reply("⚠️ وضع الوحش خطره أعلى، ممكن تخسر 100 في يوم، موافق؟",
                  buttons=[[("✅ نعم", "beast:yes"), ("❌ لا", "beast:no")]])
    elif arg == "no":
        ctx.reply(f"تمام يا {name}، ما شغلته 👍")
    elif arg == "yes":
        if not storage.has_keys(uid, mode_of(uid)):
            ctx.reply(not_linked_text(mode_of(uid)))
            return None
        was_beg = (storage.get_user(uid) or {}).get("beginner_on")
        storage.set_setting(uid, "beast_on", 1)
        storage.set_setting(uid, "beginner_on", 0)
        print(f"beast: user {uid} ON")
        ctx.reply(f"🔥 يلا يا {name}! شغلت وضع الوحش" + (" (وطفيت وضع المبتدئين)" if was_beg else "")
                  + "\nأول ما يتحرك سهم بقوة أعلمك. لا تتهور، الوقف 3% دايم شغال.")
    elif arg == "off":
        storage.set_setting(uid, "beast_on", 0)
        ctx.reply(f"✅ تم يا {name}، طفيت وضع الوحش.")
    return None


def cb_beast_amount(ctx, arg):
    try:
        v = float(arg)
    except ValueError:
        return None
    before = float(storage.get_user(ctx.user_id)["beast_amount_sar"] or 500)
    storage.set_setting(ctx.user_id, "beast_amount_sar", v)
    confirm(ctx, f"تم تغيير مبلغ صفقة الوحش من {before:,.0f} ريال إلى {v:,.0f} ريال")
    return None


def _trades_today(uid, mode):
    start = time.time() - time.time() % 86400
    return [t for t in storage.closed_trades(uid, mode, since=start) + storage.open_trades(uid, mode)
            if (t["opened_at"] or 0) >= start]


def beast_user(uid):
    u = storage.get_user(uid)
    if not u or not u["beast_on"]:
        return
    mode = u["mode"]
    ua = trading.user_client(uid, mode)
    if not ua or not ua.clock().is_open:
        return
    count, losses = modes.beast_today(_trades_today(uid, mode))
    if losses >= modes.BEAST_MAX_LOSSES:
        key = f"beaststop:{_today()}"
        if not storage.signal_sent_recently(uid, key, 86400):
            storage.mark_signal(uid, key)
            notify(uid, f"🛑 وقفنا اليوم يا {name_of(uid)}، خسرنا مرتين. بكرة نرجع أقوى 💪")
        return
    if count >= modes.BEAST_MAX_TRADES:
        return
    equity = _equity(ua)
    cb = discipline.circuit_breaker(uid, mode, equity)
    if cb:
        return
    busy = {p.symbol for p in ua.positions()} | {t["symbol"] for t in storage.open_trades(uid, mode)}
    for cand in modes.beast_scan(ua, exclude=busy | _blocked_today(u)):
        sym = cand["symbol"]
        key = f"beast:{sym}:{_today()}"
        if storage.signal_sent_recently(uid, key, 86400):
            continue
        storage.mark_signal(uid, key)
        mood_key, mood = discipline.news_mood(news_source.get_news(sym, 24, 5))
        price = ua.last_price(sym) or cand["price"]
        p = modes.beast_plan(sym, price, cand["ind"], equity, float(u["beast_amount_sar"] or 500))
        if p["qty"] <= 0:
            continue
        reason = f"يطير اليوم {cand['change_pct']:+.1f}% بحجم {cand['vol']:.1f}× المعتاد، {mood}"
        amount_txt = modes.riyals(p["amount_usd"])
        if u["auto_trade"]:
            notify(uid, f"🔥 فرصة وحش في {sym}! {reason}\nداخل بـ {amount_txt}، الهدف +{p['tp_pct']:g}% والوقف 3%")
            try:
                guarded_open(uid, mode, p, "auto-beast", notify, market_price=price, reason=reason, ind=cand["ind"])
            except trading.TradeError as e:
                print(f"beast: user {uid} {sym}: {e}")
        else:
            beast_offers[(uid, sym)] = {"plan": p, "price": price, "reason": reason, "ind": cand["ind"]}
            notify(uid, f"🔥 لقيت فرصة في {sym}، ادخل بـ {amount_txt}؟\n{reason}\n"
                        f"🎯 أبيع على {modes.riyals(p['target1'])} للسهم | 🛑 الوقف {modes.riyals(p['stop'])}",
                   buttons=[[("✅ موافق", f"bgo:{sym}"), ("❌ لا", f"bno:{sym}")]])
        return


def cb_beast_go(ctx, sym):
    offer = beast_offers.pop((ctx.user_id, sym), None)
    if not offer:
        return "الفرصة راحت أو انتهت ⏳"
    try:
        guarded_open(ctx.user_id, mode_of(ctx.user_id), offer["plan"], "auto-beast", notify,
                     market_price=offer["price"], reason=offer["reason"], ind=offer["ind"],
                     user_initiated=True)   # المستخدم ضغط «موافق» على فرصة الوحش
    except trading.TradeError as e:
        return f"❌ ما دخلت: {e}"
    except alp.AuthError:
        return keys_rejected(ctx)
    return None


def cb_beast_no(ctx, sym):
    beast_offers.pop((ctx.user_id, sym), None)
    return "تمام، تركناها 👍"


def beast_eod_once():
    """Beast trades are same-day: sell what's left 10 minutes before the close."""
    for uid in sorted({t["telegram_id"] for t in storage.open_trades() if "beast" in (t["source"] or "")}):
        mode = mode_of(uid)
        ua = trading.user_client(uid, mode)
        if not ua:
            continue
        try:
            c = ua.clock()
            if not c.is_open or (c.next_close - c.timestamp).total_seconds() > 600:
                continue
        except Exception:
            continue
        for t in storage.open_trades(uid):
            if "beast" in (t["source"] or ""):
                try:
                    trading.close_trade(uid, t["id"], "eod", notify)
                except trading.TradeError as e:
                    print(f"beast eod: {t['id']}: {e}")


def beast_report_text(uid, mode):
    start = time.time() - time.time() % 86400
    month_start = time.time() - 31 * 86400
    today = [t for t in storage.closed_trades(uid, mode, since=start) if "beast" in (t["source"] or "")]
    month = [t for t in storage.closed_trades(uid, mode, since=month_start) if "beast" in (t["source"] or "")]
    if not today:
        return None
    wins = sum(1 for t in today if float(t["realized_pnl"] or 0) > 0)
    net = sum(float(t["realized_pnl"] or 0) for t in today)
    net_m = sum(float(t["realized_pnl"] or 0) for t in month)
    sign = lambda x: ("+" if x >= 0 else "-") + modes.riyals(abs(x))  # noqa: E731
    return (f"🔥 تقرير الوحش اليوم: دخلنا {len(today)}، ربحنا {wins}، خسرنا {len(today) - wins}\n"
            f"صافي ربح اليوم {sign(net)} | صافي ربح الشهر {sign(net_m)}")


# ---------- weekly review (Friday) and morning news (9:00 KSA) ----------

def weekly_review_once():
    riyadh = datetime.now(__import__("zoneinfo").ZoneInfo("Asia/Riyadh"))
    key = f"weekly:{riyadh.date()}"
    if riyadh.weekday() != 4 or riyadh.hour != 17 or storage.get_app_setting(key):
        return
    storage.set_app_setting(key, "1")
    for uid in storage.linked_user_ids():
        u = storage.get_user(uid)
        best, lessons = discipline.weekly_review(uid, u["mode"])
        if not best:
            continue
        lines = [f"📝 مراجعة الأسبوع يا {name_of(uid)}:"]
        if lessons:
            lines.append(f"هذي {len(lessons)} غلطات سويتها هالأسبوع:")
            lines += [f"{i}) {m}" for i, m in enumerate(lessons, 1)]
        else:
            lines.append("ما لقيت غلطات واضحة هالأسبوع 👏")
        bp = float(best["realized_pnl"] or 0)
        lines.append(f"🏆 أفضل صفقة: {best['symbol']} {'+' if bp >= 0 else '-'}{modes.riyals(abs(bp))}")
        lines.append("حفظت الغلطات عندي وبمنعك منها، لا تكررها 💪")
        notify(uid, "\n".join(lines))


def morning_news_text(uid, ua):
    """4 lines: greeting + balance, the market, the top headline, a stock to watch."""
    name = name_of(uid)
    bal = modes.riyals(_equity(ua))
    y = _yesterday_pnl(uid, mode_of(uid))
    ytxt = f" | أمس {'+' if y >= 0 else '-'}{modes.riyals(abs(y))}" if y else ""
    spy = ua.daily_bars(["SPY"]).get("SPY") or []
    mkt = (float(spy[-1].close) / float(spy[-2].close) - 1) * 100 if len(spy) > 1 else 0
    mood = "طالع 🟢" if mkt > 0.3 else "نازل 🔴" if mkt < -0.3 else "هادي ⚪"
    head = news_source.get_news(None, 24, 1)
    worst, worst_chg = None, 0
    for sym, b in ua.daily_bars(alp.MARKET).items():
        if len(b) > 1:
            chg = (float(b[-1].close) / float(b[-2].close) - 1) * 100
            if chg < worst_chg:
                worst, worst_chg = sym, chg
    return (f"☀️ صباح الخير {name}! رصيدك {bal}{ytxt}\n"
            f"📊 السوق أمس {mood} ({mkt:+.1f}%)\n"
            f"📰 أهم خبر: {translate.arabic_title(head[0], 'SPY') if head else 'ما لقيت خبر اليوم'}\n"
            f"⚠️ انتبه من: {f'{worst} نزل {worst_chg:.1f}%' if worst else 'ما فيه سهم نازل بقوة'}")


# ---------- valuation-style check (vs. its own price history, not company fundamentals) ----------

def price_vs_average_text(ctx, sym):
    ua = user_alpaca(ctx)
    if not ua:
        return None
    try:
        bars = ua.daily_bars([sym], days=300).get(sym) or []
        price = ua.last_price(sym)
    except alp.AuthError:
        return keys_rejected(ctx)
    if len(bars) < 120 or not price:
        ctx.reply(f"ما عندي تاريخ كافي لـ {sym} 🤔")
        return None
    closes = [float(b.close) for b in bars][-200:]
    avg = sum(closes) / len(closes)
    diff = (price / avg - 1) * 100
    word = "غالي شوي" if diff > 8 else "رخيص شوي" if diff < -8 else "في سعره المعتاد"
    ctx.reply(f"{sym} الحين {modes.riyals(price)}، ومتوسط سعره آخر {len(closes)} يوم {modes.riyals(avg)}.\n"
              f"يعني {word} مقارنة بسعره ({diff:+.0f}%).\n"
              "⚠️ هذا مقارنة بسعره بس، مو تقييم لأرباح الشركة (ما عندي بيانات أرباح).")
    return None


# ---------- «تداول عني» (beginner -> full auto, beast -> beast auto) ----------

BTN_B_AUTO = "🤖 تداول عني"
BTN_BEAST_AUTO = "🔥 تداول عني - وحش"


def cmd_trade_for_me(ctx):
    """Beast mode on -> the beast version; otherwise سليمان's full auto."""
    if (storage.get_user(ctx.user_id) or {}).get("beast_on"):
        return cmd_beast_auto(ctx)
    ctx.reply("🤖 تبي سليمان يدخل عنك تلقائياً في أفضل فرصة؟",
              buttons=[[("✅ نعم", "tfm:yes"), ("❌ لا", "tfm:no")]])
    return None


def cb_trade_for_me(ctx, arg):
    uid = ctx.user_id
    name = name_of(uid, ctx)
    if arg == "no":
        ctx.reply(f"تمام يا {name}، ما شغلته 👍")
        return None
    u = storage.get_user(uid)
    mode = u["mode"]
    since = u["full_auto_since"]
    if mode == "live" and (not since or time.time() - since < PAPER_WEEK):
        ctx.reply(f"🧪 {name}، أول أسبوع لازم يكون تجريبي على Paper. بدّل لـ Paper وشغله من هناك.",
                  buttons=[[("🧪 بدّل لـ Paper", "mode:paper")]])
        return None
    if not storage.has_keys(uid, mode):
        ctx.reply(not_linked_text(mode), buttons=[[("🔗 اربط الحين", f"link:{mode}")]])
        return None
    storage.set_setting(uid, "full_auto", 1)
    storage.set_setting(uid, "auto_trade", 1)
    storage.set_setting(uid, "auto_paused_until", 0)
    if not since:
        storage.set_setting(uid, "full_auto_since", time.time())
    print(f"tfm: user {uid} ON ({mode})")
    ctx.reply(f"✅ تم يا {name}، أنا بتداول عنك 🤖 أول ما ألقى فرصة بدخل لك وأرسل لك.\n"
              "توقفني بكلمة «وقف التداول عني».")
    return None


def cmd_beast_auto(ctx):
    ctx.reply("⚠️ وضع الوحش خطره أعلى، موافق؟", buttons=[[("✅ نعم", "bauto:yes"), ("❌ لا", "bauto:no")]])
    return None


def cb_beast_auto(ctx, arg):
    uid = ctx.user_id
    name = name_of(uid, ctx)
    if arg == "no":
        ctx.reply(f"تمام يا {name}، ما شغلته 👍")
        return None
    if not storage.has_keys(uid, mode_of(uid)):
        ctx.reply(not_linked_text(mode_of(uid)))
        return None
    was_beg = (storage.get_user(uid) or {}).get("beginner_on")
    storage.set_setting(uid, "beast_on", 1)
    storage.set_setting(uid, "beginner_on", 0)
    storage.set_setting(uid, "auto_trade", 1)
    print(f"beast auto: user {uid} ON")
    ctx.reply(f"🔥 تم يا {name}، الوحش يتداول عنك! أول ما يطير سهم بقوة أدخل وأطلع لحالي وأرسل لك."
              + ("\n(وطفيت وضع المبتدئين)" if was_beg else "") + "\nتوقفني بكلمة «وقف التداول عني».")
    return None


# ---------- news: «وش اخبار آبل»، «توقع آبل بكرة»، «اشتري الحين ولا انتظر» ----------

def recent_news(ua, sym):
    items = news_source.get_news(sym, 24, 10)
    return items, news.analyze(items)


def claude_news_text(sym, items):
    if not ai.enabled() or not items:
        return None
    try:
        return ai.ask(f"اشرح آخر أخبار سهم {sym} للمستخدم بثلاث أسطر بالعامية السعودية: وش صار، وش يعني للسهم، "
                      "وهل يدعم السهم ولا يضغط عليه (قل توقع مو أكيد). لا تخترع شي مو موجود في الأخبار.",
                      {"symbol": sym, "news_last_24h": items[:5]})
    except ai.AIError:
        return None


def _sym_for(ctx, sym, mem):
    s = sym or mem.get("symbol")
    if not s:
        ctx.reply(f"أي سهم تقصد يا {name_of(ctx.user_id, ctx)}؟ قول لي اسمه (مثلاً آبل، تسلا) 👌")
    return s


def news_reply(ctx, sym):
    ua = user_alpaca(ctx)
    if not ua:
        return None
    items, _ = recent_news(ua, sym)
    if not items:  # news translation is free only (no Claude): MyMemory -> Google Translate
        ctx.reply(news.explain(sym, items))
        return None
    a = news.analyze(items)
    top = a["top"] or {"headline": items[0].get("headline", ""), "direction": 0}
    t = translate.arabic_items([dict(items[0], headline=top["headline"])], sym)[0]
    effect = {1: "غالباً يدعم السهم 🟢", -1: "غالباً يضغط على السهم 🔴", 0: "تأثيره على السهم مو واضح ⚪"}
    ctx.reply(f"📰 {translate.company_ar(sym) or ''} {sym}: {t['title']}\n"
              f"{t['meaning']}\n"
              f"وش يعني؟ {effect[t['direction']]} (توقع مو أكيد)")
    return None


def forecast_reply(ctx, sym):
    ua = user_alpaca(ctx)
    if not ua:
        return None
    try:
        bars = ua.daily_bars([sym]).get(sym) or []
    except alp.AuthError:
        return keys_rejected(ctx)
    ind = alp.indicators(bars) if bars else None
    if not ind:
        ctx.reply(f"ما عندي بيانات كافية لـ {sym} 🤔")
        return None
    items, a = recent_news(ua, sym)
    up, why = modes.tomorrow_guess(ind, a)
    ctx.reply(f"🔮 توقعي لـ {sym} بكرة:\n{news.news_line(sym, a)}\n"
              f"{'🟢 متوقع يرتفع' if up else '🔴 متوقع ينزل'} {why}\n"
              + ("(هذا توقع من الأخبار والحركة، مو وعد أكيد)" if a["top"] else "(هذا توقع من الحركة بس، مو وعد أكيد)"))
    return None


def buy_or_wait_reply(ctx, sym):
    ua = user_alpaca(ctx)
    if not ua:
        return None
    try:
        bars = ua.daily_bars([sym]).get(sym) or []
        price = ua.last_price(sym)
    except alp.AuthError:
        return keys_rejected(ctx)
    ind = alp.indicators(bars) if bars else None
    if not ind:
        ctx.reply(f"ما عندي بيانات كافية لـ {sym} 🤔")
        return None
    if price:
        ind["close"] = price
    v, reason, buy_price = user_verdict(ctx.user_id, ind)
    items, a = recent_news(ua, sym)
    top = a["top"]
    name = name_of(ctx.user_id, ctx)
    if top and top["strong"] and top["direction"] < 0:
        ans, why = "🟡 انتظر", f"لأن {sym} {top['arabic']}، خل الصورة تتضح يوم أو يومين"
    elif v == RED:
        ans, why = "🔴 لا تشتري الحين", reason
    elif v == GREEN:
        ans, why = "🟢 اشتري الحين", reason + (f"، وكمان {top['arabic']}" if top and top["direction"] > 0 else "")
    else:
        ans, why = "🟡 انتظر", f"سعره الحين مرتفع شوي، أحسن تنتظر لين {both(buy_price)}"
    ctx.reply(f"{ans} يا {name}\nليه؟ {why}\n{news.news_line(sym, a)}\n(توقع مو أكيد)")
    chat.memory(ctx.user_id)["symbol"] = sym
    return None


def news_alerts_once():
    """Strong news on a stock the user owns that moved it 3%+ today -> «⚠️ خبر عاجل على سهمك»."""
    for uid in storage.linked_user_ids():
        u = storage.get_user(uid)
        if not u or not u["notify_on"]:
            continue
        ua = trading.user_client(uid, u["mode"])
        if not ua:
            continue
        try:
            if not ua.clock().is_open:
                continue
            positions = [p for p in ua.positions() if is_stock_symbol(p.symbol)]
            if not positions:
                continue
            bars = ua.daily_bars([p.symbol for p in positions])
        except Exception as e:
            print(f"news alerts: user {uid}: {type(e).__name__}")
            continue
        for p in positions:
            b = bars.get(p.symbol) or []
            if len(b) < 2:
                continue
            _, _, chg, label = picks.today_change(b)
            if label != "اليوم" or abs(chg) < 3:
                continue
            items = news_source.get_news(p.symbol, 6, 5)
            a = news.analyze(items)
            top = a["top"]
            if not top or not top["strong"]:
                continue
            key = f"newsalert:{p.symbol}:{top['id'] or top['headline'][:40]}"
            if storage.signal_sent_recently(uid, key, 3 * 86400):
                continue
            storage.mark_signal(uid, key)
            notify(uid, f"⚠️ خبر عاجل على سهمك {p.symbol}: {top['arabic']}\n"
                        f"الخبر: {translate.arabic_title({'headline': top['headline']}, p.symbol)}\n"
                        f"السهم {'طالع' if chg > 0 else 'نازل'} {abs(chg):.1f}% اليوم. (توقع مو أكيد)",
                   buttons=[[(f"💸 بيع {p.symbol}", f"sp:{p.symbol}"), (f"📈 {p.symbol}", f"stk:{p.symbol}")]])


# ---------- follow-ups: «طيب هل ممكن تزيد»، «وكم بيصير»، «واذا حطيت أكثر» ----------

def _number_in(norm):
    m = re.search(r"(\d+(?:\.\d+)?)", norm)
    return float(m.group(1)) if m else None


def follow_up_reply(ctx, norm, mem):
    """Answer a follow-up from the last topic. Returns True if handled."""
    uid = ctx.user_id
    topic = chat.topic_of(uid)
    if not topic or not chat.is_follow_up(norm):
        return False
    name = name_of(uid, ctx)
    less = any(w in norm for w in ("اقل", "انقص", "انزل"))
    if topic == "plan":
        u = storage.get_user(uid) or {}
        cur = mem.get("plan_amount") or u.get("plan_amount_sar") or 500
        risk = u.get("plan_risk") or "balanced"
        new = _number_in(norm) or (cur / 2 if less else cur * 2)
        if new < 50:
            ctx.reply(f"أقل مبلغ للخطة 50 ريال يا {name} 👌")
            return True
        label, lo, hi, loss = modes.plan_ranges(new, risk)
        _, lo0, hi0, _ = modes.plan_ranges(cur, risk)
        verb = "تنقص" if new < cur else "تزيد"
        ctx.reply(f"ايه تقدر {verb} يا {name} 👌 لو حطيت {new:,.0f} بدل {cur:,.0f} ريال ({label}):\n"
                  f"تتوقع {lo}-{hi} ريال بالشهر بدل {lo0}-{hi0}، وممكن تخسر لين {loss} ريال في شهر سيء.\n"
                  f"(توقع مو أكيد) تبي أغير لك الخطة لـ {new:,.0f}؟",
                  buttons=[[("✅ نعم", f"plan:set:{new:g}:{risk}"), ("❌ لا", "noop")]])
        return True
    if topic == "calc" and mem.get("calc"):
        c = mem["calc"]
        new = _number_in(norm) or (c["amount"] / 2 if less else c["amount"] * 2)
        return run_calculator(ctx, c["symbol"], new)
    return False


def run_calculator(ctx, sym, amount):
    ua = user_alpaca(ctx)
    if not ua:
        return True
    try:
        bars = ua.daily_bars([sym]).get(sym) or []
    except alp.AuthError:
        keys_rejected(ctx)
        return True
    res = modes.calculator(amount, [b.close for b in bars])
    if not res:
        ctx.reply(f"ما عندي بيانات كافية لـ {sym} 🤔")
        return True
    items, a = recent_news(ua, sym)
    res = news.adjust(*res, a["direction"]) if a["top"] else res
    mem = chat.memory(ctx.user_id)
    mem["symbol"] = sym
    chat.set_topic(ctx.user_id, "calc", calc={"symbol": sym, "amount": amount})
    ctx.reply(modes.calculator_text(name_of(ctx.user_id, ctx), sym, amount, res,
                                    news.news_line(sym, a), has_news=bool(a["top"])))
    return True


# ---------- «📰 أخبار الأسهم» ----------

BTN_NEWS = "📰 أخبار الأسهم"
NEWS_SYMBOLS = ["AAPL", "TSLA", "NVDA", "AMZN", "MSFT", "GOOGL", "META", "AMD"]
NEWS_MOOD = {1: "🟢 إيجابي", -1: "🔴 سلبي", 0: "⚪ محايد"}
NEWS_LEGEND = "🟢 إيجابي: الخبر حلو للسهم | 🔴 سلبي: الخبر مو حلو | ⚪ محايد: ما يأثر"
AR_DAYS = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"]


def arabic_time(created_at):
    """'2026-11-30 20:34' (UTC) -> 'أمس 11:34 م' in Saudi time."""
    try:
        t = datetime.strptime(created_at[:16], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return ""
    riyadh = __import__("zoneinfo").ZoneInfo("Asia/Riyadh")
    t = t.astimezone(riyadh)
    today = datetime.now(riyadh).date()
    if t.date() == today:
        day = "اليوم"
    elif (today - t.date()).days == 1:
        day = "أمس"
    elif (today - t.date()).days < 7:
        day = AR_DAYS[t.weekday()]
    else:
        day = f"{t.day}/{t.month}"
    hour = t.hour % 12 or 12
    return f"{day} {hour}:{t.minute:02d} {'ص' if t.hour < 12 else 'م'}"


def news_menu_rows():
    return [[(s, f"nw:{s}") for s in NEWS_SYMBOLS[:4]],
            [(s, f"nw:{s}") for s in NEWS_SYMBOLS[4:]],
            [("🔍 ابحث عن سهم ثاني", "nwsearch"), ("⬅️ رجوع للقائمة", "nwback")]]


def cmd_news_menu(ctx):
    text = "📰 أخبار الأسهم\nاختر السهم:"
    if ctx.callback:
        ctx.show(text, news_menu_rows())
    else:
        ctx.reply(text, buttons=news_menu_rows())
    return None


def stock_news_text(sym, items):
    name = f"{translate.company_ar(sym)} {sym}".strip()
    if not items:
        return f"📰 آخر أخبار {name}\n\nما لقيت خبر اليوم عن {name}."
    lines = [f"📰 آخر أخبار {name}"]
    for i, (it, t) in enumerate(zip(items[:3], translate.arabic_items(items[:3], sym)), 1):
        when = arabic_time(it.get("created_at", ""))
        lines.append(f"\n{i}) {t['title']}\n   {t['meaning']}\n   "
                     + (f"🕐 {when} | " if when else "") + NEWS_MOOD[t["direction"]])
    lines.append(f"\n{NEWS_LEGEND}")
    return "\n".join(lines)


def cb_news_sym(ctx, sym, refresh=False):
    sym = (sym or "").upper()
    if not re.fullmatch(r"[A-Z]{1,5}", sym):
        return None
    if refresh:
        news_source.clear_cache()
    items = news_source.get_news(sym, 72, 3)
    chat.memory(ctx.user_id)["symbol"] = sym
    rows = [[("🔄 تحديث", f"nwr:{sym}"), ("📰 أخبار الأسهم", "nwmenu")]]
    if ctx.callback:
        ctx.show(stock_news_text(sym, items), rows)
    else:
        ctx.reply(stock_news_text(sym, items), buttons=rows)
    return None


def cb_news_search(ctx, arg):
    pending[ctx.user_id] = {"kind": "newssym", "ts": time.time()}
    ctx.reply("🔍 اكتب اسم السهم أو رمزه (مثلاً: نتفلكس أو NFLX):", buttons=[[("↩️ إلغاء", "cancel")]])
    return None


def _news_sym_step(ctx):
    pending.pop(ctx.user_id, None)
    norm = chat.normalize(ctx.text)
    sym = chat.find_symbol(norm, set(alp.MARKET))
    if not sym:
        raw = ctx.text.strip().upper().lstrip("$")
        sym = raw if re.fullmatch(r"[A-Z]{1,5}", raw) else None
    if not sym:
        ctx.reply("ما عرفت السهم 🤔 اكتب رمزه بالإنجليزي مثل NFLX", buttons=[[("🔍 جرب مرة ثانية", "nwsearch")]])
        return
    cb_news_sym(ctx, sym)


def cb_news_back(ctx, arg):
    ctx.reply("رجعناك للقائمة 👇")  # a normal message re-sends the main keyboard
    return None


# ---------- IBKR OAuth: link / unlink, broker choice, subscription gate ----------

BTN_IBKR = "🔗 اربط حساب IBKR"


@app.route("/ibkr/callback")
def ibkr_callback():
    from flask import request
    try:
        uid, token_json = ibkr_oauth.handle_callback(request.args.to_dict())
    except Exception as e:
        print(f"ibkr callback: {type(e).__name__}")
        return "حصل خطأ، رجّع للبوت وحاول مرة ثانية.", 400
    if uid and token_json:
        try:
            storage.save_ibkr_token(uid, token_json)   # encrypted (AES-256) before it touches the DB
            notify(uid, "✅ تم ربط حساب IBKR بنجاح! بياناتك محفوظة مشفّرة، وتقدر تلغي الربط أي وقت.")
        except Exception as e:
            print(f"ibkr save: {type(e).__name__}")
        return "✅ تم الربط، ترجع للبوت في تليجرام.", 200
    return "ما اكتمل الربط. رجّع للبوت وحاول مرة ثانية.", 200


def ibkr_menu(ctx):
    uid = ctx.user_id
    linked = storage.has_ibkr(uid)
    status = "✅ مربوط" if linked else "❌ مو مربوط"
    lines = [f"🔗 حساب IBKR (سعودي 🇸🇦): {status}",
             "تربط حسابك عن طريق بوابة IBKR الرسمية: تفتح رابط بوابتك وتسجّل دخولك في صفحة IBKR "
             "نفسها. البوت ما يشوف باسوردك ولا 2FA أبداً — يكلّم بوابتك بس.",
             ""]
    if linked:
        st = ibkr_gateway.auth_status(storage.get_ibkr_token(uid))
        if st.get("ok") and st.get("authenticated"):
            lines.append("🟢 بوابتك شغّالة وجلستك فعّالة.")
        elif st.get("ok"):
            lines.append("🟡 بوابتك شغّالة بس جلستك مو فعّالة — افتح رابط بوابتك وسجّل دخول IBKR من جديد.")
        else:
            lines.append("🔴 ما قدرت أوصل لبوابتك الحين. تأكد إنها شغّالة.")
        rows = [[("🔄 تحقّق من الجلسة", "ibkr:check")], [("❌ الغاء الربط", "ibkr:unlink")], [("↩️ رجوع", "ibkrback")]]
    else:
        lines.append("خطوات الربط (مرة وحدة، تلقائي بالكامل):\n"
                     "1) اضغط «اربط IBKR» — يجهّز لك رابط بوابتك الخاص تلقائياً\n"
                     "2) افتح الرابط وسجّل دخول IBKR فيه بنفسك (باسوردك ما يوصل البوت)\n"
                     "3) وافق 2FA، ارجع واضغط «تحقّق من الجلسة»\n"
                     "بعدها يشتغل تلقائياً. ما تحتاج تلصق ولا تسوي أي شي بنفسك.")
        rows = [[("🔗 اربط IBKR", "ibkr:provision")],
                [("📖 الشرح الكامل", "ibkr:help")],
                [("↩️ رجوع", "ibkrback")]]
    ctx.reply("\n".join(lines), buttons=rows) if not ctx.callback else ctx.show("\n".join(lines), rows)
    return None


def cmd_ibkr(ctx):
    return ibkr_menu(ctx)


def cb_ibkr(ctx, arg):
    if arg == "unlink":
        if ibkr_fleet.enabled():
            ibkr_fleet.deprovision(ctx.user_id)   # stop + remove the user's own gateway
        storage.delete_ibkr_token(ctx.user_id)
        confirm(ctx, "تم إلغاء ربط IBKR وحذف بيانات بوابتك نهائياً من السيرفر.")
        return ibkr_menu(ctx)
    if arg == "provision":
        ctx.reply("⏳ أجهّز لك بوابتك الخاصة...")
        res = ibkr_fleet.provision(ctx.user_id)
        if not res.get("ok"):
            ctx.reply("🔴 ما قدرت أجهّز بوابتك الحين. حاول بعد شوي، ولو تكرّر بلّغ الدعم.",
                      buttons=[[("🔁 جرّب مرة ثانية", "ibkr:provision")], [("↩️ رجوع", "ibkrback")]])
            return None
        # store the URL + per-user secret, encrypted (AES-256); no password is ever involved
        storage.save_ibkr_token(ctx.user_id, ibkr_gateway.pack(res["url"], res.get("secret", "")))
        ctx.reply("✅ جهّزت بوابتك الخاصة فيك وحدك.\n\n"
                  "1) افتح رابطك وسجّل دخول IBKR فيه بنفسك (باسوردك ما يوصلنا أبداً):\n"
                  f"{res['url']}\n\n"
                  "2) وافق 2FA من جوالك، بعدين ارجع هنا واضغط «تحقّق من الجلسة».",
                  buttons=[[("🔄 تحقّق من الجلسة", "ibkr:check")], [("↩️ رجوع", "ibkrback")]])
        return None
    if arg == "check":
        st = ibkr_gateway.auth_status(storage.get_ibkr_token(ctx.user_id))
        if st.get("ok") and st.get("authenticated"):
            confirm(ctx, "🟢 جلستك فعّالة، كل شي تمام.")
        elif st.get("ok"):
            ctx.reply("🟡 البوابة شغّالة بس الجلسة انتهت. افتح رابط بوابتك وسجّل دخول IBKR من جديد.")
        else:
            ctx.reply("🔴 ما وصلت لبوابتك الحين. لو تكرّر، افتح رابطك وسجّل دخول IBKR من جديد.")
        return ibkr_menu(ctx)
    if arg == "help":
        ctx.reply("📖 باختصار: اضغط «اربط IBKR» ويجهّز لك البوت رابط بوابتك الخاص تلقائياً. "
                  "افتح الرابط، سجّل دخول IBKR فيه بنفسك ووافق 2FA، بعدين ارجع واضغط «تحقّق». "
                  "البوت ما يشوف باسوردك ولا 2FA أبداً، وما يطلب منك تلصق أي شي.")
        return ibkr_menu(ctx)
    return ibkr_menu(ctx)


def cb_ibkr_back(ctx, arg):
    ctx.reply("رجعناك للقائمة 👇")
    return None


# ---------- broker choice: 🇺🇸 أمريكي (Alpaca) / 🇸🇦 سعودي (IBKR) ----------

def broker_menu(ctx):
    u = storage.get_user(ctx.user_id) or {}
    broker = u.get("broker") or "alpaca"
    text = ("اختر الحساب اللي تتداول فيه:\n"
            f"{'✅ ' if broker == 'alpaca' else ''}Alpaca (أمريكي) — شغّال\n"
            f"{'✅ ' if broker == 'ibkr' else ''}IBKR (سعودي) — قيد التجهيز\n\n"
            "الحسابين منفصلين، وكل واحد له إعداداته لحاله.")
    rows = [[("Alpaca", "broker:alpaca"), ("IBKR", "broker:ibkr")]]
    ctx.reply(text, buttons=rows) if not ctx.callback else ctx.show(text, rows)
    return None


def cb_broker(ctx, arg):
    if arg not in ("alpaca", "ibkr"):
        return None
    if arg == "ibkr" and not storage.has_ibkr(ctx.user_id):
        ctx.reply("لازم تربط حساب IBKR أول.", buttons=[[("🔗 اربط حساب IBKR", "ibkrmenu")]])
        return None
    before = (storage.get_user(ctx.user_id) or {}).get("broker") or "alpaca"
    storage.set_setting(ctx.user_id, "broker", arg)
    name = "🇺🇸 أمريكي (Alpaca)" if arg == "alpaca" else "🇸🇦 سعودي (IBKR)"
    if before != arg:
        confirm(ctx, f"تم التبديل للسوق {name}")
    return broker_menu(ctx)


# ---------- subscription gate (used before any real trade) ----------

def subscription_ok(ctx):
    """True if the user may trade; otherwise replies and returns False. Admins always pass."""
    uid = ctx.user_id
    if is_admin(uid) or storage.is_subscribed(uid):
        return True
    ctx.reply("🔒 التداول يحتاج اشتراك فعّال.\n"
              "تواصل مع مشرف البوت لتفعيل اشتراكك. (تقدر تستخدم التحليل والأخبار بدون اشتراك.)",
              buttons=[[("💬 كلّم المشرف", "subcontact")]])
    return False


def cb_sub_contact(ctx, arg):
    admins = ", ".join(str(a) for a in ADMIN_IDS) or "-"
    return "راسل المشرف لتفعيل اشتراكك 👤"


# ---------- admin (only ADMIN_TELEGRAM_IDS; everyone else gets the normal "unknown" reply) ----------

def _fmt_day(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d") if ts else "-"


def _balances():
    """Live balance of every linked user in their current mode, fetched in parallel (admin only)."""
    from concurrent.futures import ThreadPoolExecutor
    users = [u for u in storage.all_users() if u["api_key_enc"] or u["live_key_enc"]]

    def one(u):
        mode = u["mode"] if storage.has_keys(u["telegram_id"], u["mode"]) else (
            "paper" if u["api_key_enc"] else "live")
        ua = trading.user_client(u["telegram_id"], mode)
        try:
            return u["telegram_id"], (mode, float(ua.account().equity)) if ua else (mode, None)
        except Exception:
            return u["telegram_id"], (mode, None)
    with ThreadPoolExecutor(max_workers=8) as ex:
        return dict(ex.map(one, users))


def admin_summary():
    users = storage.all_users()
    bal = _balances()
    pnl = storage.pnl_by_user()
    paper = sum(1 for u in users if u["mode"] == "paper")
    live = sum(1 for u in users if u["mode"] == "live")
    linked = sum(1 for u in users if u["api_key_enc"] or u["live_key_enc"])
    auto = sum(1 for u in users if u["auto_trade"])
    total = sum(d["realized"] for d in pnl.values())
    week = time.time() - 7 * 86400
    new_week = sum(1 for u in users if (u["created_at"] or 0) >= week)
    paper_total = sum(v for m, v in bal.values() if v and m == "paper")
    live_total = sum(v for m, v in bal.values() if v and m == "live")
    return (f"👑 لوحة الأدمن\n{SEP}\n"
            f"👥 المسجلين: {len(users)} (جديد هالأسبوع: {new_week})\n"
            f"🔗 ربطوا Alpaca: {linked}\n"
            f"💰 مجموع الأرصدة Live: {both(live_total)}\n"
            f"🧪 مجموع الأرصدة Paper: {both(paper_total)}\n"
            f"🧪 على Paper: {paper} | 💰 على Live: {live}\n"
            f"🤖 AUTO: {auto} | 🔔 MANUAL: {len(users) - auto}\n"
            f"💹 مجموع أرباح/خسائر الكل: {signed_both(total)}\n{SEP}\n"
            f"🤖 محرك التحليل: {engine_name()}")


def admin_buttons():
    return [[("👥 المستخدمين", "adm:users"), ("💹 الأرباح", "adm:pnl")],
            [("🔑 مفتاح Claude", "adm:key"), ("🗞️ مفتاح Finnhub", "adm:fh")],
            [("💳 الاشتراكات", "adm:subs")],
            [("🔄 تحديث", "adm:home")]]


def cmd_admin(ctx):
    if not is_admin(ctx.user_id):
        return cmd_unknown(ctx)
    ctx.reply(admin_summary(), buttons=admin_buttons())
    return None


def admin_users_text():
    users = storage.all_users()
    pnl = storage.pnl_by_user()
    bal = _balances()
    lines = [f"👥 المستخدمين ({len(users)})"]
    for i, u in enumerate(users, 1):
        d = pnl.get(u["telegram_id"], {"realized": 0.0, "wins": 0, "losses": 0, "open": 0})
        accts = []
        if u["api_key_enc"]:
            accts.append(f"Paper {u['paper_account'] or '✅'}")
        if u["live_key_enc"]:
            accts.append(f"Live {u['live_account'] or '✅'}")
        lines.append(f"{SEP}\n{i}) {u['first_name'] or '-'} {'@' + u['username'] if u['username'] else ''}\n"
                     f"ID: {u['telegram_id']} | سجل: {_fmt_day(u['created_at'])}\n"
                     f"الوضع: {mode_name(u['mode'])} | {style_of(u)} | {'🔔' if u['notify_on'] else '🔕'}\n"
                     f"الحسابات: {', '.join(accts) if accts else '❌ ما ربط'}\n"
                     + (f"الرصيد ({bal[u['telegram_id']][0].capitalize()}): "
                        f"{both(bal[u['telegram_id']][1]) if bal[u['telegram_id']][1] is not None else 'ما قدرت أقرأه'}\n"
                        if u["telegram_id"] in bal else "") +
                     f"الربح/الخسارة: {signed_both(d['realized'])} | ✅ {d['wins']} 🔻 {d['losses']} | مفتوحة {d['open']}")
    return "\n".join(lines)


def admin_pnl_text():
    users = {u["telegram_id"]: u for u in storage.all_users()}
    pnl = storage.pnl_by_user()
    rows = sorted(pnl.items(), key=lambda kv: kv[1]["realized"], reverse=True)
    lines = ["💹 الأرباح والخسائر لكل مستخدم"]
    if not rows:
        lines.append("ما فيه صفقات لسا.")
    for tid, d in rows:
        u = users.get(tid, {})
        lines.append(f"{'✅' if d['realized'] >= 0 else '🔻'} {u.get('first_name') or tid}: {signed_both(d['realized'])} "
                     f"({d['wins']} رابحة، {d['losses']} خاسرة)")
    return "\n".join(lines)


def cb_admin(ctx, arg):
    if not is_admin(ctx.user_id):
        return None  # silently ignore: nobody else sees admin
    back = [[("↩️ لوحة الأدمن", "adm:home")]]
    if arg == "home":
        ctx.show(admin_summary(), admin_buttons())
    elif arg == "users":
        ctx.reply(admin_users_text(), buttons=back)
    elif arg == "pnl":
        ctx.show(admin_pnl_text(), back)
    elif arg == "key":
        src = "من Render" if (os.environ.get("ANTHROPIC_API_KEY") or "").strip() else (
            "محفوظ من البوت" if ai.enabled() else "مو محطوط")
        rows = [[("🔑 حط / غيّر المفتاح", "adm:keyset")]]
        if ai.enabled() and src == "محفوظ من البوت":
            rows.append([("🗑️ احذف المفتاح", "adm:keydel")])
        ctx.show(f"🔑 مفتاح Claude: {src}\nمحرك التحليل الحين: {engine_name()}\n\n"
                 "المفتاح من console.anthropic.com ← API Keys. بدونه يشتغل المحلل المدمج.", rows + back)
    elif arg == "keyset":
        pending[ctx.user_id] = {"kind": "aikey", "ts": time.time()}
        ctx.reply("الصق مفتاح Claude (يبدأ بـ sk-ant-). بحذف رسالتك بعد ما أقرأها.", buttons=[[("↩️ إلغاء", "cancel")]])
    elif arg == "fh":
        state = "من Render" if (os.environ.get("FINNHUB_KEY") or os.environ.get("FINNHUB_API_KEY") or "").strip() else (
            "محفوظ من البوت" if news_source.finnhub_key() else "مو محطوط")
        ctx.show(f"🗞️ مفتاح Finnhub: {state}\nمصدر الأخبار: Finnhub أول، وإذا وقف Google News RSS.\n"
                 "المفتاح مجاني من finnhub.io (Dashboard ← API Key).",
                 [[("🔑 حط / غيّر مفتاح Finnhub", "adm:fhset")]] + back)
    elif arg == "fhset":
        pending[ctx.user_id] = {"kind": "fhkey", "ts": time.time()}
        ctx.reply("الصق مفتاح Finnhub. بحذف رسالتك بعد ما أقرأها.", buttons=[[("↩️ إلغاء", "cancel")]])
    elif arg == "subs":
        users = storage.all_users()
        subs = [u for u in users if storage.is_subscribed(u["telegram_id"])]
        lines = [f"💳 الاشتراكات: {len(subs)} فعّال من {len(users)} مستخدم", ""]
        rows = []
        for u in users[:30]:
            uid2 = u["telegram_id"]
            on = storage.is_subscribed(uid2)
            name = u.get("nickname") or u.get("first_name") or str(uid2)
            rows.append([(f"{'✅' if on else '⬜'} {name} ({uid2})",
                          f"adm:subtog:{uid2}")])
        ctx.reply("\n".join(lines), buttons=rows + back)
    elif arg.startswith("subtog:"):
        uid2 = int(arg.split(":")[1])
        on = not storage.is_subscribed(uid2)
        storage.set_subscription(uid2, on)
        try:
            notify(uid2, "✅ تم تفعيل اشتراكك! تقدر تبدأ التداول." if on else
                   "⏸️ تم إيقاف اشتراكك. تقدر تستخدم التحليل والأخبار، بس التداول موقوف.")
        except Exception:
            pass
        confirm(ctx, f"{'فعّلت' if on else 'ألغيت'} اشتراك {uid2}")
        cb_admin(ctx, "subs")
    elif arg == "keydel":
        ai.remove_key()
        confirm(ctx, "تم حذف مفتاح Claude. محرك التحليل الحين: المحلل المدمج")
    return None


def _fh_key_step(ctx):
    pending.pop(ctx.user_id, None)
    key = ctx.text.strip()
    tg.delete_message(ctx.chat_id, ctx.message_id)
    if not is_admin(ctx.user_id):
        return
    if not news_source.check_finnhub_key(key):
        ctx.reply("❌ Finnhub رفض المفتاح أو ما قدرت أوصل له.", buttons=[[("🔁 جرب مرة ثانية", "adm:fhset")]])
        return
    storage.set_app_setting(news_source.KEY_SETTING, key, secret=True)
    news_source.clear_cache()
    print(f"admin: user {ctx.user_id} saved a Finnhub key")
    confirm(ctx, "تم تفعيل Finnhub ✅ الأخبار الحين من Finnhub أول، وإذا وقف من Google News.")


def _ai_key_step(ctx):
    pending.pop(ctx.user_id, None)
    key = ctx.text.strip()
    tg.delete_message(ctx.chat_id, ctx.message_id)
    if not is_admin(ctx.user_id):
        return
    if not key.startswith("sk-ant-"):
        ctx.reply("هذا ما يشبه مفتاح Claude (لازم يبدأ بـ sk-ant-).", buttons=[[("🔁 جرب مرة ثانية", "adm:keyset")]])
        return
    try:
        ai.save_key(key)
    except ai.AIError as e:
        ctx.reply(f"❌ ما حفظت المفتاح: {e}", buttons=[[("🔁 جرب مرة ثانية", "adm:keyset")]])
        return
    print(f"admin: user {ctx.user_id} saved a Claude key")
    confirm(ctx, "تم تفعيل Claude ✅ محرك التحليل الحين: Claude")


# ---------- routes ----------

def cmd_unknown(ctx):
    return clarify(ctx)


def clarify(ctx):
    ctx.reply(f"وضح لي أكثر يا {name_of(ctx.user_id, ctx)} 🙏 تقصد سهم معين ولا تبي أفضل فرصة؟",
              buttons=[[("🔎 سهم معين", "ask:stock"), ("🎯 أفضل فرصة", "best:1")]])
    return None


def cb_ask(ctx, arg):
    return "اكتب لي اسم السهم بالعربي أو رمزه، مثلاً: تسلا، ابل، NVDA 👌"


# ---------- سليمان: free-text chat ----------

def _stock_chat(ctx, sym, greet=""):
    ua = user_alpaca(ctx)
    if not ua:
        return None
    try:
        bars = ua.daily_bars([sym]).get(sym)
        price = ua.last_price(sym)
        equity = _equity(ua)
    except alp.AuthError:
        return keys_rejected(ctx)
    if not bars:
        ctx.reply(f"{greet}ما لقيت بيانات لـ {sym} 🤔 متأكد من الاسم؟")
        return None
    r = mc_for(ctx.user_id, sym, bars, price, equity)
    if not r:
        ctx.reply(f"{greet}بيانات {sym} ما تكفي للتحليل الحين.")
        return None
    p = stage_mc_draft(ctx.user_id, r, equity)
    conf = conf_of(ctx.user_id)
    mood = {GREEN: "شكله حلو الحين 👌", YELLOW: "خلنا نصبر عليه شوي ⏳", RED: "ما أنصحك فيه الحين 🙅‍♂️"}[r["verdict"]]
    buy_row = [] if r["verdict"] == RED else [[("🤖 ادخل لي فيه تلقائي", f"pick:{sym}")]]
    _, news_a = recent_news(ua, sym)
    chat.set_topic(ctx.user_id, "stock")
    ctx.reply(f"{greet}{r['symbol']} سعره الحين {both(r['price'])}، {mood}\n"
              f"{VERDICT_LABEL[r['verdict']]}: {r['reason']}\n{news.news_line(sym, news_a)}\n{mc_lines(r, conf)}\n{SEP}\n"
              f"لو دخلت: {fmt_qty(p['qty'])} سهم بـ {both(p['amount_usd'])}\n"
              f"🎯 الهدف الأول {both(p['target1'])} | 🏁 الثاني {both(p['target2'])}\n🛑 الوقف {both(p['stop'])}",
              buttons=buy_row + (plan_buttons(sym) if buy_row else [[("🎯 أفضل فرصة", "best:1")]]))
    return None


def _buy_for_me(ctx, sym, mem):
    ua = user_alpaca(ctx)
    if not ua:
        return None
    name = name_of(ctx.user_id, ctx)
    conf = conf_of(ctx.user_id)
    try:
        equity = _equity(ua)
        if sym:
            r = mc_for(ctx.user_id, sym, ua.daily_bars([sym]).get(sym) or [], ua.last_price(sym), equity)
        else:
            ctx.reply(f"أبشر يا {name}، أدور لك أفضل سهم الحين وأسوي محاكاة 10,000 مسار 🔎")
            r = mc_best(ctx.user_id, ua)
    except alp.AuthError:
        return keys_rejected(ctx)
    if not r:
        ctx.reply("ما قدرت أجيب بيانات الحين، جرب بعد شوي 🙏")
        return None
    mem["symbol"] = r["symbol"]
    if r["verdict"] == RED:
        ctx.reply(f"صراحة يا {name}، {r['symbol']} ما أنصحك فيه الحين 🙅‍♂️ {r['reason']}.\n"
                  "ما بدخل فيه، تبي أدور لك سهم أحسن؟", buttons=[[("🎯 أفضل فرصة", "best:1")]])
        return None
    if r["mc"]["p_target1"] < conf:
        ctx.reply(f"صراحة يا {name}، أفضل شي لقيته {r['symbol']} بس نسبة النجاح {r['mc']['p_target1']}% "
                  f"وهي أقل من ثقتك {conf:g}%، فما بدخل 🙅‍♂️ نعوضها بفرصة أحسن إن شاء الله.",
                  buttons=[[("⚙️ إعدادات نسبي", "pct"), (f"📈 {r['symbol']}", f"stk:{r['symbol']}")]])
        return None
    p = stage_mc_draft(ctx.user_id, r, equity)
    ctx.reply(f"لقيت {r['symbol']} يا {name} 💪 بنسبة نجاح {r['mc']['p_target1']}% (فوق ثقتك {conf:g}%).\n"
              f"المبلغ {both(p['amount_usd'])}. أشيك على قواعد الانضباط وأدخل لك، وأبيع لحالي على الأهداف والوقف.")
    return cb_pick(ctx, r["symbol"])


def _feelings_data(ctx):
    mode = mode_of(ctx.user_id)
    start = time.time() - time.time() % 86400
    today = sum(float(t["realized_pnl"] or 0) for t in storage.closed_trades(ctx.user_id, mode, since=start))
    return today, len(storage.open_trades(ctx.user_id, mode))


def chat_reply(ctx):
    uid = ctx.user_id
    text = ctx.text.strip()
    norm = chat.normalize(text)
    name = name_of(uid, ctx)
    mem = chat.memory(uid)
    # Short typed keywords keep working like before (محفظتي، صفقاتي ...).
    if len(norm.split()) <= 3:
        fn = tg.match(text, LEGACY_ROUTES)
        if fn:
            return fn(ctx)
    if ai.enabled():
        reply = chat.claude_reply(ai, uid, name, text, lambda n, a: run_tool(ctx, n, a), mem)
        if reply:
            ctx.reply(reply)
            return None
    sym = chat.find_symbol(norm, set(alp.MARKET))
    if sym:
        mem["symbol"] = sym
    intents = chat.detect(norm)
    setting = chat.detect_setting(norm)
    greet = f"هلا {name} 👋 " if "greeting" in intents else ""
    beginner = is_beginner(uid)
    if try_calculator(ctx, norm, sym or (mem["symbol"] if "فيه" in norm else None)):
        return None
    if not sym and not setting and follow_up_reply(ctx, norm, mem):
        return None
    if "تداول عني" in norm and not any(w in norm for w in ("وقف", "اوقف", "لا ت")):
        return cmd_trade_for_me(ctx)
    asks_me = any(w in norm for w in ("اخبارك", "علومك", "اخبارك انت"))
    if "buy_or_wait" in intents and (sym or mem["symbol"]):
        return buy_or_wait_reply(ctx, sym or mem["symbol"])
    if "news" in intents and not asks_me and (sym or mem["symbol"]):
        return news_reply(ctx, sym or mem["symbol"])
    if "forecast" in intents and (sym or mem["symbol"]):
        return forecast_reply(ctx, sym or mem["symbol"])
    if "وقف الخطه" in norm or "الغ الخطه" in norm:
        return stop_plan(ctx)
    if "خطه" in norm and ("شهري" in norm or "شهر" in norm):
        return cb_plan(ctx, "start")
    if sym and any(w in norm for w in ("غالي", "رخيص", "قيمته", "قيمتها", "سعره الحقيقي")):
        return price_vs_average_text(ctx, sym)
    if any(w in norm for w in ("غلطاتي", "اخطايي", "اخطاي", "وش غلطت")):
        lessons = discipline.saved_lessons(uid)
        ctx.reply("📝 غلطاتك اللي حفظتها:\n" + "\n".join(f"• {m}" for m in lessons) if lessons
                  else f"ما عندي غلطات محفوظة لك للحين يا {name} 👍 أراجع صفقاتك كل جمعة.")
        return None
    if any(w in norm for w in ("باكتست", "جربتها", "اختبرتها", "جربت الاستراتيجيه")):
        ua_bt = trading.user_client(uid, mode_of(uid))
        if not ua_bt:
            return clarify(ctx)
        ctx.reply("⏳ أجربها على بيانات سنين، أرسل لك النتيجة أول ما تخلص...")
        u_bt = storage.get_user(uid)
        kw = {} if "وحش" in norm else {"buy_dip_pct": float(u_bt["buy_dip_pct"]), "tp_pct": float(u_bt["tp_pct"]),
                                       "sl_pct": float(u_bt["sl_pct"])}
        strategy = "beast" if "وحش" in norm else "dip"

        def run_bt():
            try:
                notify(uid, discipline.backtest_text(discipline.cached_backtest(ua_bt, strategy, **kw)))
            except Exception as e:
                print(f"backtest: user {uid}: {type(e).__name__}: {e}")
                notify(uid, "ما قدرت أجرب الاستراتيجية الحين، جرب بعد شوي 🙏")
        threading.Thread(target=run_bt, daemon=True).start()
        return None
    if "وضع الوحش" in norm or norm in ("الوحش", "وحش"):
        return cmd_beast(ctx)
    if "وضع المبتدي" in norm:
        return cmd_beginner(ctx)
    if "stop_auto" in intents:
        u = storage.get_user(uid)
        if u.get("beast_on") and u.get("auto_trade") and not u.get("full_auto"):
            storage.set_setting(uid, "auto_trade", 0)
            ctx.reply(f"✅ تم يا {name}، وقفت تداول الوحش عنك 🛑 (وضع الوحش صار يسألك قبل كل صفقة)")
            return None
        storage.set_setting(uid, "full_auto", 0)
        storage.set_setting(uid, "auto_trade", 0)
        proposals.pop(uid, None)
        ctx.reply(f"✅ تم يا {name}، وقفت التداول التلقائي 🛑"
                  + ("\nالصفقات المفتوحة يبقى وقف الخسارة حقها شغال." if u["full_auto"] or u["auto_trade"] else
                     "\n(كان موقف أصلاً)"))
        return None
    if setting:
        field, value = setting
        if apply_setting(ctx, field, value, show=False):
            ctx.reply(f"أبشر يا {name} 👌 من الحين {SETTING_NAMES[field]} = {setting_shown(field, value)}")
        return None
    if "start_auto" in intents:
        return cmd_full_auto(ctx)
    saudi = chat.find_saudi(norm)
    if saudi and not sym:
        ctx.reply(f"{greet}{saudi} سهم سعودي يا {name} 🇸🇦 الأسهم السعودية بتجي مع ربط IBKR إن شاء الله، "
                  "للحين أتداول لك الأمريكي من Alpaca.")
        return None
    if "loss" in intents:
        today, open_n = _feelings_data(ctx)
        ctx.reply(f"لا تزعل يا {name} 🤍 الخسارة جزء من اللعبة، وأهم شي راس المال يبقى.\n"
                  f"اليوم: {signed_both(today)} | صفقات مفتوحة: {open_n}\n"
                  "اللي أنصحك فيه: لا تطارد الخسارة بصفقة متهورة، خل الوقف يشتغل، وخفف نسبة الدخول شوي لين ترتاح. "
                  "وأنا معك، بنعوضها إن شاء الله 💪",
                  buttons=[[("📂 صفقاتي", "trades"), ("⚙️ إعدادات نسبي", "pct")]])
        return None
    if "fear" in intents:
        ctx.reply(f"طبيعي تخاف يا {name} 😊 كل المتداولين يخافون. اللي يطمنك:\n"
                  "• كل صفقة لها وقف خسارة، يعني الخسارة محددة من البداية\n"
                  f"• ما أدخل إلا إذا نسبة النجاح فوق ثقتك {conf_of(uid):g}%\n"
                  "• تقدر تبدأ على Paper (فلوس وهمية) لين تتعود\nتبي أشوف لك فرصة الحين وأقول لك نسبتها؟",
                  buttons=[[("🎯 أفضل فرصة", "best:1"), ("⚙️ إعدادات نسبي", "pct")]])
        return None
    if "win" in intents:
        today, _ = _feelings_data(ctx)
        ctx.reply(f"يا سلام يا {name} 🎉 مبروك! اليوم {signed_both(today)}. لا تطمع، خل الأهداف تشتغل 😉")
        return None
    if "buy_for_me" in intents and (sym or "best" in intents or mem["symbol"]):
        target = sym or (None if "best" in intents else mem["symbol"])
        return _buy_for_me(ctx, target, mem)
    if "how_many" in intents:
        target = sym or mem["symbol"]
        if not target:
            ctx.reply(f"أي سهم تقصد يا {name}؟ قول لي اسمه وأحسب لك كم تشتري 👌")
            return None
        return _beginner_stock(ctx, target) if beginner else _stock_chat(ctx, target, greet)
    if "whales" in intents:
        return cmd_whales(ctx)
    if "scalp" in intents:
        return cmd_scalp(ctx)
    if "best" in intents:
        return cmd_b_buy(ctx) if beginner else cmd_best(ctx)
    if sym or ("opinion" in intents and mem["symbol"]):
        if beginner:
            return _beginner_stock(ctx, sym or mem["symbol"])
        return _stock_chat(ctx, sym or mem["symbol"], greet)
    if "balance" in intents:
        return cmd_fund(ctx)
    if "trades" in intents:
        return cmd_trades(ctx)
    if "how_are_you" in intents:
        ctx.reply(f"{greet}بخير الحمد لله يا {name} 😄 وأنت وش أخبارك؟ تبي أشوف لك وش وضع السوق اليوم؟",
                  buttons=[[("🎯 أفضل فرصة", "best:1"), ("💼 محفظتي", "trades")]])
        return None
    if "what_do" in intents:
        ctx.reply(f"أتابع لك السوق يا {name} 👀 أدور الفرص، وأحلل الأسهم، وأتداول عنك لو شغلت التداول التلقائي، "
                  "وأنبهك وقت الشراء والبيع. اسألني عن أي سهم، مثلاً: «وش رايك بتسلا؟»")
        return None
    if "bored" in intents:
        ctx.reply(f"ملل؟ 😅 تعال نسولف عن الفلوس يا {name}! تبي أطلع لك أفضل سهم اليوم ونشوف نسبته؟",
                  buttons=[[("🎯 أفضل فرصة", "best:1"), ("📉 سهم نازل", "dipmenu")]])
        return None
    if "thanks" in intents:
        ctx.reply(f"العفو يا {name} 🤍 أنا بالخدمة دايم.")
        return None
    if "greeting" in intents:
        today, open_n = _feelings_data(ctx)
        ctx.reply(f"هلا والله يا {name} 👋 نورت! عندك {open_n} صفقة مفتوحة، واليوم {signed_both(today)}.\n"
                  "وش تبي نسوي؟ اسألني عن سهم أو قل «شوف لي سهم حلو».")
        return None
    if "opinion" in intents:
        ctx.reply(f"على أي سهم تبي رايي يا {name}؟ قول لي اسمه 👌",
                  buttons=[[("🎯 أفضل فرصة", "best:1")]])
        return None
    return clarify(ctx)


def run_tool(ctx, name, args):
    """Tools for Claude: real data only, scoped to this user."""
    uid = ctx.user_id
    mode = mode_of(uid)
    ua = trading.user_client(uid, mode)
    if name == "get_settings":
        u = storage.get_user(uid)
        return {k: u[k] for k in ("trade_pct", "day_stop_pct", "week_stop_pct", "tp_pct", "t2_pct", "sl_pct",
                                  "conf_min", "mode", "full_auto")}
    if name == "set_setting":
        ok = apply_setting(ctx, args["name"], float(args["value"]), show=False)
        return {"ok": bool(ok)}
    if name == "set_auto_trading":
        if args.get("on"):
            return {"ok": False, "note": "التشغيل يحتاج تأكيد من شاشة التداول التلقائي", "shown": bool(cmd_full_auto(ctx) or True)}
        storage.set_setting(uid, "full_auto", 0)
        storage.set_setting(uid, "auto_trade", 0)
        proposals.pop(uid, None)
        return {"ok": True, "auto": "off"}
    if not ua:
        return {"error": "حساب Alpaca مو مربوط"}
    equity = _equity(ua)
    if name == "get_account":
        a = ua.account()
        return {"mode": mode, "equity_sar": round(float(a.equity) * SAR_RATE, 2), "cash_sar": round(float(a.cash) * SAR_RATE, 2),
                "equity_usd": float(a.equity), "day_change_sar": round((float(a.equity) - float(a.last_equity)) * SAR_RATE, 2)}
    if name == "get_trades":
        start = time.time() - time.time() % 86400
        return {"open": [{"symbol": t["symbol"], "qty": t["qty"], "entry_sar": round(float(t["entry_price"]) * SAR_RATE, 2),
                          "stop_sar": round(float(t["stop"]) * SAR_RATE, 2), "target1_sar": round(float(t["target1"]) * SAR_RATE, 2)}
                         for t in storage.open_trades(uid, mode)],
                "today_pnl_sar": round(sum(float(t["realized_pnl"] or 0) for t in storage.closed_trades(uid, mode, since=start)) * SAR_RATE, 2)}
    if name in ("analyze_stock", "best_pick"):
        if name == "best_pick":
            r = mc_best(uid, ua)
        else:
            sym = str(args.get("symbol", "")).upper()
            r = mc_for(uid, sym, ua.daily_bars([sym]).get(sym) or [], ua.last_price(sym), equity)
        if not r:
            return {"error": "ما فيه بيانات"}
        p = stage_mc_draft(uid, r, equity)
        return {"symbol": r["symbol"], "price_sar": round(r["price"] * SAR_RATE, 2), "verdict": VERDICT_LABEL[r["verdict"]],
                "reason": r["reason"], "success_pct_10000_sims": r["mc"]["p_target1"], "user_confidence_pct": conf_of(uid),
                "qty": p["qty"], "amount_sar": p["amount_sar"], "target1_sar": round(p["target1"] * SAR_RATE, 2),
                "target2_sar": round(p["target2"] * SAR_RATE, 2), "stop_sar": round(p["stop"] * SAR_RATE, 2)}
    if name == "buy_for_me":
        sym = args.get("symbol")
        _buy_for_me(ctx, str(sym).upper() if sym else None, chat.memory(uid))
        return {"ok": True, "note": "تم إرسال تفاصيل الدخول للمستخدم"}
    return {"error": "أداة غير معروفة"}


# Order matters: more specific triggers first.
BUTTON_ROUTES = [
    (BTN_B_BUY, lambda ctx: cmd_b_buy(ctx)), (BTN_B_BAL, lambda ctx: cmd_b_bal(ctx)),
    (BTN_B_HELP, lambda ctx: cmd_b_help(ctx)), (BTN_BEGINNER, lambda ctx: cmd_beginner(ctx)),
    (BTN_B_AUTO, lambda ctx: cmd_trade_for_me(ctx)), (BTN_BEAST_AUTO, lambda ctx: cmd_beast_auto(ctx)),
    (BTN_NEWS, lambda ctx: cmd_news_menu(ctx)),
    (BTN_BEAST, lambda ctx: cmd_beast(ctx)),
    (BTN_FULL_AUTO, lambda ctx: cmd_full_auto(ctx)), (BTN_TODAY, lambda ctx: cmd_today(ctx)),
    (BTN_WHALES, lambda ctx: cmd_whales(ctx)), (BTN_SCALP, lambda ctx: cmd_scalp(ctx)),
    (BTN_STATUS, lambda ctx: cmd_status(ctx)), (BTN_KILL, lambda ctx: cmd_kill(ctx)),
    (BTN_LIVE, lambda ctx: cmd_go_live(ctx)),
    (BTN_DIP, lambda ctx: cmd_dip(ctx)), (BTN_PCT, cmd_pct),
    (BTN_SIGNUP, lambda ctx: cmd_signup(ctx)), (BTN_FUND, lambda ctx: cmd_fund(ctx)),
    (BTN_IBKR, lambda ctx: cmd_ibkr(ctx)), ("🇸🇦/🇺🇸 السوق", lambda ctx: broker_menu(ctx)),
    (BTN_LINK, lambda ctx: cmd_link(ctx)), ("الوضع: Paper", lambda ctx: cmd_mode(ctx)),
    ("الوضع: Live", lambda ctx: cmd_mode(ctx)),
]

ROUTES = BUTTON_ROUTES + [
    ("/admin", lambda ctx: cmd_admin(ctx)),
    ("/start", cmd_start), ("/help", cmd_start), ("/cancel", cmd_cancel),
    ("/ربط", cmd_link), ("/link", cmd_link),
    ("تداول تلقائي كامل", cmd_full_auto), ("أفضل سهم اليوم", cmd_today), ("افضل سهم اليوم", cmd_today),
    ("سهم نازل", cmd_dip),
    ("الحيتان", cmd_whales), ("الحوت", cmd_whales), ("حيتان", cmd_whales),
    ("مضاربه", cmd_scalp), ("مضاربة", cmd_scalp), ("سكالب", cmd_scalp),
    ("الحالة", cmd_status), ("حالة", cmd_status), ("status", cmd_status), ("وضعي", cmd_status),
    ("ايقاف الكل", cmd_kill), ("إيقاف الكل", cmd_kill), ("كيل", cmd_kill), ("kill", cmd_kill),
    ("طوارئ", cmd_kill), ("وقف كلشي", cmd_kill), ("اوقف كل شي", cmd_kill),
    ("تشغيل لايف", cmd_go_live), ("شغل لايف", cmd_go_live), ("لايف", cmd_go_live), ("live", cmd_go_live),
    ("التسجيل في Alpaca", cmd_signup), ("شحن", cmd_fund),
    ("ربط حساب", cmd_link), ("تسجيل جديد", cmd_link), ("ربط", cmd_link),
    ("افضل 3", cmd_top3), ("أفضل 3", cmd_top3),
    ("أفضل فرصة", cmd_best), ("افضل فرصة", cmd_best),
    ("تحليل", cmd_ai_analysis),
    ("بيع اسهمي", cmd_sell), ("بيع أسهمي", cmd_sell),
    ("محفظتي", cmd_portfolio),
    ("التقرير", cmd_report),
    ("سجل الارباح", cmd_pnl), ("سجل الأرباح", cmd_pnl),
    ("الاعدادات", cmd_settings), ("الإعدادات", cmd_settings),
    ("MANUAL", cmd_manual), ("AUTO", cmd_auto),
    ("الوضع", cmd_mode),
    ("حسابي", cmd_account),
    ("صفقاتي", cmd_trades), ("الأسهم", cmd_stocks), ("الاسهم", cmd_stocks),
]

CALLBACKS = {
    "link": cb_link, "linkmenu": lambda ctx, a: cmd_link(ctx), "cancel": cb_cancel,
    "mode": cb_mode, "modemenu": lambda ctx, a: mode_menu(ctx), "style": cb_style,
    "best": cb_best, "stocks": lambda ctx, a: cmd_stocks(ctx), "stk": cb_stock, "ais": cb_ai_stock,
    "de": cb_draft_entry, "dev": cb_draft_entry_value, "da": cb_draft_adj, "dav": cb_draft_adj_value,
    "dshow": cb_draft_show, "buy": cb_buy, "buyok": cb_buy_ok, "noop": cb_noop,
    "trades": lambda ctx, a: cmd_trades(ctx), "trd": cb_trade, "adj": cb_adj, "adjv": cb_adj_value,
    "ed": cb_edit_typed, "sellh": cb_sell_half, "sella": cb_sell_all, "sellok": cb_sell_ok,
    "sellmenu": lambda ctx, a: cmd_sell(ctx), "sp": cb_sell_pos, "spx": cb_sell_pos_confirm, "spok": cb_sell_pos_ok,
    "report": lambda ctx, a: cmd_report(ctx), "pnl": lambda ctx, a: cmd_pnl(ctx), "cxp": cb_cancel_pending,
    "settings": cb_settings, "amounts": cb_amounts, "set": cb_set, "setv": cb_set_value, "seti": cb_set_input,
    "notify": cb_notify, "unlink": cb_unlink,
    "adm": lambda ctx, a: cb_admin(ctx, a), "fund": cb_fund,
    "fa": cb_full_auto, "pgo": cb_prop_go, "pskip": cb_prop_skip, "pno": cb_prop_no,
    "skauto": cb_skill_auto,
    "status": lambda ctx, a: cmd_status(ctx), "kill": lambda ctx, a: cmd_kill(ctx),
    "unkill": cb_unkill, "golive": lambda ctx, a: (cb_golive(ctx, a) if a else cmd_go_live(ctx)),
    "today": cb_today, "pick": cb_pick, "nick": lambda ctx, a: cb_nick(ctx, a),
    "pct": lambda ctx, a: cmd_pct(ctx), "ask": cb_ask, "dipmenu": lambda ctx, a: cmd_dip(ctx),
    "beg": lambda ctx, a: cb_beginner(ctx, a), "beast": lambda ctx, a: cb_beast(ctx, a),
    "beastamt": lambda ctx, a: cb_beast_amount(ctx, a), "bgo": lambda ctx, a: cb_beast_go(ctx, a),
    "bno": lambda ctx, a: cb_beast_no(ctx, a), "calc": lambda ctx, a: cb_calc(ctx, a),
    "plan": lambda ctx, a: cb_plan(ctx, a),
    "tfm": lambda ctx, a: cb_trade_for_me(ctx, a), "bauto": lambda ctx, a: cb_beast_auto(ctx, a),
    "nw": lambda ctx, a: cb_news_sym(ctx, a), "nwr": lambda ctx, a: cb_news_sym(ctx, a, refresh=True),
    "nwmenu": lambda ctx, a: cmd_news_menu(ctx), "nwsearch": lambda ctx, a: cb_news_search(ctx, a),
    "nwback": lambda ctx, a: cb_news_back(ctx, a),
    "ibkrmenu": lambda ctx, a: cmd_ibkr(ctx), "ibkr": lambda ctx, a: cb_ibkr(ctx, a),
    "ibkrback": lambda ctx, a: cb_ibkr_back(ctx, a),
    "brokermenu": lambda ctx, a: broker_menu(ctx), "broker": lambda ctx, a: cb_broker(ctx, a),
    "subcontact": lambda ctx, a: cb_sub_contact(ctx, a),
}

COMMANDS = [("start", "القائمة الرئيسية"), ("cancel", "إلغاء")]
LEGACY_ROUTES = ROUTES

threading.Thread(target=run_web, daemon=True).start()
tg.start_bot_thread(ROUTES, chat_reply, intercept, keyboard_for, COMMANDS, CALLBACKS)


def _news_selfcheck():
    for name, fn in (("finnhub", news_source._finnhub), ("google", news_source._google)):
        try:
            res = fn("AAPL", 72, 3)
            print(f"news check: {name} -> {'no key' if res is None else f'{len(res)} items'}"
                  + (f", latest: {res[0]['headline'][:60]!r}" if res else ""))
        except Exception as e:
            print(f"news check: {name} failed: {type(e).__name__}: {str(e)[:80]}")


def _translate_selfcheck():
    for name, fn in (("mymemory", translate._mymemory), ("google", translate._google)):
        try:
            print(f"translate check: {name} -> {fn('Apple shares rise after strong iPhone sales')!r}")
        except Exception as e:
            print(f"translate check: {name} failed: {type(e).__name__}: {str(e)[:80]}")


threading.Thread(target=_news_selfcheck, daemon=True).start()
threading.Thread(target=_translate_selfcheck, daemon=True).start()
print(crypto_vault._selftest())
print(f"ibkr oauth: configured={ibkr_oauth.configured()} verified={ibkr_oauth.verified()}")
print("البوت اشتغل في الكلاود ✅")


# ---------- background: AAPL alerts, trade management, buy/sell signals, AUTO entries ----------

_auth_warned = set()


def check_alerts_once():
    for uid in storage.linked_user_ids():
        u = storage.get_user(uid) or {}
        ua = trading.user_client(uid, u.get("mode") or "paper") or trading.user_client(uid, "paper") \
            or trading.user_client(uid, "live")
        if not ua:
            continue
        try:
            price = ua.last_price(WATCH_SYMBOL)
        except alp.AuthError:
            if uid not in _auth_warned:
                _auth_warned.add(uid)
                print(f"alerts: user {uid} keys rejected, skipping")
            continue
        except Exception as e:
            print(f"alerts: user {uid} price error: {type(e).__name__}: {e}")
            continue
        _auth_warned.discard(uid)
        if price <= 0:
            continue
        last = u.get("last_alert") or ""
        msg, new = None, last
        if price >= ALERT_HIGH and last != "high":
            msg, new = (f"🔴 حان وقت البيع؟ {WATCH_SYMBOL} وصل {both(price)}\n"
                        f"فوق حد البيع {both(ALERT_HIGH)}"), "high"
        elif price <= ALERT_LOW and last != "low":
            msg, new = (f"🟢 حان وقت الشراء؟ {WATCH_SYMBOL} نزل {both(price)}\n"
                        f"تحت حد الشراء {both(ALERT_LOW)}"), "low"
        elif ALERT_LOW < price < ALERT_HIGH:
            new = ""
        if msg and u.get("notify_on", 1):
            try:
                tg.send_message(uid, msg, buttons=[[(f"📈 {WATCH_SYMBOL}", f"stk:{WATCH_SYMBOL}")]])
                print(f"alerts: sent {new} alert to user {uid} at {price:.2f}")
            except Exception as e:
                print(f"alerts: could not notify user {uid}: {e}")
                continue
        if new != last:
            storage.set_last_alert(uid, new)


def manage_trades_once():
    run_proposals_once()
    try:
        beast_eod_once()
    except Exception as e:
        print(f"beast eod: {type(e).__name__}: {e}")
    users = sorted({t["telegram_id"] for t in storage.open_trades() + storage.pending_entries()})
    for uid in users:
        try:
            trading.manage_user(uid, notify, notify)
        except Exception as e:
            print(f"manage: user {uid}: {type(e).__name__}: {e}")


def _today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def signals_user(uid):
    """MANUAL: «حان وقت الشراء/البيع» notifications. AUTO: enter strong setups itself."""
    u = storage.get_user(uid)
    mode = u["mode"]
    ua = trading.user_client(uid, mode)
    if not ua or not ua.clock().is_open:
        return
    acct = ua.account()
    equity = float(acct.equity)
    positions = ua.positions()
    managed = {t["symbol"] for t in storage.open_trades(uid, mode)}
    pending_syms = {t["symbol"] for t in storage.pending_entries(uid) if t["mode"] == mode}
    tp, sl = float(u["tp_pct"]), float(u["sl_pct"])

    # Sell signals for stocks the bot doesn't manage (bot trades get theirs from manage_user).
    if u["notify_on"] and not u["auto_trade"]:
        for p in positions:
            if p.symbol in managed:
                continue
            gain = float(p.unrealized_plpc) * 100
            kind = "tp" if gain >= tp else "sl" if gain <= -sl else None
            key = f"sell:{p.symbol}:{kind}:{_today()}"
            if kind and not storage.signal_sent_recently(uid, key, 86400):
                storage.mark_signal(uid, key)
                why = (f"ربحك {gain:+.2f}% وصل نسبة جني الربح (+{tp:g}%)" if kind == "tp"
                       else f"خسارتك {gain:+.2f}% وصلت وقف الخسارة (-{sl:g}%)")
                notify(uid, f"🔴 حان وقت البيع - {p.symbol}\nالسعر: {both(p.current_price)}\n{why}\n"
                            f"لو بعت الكل: {signed_both(p.unrealized_pl)}",
                       buttons=[[("💸 بيع الكل", f"spx:{p.symbol}:all"), ("💸 بيع النص", f"spx:{p.symbol}:half")],
                                [("⏳ خليها", "noop")]])

    held = {p.symbol for p in positions}
    ranked = alp.scan(ua, [s for s in held if is_stock_symbol(s)])
    greens = []
    for ind in ranked:
        if ind["symbol"] in managed | pending_syms:
            continue
        v, reason, _ = verdict(ind, float(u["buy_dip_pct"]))
        if v == GREEN:
            greens.append((ind, reason))

    if u.get("beast_on"):
        beast_user(uid)
        return
    if u["full_auto"]:
        full_auto_user(uid)
        return
    if u["auto_trade"]:
        open_now = storage.open_trades(uid, mode)
        if len(open_now) >= int(u["max_open"]):
            return
        loss_usd = trading.realized_loss_today_usd(uid, mode)
        if loss_usd * SAR_RATE >= float(u["max_loss_sar"]):
            key = f"maxloss:{_today()}"
            if not storage.signal_sent_recently(uid, key, 86400):
                storage.mark_signal(uid, key)
                notify(uid, f"🧯 وقفت الدخول التلقائي اليوم: الخسارة {both(loss_usd)} وصلت أقصى خسارة "
                            f"{sar_amount(u['max_loss_sar'])}. الصفقات المفتوحة يكمل البوت إدارتها.")
            return
        for ind, reason in greens:
            if ind["symbol"] in held:
                continue
            price = ua.last_price(ind["symbol"])
            p = user_plan(uid, ind["symbol"], price if price > 0 else ind["close"], equity)
            if p["qty"] <= 0:
                continue
            print(f"auto: user {uid} entering {ind['symbol']} x{p['qty']} ({mode})")
            notify(uid, f"🟢 حان وقت الشراء - {ind['symbol']} (AUTO)\nليش: {reason}")
            guarded_open(uid, mode, p, "auto", notify, market_price=price, reason=reason, ind=ind, verdict_value=GREEN)
            return
        return

    if not u["notify_on"]:
        return
    sent = 0
    for ind, reason in greens:
        key = f"buy:{ind['symbol']}:{_today()}"
        if storage.signal_sent_recently(uid, key, 86400):
            continue
        storage.mark_signal(uid, key)
        price = ua.last_price(ind["symbol"])
        if price > 0:
            ind = dict(ind, close=price)
        p = new_draft(uid, ind["symbol"], ind["close"], equity, ind["close"])
        notify(uid, f"🟢 حان وقت الشراء - {ind['symbol']}\nالسعر: {both(ind['close'])}\nليش: {reason}\n\n"
                    + plan_text(p), buttons=plan_buttons(ind["symbol"]))
        sent += 1
        if sent >= 2:
            break


def deposits_once():
    """New cash deposits at Alpaca -> «💰 وصل شحن» with the new balance. First run only records a baseline."""
    for uid in storage.linked_user_ids():
        for mode in ("live", "paper"):
            if not storage.has_keys(uid, mode):
                continue
            ua = trading.user_client(uid, mode)
            try:
                acts = ua.deposits()
            except Exception as e:
                print(f"deposits: user {uid} {mode}: {type(e).__name__}")
                continue
            key = f"dep:{uid}:{mode}"
            seen = storage.get_app_setting(key)
            ids = [a.get("id") for a in acts if a.get("id")]
            if ids:
                storage.set_app_setting(key, ids[0])
            if seen is None:
                continue  # baseline
            new = []
            for a in acts:
                if a.get("id") == seen:
                    break
                new.append(a)
            if not new:
                continue
            try:
                acct = ua.account()
                bal = f"\nرصيدك الجديد: {both(acct.equity)} | الكاش: {both(acct.cash)}"
            except Exception:
                bal = ""
            for a in reversed(new):
                amt = float(a.get("net_amount") or 0)
                notify(uid, f"💰 وصل شحن لحسابك في Alpaca ({mode_name(mode)}): {signed_both(amt)}{bal}")
                print(f"deposits: user {uid} {mode} deposit seen")


def signals_once():
    for uid in storage.linked_user_ids():
        try:
            signals_user(uid)
        except alp.AuthError:
            print(f"signals: user {uid} keys rejected")
        except trading.TradeError as e:
            print(f"signals: user {uid}: {e}")
        except Exception as e:
            print(f"signals: user {uid}: {type(e).__name__}: {e}")


def background_loop():
    last = {"alerts": 0, "manage": 0, "signals": 0, "deposits": 0, "dips": 0, "morning": 0, "market": 0, "weekly": 0, "planreport": 0, "newsalerts": 0}
    jobs = [("manage", MANAGE_EVERY, manage_trades_once), ("alerts", ALERT_EVERY, check_alerts_once),
            ("signals", SIGNAL_EVERY, signals_once), ("deposits", 600, deposits_once),
            ("dips", SIGNAL_EVERY, dip_alerts_once), ("morning", 60, morning_once),
            ("market", 60, market_events_once), ("weekly", 60, weekly_review_once),
            ("planreport", 60, monthly_plan_once), ("newsalerts", SIGNAL_EVERY, news_alerts_once)]
    while True:
        now = time.time()
        for name, every, fn in jobs:
            if now - last[name] >= every:
                last[name] = now
                try:
                    fn()
                except Exception as e:
                    print(f"{name}: loop error: {type(e).__name__}: {e}")
        time.sleep(5)


if __name__ == "__main__":
    background_loop()
