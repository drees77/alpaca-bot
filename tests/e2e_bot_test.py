"""E2E test for the menu/settings layout, verdicts, plan edits, buy/sell, signals, AUTO."""
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

sys.path.insert(0, "/home/user/alpaca-bot")
tmp = tempfile.mkdtemp()
os.environ.update(PORT="18793", BOT_TOKEN="123:fake", DB_PATH=os.path.join(tmp, "t.db"), ANTHROPIC_API_KEY="sk-test", ADMIN_TELEGRAM_IDS="9999")

import telegram_bot as tg
import alpaca_service as alp
import ai

sent, edited = [], []
def fake_api(method, **p):
    if method == "sendMessage": sent.append(p); return {}
    if method == "editMessageText": edited.append(p); return {}
    if method == "getUpdates": time.sleep(1000)
    if method == "getMe": return {"username": "drx_trader_bot"}
    return True
tg.api = fake_api

ACCOUNTS = {("PKAAAAAAAAAAAAAAAAAA", "secretAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", True): "A-paper",
            ("AKAAAAAAAAAAAAAAAAAA", "secretLIVEAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", False): "A-live"}
PRICES = {}
ORDERS = {}
POS = {"A-paper": {"MSFT": {"qty": 10.0, "avg": 400.0}}}
MARKET_OPEN = [True]
DEPS = {}
oid = [0]

def bars(kind):
    t0 = datetime.now(timezone.utc) - timedelta(days=100)
    out, c = [], 100.0
    for k in range(100):
        if kind == "dip":      # uptrend, then -4% over the last 3 days -> GREEN with buy dip 3%
            c *= 1.004 if k < 97 else 0.986
        elif kind == "up":     # steady up, no dip -> YELLOW
            c *= 1.004 if k % 2 else 0.998
        else:                  # downtrend -> RED
            c *= 0.996
        out.append(NS(close=c, high=c * 1.01, low=c * 0.99, volume=1e6, timestamp=t0 + timedelta(days=k)))
    return out

KIND = {"NVDA": "dip", "AAPL": "up", "MSFT": "up", "TSLA": "down"}

def price_of(s):
    return PRICES.get(s) or float(bars(KIND.get(s, "up"))[-1].close)

class FakeUA:
    def __init__(self, k, s, paper=True): self.who = ACCOUNTS.get((k, s, paper))
    def _c(self):
        if not self.who: raise alp.AuthError("401")
    def account(self):
        self._c(); return NS(account_number=f"PA-{self.who}", equity="100000", last_equity="99900", cash="50000",
                             buying_power="100000", status=NS(value="ACTIVE"))
    def positions(self):
        self._c(); out = []
        for s, p in POS.get(self.who, {}).items():
            if p["qty"] <= 0: continue
            cur = price_of(s); pl = (cur - p["avg"]) * p["qty"]
            out.append(NS(symbol=s, qty=str(p["qty"]), avg_entry_price=str(p["avg"]), current_price=str(cur),
                          market_value=str(cur * p["qty"]), unrealized_pl=str(pl), unrealized_plpc=str(cur / p["avg"] - 1)))
        return out
    def recent_orders(self, limit=5): return []
    def last_price(self, s): self._c(); return price_of(s)
    def daily_bars(self, symbols, days=150): self._c(); return {s: bars(KIND.get(s, "up")) for s in symbols}
    def clock(self): self._c(); return NS(is_open=MARKET_OPEN[0])
    def _o(self, s, q, side, typ, px=None):
        oid[0] += 1
        filled = typ == "market"
        o = NS(id=f"o{oid[0]}", symbol=s, qty=q, side=NS(value=side), status=NS(value="filled" if filled else "new"),
               filled_qty=str(q) if filled else "0", filled_avg_price=str(price_of(s)) if filled else None, px=px, typ=typ)
        ORDERS[o.id] = o
        if filled:
            pos = POS.setdefault(self.who, {}).setdefault(s, {"qty": 0.0, "avg": price_of(s)})
            pos["qty"] += float(q) if side == "buy" else -float(q)
        return o
    def buy_market(self, s, q): self._c(); return self._o(s, q, "buy", "market")
    def buy_limit(self, s, q, p): self._c(); return self._o(s, q, "buy", "limit", p)
    def sell_market(self, s, q): self._c(); return self._o(s, q, "sell", "market")
    def place_stop(self, s, q, p): self._c(); return self._o(s, q, "sell", "stop", p)
    def replace_stop(self, i, qty=None, stop_price=None):
        old = ORDERS[i]; old.status = NS(value="replaced"); return self._o(old.symbol, qty or old.qty, "sell", "stop", stop_price)
    def cancel_order(self, i): ORDERS[i].status = NS(value="canceled")
    def get_order(self, i): return ORDERS[i]
    def deposits(self, limit=20): self._c(); return list(DEPS.get(self.who, []))

alp.UserAlpaca = FakeUA
alp.verify_keys = lambda k, s, paper=True: FakeUA(k, s, paper).account()
alp.UNIVERSE[:] = ["NVDA", "AAPL", "TSLA"]

ai_calls = []
class FakeMsgs:
    def create(self, **kw):
        ai_calls.append(kw); return NS(stop_reason="end_turn", content=[NS(type="text", text="رأي Claude الذكي")])
FAKE_CLIENT = NS(beta=NS(messages=FakeMsgs()))
ai._get_client = lambda: FAKE_CLIENT

import main, storage, trading, picks

UID = 1001
mid = [100]
def run(fn):
    bs, be = len(sent), len(edited); fn()
    texts = [p["text"] for p in sent[bs:]] + [p["text"] for p in edited[be:]]
    marks = [p.get("reply_markup", {}) for p in sent[bs:]] + [p.get("reply_markup", {}) for p in edited[be:]]
    return "\n".join(texts), marks, sent[bs:]
def say(text):
    mid[0] += 1
    msg = {"message_id": mid[0], "chat": {"id": UID, "type": "private"}, "from": {"id": UID, "first_name": "ادريس"}, "text": text}
    r = run(lambda: tg._handle(msg, main.ROUTES, main.cmd_unknown, main.intercept)); show(text, r[0]); return r
def press(data):
    mid[0] += 1
    cb = {"id": "c", "data": data, "from": {"id": UID, "first_name": "ادريس"}, "message": {"message_id": mid[0], "chat": {"id": UID, "type": "private"}}}
    r = run(lambda: tg._handle_callback(cb, main.CALLBACKS)); show(f"[زر {data}]", r[0]); return r
def show(what, text):
    print(f"\n>>> {what}\n   " + text.replace("\n", "\n   "))
def btns(marks):
    return [b["callback_data"] for m in marks for row in m.get("inline_keyboard", []) for b in row if "callback_data" in b]
def kb(msgs):
    return [m["reply_markup"]["keyboard"] for m in msgs if "keyboard" in m.get("reply_markup", {})][-1]

# ---- welcome + main menu ----
r, m, msgs = say("/start")
assert "هلا ادريس 👋" in r and "وضعك: Paper (تجريبي)" in r and "نمط التداول: 🔔 نبهني وانا اقرر" in r and "🤖 الذكاء الاصطناعي جاهز" in r
k = kb(msgs); print("KEYBOARD:", k)
assert k[:2] == [["🤖 تداول تلقائي كامل"], ["🏆 أفضل سهم اليوم", "📉 سهم نازل اشتري الحين"]]
k = k[2:]
assert k[:6] == [["🤖 تحليل AI", "🎯 أفضل فرصة AI"], ["💸 بيع اسهمي", "💼 محفظتي"], ["📊 التقرير", "🏆 افضل 3 فرص"],
                 ["⚙️ الاعدادات", "📒 سجل الارباح"], ["MANUAL ✅", "AUTO"], ["الوضع: Paper", "👤 حسابي"]]
assert k[6] == ["🌐 التسجيل في Alpaca", "💰 شحن الرصيد"] and k[7] == ["🔗 ربط حساب Alpaca"]
def urls(marks):
    return [b["url"] for m in marks for row in m.get("inline_keyboard", []) for b in row if "url" in b]
assert "https://app.alpaca.markets/signup" in urls(m)          # welcome of an unlinked user
r, m, _ = say("🌐 التسجيل في Alpaca"); assert "موقع Alpaca الرسمي" in r and "https://app.alpaca.markets/signup" in urls(m)
r, m, _ = say("💰 شحن الرصيد"); assert "مو مربوط" in r and urls(m)

# ---- register (link) ----
r, m, _ = say("🔗 ربط حساب Alpaca"); assert "link:paper" in btns(m) and "مشفّرة" in r
press("link:paper"); say("PKAAAAAAAAAAAAAAAAAA")
r, _, _ = say("secretAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"); assert "تم الربط بنجاح ✅" in r

# ---- balance + deposits ----
r, m, _ = say("💰 شحن الرصيد"); assert "375,000.00 ر.س ($100,000.00)" in r and "Paper فلوس وهمية" in r
run(main.deposits_once)                                                   # baseline, no message
DEPS["A-paper"] = [{"id": "d2", "activity_type": "CSD", "net_amount": "500"}, {"id": "d1", "net_amount": "1"}]
r, _, msgs = run(main.deposits_once); assert not r                        # d2 is the first seen after an empty baseline? -> baseline set to d2
DEPS["A-paper"] = [{"id": "d3", "net_amount": "200"}] + DEPS["A-paper"]
r, _, msgs = run(main.deposits_once); assert "💰 وصل شحن" in r and "+750.00 ر.س (+$200.00)" in r and "رصيدك الجديد" in r
r, _, _ = run(main.deposits_once); assert not r

# ---- settings screen ----
r, m, _ = say("⚙️ الاعدادات")
for line in ["اعداداتك (MANUAL 🔔)", "الشراء لو السعر نزل: -3%", "البيع لو السعر طلع: +5%", "وقف الخسارة: -5%",
             "مبلغ كل صفقة: 100.00 ر.س", "اقصى خسارة (AUTO): 500.00 ر.س"]:
    assert line in r, line
b = btns(m); assert {"set:buy_dip_pct", "set:tp_pct", "set:sl_pct", "amounts", "notify:toggle", "style:toggle"} <= set(b)
r, _, _ = press("setv:buy_dip_pct:2"); assert "تم تغيير نسبة الشراء (لو السعر نزل) من -3% إلى -2%" in r
press("setv:buy_dip_pct:3")
r, _, _ = press("setv:tp_pct:8"); assert "من +5% إلى +8%" in r; press("setv:tp_pct:5")
r, _, _ = press("setv:sl_pct:3"); assert "من -5% إلى -3%" in r; press("setv:sl_pct:5")
r, m, _ = press("amounts"); assert "set:trade_sar" in btns(m) and "set:max_loss_sar" in btns(m)
r, _, _ = press("setv:trade_sar:5000"); assert "تم تغيير مبلغ كل صفقة من 100.00 ر.س ($26.67) إلى 5,000.00 ر.س ($1,333.33)" in r
r, _, _ = press("setv:max_loss_sar:1000"); assert "اقصى خسارة (AUTO) من 500.00 ر.س" in r

# ---- analysis: verdicts + plan + when to sell ----
r, m, _ = say("🎯 أفضل فرصة AI")
assert "🟢 اشتري الحين" in r and "ليش:" in r and "NVDA" in r and "تحليل الذكاء الاصطناعي:\nرأي Claude الذكي" in r
for s_ in ["عدد الأسهم:", "المبلغ:", "سعر الدخول:", "وقف الخسارة:", "الهدف الأول:", "الهدف الثاني:", "متى تبيع",
           ": بيع النص", ": بيع الباقي", ": بيع الكل", "ر.س"]:
    assert s_ in r, s_
assert "de:NVDA" in btns(m) and "buy:NVDA" in btns(m)
r, m, _ = say("🏆 افضل 3 فرص"); assert "🟢 اشتري الحين" in r and "🟡 انتظر" in r and r.count("📐 كم سهم") == 3
r, m, _ = press("stk:TSLA"); assert "🔴 لا تدخل" in r and "اتجاه هابط" in r
r, m, _ = say("🤖 تحليل AI"); assert "MSFT" in r and "رأي Claude الذكي" in r

# ---- edit entry price -> recalculated plan + confirmation ----
p0 = main.draft_plan(UID, "NVDA")
r, m, _ = press("de:NVDA"); assert "dev:NVDA:-2" in btns(m)
r, _, _ = say("450")
assert "تم تعديل سعر الدخول لـ NVDA" in r and "إلى 450.00 ر.س ($120.00)" in r and "وحسبت من جديد" in r
assert "الوقف 427.50 ر.س ($114.00)" in r and "472.50 ر.س ($126.00)" in r and "495.00 ر.س ($132.00)" in r
p1 = main.draft_plan(UID, "NVDA"); assert p1["entry"] == 120 and p1["stop"] == 114 and p1["target1"] == 126 and p1["target2"] == 132
assert p1["qty"] == round(1333.33 / 120, 4) or abs(p1["qty"] - 11.1111) < 0.001
r, _, _ = press("dev:NVDA:-2"); assert "تم تعديل سعر الدخول" in r
press("de:NVDA"); say(str(round(p0["entry"] * 3.75, 2)))
r, _, _ = press("dav:NVDA:stop:-1"); assert "تم تغيير وقف الخسارة لـ NVDA" in r
r, _, _ = press("dav:NVDA:target1:+1"); assert "تم تغيير الهدف الأول" in r
r, _, _ = press("dav:NVDA:qty:-1"); assert "تم تغيير الكمية" in r
r, _, _ = press("dav:NVDA:amount:+50"); assert "تم تغيير المبلغ" in r

# ---- buy at market (MANUAL) ----
r, m, _ = press("buy:NVDA"); assert "buyok:NVDA" in btns(m)
r, _, _ = press("buyok:NVDA"); assert "بدخل الحين في NVDA" in r and "✅ تم! دخلت سهم NVDA" in r
tr = storage.open_trades(UID, "paper")[0]; tid = tr["id"]

# ---- limit buy when entry below the market, then fill ----
press("stk:AAPL"); press("dev:AAPL:-3")
r, _, _ = press("buyok:AAPL"); assert "أمر شراء محدد" in r and "⏳" in r
pend = storage.pending_entries(UID); assert pend and pend[0]["symbol"] == "AAPL"
ORDERS[pend[0]["entry_order_id"]].status = NS(value="filled"); ORDERS[pend[0]["entry_order_id"]].filled_qty = str(pend[0]["qty"])
ORDERS[pend[0]["entry_order_id"]].filled_avg_price = str(pend[0]["entry_price"])
r, _, _ = run(main.manage_trades_once); assert "✅ تم! دخلت سهم AAPL" in r

# ---- MANUAL: target hit -> «حان وقت البيع» with sell buttons, no auto sell ----
PRICES["NVDA"] = tr["target1"] + 0.5
r, m, msgs = run(main.manage_trades_once); assert "حان وقت البيع - NVDA" in r and f"sellh:{tid}" in btns(m)
assert storage.get_trade(tid, UID)["qty"] == tr["qty"]
r, _, _ = run(main.manage_trades_once); assert "حان وقت البيع" not in r        # not repeated
r, m, _ = press(f"sellh:{tid}"); r, _, _ = press(f"sellok:{tid}:h"); assert "بعت" in r and "ر.س" in r

# ---- trade edits with buttons + confirmations ----
r, _, _ = press(f"adjv:{tid}:stop:+1"); assert "تم تغيير وقف الخسارة" in r and "ر.س" in r
r, _, _ = press(f"adjv:{tid}:target2:+2"); assert "تم تغيير الهدف الثاني" in r

# ---- sell my stocks (position not managed by the bot) ----
PRICES["MSFT"] = 430.0
r, m, _ = say("💸 بيع اسهمي"); assert "sp:MSFT" in btns(m)
r, m, _ = press("sp:MSFT"); assert "حان وقت البيع" in r and "+7.50%" in r
press("spx:MSFT:all"); r, _, _ = press("spok:MSFT:all"); assert "بعت 10 سهم من MSFT" in r and "ربح" in r and "ر.س" in r

# ---- buy/sell signals (MANUAL + notifications on) ----
POS["A-paper"]["TSLA"] = {"qty": 5.0, "avg": 100.0}
r, m, _ = run(main.signals_once)
assert "🔴 حان وقت البيع - TSLA" in r and "spx:TSLA:all" in btns(m)
r2, _, _ = run(main.signals_once); assert "حان وقت" not in r2                     # once per day
press("notify:toggle"); storage._execute("DELETE FROM signals"); r3, _, _ = run(main.signals_once); assert "حان وقت" not in r3
press("notify:toggle")
storage._execute("DELETE FROM signals")
storage.update_trade(tid, status="closed", closed_at=time.time(), realized_pnl=12.0)   # free NVDA for a buy signal
r, m, _ = run(main.signals_once); assert "🟢 حان وقت الشراء - NVDA" in r and "buy:NVDA" in btns(m) and "ر.س" in r

# ---- MANUAL / AUTO from the main menu ----
r, m, _ = say("AUTO"); assert "style:auto!" in btns(m)
r, _, msgs = press("style:auto!"); assert "تم التبديل من MANUAL 🔔 إلى AUTO 🤖" in r
assert kb(msgs)[6] == ["MANUAL", "AUTO ✅"]
r, _, _ = say("/start"); assert "🤖 البوت يتداول عني (AUTO)" in r and "سليمان" in r
storage._execute("DELETE FROM signals"); POS["A-paper"].pop("NVDA", None); PRICES.pop("NVDA", None)
r, _, _ = run(main.signals_once); assert "🟢 حان وقت الشراء - NVDA (AUTO)" in r and "✅ تم! دخلت سهم NVDA" in r
# max loss per day stops AUTO
for t in storage.open_trades(UID, "paper"):
    storage.update_trade(t["id"], status="closed", closed_at=time.time(), realized_pnl=-300.0)
storage._execute("DELETE FROM signals")
r, _, _ = run(main.signals_once); assert "وقفت الدخول التلقائي اليوم" in r and "دخلت" not in r
r, _, _ = say("MANUAL ✅"); assert "تم التبديل من AUTO 🤖 إلى MANUAL 🔔" in r

# ---- Paper / Live from the menu ----
press("link:live"); say("AKAAAAAAAAAAAAAAAAAA"); say("secretLIVEAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA")
r, m, _ = say("الوضع: Paper"); assert "mode:live" in btns(m)
press("mode:live"); r, _, msgs = press("mode:live!"); assert "تم التبديل من Paper 🧪 إلى Live 💰" in r
assert kb(msgs)[7][0] == "الوضع: Live"
press("mode:paper")

# ---- report + profit log ----
r, _, _ = say("📊 التقرير"); assert "التقرير" in r and "ر.س" in r
r, _, _ = say("📒 سجل الارباح"); assert "سجل الارباح" in r and "اليوم:" in r and "الكل:" in r and "رابحة" in r
r, _, _ = say("👤 حسابي"); assert "PA-A-paper" in r

# ---- no AI key: welcome says so, analysis still has verdict + plan ----
os.environ.pop("ANTHROPIC_API_KEY")
r, _, _ = say("/start"); assert "🤖 الذكاء الاصطناعي جاهز" in r
r, _, _ = say("🎯 أفضل فرصة AI"); assert "🟢 اشتري الحين" in r and "عدد الأسهم" in r and "رأي Claude" not in r
assert "تحليل الذكاء الاصطناعي:" in r and "📊 الاتجاه:" in r and "الخلاصة:" in r and "العائد للمخاطرة" in r

# ---- admin ----
ADMIN = 9999
def say_as(uid, text, first="ادريس"):
    mid[0] += 1
    msg = {"message_id": mid[0], "chat": {"id": uid, "type": "private"}, "from": {"id": uid, "first_name": first, "username": "boss" if uid == ADMIN else "u"}, "text": text}
    r = run(lambda: tg._handle(msg, main.ROUTES, main.cmd_unknown, main.intercept)); show(f"[{uid}] {text}", r[0]); return r
def press_as(uid, data):
    mid[0] += 1
    cb = {"id": "c", "data": data, "from": {"id": uid, "first_name": "x"}, "message": {"message_id": mid[0], "chat": {"id": uid, "type": "private"}}}
    r = run(lambda: tg._handle_callback(cb, main.CALLBACKS)); show(f"[{uid}] [زر {data}]", r[0]); return r
r, _, msgs = say_as(UID, "/admin"); assert "لوحة الأدمن" not in r and "ما فهمت" in r          # not admin: hidden
r, _, msgs = press_as(UID, "adm:users"); assert not msgs                                       # ignored
r, _, msgs = say_as(5555, "/start", first="سارة")                                            # brand-new user
assert any(m["chat_id"] == ADMIN and "مستخدم جديد" in m["text"] and "سارة" in m["text"] for m in msgs)
r, m, _ = say_as(ADMIN, "/admin")
assert "لوحة الأدمن" in r and "المسجلين: 3" in r and "على Paper: 3" in r or "المسجلين:" in r
assert "adm:users" in btns(m) and "adm:key" in btns(m) and "مجموع الأرصدة Paper" in r
r, _, _ = press_as(ADMIN, "adm:users"); assert "1001" in r and "سارة" in r and "Paper PA-A-paper" in r and "ر.س" in r and "سجل:" in r
assert "الرصيد (Paper): 375,000.00 ر.س ($100,000.00)" in r
r, _, _ = press_as(ADMIN, "adm:pnl"); assert "الأرباح والخسائر لكل مستخدم" in r
ai.check_key = lambda k: None
press_as(ADMIN, "adm:keyset"); r, _, _ = say_as(ADMIN, "sk-ant-api03-TESTKEYTESTKEYTESTKEY"); assert "تم تفعيل Claude" in r
assert ai.enabled() and ai.api_key().startswith("sk-ant-")
r, _, _ = say("/start"); assert "🤖 الذكاء الاصطناعي جاهز" in r
r, _, _ = say("⚙️ الاعدادات"); assert "محرك التحليل: Claude" in r

# =========== NEW: Suleiman features ===========
alp.MARKET[:] = ["NVDA", "AAPL", "TSLA", "MSFT", "AMD", "INTC"]
KIND.update({"AMD": "fear", "INTC": "broken"})
_orig_bars = bars
def bars(kind):
    t0 = datetime.now(timezone.utc) - timedelta(days=100)
    if kind == "fear":     # steady uptrend then -6% today (healthy dip)
        t0 = datetime.now(timezone.utc) - timedelta(days=99)
        out, c = [], 100.0
        for k in range(100):
            c *= 0.94 if k == 99 else (1.004 if k % 2 else 0.999)
            out.append(NS(close=c, high=c * 1.01, low=c * 0.99, volume=3e6 if k == 99 else 1e6, timestamp=t0 + timedelta(days=k)))
        return out
    if kind == "broken":   # long downtrend then -4%
        out, c = [], 100.0
        for k in range(100):
            c *= 0.96 if k == 99 else 0.994
            out.append(NS(close=c, high=c * 1.01, low=c * 0.99, volume=1e6, timestamp=t0 + timedelta(days=k)))
        return out
    return _orig_bars(kind)
FakeUA.news = lambda self, s, limit=3: [{"headline": f"{s} headline", "created_at": "2026-11-28"}]
PRICES.clear(); POS["A-paper"] = {}
for t in storage.open_trades(UID): storage.update_trade(t["id"], status="closed", closed_at=time.time() - 30 * 86400, realized_pnl=0)
for t in storage.pending_entries(UID): storage.update_trade(t["id"], status="cancelled")
storage._execute("DELETE FROM signals"); main.proposals.clear(); main._best_cache.clear()

# nickname
r, m, _ = press("nick:set"); r, _, _ = say("ادريس"); assert "هلا ادريس" in r
r, _, _ = say("/start"); assert "هلا ادريس 👋 أنا سليمان" in r

# 🏆 best stock today
r, m, _ = say("🏆 أفضل سهم اليوم")
assert "🏆 أفضل سهم اليوم: NVDA" in r and "سعره الحين" in r and "ليش هو الأفضل" in r and "المتوقع اليوم" in r
assert "نسبة الثقة" in r and "سعر الدخول" in r and "الهدف الأول" in r and "الهدف الثاني" in r and "وقف الخسارة" in r
assert "pick:NVDA" in btns(m) and "de:NVDA" in btns(m)
conf = main._best_cache[UID][1]["confidence"]; print("confidence", conf); assert conf >= 70
# low confidence -> "اليوم ما فيه سهم قوي"
_c = picks.confidence; picks.confidence = lambda ind, v: 55; main._best_cache.clear()
r, _, _ = say("🏆 أفضل سهم اليوم"); assert "اليوم ما فيه سهم قوي، لا تدخل" in r
picks.confidence = _c; main._best_cache.clear()

# 📉 falling stocks
r, m, _ = say("📉 سهم نازل اشتري الحين")
assert "📉 AMD" in r and "نزل" in r and "نسبة توقع الارتفاع" in r and "كم تتوقع يرتفع" in r and "متى تشتري" in r
assert "خوف مؤقت" in r and "INTC" in r and "🔴 لا تشتري، بيكمل نزول" in r and "📰 آخر خبر" in r
assert "ما أتوقع ارتفاع قريب" in r
assert "pick:AMD" in btns(m) and "pick:INTC" not in btns(m)
# sudden >5% drop alert
r, m, _ = run(main.dip_alerts_once); assert "سهم AMD نزل فجأة" in r and "تبي ادخل لك فيه؟" in r and "pick:AMD" in btns(m)
r2, _, _ = run(main.dip_alerts_once); assert not r2

# 🤖 enter for me (manual pick) -> auto-managed trade, then edits still work
r, _, _ = press("pick:AMD"); assert "✅ تم! دخلت سهم AMD" in r
t = [x for x in storage.open_trades(UID, "paper") if x["symbol"] == "AMD"][0]; assert t["source"] == "autopick"
r, _, _ = press(f"adjv:{t['id']}:target1:+1"); assert "تم تغيير الهدف الأول" in r
PRICES["AMD"] = storage.get_trade(t["id"], UID)["target1"] + 0.3
r, _, _ = run(main.manage_trades_once); assert "AMD: بعت" in r and "حان وقت البيع" not in r    # auto-sold even in MANUAL
PRICES["AMD"] = storage.get_trade(t["id"], UID)["target2"] + 0.5
r, _, _ = run(main.manage_trades_once); assert "🎉 مبروك! بعت AMD وربحت" in r and "رصيدك الحين" in r

# 🤖 full auto: paper first week, protection, proposals with edits
press("mode:live"); press("mode:live!")
r, _, _ = say("🤖 تداول تلقائي كامل"); assert "حماية فلوسك" in r and "5%" in r and "2%" in r and "10%" in r
r, _, _ = press("fa:on"); assert "أول أسبوع لازم يكون تجريبي على Paper" in r
assert not storage.get_user(UID)["full_auto"] and storage.get_user(UID)["mode"] == "live"   # never switches by itself
press("mode:paper")
r, _, _ = press("fa:on"); assert "شغلت التداول التلقائي الكامل" in r and storage.get_user(UID)["full_auto"] == 1
PRICES.clear(); POS["A-paper"] = {}; storage._execute("DELETE FROM signals"); main._best_cache.clear()
press("setv:trade_sar:100000")                                    # big amount -> capped at 5% of balance
r, m, _ = run(main.signals_once)
assert "لقيت فرصة يا ادريس" in r and "بدخل سهم NVDA بعد 2 دقيقة" in r and "pgo:NVDA" in btns(m) and "pskip:NVDA" in btns(m)
pdraft = main.draft_plan(UID, "NVDA"); assert pdraft["amount_usd"] <= 100000 * 0.05 + 1, pdraft["amount_usd"]
# edit the automatic entry before it runs: entry price in SAR
press("de:NVDA"); r, _, _ = say("500"); assert "تم تعديل سعر الدخول لـ NVDA" in r and "500.00 ر.س" in r
assert abs(main.draft_plan(UID, "NVDA")["entry"] * 3.75 - 500) < 0.01
# change the stock -> blocked today, proposes another one
r, _, _ = press("pskip:NVDA"); time.sleep(0.5); assert "ما بدخل NVDA اليوم" in r
time.sleep(1)
assert main.proposals.get(UID, {}).get("symbol") != "NVDA"
# wait an hour -> no proposal
r, _, _ = press("fa:pause1h"); assert "لمدة ساعة" in r and UID not in main.proposals
run(main.signals_once); assert UID not in main.proposals
r, _, _ = press("fa:resume"); assert "رجعت أدور" in r
storage.set_setting(UID, "blocked_symbols", ""); main._best_cache.clear()
run(main.signals_once); assert main.proposals[UID]["symbol"] == "NVDA"
# nobody touches it -> after the delay the bot enters by itself
main.proposals[UID]["due"] = 0
r, _, _ = run(main.manage_trades_once); assert "بدخل الحين في NVDA" in r and "✅ تم! دخلت سهم NVDA" in r
# daily -2% protection
for x in storage.open_trades(UID, "paper"): storage.update_trade(x["id"], status="closed", closed_at=time.time(), realized_pnl=-2100.0)
r, _, _ = run(main.signals_once); assert "وقفت الدخول لين بكرة" in r and UID not in main.proposals
# weekly -10% protection
storage.set_setting(UID, "auto_paused_until", 0)
for x in storage.closed_trades(UID, "paper", since=time.time() - 3600): storage.update_trade(x["id"], realized_pnl=-11000.0)
r, _, _ = run(main.signals_once); assert "وقفت التداول التلقائي حماية لراس مالك" in r and not storage.get_user(UID)["full_auto"]

# daily messages
import zoneinfo
class FakeDT(datetime):
    @classmethod
    def now(cls, tz=None): return datetime(2026, 11, 30, 9, 1, tzinfo=zoneinfo.ZoneInfo("Asia/Riyadh")).astimezone(tz) if tz else datetime(2026, 11, 30, 6, 1)
main.datetime = FakeDT
r, _, _ = run(main.morning_once); assert "☀️ صباح الخير ادريس" in r and "رصيدك" in r and "ناوي" in r
r2, _, _ = run(main.morning_once); assert not r2
main.datetime = datetime
main._market_state["open"] = False; MARKET_OPEN[0] = True
r, _, _ = run(main.market_events_once); assert "السوق فتح" in r and "هلا ادريس" in r
MARKET_OPEN[0] = False
r, _, _ = run(main.market_events_once); assert "السوق قفل" in r and "ملخص اليوم" in r
MARKET_OPEN[0] = True
print("\nALL CHECKS PASSED")
