"""Telegram bot (long polling) running in a background thread.

Only depends on `requests`. Commands are registered by main.py via
start_bot_thread(commands), where each command maps to a function that takes
the incoming message dict and returns the reply text.
"""
import os
import threading
import time

import requests

POLL_TIMEOUT = 50  # seconds Telegram holds each getUpdates request open

# Chats that sent /start since the last restart; alerts go here too.
subscribers = set()


def get_token():
    return (os.environ.get("BOT_TOKEN") or os.environ.get("TELEGRAM_TOKEN") or "").strip()


def api(method, **params):
    token = get_token()
    if not token:
        raise RuntimeError("BOT_TOKEN / TELEGRAM_TOKEN is not set")
    r = requests.post(
        f"https://api.telegram.org/bot{token}/{method}",
        json=params,
        timeout=POLL_TIMEOUT + 15,
    )
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"{method} failed: {data.get('error_code')} {data.get('description')}")
    return data["result"]


def send_message(chat_id, text):
    return api("sendMessage", chat_id=chat_id, text=text)


def _handle(msg, commands):
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()
    if not text.startswith("/"):
        return
    command = text.split()[0].split("@")[0].lower()
    if command == "/start":
        subscribers.add(chat_id)
        print(f"telegram: /start from chat {chat_id}", flush=True)
    handler = commands.get(command)
    if handler:
        send_message(chat_id, handler(msg))


def run_bot(commands):
    if not get_token():
        print("telegram: BOT_TOKEN / TELEGRAM_TOKEN is not set; telegram bot NOT started", flush=True)
        return

    offset = None
    backoff = 1
    while True:
        try:
            if offset is None:
                me = api("getMe")
                print(f"telegram: Starting telegram bot polling as @{me['username']}", flush=True)
                api("deleteWebhook", drop_pending_updates=False)
                offset = 0
            updates = api("getUpdates", offset=offset, timeout=POLL_TIMEOUT, allowed_updates=["message"])
            for upd in updates:
                offset = upd["update_id"] + 1
                msg = upd.get("message")
                if msg:
                    try:
                        _handle(msg, commands)
                    except Exception as e:
                        print(f"telegram: error handling update {upd['update_id']}: {e}", flush=True)
            backoff = 1
        except Exception as e:
            # Network errors, 401 (bad token), 409 (another instance polling the same bot).
            print(f"telegram: polling error: {e} (retrying in {backoff}s)", flush=True)
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)


def start_bot_thread(commands):
    t = threading.Thread(target=run_bot, args=(commands,), name="telegram-bot", daemon=True)
    t.start()
    return t
