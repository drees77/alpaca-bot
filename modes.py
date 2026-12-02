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


# ============================================================================
# الخطوة 3 — مهارات الحيتان / المضاربة (Alpaca فقط)
#
# ببيانات Alpaca الحقيقية (أسعار + أحجام يومية). صدق وشفافية:
#   • «الحيتان»: Alpaca للتجزئة ما يعطينا تدفّق أوامر المؤسسات ولا الدارك بوول،
#     فما نقدر نرصد حوت حقيقي. اللي نرصده: قفزة حجم تداول ضخمة (vs المعدل) مع
#     حركة سعر مؤكدة = «سيولة ضخمة دخلت». تقدير من الحجم، مو تتبّع مؤسسات.
#   • «المضاربة»: نفس محرّك الزخم اليومي (beast_scan) بهدف/وقف ضيّقين وحدود يومية.
#   • «الذهب والدولار والنفط» = IBKR فقط، و IBKR مو مربوط للتداول بعد → غير مبنية.
# التنفيذ التلقائي لأي منها يمرّ من may_autotrade (MANUAL = تنبيه فقط).
# ============================================================================

# ---------- 🐋 الحيتان ----------
WHALE_VOL_X = 3.0        # حجم التداول 3× المعتاد على الأقل
WHALE_MIN_CHG = 1.5      # تحرّك اليوم 1.5%+ (صعوداً)


def whale_scan(ua, exclude=()):
    """أسهم عليها قفزة حجم ضخمة اليوم مع تحرّك سعر واضح (تقدير سيولة، مو تتبّع مؤسسات)."""
    bars = ua.daily_bars(picks.alp.MARKET)
    out = []
    for sym, b in bars.items():
        if sym in exclude or len(b) < 30:
            continue
        prev, now, chg, label = picks.today_change(b)
        ind = picks.alp.indicators(b)
        if not ind or label != "اليوم":
            continue
        volx = ind["volume_vs_20d_avg"]
        if volx >= WHALE_VOL_X and chg >= WHALE_MIN_CHG:
            ind["symbol"] = sym
            out.append({"symbol": sym, "change_pct": chg, "vol": volx, "ind": ind, "price": now,
                        "score": volx * chg})
    out.sort(key=lambda d: -d["score"])
    return out[:3]


# ملاحظة: «الذهب والدولار والنفط» = IBKR فقط. IBKR مو مربوط للتداول بعد،
# فما نبني هالمهارة (لا على Alpaca ولا وهمية) — تنتظر ربط IBKR الحقيقي.


# ---------- ⚡ المضاربة ----------
SCALP_TP_PCT = 1.5       # الهدف 1-2%
SCALP_SL_PCT = 0.5       # الوقف 0.5%
SCALP_MAX_TRADES = 3     # 3 صفقات مضاربة كحد أقصى في اليوم
SCALP_MAX_LOSSES = 2     # خسارتين -> وقف المضاربة اليوم


def scalp_scan(ua, exclude=()):
    """نفس محرّك الزخم اليومي، بس للمضاربة السريعة."""
    return beast_scan(ua, exclude)


def scalp_plan(sym, price, amount_sar):
    """خطة مضاربة: هدف ~1.5% ووقف 0.5% (دخول وخروج سريع)."""
    sl, tp = skill_sl_tp("scalp")
    target = price * (1 + tp / 100)
    p = make_plan(sym, price, amount_sar, sl, tp, target1=target, target2=target)
    p["tp_pct"] = tp
    return p


# ============================================================================
# الخطوة 4 — توحيد الوقف/الهدف + سقف مخاطرة موحّد لكل المهارات
#
# (أ) مصدر واحد لوقف/هدف كل مهارة: كل مهارة تبقى بطبيعتها (المضاربة ضيّقة،
#     الوحش أوسع، الباقي حسب نسب المستخدم) لكن معرّفة في مكان واحد.
# (ب) سقف خسارة موحّد لكل صفقة من أي مهارة: لو ضرب الوقف، الخسارة ما تتجاوز
#     نسبة ثابتة من الرصيد (افتراضي 2%). يُطبّق مركزياً في guarded_open، ويُصغّر
#     الكمية فقط (ما يكبّرها أبداً) فما يزيد مخاطرة أي مهارة.
# ============================================================================

RISK_CAP_PCT_DEFAULT = 2.0   # أقصى خسارة للصفقة = 2% من الرصيد (موحّد لكل المهارات)
LIVE_TEST_SAR = 40.0         # مبلغ صفقة التجربة الأولى في Live (صغير)


def probation_qty(qty, entry, test_sar, sar_rate):
    """كمية صفقة التجربة الأولى في Live: محدودة بمبلغ صغير. تُصغّر فقط، وما تكبّر."""
    try:
        entry = float(entry)
        test_usd = float(test_sar) / float(sar_rate)
    except (TypeError, ValueError, ZeroDivisionError):
        return float(qty or 0)
    if entry <= 0 or test_usd <= 0:
        return float(qty or 0)
    return min(float(qty or 0), math.floor(test_usd / entry * 10000) / 10000)

# None = استخدم نسب المستخدم (sl_pct/tp_pct). رقم = خاص بالمهارة.
SKILL_STOP_TARGET = {
    "scalp":      (SCALP_SL_PCT, SCALP_TP_PCT),   # مضاربة سريعة: وقف 0.5% / هدف 1.5%
    "whales":     (None, None),                    # الحيتان: نسب المستخدم (سوينق)
    "best_stock": (None, None),
    "best_ai":    (None, None),
    "best3":      (None, None),
    "analysis":   (None, None),
    "dip":        (None, None),
    "portfolio":  (None, None),
    # «gold» = IBKR فقط، غير مبني بعد.
}


def skill_sl_tp(skill, user=None):
    """وقف/هدف المهارة من المصدر المركزي؛ None فيهما = نسب المستخدم."""
    sl, tp = SKILL_STOP_TARGET.get(skill, (None, None))
    if sl is None and user is not None:
        sl = float(user.get("sl_pct") or 5)
    if tp is None and user is not None:
        tp = float(user.get("tp_pct") or 5)
    return sl, tp


def risk_capped_qty(qty, entry, stop, equity_usd, risk_cap_pct):
    """الكمية بعد سقف الخسارة الموحّد: خسارة الصفقة (لو ضرب الوقف) <= risk_cap_pct% من الرصيد.
    تُصغّر الكمية فقط، وما تكبّرها أبداً. ترجع 0 لو حتى أصغر كمية تتجاوز السقف."""
    qty = float(qty or 0)
    try:
        entry = float(entry)
        stop = float(stop)
        equity_usd = float(equity_usd or 0)
        risk_cap_pct = float(risk_cap_pct or 0)
    except (TypeError, ValueError):
        return qty                                  # وقف/سعر غير معروف -> ما نقدر نحسب، نترك الكمية
    per_share = entry - stop
    if stop <= 0 or per_share <= 0 or equity_usd <= 0 or risk_cap_pct <= 0:
        return qty                                  # ما نقدر نحسب المخاطرة -> نترك الكمية
    cap_usd = equity_usd * risk_cap_pct / 100.0
    max_qty = math.floor(cap_usd / per_share * 10000) / 10000
    return min(qty, max_qty)


def scalp_today(trades_today):
    """(عدد صفقات المضاربة اليوم، عدد الخسائر) — للحد اليومي 3 صفقات / خسارتين."""
    sc = [t for t in trades_today if "scalp" in (t.get("source") or "")]
    closed = [t for t in sc if t["status"] == "closed"]
    losses = sum(1 for t in closed if float(t["realized_pnl"] or 0) < 0)
    return len(sc), losses


# ============================================================================
# الخطوة 1 — بوابة القرار المركزية: MANUAL = تنبيه فقط، لا تنفيذ تلقائي
#
# قاعدة واحدة لكل المهارات:
#   • MANUAL  (الافتراضي): البوت ينبّه فقط؛ ما ينفّذ أي صفقة من نفسه. ينفّذ فقط
#     لو المستخدم طلب الدخول بنفسه (زر/أمر «ادخل») — وهذا تتحقق منه نقطة النداء.
#   • تداول تلقائي كامل (full_auto): كل المهارات AUTO (تنفّذ لحالها).
#   • أوتو لمهارة وحدة (auto_<skill>): تلك المهارة AUTO والباقي يبقى MANUAL.
#
# هذي دوال خالصة (تاخذ قاموس المستخدم) عشان تنربط لاحقاً بنقاط التنفيذ وتُختبر
# بسهولة. التوصيل الفعلي (أزرار، تنفيذ Alpaca/IBKR) في الخطوات 2/3/6.
# ============================================================================

# المهارات اللي يتحكم فيها نظام الأوضاع، ومقابلها العربي للعرض
SKILLS = ("whales", "gold", "scalp", "best_stock", "best3", "best_ai", "analysis", "dip", "portfolio")

SKILL_AR = {
    "whales": "الحيتان",
    "gold": "الذهب والدولار والنفط",
    "scalp": "المضاربة",
    "best_stock": "أفضل سهم اليوم",
    "best3": "أفضل 3 فرص",
    "best_ai": "أفضل فرصة AI",
    "analysis": "تحليل AI",
    "dip": "سهم نازل",
    "portfolio": "محفظتي / بيع",
}


def full_auto_on(user):
    """«تداول تلقائي كامل» شغّال؟"""
    return bool((user or {}).get("full_auto"))


def skill_auto_on(user, skill):
    """أوتو خاص بهالمهارة شغّال؟ (يُخزَّن باسم auto_<skill> — يُضاف في الخطوة 3)."""
    return bool((user or {}).get("auto_" + skill))


def skill_mode(user, skill):
    """AUTO لو التداول الكامل شغّال أو أوتو هالمهارة شغّال؛ غير كذا MANUAL."""
    return "AUTO" if (full_auto_on(user) or skill_auto_on(user, skill)) else "MANUAL"


def may_autotrade(user, skill):
    """البوابة الوحيدة للدخول التلقائي (من البوت نفسه).

    ترجع True فقط لو المهارة AUTO. في MANUAL ترجع False دايماً — يعني
    البوت ينبّه فقط وما ينفّذ. الدخول اللي يطلبه المستخدم بنفسه («ادخل»)
    ما يمرّ من هنا؛ تسمح به نقطة النداء مباشرة.
    """
    return skill_mode(user, skill) == "AUTO"


def mode_header(user):
    """السطر اللي يُعرض فوق كل رد يبيّن الوضع الحالي."""
    if full_auto_on(user):
        return "الوضع الحالي: تداول تلقائي كامل 🤖"
    autos = [SKILL_AR[s] for s in SKILLS if skill_auto_on(user, s)]
    if autos:
        return "الوضع الحالي: MANUAL 🔔 (أوتو: " + "، ".join(autos) + ")"
    return "الوضع الحالي: MANUAL 🔔"


# مصدر واحد: مصدر كل دخول -> المهارة اللي يتبع لها (يستخدمه كل من البوابة وإدارة الخروج).
# الذهب = IBKR فقط، غير مبني بعد. "manual" مو هنا (دخول يدوي بحت).
SKILL_BY_SOURCE = {
    "auto": "best_stock",
    "autopick": "best_ai",
    "auto-beast": "scalp",
    "whale": "whales",
    "scalp": "scalp",
}


def auto_managed(user, source):
    """هل الصفقة تُدار تلقائياً (البوت يبيع لحاله على الأهداف/الوقف)؟

    نعم لو: مصدرها تلقائي قديم (يبدأ بـ auto)، أو مهارة أوتو عند هذا المستخدم
    (مثلاً مضاربة والمضاربة AUTO). غير كذا = تنبيه فقط عند الأهداف (الوقف دايماً
    يُنفَّذ للحماية مهما كان)."""
    source = source or ""
    if source.startswith("auto"):
        return True
    skill = SKILL_BY_SOURCE.get(source)
    return bool(skill) and may_autotrade(user, skill)
