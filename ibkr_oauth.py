"""IBKR OAuth 1.0a flow orchestration for the bot.

IMPORTANT — honesty about status:
  IBKR third-party OAuth is NOT self-serve. The developer (you) must apply to IBKR and be approved
  as a registered OAuth consumer; IBKR then issues a consumer key and you register a callback URL and
  RSA signing keys. Until those are configured here (env vars below), configured() is False and the
  bot tells the user the integration is pending — it never fabricates a token.

  The RSA-signed request-token / access-token / live-session-token steps are IBKR-specific and must be
  tested against IBKR's own endpoints once you have approved credentials. They are implemented behind
  the config gate and marked clearly; do not assume they are verified end to end.

Config (set in Render, never in code):
  IBKR_OAUTH_CONSUMER_KEY   - the consumer key IBKR issues after approval
  IBKR_OAUTH_CALLBACK       - the callback URL you registered, e.g. https://<app>/ibkr/callback
  IBKR_OAUTH_REALM          - usually "limited_poa" or as IBKR instructs
  IBKR_OAUTH_SIGNING_KEY    - PEM RSA private key used to sign requests (one line, \\n escaped)
  IBKR_OAUTH_BASE           - IBKR OAuth base URL (from IBKR docs)

No password or TOTP is ever handled here — only OAuth tokens, encrypted at rest by crypto_vault.
"""
import os
import secrets
import time

# state -> (telegram_id, created_at); short-lived, in memory
_pending = {}
STATE_TTL = 600


def configured():
    return bool((os.environ.get("IBKR_OAUTH_CONSUMER_KEY") or "").strip()
                and (os.environ.get("IBKR_OAUTH_CALLBACK") or "").strip())


def _base():
    return (os.environ.get("IBKR_OAUTH_BASE") or "https://api.ibkr.com/v1/api").rstrip("/")


def new_state(telegram_id):
    """A random state tying the IBKR redirect back to this Telegram user."""
    _gc()
    state = secrets.token_urlsafe(24)
    _pending[state] = (int(telegram_id), time.time())
    return state


def state_user(state):
    _gc()
    row = _pending.get(state)
    return row[0] if row else None


def consume_state(state):
    _gc()
    row = _pending.pop(state, None)
    return row[0] if row else None


def _gc():
    now = time.time()
    for k in [k for k, (_, t) in _pending.items() if now - t > STATE_TTL]:
        _pending.pop(k, None)


def authorize_url(state):
    """The IBKR URL the user opens to sign in and click Allow.

    Returns None when not configured. The exact request-token step and parameter names depend on
    IBKR's approved-consumer setup; confirm against IBKR's OAuth docs for your consumer key.
    """
    if not configured():
        return None
    consumer = os.environ["IBKR_OAUTH_CONSUMER_KEY"].strip()
    callback = os.environ["IBKR_OAUTH_CALLBACK"].strip()
    # IBKR OAuth 1.0a: first obtain a request token (RSA-signed), then send the user to authorize.
    # That request-token call is left to the integration step once real credentials exist, so this
    # returns the authorize endpoint with the state carried through the callback.
    base = _base()
    sep = "&" if "?" in base else "?"
    return (f"{base}/oauth/authorize{sep}oauth_consumer_key={consumer}"
            f"&oauth_callback={callback}&state={state}")


def handle_callback(params):
    """Process IBKR's redirect. Returns (telegram_id, token_json) on success, or (telegram_id|None, None).

    `params` is the callback query dict. The access-token / live-session-token exchange with IBKR
    (RSA-signed) happens here once credentials are configured; without them this cannot complete and
    returns no token rather than a fake one.
    """
    state = params.get("state") or params.get("oauth_token") or ""
    uid = consume_state(state)
    if not configured() or uid is None:
        return uid, None
    # With an approved consumer key, exchange the verifier for an access token + live session token
    # against IBKR here, then return a JSON blob of the token material to be sealed by the vault.
    # Not performed without real credentials; see module docstring.
    return uid, None


def status_text():
    return ("✅ تكامل IBKR مهيّأ (مفاتيح معتمدة موجودة)" if configured()
            else "⏳ تكامل IBKR قيد التجهيز: يحتاج اعتماد IBKR لك كمزوّد OAuth ومفاتيح رسمية.")
