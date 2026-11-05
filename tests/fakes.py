"""A pretend Alpaca account so the bots can be tested without network access."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

ET = ZoneInfo("America/New_York")


def minute_bars(day, closes_after_range, range_high=101.0, range_low=99.0):
    """Minute bars from 9:30 ET: a flat opening range, then the given closes one per minute."""
    start = datetime(day.year, day.month, day.day, 9, 30, tzinfo=ET)
    rows = [dict(open=100, high=range_high, low=range_low, close=100, volume=1000) for _ in range(15)]
    rows += [dict(open=c, high=c, low=c, close=c, volume=1000) for c in closes_after_range]
    idx = pd.date_range(start, periods=len(rows), freq="1min").tz_convert("UTC")
    return pd.DataFrame(rows, index=idx)


class FakeBroker:
    def __init__(self, equity=100_000.0, last_equity=100_000.0, is_open=True, bars=None, news=None, closes=None):
        self.acct = {"equity": equity, "last_equity": last_equity, "cash": equity, "buying_power": equity * 2}
        self.is_open = is_open
        self._bars = bars or {}
        self._news = news or []
        self._closes = closes
        self.pos = {}
        self.orders = []

    def account(self):
        return dict(self.acct)

    def positions(self):
        return {s: dict(p) for s, p in self.pos.items()}

    def clock(self):
        return {"is_open": self.is_open, "timestamp": datetime.now(timezone.utc), "next_close": None}

    def minute_bars_today(self, symbols, session_open):
        return {s: self._bars.get(s, pd.DataFrame()) for s in symbols}

    def daily_closes(self, symbols, days=400):
        return self._closes

    def latest_prices(self, symbols):
        return {s: 100.0 for s in symbols}

    def latest_news(self, symbols, since, until=None, limit=50):
        return [n for n in self._news if n["created_at"] >= since and (until is None or n["created_at"] < until)]

    def _fill(self, symbol, qty, price=100.0):
        self.pos[symbol] = {"qty": qty, "avg_entry_price": price, "market_value": qty * price, "current_price": price, "unrealized_pl": 0.0}

    def market_order(self, symbol, side, qty=None, notional=None, client_order_id=None):
        self.orders.append(("market", symbol, side, qty, notional))
        if side == "buy":
            self._fill(symbol, (notional or 0) / 100.0 if qty is None else qty)
        return {"alpaca_order_id": str(len(self.orders)), "symbol": symbol, "side": side, "qty": qty, "notional": notional,
                "status": "accepted", "client_order_id": client_order_id}

    def bracket_buy(self, symbol, qty, stop_price, target_price, client_order_id=None):
        self.orders.append(("bracket", symbol, "buy", qty, stop_price, target_price))
        self._fill(symbol, qty)
        return {"alpaca_order_id": str(len(self.orders)), "symbol": symbol, "side": "buy", "qty": qty, "notional": None,
                "status": "accepted", "client_order_id": client_order_id}

    def bracket_order(self, symbol, side, qty, stop_price, target_price, client_order_id=None):
        self.orders.append(("bracket", symbol, side, qty, round(stop_price, 2), round(target_price, 2)))
        self._fill(symbol, qty if side == "buy" else -qty)
        if side == "sell":
            self.pos[symbol]["market_value"] = -qty * 100.0
        return {"alpaca_order_id": str(len(self.orders)), "symbol": symbol, "side": side, "qty": qty, "notional": None,
                "status": "accepted", "client_order_id": client_order_id}

    def asset(self, symbol):
        return {"tradable": True, "shortable": symbol != "GME", "easy_to_borrow": symbol != "GME", "name": symbol}

    def movers(self, top=10):
        return {"gainers": [{"symbol": "NVDA", "price": 100.0, "change_pct": 4.2}], "losers": [], "most_active": []}

    def close_position(self, symbol):
        self.orders.append(("close", symbol))
        qty = self.pos.pop(symbol)["qty"]
        return {"alpaca_order_id": str(len(self.orders)), "symbol": symbol, "side": "sell", "qty": qty, "notional": None,
                "status": "accepted", "client_order_id": None}


class FakeScorer:
    def __init__(self, scores):
        self.scores = scores  # symbol -> dict

    def score(self, symbol, article):
        return self.scores.get(symbol)


def trending_closes(days=300, winner="SPY"):
    idx = pd.bdate_range("2025-01-01", periods=days)
    growth = {"SPY": 0.0002, "EFA": 0.0001, "AGG": 0.00005, "SHY": 0.00008}
    growth[winner] = 0.001
    return pd.DataFrame({s: 100 * np.exp(np.arange(days) * g) for s, g in growth.items()}, index=idx)
