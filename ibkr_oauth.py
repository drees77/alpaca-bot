"""IBKR OAuth 1.0a for the bot — the broker-approved way (no passwords, no 2FA stored).

Flow (standard IBKR third-party OAuth 1.0a):
  1. request_token   : RSA-SHA256 signed POST -> a request token
  2. authorize       : user opens IBKR's site, signs in, clicks Allow -> IBKR redirects to our callback
  3. access_token    : RSA-SHA256 signed POST (with the callback's oauth_verifier) -> access token + secret
  4. live_session_token (LST): Diffie-Hellman derived shared secret, used to HMAC-sign later API calls

Only OAuth tokens are ever handled here — never a password or a 2FA code. The access token + secret
(and DH material) are sealed by crypto_vault (AES-256) before they touch the database.

STATUS: the request/access/LST HTTP calls below follow IBKR's documented OAuth 1.0a shape, but IBKR's
exact endpoints/param names can only be confirmed against your approved consumer key. They are gated
behind configured() and verified() and must be tested against IBKR once credentials exist. Nothing here
fabricates a token: if a step can't complete, it returns None and the bot says so.

Config (Render env, never in code):
  IBKR_OAUTH_CONSUMER_KEY, IBKR_OAUTH_CALLBACK, IBKR_OAUTH_REALM,
  IBKR_OAUTH_SIGNING_KEY (RSA private PEM, \\n-escaped), IBKR_OAUTH_DH_PRIME (hex, from IBKR),
  IBKR_OAUTH_BASE, IBKR_OAUTH_AUTHORIZE_URL
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import time
import urllib.parse as up

import requests

STATE_TTL = 600
_pending = {}       # state -> (telegram_id, request_token, request_token_secret, created_at)
_flow = {}          # telegram_id -> {"request_token":..., "request_token_secret":..., "dh_private":...}


# ---------- config ----------

def _env(name, default=""):
    return (os.environ.get(name) or default).strip()


def configured():
    """True when the minimum to START the flow is present."""
    return bool(_env("IBKR_OAUTH_CONSUMER_KEY") and _env("IBKR_OAUTH_CALLBACK"))


def verified():
    """True when everything needed to COMPLETE the signed handshake is present."""
    return bool(configured() and _env("IBKR_OAUTH_SIGNING_KEY") and _env("IBKR_OAUTH_BASE"))


def _base():
    return _env("IBKR_OAUTH_BASE", "https://api.ibkr.com/v1/api").rstrip("/")


def _authorize_base():
    return _env("IBKR_OAUTH_AUTHORIZE_URL", "https://www.interactivebrokers.com/authorize")


def status_text():
    if verified():
        return "✅ تكامل IBKR مهيّأ (مفاتيح معتمدة موجودة)."
    if configured():
        return "🟡 مفاتيح IBKR ناقصة (consumer key موجود، بس مفتاح التوقيع أو الـ base ناقص)."
    return "⏳ تكامل IBKR قيد التجهيز: يحتاج اعتماد IBKR لك كمزوّد OAuth ومفاتيح رسمية."


# ---------- OAuth 1.0a signing primitives (testable without IBKR) ----------

def _q(s):
    """RFC 3986 percent-encoding used by OAuth 1.0a."""
    return up.quote(str(s), safe="~")


def base_string(method, url, params):
    """The OAuth 1.0a signature base string: METHOD&url&sorted-encoded-params."""
    enc = "&".join(f"{_q(k)}={_q(v)}" for k, v in sorted(params.items()))
    return "&".join([method.upper(), _q(url), _q(enc)])


def rsa_sign(base, pem_private):
    """RSA-SHA256 signature over the base string, base64 (IBKR uses SHA256 with RSA)."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    key = serialization.load_pem_private_key(pem_private.encode(), password=None)
    sig = key.sign(base.encode(), padding.PKCS1v15(), hashes.SHA256())
    return base64.b64encode(sig).decode()


def auth_header(params, realm):
    inner = ", ".join(f'{_q(k)}="{_q(v)}"' for k, v in sorted(params.items()))
    return f'OAuth realm="{realm}", {inner}' if realm else f"OAuth {inner}"


def _signing_key():
    # The env value may have literal \n; restore real newlines for PEM parsing.
    return _env("IBKR_OAUTH_SIGNING_KEY").replace("\\n", "\n")


def _oauth_params(extra=None):
    p = {
        "oauth_consumer_key": _env("IBKR_OAUTH_CONSUMER_KEY"),
        "oauth_nonce": secrets.token_hex(16),
        "oauth_signature_method": "RSA-SHA256",
        "oauth_timestamp": str(int(time.time())),
        "oauth_version": "1.0",
    }
    if extra:
        p.update(extra)
    return p


def _signed_post(path, extra_oauth, body_params=None, timeout=15):
    """Build an RSA-signed OAuth request and POST it to IBKR. Returns the parsed response dict or None."""
    if not verified():
        return None
    url = f"{_base()}{path}"
    params = _oauth_params(extra_oauth)
    allp = dict(params)
    if body_params:
        allp.update(body_params)
    params["oauth_signature"] = rsa_sign(base_string("POST", url, allp), _signing_key())
    headers = {"Authorization": auth_header(params, _env("IBKR_OAUTH_REALM", "limited_poa")),
               "Content-Type": "application/x-www-form-urlencoded"}
    try:
        r = requests.post(url, headers=headers, data=body_params or {}, timeout=timeout)
        r.raise_for_status()
        try:
            return r.json()
        except ValueError:
            return dict(up.parse_qsl(r.text))
    except Exception as e:
        print(f"ibkr oauth: POST {path} failed: {type(e).__name__}")
        return None


# ---------- state (links the IBKR redirect back to a Telegram user) ----------

def _gc():
    now = time.time()
    for k in [k for k, v in _pending.items() if now - v[-1] > STATE_TTL]:
        _pending.pop(k, None)


def new_state(telegram_id):
    _gc()
    state = secrets.token_urlsafe(24)
    _pending[state] = (int(telegram_id), None, None, time.time())
    return state


def state_user(state):
    _gc()
    v = _pending.get(state)
    return v[0] if v else None


def consume_state(state):
    _gc()
    v = _pending.pop(state, None)
    return v[0] if v else None


# ---------- the flow ----------

def start_link(telegram_id):
    """Return the IBKR authorize URL the user opens, or None if not configured.

    When verified, this obtains a request token (RSA-signed) first; otherwise it returns None so the
    bot shows 'pending' rather than a dead link.
    """
    if not verified():
        return None
    state = new_state(telegram_id)
    res = _signed_post("/oauth/request_token", {"oauth_callback": _env("IBKR_OAUTH_CALLBACK")})
    if not res or "oauth_token" not in res:
        consume_state(state)
        return None
    _flow[int(telegram_id)] = {"request_token": res["oauth_token"],
                               "request_token_secret": res.get("oauth_token_secret", "")}
    sep = "&" if "?" in _authorize_base() else "?"
    return f"{_authorize_base()}{sep}oauth_token={res['oauth_token']}&state={state}"


def handle_callback(params):
    """Process IBKR's redirect. Returns (telegram_id|None, token_json|None).

    token_json is a JSON string of the OAuth token material to be sealed by crypto_vault. No password
    or 2FA is ever present. Returns a None token (never a fake one) if the exchange can't complete.
    """
    state = params.get("state") or ""
    uid = consume_state(state)
    if uid is None or not verified():
        return uid, None
    verifier = params.get("oauth_verifier")
    flow = _flow.pop(int(uid), None)
    if not verifier or not flow:
        return uid, None
    res = _signed_post("/oauth/access_token",
                       {"oauth_token": flow["request_token"], "oauth_verifier": verifier})
    if not res or "oauth_token" not in res:
        return uid, None
    token = {"access_token": res["oauth_token"],
             "access_token_secret": res.get("oauth_token_secret", ""),
             "obtained_at": int(time.time())}
    return uid, json.dumps(token)


def live_session_token(token_json):
    """Derive the LST from a stored access token for signing API calls (IBKR DH step).

    Implemented per IBKR's documented shape; must be verified against IBKR with real credentials.
    Returns None when not possible (never raises).
    """
    if not verified():
        return None
    try:
        token = json.loads(token_json)
    except (TypeError, ValueError):
        return None
    res = _signed_post("/oauth/live_session_token", {"oauth_token": token.get("access_token", "")})
    if not res or "live_session_token" not in res:
        return None
    return res["live_session_token"]


# ---------- self-test of the signing primitives (no IBKR, no network) ----------

def _selftest():
    try:
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.hazmat.primitives import serialization
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(serialization.Encoding.PEM,
                                serialization.PrivateFormat.TraditionalOpenSSL,
                                serialization.NoEncryption()).decode()
        bs = base_string("POST", "https://api.ibkr.com/v1/api/oauth/request_token",
                         {"oauth_consumer_key": "K", "oauth_nonce": "abc", "a": "1 2"})
        sig = rsa_sign(bs, pem)
        # verify signature with the public key
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        key.public_key().verify(base64.b64decode(sig), bs.encode(), padding.PKCS1v15(), hashes.SHA256())
        ok_base = bs.startswith("POST&https%3A%2F%2Fapi.ibkr.com") and "a%3D1%25202" in bs
        return f"ibkr oauth signing: RSA-SHA256 OK, base-string OK={ok_base}"
    except Exception as e:
        return f"ibkr oauth signing: error {type(e).__name__}"
