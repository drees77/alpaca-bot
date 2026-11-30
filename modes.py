"""وضع المبتدئين 🌱 and وضع الوحش 🔥.

Beginner: four short lines in riyals (no percentages, simulations, two targets or fractional shares),
a profit calculator, and a monthly plan. Beast: fast same-day momentum trades with hard limits.
Every number comes from real Alpaca data; expectations are labelled as expectations.
"""
import math
import time

import numpy as np

import picks
from plan import GREEN, RED, SAR_RATE, YELLOW, make_plan

# ---------- helpers ----------

def riyals(usd):
    """Whole riyals, never fractions: 49.6 -> '50 ريال'."""
    return f"{max(0, round(float(usd) * SAR_RATE)):,} ريال"


def round_amount_sar(x):
    """Friendly amounts: 10s under 1000, 50s above."""
    step = 10 if x < 1000 else 50
    return max(step, int(round(x / step) * step))


# ---------- 🌱 beginner ----------

SIMPLE_REASON = {
    GREEN: "نزل شوي وهو أصلاً ماشي طالع، يعني فرصة حلوة",
    YELLOW: "السهم زين بس سعره الحين مرتفع شوي",
    RED: "ماشي نازل هالأيام، خله عنك الحين",
}


def tomorrow_guess(ind, news_a=None):
    """(up?, one reason). Strong news from the last 24h leads; otherwise the last days' direction."""
    top = (news_a or {}).get("top")
    if top and top["direction"] != 0:
        return top["direction"] > 0, f"لأنها {top['arabic']}"
    up = ind["ret_5d_pct"] > 0 and ind["close"] >= ind["sma20"] and ind["rsi14"] < 70
    if up:
        return True, "لأنه ماشي طالع هالأسبوع"
    if ind["rsi14"] >= 70:
        return False, "لأنه طلع كثير ويحتاج يرتاح"
    return False, "لأنه ضعيف هالأيام"


def beginner_card(name, sym, price_usd, v, ind, amount_sar, buy_price_usd, news_a=None):
    emoji = {GREEN: "ادخل 🟢", YELLOW: "انتظر 🟡", RED: "لا تدخل 🔴"}[v]
    action = {GREEN: f"اشتري بـ {round_amount_sar(amount_sar):,} ريال بس",
              YELLOW: f"انتظر لين يصير سعره {riyals(buy_price_usd)}، وأنا أنبهك",
              RED: "لا تشتري، خل فلوسك معك"}[v]
    up, why = tomorrow_guess(ind, news_a)
    return (f"{sym} - سعره {riyals(price_usd)}\n"
            f"{emoji}\n"
            f"ليه؟ {SIMPLE_REASON[v]}\n"
            f"وش أسوي؟ {action}\n"
            f"{'بكرة متوقع يرتفع 🟢' if up else 'بكرة متوقع ينزل 🔴'} {why} (توقع مو أكيد)")


def calculator(amount_sar, closes):
    """«بشتري بـ 50 في آبل»: typical good day, good week, and a normal bad day, in whole riyals."""
    c = np.asarray([float(x) for x in closes][-121:])
    if len(c) < 30:
        return None
    d1 = c[1:] / c[:-1] - 1
    d5 = c[5:] / c[:-5] - 1
    day_up = max(0, amount_sar * float(np.percentile(d1, 75)))
    week_up = max(0, amount_sar * float(np.percentile(d5, 75)))
    day_down = abs(min(0, amount_sar * float(np.percentile(d1, 25))))
    r = lambda x: max(1, int(round(x)))  # noqa: E731
    return r(day_up), r(week_up), r(day_down)


def calculator_text(name, sym, amount_sar, res, news_line=None, has_news=False):
    up1, up5, down1 = res
    return (f"لو حطيت {amount_sar:,.0f} ريال في {sym}:\n"
            + (f"{news_line}\n" if news_line else "") +
            f"🟢 بكرة ممكن تربح {up1} ريال\n"
            f"🟢 بعد أسبوع ممكن تربح {up5} ريال\n"
            f"🔴 ولو نزل تخسر {down1} ريال بس تقريباً\n"
            + ("(هذا توقع من الأخبار والحركة، مو وعد أكيد)" if has_news else
               "(هذا توقع من الحركة بس، مو وعد أكيد)"))


PLAN_RISK = {  # expected monthly result per 500 riyals (range) and the possible loss
    "safe": ("آمنة 🛡️", 15, 30, 25),
    "balanced": ("متوازنة ⚖️", 40, 70, 60),
    "bold": ("جريئة 🔥", 80, 150, 100),
}


def plan_ranges(amount_sar, risk):
    label, lo, hi, loss = PLAN_RISK[risk]
    k = amount_sar / 500.0
    r5 = lambda x: max(5, int(round(x * k / 5) * 5))  # noqa: E731
    return label, r5(lo), r5(hi), r5(loss)


def plan_options_text(name, amount_sar):
    lines = [f"تمام يا {name}، {amount_sar:,.0f} ريال كل شهر. اختر نوع الخطة:"]
    for risk in ("safe", "balanced", "bold"):
        label, lo, hi, loss = plan_ranges(amount_sar, risk)
        extra = f" بس ممكن تخسر {loss} ريال" if risk == "bold" else f" (وممكن تخسر لين {loss} ريال في شهر سيء)"
        lines.append(f"• {label}: تتوقع {lo}-{hi} ريال بالشهر{extra}")
    lines.append("أنصحك بالمتوازنة ⚖️ وما فيه ربح أكيد، السوق يطلع وينزل.")
    return "\n".join(lines)


# ---------- 🔥 beast ----------

BEAST_STOP_PCT = 3.0
BEAST_MAX_TRADES = 3
BEAST_MAX_LOSSES = 2
BEAST_MAX_PCT = 20.0


def beast_scan(ua, exclude=()):
    """2-3 stocks moving up hard today with high volume, confirmed above yesterday's high."""
    bars = ua.daily_bars(picks.alp.MARKET)
    out = []
    for sym, b in bars.items():
        if sym in exclude or len(b) < 30:
            continue
        prev_close, now, chg, label = picks.today_change(b)
        ind = picks.alp.indicators(b)
        if not ind or label != "اليوم":
            continue
        confirmed = now > float(b[-2].high)
        if chg >= 2 and ind["volume_vs_20d_avg"] >= 1.5 and confirmed:
            out.append({"symbol": sym, "change_pct": chg, "vol": ind["volume_vs_20d_avg"], "ind": ind, "price": now,
                        "score": chg * ind["volume_vs_20d_avg"]})
    out.sort(key=lambda d: -d["score"])
    return out[:3]


def beast_plan(sym, price, ind, equity_usd, amount_sar):
    """Amount (default 500 riyals) capped at 20% of the balance; target 5-10% today; stop 3%."""
    amount = min(float(amount_sar), equity_usd * BEAST_MAX_PCT / 100 * SAR_RATE)
    atr_pct = ind["atr14"] / ind["close"] * 100 if ind["close"] else 5
    tp = max(5.0, min(10.0, atr_pct * 1.5))
    target = price * (1 + tp / 100)
    p = make_plan(sym, price, amount, BEAST_STOP_PCT, tp, target1=target, target2=target)
    p["tp_pct"] = round(tp, 1)
    return p


def beast_today(trades_today):
    beast = [t for t in trades_today if "beast" in (t.get("source") or "")]
    closed = [t for t in beast if t["status"] == "closed"]
    losses = sum(1 for t in closed if float(t["realized_pnl"] or 0) < 0)
    return len(beast), losses


HYPE_WIN = "وحش! ربحنا {} 🔥"
HYPE_LOSS = "اليوم مو يومنا، خسرنا {}. بكرة نعوض، لا تتهور 💪"
