"""Arabic for news messages, free and without any key:

  1. MyMemory free API (https://api.mymemory.translated.net/get?q=...&langpair=en|ar)
  2. Google Translate free endpoint (translate.googleapis.com, client=gtx) if MyMemory fails
  3. Both fail: the English headline is shown as is, with the mood in Arabic. The bot never stops.

The one-line meaning and the mood come from news.classify. Translated text has known English names
mapped to Arabic. A service that answers «too many requests» is skipped for 30 minutes.
Results are cached per headline.
"""
import re
import threading

import requests

import news

import time

MYMEMORY_URL = "https://api.mymemory.translated.net/get"
GOOGLE_URL = "https://translate.googleapis.com/translate_a/single"
COOLDOWN = 1800
_down_until = {}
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


def _check(name, r):
    if r.status_code == 429:
        _down_until[name] = time.time() + COOLDOWN
    r.raise_for_status()


def _mymemory(text):
    r = requests.get(MYMEMORY_URL, params={"q": text[:450], "langpair": "en|ar"}, timeout=TIMEOUT)
    _check("mymemory", r)
    data = r.json() or {}
    out = ((data.get("responseData") or {}).get("translatedText") or "").strip()
    if str(data.get("responseStatus")) == "429" or "MYMEMORY WARNING" in out.upper():
        _down_until["mymemory"] = time.time() + COOLDOWN
        raise RuntimeError("mymemory quota")
    if str(data.get("responseStatus")) != "200" or not out:
        raise RuntimeError("mymemory unavailable")
    return out


def _google(text):
    r = requests.get(GOOGLE_URL, params={"client": "gtx", "sl": "en", "tl": "ar", "dt": "t", "q": text[:450]},
                     timeout=TIMEOUT, headers={"User-Agent": "Mozilla/5.0"})
    _check("google", r)
    data = r.json()
    out = "".join(part[0] for part in (data[0] or []) if part and part[0]).strip()
    if not out:
        raise RuntimeError("google empty")
    return out


def translate_text(text):
    """MyMemory -> Google Translate -> None. Never raises."""
    for name, fn in (("mymemory", _mymemory), ("google", _google)):
        if _down_until.get(name, 0) > time.time():
            continue
        try:
            out = fn(text)
            if re.search(r"[\u0600-\u06FF]", out):  # really Arabic
                return out
        except Exception as e:
            print(f"translate: {name} failed: {type(e).__name__}")
    return None


def arabic_items(items, sym):
    """[{title, meaning, direction, translated}] for each news item (same order)."""
    keep = {sym}
    out = []
    for it in items:
        head = it.get("headline", "")
        with _lock:
            title_ar = _cache.get(head)
        if title_ar is None:
            title_ar = translate_text(head) or ""
            if title_ar:
                with _lock:
                    _cache[head] = title_ar
        ar, direction, _ = news.classify(head)
        title = arabic_only(title_ar, keep) if title_ar else ""
        translated = len(title) >= 6
        if not translated:
            title = head  # translation failed: the English headline as is (mood stays Arabic)
        meaning = f"يعني {company_ar(sym) or 'الشركة'} {ar}" if ar else "خبر عام عن الشركة"
        out.append({"title": title, "meaning": meaning, "direction": direction, "translated": translated})
    return out


def arabic_title(item, sym):
    return arabic_items([item], sym)[0]["title"]
