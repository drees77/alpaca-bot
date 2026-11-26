from flask import Flask
import threading
import os
app = Flask(__name__)
@app.route('/')
def home():
    return "Bot is alive!"
def run_web():
    app.run(host='0.0.0.0', port=int(os.environ.get("PORT", 10000)))
threading.Thread(target=run_web, daemon=True).start()
import os
import time
import requests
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

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

def send_alert(msg):
    print(msg)
    if TELEGRAM_TOKEN and TELEGRAM_CHAT_ID:
        try:
            url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
            requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": msg})
        except Exception as e:
            print(f"Telegram error: {e}")

def get_price(symbol):
    req = StockLatestQuoteRequest(symbol_or_symbols=symbol)
    quote = data_client.get_stock_latest_quote(req)
    return quote[symbol].ask_price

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
