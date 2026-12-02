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


# Columns added after the first release. Added with ALTER TABLE so existing rows are kept.
USER_MIGRATIONS = [
    ("live_key_enc", "TEXT"),
    ("live_secret_enc", "TEXT"),
    ("mode", "TEXT DEFAULT 'paper'"),
    ("auto_trade", "INTEGER DEFAULT 0"),
    ("risk_pct", "DOUBLE PRECISION DEFAULT 1.0"),
    ("trade_usd", "DOUBLE PRECISION DEFAULT 1000"),
    ("max_open", "INTEGER DEFAULT 3"),
    ("notify_on", "INTEGER DEFAULT 1"),
    ("paper_account", "TEXT"),
    ("live_account", "TEXT"),
    ("buy_dip_pct", "DOUBLE PRECISION DEFAULT 3"),
    ("tp_pct", "DOUBLE PRECISION DEFAULT 5"),
    ("sl_pct", "DOUBLE PRECISION DEFAULT 5"),
    ("trade_sar", "DOUBLE PRECISION DEFAULT 100"),
    ("max_loss_sar", "DOUBLE PRECISION DEFAULT 500"),
    ("created_at", "DOUBLE PRECISION"),
    ("full_auto", "INTEGER DEFAULT 0"),
    ("full_auto_since", "DOUBLE PRECISION"),
    ("auto_paused_until", "DOUBLE PRECISION DEFAULT 0"),
    ("nickname", "TEXT"),
    ("blocked_symbols", "TEXT DEFAULT ''"),
    ("trade_pct", "DOUBLE PRECISION DEFAULT 5"),
    ("day_stop_pct", "DOUBLE PRECISION DEFAULT 2"),
    ("week_stop_pct", "DOUBLE PRECISION DEFAULT 10"),
    ("t2_pct", "DOUBLE PRECISION DEFAULT 6"),
    ("conf_min", "DOUBLE PRECISION DEFAULT 70"),
    ("beginner_on", "INTEGER DEFAULT 0"),
    ("beast_on", "INTEGER DEFAULT 0"),
    ("beast_amount_sar", "DOUBLE PRECISION DEFAULT 500"),
    ("plan_amount_sar", "DOUBLE PRECISION"),
    ("plan_risk", "TEXT"),
    ("plan_since", "DOUBLE PRECISION"),
    ("ibkr_token_enc", "TEXT"),
    ("ibkr_linked_at", "DOUBLE PRECISION"),
    ("broker", "TEXT DEFAULT 'alpaca'"),
    ("ibkr_mode", "TEXT DEFAULT 'paper'"),
    ("subscribed", "INTEGER DEFAULT 0"),
    ("sub_until", "DOUBLE PRECISION"),
    ("max_price_usd", "DOUBLE PRECISION DEFAULT 300"),
    ("min_price_usd", "DOUBLE PRECISION DEFAULT 1"),
    ("trail_pct", "DOUBLE PRECISION DEFAULT 5"),
    # الخطوة 3: أوتو/عني لكل مهارة (0 = عني/تنبيه فقط، 1 = أوتو ينفّذ) — الحيتان/المضاربة فقط (Alpaca)
    ("auto_whales", "INTEGER DEFAULT 0"),
    ("auto_scalp", "INTEGER DEFAULT 0"),
    # الخطوة 4: سقف خسارة موحّد لكل صفقة من أي مهارة (% من الرصيد)
    ("risk_cap_pct", "DOUBLE PRECISION DEFAULT 2"),
    # الخطوة 5: تحكّم التلجرام + فصل Paper/Live
    ("halted", "INTEGER DEFAULT 0"),              # Kill Switch: يوقف كل الدخول (تلقائي + يدوي)
    ("live_probation", "INTEGER DEFAULT 1"),      # أول صفقة Live صغيرة للتجربة
    ("live_test_sar", "DOUBLE PRECISION DEFAULT 40"),  # مبلغ صفقة التجربة الأولى في Live
]

# Trade columns added later (why the trade was taken, its pattern) - for the trade plan and trader memory.
TRADE_MIGRATIONS = [("reason", "TEXT"), ("tags", "TEXT")]

APP_SETTINGS_SQL = """
CREATE TABLE IF NOT EXISTS app_settings (
    name TEXT PRIMARY KEY,
    value TEXT
)
"""

SIGNALS_SQL = """
CREATE TABLE IF NOT EXISTS signals (
    telegram_id BIGINT NOT NULL,
    skey TEXT NOT NULL,
    sent_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (telegram_id, skey)
)
"""

TRADES_PG = """
CREATE TABLE IF NOT EXISTS trades (
    id BIGSERIAL PRIMARY KEY,
    telegram_id BIGINT NOT NULL,
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    qty DOUBLE PRECISION NOT NULL,
    entry_price DOUBLE PRECISION,
    stop DOUBLE PRECISION,
    target1 DOUBLE PRECISION,
    target2 DOUBLE PRECISION,
    t1_hit INTEGER DEFAULT 0,
    status TEXT NOT NULL,
    source TEXT,
    entry_order_id TEXT,
    stop_order_id TEXT,
    opened_at DOUBLE PRECISION,
    closed_at DOUBLE PRECISION,
    exit_price DOUBLE PRECISION,
    realized_pnl DOUBLE PRECISION DEFAULT 0,
    exit_reason TEXT
)
"""
TRADES_SQLITE = TRADES_PG.replace("id BIGSERIAL PRIMARY KEY", "id INTEGER PRIMARY KEY AUTOINCREMENT")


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
    for col, decl in USER_MIGRATIONS:
        try:
            if _backend == "postgres":
                _execute(f"ALTER TABLE users ADD COLUMN IF NOT EXISTS {col} {decl}")
            elif col not in _sqlite_columns("users"):
                _execute(f"ALTER TABLE users ADD COLUMN {col} {decl}")
        except Exception as e:
            print(f"storage: migration {col} failed: {e}")
    _execute(TRADES_PG if _backend == "postgres" else TRADES_SQLITE)
    for col, decl in TRADE_MIGRATIONS:
        try:
            if _backend == "postgres":
                _execute(f"ALTER TABLE trades ADD COLUMN IF NOT EXISTS {col} {decl}")
            elif col not in _sqlite_columns("trades"):
                _execute(f"ALTER TABLE trades ADD COLUMN {col} {decl}")
        except Exception as e:
            print(f"storage: trades migration {col} failed: {e}")
    _execute(SIGNALS_SQL)
    _execute(APP_SETTINGS_SQL)
    # Users from before created_at existed: use the time they first linked.
    _execute("UPDATE users SET created_at = linked_at WHERE created_at IS NULL AND linked_at IS NOT NULL")
    return _backend


def _sqlite_columns(table):
    return [r[1] for r in _execute(f"PRAGMA table_info({table})", fetch=True)]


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


COLUMNS = ("telegram_id", "username", "first_name", "api_key_enc", "secret_enc", "linked_at", "last_alert",
           "live_key_enc", "live_secret_enc", "mode", "auto_trade", "risk_pct", "trade_usd", "max_open",
           "notify_on", "paper_account", "live_account", "buy_dip_pct", "tp_pct", "sl_pct", "trade_sar",
           "max_loss_sar", "created_at", "full_auto", "full_auto_since", "auto_paused_until", "nickname",
           "blocked_symbols", "trade_pct", "day_stop_pct", "week_stop_pct", "t2_pct", "conf_min", "beginner_on",
           "beast_on", "beast_amount_sar", "plan_amount_sar", "plan_risk", "plan_since", "ibkr_token_enc",
           "ibkr_linked_at", "broker", "ibkr_mode", "subscribed", "sub_until", "max_price_usd", "min_price_usd",
           "trail_pct", "auto_whales", "auto_scalp", "risk_cap_pct",
           "halted", "live_probation", "live_test_sar")
SETTINGS_DEFAULTS = {"mode": "paper", "auto_trade": 0, "risk_pct": 1.0, "trade_usd": 1000.0, "max_open": 3,
                     "notify_on": 1, "buy_dip_pct": 3.0, "tp_pct": 5.0, "sl_pct": 5.0, "trade_sar": 100.0,
                     "max_loss_sar": 500.0, "full_auto": 0, "auto_paused_until": 0.0, "blocked_symbols": "",
                     "trade_pct": 5.0, "day_stop_pct": 2.0, "week_stop_pct": 10.0, "t2_pct": 6.0, "conf_min": 70.0,
                     "beginner_on": 0, "beast_on": 0, "beast_amount_sar": 500.0,
                     "broker": "alpaca", "ibkr_mode": "paper", "subscribed": 0, "max_price_usd": 300.0,
                     "min_price_usd": 1.0, "trail_pct": 5.0,
                     "auto_whales": 0, "auto_scalp": 0, "risk_cap_pct": 2.0,
                     "halted": 0, "live_probation": 1, "live_test_sar": 40.0}


def _row_to_user(row):
    if not row:
        return None
    user = dict(zip(COLUMNS, row))
    for k, v in SETTINGS_DEFAULTS.items():
        if user.get(k) is None:
            user[k] = v
    return user


def get_user(telegram_id):
    rows = _execute(f"SELECT {', '.join(COLUMNS)} FROM users WHERE telegram_id = ?", (int(telegram_id),), fetch=True)
    return _row_to_user(rows[0]) if rows else None


def touch_user(telegram_id, username, first_name):
    """Create or refresh the user's row. Returns True when the user is new."""
    if get_user(telegram_id):
        _execute("UPDATE users SET username = ?, first_name = ? WHERE telegram_id = ?",
                 (username, first_name, int(telegram_id)))
        return False
    _execute("INSERT INTO users (telegram_id, username, first_name, last_alert, created_at, tp_pct, t2_pct, sl_pct) "
             "VALUES (?, ?, ?, '', ?, 3, 6, 3)", (int(telegram_id), username, first_name, time.time()))
    return True


def all_users():
    rows = _execute(f"SELECT {', '.join(COLUMNS)} FROM users ORDER BY created_at", fetch=True)
    return [_row_to_user(r) for r in rows]


def pnl_by_user():
    """{telegram_id: {"realized": float, "wins": n, "losses": n, "open": n}} from the trades table (USD)."""
    out = {}
    for tid, status, pnl in _execute("SELECT telegram_id, status, realized_pnl FROM trades", fetch=True):
        d = out.setdefault(tid, {"realized": 0.0, "wins": 0, "losses": 0, "open": 0})
        if status == "closed":
            d["realized"] += float(pnl or 0)
            d["wins" if float(pnl or 0) > 0 else "losses"] += 1
        elif status == "open":
            d["open"] += 1
            d["realized"] += float(pnl or 0)
    return out


def get_app_setting(name, secret=False):
    rows = _execute("SELECT value FROM app_settings WHERE name = ?", (name,), fetch=True)
    if not rows or rows[0][0] is None:
        return None
    return decrypt(rows[0][0]) if secret else rows[0][0]


def set_app_setting(name, value, secret=False):
    _execute("DELETE FROM app_settings WHERE name = ?", (name,))
    if value is not None:
        _execute("INSERT INTO app_settings (name, value) VALUES (?, ?)", (name, encrypt(value) if secret else value))


_KEY_COLS = {"paper": ("api_key_enc", "secret_enc"), "live": ("live_key_enc", "live_secret_enc")}


def save_keys(telegram_id, api_key, secret, mode="paper"):
    kc, sc = _KEY_COLS[mode]
    extra = ", linked_at = ?, last_alert = ''" if mode == "paper" else ""
    params = [encrypt(api_key), encrypt(secret)] + ([time.time()] if mode == "paper" else []) + [int(telegram_id)]
    _execute(f"UPDATE users SET {kc} = ?, {sc} = ?{extra} WHERE telegram_id = ?", tuple(params))


def delete_keys(telegram_id, mode=None):
    """Delete this user's keys for one mode, or for both when mode is None."""
    for m in ([mode] if mode else ["paper", "live"]):
        kc, sc = _KEY_COLS[m]
        _execute(f"UPDATE users SET {kc} = NULL, {sc} = NULL WHERE telegram_id = ?", (int(telegram_id),))
    if mode in (None, "live"):
        _execute("UPDATE users SET mode = 'paper' WHERE telegram_id = ?", (int(telegram_id),))
    if mode in (None, "paper"):
        _execute("UPDATE users SET linked_at = NULL, last_alert = '' WHERE telegram_id = ?", (int(telegram_id),))


def get_keys(telegram_id, mode=None):
    """(api_key, secret) for this user only. mode=None means the user's current mode."""
    user = get_user(telegram_id)
    if not user:
        return None
    mode = mode or user["mode"]
    kc, sc = _KEY_COLS.get(mode, _KEY_COLS["paper"])
    if not user[kc] or not user[sc]:
        return None
    key, secret = decrypt(user[kc]), decrypt(user[sc])
    if not key or not secret:
        return None
    return key, secret


def has_keys(telegram_id, mode):
    user = get_user(telegram_id)
    kc, sc = _KEY_COLS[mode]
    return bool(user and user[kc] and user[sc])


def linked_user_ids():
    rows = _execute("SELECT telegram_id FROM users WHERE (api_key_enc IS NOT NULL AND secret_enc IS NOT NULL) "
                    "OR (live_key_enc IS NOT NULL AND live_secret_enc IS NOT NULL)", fetch=True)
    return [r[0] for r in rows]


def auto_trade_user_ids():
    rows = _execute("SELECT telegram_id FROM users WHERE auto_trade = 1", fetch=True)
    return [r[0] for r in rows]


SETTABLE = {"mode", "auto_trade", "risk_pct", "trade_usd", "max_open", "notify_on", "buy_dip_pct", "tp_pct",
            "sl_pct", "trade_sar", "max_loss_sar", "full_auto", "full_auto_since", "auto_paused_until", "nickname",
            "blocked_symbols", "trade_pct", "day_stop_pct", "week_stop_pct", "t2_pct", "conf_min", "beginner_on",
            "beast_on", "beast_amount_sar", "plan_amount_sar", "plan_risk", "plan_since",
            "broker", "ibkr_mode", "subscribed", "sub_until", "max_price_usd", "min_price_usd", "trail_pct",
            "auto_whales", "auto_scalp", "risk_cap_pct", "halted", "live_probation", "live_test_sar"}


def signal_sent_recently(telegram_id, key, within):
    rows = _execute("SELECT sent_at FROM signals WHERE telegram_id = ? AND skey = ?", (int(telegram_id), key),
                    fetch=True)
    return bool(rows) and time.time() - rows[0][0] < within


def mark_signal(telegram_id, key):
    _execute("DELETE FROM signals WHERE telegram_id = ? AND skey = ?", (int(telegram_id), key))
    _execute("INSERT INTO signals (telegram_id, skey, sent_at) VALUES (?, ?, ?)", (int(telegram_id), key, time.time()))


def closed_trades(telegram_id, mode=None, since=0.0, limit=500):
    sql = (f"SELECT {', '.join(TRADE_COLS)} FROM trades WHERE telegram_id = ? AND status = 'closed' "
           "AND closed_at >= ?")
    params = [int(telegram_id), float(since)]
    if mode:
        sql += " AND mode = ?"
        params.append(mode)
    sql += " ORDER BY closed_at DESC LIMIT ?"
    params.append(int(limit))
    return [_trade(r) for r in _execute(sql, tuple(params), fetch=True)]


def pending_entries(telegram_id=None):
    sql = f"SELECT {', '.join(TRADE_COLS)} FROM trades WHERE status = 'pending_entry'"
    params = ()
    if telegram_id is not None:
        sql += " AND telegram_id = ?"
        params = (int(telegram_id),)
    return [_trade(r) for r in _execute(sql + " ORDER BY id", params, fetch=True)]


def set_account_number(telegram_id, mode, number):
    col = "paper_account" if mode == "paper" else "live_account"
    _execute(f"UPDATE users SET {col} = ? WHERE telegram_id = ?", (number, int(telegram_id)))


def detach_trades(telegram_id, mode):
    """Stop managing this user's open trades in one mode (keys removed or another account linked).
    Rows are kept, only their status changes."""
    rows = _execute("SELECT id FROM trades WHERE telegram_id = ? AND mode = ? AND status = 'open'",
                    (int(telegram_id), mode), fetch=True)
    _execute("UPDATE trades SET status = 'detached' WHERE telegram_id = ? AND mode = ? AND status = 'open'",
             (int(telegram_id), mode))
    return len(rows)


def set_setting(telegram_id, name, value):
    if name not in SETTABLE:
        raise ValueError(name)
    _execute(f"UPDATE users SET {name} = ? WHERE telegram_id = ?", (value, int(telegram_id)))


# ---------- IBKR OAuth token (AES-256 vault) + subscriptions ----------

import crypto_vault


def save_ibkr_token(telegram_id, token_json):
    """Store the encrypted IBKR OAuth token blob. token_json is a JSON string; never stored plaintext."""
    _execute("UPDATE users SET ibkr_token_enc = ?, ibkr_linked_at = ? WHERE telegram_id = ?",
             (crypto_vault.encrypt(token_json), time.time(), int(telegram_id)))


def get_ibkr_token(telegram_id):
    """Decrypt and return the IBKR token JSON for this user only, or None. Caller must not log it."""
    u = get_user(telegram_id)
    if not u or not u.get("ibkr_token_enc"):
        return None
    return crypto_vault.decrypt(u["ibkr_token_enc"])


def has_ibkr(telegram_id):
    u = get_user(telegram_id)
    return bool(u and u.get("ibkr_token_enc"))


def delete_ibkr_token(telegram_id):
    _execute("UPDATE users SET ibkr_token_enc = NULL, ibkr_linked_at = NULL WHERE telegram_id = ?",
             (int(telegram_id),))


def set_subscription(telegram_id, on, until=None):
    _execute("UPDATE users SET subscribed = ?, sub_until = ? WHERE telegram_id = ?",
             (1 if on else 0, until, int(telegram_id)))


def is_subscribed(telegram_id):
    u = get_user(telegram_id)
    if not u or not u.get("subscribed"):
        return False
    until = u.get("sub_until")
    return until is None or float(until) > time.time()


# ---------- trades (each row belongs to one user) ----------

TRADE_COLS = ("id", "telegram_id", "mode", "symbol", "qty", "entry_price", "stop", "target1", "target2", "t1_hit",
              "status", "source", "entry_order_id", "stop_order_id", "opened_at", "closed_at", "exit_price",
              "realized_pnl", "exit_reason", "reason", "tags")


def _trade(row):
    return dict(zip(TRADE_COLS, row)) if row else None


def create_trade(telegram_id, mode, symbol, qty, stop, target1, target2, source):
    sql = ("INSERT INTO trades (telegram_id, mode, symbol, qty, stop, target1, target2, t1_hit, status, source, "
           "opened_at, realized_pnl) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'pending', ?, ?, 0)")
    params = (int(telegram_id), mode, symbol, float(qty), stop, target1, target2, source, time.time())
    if _backend == "postgres":
        return _execute(sql + " RETURNING id", params, fetch=True)[0][0]
    with _lock:
        cur = _conn.cursor()
        cur.execute(sql, params)
        _conn.commit()
        return cur.lastrowid


def update_trade(trade_id, **fields):
    bad = set(fields) - set(TRADE_COLS[2:])
    if bad:
        raise ValueError(bad)
    sets = ", ".join(f"{k} = ?" for k in fields)
    _execute(f"UPDATE trades SET {sets} WHERE id = ?", tuple(fields.values()) + (int(trade_id),))


def get_trade(trade_id, telegram_id):
    """A trade only if it belongs to this user."""
    rows = _execute(f"SELECT {', '.join(TRADE_COLS)} FROM trades WHERE id = ? AND telegram_id = ?",
                    (int(trade_id), int(telegram_id)), fetch=True)
    return _trade(rows[0]) if rows else None


def open_trades(telegram_id=None, mode=None):
    sql = f"SELECT {', '.join(TRADE_COLS)} FROM trades WHERE status = 'open'"
    params = []
    if telegram_id is not None:
        sql += " AND telegram_id = ?"
        params.append(int(telegram_id))
    if mode:
        sql += " AND mode = ?"
        params.append(mode)
    return [_trade(r) for r in _execute(sql + " ORDER BY id", tuple(params), fetch=True)]


def set_last_alert(telegram_id, value):
    _execute("UPDATE users SET last_alert = ? WHERE telegram_id = ?", (value, int(telegram_id)))
