"""«أفضل سهم اليوم» and «سهم نازل اشتري الحين»: scoring from real Alpaca daily bars + the latest price.

Every number here is an estimate from price, volume and trend data. Confidence and expected moves are
scores, not guarantees, and the texts say so.
"""
from datetime import datetime
from zoneinfo import ZoneInfo

import alpaca_service as alp
from plan import GREEN, RED, verdict

NY = ZoneInfo("America/New_York")


def clip(x, lo, hi):
    return max(lo, min(hi, x))


def today_change(bars):
    """(prev_close, price_now, change_pct, label). Today's bar while the market trades, else the last session."""
    today = datetime.now(NY).date()
    label = "اليوم" if bars[-1].timestamp.astimezone(NY).date() == today else "آخر جلسة"
    prev_close, now = float(bars[-2].close), float(bars[-1].close)
    return prev_close, now, (now / prev_close - 1) * 100 if prev_close else 0.0, label


def confidence(ind, v):
    """0-99 score: trend, momentum, RSI zone, volume, volatility and the user's buy rule."""
    c = 50.0
    if ind["sma50"] and ind["close"] > ind["sma20"] > ind["sma50"]:
        c += 15
    elif ind["sma50"] and ind["close"] > ind["sma50"]:
        c += 5
    elif ind["sma50"] and ind["close"] < ind["sma50"] and ind["sma20"] < ind["sma50"]:
        c -= 25
    c += clip(ind["ret_20d_pct"], -10, 15)
    c += 5 if ind["ret_5d_pct"] > 0 else 0
    r = ind["rsi14"]
    c += 10 if 50 <= r <= 65 else 3 if 65 < r <= 70 else -15 if r > 72 else -10 if r < 35 else 0
    c += 5 if ind["volume_vs_20d_avg"] > 1.3 else 0
    vol = ind["volatility_20d_pct"]
    c += 5 if 1 <= vol <= 3 else -10 if vol > 4 else 0
    c += 10 if v == GREEN else -20 if v == RED else 0
    return int(clip(round(c), 0, 99))


def best_today(ua, buy_dip_pct, exclude=()):
    """The single best stock for today, or None if nothing reaches a usable score."""
    bars = ua.daily_bars(alp.MARKET)
    best = None
    for sym, b in bars.items():
        if sym in exclude:
            continue
        ind = alp.indicators(b)
        if not ind:
            continue
        ind["symbol"] = sym
        v, reason, buy_price = verdict(ind, buy_dip_pct)
        conf = confidence(ind, v)
        if not best or conf > best["confidence"] or (conf == best["confidence"] and ind["score"] > best["ind"]["score"]):
            best = {"ind": ind, "verdict": v, "reason": reason, "buy_price": buy_price, "confidence": conf}
    if not best:
        return None
    ind = best["ind"]
    atr_pct = ind["atr14"] / ind["close"] * 100 if ind["close"] else 0
    # Rough expected move for one session: half the average daily range, scaled by confidence.
    best["expected_pct"] = round(clip(atr_pct * 0.5 * best["confidence"] / 100, 0, 6), 2)
    return best


def why_best(p):
    ind = p["ind"]
    parts = []
    if ind["sma50"] and ind["close"] > ind["sma20"] > ind["sma50"]:
        parts.append("اتجاه صاعد واضح (فوق متوسط 20 و 50 يوم)")
    if ind["ret_20d_pct"] > 0:
        parts.append(f"طالع {ind['ret_20d_pct']:+.1f}% في الشهر")
    if 50 <= ind["rsi14"] <= 65:
        parts.append(f"RSI {ind['rsi14']:.0f} منطقة صحية")
    if ind["volume_vs_20d_avg"] > 1.3:
        parts.append(f"حجم تداول قوي {ind['volume_vs_20d_avg']:.1f}× المعتاد")
    if p["verdict"] == GREEN:
        parts.append("ونزل لمنطقة الشراء حقتك")
    return "، ".join(parts) or p["reason"]


def dip_candidates(ua, min_drop=2.0):
    """Stocks down at least `min_drop` % today (or in the last session), scored for a rebound."""
    bars = ua.daily_bars(alp.MARKET)
    out = []
    for sym, b in bars.items():
        if len(b) < 30:
            continue
        prev, now, chg, label = today_change(b)
        if chg > -min_drop:
            continue
        ind_before = alp.indicators(b[:-1]) or alp.indicators(b)
        ind = alp.indicators(b)
        if not ind or not ind_before:
            continue
        ind["symbol"] = sym
        ind["close"] = now
        healthy = bool(ind_before["sma50"] and prev > ind_before["sma50"] and ind_before["sma20"] >= ind_before["sma50"])
        broken = bool(ind_before["sma50"] and prev < ind_before["sma50"] and ind_before["sma20"] < ind_before["sma50"]
                      and ind_before["ret_20d_pct"] < -8)
        crash = chg <= -12
        prob = 50 + (20 if healthy else 0) + (10 if ind["rsi14"] < 35 else 0) \
            + (5 if ind["volume_vs_20d_avg"] > 1.5 else 0) - (35 if broken else 0) - (15 if crash else 0)
        prob = int(clip(prob, 5, 90))
        if broken:
            kind = "broken"
            why = "السهم ضعيف من قبل هالنزول (تحت متوسط 50 يوم وخسران الشهر)، غالباً بيكمل نزول"
        elif crash:
            kind = "crash"
            why = f"نزول قوي جداً ({chg:.1f}%)، غالباً بسبب خبر عن الشركة، الأفضل تنتظر تتضح الصورة"
        elif healthy:
            kind = "fear"
            why = "السهم كان في اتجاه صاعد قبل النزول، يشبه خوف مؤقت من السوق"
        else:
            kind = "mixed"
            why = "الاتجاه قبل النزول ما كان واضح، الارتداد ممكن بس مو مضمون"
        target_back = max(ind["sma20"], now + (prev - now) * 0.5)
        expected = max(0.0, target_back - now)
        if kind in ("broken", "crash") or prob < 50:
            action = "no"
        elif prob >= 65 and ind["rsi14"] < 45:
            action = "now"
        else:
            action = "wait"
        out.append({"ind": ind, "symbol": sym, "prev": prev, "now": now, "change_pct": chg, "label": label,
                    "kind": kind, "why": why, "prob": prob, "expected_usd": expected,
                    "expected_pct": expected / now * 100 if now else 0, "action": action, "healthy": healthy})
    out.sort(key=lambda d: (d["action"] == "no", -d["prob"], d["change_pct"]))
    return out
