"""Money formatting (USD + SAR) and trade plans: how many shares, how much, stop and targets."""
import math

SAR_RATE = 3.75


def usd(x):
    return f"${float(x):,.2f}"


def sar(x):
    return f"{float(x) * SAR_RATE:,.2f} ر.س"


def both(x):
    """'$100.00 (375.00 ر.س)'"""
    return f"{usd(x)} ({sar(x)})"


def signed_both(x):
    x = float(x)
    sign = "+" if x >= 0 else "-"
    return f"{sign}{usd(abs(x))} ({sign}{sar(abs(x))})"


def levels(entry, atr):
    """Stop 1.5 ATR below entry; target 1 = 1R, target 2 = 2R."""
    risk = max(atr * 1.5, entry * 0.01)
    return {
        "stop": round(entry - risk, 2),
        "target1": round(entry + risk, 2),
        "target2": round(entry + 2 * risk, 2),
    }


def make_plan(symbol, entry, atr, equity, buying_power, risk_pct, trade_usd):
    """Position size limited by both the risk % of equity and the per-trade amount."""
    lv = levels(entry, atr)
    per_share_risk = entry - lv["stop"]
    risk_budget = equity * risk_pct / 100
    by_risk = math.floor(risk_budget / per_share_risk) if per_share_risk > 0 else 0
    by_amount = math.floor(min(trade_usd, buying_power) / entry) if entry > 0 else 0
    qty = max(0, min(by_risk, by_amount))
    amount = qty * entry
    risk_usd = qty * per_share_risk
    return {
        "symbol": symbol,
        "qty": qty,
        "entry": round(entry, 2),
        "stop": lv["stop"],
        "target1": lv["target1"],
        "target2": lv["target2"],
        "amount_usd": round(amount, 2),
        "amount_sar": round(amount * SAR_RATE, 2),
        "risk_usd": round(risk_usd, 2),
        "risk_sar": round(risk_usd * SAR_RATE, 2),
        "risk_pct_of_equity": round(risk_usd / equity * 100, 2) if equity else 0,
        "profit_t1_usd": round(qty * (lv["target1"] - entry), 2),
        "profit_t2_usd": round(qty * (lv["target2"] - entry), 2),
        "limit_reason": "risk" if by_risk <= by_amount else "amount",
    }


def plan_text(p):
    if p["qty"] < 1:
        return (f"📐 الخطة لـ {p['symbol']}: ما يكفي لسهم واحد حسب إعداداتك "
                f"(سعر السهم {both(p['entry'])}). زد مبلغ الصفقة أو نسبة المخاطرة من ⚙️ الإعدادات.")
    return (
        f"📐 خطة الدخول - {p['symbol']}\n"
        f"عدد الأسهم: {p['qty']} سهم\n"
        f"مبلغ الدخول: {both(p['amount_usd'])}\n"
        f"المخاطرة: {both(p['risk_usd'])} = {p['risk_pct_of_equity']}% من محفظتك\n"
        f"سعر الدخول: {both(p['entry'])}\n"
        f"وقف الخسارة: {both(p['stop'])}\n"
        f"الهدف الأول: {both(p['target1'])} (ربح {signed_both(p['profit_t1_usd'])})\n"
        f"الهدف الثاني: {both(p['target2'])} (ربح {signed_both(p['profit_t2_usd'])})"
    )
