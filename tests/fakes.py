"""A pretend Alpaca account so the worker and Claude's desk can be tested without network access."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

ET = ZoneInfo("America/New_York")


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
        """Fills at once at latest_prices (plus `slip` per share, against the buyer or seller), adding to or
        taking from any position in the symbol."""
        self.orders.append(("market", symbol, side, qty, notional))
        price = self.latest_prices([symbol])[symbol]
        q = (notional or 0) / price if qty is None else qty
        signed = q if side == "buy" else -q
        held = self.pos.get(symbol, {}).get("qty", 0.0) + signed
        if abs(held) < 1e-9:
            self.pos.pop(symbol, None)
        else:
            self._fill(symbol, held, price)
        fill = price + (getattr(self, "slip", 0.0) if side == "buy" else -getattr(self, "slip", 0.0))
        self.fills = getattr(self, "fills", {})
        self.fills[client_order_id] = {"status": "filled", "filled_qty": q, "filled_avg_price": fill,
                                       "symbol": symbol, "side": side, "qty": q, "client_order_id": client_order_id}
        return {"alpaca_order_id": str(len(self.orders)), "symbol": symbol, "side": side, "qty": qty, "notional": notional,
                "status": "accepted", "client_order_id": client_order_id}

    def order_by_client_id(self, client_order_id):
        return dict(getattr(self, "fills", {}).get(client_order_id) or {"status": "new", "filled_qty": 0})

    def filled_orders(self, days=30):
        return list(getattr(self, "filled", []))

    def cancel_orders(self, symbol, keep_prefix=None):
        self.orders.append(("cancel", symbol, keep_prefix))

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


class FakeSupabase:
    """A pretend Supabase client for SupabaseStore's reads: tables of rows in memory, the query calls the store
    uses, and Supabase's cap of 1,000 rows per request. `requests` lists every request made as (table, rows back)."""
    MAX_ROWS = 1000

    def __init__(self, **tables):
        self.tables, self.requests = tables, []

    def table(self, name):
        return _FakeQuery(self, name)

    @classmethod
    def store(cls, **tables):
        """A SupabaseStore reading from these tables."""
        from mackie.store import SupabaseStore

        st = SupabaseStore.__new__(SupabaseStore)
        st.db, st.missing = cls(**tables), set()
        return st


class _FakeQuery:
    def __init__(self, db, name):
        self.db, self.name, self.columns, self.keep, self.sort, self.cut = db, name, "*", [], None, (0, None)

    def select(self, columns="*"):
        self.columns = columns
        return self

    def eq(self, column, value):
        self.keep.append(lambda r: r.get(column) == value)
        return self

    def in_(self, column, values):
        self.keep.append(lambda r: r.get(column) in values)
        return self

    def gte(self, column, value):
        self.keep.append(lambda r: datetime.fromisoformat(str(r.get(column))) >= datetime.fromisoformat(value))
        return self

    def order(self, column, desc=False):
        self.sort = (column, desc)
        return self

    def range(self, lo, hi):
        self.cut = (lo, hi + 1)
        return self

    def limit(self, n):
        self.cut = (0, n)
        return self

    def execute(self):
        from types import SimpleNamespace

        rows = [r for r in self.db.tables.get(self.name, []) if all(k(r) for k in self.keep)]
        if self.sort:
            rows = sorted(rows, key=lambda r: r.get(self.sort[0]), reverse=self.sort[1])
        rows = rows[self.cut[0]:self.cut[1]][:self.db.MAX_ROWS]
        if self.columns != "*":
            rows = [{c.strip(): r.get(c.strip()) for c in self.columns.split(",")} for r in rows]
        self.db.requests.append((self.name, len(rows)))
        return SimpleNamespace(data=rows)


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
