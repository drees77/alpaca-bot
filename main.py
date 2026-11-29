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
CHECK_EVERY = 300  # seconds

backend = storage.init()
print(
    "config: "
    f"BOT_TOKEN set={bool(tg.get_token())}, ANTHROPIC_API_KEY set={ai.enabled()}, "
    f"ENCRYPTION_KEY set={bool((os.environ.get('ENCRYPTION_KEY') or '').strip())}, storage={backend}"
)
if not backend.startswith("postgres"):
    print("config: WARNING no DATABASE_URL - linked accounts are lost when Render restarts the service")

# ---------- buttons ----------

BTN_AI = "🤖 تحليل AI"
BTN_BEST = "🎯 أفضل فرصة AI"
BTN_TOP3 = "🏆 أفضل 3 فرص"
BTN_PORTFOLIO = "💼 محفظتي"
BTN_ACCOUNT = "👤 حسابي"
BTN_REPORT = "📊 التقرير"
BTN_LINK = "🔗 ربط حسابي"
BTN_SETTINGS = "⚙️ الإعدادات"
KEYBOARD = [
    [BTN_AI, BTN_BEST],
    [BTN_TOP3, BTN_PORTFOLIO],
    [BTN_ACCOUNT, BTN_REPORT],
    [BTN_LINK, BTN_SETTINGS],
]

NOT_LINKED = (
    "🔗 لازم تربط حساب Alpaca Paper حقك أول.\n"
    f"اضغط «{BTN_LINK}» أو أرسل /ربط"
)


def money(x):
    return f"${float(x):,.2f}"


def is_stock_symbol(sym):
    return bool(re.fullmatch(r"[A-Z]{1,5}", sym or ""))


def user_alpaca(ctx):
    """Alpaca client with THIS user's keys only, or None (and a reply) if not linked."""
    keys = storage.get_keys(ctx.user_id)
    if not keys:
        user = storage.get_user(ctx.user_id)
        if user and user.get("api_key_enc"):
            ctx.reply("⚠️ ما قدرت أقرأ مفاتيحك المحفوظة (تغير مفتاح التشفير). اربط حسابك من جديد.\n" + NOT_LINKED)
        else:
            ctx.reply(NOT_LINKED)
        return None
    return alp.UserAlpaca(*keys)


def keys_rejected(ctx):
    ctx.reply("❌ Alpaca رفض مفاتيحك (401). تأكد إنها مفاتيح Paper مو Live، واربط من جديد: /ربط")


# ---------- linking (per user) ----------

pending_link = {}  # telegram user id -> {"step": "key"|"secret", "key": str, "ts": float}
LINK_TIMEOUT = 600
KEY_RE = re.compile(r"^[A-Z0-9]{16,40}$")
SECRET_RE = re.compile(r"^[A-Za-z0-9/+=_-]{20,80}$")


def cmd_link(ctx):
    if ctx.chat_type != "private":
        return "🔒 الربط يكون في محادثة خاصة مع البوت بس، عشان ما يشوف أحد مفاتيحك."
    pending_link[ctx.user_id] = {"step": "key", "ts": time.time()}
    return (
        "🔗 ربط حساب Alpaca Paper\n\n"
        "1) افتح app.alpaca.markets وتأكد إنك في Paper Trading\n"
        "2) من API Keys اضغط Generate New Keys\n"
        "3) أرسل لي الحين الـ Key ID (يبدأ عادة بـ PK)\n\n"
        "بحذف رسائل المفاتيح من المحادثة بعد ما أقرأها. للإلغاء أرسل /cancel"
    )


def intercept(ctx):
    storage.touch_user(ctx.user_id, ctx.username, ctx.first_name)
    state = pending_link.get(ctx.user_id)
    if not state:
        return False
    if time.time() - state["ts"] > LINK_TIMEOUT:
        pending_link.pop(ctx.user_id, None)
        return False
    text = ctx.text
    if text.split()[0].lower() in ("/cancel", "/الغاء", "/إلغاء", "إلغاء", "الغاء"):
        pending_link.pop(ctx.user_id, None)
        ctx.reply("تم إلغاء الربط.")
        return True
    if text.startswith("/") or tg.match(text, ROUTES):
        # User pressed a button or command instead of sending a key: leave the flow.
        pending_link.pop(ctx.user_id, None)
        return False

    if state["step"] == "key":
        key = text.strip()
        tg.delete_message(ctx.chat_id, ctx.message_id)
        if key.startswith("AK"):
            ctx.reply("⚠️ هذا Key ID حق حساب Live (يبدأ بـ AK). البوت يقبل Paper بس.\n"
                      "بدّل لـ Paper Trading في Alpaca وأرسل Key ID اللي يبدأ بـ PK.")
            return True
        if not KEY_RE.match(key):
            ctx.reply("هذا ما يشبه Key ID. انسخه كامل من Alpaca (حروف إنجليزية كبيرة وأرقام) وأرسله.")
            return True
        state.update(step="secret", key=key, ts=time.time())
        ctx.reply("✅ استلمت Key ID.\nالحين أرسل الـ Secret Key.")
        return True

    secret = text.strip()
    tg.delete_message(ctx.chat_id, ctx.message_id)
    if not SECRET_RE.match(secret):
        ctx.reply("هذا ما يشبه Secret Key. انسخه كامل من Alpaca وأرسله، أو /cancel")
        return True
    pending_link.pop(ctx.user_id, None)
    ctx.typing()
    try:
        acct = alp.verify_keys(state["key"], secret)
    except alp.AuthError:
        ctx.reply("❌ المفاتيح مرفوضة (401)، تأكد إنها Paper مو Live.\nجرب مرة ثانية: /ربط")
        return True
    except Exception as e:
        print(f"link: verify error for user {ctx.user_id}: {type(e).__name__}: {e}")
        ctx.reply("ما قدرت أتحقق من المفاتيح الحين (مشكلة اتصال مع Alpaca). جرب بعد شوي: /ربط")
        return True
    storage.save_keys(ctx.user_id, state["key"], secret)
    print(f"link: user {ctx.user_id} linked Alpaca paper account")
    ctx.reply(
        "تم الربط بنجاح ✅\n"
        f"حساب Paper: {acct.account_number}\n"
        f"القيمة: {money(acct.equity)} | الكاش: {money(acct.cash)}\n\n"
        f"الحين جرّب «{BTN_AI}» أو «{BTN_BEST}»."
    )
    return True


def cmd_unlink(ctx):
    pending_link.pop(ctx.user_id, None)
    storage.delete_keys(ctx.user_id)
    return "تم فك ربط حسابك وحذف مفاتيحك من البوت. تقدر تربط من جديد: /ربط"


def cmd_cancel(ctx):
    pending_link.pop(ctx.user_id, None)
    return "ما فيه عملية جارية."


# ---------- basic commands ----------

def cmd_start(ctx):
    linked = storage.get_keys(ctx.user_id) is not None
    name = ctx.first_name or "هلا"
    status = "✅ حسابك مربوط." if linked else f"🔗 حسابك مو مربوط بعد، اضغط «{BTN_LINK}» عشان تبدأ."
    return (
        f"أهلاً {name}! 👋 أنا بوت Dr7.\n\n"
        "كل شخص هنا له حسابه لحاله: تربط مفاتيح Alpaca Paper حقك، "
        "وتشوف محفظتك وتداولك وتنبيهاتك أنت بس.\n\n"
        f"{status}\n\n"
        f"{BTN_AI}: يحلل محفظتك وأسهمك\n"
        f"{BTN_BEST} / {BTN_TOP3}: توصيات من بيانات Alpaca الحقيقية\n"
        f"🔔 أراقب {WATCH_SYMBOL} كل {CHECK_EVERY // 60} دقايق وأنبهك إذا وصل {ALERT_HIGH:g} أو نزل {ALERT_LOW:g}"
    )


def cmd_account(ctx):
    name = " ".join(x for x in (ctx.first_name, ctx.last_name) if x) or "-"
    lines = [
        "👤 حسابي",
        f"الاسم: {name}",
        f"المعرف: @{ctx.username}" if ctx.username else "المعرف: -",
        f"Telegram ID: {ctx.user_id}",
    ]
    keys = storage.get_keys(ctx.user_id)
    if not keys:
        lines += ["", NOT_LINKED]
        return "\n".join(lines)
    try:
        acct = alp.UserAlpaca(*keys).account()
    except alp.AuthError:
        lines += ["", "Alpaca: ❌ المفاتيح مرفوضة (401) - اربط من جديد: /ربط"]
        return "\n".join(lines)
    lines += [
        "",
        "Alpaca Paper: ✅ مربوط",
        f"رقم الحساب: {acct.account_number}",
        f"الحالة: {getattr(acct.status, 'value', acct.status)}",
        f"القيمة: {money(acct.equity)}",
    ]
    return "\n".join(lines)


def cmd_portfolio(ctx):
    ua = user_alpaca(ctx)
    if not ua:
        return None
    try:
        acct = ua.account()
        positions = ua.positions()
        orders = ua.recent_orders(5)
    except alp.AuthError:
        return keys_rejected(ctx)
    day = float(acct.equity) - float(acct.last_equity)
    lines = [
        "💼 محفظتي (Paper)",
        f"القيمة: {money(acct.equity)}",
        f"الكاش: {money(acct.cash)}",
        f"القوة الشرائية: {money(acct.buying_power)}",
        f"تغير اليوم: {'+' if day >= 0 else ''}{money(day)}",
        "",
    ]
    if positions:
        lines.append("📈 المراكز:")
        for p in positions:
            pl = float(p.unrealized_pl)
            pct = float(p.unrealized_plpc) * 100
            lines.append(f"• {p.symbol}: {p.qty} سهم | {money(p.market_value)} | "
                         f"{'+' if pl >= 0 else ''}{money(pl)} ({pct:+.2f}%)")
    else:
        lines.append("ما فيه مراكز مفتوحة.")
    lines.append("")
    if orders:
        lines.append("🧾 آخر أوامرك:")
        for o in orders:
            side = getattr(o.side, "value", o.side)
            status = getattr(o.status, "value", o.status)
            qty = o.qty or o.notional or "-"
            lines.append(f"• {o.symbol} {side} {qty} - {status}")
    else:
        lines.append("ما فيه أوامر سابقة.")
    return "\n".join(lines)


def cmd_report(ctx):
    ua = user_alpaca(ctx)
    if not ua:
        return None
    try:
        price = ua.last_price(WATCH_SYMBOL)
        acct = ua.account()
        positions = ua.positions()
    except alp.AuthError:
        return keys_rejected(ctx)
    user = storage.get_user(ctx.user_id) or {}
    state = {"high": "آخر تنبيه: وصل حد البيع 🔴", "low": "آخر تنبيه: نزل لحد الشراء 🟢"}.get(
        user.get("last_alert") or "", "ما فيه تنبيه نشط")
    day = float(acct.equity) - float(acct.last_equity)
    total_pl = sum(float(p.unrealized_pl) for p in positions)
    return (
        "📊 التقرير\n"
        f"{WATCH_SYMBOL}: {price:.2f} (حد البيع {ALERT_HIGH:g} | حد الشراء {ALERT_LOW:g})\n"
        f"{state}\n\n"
        f"قيمة محفظتك: {money(acct.equity)}\n"
        f"تغير اليوم: {'+' if day >= 0 else ''}{money(day)}\n"
        f"عدد المراكز: {len(positions)} | ربح/خسارة غير محققة: {'+' if total_pl >= 0 else ''}{money(total_pl)}"
    )


def cmd_settings(ctx):
    linked = storage.get_keys(ctx.user_id) is not None
    return (
        "⚙️ الإعدادات\n"
        f"حسابك: {'✅ مربوط (Paper)' if linked else '❌ مو مربوط'}\n"
        f"مراقبة: {WATCH_SYMBOL} كل {CHECK_EVERY // 60} دقايق\n"
        f"تنبيه بيع: {ALERT_HIGH:g} | تنبيه شراء: {ALERT_LOW:g}\n"
        f"الـ AI: {'✅ شغال' if ai.enabled() else '⚠️ غير مفعل (ANTHROPIC_API_KEY ناقص في Render)'}\n\n"
        "/ربط ربط أو تغيير مفاتيحك\n"
        "/unlink فك الربط وحذف مفاتيحك"
    )


def cmd_unknown(ctx):
    return "ما فهمت 🤔 اختر من الأزرار تحت، أو أرسل /start"


# ---------- AI ----------

def position_dict(p):
    return {
        "symbol": p.symbol,
        "qty": float(p.qty),
        "avg_entry_price": float(p.avg_entry_price),
        "current_price": float(p.current_price),
        "market_value": float(p.market_value),
        "unrealized_pl": float(p.unrealized_pl),
        "unrealized_pl_pct": round(float(p.unrealized_plpc) * 100, 2),
    }


def ai_or_fallback(ctx, task, data, fallback_text):
    if not ai.enabled():
        return fallback_text + "\n\n⚠️ الـ AI غير مفعل في السيرفر (ANTHROPIC_API_KEY ناقص)، هذا ملخص الأرقام الحقيقية بس."
    try:
        return ai.ask(task, data)
    except ai.AIError as e:
        print(f"ai: error for user {ctx.user_id}: {e}")
        return fallback_text + f"\n\n⚠️ ما قدرت أكمل تحليل الـ AI: {e}"


def fmt_ind(i):
    return (f"{i['symbol']}: {i['close']} | 5ي {i['ret_5d_pct']:+.1f}% | 20ي {i['ret_20d_pct']:+.1f}% | "
            f"RSI {i['rsi14']} | فوق SMA20: {'نعم' if i['close'] > i['sma20'] else 'لا'}")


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
    inds = {}
    for sym, b in bars.items():
        i = alp.indicators(b)
        if i:
            i["symbol"] = sym
            inds[sym] = i
    data = {
        "account": {
            "equity": float(acct.equity),
            "cash": float(acct.cash),
            "buying_power": float(acct.buying_power),
            "day_change": round(float(acct.equity) - float(acct.last_equity), 2),
        },
        "positions": [position_dict(p) for p in positions],
        "indicators_daily": inds,
        "watch_alert": {"symbol": WATCH_SYMBOL, "sell_above": ALERT_HIGH, "buy_below": ALERT_LOW},
    }
    if positions:
        task = ("حلل محفظة هذا المستخدم: لكل مركز قل وضعه (ربح/خسارة، الاتجاه من SMA وRSI والعوائد) "
                "وتوصية واضحة (احتفظ / زد / خفف / بع) مع السبب بالأرقام. بعدها قيّم توزيع المحفظة "
                "ونسبة الكاش، واختم بأهم خطوة يسويها الحين.")
    else:
        task = ("المستخدم ما عنده مراكز مفتوحة. قيّم وضعه (الكاش والقوة الشرائية)، "
                f"وحلل {WATCH_SYMBOL} من الأرقام، وقل له وش الخطوة المناسبة. "
                "اذكر إنه يقدر يضغط «أفضل فرصة AI» عشان يشوف فرص من السوق.")
    lines = [f"🤖 تحليل محفظتك", f"القيمة: {money(acct.equity)} | الكاش: {money(acct.cash)}"]
    for p in positions:
        lines.append(f"• {p.symbol}: {float(p.unrealized_plpc) * 100:+.2f}%")
    lines += [fmt_ind(i) for i in inds.values()]
    return ai_or_fallback(ctx, task, data, "\n".join(lines))


def best_opportunities(ctx, n):
    ua = user_alpaca(ctx)
    if not ua:
        return None
    ctx.reply(f"⏳ أفحص {len(alp.UNIVERSE)} سهم من بيانات Alpaca الحقيقية...")
    ctx.typing()
    try:
        acct = ua.account()
        positions = ua.positions()
        held = [p.symbol for p in positions if is_stock_symbol(p.symbol)]
        ranked = alp.scan(ua, held)
    except alp.AuthError:
        return keys_rejected(ctx)
    if not ranked:
        return "ما رجعت بيانات أسعار من Alpaca الحين، جرب بعد شوي."
    candidates = ranked[:8]
    data = {
        "candidates_ranked_by_momentum_score": candidates,
        "user_cash": float(acct.cash),
        "user_buying_power": float(acct.buying_power),
        "user_holdings": [position_dict(p) for p in positions],
        "data_note": "daily bars from Alpaca IEX feed; score = trend/momentum composite (higher is stronger)",
    }
    which = "أفضل فرصة شراء وحدة" if n == 1 else f"أفضل {n} فرص شراء"
    task = (f"من المرشحين، اختر {which} للمستخدم الحين. لكل فرصة: السهم والسعر، ليش اخترته بالأرقام "
            "(العوائد، RSI، SMA20/SMA50، الحجم)، نقطة دخول، وقف خسارة وهدف مبنيين على low_20d/high_20d/sma20 "
            "والتذبذب، وحجم مقترح كنسبة من كاش المستخدم. إذا ما فيه فرصة مناسبة قلها بصراحة. "
            "تجنب ترشيح سهم يملكه المستخدم إلا إذا قلت إنها زيادة على مركز.")
    title = "🎯 أفضل فرصة" if n == 1 else f"🏆 أفضل {n} فرص"
    fallback = "\n".join([f"{title} (حسب مؤشر الزخم):"] + [fmt_ind(i) for i in ranked[:n]])
    return ai_or_fallback(ctx, task, data, fallback)


def cmd_best(ctx):
    return best_opportunities(ctx, 1)


def cmd_top3(ctx):
    return best_opportunities(ctx, 3)


# Order matters: more specific triggers first ("ربط حسابي" contains "حسابي").
ROUTES = [
    ("/start", cmd_start), ("/help", cmd_start),
    ("/ربط", cmd_link), ("/link", cmd_link),
    ("/unlink", cmd_unlink), ("/cancel", cmd_cancel),
    ("/account", cmd_account), ("/portfolio", cmd_portfolio), ("/report", cmd_report),
    ("/ai", cmd_ai_analysis), ("/best", cmd_best), ("/top3", cmd_top3), ("/settings", cmd_settings),
    ("فك الربط", cmd_unlink),
    ("ربط", cmd_link),
    ("أفضل 3", cmd_top3), ("افضل 3", cmd_top3),
    ("أفضل فرصة", cmd_best), ("افضل فرصة", cmd_best),
    ("تحليل", cmd_ai_analysis),
    ("محفظتي", cmd_portfolio),
    ("حسابي", cmd_account),
    ("التقرير", cmd_report),
    ("الإعدادات", cmd_settings), ("الاعدادات", cmd_settings),
]

COMMANDS = [
    ("start", "ترحيب وحالة حسابك"),
    ("link", "ربط مفاتيح Alpaca Paper حقك"),
    ("ai", "تحليل AI لمحفظتك"),
    ("best", "أفضل فرصة AI"),
    ("top3", "أفضل 3 فرص"),
    ("portfolio", "محفظتي"),
    ("account", "حسابي"),
    ("report", "التقرير"),
    ("settings", "الإعدادات"),
    ("unlink", "فك الربط وحذف مفاتيحك"),
    ("cancel", "إلغاء الربط الجاري"),
]

tg.start_bot_thread(ROUTES, cmd_unknown, intercept, KEYBOARD, COMMANDS)
print("البوت اشتغل في الكلاود ✅")


# ---------- per-user AAPL alerts ----------

_auth_warned = set()


def check_alerts_once():
    for uid in storage.linked_user_ids():
        keys = storage.get_keys(uid)
        if not keys:
            continue
        try:
            price = alp.UserAlpaca(*keys).last_price(WATCH_SYMBOL)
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
        last = (storage.get_user(uid) or {}).get("last_alert") or ""
        msg, new = None, last
        if price >= ALERT_HIGH and last != "high":
            msg, new = f"🔴 تنبيه: {WATCH_SYMBOL} وصل {price:.2f} (فوق {ALERT_HIGH:g}) - وقت البيع؟", "high"
        elif price <= ALERT_LOW and last != "low":
            msg, new = f"🟢 تنبيه: {WATCH_SYMBOL} نزل {price:.2f} (تحت {ALERT_LOW:g}) - وقت الشراء؟", "low"
        elif ALERT_LOW < price < ALERT_HIGH:
            new = ""
        if msg:
            try:
                tg.send_message(uid, msg)
                print(f"alerts: sent {new} alert to user {uid} at {price:.2f}")
            except Exception as e:
                print(f"alerts: could not notify user {uid}: {e}")
                continue
        if new != last:
            storage.set_last_alert(uid, new)


def alerts_loop():
    while True:
        try:
            check_alerts_once()
        except Exception as e:
            print(f"alerts: loop error: {type(e).__name__}: {e}")
        time.sleep(CHECK_EVERY)


if __name__ == "__main__":
    alerts_loop()
