"""Built-in analyst: a written, multi-factor analysis from real Alpaca numbers, no external key needed.

Used when Claude (ANTHROPIC_API_KEY) is not configured, and as the fallback if a Claude call fails.
It reads trend, momentum, RSI, volume, volatility, support/resistance and risk/reward and turns them
into plain Arabic sentences. It never invents numbers: everything comes from `ind` and the plan.
"""
from plan import GREEN, RED, YELLOW, both


def _trend(ind):
    c, s20, s50 = ind["close"], ind["sma20"], ind["sma50"]
    if s50 is None:
        return ("فوق" if c > s20 else "تحت") + f" متوسط 20 يوم ({both(s20)})", 1 if c > s20 else -1
    if c > s20 > s50:
        return f"اتجاه صاعد واضح: السعر فوق متوسط 20 يوم ({both(s20)}) والـ 20 فوق الـ 50 ({both(s50)})", 2
    if c > s50 and c <= s20:
        return f"اتجاه عام صاعد بس السعر يصحح تحت متوسط 20 يوم ({both(s20)})، فوق دعم متوسط 50 ({both(s50)})", 1
    if c < s20 < s50:
        return f"اتجاه هابط: السعر تحت المتوسطين (20 يوم {both(s20)} و 50 يوم {both(s50)})", -2
    return f"اتجاه متذبذب بين متوسط 20 ({both(s20)}) و 50 ({both(s50)})", 0


def _momentum(ind):
    r5, r20 = ind["ret_5d_pct"], ind["ret_20d_pct"]
    if r20 > 8 and r5 > 0:
        return f"زخم قوي: +{r20:.1f}% في 20 يوم ومكمل صعود هالأسبوع ({r5:+.1f}%)"
    if r20 > 0 and r5 < 0:
        return f"صاعد {r20:+.1f}% في الشهر بس نزل {r5:.1f}% هالأسبوع: تصحيح داخل اتجاه صاعد"
    if r20 < 0 and r5 > 0:
        return f"ارتداد قصير ({r5:+.1f}% هالأسبوع) بعد نزول {r20:.1f}% في الشهر"
    if r20 < -5:
        return f"ضعف واضح: {r20:.1f}% في 20 يوم"
    return f"حركة هادية: {r5:+.1f}% أسبوع و {r20:+.1f}% شهر"


def _rsi(ind):
    r = ind["rsi14"]
    if r >= 75:
        return f"RSI {r:.0f}: متشبع شراء، الدخول هنا مخاطرة عالية"
    if r >= 65:
        return f"RSI {r:.0f}: قوي وقريب من التشبع"
    if r >= 45:
        return f"RSI {r:.0f}: منطقة صحية للدخول"
    if r >= 30:
        return f"RSI {r:.0f}: ضعيف، يحتاج تأكيد ارتداد"
    return f"RSI {r:.0f}: متشبع بيع، ممكن ارتداد بس الاتجاه سلبي"


def _volume(ind):
    v = ind["volume_vs_20d_avg"]
    if v >= 1.5:
        return f"حجم التداول اليوم {v:.1f}× المتوسط: اهتمام قوي بالسهم"
    if v <= 0.6:
        return f"حجم التداول ضعيف ({v:.1f}× المتوسط): الحركة بدون قناعة"
    return f"حجم التداول طبيعي ({v:.1f}× المتوسط)"


def _volatility(ind):
    v = ind["volatility_20d_pct"]
    if v > 4:
        return f"تذبذب عالي ({v:.1f}% يومياً): خل المبلغ صغير"
    if v < 1.2:
        return f"تذبذب منخفض ({v:.1f}% يومياً): حركة هادية"
    return f"تذبذب متوسط ({v:.1f}% يومياً)"


def stock_analysis(ind, v, plan):
    """6-8 lines of reasoning + a clear conclusion consistent with the verdict."""
    trend, tscore = _trend(ind)
    lo, hi = ind["low_20d"], ind["high_20d"]
    c = ind["close"]
    to_res = (hi / c - 1) * 100 if c else 0
    to_sup = (c / lo - 1) * 100 if lo else 0
    reward = plan["target1"] - plan["entry"]
    risk = plan["entry"] - plan["stop"]
    rr = reward / risk if risk > 0 else 0
    lines = [
        f"📊 الاتجاه: {trend}",
        f"⚡ الزخم: {_momentum(ind)}",
        f"🌡️ {_rsi(ind)}",
        f"📦 {_volume(ind)}",
        f"〰️ {_volatility(ind)}",
        f"🧱 الدعم {both(lo)} (تحت السعر {to_sup:.1f}%) | المقاومة {both(hi)} (فوق السعر {to_res:.1f}%)",
        f"⚖️ العائد للمخاطرة على الهدف الأول: {rr:.1f} : 1",
    ]
    if v == GREEN:
        concl = ("الخلاصة: فرصة شراء، التصحيح جاب السعر لمنطقة شراءك والاتجاه يدعمه. "
                 "التزم بوقف الخسارة، وبيع النص على الهدف الأول.")
        if to_res < (plan["target1_pct"] or 0):
            concl += f" انتبه: المقاومة {both(hi)} قبل الهدف الأول."
    elif v == YELLOW:
        concl = (f"الخلاصة: السهم كويس بس السعر الحين غالي على شرطك. "
                 f"خله على أمر شراء عند {both(plan['entry'])} أو انتظر تنبيه «حان وقت الشراء».")
    else:
        concl = "الخلاصة: لا تدخل الحين، المخاطرة أكبر من الفرصة. راقبه لين يتحسن الاتجاه."
        if tscore < 0:
            concl += f" أول إشارة تحسن: إغلاق فوق متوسط 20 يوم ({both(ind['sma20'])})."
    return "\n".join(lines) + "\n\n" + concl


def portfolio_analysis(n, positions, tp, sl):
    """Allocation, cash, winners/losers and the next action."""
    equity = n["equity"] or 1
    cash_pct = n["cash"] / equity * 100
    lines = [f"💵 الكاش {cash_pct:.0f}% من المحفظة"
             + (": سيولة عالية، فيه مجال لفرص جديدة" if cash_pct > 60 else
                ": المحفظة مستثمرة بشكل كبير، خل جزء احتياط" if cash_pct < 15 else ": توزيع متوازن")]
    if not positions:
        lines.append("ما عندك أسهم الحين، أفضل خطوة: شوف «🎯 أفضل فرصة AI» وحط أمر شراء على السعر المناسب.")
        return "\n".join(lines)
    biggest = max(positions, key=lambda p: float(p.market_value))
    share = float(biggest.market_value) / equity * 100
    if share > 30:
        lines.append(f"⚠️ تركيز: {biggest.symbol} = {share:.0f}% من محفظتك، أي نزول فيه يأثر كثير")
    winners = [p for p in positions if float(p.unrealized_plpc) * 100 >= tp]
    losers = [p for p in positions if float(p.unrealized_plpc) * 100 <= -sl]
    if winners:
        lines.append("🎯 وصلوا نسبة الربح حقتك (+" + f"{tp:g}%): " + ", ".join(p.symbol for p in winners)
                     + " ← فكر تبيع النص وتثبت الربح")
    if losers:
        lines.append("🛑 وصلوا وقف الخسارة (-" + f"{sl:g}%): " + ", ".join(p.symbol for p in losers)
                     + " ← الالتزام بالوقف يحمي رأس المال")
    if not winners and not losers:
        lines.append("✅ كل أسهمك بين الوقف والهدف، خلها تمشي حسب الخطة.")
    total = sum(float(p.unrealized_pl) for p in positions)
    lines.append(f"📈 مجموع الربح/الخسارة المفتوحة: {both(total) if total >= 0 else '-' + both(-total)}")
    return "\n".join(lines)
