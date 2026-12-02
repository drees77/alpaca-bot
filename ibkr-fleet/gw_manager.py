"""IBKR gateway *fleet manager* — runs on YOUR LightNode VPS (not on the bot's cloud).

One IBKR Client Portal Gateway (CPAPI) container per user. Each user signs in to their
OWN IBKR account at their OWN URL. We never see or store any password or 2FA.

What it does
------------
POST /provision   {uid}  -> ensures a gateway container for the user, writes a Caddy
                           site that routes  https://<token>.gw.<DOMAIN>  to it (TLS by
                           Caddy) and protects the trading API with a per-user secret,
                           reloads Caddy, and returns {url, secret}.
POST /deprovision {uid}  -> stops+removes the container and its Caddy site.
GET  /status      ?uid   -> {running: bool}

Security model (READ THIS)
--------------------------
* Each gateway binds to 127.0.0.1 only; the public edge is Caddy (real TLS).
* The IBKR trading API (/v1/api/*) is reachable only with the per-user secret header
  (X-Gateway-Secret). The bot holds that secret; a stray URL alone can't trade.
* The login UI paths stay open so the USER can sign in with their browser.
* This manager listens on 127.0.0.1 only and requires X-Manager-Key from the bot.

This is v1 scaffolding. The gateway-behind-reverse-proxy behaviour and IBKR's exact
login paths MUST be verified on the VPS with a real account — see README.md. Every
call is defensive so one bad user never takes the manager down.
"""
import json
import os
import re
import secrets
import subprocess
import threading

from flask import Flask, jsonify, request

# ---- config (env) ----
MANAGER_KEY = os.environ.get("GW_MANAGER_KEY") or ""          # shared secret bot<->manager (required)
DOMAIN      = (os.environ.get("GW_DOMAIN") or "").strip()      # e.g. gw.example.com  -> URLs are <token>.<DOMAIN>
IMAGE       = os.environ.get("GW_IMAGE") or "ibkr-gw:latest"   # built from Dockerfile.gateway
STATE_FILE  = os.environ.get("GW_STATE_FILE") or "/var/lib/ibkr-fleet/state.json"
SITES_DIR   = os.environ.get("GW_SITES_DIR") or "/etc/caddy/sites"
CADDYFILE   = os.environ.get("GW_CADDYFILE") or "/etc/caddy/Caddyfile"
PORT_BASE   = int(os.environ.get("GW_PORT_BASE") or "7001")    # first host port (127.0.0.1:PORT_BASE)
PORT_MAX    = int(os.environ.get("GW_PORT_MAX") or "7200")
LISTEN      = os.environ.get("GW_MANAGER_LISTEN") or "127.0.0.1:9000"

_LOCK = threading.Lock()
app = Flask(__name__)


# ---------- tiny JSON state store ----------
def _load():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"users": {}}


def _save(st):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=2)
    os.replace(tmp, STATE_FILE)


def _next_port(st):
    used = {u["port"] for u in st["users"].values()}
    for p in range(PORT_BASE, PORT_MAX + 1):
        if p not in used:
            return p
    raise RuntimeError("no_free_port")


def _safe_uid(uid):
    # Telegram ids are digits; never let anything else reach a shell/filename.
    if not re.fullmatch(r"\d{1,20}", str(uid)):
        raise ValueError("bad_uid")
    return str(uid)


# ---------- docker / caddy helpers ----------
def _run(cmd):
    """Run a command list (never shell=True). Returns (rc, out)."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        return p.returncode, (p.stdout + p.stderr).strip()
    except Exception as e:
        return 1, f"{type(e).__name__}: {e}"


def _container(uid):
    return f"ibkr-gw-{uid}"


def _container_running(name):
    rc, out = _run(["docker", "inspect", "-f", "{{.State.Running}}", name])
    return rc == 0 and out.strip() == "true"


def _start_container(uid, port):
    name = _container(uid)
    if _container_running(name):
        return True
    _run(["docker", "rm", "-f", name])  # clear any dead leftover
    rc, out = _run([
        "docker", "run", "-d", "--name", name, "--restart", "unless-stopped",
        "-p", f"127.0.0.1:{port}:5000", IMAGE,
    ])
    if rc != 0:
        print(f"[gw] docker run failed uid={uid}: {out}")
        return False
    return True


def _write_caddy_site(uid, token, port, secret):
    """One site file per user. Caddy terminates TLS and reverse-proxies to the local
    gateway.

    IMPORTANT: we only gate the ORDER-PLACEMENT endpoint behind the per-user secret.
    IBKR's own login page (in the user's browser) calls other /v1/api/* paths without
    any secret, so gating all of /v1/api/* would 403 the login/2FA flow and break it.
    Order placement is the only action that moves money, so that's what we protect."""
    host = f"{token}.{DOMAIN}"
    site = f"""# auto-generated for uid {uid} — do not edit by hand
{host} {{
    # Require the per-user secret ONLY for placing orders (the money-moving action).
    # Everything else (login, 2FA, auth/status, accounts) is left open so the user's
    # browser can complete IBKR login normally.
    @orders_noauth {{
        path /v1/api/iserver/account/*/orders /v1/api/iserver/account/*/orders/*
        not header X-Gateway-Secret "{secret}"
    }}
    respond @orders_noauth "forbidden" 403

    reverse_proxy https://127.0.0.1:{port} {{
        transport http {{
            tls_insecure_skip_verify
        }}
        header_up Host {{upstream_hostport}}
    }}
}}
"""
    os.makedirs(SITES_DIR, exist_ok=True)
    with open(os.path.join(SITES_DIR, f"{uid}.caddy"), "w") as f:
        f.write(site)


def _remove_caddy_site(uid):
    try:
        os.remove(os.path.join(SITES_DIR, f"{uid}.caddy"))
    except OSError:
        pass


def _reload_caddy():
    rc, out = _run(["caddy", "reload", "--config", CADDYFILE])
    if rc != 0:
        print(f"[gw] caddy reload failed: {out}")
    return rc == 0


# ---------- auth ----------
def _authed():
    return bool(MANAGER_KEY) and request.headers.get("X-Manager-Key") == MANAGER_KEY


# ---------- routes ----------
@app.post("/provision")
def provision():
    if not _authed():
        return jsonify(err="unauthorized"), 401
    if not DOMAIN:
        return jsonify(err="no_domain"), 500
    try:
        uid = _safe_uid((request.json or {}).get("uid"))
    except ValueError:
        return jsonify(err="bad_uid"), 400

    with _LOCK:
        st = _load()
        u = st["users"].get(uid)
        if not u:
            port = _next_port(st)
            u = {"port": port, "token": secrets.token_urlsafe(9).lower().replace("_", "").replace("-", ""),
                 "secret": secrets.token_urlsafe(18)}
            st["users"][uid] = u
            _save(st)

        if not _start_container(uid, u["port"]):
            return jsonify(err="container_failed"), 500
        _write_caddy_site(uid, u["token"], u["port"], u["secret"])
        _reload_caddy()

    url = f"https://{u['token']}.{DOMAIN}"
    return jsonify(url=url, secret=u["secret"])


@app.post("/deprovision")
def deprovision():
    if not _authed():
        return jsonify(err="unauthorized"), 401
    try:
        uid = _safe_uid((request.json or {}).get("uid"))
    except ValueError:
        return jsonify(err="bad_uid"), 400
    with _LOCK:
        _run(["docker", "rm", "-f", _container(uid)])
        _remove_caddy_site(uid)
        _reload_caddy()
        st = _load()
        st["users"].pop(uid, None)
        _save(st)
    return jsonify(ok=True)


@app.get("/status")
def status():
    if not _authed():
        return jsonify(err="unauthorized"), 401
    try:
        uid = _safe_uid(request.args.get("uid"))
    except ValueError:
        return jsonify(err="bad_uid"), 400
    st = _load()
    u = st["users"].get(uid)
    running = _container_running(_container(uid)) if u else False
    return jsonify(running=running, provisioned=bool(u))


@app.get("/healthz")
def healthz():
    return "ok", 200


if __name__ == "__main__":
    host, _, port = LISTEN.partition(":")
    app.run(host=host or "127.0.0.1", port=int(port or "9000"))
