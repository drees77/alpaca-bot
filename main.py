import os
import sys
import threading
import time

# Render pipes stdout (not a TTY), so print() is block-buffered and never shows
# up in the logs. Line-buffer it so every print appears immediately.
sys.stdout.reconfigure(line_buffering=True)
sys.stderr.reconfigure(line_buffering=True)

from flask import Flask

import telegram_bot

app = Flask(__name__)


@app.route('/')
def home():
    return "Bot is alive!"


def run_web():
    app.run(host='0.0.0.0', port=int(os.environ.get("PORT", 10000)))


threading.Thread(target=run_web, daemon=True).start()

from alpaca.trading.client import TradingClient
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockLatestQuoteRequest


def env(*names):
    for name in names:
        value = (os.getenv(name) or "").strip()
        if value:
            return value
    return ""


API_KEY = env("APCA_API_KEY_ID", "ALPACA_API_KEY", "ALPACA_KEY_ID")
SECRET_KEY = env("APCA_API_SECRET_KEY", "ALPACA_SECRET_KEY", "ALPACA_API_SECRET")
PAPER = env("ALPACA_PAPER").lower() not in ("false", "0", "no", "live")

trading_client = TradingClient(API_KEY or None, SECRET_KEY or None, paper=PAPER)
data_client = StockHistoricalDataClient(API_KEY or None, SECRET_KEY or None)

SYMBOL = env("SYMBOL") or "AAPL"
ALERT_HIGH = float(env("ALERT_HIGH") or 280)
ALERT_LOW = float(env("ALERT_LOW") or 240)
CHECK_EVERY = 300  # seconds

TELEGRAM_CHAT_ID = env("TELEGRAM_CHAT_ID")

print(
    "config: "
    f"BOT_TOKEN set={bool(telegram_bot.get_token())}, "
    f"APCA_API_KEY_ID set={bool(API_KEY)}, APCA_API_SECRET_KEY set={bool(SECRET_KEY)}, "
    f"paper={PAPER}, TELEGRAM_CHAT_ID set={bool(TELEGRAM_CHAT_ID)}, "
    f"symbol={SYMBOL} low={ALERT_LOW} high={ALERT_HIGH}"
)


def alpaca_error(e):
    """Short, readable description of an Alpaca error (instead of an nginx HTML page)."""
    text = str(e)
    if "401" in text or "403" in text or "forbidden" in text.lower() or "unauthorized" in text.lower():
        if not API_KEY or not SECRET_KEY:
            return "مفاتيح Alpaca مو محطوطة (APCA_API_KEY_ID / APCA_API_SECRET_KEY)"
        return f"مفاتيح Alpaca مرفوضة (401) - تأكد إنها مفاتيح {'Paper' if PAPER else 'Live'} صحيحة"
    return text.strip().splitlines()[0][:200] if text.strip() else type(e).__name__


def send_alert(msg):
    print(msg)
    chats = set(telegram_bot.subscribers)
    if TELEGRAM_CHAT_ID:
        chats.add(TELEGRAM_CHAT_ID)
    for chat_id in chats:
        try:
            telegram_bot.send_message(chat_id, msg)
        except Exception as e:
            print(f"Telegram error (chat {chat_id}): {e}")


def get_price(symbol):
    req = StockLatestQuoteRequest(symbol_or_symbols=symbol)
    quote = data_client.get_stock_latest_quote(req)
    return quote[symbol].ask_price


# ---------- Telegram handlers ----------

BTN_AI = "🤖 تحليل AI"
BTN_PORTFOLIO = "💼 محفظتي"
BTN_REPORT = "📊 التقرير"
BTN_ACCOUNT = "👤 حسابي"
BTN_SETTINGS = "⚙️ الإعدادات"
KEYBOARD = [[BTN_AI, BTN_PORTFOLIO], [BTN_REPORT, BTN_ACCOUNT], [BTN_SETTINGS]]

last_alert = ""


def price_or_error():
    try:
        return get_price(SYMBOL), None
    except Exception as e:
        err = alpaca_error(e)
        print(f"خطأ Alpaca: {err}")
        return None, err


def cmd_start(msg):
    return (
        "أهلاً! بوت Dr7 شغال ✅\n"
        f"أراقب {SYMBOL} كل {CHECK_EVERY // 60} دقايق وأنبهك إذا وصل {ALERT_HIGH:g} أو نزل {ALERT_LOW:g}.\n"
        "اختر من الأزرار تحت."
    )


def cmd_analysis(msg):
    price, err = price_or_error()
    if err:
        return f"ما قدرت أحلل الحين: {err}"
    span = ALERT_HIGH - ALERT_LOW
    pos = (price - ALERT_LOW) / span * 100 if span else 0
    if price >= ALERT_HIGH:
        view = "🔴 السعر فوق حد البيع، منطقة بيع/جني أرباح."
    elif price <= ALERT_LOW:
        view = "🟢 السعر تحت حد الشراء، منطقة شراء."
    elif pos >= 70:
        view = "🟠 قريب من حد البيع، راقب."
    elif pos <= 30:
        view = "🟡 قريب من حد الشراء، راقب."
    else:
        view = "⚪ في المنتصف، انتظار."
    return (
        f"🤖 تحليل {SYMBOL}\n"
        f"السعر: {price}\n"
        f"موقعه بين {ALERT_LOW:g} و {ALERT_HIGH:g}: {pos:.0f}%\n"
        f"{view}\n"
        "(تحليل بسيط مبني على حدود التنبيه، مو نصيحة مالية)"
    )


def cmd_portfolio(msg):
    try:
        acct = trading_client.get_account()
        positions = trading_client.get_all_positions()
    except Exception as e:
        err = alpaca_error(e)
        print(f"خطأ Alpaca: {err}")
        return f"ما قدرت أجيب المحفظة: {err}"
    lines = [
        f"💼 محفظتي ({'Paper' if PAPER else 'Live'})",
        f"القيمة: ${float(acct.equity):,.2f}",
        f"الكاش: ${float(acct.cash):,.2f}",
        f"القوة الشرائية: ${float(acct.buying_power):,.2f}",
    ]
    if positions:
        lines.append("المراكز:")
        for p in positions:
            lines.append(f"• {p.symbol}: {p.qty} سهم | ربح/خسارة ${float(p.unrealized_pl):,.2f}")
    else:
        lines.append("ما فيه مراكز مفتوحة.")
    return "\n".join(lines)


def cmd_report(msg):
    price, err = price_or_error()
    state = {"high": "آخر تنبيه: بيع 🔴", "low": "آخر تنبيه: شراء 🟢"}.get(last_alert, "ما فيه تنبيه نشط")
    return (
        f"📊 التقرير\n"
        f"{SYMBOL}: {price if price is not None else 'غير متاح - ' + err}\n"
        f"حد البيع: {ALERT_HIGH:g} | حد الشراء: {ALERT_LOW:g}\n"
        f"{state}"
    )


def cmd_account(msg):
    user = msg.get("from") or {}
    name = " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x) or "-"
    lines = [
        "👤 حسابي",
        f"الاسم: {name}",
        f"المعرف: @{user['username']}" if user.get("username") else "المعرف: -",
        f"رقم المحادثة: {msg['chat']['id']}",
    ]
    try:
        acct = trading_client.get_account()
        lines.append(f"حساب Alpaca: {acct.status} ({'Paper' if PAPER else 'Live'})")
    except Exception as e:
        lines.append(f"حساب Alpaca: {alpaca_error(e)}")
    return "\n".join(lines)


def cmd_settings(msg):
    return (
        "⚙️ الإعدادات\n"
        f"السهم: {SYMBOL}\n"
        f"حد البيع: {ALERT_HIGH:g}\n"
        f"حد الشراء: {ALERT_LOW:g}\n"
        f"الفحص كل: {CHECK_EVERY // 60} دقايق\n"
        f"الحساب: {'Paper' if PAPER else 'Live'}\n"
        f"رقم محادثتك: {msg['chat']['id']}\n"
        "(تتغير من Render Environment: SYMBOL, ALERT_HIGH, ALERT_LOW)"
    )


def cmd_unknown(msg):
    return "ما فهمت الأمر 🤔 اختر من الأزرار تحت، أو أرسل /start"


telegram_bot.start_bot_thread(
    {
        "/start": cmd_start,
        "/help": cmd_start,
        "/price": cmd_report,
        "تحليل": cmd_analysis,
        "محفظتي": cmd_portfolio,
        "التقرير": cmd_report,
        "حسابي": cmd_account,
        "الإعدادات": cmd_settings,
    },
    cmd_unknown,
    KEYBOARD,
)

print("البوت اشتغل في الكلاود ✅")

while True:
    try:
        price = get_price(SYMBOL)
        print(f"{SYMBOL} السعر الحالي: {price}")

        if price >= ALERT_HIGH and last_alert != "high":
            send_alert(f"🔴 {SYMBOL} وصل {price} - وقت البيع!")
            last_alert = "high"
        elif price <= ALERT_LOW and last_alert != "low":
            send_alert(f"🟢 {SYMBOL} نزل {price} - وقت الشراء!")
            last_alert = "low"
        elif ALERT_LOW < price < ALERT_HIGH:
            last_alert = ""

    except Exception as e:
        print(f"خطأ: {alpaca_error(e)}")

    time.sleep(CHECK_EVERY)
