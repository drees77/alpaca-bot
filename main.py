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

API_KEY = os.getenv("APCA_API_KEY_ID")
SECRET_KEY = os.getenv("APCA_API_SECRET_KEY")

trading_client = TradingClient(API_KEY, SECRET_KEY, paper=True)
data_client = StockHistoricalDataClient(API_KEY, SECRET_KEY)

SYMBOL = "AAPL"
ALERT_HIGH = 280
ALERT_LOW = 240

TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()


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


def cmd_start(msg):
    return (
        "أهلاً! بوت Dr7 شغال ✅\n"
        f"أراقب {SYMBOL} كل 5 دقايق وأنبهك إذا وصل {ALERT_HIGH} أو نزل {ALERT_LOW}.\n"
        "/price السعر الحالي"
    )


def cmd_price(msg):
    try:
        return f"{SYMBOL} السعر الحالي: {get_price(SYMBOL)}"
    except Exception as e:
        print(f"خطأ في جلب السعر: {e}")
        return "ما قدرت أجيب السعر الحين، جرب بعد شوي."


telegram_bot.start_bot_thread({"/start": cmd_start, "/price": cmd_price})

print("البوت اشتغل في الكلاود ✅")

last_alert = ""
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
        print(f"خطأ: {e}")

    time.sleep(300)
