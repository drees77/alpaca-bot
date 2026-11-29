import os
import re
import sys
import threading
import time

# Render pipes stdout (not a TTY), so print() is block-buffered and never shows
# up in the logs. Line-buffer it so every print appears immediately.
sys.stdout.reconfigure(line_buffering=True)
sys.stderr.reconfigure(line_buffering=True)

from flask import Flask

import ai
import alpaca_service as alp
import storage
import telegram_bot as tg
import trading
from plan import SAR_RATE, both, make_plan, plan_text, signed_both

app = Flask(__name__)


@app.route('/')
def home():
    return "Bot is alive!"


def run_web():
    app.run(host='0.0.0.0', port=int(os.environ.get("PORT", 10000)))


threading.Thread(target=run_web, daemon=True).start()

WATCH_SYMBOL = "AAPL"
ALERT_HIGH = 280.0
ALERT_LOW = 240.0
ALERT_EVERY = 300        # AAPL alerts: every 5 minutes
MANAGE_EVERY = 60        # open trades: every minute
AUTO_EVERY = 900         # automatic entries: every 15 minutes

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


def confirm(ctx, text):
    """Every change sends its own confirmation message (stays in the chat as a record)."""
    ctx.reply("✅ " + text)


def risk_amount_text(uid, pct):
    ua = trading.user_client(uid, mode_of(uid))
    try:
        equity = float(ua.account().equity) if ua else 0
    except Exception:
        equity = 0
    return f" (≈ {both(equity * pct / 100)} لكل صفقة)" if equity else ""


# ---------- buttons ----------

BTN_AI = "🤖 تحليل AI"
BTN_BEST = "🎯 أفضل فرصة AI"
BTN_TOP3 = "🏆 أفضل 3 فرص"
BTN_STOCKS = "📈 الأسهم"
BTN_PORTFOLIO = "💼 محفظتي"
BTN_TRADES = "📂 صفقاتي"
BTN_AUTO = "⚡ التداول التلقائي"
BTN_MODE = "🔁 Paper / Live"
BTN_ACCOUNT = "👤 حسابي"
BTN_SETTINGS = "⚙️ الإعدادات / تبديل"
BTN_LINK = "🔗 ربط حسابي"
KEYBOARD = [
    [BTN_AI, BTN_BEST],
    [BTN_TOP3, BTN_STOCKS],
    [BTN_PORTFOLIO, BTN_TRADES],
    [BTN_AUTO, BTN_MODE],
    [BTN_ACCOUNT, BTN_SETTINGS],
    [BTN_LINK],
]


def mode_of(uid):
    return (storage.get_user(uid) or {}).get("mode") or "paper"


def mode_name(mode):
    return trading.mode_label(mode)


def not_linked_text(mode):
    return (f"🔗 لازم تربط حساب Alpaca {mode_name(mode)} حقك أول.\n"
            f"اضغط «{BTN_LINK}»")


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


def plan_for(uid, ind, acct):
    u = storage.get_user(uid)
    n = account_numbers(acct)
    return make_plan(ind["symbol"], ind["close"], ind["atr14"], n["equity"], n["buying_power"],
                     float(u["risk_pct"]), float(u["trade_usd"]))


# ---------- multi-step input (linking keys, editing numbers) ----------

pending = {}  # user id -> {"kind": "link"|"edit", ...}
INPUT_TIMEOUT = 600
KEY_RE = re.compile(r"^[A-Z0-9]{16,40}$")
SECRET_RE = re.compile(r"^[A-Za-z0-9/+=_-]{20,80}$")
CANCEL_WORDS = ("/cancel", "/الغاء", "/إلغاء", "إلغاء", "الغاء")


def cmd_link(ctx):
    if ctx.chat_type != "private":
        return "🔒 الربط يكون في محادثة خاصة مع البوت بس، عشان ما يشوف أحد مفاتيحك."
    paper = "✅" if storage.has_keys(ctx.user_id, "paper") else "❌"
    live = "✅" if storage.has_keys(ctx.user_id, "live") else "❌"
    ctx.reply(f"🔗 ربط حساب Alpaca\nPaper 🧪: {paper} مربوط\nLive 💰: {live} مربوط\n\nأي حساب تبي تربط؟",
              buttons=[[("🧪 Paper", "link:paper"), ("💰 Live", "link:live")]])


def cb_link(ctx, mode):
    if mode not in ("paper", "live"):
        return None
    if ctx.chat_type != "private":
        return "🔒 الربط يكون في محادثة خاصة مع البوت بس."
    pending[ctx.user_id] = {"kind": "link", "mode": mode, "step": "key", "ts": time.time()}
    prefix = "PK" if mode == "paper" else "AK"
    where = "Paper Trading" if mode == "paper" else "Live Trading"
    return (
        f"🔗 ربط حساب {mode_name(mode)}\n\n"
        f"1) افتح app.alpaca.markets وبدّل لـ {where}\n"
        "2) من API Keys اضغط Generate New Keys\n"
        f"3) أرسل لي الحين الـ Key ID (يبدأ بـ {prefix})\n\n"
        "بحذف رسائل المفاتيح من المحادثة بعد ما أقرأها. للإلغاء أرسل /cancel"
    )


def _link_step(ctx, state):
    mode = state["mode"]
    text = ctx.text.strip()
    tg.delete_message(ctx.chat_id, ctx.message_id)
    if state["step"] == "key":
        if mode == "paper" and text.startswith("AK"):
            ctx.reply("⚠️ هذا Key ID حق Live (يبدأ بـ AK). أنت تربط Paper، أرسل Key ID اللي يبدأ بـ PK.\n"
                      "أو /cancel وبعدها اختر Live.")
            return
        if mode == "live" and text.startswith("PK"):
            ctx.reply("⚠️ هذا Key ID حق Paper (يبدأ بـ PK). أنت تربط Live، أرسل Key ID اللي يبدأ بـ AK.")
            return
        if not KEY_RE.match(text):
            ctx.reply("هذا ما يشبه Key ID. انسخه كامل من Alpaca (حروف إنجليزية كبيرة وأرقام) وأرسله.")
            return
        state.update(step="secret", key=text, ts=time.time())
        ctx.reply("✅ استلمت Key ID.\nالحين أرسل الـ Secret Key.")
        return
    if not SECRET_RE.match(text):
        ctx.reply("هذا ما يشبه Secret Key. انسخه كامل من Alpaca وأرسله، أو /cancel")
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


EDIT_FIELDS = {
    "stop": "وقف الخسارة (بالدولار)",
    "target1": "الهدف الأول (بالدولار)",
    "target2": "الهدف الثاني (بالدولار)",
    "qty": "الكمية الجديدة (عدد أسهم أقل من الحالي)",
    "trade_usd": "مبلغ كل صفقة بالدولار",
    "risk_pct": "نسبة المخاطرة % من المحفظة (مثلاً 1)",
    "max_open": "أقصى عدد صفقات مفتوحة",
}
SETTING_LIMITS = {"trade_usd": (10, 1_000_000), "risk_pct": (0.1, 10), "max_open": (1, 20)}


def _edit_step(ctx, state):
    raw = ctx.text.replace(",", "").replace("$", "").replace("٫", ".").strip()
    raw = raw.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
    try:
        value = float(raw)
    except ValueError:
        ctx.reply(f"أرسل رقم بس لـ {EDIT_FIELDS[state['field']]}، أو /cancel")
        return
    field = state["field"]
    if state.get("trade_id"):
        pending.pop(ctx.user_id, None)
        try:
            trading.edit_trade(ctx.user_id, state["trade_id"], field, value, notify)
        except (trading.TradeError, alp.AuthError) as e:
            ctx.reply(f"❌ ما تعدلت: {e}", buttons=[[("↩️ رجوع للصفقة", f"trd:{state['trade_id']}")]])
            return
        shown = f"{value:g} سهم" if field == "qty" else both(value)
        ctx.reply(f"✅ تم تعديل {EDIT_FIELDS[field].split(' (')[0]}: {shown}",
                  buttons=[[("↩️ رجوع للصفقة", f"trd:{state['trade_id']}")]])
        return  # noqa
    lo, hi = SETTING_LIMITS[field]  # noqa
    if not lo <= value <= hi:
        ctx.reply(f"القيمة لازم تكون بين {lo:g} و {hi:g}. أرسل رقم ثاني أو /cancel")
        return
    pending.pop(ctx.user_id, None)
    apply_setting(ctx, field, int(value) if field == "max_open" else value)


def intercept(ctx):
    storage.touch_user(ctx.user_id, ctx.username, ctx.first_name)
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
    if ctx.text.startswith("/") or tg.match(ctx.text, ROUTES):
        pending.pop(ctx.user_id, None)  # pressed another button: leave the flow
        return False
    if state["kind"] == "link":
        _link_step(ctx, state)
    else:
        _edit_step(ctx, state)
    return True


def cmd_cancel(ctx):
    if pending.pop(ctx.user_id, None):
        return "تم الإلغاء."
    return "ما فيه شي جاري تلغيه."


# ---------- start / account / portfolio ----------

def cmd_start(ctx):
    u = storage.get_user(ctx.user_id) or {}
    mode = u.get("mode") or "paper"
    linked = storage.has_keys(ctx.user_id, mode)
    status = (f"✅ حسابك {mode_name(mode)} مربوط." if linked
              else f"🔗 حسابك {mode_name(mode)} مو مربوط بعد، اضغط «{BTN_LINK}» عشان تبدأ.")
    return (
        f"أهلاً {ctx.first_name or ''}! 👋 أنا بوت Dr7 للتداول.\n\n"
        "كل شخص هنا له حسابه لحاله: مفاتيحك ومحفظتك وصفقاتك وتنبيهاتك أنت بس.\n\n"
        f"{status}\n"
        f"الوضع الحالي: {mode_name(mode)} | التداول التلقائي: {'✅ شغال' if u.get('auto_trade') else '⏸️ موقف'}\n\n"
        f"{BTN_AI}: يحلل محفظتك وأسهمك\n"
        f"{BTN_BEST} / {BTN_TOP3}: كم سهم وكم تدخل، والوقف والأهداف\n"
        f"{BTN_STOCKS}: تنقل بين الأسهم وشوف تحليل كل واحد\n"
        f"{BTN_TRADES}: عدّل وقف وهدف وكمية كل صفقة أو اقفلها\n"
        f"{BTN_AUTO}: البوت يدخل ويقفل عنك\n"
        f"الأسعار كلها بالدولار والريال (1$ = {SAR_RATE} ر.س)\n"
        f"🔔 أراقب {WATCH_SYMBOL} كل 5 دقايق وأنبهك إذا وصل {both(ALERT_HIGH)} أو نزل {both(ALERT_LOW)}"
    )


def cmd_account(ctx):
    u = storage.get_user(ctx.user_id) or {}
    mode = u.get("mode") or "paper"
    name = " ".join(x for x in (ctx.first_name, ctx.last_name) if x) or "-"
    lines = [
        "👤 حسابي",
        f"الاسم: {name}",
        f"المعرف: @{ctx.username}" if ctx.username else "المعرف: -",
        f"Telegram ID: {ctx.user_id}",
        f"الوضع الحالي: {mode_name(mode)}",
        f"Paper 🧪: {'✅ مربوط' if storage.has_keys(ctx.user_id, 'paper') else '❌ مو مربوط'}",
        f"Live 💰: {'✅ مربوط' if storage.has_keys(ctx.user_id, 'live') else '❌ مو مربوط'}",
    ]
    ua = trading.user_client(ctx.user_id, mode)
    if ua:
        try:
            acct = ua.account()
            n = account_numbers(acct)
            lines += [
                "",
                f"رقم حساب Alpaca: {acct.account_number}",
                f"الحالة: {getattr(acct.status, 'value', acct.status)}",
                f"القيمة: {both(n['equity'])}",
                f"الكاش: {both(n['cash'])}",
            ]
        except alp.AuthError:
            lines += ["", "❌ Alpaca رفض مفاتيحك (401) - اربط من جديد"]
    else:
        lines += ["", not_linked_text(mode)]
    ctx.reply("\n".join(lines), buttons=[[("🔁 Paper / Live", "modemenu"), ("🔗 ربط", "linkmenu")]])


def cmd_portfolio(ctx):
    ua = user_alpaca(ctx)
    if not ua:
        return None
    mode = mode_of(ctx.user_id)
    try:
        acct = ua.account()
        positions = ua.positions()
        orders = ua.recent_orders(5)
    except alp.AuthError:
        return keys_rejected(ctx)
    n = account_numbers(acct)
    lines = [
        f"💼 محفظتي ({mode_name(mode)})",
        f"القيمة: {both(n['equity'])}",
        f"الكاش: {both(n['cash'])}",
        f"القوة الشرائية: {both(n['buying_power'])}",
        f"تغير اليوم: {signed_both(n['day_change'])}",
        "",
    ]
    if positions:
        lines.append("📈 المراكز:")
        for p in positions:
            pl = float(p.unrealized_pl)
            lines.append(f"• {p.symbol}: {float(p.qty):g} سهم | السعر {both(p.current_price)}\n"
                         f"  القيمة {both(p.market_value)} | {signed_both(pl)} ({float(p.unrealized_plpc) * 100:+.2f}%)")
    else:
        lines.append("ما فيه مراكز مفتوحة.")
    bot_trades = storage.open_trades(ctx.user_id, mode)
    lines.append(f"\n📂 صفقات يديرها البوت: {len(bot_trades)}")
    if orders:
        lines.append("\n🧾 آخر أوامرك:")
        for o in orders:
            side = getattr(o.side, "value", o.side)
            status = getattr(o.status, "value", o.status)
            price = f" @ {both(o.filled_avg_price)}" if getattr(o, "filled_avg_price", None) else ""
            lines.append(f"• {o.symbol} {side} {o.qty or o.notional or '-'}{price} - {status}")
    ctx.reply("\n".join(lines), buttons=[[("📂 صفقاتي", "trades"), ("📈 الأسهم", "stocks")]])


# ---------- Paper / Live ----------

def mode_menu(ctx, new=False):
    mode = mode_of(ctx.user_id)
    paper_ok = storage.has_keys(ctx.user_id, "paper")
    live_ok = storage.has_keys(ctx.user_id, "live")
    text = (f"🔁 الوضع الحالي: {mode_name(mode)}\n\n"
            f"Paper 🧪 (فلوس وهمية): {'✅ مربوط' if paper_ok else '❌ مو مربوط'}\n"
            f"Live 💰 (فلوس حقيقية): {'✅ مربوط' if live_ok else '❌ مو مربوط'}\n\n"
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
    if target == "live" and not arg.endswith("!"):
        u = storage.get_user(ctx.user_id)
        warn = "\n⚠️ التداول التلقائي شغال، يعني البوت بيدخل صفقات بفلوس حقيقية." if u["auto_trade"] else ""
        ctx.show("💰 Live يعني فلوس حقيقية: كل الأوامر والصفقات تتنفذ في حسابك الحقيقي." + warn + "\n\nمتأكد؟",
                 [[("✅ نعم، انتقل لـ Live", "mode:live!"), ("↩️ لا", "modemenu")]])
        return None
    before = mode_of(ctx.user_id)
    if before == target:
        ctx.show(f"أنت أصلاً على {mode_name(target)}.", [[("⚙️ الإعدادات / تبديل", "settings")]])
        return None
    storage.set_setting(ctx.user_id, "mode", target)
    print(f"mode: user {ctx.user_id} {before} -> {target}")
    ctx.show(f"الوضع الحالي: {mode_name(target)}", [[("⚙️ الإعدادات / تبديل", "settings")]])
    ua = trading.user_client(ctx.user_id, target)
    extra = ""
    try:
        extra = f"\nقيمة الحساب: {both(ua.account().equity)}" if ua else ""
    except Exception:
        pass
    confirm(ctx, f"تم التبديل من {mode_name(before)} إلى {mode_name(target)}{extra}")
    return None


# ---------- AI helpers ----------

def ai_or_numbers(ctx, task, data, numbers_text):
    """Claude analysis on the real numbers; if Claude is unavailable, the numbers + plans still go out."""
    if not ai.enabled():
        return numbers_text + "\n\n(تحليل Claude يحتاج ANTHROPIC_API_KEY في السيرفر - الأرقام والخطة فوق من بيانات Alpaca الحقيقية)"
    try:
        return ai.ask(task, data)
    except ai.AIError as e:
        print(f"ai: error for user {ctx.user_id}: {e}")
        return numbers_text + f"\n\n⚠️ تحليل Claude ما اكتمل: {e}"


PLAN_RULES = (
    "لكل سهم توصي فيه استخدم خطة الدخول المحسوبة في البيانات (plans) بالضبط بدون تغيير الأرقام، واكتب: "
    "عدد الأسهم، مبلغ الدخول بالدولار والريال، المخاطرة بالدولار والريال ونسبتها من المحفظة، "
    "سعر الدخول ووقف الخسارة والهدف الأول والهدف الثاني كلها بالدولار وبالريال (الريال = الدولار × 3.75، "
    "الأرقام بالريال موجودة جاهزة في البيانات). إذا qty = 0 قل إن الإعدادات ما تكفي لسهم واحد."
)


def sar_fields(plan):
    out = dict(plan)
    for k in ("entry", "stop", "target1", "target2", "profit_t1_usd", "profit_t2_usd"):
        out[k + "_sar"] = round(plan[k] * SAR_RATE, 2)
    return out


def fmt_ind(i):
    return (f"{i['symbol']}: {both(i['close'])} | 5 أيام {i['ret_5d_pct']:+.1f}% | 20 يوم {i['ret_20d_pct']:+.1f}% | "
            f"RSI {i['rsi14']} | {'فوق' if i['close'] > i['sma20'] else 'تحت'} SMA20")


def position_dict(p):
    return {
        "symbol": p.symbol,
        "qty": float(p.qty),
        "avg_entry_price": float(p.avg_entry_price),
        "current_price": float(p.current_price),
        "current_price_sar": round(float(p.current_price) * SAR_RATE, 2),
        "market_value": float(p.market_value),
        "market_value_sar": round(float(p.market_value) * SAR_RATE, 2),
        "unrealized_pl": float(p.unrealized_pl),
        "unrealized_pl_sar": round(float(p.unrealized_pl) * SAR_RATE, 2),
        "unrealized_pl_pct": round(float(p.unrealized_plpc) * 100, 2),
    }


# ---------- AI analysis of the user's portfolio ----------

def cmd_ai_analysis(ctx):
    ua = user_alpaca(ctx)
    if not ua:
        return None
    ctx.reply("⏳ أحلل محفظتك من بيانات Alpaca...")
    ctx.typing()
    try:
        acct = ua.account()
        positions = ua.positions()
        held = [p.symbol for p in positions if is_stock_symbol(p.symbol)]
        bars = ua.daily_bars(list(dict.fromkeys(held + [WATCH_SYMBOL])))
    except alp.AuthError:
        return keys_rejected(ctx)
    inds, plans = {}, []
    for sym, b in bars.items():
        i = alp.indicators(b)
        if i:
            i["symbol"] = sym
            inds[sym] = i
            plans.append(sar_fields(plan_for(ctx.user_id, i, acct)))
    n = account_numbers(acct)
    u = storage.get_user(ctx.user_id)
    data = {
        "mode": mode_of(ctx.user_id),
        "account_usd": n,
        "account_sar": {k: round(v * SAR_RATE, 2) for k, v in n.items()},
        "positions": [position_dict(p) for p in positions],
        "indicators_daily": inds,
        "plans": plans,
        "user_settings": {"risk_pct": u["risk_pct"], "trade_usd": u["trade_usd"]},
        "bot_trades_open": storage.open_trades(ctx.user_id, mode_of(ctx.user_id)),
    }
    task = ("حلل محفظة هذا المستخدم تحليل ذكي: لكل مركز قل وضعه (ربح/خسارة بالدولار والريال، الاتجاه من SMA وRSI "
            "والعوائد والتذبذب) وتوصية واضحة (احتفظ / زد / خفف / بع) مع السبب بالأرقام. إذا توصي بزيادة أو دخول "
            f"استخدم الخطة. {PLAN_RULES} بعدها قيّم توزيع المحفظة ونسبة الكاش، واختم بأهم خطوة يسويها الحين."
            if positions else
            f"المستخدم ما عنده مراكز مفتوحة. قيّم وضعه (الكاش بالدولار والريال)، وحلل {WATCH_SYMBOL} من الأرقام، "
            f"وقل له هل يدخل الحين أو ينتظر. {PLAN_RULES}")
    lines = [f"🤖 تحليل محفظتك ({mode_name(mode_of(ctx.user_id))})",
             f"القيمة: {both(n['equity'])} | الكاش: {both(n['cash'])}"]
    for p in positions:
        lines.append(f"• {p.symbol}: {signed_both(p.unrealized_pl)} ({float(p.unrealized_plpc) * 100:+.2f}%)")
    for i in inds.values():
        lines.append(fmt_ind(i))
    for p in plans:
        lines.append("")
        lines.append(plan_text(p))
    ctx.reply(ai_or_numbers(ctx, task, data, "\n".join(lines)),
              buttons=[[("📈 الأسهم", "stocks"), ("🎯 أفضل فرصة", "best:1")]])


# ---------- best opportunities ----------

def ranked_for(ctx, ua):
    acct = ua.account()
    positions = ua.positions()
    held = [p.symbol for p in positions if is_stock_symbol(p.symbol)]
    return acct, positions, alp.scan(ua, held)


def best_opportunities(ctx, n):
    ua = user_alpaca(ctx)
    if not ua:
        return None
    ctx.reply(f"⏳ أفحص {len(alp.UNIVERSE)} سهم من بيانات Alpaca الحقيقية...")
    ctx.typing()
    try:
        acct, positions, ranked = ranked_for(ctx, ua)
    except alp.AuthError:
        return keys_rejected(ctx)
    if not ranked:
        return "ما رجعت بيانات أسعار من Alpaca الحين، جرب بعد شوي."
    candidates = ranked[:8]
    plans = {c["symbol"]: sar_fields(plan_for(ctx.user_id, c, acct)) for c in candidates}
    data = {
        "candidates_ranked_by_momentum_score": [dict(c, strong_setup=alp.is_strong(c)) for c in candidates],
        "plans": plans,
        "account_usd": account_numbers(acct),
        "user_holdings": [position_dict(p) for p in positions],
        "data_note": "daily bars from Alpaca IEX; atr14 = average true range; plans use the user's risk settings",
    }
    which = "أفضل فرصة شراء وحدة" if n == 1 else f"أفضل {n} فرص شراء"
    task = (f"من المرشحين، اختر {which} للمستخدم الحين، تحليل ذكي مو سرد أرقام: ليش هذا السهم بالذات "
            "(الاتجاه، الزخم، RSI، الحجم، التذبذب) ووش المخاطر عليه. "
            f"{PLAN_RULES} إذا ما فيه فرصة مناسبة قلها بصراحة. "
            "تجنب ترشيح سهم يملكه المستخدم إلا إذا قلت إنها زيادة على مركز.")
    title = "🎯 أفضل فرصة" if n == 1 else f"🏆 أفضل {n} فرص"
    top = ranked[:n]
    numbers = "\n\n".join([f"{title} (من بيانات Alpaca):"] +
                          [fmt_ind(i) + "\n" + plan_text(plans[i["symbol"]]) for i in top])
    buttons = [[(f"🛒 ادخل {i['symbol']}", f"buy:{i['symbol']}"), (f"📈 {i['symbol']}", f"stk:{i['symbol']}")]
               for i in top]
    ctx.reply(ai_or_numbers(ctx, task, data, numbers), buttons=buttons)


def cmd_best(ctx):
    return best_opportunities(ctx, 1)


def cmd_top3(ctx):
    return best_opportunities(ctx, 3)


def cb_best(ctx, arg):
    return best_opportunities(ctx, 3 if arg == "3" else 1)


# ---------- stocks: browse one by one ----------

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
    text = "📈 اختر سهم تشوف تحليله وخطته (كم سهم وكم تدخل):"
    if ctx.callback:
        ctx.show(text, rows)
    else:
        ctx.reply(text, buttons=rows)


def cb_stocks(ctx, arg):
    return cmd_stocks(ctx)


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
    except alp.AuthError:
        return keys_rejected(ctx)
    ind = alp.indicators(bars.get(sym, [])) if bars.get(sym) else None
    syms = stock_list(ctx.user_id)
    idx = syms.index(sym) if sym in syms else 0
    nav = [(f"◀ {syms[idx - 1]}", f"stk:{syms[idx - 1]}"), (f"{syms[(idx + 1) % len(syms)]} ▶", f"stk:{syms[(idx + 1) % len(syms)]}")]
    if not ind:
        ctx.show(f"ما فيه بيانات كافية لـ {sym} الحين.", [nav, [("📋 كل الأسهم", "stocks")]])
        return None
    ind["symbol"] = sym
    p = plan_for(ctx.user_id, ind, acct)
    strong = "✅ إعداد قوي (يناسب الدخول التلقائي)" if alp.is_strong(ind) else "⚪ مو إعداد قوي حسب شروط الدخول التلقائي"
    text = (f"📈 {sym} ({idx + 1}/{len(syms)})\n"
            f"السعر: {both(ind['close'])} (إغلاق {ind['date']})\n"
            f"اليوم {ind['ret_1d_pct']:+.2f}% | 5 أيام {ind['ret_5d_pct']:+.2f}% | 20 يوم {ind['ret_20d_pct']:+.2f}%\n"
            f"SMA20: {both(ind['sma20'])} | SMA50: {both(ind['sma50']) if ind['sma50'] else '-'}\n"
            f"RSI14: {ind['rsi14']} | ATR14: {both(ind['atr14'])} | التذبذب: {ind['volatility_20d_pct']}%\n"
            f"أعلى/أدنى 20 يوم: {both(ind['high_20d'])} / {both(ind['low_20d'])}\n"
            f"{strong}\n\n{plan_text(p)}")
    ctx.show(text, [nav,
                    [("🤖 تحليل AI للسهم", f"ais:{sym}"), (f"🛒 ادخل حسب الخطة", f"buy:{sym}")],
                    [("📋 كل الأسهم", "stocks")]])
    return None


def cb_ai_stock(ctx, sym):
    sym = sym.upper()
    ua = user_alpaca(ctx)
    if not ua or not is_stock_symbol(sym):
        return None
    ctx.reply(f"⏳ أحلل {sym}...")
    ctx.typing()
    try:
        acct = ua.account()
        positions = ua.positions()
        bars = ua.daily_bars([sym])
    except alp.AuthError:
        return keys_rejected(ctx)
    ind = alp.indicators(bars.get(sym, [])) if bars.get(sym) else None
    if not ind:
        return f"ما فيه بيانات كافية لـ {sym} الحين."
    ind["symbol"] = sym
    p = sar_fields(plan_for(ctx.user_id, ind, acct))
    held = next((position_dict(x) for x in positions if x.symbol == sym), None)
    data = {"symbol": sym, "indicators_daily": ind, "plans": [p], "user_position": held,
            "account_usd": account_numbers(acct)}
    task = (f"حلل سهم {sym} تحليل ذكي للمستخدم: الاتجاه والزخم والمخاطر من الأرقام، وهل الدخول الحين مناسب "
            f"أو الأفضل ينتظر (وعند أي سعر). {'المستخدم يملك هذا السهم، قل له وش يسوي فيه. ' if held else ''}{PLAN_RULES}")
    ctx.reply(ai_or_numbers(ctx, task, data, fmt_ind(ind) + "\n\n" + plan_text(p)),
              buttons=[[("🛒 ادخل حسب الخطة", f"buy:{sym}"), (f"📈 {sym}", f"stk:{sym}")]])


# ---------- manual entry from a plan ----------

def _plan_now(ctx, sym):
    ua = user_alpaca(ctx)
    if not ua:
        return None, None
    acct = ua.account()
    ind = alp.indicators(ua.daily_bars([sym]).get(sym, []))
    if not ind:
        return None, None
    ind["symbol"] = sym
    price = ua.last_price(sym)
    if price > 0:
        ind["close"] = price
    return plan_for(ctx.user_id, ind, acct), ua


def cb_buy(ctx, sym):
    sym = sym.upper()
    try:
        p, ua = _plan_now(ctx, sym)
    except alp.AuthError:
        return keys_rejected(ctx)
    if not p:
        return None if ua is None else f"ما فيه بيانات كافية لـ {sym}."
    mode = mode_of(ctx.user_id)
    if p["qty"] < 1:
        ctx.reply(plan_text(p), buttons=[[("⚙️ الإعدادات", "settings")]])
        return None
    ctx.reply(f"🛒 تأكيد الدخول ({mode_name(mode)})\n\n{plan_text(p)}\n\n"
              "البوت يحط الوقف عند Alpaca، ويبيع النص عند الهدف الأول ويرفع الوقف لنقطة الدخول، "
              "ويبيع الباقي عند الهدف الثاني.",
              buttons=[[(f"✅ نفذ {p['qty']} سهم", f"buyok:{sym}"), ("↩️ إلغاء", "noop")]])


def cb_buy_ok(ctx, sym):
    sym = sym.upper()
    try:
        p, ua = _plan_now(ctx, sym)
        if not p:
            return f"ما فيه بيانات كافية لـ {sym}."
        trading.open_trade(ctx.user_id, mode_of(ctx.user_id), p, "manual", notify)
    except alp.AuthError:
        return keys_rejected(ctx)
    except trading.TradeError as e:
        return f"❌ ما دخلت: {e}"
    ctx.reply("📂 تقدر تعدل الصفقة من هنا:", buttons=[[("📂 صفقاتي", "trades")]])


def cb_noop(ctx, arg):
    return "تمام، ما سويت شي."


# ---------- open trades: browse, edit, close ----------

def trade_text(trade, price):
    qty = float(trade["qty"])
    entry = float(trade["entry_price"])
    pl = (price - entry) * qty if price else 0
    return (f"📂 صفقة #{trade['id']} - {trade['symbol']} ({mode_name(trade['mode'])}, "
            f"{'تلقائي' if trade['source'] == 'auto' else 'يدوي'})\n"
            f"الكمية: {qty:g} سهم\n"
            f"الدخول: {both(entry)} | المبلغ: {both(entry * qty)}\n"
            f"السعر الحالي: {both(price) if price else '-'}\n"
            f"الربح/الخسارة الحين: {signed_both(pl)}"
            + (f" ({(price / entry - 1) * 100:+.2f}%)" if price and entry else "") + "\n"
            f"المحقق من بيع سابق: {signed_both(trade['realized_pnl'] or 0)}\n"
            f"وقف الخسارة: {both(trade['stop'])}{' (عند Alpaca)' if trade['stop_order_id'] else ''}\n"
            f"الهدف الأول: {both(trade['target1'])}{' ✅ تحقق' if trade['t1_hit'] else ''}\n"
            f"الهدف الثاني: {both(trade['target2'])}")


def cmd_trades(ctx):
    mode = mode_of(ctx.user_id)
    trades = storage.open_trades(ctx.user_id, mode)
    if not trades:
        text = f"📂 ما عندك صفقات مفتوحة في {mode_name(mode)}."
        buttons = [[("🎯 أفضل فرصة", "best:1"), ("📈 الأسهم", "stocks")]]
    else:
        text = f"📂 صفقاتك المفتوحة ({mode_name(mode)}): {len(trades)}\nاختر صفقة:"
        buttons = [[(f"#{t['id']} {t['symbol']} - {float(t['qty']):g} سهم", f"trd:{t['id']}")] for t in trades]
    if ctx.callback:
        ctx.show(text, buttons)
    else:
        ctx.reply(text, buttons=buttons)


def cb_trades(ctx, arg):
    return cmd_trades(ctx)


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
    trades = storage.open_trades(ctx.user_id, trade["mode"])
    ids = [t["id"] for t in trades]
    i = ids.index(trade["id"]) if trade["id"] in ids else 0
    nav = []
    if len(ids) > 1:
        nav = [("◀ السابقة", f"trd:{ids[i - 1]}"), ("التالية ▶", f"trd:{ids[(i + 1) % len(ids)]}")]
    tid = trade["id"]
    ctx.show(trade_text(trade, price), [
        nav,
        [("🛑 الوقف", f"adj:{tid}:stop"), ("🔢 الكمية", f"adj:{tid}:qty")],
        [("🎯 الهدف 1", f"adj:{tid}:target1"), ("🏁 الهدف 2", f"adj:{tid}:target2")],
        [("❌ اقفل الصفقة", f"cls:{tid}"), ("📂 كل الصفقات", "trades")],
    ])
    return None


def cb_edit(ctx, arg):
    tid, _, field = arg.partition(":")
    trade = storage.get_trade(int(tid), ctx.user_id) if tid.isdigit() else None
    if not trade or trade["status"] != "open" or field not in ("stop", "target1", "target2", "qty"):
        return "هذي الصفقة مقفلة أو مو موجودة."
    pending[ctx.user_id] = {"kind": "edit", "trade_id": trade["id"], "field": field, "ts": time.time()}
    current = f"{float(trade['qty']):g} سهم" if field == "qty" else both(trade[field])
    return (f"✏️ {trade['symbol']} #{trade['id']}: {EDIT_FIELDS[field]}\n"
            f"الحالي: {current}\nأرسل الرقم الجديد، أو /cancel للإلغاء.")


ADJ_STEPS = {
    "stop": ["-2", "-1", "-0.5", "+0.5", "+1", "be"],
    "target1": ["-2", "-1", "-0.5", "+0.5", "+1", "+2"],
    "target2": ["-2", "-1", "+1", "+2", "+3", "+5"],
    "qty": ["-1", "-25p", "-50p"],
}
FIELD_NAMES = {"stop": "وقف الخسارة", "target1": "الهدف الأول", "target2": "الهدف الثاني", "qty": "الكمية"}


def _step_label(field, step):
    if step == "be":
        return "= سعر الدخول"
    if field == "qty":
        return {"-1": "-1 سهم", "-25p": "-25%", "-50p": "-50%"}[step]
    return f"{step}%"


def adj_menu(ctx, trade, field):
    tid = trade["id"]
    cur = f"{float(trade['qty']):g} سهم" if field == "qty" else both(trade[field])
    steps = ADJ_STEPS[field]
    rows = [[(_step_label(field, st), f"adjv:{tid}:{field}:{st}") for st in steps[i:i + 3]]
            for i in range(0, len(steps), 3)]
    rows.append([("↩️ رجوع للصفقة", f"trd:{tid}")])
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
        cut = 1 if step == "-1" else max(1, int(qty * (25 if step == "-25p" else 50) / 100))
        new = qty - cut
        old_shown = f"{qty:g} سهم"
    else:
        old = float(trade[field])
        new = float(trade["entry_price"]) if step == "be" else old * (1 + float(step) / 100)
        new = round(new, 2)
        old_shown = both(old)
    try:
        trading.edit_trade(ctx.user_id, tid, field, new, notify)
    except (trading.TradeError, alp.AuthError) as e:
        ctx.reply(f"❌ ما تعدل: {e}")
        return None
    trade = storage.get_trade(tid, ctx.user_id)
    if trade and trade["status"] == "open":
        adj_menu(ctx, trade, field)
    new_shown = f"{new:g} سهم" if field == "qty" else both(new)
    confirm(ctx, f"تم تغيير {FIELD_NAMES[field]} لـ {trade['symbol'] if trade else ''} #{tid} "
                 f"من {old_shown} إلى {new_shown}")
    return None


def cb_close(ctx, arg):
    trade = storage.get_trade(int(arg), ctx.user_id) if arg.isdigit() else None
    if not trade or trade["status"] != "open":
        return "هذي الصفقة مقفلة أو مو موجودة."
    ctx.show(f"❌ متأكد تقفل صفقة {trade['symbol']} #{trade['id']} ({float(trade['qty']):g} سهم) بسعر السوق؟",
             [[("✅ اقفلها", f"clsok:{trade['id']}"), ("↩️ لا", f"trd:{trade['id']}")]])
    return None


def cb_close_ok(ctx, arg):
    if not arg.isdigit():
        return None
    try:
        trading.close_trade(ctx.user_id, int(arg), "manual", notify)
    except (trading.TradeError, alp.AuthError) as e:
        return f"❌ ما قفلت: {e}"
    return None


# ---------- auto trading + settings ----------

def auto_text(uid):
    u = storage.get_user(uid)
    mode = u["mode"]
    return (f"⚡ التداول التلقائي: {'✅ شغال' if u['auto_trade'] else '⏸️ موقف'}\n"
            f"الوضع: {mode_name(mode)}\n"
            f"مبلغ كل صفقة: {both(u['trade_usd'])}\n"
            f"المخاطرة: {float(u['risk_pct']):g}% من المحفظة\n"
            f"أقصى صفقات مفتوحة: {int(u['max_open'])}\n\n"
            "وش يسوي: كل 15 دقيقة وقت السوق يفحص الأسهم، وإذا لقى إعداد قوي (اتجاه صاعد، RSI بين 50 و70، "
            "تذبذب معقول) يرسل لك إشعار ويدخل، ويحط الوقف عند Alpaca، ويبيع النص عند الهدف الأول "
            "ويرفع الوقف لنقطة الدخول، ويبيع الباقي عند الهدف الثاني، ويرسل لك إشعار مع كل خطوة.")


def auto_buttons(uid):
    on = storage.get_user(uid)["auto_trade"]
    return [[("⏸️ أوقف التداول التلقائي", "auto:off") if on else ("▶️ شغّل التداول التلقائي", "auto:on")],
            [("⚙️ الإعدادات", "settings"), ("📂 صفقاتي", "trades")]]


def cmd_auto(ctx):
    if not user_alpaca(ctx):
        return None
    ctx.reply(auto_text(ctx.user_id), buttons=auto_buttons(ctx.user_id))


def cb_auto(ctx, arg):
    mode = mode_of(ctx.user_id)
    if arg in ("on", "on!"):
        if not storage.has_keys(ctx.user_id, mode):
            ctx.show(not_linked_text(mode), [[("🔗 اربط الحين", f"link:{mode}")]])
            return None
        if mode == "live" and arg != "on!":
            ctx.show("💰 أنت على Live: البوت بيدخل ويقفل صفقات بفلوس حقيقية لحاله. متأكد؟",
                     [[("✅ نعم شغّله", "auto:on!"), ("↩️ لا", "auto:show")]])
            return None
        was = storage.get_user(ctx.user_id)["auto_trade"]
        storage.set_setting(ctx.user_id, "auto_trade", 1)
        print(f"auto: user {ctx.user_id} ON ({mode})")
        if not was:
            u = storage.get_user(ctx.user_id)
            confirm(ctx, f"تم تشغيل التداول التلقائي ({mode_name(mode)})\n"
                         f"مبلغ كل صفقة: {both(u['trade_usd'])} | المخاطرة: {float(u['risk_pct']):g}%")
    elif arg == "off":
        was = storage.get_user(ctx.user_id)["auto_trade"]
        storage.set_setting(ctx.user_id, "auto_trade", 0)
        print(f"auto: user {ctx.user_id} OFF")
        if was:
            confirm(ctx, "تم إيقاف التداول التلقائي. الصفقات المفتوحة يكمل البوت إدارتها (الوقف والأهداف).")
    elif arg == "toggle":
        return cb_auto(ctx, "off" if storage.get_user(ctx.user_id)["auto_trade"] else "on")
    ctx.show(auto_text(ctx.user_id), auto_buttons(ctx.user_id))
    return None


def settings_view(uid):
    u = storage.get_user(uid)
    other = "live" if u["mode"] == "paper" else "paper"
    paper_ok, live_ok = storage.has_keys(uid, "paper"), storage.has_keys(uid, "live")
    text = (f"⚙️ الإعدادات / تبديل\n"
            f"الوضع: {mode_name(u['mode'])}\n"
            f"التداول التلقائي: {'✅ شغال' if u['auto_trade'] else '⏸️ موقف'}\n"
            f"الإشعارات: {'🔔 شغالة' if u['notify_on'] else '🔕 موقفة'}\n"
            f"مبلغ كل صفقة: {both(u['trade_usd'])}\n"
            f"المخاطرة لكل صفقة: {float(u['risk_pct']):g}% من المحفظة\n"
            f"أقصى صفقات مفتوحة: {int(u['max_open'])}\n"
            f"Paper 🧪: {'✅ ' + (u['paper_account'] or 'مربوط') if paper_ok else '❌ مو مربوط'}\n"
            f"Live 💰: {'✅ ' + (u['live_account'] or 'مربوط') if live_ok else '❌ مو مربوط'}\n\n"
            "اضغط أي زر تحت عشان تبدّل.")
    buttons = [
        [(f"🔁 بدّل لـ {other.capitalize()}", f"mode:{other}")],
        [(("⏸️ أوقف" if u["auto_trade"] else "▶️ شغّل") + " التداول التلقائي", "auto:toggle")],
        [(("🔕 أوقف" if u["notify_on"] else "🔔 شغّل") + " الإشعارات", "notify:toggle")],
        [(f"💵 مبلغ الصفقة: ${float(u['trade_usd']):,.0f}", "set:trade_usd")],
        [(f"⚠️ المخاطرة: {float(u['risk_pct']):g}%", "set:risk_pct"),
         (f"📊 أقصى صفقات: {int(u['max_open'])}", "set:max_open")],
        [(("🔄 بدّل حساب Paper" if paper_ok else "🔗 اربط Paper"), "link:paper"),
         (("🔄 بدّل حساب Live" if live_ok else "🔗 اربط Live"), "link:live")],
        [("🔓 افصل Paper", "unlink:paper") if paper_ok else None,
         ("🔓 افصل Live", "unlink:live") if live_ok else None],
    ]
    buttons = [[b for b in row if b] for row in buttons]
    return text, buttons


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
    "trade_usd": [250, 500, 1000, 2500, 5000],
    "risk_pct": [0.5, 1, 2, 3],
    "max_open": [1, 2, 3, 5],
}


def cb_set(ctx, field):
    if field not in PRESETS:
        return None
    label = {"trade_usd": lambda v: f"${v:,}", "risk_pct": lambda v: f"{v:g}%", "max_open": lambda v: f"{v}"}[field]
    rows = [[(label(v), f"setv:{field}:{v}") for v in PRESETS[field]],
            [("✏️ قيمة ثانية", f"seti:{field}"), ("↩️ رجوع", "settings")]]
    ctx.show(f"اختر {EDIT_FIELDS[field]}:", rows)
    return None


def cb_set_value(ctx, arg):
    field, _, value = arg.partition(":")
    if field not in PRESETS:
        return None
    v = float(value)
    apply_setting(ctx, field, int(v) if field == "max_open" else v)
    return None


SETTING_NAMES = {"trade_usd": "مبلغ الصفقة", "risk_pct": "نسبة المخاطرة", "max_open": "أقصى صفقات مفتوحة"}


def setting_shown(uid, field, v):
    if field == "trade_usd":
        return both(v)
    if field == "risk_pct":
        return f"{float(v):g}%{risk_amount_text(uid, float(v))}"
    return f"{int(v)}"


def apply_setting(ctx, field, v):
    before = storage.get_user(ctx.user_id)[field]
    storage.set_setting(ctx.user_id, field, v)
    show_settings(ctx)
    if float(before) != float(v):
        confirm(ctx, f"تم تغيير {SETTING_NAMES[field]} من {setting_shown(ctx.user_id, field, before)} "
                     f"إلى {setting_shown(ctx.user_id, field, v)}")


def cb_notify(ctx, arg):
    on = 0 if storage.get_user(ctx.user_id)["notify_on"] else 1
    storage.set_setting(ctx.user_id, "notify_on", on)
    show_settings(ctx)
    confirm(ctx, "تم تشغيل الإشعارات 🔔 (تنبيهات الأسعار)" if on else
            "تم إيقاف الإشعارات 🔕 (تنبيهات الأسعار). إشعارات الدخول والإقفال للصفقات تبقى توصلك دايماً.")
    return None


def cb_set_input(ctx, field):
    if field not in PRESETS:
        return None
    pending[ctx.user_id] = {"kind": "edit", "field": field, "ts": time.time()}
    return f"✏️ أرسل {EDIT_FIELDS[field]}، أو /cancel للإلغاء."


def cb_unlink(ctx, arg):
    mode = arg.rstrip("!")
    if mode not in ("paper", "live") or not storage.has_keys(ctx.user_id, mode):
        return "هذا الحساب مو مربوط."
    open_n = len(storage.open_trades(ctx.user_id, mode))
    if not arg.endswith("!"):
        warn = (f"\n⚠️ عندك {open_n} صفقة مفتوحة: بتنحفظ في السجل، والوقف حقها يبقى عند Alpaca، "
                "بس البوت ما عاد يبيع عند الأهداف لين تربط نفس الحساب مرة ثانية.") if open_n else ""
        ctx.show(f"🔓 فصل حساب {mode_name(mode)}\nيحذف المفاتيح بس. إعداداتك وسجل صفقاتك يبقون.{warn}\n\nمتأكد؟",
                 [[("✅ افصل", f"unlink:{mode}!"), ("↩️ لا", "settings")]])
        return None
    u = storage.get_user(ctx.user_id) or {}
    number = u.get("paper_account" if mode == "paper" else "live_account")
    detached = storage.detach_trades(ctx.user_id, mode) if open_n else 0
    storage.delete_keys(ctx.user_id, mode)
    switched = ""
    if u.get("mode") == mode:
        if u.get("auto_trade"):
            storage.set_setting(ctx.user_id, "auto_trade", 0)
            switched += "\nوقفت التداول التلقائي لأن الحساب انفصل."
        if mode == "live":
            storage.set_setting(ctx.user_id, "mode", "paper")
            switched += "\nرجعتك على Paper 🧪"
    show_settings(ctx)
    confirm(ctx, f"تم فصل حساب {mode_name(mode)}{' ' + number if number else ''}. الإعدادات والسجل محفوظة."
                 + (f"\n{detached} صفقة انحفظت في السجل." if detached else "") + switched
                 + f"\nتقدر تربط حساب ثاني من «🔗 اربط {mode.capitalize()}».")
    return None


def cmd_unlink(ctx):
    ctx.reply("أي حساب تبي تفك ربطه؟", buttons=[[("🔓 Paper", "unlink:paper"), ("🔓 Live", "unlink:live")]])


def cmd_unknown(ctx):
    return "ما فهمت 🤔 اختر من الأزرار تحت، أو أرسل /start"


# Order matters: more specific triggers first ("ربط حسابي" contains "حسابي").
ROUTES = [
    ("/start", cmd_start), ("/help", cmd_start),
    ("/ربط", cmd_link), ("/link", cmd_link), ("/unlink", cmd_unlink), ("/cancel", cmd_cancel),
    ("/account", cmd_account), ("/portfolio", cmd_portfolio), ("/trades", cmd_trades), ("/stocks", cmd_stocks),
    ("/ai", cmd_ai_analysis), ("/best", cmd_best), ("/top3", cmd_top3), ("/auto", cmd_auto),
    ("/mode", cmd_mode), ("/settings", cmd_settings),
    ("فك الربط", cmd_unlink),
    ("ربط", cmd_link),
    ("أفضل 3", cmd_top3), ("افضل 3", cmd_top3),
    ("أفضل فرصة", cmd_best), ("افضل فرصة", cmd_best),
    ("التداول التلقائي", cmd_auto),
    ("تحليل", cmd_ai_analysis),
    ("الأسهم", cmd_stocks), ("الاسهم", cmd_stocks),
    ("محفظتي", cmd_portfolio),
    ("صفقاتي", cmd_trades),
    ("Paper", cmd_mode), ("Live", cmd_mode),
    ("حسابي", cmd_account),
    ("التقرير", cmd_portfolio),
    ("الإعدادات", cmd_settings), ("الاعدادات", cmd_settings),
]

CALLBACKS = {
    "link": cb_link, "linkmenu": lambda ctx, a: cmd_link(ctx),
    "mode": cb_mode, "modemenu": lambda ctx, a: mode_menu(ctx),
    "best": cb_best, "stocks": cb_stocks, "stk": cb_stock, "ais": cb_ai_stock,
    "buy": cb_buy, "buyok": cb_buy_ok, "noop": cb_noop,
    "trades": cb_trades, "trd": cb_trade, "ed": cb_edit, "cls": cb_close, "clsok": cb_close_ok,
    "auto": cb_auto, "settings": cb_settings, "set": cb_set, "setv": cb_set_value, "seti": cb_set_input,
    "unlink": cb_unlink, "notify": cb_notify, "adj": cb_adj, "adjv": cb_adj_value,
}

COMMANDS = [
    ("start", "ترحيب وحالة حسابك"),
    ("link", "ربط مفاتيح Alpaca حقك"),
    ("ai", "تحليل AI لمحفظتك"),
    ("best", "أفضل فرصة AI"),
    ("top3", "أفضل 3 فرص"),
    ("stocks", "الأسهم"),
    ("portfolio", "محفظتي"),
    ("trades", "صفقاتي"),
    ("auto", "التداول التلقائي"),
    ("mode", "Paper / Live"),
    ("account", "حسابي"),
    ("settings", "الإعدادات"),
    ("cancel", "إلغاء العملية الجارية"),
]

tg.start_bot_thread(ROUTES, cmd_unknown, intercept, KEYBOARD, COMMANDS, CALLBACKS)
print("البوت اشتغل في الكلاود ✅")


# ---------- background: AAPL alerts, trade management, automatic entries ----------

_auth_warned = set()


def check_alerts_once():
    for uid in storage.linked_user_ids():
        ua = trading.user_client(uid, mode_of(uid)) or trading.user_client(uid, "paper") \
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
        u = storage.get_user(uid) or {}
        last = u.get("last_alert") or ""
        msg, new = None, last
        if price >= ALERT_HIGH and last != "high":
            msg, new = (f"🔴 تنبيه: {WATCH_SYMBOL} وصل {both(price)}\n"
                        f"فوق حد البيع {both(ALERT_HIGH)} - وقت البيع؟"), "high"
        elif price <= ALERT_LOW and last != "low":
            msg, new = (f"🟢 تنبيه: {WATCH_SYMBOL} نزل {both(price)}\n"
                        f"تحت حد الشراء {both(ALERT_LOW)} - وقت الشراء؟"), "low"
        elif ALERT_LOW < price < ALERT_HIGH:
            new = ""
        if msg and not u.get("notify_on", 1):
            msg = None  # notifications off: still track the state, send nothing
        if msg:
            try:
                tg.send_message(uid, msg, buttons=[[(f"📈 {WATCH_SYMBOL}", f"stk:{WATCH_SYMBOL}")]])
                print(f"alerts: sent {new} alert to user {uid} at {price:.2f}")
            except Exception as e:
                print(f"alerts: could not notify user {uid}: {e}")
                continue
        if new != last:
            storage.set_last_alert(uid, new)


def manage_trades_once():
    users = sorted({t["telegram_id"] for t in storage.open_trades()})
    for uid in users:
        try:
            trading.manage_user(uid, notify)
        except Exception as e:
            print(f"manage: user {uid}: {type(e).__name__}: {e}")


def auto_trade_user(uid):
    u = storage.get_user(uid)
    mode = u["mode"]
    ua = trading.user_client(uid, mode)
    if not ua or not u["auto_trade"]:
        return
    if not ua.clock().is_open:
        return
    open_now = storage.open_trades(uid, mode)
    if len(open_now) >= int(u["max_open"]):
        return
    acct = ua.account()
    positions = ua.positions()
    held = {p.symbol for p in positions}
    busy = held | {t["symbol"] for t in open_now}
    ranked = alp.scan(ua, [s for s in held if is_stock_symbol(s)])
    for ind in ranked:
        if ind["symbol"] in busy or not alp.is_strong(ind):
            continue
        ind = dict(ind)
        price = ua.last_price(ind["symbol"])
        if price > 0:
            ind["close"] = price
        p = plan_for(uid, ind, acct)
        if p["qty"] < 1:
            print(f"auto: user {uid} {ind['symbol']} strong but qty 0 with current settings")
            return
        print(f"auto: user {uid} entering {ind['symbol']} x{p['qty']} ({mode})")
        trading.open_trade(uid, mode, p, "auto", notify)
        return
    print(f"auto: user {uid} no strong setup this round")


def auto_trade_once():
    for uid in storage.auto_trade_user_ids():
        try:
            auto_trade_user(uid)
        except alp.AuthError:
            print(f"auto: user {uid} keys rejected")
        except trading.TradeError as e:
            print(f"auto: user {uid}: {e}")
        except Exception as e:
            print(f"auto: user {uid}: {type(e).__name__}: {e}")


def background_loop():
    last = {"alerts": 0, "manage": 0, "auto": 0}
    jobs = [("manage", MANAGE_EVERY, manage_trades_once), ("alerts", ALERT_EVERY, check_alerts_once),
            ("auto", AUTO_EVERY, auto_trade_once)]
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
