"""Opening, managing and closing trades for one user with that user's own keys.

Each trade:
  - entry: market buy, then a GTC stop order at Alpaca (protects the position even if the bot is down)
  - target 1: sell half, move the stop to the entry price (break-even)
  - target 2: sell the rest
  - stop filled at Alpaca: trade closed as a loss/win at the stop price
Every step sends the user a notification with USD and SAR amounts.
"""
import math
import threading
import time

import alpaca_service as alp
import storage
from plan import both, signed_both

_trade_locks = {}
_guard = threading.Lock()


def _lock(trade_id):
    with _guard:
        return _trade_locks.setdefault(trade_id, threading.Lock())


def _val(x):
    return getattr(x, "value", x)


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


def open_trade(uid, mode, p, source, notify):
    """Buy p['qty'] of p['symbol'] for this user; place the stop; notify before and after."""
    ua = user_client(uid, mode)
    if not ua:
        raise TradeError("حسابك مو مربوط لهذا الوضع")
    if p["qty"] < 1:
        raise TradeError("الكمية أقل من سهم واحد حسب إعداداتك")
    if not ua.clock().is_open:
        raise TradeError("السوق الأمريكي مقفل الحين، الدخول يكون وقت التداول")
    if any(t["symbol"] == p["symbol"] for t in storage.open_trades(uid, mode)):
        raise TradeError(f"عندك صفقة مفتوحة على {p['symbol']}")

    who = "🤖 التداول التلقائي" if source == "auto" else "🛒 طلبك"
    notify(uid,
           f"🟡 {who}: بدخل الحين في {p['symbol']} ({mode_label(mode)})\n"
           f"الكمية: {p['qty']} سهم\n"
           f"السعر التقريبي: {both(p['entry'])}\n"
           f"المبلغ: {both(p['amount_usd'])}\n"
           f"وقف الخسارة: {both(p['stop'])}\n"
           f"الهدف الأول: {both(p['target1'])} | الهدف الثاني: {both(p['target2'])}")

    trade_id = storage.create_trade(uid, mode, p["symbol"], p["qty"], p["stop"], p["target1"], p["target2"], source)
    try:
        order = ua.buy_market(p["symbol"], p["qty"])
        storage.update_trade(trade_id, entry_order_id=str(order.id))
        order = _wait_fill(ua, order.id)
    except Exception as e:
        storage.update_trade(trade_id, status="failed", exit_reason=f"buy error: {e}"[:200])
        notify(uid, f"❌ ما قدرت أدخل في {p['symbol']}: {e}")
        raise TradeError(str(e)) from e

    filled = float(order.filled_qty or 0)
    if _val(order.status) != "filled" or filled <= 0:
        ua.cancel_order(order.id)
        storage.update_trade(trade_id, status="failed", exit_reason=f"not filled ({_val(order.status)})")
        notify(uid, f"❌ أمر الشراء على {p['symbol']} ما تنفذ ({_val(order.status)}) وتم إلغاؤه.")
        raise TradeError("أمر الشراء ما تنفذ")

    fill = float(order.filled_avg_price)
    # Keep the planned distances, anchored on the real fill price.
    stop = round(fill - (p["entry"] - p["stop"]), 2)
    t1 = round(fill + (p["target1"] - p["entry"]), 2)
    t2 = round(fill + (p["target2"] - p["entry"]), 2)
    stop_id = None
    try:
        stop_id = str(ua.place_stop(p["symbol"], filled, stop).id)
    except Exception as e:
        print(f"trading: user {uid} trade {trade_id} stop order failed, bot will watch the stop: {e}")
    storage.update_trade(trade_id, status="open", qty=filled, entry_price=fill, stop=stop, target1=t1, target2=t2,
                         stop_order_id=stop_id)
    notify(uid,
           f"✅ دخلت في {p['symbol']} ({mode_label(mode)})\n"
           f"الكمية: {filled:g} سهم بسعر {both(fill)}\n"
           f"المبلغ: {both(fill * filled)}\n"
           f"وقف الخسارة: {both(stop)}"
           f"{'' if stop_id else ' (يراقبه البوت)'}\n"
           f"الهدف الأول: {both(t1)} (أبيع النص)\n"
           f"الهدف الثاني: {both(t2)} (أبيع الباقي)\n"
           f"رقم الصفقة: #{trade_id}")
    return trade_id


def _sell(ua, trade, qty):
    order = ua.sell_market(trade["symbol"], qty)
    order = _wait_fill(ua, order.id)
    if _val(order.status) != "filled":
        raise TradeError(f"أمر البيع ما تنفذ ({_val(order.status)})")
    return float(order.filled_avg_price), float(order.filled_qty)


def close_trade(uid, trade_id, reason, notify, qty=None):
    """Sell all (or `qty`) of an open trade. Partial sells keep the trade open."""
    with _lock(trade_id):
        trade = storage.get_trade(trade_id, uid)
        if not trade or trade["status"] != "open":
            raise TradeError("الصفقة مو مفتوحة")
        ua = user_client(uid, trade["mode"])
        if not ua:
            raise TradeError("حسابك مو مربوط لهذا الوضع")
        remaining = float(trade["qty"])
        qty = remaining if qty is None else min(float(qty), remaining)
        if trade["stop_order_id"]:
            ua.cancel_order(trade["stop_order_id"])
        fill, sold = _sell(ua, trade, qty)
        pnl = (fill - float(trade["entry_price"])) * sold
        realized = float(trade["realized_pnl"] or 0) + pnl
        left = remaining - sold
        if left > 0:
            new_stop = float(trade["entry_price"]) if reason == "target1" else float(trade["stop"])
            stop_id = None
            try:
                stop_id = str(ua.place_stop(trade["symbol"], left, new_stop).id)
            except Exception as e:
                print(f"trading: re-place stop failed for trade {trade_id}: {e}")
            storage.update_trade(trade_id, qty=left, realized_pnl=realized, stop=new_stop, stop_order_id=stop_id,
                                 t1_hit=1 if reason == "target1" else trade["t1_hit"])
            notify(uid,
                   f"{'🎯' if reason == 'target1' else '✂️'} {trade['symbol']}: بعت {sold:g} سهم بسعر {both(fill)}"
                   f"{' (الهدف الأول)' if reason == 'target1' else ' (تقليل الكمية)'}\n"
                   f"نتيجة الجزء: {signed_both(pnl)}\n"
                   f"باقي {left:g} سهم، الوقف صار {both(new_stop)}"
                   f"{' (نقطة الدخول)' if reason == 'target1' else ''}")
            return
        storage.update_trade(trade_id, status="closed", qty=0, exit_price=fill, realized_pnl=realized,
                             closed_at=time.time(), exit_reason=reason, stop_order_id=None)
        notify(uid, closed_text(trade, fill, realized, reason))


REASONS = {
    "stop": "🛑 وصل وقف الخسارة",
    "target1": "🎯 وصل الهدف الأول",
    "target2": "🏁 وصل الهدف الثاني",
    "manual": "✋ إقفال يدوي منك",
}


def closed_text(trade, exit_price, realized, reason):
    result = "ربح ✅" if realized >= 0 else "خسارة 🔻"
    invested = float(trade["entry_price"]) * (float(trade["qty"]) or 1)
    return (
        f"📕 قفلت صفقة {trade['symbol']} #{trade['id']} ({mode_label(trade['mode'])})\n"
        f"السبب: {REASONS.get(reason, reason)}\n"
        f"الدخول: {both(trade['entry_price'])} | الخروج: {both(exit_price)}\n"
        f"النتيجة: {result} {signed_both(realized)}"
        + (f" ({realized / invested * 100:+.2f}%)" if invested and trade["qty"] else "")
    )


def manage_user(uid, notify):
    """Check every open trade of this user: stop fills at Alpaca, targets, missing stops."""
    for trade in storage.open_trades(uid):
        with _lock(trade["id"]):
            trade = storage.get_trade(trade["id"], uid)
            if not trade or trade["status"] != "open":
                continue
            ua = user_client(uid, trade["mode"])
            if not ua:
                continue
            if trade["stop_order_id"]:
                order = ua.get_order(trade["stop_order_id"])
                if _val(order.status) == "filled":
                    fill = float(order.filled_avg_price)
                    sold = float(order.filled_qty)
                    realized = float(trade["realized_pnl"] or 0) + (fill - float(trade["entry_price"])) * sold
                    storage.update_trade(trade["id"], status="closed", qty=0, exit_price=fill, realized_pnl=realized,
                                         closed_at=time.time(), exit_reason="stop", stop_order_id=None)
                    notify(uid, closed_text(trade, fill, realized, "stop"))
                    continue
        if not ua.clock().is_open:
            continue
        price = ua.last_price(trade["symbol"])
        qty = float(trade["qty"])
        try:
            if price >= float(trade["target2"]):
                close_trade(uid, trade["id"], "target2", notify)
            elif not trade["t1_hit"] and price >= float(trade["target1"]):
                half = math.floor(qty / 2)
                close_trade(uid, trade["id"], "target1", notify, qty=half if half >= 1 else None)
            elif not trade["stop_order_id"] and price <= float(trade["stop"]):
                close_trade(uid, trade["id"], "stop", notify)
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
        entry = float(trade["entry_price"])
        if field == "stop":
            if value >= ua.last_price(trade["symbol"]):
                raise TradeError("الوقف لازم يكون تحت السعر الحالي")
            if trade["stop_order_id"]:
                order = ua.replace_stop(trade["stop_order_id"], stop_price=value)
                storage.update_trade(trade_id, stop=value, stop_order_id=str(order.id))
            else:
                order = ua.place_stop(trade["symbol"], float(trade["qty"]), value)
                storage.update_trade(trade_id, stop=value, stop_order_id=str(order.id))
        elif field in ("target1", "target2"):
            if value <= float(trade["stop"]):
                raise TradeError("الهدف لازم يكون فوق وقف الخسارة")
            if field == "target1" and value >= float(trade["target2"]):
                raise TradeError(f"الهدف الأول لازم يكون تحت الهدف الثاني ({trade['target2']:.2f}$)")
            if field == "target2" and not trade["t1_hit"] and value <= float(trade["target1"]):
                raise TradeError(f"الهدف الثاني لازم يكون فوق الهدف الأول ({trade['target1']:.2f}$)")
            storage.update_trade(trade_id, **{field: value})
        elif field == "qty":
            current = float(trade["qty"])
            if value <= 0 or value >= current:
                raise TradeError(f"الكمية الجديدة لازم تكون بين 1 و {current - 1:g} (لتقليل الصفقة)")
        else:
            raise TradeError("حقل غير معروف")
    if field == "qty":
        # Reducing the position: sell the difference at market.
        close_trade(uid, trade_id, "manual", notify, qty=current - value)
