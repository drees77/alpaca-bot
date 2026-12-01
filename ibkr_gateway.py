"""Talk to a user's own IBKR Client Portal Gateway (CPAPI) — the official way for individual accounts.

Each user runs IBKR's official Client Portal Gateway on their own host (one-click Deploy to Render),
and signs in themselves at IBKR's hosted login page. The bot never sees their password or 2FA — it only
calls the already-authenticated Gateway's REST API at the user's own URL.

We store per user (encrypted via crypto_vault): {"gateway_url": "...", "secret": "..."}.
  - gateway_url : the user's Gateway base, e.g. https://my-ibkr.onrender.com
  - secret      : an optional shared secret the user sets, sent as a header so a stray URL can't trade

Nothing here raises; every call returns a dict with ok/err so the bot stays up.
"""
import json

import requests

TIMEOUT = 12


def _conf(token_json):
    try:
        d = json.loads(token_json) if token_json else {}
    except (TypeError, ValueError):
        return None
    url = (d.get("gateway_url") or "").rstrip("/")
    return {"url": url, "secret": d.get("secret") or ""} if url else None


def _headers(conf):
    h = {"User-Agent": "Dr7-Bot"}
    if conf.get("secret"):
        h["X-Gateway-Secret"] = conf["secret"]
    return h


def _api(conf, path):
    return f"{conf['url']}/v1/api{path}"


def pack(gateway_url, secret=""):
    """Build the JSON blob to seal in the vault."""
    return json.dumps({"gateway_url": (gateway_url or "").rstrip("/"), "secret": secret or ""})


def auth_status(token_json):
    """Is the user's Gateway reachable and their IBKR session authenticated?

    Returns {ok, authenticated, connected, competing, err}. IBKR's endpoint is
    POST /v1/api/iserver/auth/status.
    """
    conf = _conf(token_json)
    if not conf:
        return {"ok": False, "err": "no_gateway"}
    try:
        r = requests.post(_api(conf, "/iserver/auth/status"), headers=_headers(conf), timeout=TIMEOUT, verify=False)
        r.raise_for_status()
        d = r.json() if r.content else {}
        return {"ok": True, "authenticated": bool(d.get("authenticated")),
                "connected": bool(d.get("connected")), "competing": bool(d.get("competing"))}
    except Exception as e:
        return {"ok": False, "err": type(e).__name__}


def tickle(token_json):
    """Keep the session alive (GET /v1/api/tickle). Best effort."""
    conf = _conf(token_json)
    if not conf:
        return {"ok": False, "err": "no_gateway"}
    try:
        r = requests.get(_api(conf, "/tickle"), headers=_headers(conf), timeout=TIMEOUT, verify=False)
        return {"ok": r.status_code == 200}
    except Exception as e:
        return {"ok": False, "err": type(e).__name__}


def accounts(token_json):
    conf = _conf(token_json)
    if not conf:
        return {"ok": False, "err": "no_gateway"}
    try:
        r = requests.get(_api(conf, "/iserver/accounts"), headers=_headers(conf), timeout=TIMEOUT, verify=False)
        r.raise_for_status()
        return {"ok": True, "accounts": (r.json() or {}).get("accounts", [])}
    except Exception as e:
        return {"ok": False, "err": type(e).__name__}


def search_contract(token_json, symbol):
    """Resolve a symbol to an IBKR conid (needed before placing an order)."""
    conf = _conf(token_json)
    if not conf:
        return {"ok": False, "err": "no_gateway"}
    try:
        r = requests.get(_api(conf, "/iserver/secdef/search"), headers=_headers(conf),
                         params={"symbol": symbol}, timeout=TIMEOUT, verify=False)
        r.raise_for_status()
        rows = r.json() or []
        return {"ok": True, "conid": rows[0].get("conid") if rows else None, "rows": rows[:3]}
    except Exception as e:
        return {"ok": False, "err": type(e).__name__}


def place_order(token_json, account_id, conid, side, qty, order_type="MKT", limit_price=None):
    """Place an order on the user's own authenticated Gateway. Returns {ok, reply, err}.

    IBKR endpoint: POST /v1/api/iserver/account/{accountId}/orders. Must be tested against a real
    authenticated Gateway; built defensively so a failure never crashes the bot.
    """
    conf = _conf(token_json)
    if not conf:
        return {"ok": False, "err": "no_gateway"}
    order = {"conid": int(conid), "orderType": order_type, "side": side.upper(),
             "quantity": float(qty), "tif": "DAY"}
    if limit_price is not None:
        order["price"] = float(limit_price)
        order["orderType"] = "LMT"
    try:
        r = requests.post(_api(conf, f"/iserver/account/{account_id}/orders"), headers=_headers(conf),
                          json={"orders": [order]}, timeout=TIMEOUT, verify=False)
        r.raise_for_status()
        return {"ok": True, "reply": r.json()}
    except Exception as e:
        return {"ok": False, "err": type(e).__name__}
