"""Arabic for news messages: headline in plain Arabic, a one-line meaning, and the mood.

  1. Claude (when a key is set): colloquial Saudi Arabic title + one-line meaning + mood
  2. MyMemory free translation (no key): the title; meaning and mood come from news.classify
  3. Both fail: the kind of news in Arabic (from news.classify) instead of the English title

Whatever comes back, Latin words are replaced or removed so the message is Arabic except stock tickers.
Results are cached per headline.
"""
import json
import re
import threading

import requests

import news

MYMEMORY_URL = "https://api.mymemory.translated.net/get"
TIMEOUT = 8
_cache = {}
_lock = threading.Lock()

COMPANY_AR = {
    "AAPL": "آبل", "TSLA": "تسلا", "NVDA": "إنفيديا", "AMZN": "أمازون", "MSFT": "مايكروسوفت", "GOOGL": "جوجل",
    "GOOG": "جوجل", "META": "ميتا", "AMD": "إيه إم دي", "NFLX": "نتفلكس", "INTC": "إنتل", "AVGO": "برودكوم",
    "JPM": "جي بي مورغان", "V": "فيزا", "MA": "ماستركارد", "UNH": "يونايتد هيلث", "XOM": "إكسون موبيل",
    "LLY": "إيلي ليلي", "COST": "كوستكو", "CRM": "سيلزفورس", "ORCL": "أوراكل", "WMT": "وولمارت", "ADBE": "أدوبي",
    "QCOM": "كوالكوم", "CSCO": "سيسكو", "PEP": "بيبسيكو", "KO": "كوكاكولا", "MRK": "ميرك", "ABBV": "آبفي",
    "PFE": "فايزر", "BAC": "بنك أوف أمريكا", "WFC": "ويلز فارغو", "DIS": "ديزني", "NKE": "نايكي", "MCD": "ماكدونالدز",
    "HD": "هوم ديبوت", "LOW": "لوز", "BA": "بوينغ", "CAT": "كاتربيلر", "GE": "جنرال إلكتريك", "IBM": "آي بي إم",
    "UBER": "أوبر", "PYPL": "باي بال", "SHOP": "شوبيفاي", "SBUX": "ستاربكس", "TGT": "تارغت", "CVX": "شيفرون",
    "T": "إيه تي آند تي", "VZ": "فيرايزون", "PLTR": "بالانتير", "MU": "ميكرون", "SPY": "السوق",
}

# English words that often survive machine translation -> Arabic
WORDS_AR = {
    "apple": "آبل", "google": "جوجل", "alphabet": "ألفابت", "nvidia": "إنفيديا", "tesla": "تسلا", "amazon": "أمازون",
    "microsoft": "مايكروسوفت", "meta": "ميتا", "facebook": "فيسبوك", "netflix": "نتفلكس", "intel": "إنتل",
    "iphone": "آيفون", "ipad": "آيباد", "openai": "أوبن إيه آي", "chatgpt": "شات جي بي تي", "ai": "الذكاء الاصطناعي",
    "ceo": "الرئيس التنفيذي", "ipo": "طرح عام", "fed": "الفيدرالي", "nasdaq": "ناسداك", "s&p": "إس آند بي",
    "dow": "داو جونز", "wall": "وول", "street": "ستريت", "elon": "إيلون", "musk": "ماسك", "spacex": "سبيس إكس",
    "china": "الصين", "us": "أمريكا", "u.s.": "أمريكا", "eu": "أوروبا", "sec": "هيئة الأوراق المالية",
    "q1": "الربع الأول", "q2": "الربع الثاني", "q3": "الربع الثالث", "q4": "الربع الرابع", "etf": "صندوق مؤشرات",
}

_LATIN = re.compile(r"[A-Za-z][A-Za-z.&'’\-]*")


def company_ar(sym):
    return COMPANY_AR.get(sym, "")


def arabic_only(text, keep=()):
    """Replace known English words, drop any other Latin word (tickers in `keep` stay)."""
    def sub(m):
        w = m.group(0)
        if w in keep or (w.isupper() and w in COMPANY_AR):
            return w
        return WORDS_AR.get(w.lower().strip(".'’"), "")
    out = _LATIN.sub(sub, text or "")
    out = re.sub(r"\(\s*\)", "", out)
    return re.sub(r"\s{2,}", " ", out).strip(" -–:|،,")


def _mymemory(text):
    r = requests.get(MYMEMORY_URL, params={"q": text[:450], "langpair": "en|ar"}, timeout=TIMEOUT)
    r.raise_for_status()
    data = r.json() or {}
    out = ((data.get("responseData") or {}).get("translatedText") or "").strip()
    if data.get("responseStatus") not in (200, "200") or not out or "MYMEMORY WARNING" in out.upper():
        raise RuntimeError("mymemory unavailable")
    return out


def _claude(items, sym):
    import ai
    if not ai.enabled():
        return None
    heads = [it.get("headline", "") for it in items]
    prompt = (f"ترجم عناوين الأخبار هذي عن سهم {sym} للعربي بالعامية السعودية البسيطة (مو ترجمة حرفية)، "
              "ولكل عنوان اكتب سطر واحد قصير (أقل من 10 كلمات) يشرح وش صار، وحدد أثره على السهم: "
              "positive أو negative أو neutral. لا تستخدم أي كلمة إنجليزية إلا رمز السهم. "
              'رجّع JSON فقط بالشكل: [{"title": "...", "meaning": "...", "mood": "positive"}] بنفس ترتيب العناوين.\n'
              + json.dumps(heads, ensure_ascii=False))
    try:
        resp = ai._get_client().beta.messages.create(
            model=ai.MODEL, max_tokens=2000, betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            output_config={"effort": "low"}, messages=[{"role": "user", "content": prompt}])
        text = "".join(b.text for b in resp.content if b.type == "text")
        data = json.loads(text[text.index("["): text.rindex("]") + 1])
        if len(data) != len(items):
            return None
        mood = {"positive": 1, "negative": -1, "neutral": 0}
        return [{"title": d.get("title", ""), "meaning": d.get("meaning", ""),
                 "direction": mood.get(str(d.get("mood", "")).lower(), 0)} for d in data]
    except Exception as e:
        print(f"translate: claude failed: {type(e).__name__}")
        return None


def arabic_items(items, sym):
    """[{title, meaning, direction}] in Arabic for each news item (same order)."""
    keep = {sym}
    todo = [it for it in items if it.get("headline") not in _cache]
    if todo:
        claude = _claude(todo, sym)
        for i, it in enumerate(todo):
            head = it.get("headline", "")
            ar, direction, _ = news.classify(head)
            if claude:
                c = claude[i]
                res = {"title": c["title"], "meaning": c["meaning"], "direction": c["direction"]}
            else:
                try:
                    title = _mymemory(head)
                except Exception as e:
                    print(f"translate: mymemory failed: {type(e).__name__}")
                    title = ""
                res = {"title": title, "meaning": f"يعني {company_ar(sym) or 'الشركة'} {ar}" if ar
                       else "خبر عام عن الشركة", "direction": direction}
            with _lock:
                _cache[head] = res
    out = []
    for it in items:
        head = it.get("headline", "")
        res = dict(_cache.get(head) or {})
        ar, direction, _ = news.classify(head)
        title = arabic_only(res.get("title", ""), keep)
        if len(title) < 6:  # translation missing or became empty after cleanup
            title = f"{company_ar(sym) or 'الشركة'} {ar}" if ar else f"خبر جديد عن {company_ar(sym) or 'الشركة'}"
        meaning = arabic_only(res.get("meaning", ""), keep) or "خبر عام عن الشركة"
        out.append({"title": title, "meaning": meaning, "direction": res.get("direction", direction)})
    return out


def arabic_title(item, sym):
    return arabic_items([item], sym)[0]["title"]
