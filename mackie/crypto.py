"""Alpaca crypto for the crypto desk: its own paper account (ALPACA_CRYPTO_API_KEY / ALPACA_CRYPTO_SECRET_KEY).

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


class CryptoBroker:
    def __init__(self, key, secret, paper=True):
        self.trading = TradingClient(key, secret, paper=paper)
        self.data = CryptoHistoricalDataClient(key, secret)
        self.news = NewsClient(key, secret)

    def account(self):
        a = self.trading.get_account()
        return {"equity": float(a.equity), "last_equity": float(a.last_equity), "cash": float(a.cash),
                "buying_power": float(a.non_marginable_buying_power or a.cash)}  # crypto can't be bought on margin

    def positions(self):
        return {slash(p.symbol): {"qty": float(p.qty), "avg_entry_price": float(p.avg_entry_price),
                                  "market_value": float(p.market_value), "current_price": float(p.current_price),
                                  "unrealized_pl": float(p.unrealized_pl)}
                for p in self.trading.get_all_positions() if str(getattr(p.asset_class, "value", p.asset_class)) == "crypto"}

    def clock(self):
        return {"is_open": True, "timestamp": datetime.now(timezone.utc), "next_close": None}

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
