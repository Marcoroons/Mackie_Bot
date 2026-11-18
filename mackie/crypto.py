"""Crypto for the crypto desk: Alpaca's live crypto prices, and an account to trade them in.

Two kinds of account:
- SimCryptoBroker (the default): a paper account kept by Mackie itself in bot_state "sim_crypto". It fills market
  orders at Alpaca's latest trade price plus half a spread and a taker fee, so it works from any country, including
  ones where Alpaca won't switch crypto on (Singapore, for one). Prices come from the main Alpaca keys.
- CryptoBroker: a real Alpaca crypto account, used only when ALPACA_CRYPTO_API_KEY / ALPACA_CRYPTO_SECRET_KEY are set.

Crypto trades around the clock. Alpaca doesn't support shorting crypto or attaching a stop and target to a crypto
order, so the desk is long only and the worker checks the stops itself every minute (mackie/agent/crypto_desk.py).
Symbols are written "BTC/USD" everywhere in Mackie; Alpaca's positions call them "BTCUSD".
"""
from datetime import datetime, timedelta, timezone

import pandas as pd
from alpaca.data.historical.crypto import CryptoHistoricalDataClient
from alpaca.data.historical.news import NewsClient
from alpaca.data.requests import CryptoBarsRequest, CryptoLatestTradeRequest, NewsRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderSide, TimeInForce
from alpaca.trading.requests import MarketOrderRequest

from .broker import _order_dict


def slash(symbol):
    """BTCUSD or btc/usd -> BTC/USD."""
    s = symbol.upper().replace("-", "/")
    if "/" not in s and s.endswith("USD"):
        s = f"{s[:-3]}/USD"
    return s


class CryptoData:
    """Prices, bars and news for crypto, from Alpaca's market data (any Alpaca keys will do)."""

    def __init__(self, key, secret):
        self.data = CryptoHistoricalDataClient(key, secret)
        self.news = NewsClient(key, secret)

    def clock(self):
        return {"is_open": True, "timestamp": datetime.now(timezone.utc), "next_close": None}

    def asset(self, symbol):
        return {"tradable": True, "shortable": False, "easy_to_borrow": False, "name": slash(symbol),
                "min_order_size": 0.0}

    def latest_prices(self, symbols):
        trades = self.data.get_crypto_latest_trade(CryptoLatestTradeRequest(symbol_or_symbols=[slash(s) for s in symbols]))
        return {s: float(t.price) for s, t in trades.items()}

    def _bars(self, symbols, timeframe, start):
        df = self.data.get_crypto_bars(CryptoBarsRequest(symbol_or_symbols=[slash(s) for s in symbols],
                                                         timeframe=timeframe, start=start)).df
        out = {}
        for s in symbols:
            s = slash(s)
            if not df.empty and s in df.index.get_level_values("symbol"):
                out[s] = df.xs(s, level="symbol")
        return out

    def daily_closes(self, symbols, days=400):
        bars = self._bars(symbols, TimeFrame.Day, datetime.now(timezone.utc) - timedelta(days=days))
        return pd.DataFrame({s: b["close"] for s, b in bars.items()}).dropna(how="all")

    def hourly_bars(self, symbol, hours=48):
        return self._bars([symbol], TimeFrame.Hour, datetime.now(timezone.utc) - timedelta(hours=hours)).get(slash(symbol))

    def latest_news(self, symbols, since, until=None, limit=50):
        names = ",".join(slash(s).replace("/", "") for s in symbols)
        result = self.news.get_news(NewsRequest(symbols=names, start=since, end=until, limit=limit, sort="asc"))
        articles = result.data.get("news", []) if hasattr(result, "data") else []
        return [{"id": str(n.id), "headline": n.headline, "summary": n.summary or "", "source": n.source,
                 "symbols": list(n.symbols or []), "created_at": n.created_at, "url": n.url} for n in articles]


class CryptoBroker(CryptoData):
    """A real Alpaca crypto account (paper or live, by ALPACA_PAPER)."""

    def __init__(self, key, secret, paper=True):
        super().__init__(key, secret)
        self.trading = TradingClient(key, secret, paper=paper)

    def account(self):
        a = self.trading.get_account()
        return {"equity": float(a.equity), "last_equity": float(a.last_equity), "cash": float(a.cash),
                "buying_power": float(a.non_marginable_buying_power or a.cash)}  # crypto can't be bought on margin

    def positions(self):
        return {slash(p.symbol): {"qty": float(p.qty), "avg_entry_price": float(p.avg_entry_price),
                                  "market_value": float(p.market_value), "current_price": float(p.current_price),
                                  "unrealized_pl": float(p.unrealized_pl)}
                for p in self.trading.get_all_positions() if str(getattr(p.asset_class, "value", p.asset_class)) == "crypto"}

    def asset(self, symbol):
        try:
            a = self.trading.get_asset(slash(symbol).replace("/", ""))
        except Exception:
            return None
        return {"tradable": bool(a.tradable), "shortable": False, "easy_to_borrow": False, "name": a.name,
                "min_order_size": float(getattr(a, "min_order_size", 0) or 0)}

    def buy(self, symbol, qty, client_order_id=None):
        order = self.trading.submit_order(MarketOrderRequest(symbol=slash(symbol), qty=qty, side=OrderSide.BUY,
                                                             time_in_force=TimeInForce.GTC,
                                                             client_order_id=client_order_id))
        return _order_dict(order)

    def close_position(self, symbol):
        return _order_dict(self.trading.close_position(slash(symbol).replace("/", "")))


class SimCryptoBroker(CryptoData):
    """A paper crypto account kept by Mackie: cash and positions live in bot_state "sim_crypto"."""

    STATE = "sim_crypto"
    FEE = 0.0025      # taker fee per side, like a typical exchange's
    SPREAD = 0.001    # paid half on the way in and half on the way out

    def __init__(self, key, secret, store, start_cash=100_000.0):
        if key:
            super().__init__(key, secret)
        self.store, self.start_cash = store, float(start_cash)

    def _book(self):
        book = self.store.get_state(self.STATE) or {}
        book.setdefault("cash", self.start_cash)
        book.setdefault("positions", {})
        return book

    def account(self):
        book = self._book()
        held = book["positions"]
        prices = self.latest_prices(list(held)) if held else {}
        equity = book["cash"] + sum(p["qty"] * prices.get(s, p["avg"]) for s, p in held.items())
        day = datetime.now(timezone.utc).date().isoformat()
        if book.get("day") != day:  # the start-of-day value for "today's change" rolls over at midnight UTC
            book.update(day=day, last_equity=round(equity, 2))
            self.store.set_state(self.STATE, book)
        return {"equity": equity, "last_equity": float(book.get("last_equity") or equity), "cash": book["cash"],
                "buying_power": book["cash"]}

    def positions(self):
        held = self._book()["positions"]
        prices = self.latest_prices(list(held)) if held else {}
        out = {}
        for s, p in held.items():
            px = prices.get(s, p["avg"])
            out[s] = {"qty": p["qty"], "avg_entry_price": p["avg"], "market_value": p["qty"] * px,
                      "current_price": px, "unrealized_pl": p["qty"] * (px - p["avg"])}
        return out

    @staticmethod
    def _order(symbol, side, qty, client_order_id=None):
        return {"alpaca_order_id": f"sim-{int(datetime.now(timezone.utc).timestamp() * 1000)}", "symbol": symbol,
                "side": side, "qty": qty, "notional": None, "status": "filled", "client_order_id": client_order_id}

    def buy(self, symbol, qty, client_order_id=None):
        symbol, book = slash(symbol), self._book()
        px = self.latest_prices([symbol]).get(symbol)
        if not px or qty <= 0:
            raise ValueError(f"no price for {symbol}")
        fill = px * (1 + self.SPREAD / 2)
        cost = qty * fill * (1 + self.FEE)
        if cost > book["cash"] + 1e-6:
            raise ValueError(f"not enough cash: need ${cost:,.2f}, have ${book['cash']:,.2f}")
        p = book["positions"].get(symbol, {"qty": 0.0, "avg": fill})
        total = p["qty"] + qty
        book["positions"][symbol] = {"qty": total, "avg": (p["qty"] * p["avg"] + qty * fill) / total}
        book["cash"] -= cost
        self.store.set_state(self.STATE, book)
        return self._order(symbol, "buy", qty, client_order_id)

    def close_position(self, symbol):
        symbol, book = slash(symbol), self._book()
        p = book["positions"].pop(symbol, None)
        if not p:
            raise ValueError(f"no {symbol} position")
        px = self.latest_prices([symbol]).get(symbol, p["avg"])
        book["cash"] += p["qty"] * px * (1 - self.SPREAD / 2) * (1 - self.FEE)
        self.store.set_state(self.STATE, book)
        return self._order(symbol, "sell", p["qty"])


def make_crypto(settings, store):
    """The crypto desk's account: Alpaca's if its crypto keys are set, otherwise Mackie's own paper account."""
    if settings.crypto_key and settings.crypto_secret:
        return CryptoBroker(settings.crypto_key, settings.crypto_secret, paper=settings.alpaca_paper)
    if settings.alpaca_key and settings.alpaca_secret:
        return SimCryptoBroker(settings.alpaca_key, settings.alpaca_secret, store)
    return None
