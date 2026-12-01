"""Bot-side client for the IBKR gateway *fleet manager*.

The fleet manager runs on the SAME VPS as the bot (reachable on localhost) and
provisions ONE IBKR Client Portal Gateway container per user — each user gets their
own gateway, their own login URL, and their own account. The bot asks the manager to
provision / tear down a user's gateway and gets back:

    { "url": "https://<token>.gw.<domain>", "secret": "<per-user secret>" }

The bot NEVER sees or stores any IBKR password or 2FA — the user signs in themselves
at that URL on IBKR's own page. We only keep the URL + per-user secret, encrypted.

If GW_MANAGER_URL is not set, the fleet is disabled and the bot falls back to the
manual "paste your gateway URL" flow (unchanged).
"""
import os

import requests

MANAGER_URL = (os.environ.get("GW_MANAGER_URL") or "").rstrip("/")
MANAGER_KEY = os.environ.get("GW_MANAGER_KEY") or ""   # shared secret: bot <-> manager
TIMEOUT = 25


def enabled():
    return bool(MANAGER_URL)


def _hdr():
    return {"X-Manager-Key": MANAGER_KEY} if MANAGER_KEY else {}


def provision(telegram_id):
    """Ensure a gateway exists for this user. Returns {ok, url, secret, err}.

    Idempotent: calling again for the same user returns the same gateway.
    """
    if not MANAGER_URL:
        return {"ok": False, "err": "fleet_disabled"}
    try:
        r = requests.post(f"{MANAGER_URL}/provision", json={"uid": str(telegram_id)},
                          headers=_hdr(), timeout=TIMEOUT)
        r.raise_for_status()
        d = r.json() or {}
        if not d.get("url"):
            return {"ok": False, "err": "no_url"}
        return {"ok": True, "url": d["url"], "secret": d.get("secret", "")}
    except Exception as e:
        return {"ok": False, "err": type(e).__name__}


def deprovision(telegram_id):
    """Stop and remove the user's gateway (on unlink). Best effort."""
    if not MANAGER_URL:
        return {"ok": False, "err": "fleet_disabled"}
    try:
        r = requests.post(f"{MANAGER_URL}/deprovision", json={"uid": str(telegram_id)},
                          headers=_hdr(), timeout=TIMEOUT)
        return {"ok": r.status_code == 200}
    except Exception as e:
        return {"ok": False, "err": type(e).__name__}


def status(telegram_id):
    """Ask the manager whether the user's container is up. Returns {ok, running, err}."""
    if not MANAGER_URL:
        return {"ok": False, "err": "fleet_disabled"}
    try:
        r = requests.get(f"{MANAGER_URL}/status", params={"uid": str(telegram_id)},
                         headers=_hdr(), timeout=TIMEOUT)
        r.raise_for_status()
        return {"ok": True, **(r.json() or {})}
    except Exception as e:
        return {"ok": False, "err": type(e).__name__}
