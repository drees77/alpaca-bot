"""Alpaca access with each user's own Paper keys, plus indicators computed from real bars."""
from datetime import datetime, timedelta, timezone

from alpaca.common.exceptions import APIError
from alpaca.data.enums import DataFeed
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.historical.news import NewsClient
from alpaca.data.requests import NewsRequest
from alpaca.data.requests import StockBarsRequest, StockLatestTradeRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderSide, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import (GetOrdersRequest, LimitOrderRequest, MarketOrderRequest, ReplaceOrderRequest,
                                    StopOrderRequest)

# Liquid large caps scanned for "best opportunity", plus whatever the user holds.
UNIVERSE = [
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA", "AVGO", "JPM", "V",
    "MA", "UNH", "XOM", "LLY", "COST", "NFLX", "AMD", "CRM", "ORCL", "WMT",
]
# Wider list for «أفضل سهم اليوم» and «سهم نازل»: large, liquid US stocks.
MARKET = UNIVERSE + [
    "ADBE", "QCOM", "INTC", "CSCO", "PEP", "KO", "MRK", "ABBV", "PFE", "BAC",
    "WFC", "DIS", "NKE", "MCD", "HD", "LOW", "BA", "CAT", "GE", "IBM",
    "UBER", "PYPL", "SHOP", "SBUX", "TGT", "CVX", "T", "VZ", "PLTR", "MU",
]
FEED = DataFeed.IEX  # works on Alpaca's free data plan


class AuthError(Exception):
    """The user's keys were rejected (401/403)."""


def _wrap(fn):
    try:
        return fn()
    except APIError as e:
        status = getattr(e, "status_code", None)
        text = str(e).lower()
        if status in (401, 403) or "unauthorized" in text or "forbidden" in text or "401" in text:
            raise AuthError(str(e)) from e
        raise


class UserAlpaca:
    """Alpaca clients bound to ONE user's keys. Never shared between users."""

    def __init__(self, api_key, secret, paper=True):
        self.paper = paper
        self.trading = TradingClient(api_key, secret, paper=paper)
        self.data = StockHistoricalDataClient(api_key, secret)
        self._keys = (api_key, secret)

    def news_general(self, limit=3):
        """Latest market headlines (all symbols)."""
        try:
            res = NewsClient(*self._keys).get_news(NewsRequest(limit=limit))
            items = getattr(res, "data", {}).get("news", []) if hasattr(res, "data") else []
            return [{"headline": getattr(n, "headline", "")} for n in items]
        except Exception:
            return []

    def news(self, symbol, limit=3, hours=None):
        """Latest headlines for one symbol from Alpaca's news feed ([] if unavailable).
        hours=24 keeps only the last 24 hours."""
        try:
            client = NewsClient(*self._keys)
            kw = {"symbols": symbol, "limit": limit}
            if hours:
                kw["start"] = datetime.now(timezone.utc) - timedelta(hours=hours)
            res = client.get_news(NewsRequest(**kw))
            items = getattr(res, "data", {}).get("news", []) if hasattr(res, "data") else []
            return [{"id": str(getattr(n, "id", "")), "headline": getattr(n, "headline", ""),
                     "summary": (getattr(n, "summary", "") or "")[:400],
                     "created_at": str(getattr(n, "created_at", ""))[:16]} for n in items]
        except Exception:
            return []

    # ----- trading -----
    def clock(self):
        return _wrap(self.trading.get_clock)

    def buy_market(self, symbol, qty):
        req = MarketOrderRequest(symbol=symbol, qty=qty, side=OrderSide.BUY, time_in_force=TimeInForce.DAY)
        return _wrap(lambda: self.trading.submit_order(req))

    def buy_limit(self, symbol, qty, price):
        # Fractional orders must be DAY; whole shares can wait (GTC).
        tif = TimeInForce.GTC if float(qty) == int(float(qty)) else TimeInForce.DAY
        req = LimitOrderRequest(symbol=symbol, qty=qty, side=OrderSide.BUY, time_in_force=tif,
                                limit_price=round(price, 2))
        return _wrap(lambda: self.trading.submit_order(req))

    def sell_market(self, symbol, qty):
        req = MarketOrderRequest(symbol=symbol, qty=qty, side=OrderSide.SELL, time_in_force=TimeInForce.DAY)
        return _wrap(lambda: self.trading.submit_order(req))

    def place_stop(self, symbol, qty, stop_price):
        req = StopOrderRequest(symbol=symbol, qty=qty, side=OrderSide.SELL, time_in_force=TimeInForce.GTC,
                               stop_price=round(stop_price, 2))
        return _wrap(lambda: self.trading.submit_order(req))

    def replace_stop(self, order_id, qty=None, stop_price=None):
        req = ReplaceOrderRequest(qty=qty, stop_price=round(stop_price, 2) if stop_price else None)
        return _wrap(lambda: self.trading.replace_order_by_id(order_id, req))

    def cancel_order(self, order_id):
        try:
            _wrap(lambda: self.trading.cancel_order_by_id(order_id))
        except AuthError:
            raise
        except Exception:
            pass  # already filled/cancelled

    def deposits(self, limit=20):
        """Cash deposits (CSD) on this account, newest first, as raw dicts from Alpaca."""
        acts = _wrap(lambda: self.trading.get("/account/activities/CSD",
                                              {"direction": "desc", "page_size": limit}))
        return [a for a in (acts or []) if isinstance(a, dict)]

    def get_order(self, order_id):
        return _wrap(lambda: self.trading.get_order_by_id(order_id))

    def account(self):
        return _wrap(self.trading.get_account)

    def positions(self):
        return _wrap(self.trading.get_all_positions)

    def recent_orders(self, limit=5):
        req = GetOrdersRequest(status=QueryOrderStatus.ALL, limit=limit)
        return _wrap(lambda: self.trading.get_orders(filter=req))

    def last_price(self, symbol):
        req = StockLatestTradeRequest(symbol_or_symbols=symbol, feed=FEED)
        trade = _wrap(lambda: self.data.get_stock_latest_trade(req))[symbol]
        return float(trade.price)

    def daily_bars(self, symbols, days=150):
        req = StockBarsRequest(
            symbol_or_symbols=list(symbols),
            timeframe=TimeFrame.Day,
            start=datetime.now(timezone.utc) - timedelta(days=days),
            feed=FEED,
        )
        result = _wrap(lambda: self.data.get_stock_bars(req))
        data = getattr(result, "data", result)
        return {sym: list(bars) for sym, bars in data.items() if bars}


def verify_keys(api_key, secret, paper=True):
    """Return the account if the keys work on Paper (or Live), raise AuthError if rejected."""
    return UserAlpaca(api_key, secret, paper=paper).account()


# ---------- indicators ----------

def _sma(values, n):
    return sum(values[-n:]) / n if len(values) >= n else None


def _rsi(closes, n=14):
    if len(closes) <= n:
        return None
    gains, losses = [], []
    for a, b in zip(closes[-n - 1:-1], closes[-n:]):
        d = b - a
        gains.append(max(d, 0))
        losses.append(max(-d, 0))
    avg_gain, avg_loss = sum(gains) / n, sum(losses) / n
    if avg_loss == 0:
        return 100.0
    return 100 - 100 / (1 + avg_gain / avg_loss)


def _ret(closes, n):
    return (closes[-1] / closes[-1 - n] - 1) if len(closes) > n and closes[-1 - n] else None


def indicators(bars):
    closes = [float(b.close) for b in bars]
    vols = [float(b.volume) for b in bars]
    if len(closes) < 25:
        return None
    daily = [closes[i] / closes[i - 1] - 1 for i in range(len(closes) - 19, len(closes))]
    mean = sum(daily) / len(daily)
    vol20 = (sum((x - mean) ** 2 for x in daily) / len(daily)) ** 0.5
    ind = {
        "close": round(closes[-1], 2),
        "date": bars[-1].timestamp.date().isoformat(),
        "ret_1d_pct": round(_ret(closes, 1) * 100, 2),
        "ret_5d_pct": round(_ret(closes, 5) * 100, 2),
        "ret_20d_pct": round(_ret(closes, 20) * 100, 2),
        "sma20": round(_sma(closes, 20), 2),
        "sma50": round(_sma(closes, 50), 2) if _sma(closes, 50) else None,
        "rsi14": round(_rsi(closes), 1),
        "volatility_20d_pct": round(vol20 * 100, 2),
        "volume_vs_20d_avg": round(vols[-1] / (_sma(vols, 20) or 1), 2),
        "high_20d": round(max(closes[-20:]), 2),
        "high_5d": round(max(closes[-5:]), 2),
        "low_20d": round(min(closes[-20:]), 2),
    }
    trs = []
    for prev, cur in zip(bars[-15:-1], bars[-14:]):
        h, l, pc = float(cur.high), float(cur.low), float(prev.close)
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    ind["atr14"] = round(sum(trs) / len(trs), 2) if trs else round(closes[-1] * vol20, 2)
    ind["score"] = round(score(ind), 2)
    return ind


def is_strong(ind):
    """Strict filter for automatic entries: uptrend, momentum, not overbought, not too volatile."""
    return (
        ind["score"] >= 15
        and ind["close"] > ind["sma20"]
        and (ind["sma50"] is None or ind["sma20"] > ind["sma50"])
        and 50 <= ind["rsi14"] <= 70
        and ind["volatility_20d_pct"] <= 3.5
        and ind["ret_5d_pct"] > 0
    )


def score(ind):
    """Momentum/trend score. Higher = stronger setup. Penalises overbought/oversold extremes."""
    s = ind["ret_20d_pct"] * 0.5 + ind["ret_5d_pct"] * 0.3
    s += 5 if ind["close"] > ind["sma20"] else -5
    if ind["sma50"]:
        s += 5 if ind["sma20"] > ind["sma50"] else -5
    rsi = ind["rsi14"]
    s -= max(0, rsi - 70) * 0.5
    s -= max(0, 30 - rsi) * 0.3
    if ind["volatility_20d_pct"] > 4:
        s -= (ind["volatility_20d_pct"] - 4) * 2
    return s


def scan(user, extra_symbols=()):
    """Indicators for the universe + extra symbols, sorted best score first."""
    symbols = list(dict.fromkeys(list(UNIVERSE) + [s.upper() for s in extra_symbols]))
    bars = user.daily_bars(symbols)
    out = []
    for sym, b in bars.items():
        ind = indicators(b)
        if ind:
            ind["symbol"] = sym
            out.append(ind)
    out.sort(key=lambda x: x["score"], reverse=True)
    return out
