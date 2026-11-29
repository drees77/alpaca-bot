"""Telegram bot (long polling) running in a background thread.

Only depends on `requests`. main.py registers handlers with
start_bot_thread(handlers, default_handler, keyboard):
  - handlers: {"/start": fn, "محفظتي": fn, ...}. Keys starting with "/" match
    commands; other keys match when the message text contains them (so button
    labels work with or without their emoji).
  - default_handler: called for any other message, so the bot never stays silent.
Each handler takes the message dict and returns the reply text.
"""
import os
import threading
import time

import requests

POLL_TIMEOUT = 50  # seconds Telegram holds each getUpdates request open

# Chats that messaged the bot since the last restart; alerts go here too.
subscribers = set()
_keyboard = None


def get_token():
    for name in ("BOT_TOKEN", "TELEGRAM_TOKEN", "TELEGRAM_BOT_TOKEN"):
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return ""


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
    params = {"chat_id": chat_id, "text": text}
    if _keyboard:
        params["reply_markup"] = {"keyboard": _keyboard, "resize_keyboard": True}
    return api("sendMessage", **params)


def _find_handler(text, handlers):
    if text.startswith("/"):
        return handlers.get(text.split()[0].split("@")[0].lower())
    for key, fn in handlers.items():
        if not key.startswith("/") and key in text:
            return fn
    return None


def _handle(msg, handlers, default_handler):
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()
    subscribers.add(chat_id)
    print(f"telegram: message from chat {chat_id}: {text[:40]!r}", flush=True)
    handler = _find_handler(text, handlers) or default_handler
    try:
        reply = handler(msg)
    except Exception as e:
        print(f"telegram: handler error for {text[:40]!r}: {e}", flush=True)
        reply = "صار خطأ وأنا أجهز الرد، جرب مرة ثانية بعد شوي."
    send_message(chat_id, reply)


def run_bot(handlers, default_handler):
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
                        _handle(msg, handlers, default_handler)
                    except Exception as e:
                        print(f"telegram: error handling update {upd['update_id']}: {e}", flush=True)
            backoff = 1
        except Exception as e:
            # Network errors, 401 (bad token), 409 (another instance polling the same bot).
            print(f"telegram: polling error: {e} (retrying in {backoff}s)", flush=True)
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)


def start_bot_thread(handlers, default_handler, keyboard=None):
    global _keyboard
    _keyboard = keyboard
    t = threading.Thread(target=run_bot, args=(handlers, default_handler), name="telegram-bot", daemon=True)
    t.start()
    return t
