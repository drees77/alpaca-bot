"""Telegram bot (long polling) running in background threads.

Only depends on `requests`. main.py registers:
  - routes: ordered list of (trigger, handler). A trigger starting with "/" matches
    that command; any other trigger matches when the message text contains it.
    First match wins, so put longer/more specific triggers first.
  - default: handler for anything else, so the bot never stays silent.
  - intercept: optional handler called first; return True to consume the message
    (used for multi-step flows such as linking Alpaca keys).
Handlers receive a Ctx and may call ctx.reply(...) any number of times; a string
they return is sent as a reply too.
"""
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests

POLL_TIMEOUT = 50  # seconds Telegram holds each getUpdates request open
MAX_LEN = 4000     # Telegram's limit is 4096 characters per message

_keyboard = None
_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="tg-handler")
_user_locks = {}
_user_locks_guard = threading.Lock()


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


def inline(rows):
    """rows: [[(label, callback_data), ...], ...] -> Telegram inline keyboard."""
    def button(t, d):
        if d.startswith(("https://", "http://")):
            return {"text": t, "url": d}  # opens the link (e.g. Alpaca's own site)
        return {"text": t, "callback_data": d[:64]}
    return {"inline_keyboard": [[button(t, d) for t, d in row] for row in rows if row]}


def send_message(chat_id, text, keyboard=True, buttons=None):
    text = text or "-"
    chunks = [text[i:i + MAX_LEN] for i in range(0, len(text), MAX_LEN)]
    for n, chunk in enumerate(chunks):
        params = {"chat_id": chat_id, "text": chunk, "disable_web_page_preview": True}
        if buttons and n == len(chunks) - 1:
            params["reply_markup"] = inline(buttons)
        elif keyboard and _keyboard:
            kb = _keyboard(chat_id) if callable(_keyboard) else _keyboard
            params["reply_markup"] = {"keyboard": kb, "resize_keyboard": True, "is_persistent": True}
        api("sendMessage", **params)


def edit_message(chat_id, message_id, text, buttons=None):
    params = {"chat_id": chat_id, "message_id": message_id, "text": (text or "-")[:MAX_LEN],
              "disable_web_page_preview": True}
    if buttons:
        params["reply_markup"] = inline(buttons)
    try:
        api("editMessageText", **params)
    except RuntimeError as e:
        if "message is not modified" not in str(e):
            send_message(chat_id, text, buttons=buttons)


def delete_message(chat_id, message_id):
    try:
        api("deleteMessage", chat_id=chat_id, message_id=message_id)
        return True
    except Exception as e:
        print(f"telegram: could not delete message {message_id}: {e}", flush=True)
        return False


class Ctx:
    def __init__(self, msg, callback=None):
        self.msg = msg
        self.callback = callback
        self.data = callback.get("data", "") if callback else ""
        self.chat_id = msg["chat"]["id"]
        self.chat_type = msg["chat"].get("type", "private")
        sender = (callback or msg).get("from") or {}
        self.user_id = sender.get("id", self.chat_id)
        self.username = sender.get("username")
        self.first_name = sender.get("first_name") or ""
        self.last_name = sender.get("last_name") or ""
        self.text = (msg.get("text") or "").strip()
        self.message_id = msg.get("message_id")

    def reply(self, text, keyboard=True, buttons=None):
        send_message(self.chat_id, text, keyboard, buttons)

    def show(self, text, buttons=None):
        """Edit the message the button was on (keeps navigation in one message), or send a new one."""
        if self.callback:
            edit_message(self.chat_id, self.message_id, text, buttons)
        else:
            send_message(self.chat_id, text, buttons=buttons)

    def answer(self, text=None):
        if self.callback:
            try:
                api("answerCallbackQuery", callback_query_id=self.callback["id"], text=text or "")
            except Exception:
                pass

    def typing(self):
        try:
            api("sendChatAction", chat_id=self.chat_id, action="typing")
        except Exception:
            pass


def match(text, routes):
    if text.startswith("/"):
        command = text.split()[0].split("@")[0].lower()
        for trigger, fn in routes:
            if trigger.startswith("/") and trigger == command:
                return fn
        return None
    for trigger, fn in routes:
        # A button (or a keyword typed on its own). A longer sentence that merely contains the word
        # goes to the chat instead, e.g. «وش رايك بتحليل تسلا» is not the «تحليل AI» button.
        if not trigger.startswith("/") and trigger in text and len(text) - len(trigger) <= 6:
            return fn
    return None


_SECRETISH = re.compile(r"[A-Za-z0-9/+=_-]{12,}")


def safe_log_text(text):
    """Never write keys/secrets to the logs: mask any long token."""
    return _SECRETISH.sub("***", text or "")[:30]


def _user_lock(user_id):
    with _user_locks_guard:
        return _user_locks.setdefault(user_id, threading.Lock())


def _handle(msg, routes, default, intercept):
    ctx = Ctx(msg)
    print(f"telegram: message from user {ctx.user_id}: {safe_log_text(ctx.text)!r}", flush=True)
    # One message at a time per user (keeps multi-step flows in order); users run in parallel.
    with _user_lock(ctx.user_id):
        try:
            if intercept and intercept(ctx):
                return
            handler = match(ctx.text, routes) or default
            reply = handler(ctx)
            if reply:
                ctx.reply(reply)
        except Exception as e:
            print(f"telegram: handler error for {safe_log_text(ctx.text)!r}: {type(e).__name__}: {e}", flush=True)
            try:
                ctx.reply("صار خطأ وأنا أجهز الرد، جرب مرة ثانية بعد شوي.")
            except Exception:
                pass


def _handle_callback(cb, callbacks):
    msg = cb.get("message") or {"chat": {"id": cb["from"]["id"], "type": "private"}, "message_id": None}
    ctx = Ctx(msg, cb)
    print(f"telegram: button from user {ctx.user_id}: {ctx.data[:30]!r}", flush=True)
    prefix, _, arg = ctx.data.partition(":")
    with _user_lock(ctx.user_id):
        try:
            fn = callbacks.get(prefix)
            if not fn:
                ctx.answer("هذا الزر قديم")
                return
            ctx.answer()
            reply = fn(ctx, arg)
            if reply:
                ctx.reply(reply)
        except Exception as e:
            print(f"telegram: callback error for {ctx.data[:30]!r}: {type(e).__name__}: {e}", flush=True)
            try:
                ctx.reply("صار خطأ وأنا أجهز الرد، جرب مرة ثانية بعد شوي.")
            except Exception:
                pass


def run_bot(routes, default, intercept=None, commands=None, callbacks=None):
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
                if commands:
                    try:
                        api("setMyCommands", commands=[{"command": c, "description": d} for c, d in commands])
                    except Exception as e:
                        print(f"telegram: setMyCommands failed: {e}", flush=True)
                offset = 0
            updates = api("getUpdates", offset=offset, timeout=POLL_TIMEOUT,
                          allowed_updates=["message", "callback_query"])
            for upd in updates:
                offset = upd["update_id"] + 1
                msg = upd.get("message")
                if msg and msg.get("text"):
                    _pool.submit(_handle, msg, routes, default, intercept)
                elif upd.get("callback_query") and callbacks:
                    _pool.submit(_handle_callback, upd["callback_query"], callbacks)
            backoff = 1
        except Exception as e:
            # Network errors, 401 (bad token), 409 (another instance polling the same bot,
            # normal for a few seconds while Render swaps instances during a deploy).
            print(f"telegram: polling error: {e} (retrying in {backoff}s)", flush=True)
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)


def start_bot_thread(routes, default, intercept=None, keyboard=None, commands=None, callbacks=None):
    global _keyboard
    _keyboard = keyboard
    t = threading.Thread(target=run_bot, args=(routes, default, intercept, commands, callbacks),
                         name="telegram-bot", daemon=True)
    t.start()
    return t
