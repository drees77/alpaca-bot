"""Opening, managing and closing trades for one user with that user's own keys.

Each trade:
  - entry: market buy (or a limit buy when the user set an entry price below the market)
  - stop: GTC stop order at Alpaca for whole shares; for fractional shares the bot watches the stop
  - target 1 / target 2:
      AUTO   -> the bot sells half at target 1 (stop moves to entry) and the rest at target 2
      MANUAL -> the bot sends «حان وقت البيع» with sell buttons, the user decides
  - the stop always executes (protection), in both styles
Every step sends the user a notification with USD and SAR amounts.
"""
import math
import threading
import time

import alpaca_service as alp
import modes
import storage
from plan import both, fmt_qty, signed_both

_trade_locks = {}
_guard = threading.Lock()


def _lock(trade_id):
    with _guard:
        return _trade_locks.setdefault(trade_id, threading.Lock())


def _val(x):
    return getattr(x, "value", x)


def is_whole(q):
    return float(q) == int(float(q))


def user_client(uid, mode):
    keys = storage.get_keys(uid, mode)
    return alp.UserAlpaca(*keys, paper=(mode == "paper")) if keys else None


def _wait_fill(ua, order_id, timeout=30):
    deadline = time.time() + timeout
    order = ua.get_order(order_id)
    while _val(order.status) not in ("filled", "canceled", "expired", "rejected") and time.time() < deadline:
        time.sleep(1.5)
        order = ua.get_order(order_id)
    return order


def mode_label(mode):
    return "Paper 🧪" if mode == "paper" else "Live 💰"


class TradeError(Exception):
    pass


def _atr14(bars, n=14):
    if not bars or len(bars) < n + 1:
        return None
    trs = []
    for prev, cur in zip(bars[-n - 1:-1], bars[-n:]):
        h, l, pc = float(cur.high), float(cur.low), float(prev.close)
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs) / len(trs) if trs else None


def _manage_trend_stop(uid, ua, trade, price, notify):
    """الخروج الوحيد لمحرك الاتجاه (المصدر auto-trend): وقف متحرك 4×ATR.
    يرفع الوقف فقط (ما ينزله أبداً)، وينفّذ عند الكسر. ما فيه أهداف ثابتة — نترك الرابح يجري."""
    cur = float(trade["stop"])
    try:
        bars = ua.daily_bars([trade["symbol"]], days=60).get(trade["symbol"])
    except Exception:
        bars = None
    atr = _atr14(bars)
    if atr:
        entry = float(trade["entry_price"])
        cand = round(max(entry - 3 * atr, price - 4 * atr), 2)   # القمة تتبع بـ4×ATR، بحد أدنى وقف الدخول
        if cand > cur + 0.01:                                    # رفع فقط
            ok = True
            if trade["stop_order_id"]:
                try:
                    ua.replace_stop(trade["stop_order_id"], stop_price=cand)
                except Exception as e:
                    print(f"trail: replace stop failed {trade['symbol']}: {e}")
                    ok = False
            if ok:
                storage.update_trade(trade["id"], stop=cand)
                cur = cand
    # الكسور: البوت يراقب الوقف (ما فيه أمر عند الوسيط)
    if not trade["stop_order_id"] and price <= cur:
        try:
            close_trade(uid, trade["id"], "trail-stop", notify)
        except TradeError:
            pass


def _place_stop(ua, symbol, qty, stop):
    if not is_whole(qty):
        return None  # fractional: Alpaca stop orders need whole shares, the bot watches it
    try:
        return str(ua.place_stop(symbol, qty, stop).id)
    except Exception as e:
        print(f"trading: stop order failed for {symbol}, bot will watch the stop: {e}")
        return None


def _entered_text(trade_id, symbol, mode, qty, fill, stop, t1, t2, stop_id):
    return (f"✅ تم! دخلت سهم {symbol} ({mode_label(mode)})\n"
            f"الكمية: {fmt_qty(qty)} سهم بسعر {both(fill)}\n"
            f"المبلغ: {both(fill * qty)}\n"
            f"🛑 وقف الخسارة: {both(stop)}{'' if stop_id else ' (يراقبه البوت)'}\n"
            + (f"🎯 الهدف: {both(t1)} (أبيع الكل أول ما يوصل)\n" if abs(t1 - t2) < 0.005 else
               f"🎯 الهدف الأول: {both(t1)} (بيع النص)\n🏁 الهدف الثاني: {both(t2)} (بيع الباقي)\n")
            + f"رقم الصفقة: #{trade_id}")


def open_trade(uid, mode, p, source, notify, market_price=None):
    """Buy for this user. Entry below the market -> limit order that the manager watches."""
    ua = user_client(uid, mode)
    if not ua:
        raise TradeError("حسابك مو مربوط لهذا الوضع")
    if p["qty"] <= 0:
        raise TradeError("الكمية صفر، زد مبلغ الصفقة")
    if any(t["symbol"] == p["symbol"] and t["mode"] == mode
           for t in storage.open_trades(uid, mode) + storage.pending_entries(uid)):
        raise TradeError(f"عندك صفقة على {p['symbol']} مفتوحة أو تنتظر التنفيذ")
    market = market_price if market_price else ua.last_price(p["symbol"])
    use_limit = bool(market) and p["entry"] < market * 0.999
    if not use_limit and not ua.clock().is_open:
        raise TradeError("السوق الأمريكي مقفل الحين. تقدر تعدّل سعر الدخول لسعر أقل من السعر الحالي "
                         "(أمر محدد) ويتنفذ لما يوصل السعر")

    who = "🤖 التداول التلقائي (AUTO)" if source == "auto" else "🛒 طلبك"
    notify(uid,
           f"🟡 {who}: {'بحط أمر شراء محدد' if use_limit else 'بدخل الحين'} في {p['symbol']} ({mode_label(mode)})\n"
           f"الكمية: {fmt_qty(p['qty'])} سهم\n"
           f"{'سعر الدخول المحدد' if use_limit else 'السعر التقريبي'}: {both(p['entry'])}\n"
           f"المبلغ: {both(p['amount_usd'])}\n"
           f"🛑 وقف الخسارة: {both(p['stop'])}\n"
           + (f"🎯 الهدف: {both(p['target1'])}" if abs(p["target1"] - p["target2"]) < 0.005 else
              f"🎯 الهدف الأول: {both(p['target1'])} | 🏁 الهدف الثاني: {both(p['target2'])}"))

    trade_id = storage.create_trade(uid, mode, p["symbol"], p["qty"], p["stop"], p["target1"], p["target2"], source)
    try:
        order = ua.buy_limit(p["symbol"], p["qty"], p["entry"]) if use_limit else ua.buy_market(p["symbol"], p["qty"])
        storage.update_trade(trade_id, entry_order_id=str(order.id))
    except Exception as e:
        storage.update_trade(trade_id, status="failed", exit_reason=f"buy error: {e}"[:200])
        notify(uid, f"❌ ما قدرت أدخل في {p['symbol']}: {e}")
        raise TradeError(str(e)) from e

    if use_limit:
        storage.update_trade(trade_id, status="pending_entry", entry_price=p["entry"])
        notify(uid, f"⏳ أمر الشراء على {p['symbol']} محطوط عند {both(p['entry'])} (السعر الحين {both(market)}).\n"
                    f"أول ما يتنفذ أرسل لك وأحط وقف الخسارة. رقم الصفقة: #{trade_id}")
        return trade_id

    order = _wait_fill(ua, order.id)
    filled = float(order.filled_qty or 0)
    if _val(order.status) != "filled" or filled <= 0:
        ua.cancel_order(order.id)
        storage.update_trade(trade_id, status="failed", exit_reason=f"not filled ({_val(order.status)})")
        notify(uid, f"❌ أمر الشراء على {p['symbol']} ما تنفذ ({_val(order.status)}) وتم إلغاؤه.")
        raise TradeError("أمر الشراء ما تنفذ")
    _activate(uid, ua, trade_id, p, float(order.filled_avg_price), filled, notify)
    return trade_id


def _activate(uid, ua, trade_id, p, fill, filled, notify):
    # Keep the planned distances, anchored on the real fill price.
    stop = round(fill - (p["entry"] - p["stop"]), 2)
    t1 = round(fill + (p["target1"] - p["entry"]), 2)
    t2 = round(fill + (p["target2"] - p["entry"]), 2)
    stop_id = _place_stop(ua, p["symbol"], filled, stop)
    storage.update_trade(trade_id, status="open", qty=filled, entry_price=fill, stop=stop, target1=t1, target2=t2,
                         stop_order_id=stop_id, opened_at=time.time())
    trade = storage.get_trade(trade_id, uid)
    notify(uid, _entered_text(trade_id, p["symbol"], trade["mode"], filled, fill, stop, t1, t2, stop_id))


def cancel_pending(uid, trade_id):
    trade = storage.get_trade(trade_id, uid)
    if not trade or trade["status"] != "pending_entry":
        raise TradeError("ما فيه أمر شراء ينتظر")
    ua = user_client(uid, trade["mode"])
    if ua and trade["entry_order_id"]:
        ua.cancel_order(trade["entry_order_id"])
    storage.update_trade(trade_id, status="cancelled", exit_reason="cancelled by user", closed_at=time.time())
    return trade


def _sell(ua, trade, qty):
    order = ua.sell_market(trade["symbol"], qty)
    order = _wait_fill(ua, order.id)
    if _val(order.status) != "filled":
        raise TradeError(f"أمر البيع ما تنفذ ({_val(order.status)})")
    return float(order.filled_avg_price), float(order.filled_qty)


REASONS = {
    "stop": "🛑 وصل وقف الخسارة",
    "target1": "🎯 وصل الهدف الأول",
    "target2": "🏁 وصل الهدف الثاني",
    "manual": "✋ بيع يدوي منك",
    "eod": "⏰ قفلناها قبل نهاية اليوم",
    "trail-stop": "🧷 وقف متحرك (حمى الأرباح)",
}


def closed_text(trade, exit_price, realized, reason, balance=None):
    if "beast" in (trade.get("source") or ""):
        riyal = f"{abs(realized) * 3.75:,.0f} ريال"
        head = (f"🔥 وحش! ربحنا {riyal} من {trade['symbol']} وطلعنا" if realized >= 0 else
                f"😤 اليوم مو يومنا، خسرنا {riyal} في {trade['symbol']}. بكرة نعوض، لا تتهور 💪")
        return head + (f"\n💼 رصيدك الحين: {both(balance)}" if balance is not None else "")
    if realized >= 0:
        head = f"🎉 مبروك! بعت {trade['symbol']} وربحت {signed_both(realized)}"
    else:
        head = f"💪 لا تزعل، بعت {trade['symbol']} بخسارة {signed_both(realized)}، بعوضها إن شاء الله"
    return (
        f"{head}\n"
        f"📕 صفقة #{trade['id']} ({mode_label(trade['mode'])}) | السبب: {REASONS.get(reason, reason)}\n"
        f"الدخول: {both(trade['entry_price'])} | الخروج: {both(exit_price)}"
        + (f"\n💼 رصيدك الحين: {both(balance)}" if balance is not None else "")
    )


def _balance(ua):
    try:
        return float(ua.account().equity)
    except Exception:
        return None


def close_trade(uid, trade_id, reason, notify, qty=None):
    """Sell all (or `qty`) of an open trade. Partial sells keep the trade open."""
    with _lock(trade_id):
        trade = storage.get_trade(trade_id, uid)
        if not trade or trade["status"] != "open":
            raise TradeError("الصفقة مو مفتوحة")
        ua = user_client(uid, trade["mode"])
        if not ua:
            raise TradeError("حسابك مو مربوط لهذا الوضع")
        if not ua.clock().is_open:
            raise TradeError("السوق الأمريكي مقفل الحين، البيع يكون وقت التداول")
        remaining = float(trade["qty"])
        qty = remaining if qty is None else min(float(qty), remaining)
        if trade["stop_order_id"]:
            ua.cancel_order(trade["stop_order_id"])
        fill, sold = _sell(ua, trade, qty)
        pnl = (fill - float(trade["entry_price"])) * sold
        realized = float(trade["realized_pnl"] or 0) + pnl
        left = round(remaining - sold, 4)
        if left > 0:
            new_stop = float(trade["entry_price"]) if reason == "target1" else float(trade["stop"])
            stop_id = _place_stop(ua, trade["symbol"], left, new_stop)
            storage.update_trade(trade_id, qty=left, realized_pnl=realized, stop=new_stop, stop_order_id=stop_id,
                                 t1_hit=1 if reason == "target1" else trade["t1_hit"])
            notify(uid,
                   f"{'🎯' if reason == 'target1' else '💸'} {trade['symbol']}: بعت {fmt_qty(sold)} سهم بسعر {both(fill)}"
                   f"{' (الهدف الأول)' if reason == 'target1' else ''}\n"
                   f"نتيجة الجزء: {signed_both(pnl)}\n"
                   f"باقي {fmt_qty(left)} سهم، الوقف {both(new_stop)}"
                   f"{' (نقطة الدخول)' if reason == 'target1' else ''}")
            return
        storage.update_trade(trade_id, status="closed", qty=0, exit_price=fill, realized_pnl=realized,
                             closed_at=time.time(), exit_reason=reason, stop_order_id=None)
        notify(uid, closed_text(trade, fill, realized, reason, _balance(ua)))


def sell_alert_buttons(trade):
    tid = trade["id"]
    return [[("💸 بيع النص", f"sellh:{tid}"), ("💸 بيع الكل", f"sella:{tid}")],
            [("⏳ خليها", "noop"), ("📂 الصفقة", f"trd:{tid}")]]


def manage_user(uid, notify, notify_buttons):
    """Pending limit entries, stop fills at Alpaca, targets (sell in AUTO / alert in MANUAL), watched stops."""
    user = storage.get_user(uid) or {}
    user_auto = bool(user.get("auto_trade"))
    for trade in storage.pending_entries(uid):
        ua = user_client(uid, trade["mode"])
        if not ua or not trade["entry_order_id"]:
            continue
        order = ua.get_order(trade["entry_order_id"])
        status = _val(order.status)
        if status == "filled":
            p = {"symbol": trade["symbol"], "entry": float(trade["entry_price"]), "stop": float(trade["stop"]),
                 "target1": float(trade["target1"]), "target2": float(trade["target2"])}
            _activate(uid, ua, trade["id"], p, float(order.filled_avg_price), float(order.filled_qty), notify)
        elif status in ("canceled", "expired", "rejected"):
            storage.update_trade(trade["id"], status="cancelled", exit_reason=f"entry {status}", closed_at=time.time())
            notify(uid, f"⌛ أمر الشراء على {trade['symbol']} #{trade['id']} انتهى بدون تنفيذ ({status}).")

    for trade in storage.open_trades(uid):
        ua = user_client(uid, trade["mode"])
        if not ua:
            continue
        with _lock(trade["id"]):
            trade = storage.get_trade(trade["id"], uid)
            if not trade or trade["status"] != "open":
                continue
            if trade["stop_order_id"]:
                order = ua.get_order(trade["stop_order_id"])
                if _val(order.status) == "filled":
                    fill = float(order.filled_avg_price)
                    sold = float(order.filled_qty)
                    realized = float(trade["realized_pnl"] or 0) + (fill - float(trade["entry_price"])) * sold
                    storage.update_trade(trade["id"], status="closed", qty=0, exit_price=fill, realized_pnl=realized,
                                         closed_at=time.time(), exit_reason="stop", stop_order_id=None)
                    notify(uid, closed_text(trade, fill, realized, "stop", _balance(ua)))
                    continue
        if not ua.clock().is_open:
            continue
        price = ua.last_price(trade["symbol"])
        qty = float(trade["qty"])
        entry = float(trade["entry_price"])
        # Trades the bot opened by itself (AUTO, «ادخل لي فيه»، أو مهارة أوتو مثل المضاربة)
        # are also sold by itself. الوقف دايماً يُنفَّذ للحماية مهما كان الوضع.
        auto = user_auto or modes.auto_managed(user, trade["source"])
        if trade["source"] == "auto-trend":          # محرك الاتجاه: وقف متحرك فقط، بدون أهداف ثابتة
            _manage_trend_stop(uid, ua, trade, price, notify)
            continue
        t1 = float(trade["target1"])
        if not trade["t1_hit"] and entry < price < t1 and price >= entry + 0.75 * (t1 - entry) \
                and not storage.signal_sent_recently(uid, f"near:{trade['id']}", 86400):
            storage.mark_signal(uid, f"near:{trade['id']}")
            notify(uid, f"🔥 قربنا نوصل للهدف في {trade['symbol']}! السعر {both(price)} والهدف {both(t1)}\n"
                        f"الربح الحين: {signed_both((price - entry) * qty)}")
        try:
            if not trade["stop_order_id"] and price <= float(trade["stop"]):
                close_trade(uid, trade["id"], "stop", notify)          # protection: always
            elif price >= float(trade["target2"]):
                if auto:
                    close_trade(uid, trade["id"], "target2", notify)
                elif not storage.signal_sent_recently(uid, f"t2:{trade['id']}", 6 * 3600):
                    storage.mark_signal(uid, f"t2:{trade['id']}")
                    notify_buttons(uid, f"🔴 حان وقت البيع - {trade['symbol']} #{trade['id']}\n"
                                        f"وصل الهدف الثاني: السعر {both(price)} (الهدف {both(trade['target2'])})\n"
                                        f"لو بعت الكل الحين: {signed_both((price - entry) * qty)}",
                                   sell_alert_buttons(trade))
            elif not trade["t1_hit"] and price >= float(trade["target1"]):
                if auto:
                    half = math.floor(qty / 2) if is_whole(qty) else round(qty / 2, 4)
                    close_trade(uid, trade["id"], "target1", notify, qty=half if half > 0 else None)
                elif not storage.signal_sent_recently(uid, f"t1:{trade['id']}", 6 * 3600):
                    storage.mark_signal(uid, f"t1:{trade['id']}")
                    notify_buttons(uid, f"🔴 حان وقت البيع - {trade['symbol']} #{trade['id']}\n"
                                        f"وصل الهدف الأول: السعر {both(price)} (الهدف {both(trade['target1'])})\n"
                                        f"المقترح: بيع النص ({fmt_qty(qty / 2)} سهم) "
                                        f"← {signed_both((price - entry) * qty / 2)}",
                                   sell_alert_buttons(trade))
        except TradeError as e:
            print(f"trading: manage trade {trade['id']} for user {uid}: {e}")


def edit_trade(uid, trade_id, field, value, notify):
    """Change stop, target1, target2 or qty of an open trade (keeps the Alpaca stop order in sync)."""
    with _lock(trade_id):
        trade = storage.get_trade(trade_id, uid)
        if not trade or trade["status"] != "open":
            raise TradeError("الصفقة مو مفتوحة")
        ua = user_client(uid, trade["mode"])
        if not ua:
            raise TradeError("حسابك مو مربوط لهذا الوضع")
        if field == "stop":
            if value >= ua.last_price(trade["symbol"]):
                raise TradeError("الوقف لازم يكون تحت السعر الحالي")
            if trade["stop_order_id"]:
                order = ua.replace_stop(trade["stop_order_id"], stop_price=value)
                storage.update_trade(trade_id, stop=value, stop_order_id=str(order.id))
            else:
                storage.update_trade(trade_id, stop=value,
                                     stop_order_id=_place_stop(ua, trade["symbol"], float(trade["qty"]), value))
        elif field in ("target1", "target2"):
            if value <= float(trade["stop"]):
                raise TradeError("الهدف لازم يكون فوق وقف الخسارة")
            if field == "target1" and value >= float(trade["target2"]):
                raise TradeError(f"الهدف الأول لازم يكون تحت الهدف الثاني ({both(trade['target2'])})")
            if field == "target2" and not trade["t1_hit"] and value <= float(trade["target1"]):
                raise TradeError(f"الهدف الثاني لازم يكون فوق الهدف الأول ({both(trade['target1'])})")
            storage.update_trade(trade_id, **{field: value})
        elif field == "qty":
            current = float(trade["qty"])
            if value <= 0 or value >= current:
                raise TradeError(f"الكمية الجديدة لازم تكون أقل من {fmt_qty(current)} (البيع يقلل الصفقة)")
        else:
            raise TradeError("حقل غير معروف")
    if field == "qty":
        close_trade(uid, trade_id, "manual", notify, qty=round(current - value, 4))


def realized_loss_today_usd(uid, mode):
    start = time.time() - (time.time() % 86400)  # UTC midnight
    return -sum(min(float(t["realized_pnl"] or 0), 0) for t in storage.closed_trades(uid, mode, since=start))
