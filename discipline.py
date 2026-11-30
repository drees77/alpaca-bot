"""Trading discipline for سليمان, built into the bot:

- trader memory: each trade is tagged (source, setup, RSI zone); a tag the user keeps losing on is flagged
- discipline gate: 5 checks before any entry; one «no» blocks the trade with the reason
- circuit breaker: 2 losses in a row today -> no more trades today; weekly loss over the user's limit -> week off
- position sizing in whole riyals, a trade plan (why / target / stop) required before entering
- weekly review (Friday): mistakes and the best trade, saved as lessons
- backtest: the strategy rules re-played on years of Alpaca daily data
- news mood: positive/negative words in Alpaca headlines (not Twitter)
"""
import json
import time
from datetime import datetime, timedelta, timezone

import storage

SAR = 3.75

# ---------- trader memory ----------

def tags_for(ind, source, verdict_value=None):
    tags = [f"src:{(source or 'manual').split('-')[-1]}"]
    if ind:
        r = ind.get("rsi14") or 50
        tags.append("rsi:hot" if r >= 65 else "rsi:cold" if r <= 40 else "rsi:mid")
        if ind.get("ret_5d_pct", 0) >= 3:
            tags.append("setup:momentum")
        if verdict_value == "green":
            tags.append("setup:dip")
    return tags


TAG_TEXT = {"rsi:hot": "الأسهم اللي حرارتها عالية (طالعة كثير)", "rsi:cold": "الأسهم الضعيفة اللي نازلة",
            "setup:momentum": "مطاردة الأسهم الطايرة", "setup:dip": "شراء النزول", "src:beast": "صفقات الوحش",
            "src:manual": "الصفقات اليدوية", "src:auto": "الصفقات التلقائية", "src:autopick": "«ادخل لي فيه»"}


def tag_stats(uid, mode=None, days=90):
    stats = {}
    for t in storage.closed_trades(uid, mode, since=time.time() - days * 86400):
        for tag in (t.get("tags") or "").split(","):
            if not tag:
                continue
            d = stats.setdefault(tag, {"n": 0, "wins": 0, "pnl": 0.0})
            d["n"] += 1
            d["pnl"] += float(t["realized_pnl"] or 0)
            d["wins"] += 1 if float(t["realized_pnl"] or 0) > 0 else 0
    return stats


def memory_warning(uid, tags, mode=None):
    """A tag with 3+ trades, under 40% wins and a net loss -> the warning text."""
    stats = tag_stats(uid, mode)
    for tag in tags:
        d = stats.get(tag)
        if d and d["n"] >= 3 and d["wins"] / d["n"] < 0.4 and d["pnl"] < 0:
            return (f"انت دايم تخسر في {TAG_TEXT.get(tag, tag)} "
                    f"({d['n'] - d['wins']} خسارة من {d['n']})")
    return None


# ---------- circuit breaker ----------

def _day_start():
    now = time.time()
    return now - now % 86400


def losses_in_a_row_today(uid, mode):
    today = sorted(storage.closed_trades(uid, mode, since=_day_start()), key=lambda t: t["closed_at"] or 0)
    n = 0
    for t in reversed(today):
        if float(t["realized_pnl"] or 0) < 0:
            n += 1
        else:
            break
    return n


def circuit_breaker(uid, mode, equity):
    """Reason text if trading must stop now, else None."""
    if losses_in_a_row_today(uid, mode) >= 2:
        return "خسرت مرتين ورا بعض اليوم، وقفنا التداول لين بكرة"
    u = storage.get_user(uid) or {}
    week = storage.closed_trades(uid, mode, since=time.time() - 7 * 86400)
    week_pnl = sum(float(t["realized_pnl"] or 0) for t in week)
    limit = float(u.get("week_stop_pct") or 10)
    if equity and week_pnl < 0 and -week_pnl >= equity * limit / 100:
        return f"خسارة الأسبوع وصلت {limit:g}% من رصيدك، وقفنا التداول باقي الأسبوع"
    return None


# ---------- discipline gate ----------

def gate(uid, mode, plan, equity, positions, ind=None, verdict_value=None, source="manual", reason=""):
    """Five checks. Returns (ok, [(question, passed, why), ...])."""
    u = storage.get_user(uid) or {}
    checks = []
    has_plan = bool(plan and plan.get("entry") and plan.get("stop") and plan.get("target1") and reason)
    checks.append(("فيه خطة كاملة (ليه داخل، هدف، وقف)؟", has_plan,
                   "" if has_plan else "الصفقة ناقصها خطة (سبب أو هدف أو وقف)"))
    loss = float(plan["qty"]) * max(float(plan["entry"]) - float(plan["stop"]), 0) if plan else 0
    max_loss = equity * float(u.get("day_stop_pct") or 2) / 100 if equity else 0
    ok_risk = equity > 0 and loss <= max_loss + 0.01
    checks.append(("الخسارة لو ضرب الوقف ضمن حدك؟", ok_risk,
                   "" if ok_risk else f"لو ضرب الوقف تخسر {loss * SAR:,.0f} ريال، وحدك اليومي {max_loss * SAR:,.0f} ريال"))
    cb = circuit_breaker(uid, mode, equity)
    checks.append(("التداول مسموح اليوم؟", cb is None, cb or ""))
    sym = plan["symbol"] if plan else ""
    held = sum(float(p.market_value) for p in positions if p.symbol == sym)
    open_same = any(t["symbol"] == sym for t in storage.open_trades(uid, mode))
    spread_ok = (not open_same) and equity > 0 and held + float(plan["amount_usd"] if plan else 0) <= equity * 0.30
    checks.append(("فلوسك موزعة (ما تتكدس في سهم واحد)؟", spread_ok,
                   "" if spread_ok else (f"عندك صفقة مفتوحة على {sym}" if open_same
                                         else f"{sym} بيصير أكثر من 30% من محفظتك")))
    warn = memory_warning(uid, tags_for(ind, source, verdict_value), mode)
    confirmed = verdict_value != "red" and (not ind or ind.get("close", 0) >= ind.get("sma20", 0) * 0.97)
    ok5 = confirmed and not warn
    checks.append(("فيه تأكيد دخول وما تكرر غلطة قديمة؟", ok5,
                   warn or ("" if confirmed else "ما فيه تأكيد: السهم تحت متوسطه أو اتجاهه هابط")))
    return all(c[1] for c in checks), checks


def gate_text(checks):
    lines = ["🧠 قبل الصفقة سألت نفسي 5 أسئلة:"]
    for q, ok, why in checks:
        lines.append(f"{'✅' if ok else '❌'} {q}" + (f" ← {why}" if why else ""))
    return "\n".join(lines)


# ---------- weekly review ----------

def weekly_review(uid, mode):
    week = storage.closed_trades(uid, mode, since=time.time() - 7 * 86400)
    if not week:
        return None, []
    mistakes = []
    for t in week:
        pnl = float(t["realized_pnl"] or 0)
        tags = (t.get("tags") or "").split(",")
        held_h = ((t["closed_at"] or 0) - (t["opened_at"] or 0)) / 3600
        if pnl < 0 and "rsi:hot" in tags:
            mistakes.append(f"دخلت {t['symbol']} وهو طاير (حرارته عالية) وخسرت")
        elif pnl < 0 and t.get("exit_reason") == "stop" and held_h < 24:
            mistakes.append(f"{t['symbol']} ضرب الوقف بأقل من يوم، يعني دخلت بدري قبل التأكيد")
        elif pnl < 0 and t.get("exit_reason") == "manual":
            mistakes.append(f"قفلت {t['symbol']} بيدك على خسارة قبل الوقف، خل الخطة تشتغل")
    per_day = {}
    for t in week:
        day = datetime.fromtimestamp(t["opened_at"] or 0, timezone.utc).date()
        per_day[day] = per_day.get(day, 0) + 1
    for day, n in per_day.items():
        if n > 3:
            mistakes.append(f"يوم {day} دخلت {n} صفقات، كثير. الزين 3 بالكثير")
    best = max(week, key=lambda t: float(t["realized_pnl"] or 0))
    # Same mistake on the same stock -> one line with how many times.
    grouped = {}
    for m in mistakes:
        grouped[m] = grouped.get(m, 0) + 1
    lessons = [m if n == 1 else f"{m} ({n} مرات)" for m, n in grouped.items()][:3]
    storage.set_app_setting(f"lessons:{uid}", json.dumps(lessons, ensure_ascii=False))
    return best, lessons


def saved_lessons(uid):
    try:
        return json.loads(storage.get_app_setting(f"lessons:{uid}") or "[]")
    except ValueError:
        return []


# ---------- news mood (Alpaca headlines; not Twitter) ----------

POS = ("beat", "beats", "surge", "soar", "jump", "upgrade", "record", "raise", "raises", "strong", "growth", "rally",
       "bullish", "outperform", "buy rating", "tops", "wins", "approval", "partnership")
NEG = ("miss", "misses", "plunge", "drop", "downgrade", "lawsuit", "cut", "cuts", "weak", "probe", "recall", "fall",
       "slump", "bearish", "underperform", "sell rating", "investigation", "fraud", "layoff", "warning", "halt")


def news_mood(headlines):
    pos = neg = 0
    for h in headlines:
        t = (h.get("headline") or "").lower()
        pos += sum(1 for w in POS if w in t)
        neg += sum(1 for w in NEG if w in t)
    if pos == neg == 0:
        return "neutral", "مزاج الأخبار عادي، ما فيه أخبار قوية"
    if pos > neg:
        return "positive", "مزاج الأخبار متفائل 👍"
    if neg > pos:
        return "negative", "مزاج الأخبار متشائم، انتبه ⚠️"
    return "neutral", "الأخبار متضاربة"


# ---------- backtest on years of daily data ----------

BT_SYMBOLS = ["AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA", "JPM", "V", "XOM",
              "UNH", "COST", "NFLX", "AMD", "WMT"]


def _bars_long(ua, symbols, years):
    from alpaca.data.enums import DataFeed
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame
    import alpaca_service as alp
    start = datetime.now(timezone.utc) - timedelta(days=int(365.25 * years))
    end = datetime.now(timezone.utc) - timedelta(days=1)
    for feed in (DataFeed.SIP, DataFeed.IEX):
        try:
            req = StockBarsRequest(symbol_or_symbols=symbols, timeframe=TimeFrame.Day, start=start, end=end, feed=feed)
            res = alp._wrap(lambda: ua.data.get_stock_bars(req))
            data = getattr(res, "data", res)
            out = {s: list(b) for s, b in data.items() if b}
            if out:
                return out
        except Exception as e:
            print(f"backtest: feed {feed} failed: {type(e).__name__}")
    return {}


def backtest(ua, strategy, buy_dip_pct=3.0, tp_pct=3.0, sl_pct=3.0, years=10, horizon=10):
    """Re-play the entry rule on daily bars; a win = target before stop within `horizon` days."""
    import alpaca_service as alp
    from plan import GREEN, verdict
    data = _bars_long(ua, BT_SYMBOLS, years)
    wins = losses = 0
    first = None
    for sym, bars in data.items():
        if first is None or bars[0].timestamp < first:
            first = bars[0].timestamp
        i = 60
        while i < len(bars) - 2:
            window = bars[i - 60:i + 1]
            ind = alp.indicators(window)
            if not ind:
                i += 1
                continue
            if strategy == "beast":
                prev, cur = window[-2], window[-1]
                signal = (float(cur.close) / float(prev.close) - 1) * 100 >= 2 and ind["volume_vs_20d_avg"] >= 1.5 \
                    and float(cur.close) > float(prev.high)
                tp, sl, hz = max(5.0, min(10.0, ind["atr14"] / ind["close"] * 150)), 3.0, 1
            else:
                signal = verdict(ind, buy_dip_pct)[0] == GREEN
                tp, sl, hz = tp_pct, sl_pct, horizon
            if not signal:
                i += 1
                continue
            entry = float(bars[i + 1].open)
            target, stop = entry * (1 + tp / 100), entry * (1 - sl / 100)
            outcome = None
            for b in bars[i + 1:i + 1 + hz]:
                if float(b.low) <= stop:       # conservative: a day touching both counts as a loss
                    outcome = "loss"
                    break
                if float(b.high) >= target:
                    outcome = "win"
                    break
            if outcome == "win":
                wins += 1
            elif outcome == "loss":
                losses += 1
            i += hz + 1
    n = wins + losses
    yrs = round((datetime.now(timezone.utc) - first).days / 365.25, 1) if first else 0
    return {"strategy": strategy, "years": yrs, "trades": n, "win_pct": round(wins / n * 100) if n else None,
            "symbols": len(data), "at": time.time()}


def cached_backtest(ua, strategy, **kw):
    key = f"bt:{strategy}:{kw.get('buy_dip_pct', '')}:{kw.get('tp_pct', '')}:{kw.get('sl_pct', '')}"
    try:
        hit = json.loads(storage.get_app_setting(key) or "null")
    except ValueError:
        hit = None
    if hit and time.time() - hit.get("at", 0) < 7 * 86400:
        return hit
    res = backtest(ua, strategy, **kw)
    storage.set_app_setting(key, json.dumps(res))
    return res


def backtest_text(res):
    if not res or not res.get("trades"):
        return "ما قدرت أجرب الاستراتيجية على بيانات قديمة الحين."
    return (f"🧪 جربتها على {res['years']:g} سنين ({res['trades']} صفقة على {res['symbols']} سهم)، "
            f"ربحت في {res['win_pct']}% من المرات")
