"""Where the bot gets stock news (final order, per the owner):

  1. Finnhub (primary)        - company news; needs FINNHUB_KEY (Render) or a key saved from /admin
  2. Google News RSS (backup) - https://news.google.com/rss/search?q=<SYMBOL>+stock
  3. Neither works            - [] -> the bot says «ما لقيت خبر اليوم» and carries on

Never raises and never invents a headline: every item comes from one of the two sources.
Results are cached for 10 minutes per symbol so the free Finnhub limit is not hit.
"""
import os
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import requests

FINNHUB_URL = "https://finnhub.io/api/v1"
GOOGLE_URL = "https://news.google.com/rss/search"
KEY_SETTING = "finnhub_api_key"
CACHE_TTL = 600
TIMEOUT = 8

_cache = {}
_lock = threading.Lock()


def finnhub_key():
    env = (os.environ.get("FINNHUB_KEY") or os.environ.get("FINNHUB_API_KEY") or "").strip()
    if env:
        return env
    try:
        import storage
        return (storage.get_app_setting(KEY_SETTING, secret=True) or "").strip()
    except Exception:
        return ""


def _finnhub(symbol, hours, limit):
    key = finnhub_key()
    if not key:
        return None
    now = datetime.now(timezone.utc)
    params = {"from": (now - timedelta(hours=max(hours, 24))).strftime("%Y-%m-%d"),
              "to": now.strftime("%Y-%m-%d"), "token": key}
    if symbol:
        params["symbol"] = symbol
        url = f"{FINNHUB_URL}/company-news"
    else:
        params = {"category": "general", "token": key}
        url = f"{FINNHUB_URL}/news"
    r = requests.get(url, params=params, timeout=TIMEOUT)
    r.raise_for_status()
    cutoff = (now - timedelta(hours=hours)).timestamp()
    out = []
    for n in r.json() or []:
        ts = float(n.get("datetime") or 0)
        if ts < cutoff or not n.get("headline"):
            continue
        out.append({"id": f"fh{n.get('id', '')}", "headline": n["headline"], "summary": (n.get("summary") or "")[:400],
                    "created_at": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M"),
                    "source": f"Finnhub/{n.get('source', '')}", "url": n.get("url", ""), "ts": ts})
    out.sort(key=lambda x: -x["ts"])
    return out[:limit]


def _google(symbol, hours, limit):
    q = f"{symbol} stock" if symbol else "stock market"
    r = requests.get(GOOGLE_URL, params={"q": q, "hl": "en-US", "gl": "US", "ceid": "US:en"}, timeout=TIMEOUT,
                     headers={"User-Agent": "Mozilla/5.0 (news reader)"})
    r.raise_for_status()
    root = ET.fromstring(r.content)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    out = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        if not title:
            continue
        try:
            when = parsedate_to_datetime(item.findtext("pubDate") or "")
        except (TypeError, ValueError):
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if when < cutoff:
            continue
        src = item.find("source")
        source_name = (src.text or "").strip() if src is not None else ""
        if source_name and title.endswith(f" - {source_name}"):
            title = title[: -len(source_name) - 3]
        out.append({"id": f"gn{(item.findtext('guid') or item.findtext('link') or title)[-60:]}", "headline": title,
                    "summary": "", "created_at": when.strftime("%Y-%m-%d %H:%M"),
                    "source": f"Google News/{source_name}", "url": item.findtext("link") or "", "ts": when.timestamp()})
    out.sort(key=lambda x: -x["ts"])
    return out[:limit]


def get_news(symbol=None, hours=24, limit=10):
    """Finnhub -> Google News RSS -> []. Never raises."""
    key = (symbol or "", hours, limit)
    with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < CACHE_TTL:
            return list(hit[1])
    items = []
    for name, fn in (("finnhub", _finnhub), ("google", _google)):
        try:
            res = fn(symbol, hours, limit)
        except Exception as e:
            print(f"news: {name} failed for {symbol or 'market'}: {type(e).__name__}")
            continue
        if res:
            items = res
            break
    with _lock:
        _cache[key] = (time.time(), items)
    return list(items)


def check_finnhub_key(key):
    """True if Finnhub accepts the key."""
    try:
        r = requests.get(f"{FINNHUB_URL}/quote", params={"symbol": "AAPL", "token": key}, timeout=TIMEOUT)
        return r.status_code == 200 and "c" in (r.json() or {})
    except Exception:
        return False


def clear_cache():
    with _lock:
        _cache.clear()
