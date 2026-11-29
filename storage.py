"""Per-user storage: each Telegram user has their own row and their own Alpaca keys.

Keys are encrypted at rest with Fernet. The encryption key comes from
ENCRYPTION_KEY, or is derived from BOT_TOKEN when ENCRYPTION_KEY is not set.

Backend:
  - DATABASE_URL set (postgres://...): PostgreSQL via pg8000. Survives deploys.
  - otherwise: SQLite file at DB_PATH (default bot.db). On Render's free plan the
    disk is wiped on every deploy/restart, so users would have to link again.
"""
import base64
import hashlib
import os
import sqlite3
import ssl
import threading
import time
from urllib.parse import parse_qs, unquote, urlparse

from cryptography.fernet import Fernet, InvalidToken

_lock = threading.Lock()
_conn = None
_backend = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    telegram_id BIGINT PRIMARY KEY,
    username TEXT,
    first_name TEXT,
    api_key_enc TEXT,
    secret_enc TEXT,
    linked_at DOUBLE PRECISION,
    last_alert TEXT DEFAULT ''
)
"""


def _fernet():
    key = (os.environ.get("ENCRYPTION_KEY") or "").strip()
    if key:
        try:
            return Fernet(key.encode())
        except ValueError:
            # Any other string: derive a valid Fernet key from it.
            pass
    else:
        key = (os.environ.get("BOT_TOKEN") or os.environ.get("TELEGRAM_TOKEN") or "").strip()
        if not key:
            raise RuntimeError("ENCRYPTION_KEY or BOT_TOKEN must be set to store Alpaca keys")
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(key.encode()).digest()))


def encrypt(text):
    return _fernet().encrypt(text.encode()).decode()


def decrypt(token):
    try:
        return _fernet().decrypt(token.encode()).decode()
    except (InvalidToken, ValueError):
        return None


def _connect_postgres(url):
    import pg8000.dbapi

    u = urlparse(url)
    q = parse_qs(u.query)
    sslmode = (q.get("sslmode") or [""])[0]
    use_ssl = sslmode not in ("", "disable") or (sslmode == "" and "." in (u.hostname or ""))
    return pg8000.dbapi.connect(
        user=unquote(u.username or ""),
        password=unquote(u.password or ""),
        host=u.hostname,
        port=u.port or 5432,
        database=(u.path or "/").lstrip("/"),
        ssl_context=ssl.create_default_context() if use_ssl else None,
    )


def init():
    global _conn, _backend
    url = (os.environ.get("DATABASE_URL") or "").strip()
    if url.startswith(("postgres://", "postgresql://")):
        _conn = _connect_postgres(url)
        _backend = "postgres"
    else:
        path = os.environ.get("DB_PATH") or "bot.db"
        _conn = sqlite3.connect(path, check_same_thread=False)
        _backend = f"sqlite ({path})"
    _execute(SCHEMA)
    return _backend


def _execute(sql, params=(), fetch=False):
    if _backend == "postgres":
        sql = sql.replace("?", "%s")
    with _lock:
        for attempt in (1, 2):
            try:
                cur = _conn.cursor()
                cur.execute(sql, params)
                rows = cur.fetchall() if fetch else None
                _conn.commit()
                return rows
            except Exception:
                try:
                    _conn.rollback()
                except Exception:
                    pass
                if attempt == 2 or _backend != "postgres":
                    raise
                _reconnect()


def _reconnect():
    global _conn
    try:
        _conn.close()
    except Exception:
        pass
    _conn = _connect_postgres(os.environ["DATABASE_URL"].strip())


COLUMNS = ("telegram_id", "username", "first_name", "api_key_enc", "secret_enc", "linked_at", "last_alert")


def _row_to_user(row):
    return dict(zip(COLUMNS, row)) if row else None


def get_user(telegram_id):
    rows = _execute(f"SELECT {', '.join(COLUMNS)} FROM users WHERE telegram_id = ?", (int(telegram_id),), fetch=True)
    return _row_to_user(rows[0]) if rows else None


def touch_user(telegram_id, username, first_name):
    if get_user(telegram_id):
        _execute("UPDATE users SET username = ?, first_name = ? WHERE telegram_id = ?",
                 (username, first_name, int(telegram_id)))
    else:
        _execute("INSERT INTO users (telegram_id, username, first_name, last_alert) VALUES (?, ?, ?, '')",
                 (int(telegram_id), username, first_name))


def save_keys(telegram_id, api_key, secret):
    _execute("UPDATE users SET api_key_enc = ?, secret_enc = ?, linked_at = ?, last_alert = '' WHERE telegram_id = ?",
             (encrypt(api_key), encrypt(secret), time.time(), int(telegram_id)))


def delete_keys(telegram_id):
    _execute("UPDATE users SET api_key_enc = NULL, secret_enc = NULL, linked_at = NULL, last_alert = '' "
             "WHERE telegram_id = ?", (int(telegram_id),))


def get_keys(telegram_id):
    """Return (api_key, secret) for this user only, or None if not linked / undecryptable."""
    user = get_user(telegram_id)
    if not user or not user["api_key_enc"] or not user["secret_enc"]:
        return None
    key, secret = decrypt(user["api_key_enc"]), decrypt(user["secret_enc"])
    if not key or not secret:
        return None
    return key, secret


def linked_user_ids():
    rows = _execute("SELECT telegram_id FROM users WHERE api_key_enc IS NOT NULL AND secret_enc IS NOT NULL",
                    fetch=True)
    return [r[0] for r in rows]


def set_last_alert(telegram_id, value):
    _execute("UPDATE users SET last_alert = ? WHERE telegram_id = ?", (value, int(telegram_id)))
