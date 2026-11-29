"""Claude-written analysis on top of real Alpaca numbers.

The numbers (prices, returns, RSI, positions) always come from the user's own
Alpaca data. Claude turns them into a recommendation. If ANTHROPIC_API_KEY is
not set, callers fall back to a numeric summary and say that AI is off.
"""
import json
import os

import anthropic

MODEL = "claude-opus-5-5"

SYSTEM = (
    "أنت محلل أسهم داخل بوت تيليجرام اسمه Dr7. تكتب بالعربي باختصار ووضوح.\n"
    "تعتمد فقط على الأرقام اللي تجيك في الرسالة (بيانات حقيقية من Alpaca: أسعار إغلاق يومية، "
    "عوائد، SMA، RSI، تذبذب، مراكز المستخدم). لا تخترع أسعار أو أخبار أو أرقام مو موجودة.\n"
    "اكتب نص عادي بدون Markdown (بدون ** أو #)، واستخدم إيموجي قليلة للعناوين.\n"
    "خل الرد أقل من 1200 حرف. اختم بسطر: ⚠️ هذا تحليل آلي مو نصيحة مالية."
)


def enabled():
    return bool((os.environ.get("ANTHROPIC_API_KEY") or "").strip())


_client = None


def _get_client():
    global _client
    if _client is None:
        _client = anthropic.Anthropic(timeout=120.0, max_retries=2)
    return _client


class AIError(Exception):
    pass


def ask(task, data):
    """Send the task + real data to Claude and return the text reply."""
    prompt = f"{task}\n\nالبيانات (JSON):\n{json.dumps(data, ensure_ascii=False, default=str)}"
    try:
        response = _get_client().beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": "medium"},
            system=SYSTEM,
            messages=[{"role": "user", "content": prompt}],
        )
    except anthropic.AuthenticationError as e:
        raise AIError("مفتاح ANTHROPIC_API_KEY غير صحيح") from e
    except anthropic.PermissionDeniedError as e:
        raise AIError("مفتاح ANTHROPIC_API_KEY ما عنده صلاحية على هذا الموديل") from e
    except anthropic.RateLimitError as e:
        raise AIError("خدمة الـ AI مشغولة الحين، جرب بعد دقيقة") from e
    except anthropic.APIStatusError as e:
        raise AIError(f"خطأ من خدمة الـ AI ({e.status_code})") from e
    except anthropic.APIConnectionError as e:
        raise AIError("ما قدرت أتصل بخدمة الـ AI") from e

    if response.stop_reason == "refusal":
        raise AIError("خدمة الـ AI رفضت هذا الطلب")
    text = "".join(b.text for b in response.content if b.type == "text").strip()
    if not text:
        raise AIError("خدمة الـ AI رجعت رد فاضي")
    return text
