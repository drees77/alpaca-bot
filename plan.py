"""Money formatting (USD + SAR), buy/wait/avoid verdicts, and trade plans from the user's own percentages."""
import math

SAR_RATE = 3.75


def usd(x):
    return f"${float(x):,.2f}"


def sar(x):
    return f"{float(x) * SAR_RATE:,.2f} ر.س"


def both(x):
    """USD amount shown in SAR first, dollars small in brackets: '375.00 ر.س ($100.00)'."""
    return f"{sar(x)} ({usd(x)})"


def signed_both(x):
    x = float(x)
    sign = "+" if x >= 0 else "-"
    return f"{sign}{sar(abs(x))} ({sign}{usd(abs(x))})"


def sar_to_usd(x_sar):
    return float(x_sar) / SAR_RATE


SEP = "━━━━━━━━━━━━"


def sar_amount(x_sar):
    """Show an amount the user set in SAR: '100.00 ر.س ($26.67)'."""
    return f"{float(x_sar):,.2f} ر.س (${float(x_sar) / SAR_RATE:,.2f})"


def fmt_qty(q):
    q = float(q)
    return f"{q:g}" if q == int(q) else f"{q:.4f}".rstrip("0")


# ---------- verdict ----------

GREEN, YELLOW, RED = "green", "yellow", "red"
VERDICT_LABEL = {GREEN: "🟢 اشتري الحين", YELLOW: "🟡 انتظر", RED: "🔴 لا تدخل"}


def verdict(ind, buy_dip_pct):
    """(verdict, one-line reason, buy_price). buy_price = 5-day high minus the user's buy-dip %."""
    price = ind["close"]
    ref = ind.get("high_5d") or price
    buy_price = round(ref * (1 - buy_dip_pct / 100), 2)
    dip = (price / ref - 1) * 100 if ref else 0
    down = ind["sma50"] is not None and price < ind["sma50"] and ind["sma20"] < ind["sma50"]
    if down:
        return RED, f"السهم في اتجاه هابط (تحت متوسط 50 يوم {both(ind['sma50'])})", buy_price
    if ind["rsi14"] >= 75:
        return RED, f"متشبع شراء (RSI {ind['rsi14']:.0f})، احتمال تصحيح قوي", buy_price
    if ind["volatility_20d_pct"] > 5:
        return RED, f"تذبذب عالي جداً ({ind['volatility_20d_pct']:.1f}% يومياً)", buy_price
    if dip <= -buy_dip_pct and ind["rsi14"] < 70:
        return GREEN, (f"نزل {abs(dip):.1f}% من أعلى سعر في 5 أيام والاتجاه العام صاعد، "
                       f"وهذا شرطك للشراء ({buy_dip_pct:g}%)"), buy_price
    return YELLOW, (f"الاتجاه كويس بس ما نزل كفاية ({dip:+.1f}% من أعلى 5 أيام)، "
                    f"انتظر لين ينزل لـ {both(buy_price)}"), buy_price


# ---------- plan ----------

def make_plan(symbol, entry, amount_sar, sl_pct, tp_pct, qty=None, stop=None, target1=None, target2=None,
              equity=None):
    """Shares from the amount (fractional allowed), stop/targets from the user's percentages.
    Any of qty/stop/target1/target2 can be overridden (user edits)."""
    entry = round(float(entry), 4)  # keep SAR prices typed by the user exact; orders round to cents
    amount_usd = float(amount_sar) / SAR_RATE
    if qty is None:
        qty = math.floor(amount_usd / entry * 10000) / 10000 if entry > 0 else 0
    qty = float(qty)
    stop = round(float(stop if stop is not None else entry * (1 - sl_pct / 100)), 2)
    target1 = round(float(target1 if target1 is not None else entry * (1 + tp_pct / 100)), 2)
    target2 = round(float(target2 if target2 is not None else entry * (1 + 2 * tp_pct / 100)), 2)
    amount = qty * entry
    risk = qty * max(entry - stop, 0)
    return {
        "symbol": symbol,
        "qty": qty,
        "entry": entry,
        "stop": stop,
        "target1": target1,
        "target2": target2,
        "amount_usd": round(amount, 2),
        "amount_sar": round(amount * SAR_RATE, 2),
        "risk_usd": round(risk, 2),
        "risk_sar": round(risk * SAR_RATE, 2),
        "risk_pct_of_equity": round(risk / equity * 100, 2) if equity else None,
        "stop_pct": round((stop / entry - 1) * 100, 2) if entry else 0,
        "target1_pct": round((target1 / entry - 1) * 100, 2) if entry else 0,
        "target2_pct": round((target2 / entry - 1) * 100, 2) if entry else 0,
        "profit_t1_usd": round(qty * (target1 - entry), 2),
        "profit_t2_usd": round(qty * (target2 - entry), 2),
        "loss_stop_usd": round(qty * (stop - entry), 2),
    }


def plan_text(p):
    if p["qty"] <= 0:
        return (f"📐 الخطة لـ {p['symbol']}: المبلغ ما يكفي (سعر السهم {both(p['entry'])}). "
                "زد مبلغ الصفقة من ⚙️ الاعدادات ← المبالغ.")
    risk_line = f"⚠️ المخاطرة: {both(p['risk_usd'])}"
    if p.get("risk_pct_of_equity") is not None:
        risk_line += f" = {p['risk_pct_of_equity']}% من محفظتك"
    return (
        f"📐 كم سهم وكم تدخل - {p['symbol']}\n"
        f"🔢 عدد الأسهم: {fmt_qty(p['qty'])} سهم\n"
        f"💰 المبلغ: {both(p['amount_usd'])}\n"
        f"{risk_line}\n"
        f"{SEP}\n"
        f"🟦 سعر الدخول: {both(p['entry'])}\n"
        f"🛑 وقف الخسارة: {both(p['stop'])} ({p['stop_pct']:+.1f}%)\n"
        f"🎯 الهدف الأول: {both(p['target1'])} ({p['target1_pct']:+.1f}%)\n"
        f"🏁 الهدف الثاني: {both(p['target2'])} ({p['target2_pct']:+.1f}%)\n"
        f"{SEP}\n"
        f"💸 متى تبيع:\n"
        f"• الهدف الأول {both(p['target1'])}: بيع النص ← ربح {signed_both(p['profit_t1_usd'] / 2)}\n"
        f"• الهدف الثاني {both(p['target2'])}: بيع الباقي ← ربح {signed_both(p['profit_t2_usd'] / 2)}\n"
        f"• وقف الخسارة {both(p['stop'])}: بيع الكل ← خسارة {signed_both(p['loss_stop_usd'])}"
    )


def verdict_text(v, reason):
    return f"{VERDICT_LABEL[v]}\nليش: {reason}"
