"""Stock news for سليمان's expectations: the last 24 hours of Alpaca headlines, what kind of news it is,
and a short Arabic line. Without a Claude key the Arabic line comes from fixed patterns (the English
headline is shown with it); with a key Claude explains it. Nothing here invents news.
"""
import re

# (pattern on the English headline, Arabic meaning, direction +1/-1/0, strong?)
PATTERNS = [
    (r"\b(beats?|tops?|exceeds?|above (estimates|expectations)|record (revenue|profit|earnings))\b",
     "أعلنت أرباح أعلى من المتوقع", +1, True),
    (r"\b(miss(es|ed)?|below (estimates|expectations)|falls short)\b", "أرباحها أقل من المتوقع", -1, True),
    (r"\b(earnings|quarterly results|q[1-4] results|revenue)\b", "عندها نتائج أرباح", 0, True),
    (r"\b(raises?|lifts?|boosts?) (guidance|outlook|forecast)\b", "رفعت توقعاتها للأرباح الجاية", +1, True),
    (r"\b(cuts?|lowers?|slashes?) (guidance|outlook|forecast)\b", "خفضت توقعاتها للأرباح الجاية", -1, True),
    (r"\b(launch(es|ed)?|unveil(s|ed)?|introduc(es|ed)|new (product|iphone|chip|model|service))\b",
     "أعلنت منتج أو خدمة جديدة", +1, True),
    (r"\b(ban(s|ned)?|block(s|ed)?|restrict(s|ed|ions)?|sanction(s|ed)?|export (curbs|controls))\b",
     "عليها حظر أو قيود", -1, True),
    (r"\b(lawsuit|sues?|sued|probe|investigation|antitrust|fine[ds]?|sec charges)\b",
     "عليها قضية أو تحقيق", -1, True),
    (r"\b(recall(s|ed)?)\b", "سحبت منتج من السوق", -1, True),
    (r"\b(upgrade[sd]?|raises? (price )?target|buy rating|outperform)\b", "المحللين رفعوا تقييمها", +1, False),
    (r"\b(downgrade[sd]?|cuts? (price )?target|sell rating|underperform)\b", "المحللين خفضوا تقييمها", -1, False),
    (r"\b(acquir(e|es|ed|ing)|acquisition|merger|buyout|to buy)\b", "عندها صفقة استحواذ", 0, True),
    (r"\b(layoffs?|job cuts|cuts? jobs)\b", "تسرّح موظفين", -1, False),
    (r"\b(surge[sd]?|soar(s|ed)?|jump(s|ed)?|rall(y|ies|ied))\b", "سهمها طار", +1, False),
    (r"\b(plunge[sd]?|tumble[sd]?|sink(s)?|slump(s|ed)?|crash(es|ed)?)\b", "سهمها طاح", -1, False),
]


def classify(headline):
    """(arabic, direction, strong) for the first matching pattern, or (None, 0, False)."""
    h = (headline or "").lower()
    for pat, ar, direction, strong in PATTERNS:
        if re.search(pat, h):
            return ar, direction, strong
    return None, 0, False


def analyze(items):
    """Summary of a list of headlines: the most important one, overall direction, strong?"""
    best = None
    score = 0
    for it in items:
        ar, d, strong = classify(it.get("headline"))
        score += d
        if ar and (best is None or (strong and not best["strong"])):
            best = {"arabic": ar, "direction": d, "strong": strong, "headline": it.get("headline", ""),
                    "id": it.get("id", ""), "at": it.get("created_at", "")}
    direction = 1 if score > 0 else -1 if score < 0 else (best["direction"] if best else 0)
    return {"top": best, "direction": direction, "count": len(items)}


def news_line(sym, a):
    """One line for an expectation: the important news, or that there is none."""
    top = a["top"]
    if not top:
        if a["count"]:
            return f"📰 أخبار {sym} آخر 24 ساعة عادية، ما فيها شي يحرك السهم"
        return "📰 ما فيه أخبار جديدة، هذا توقع من الحركة بس"
    return f"📰 آخر خبر: {sym} {top['arabic']}"


def explain(sym, items, claude_text=None):
    """3 short lines about the latest news (Arabic). Claude's text when available."""
    if not items:
        return f"📰 ما لقيت أخبار جديدة عن {sym} آخر 24 ساعة."
    if claude_text:
        return f"📰 أخبار {sym}:\n{claude_text}"
    a = analyze(items)
    top = a["top"] or {"arabic": "عندها خبر جديد", "headline": items[0].get("headline", ""), "direction": 0}
    effect = {1: "غالباً يدعم السهم 🟢", -1: "غالباً يضغط على السهم 🔴", 0: "تأثيره على السهم مو واضح ⚪"}
    return (f"📰 {sym} {top['arabic']}\n"
            f"الخبر: {top['headline'][:140]}\n"
            f"وش يعني؟ {effect[top['direction']]} (توقع مو أكيد)")


def adjust(up_day, up_week, down_day, direction):
    """Lean the calculator on the news: good news -> more upside, bad news -> more downside."""
    if direction > 0:
        return max(1, round(up_day * 1.3)), max(1, round(up_week * 1.2)), max(1, round(down_day * 0.8))
    if direction < 0:
        return max(1, round(up_day * 0.6)), max(1, round(up_week * 0.7)), max(1, round(down_day * 1.4))
    return up_day, up_week, down_day
