"""Thin wrapper around Alpaca: account, positions, prices, news and orders.

Everything the bots know about the market comes through this class, so tests can swap in a fake.
"""
import time
from datetime import datetime, timedelta, timezone

import pandas as pd
from alpaca.data.enums import DataFeed
from alpaca.data.historical.news import NewsClient
from alpaca.data.historical.stock import StockHistoricalDataClient
from alpaca.data.requests import NewsRequest, StockBarsRequest, StockLatestTradeRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderClass, OrderSide, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import GetOrdersRequest, MarketOrderRequest, StopLossRequest, TakeProfitRequest


class AlpacaBroker:
    def __init__(self, settings):
        key, secret = settings.alpaca_key, settings.alpaca_secret
        self.trading = TradingClient(key, secret, paper=settings.alpaca_paper)
        self.data = StockHistoricalDataClient(key, secret)
        self.news = NewsClient(key, secret)
        self._keys = (key, secret)

    # Account
    def account(self):
        a = self.trading.get_account()
        return {
            "equity": float(a.equity),
            "last_equity": float(a.last_equity),
            "cash": float(a.cash),
            "buying_power": float(a.buying_power),
        }

    def positions(self):
        return {
            p.symbol: {
                "qty": float(p.qty),
                "avg_entry_price": float(p.avg_entry_price),
                "market_value": float(p.market_value),
                "current_price": float(p.current_price),
                "unrealized_pl": float(p.unrealized_pl),
            }
            for p in self.trading.get_all_positions()
        }

    def clock(self):
        c = self.trading.get_clock()
        return {"is_open": c.is_open, "timestamp": c.timestamp, "next_close": c.next_close}

    # Prices (IEX feed is free and real-time; SIP is the full market, free except the latest 15 minutes)
    def bars(self, symbols, timeframe, start, end=None, feed=DataFeed.IEX):
        """OHLCV bars as one DataFrame per symbol, indexed by timestamp (UTC)."""
        request = StockBarsRequest(
            symbol_or_symbols=list(symbols), timeframe=timeframe, start=start, end=end, feed=feed, adjustment="all"
        )
        df = self.data.get_stock_bars(request).df
        if df.empty:
            return {s: pd.DataFrame() for s in symbols}
        return {s: df.xs(s, level="symbol") if s in df.index.get_level_values("symbol") else pd.DataFrame() for s in symbols}

    def latest_prices(self, symbols):
        trades = self.data.get_stock_latest_trade(StockLatestTradeRequest(symbol_or_symbols=list(symbols), feed=DataFeed.IEX))
        return {s: float(t.price) for s, t in trades.items()}

    def minute_bars_today(self, symbols, session_open):
        return self.bars(symbols, TimeFrame.Minute, start=session_open)

    def daily_closes(self, symbols, days=400):
        """Dividend- and split-adjusted daily closes from the full market (SIP) feed.

        The free plan can't read the latest 15 minutes of SIP data, so the request stops 16 minutes ago."""
        end = datetime.now(timezone.utc) - timedelta(minutes=16)
        bars = self.bars(symbols, TimeFrame.Day, start=end - timedelta(days=days), end=end, feed=DataFeed.SIP)
        return pd.DataFrame({s: b["close"] for s, b in bars.items() if not b.empty}).dropna()

    # News (Benzinga via Alpaca)
    def latest_news(self, symbols, since, until=None, limit=50):
        result = self.news.get_news(NewsRequest(symbols=",".join(symbols), start=since, end=until, limit=limit, sort="asc"))
        articles = result.data.get("news", []) if hasattr(result, "data") else []
        return [
            {
                "id": str(n.id),
                "headline": n.headline,
                "summary": n.summary or "",
                "source": n.source,
                "symbols": list(n.symbols or []),
                "created_at": n.created_at,
                "url": n.url,
            }
            for n in articles
        ]

    # Orders
    def market_order(self, symbol, side, qty=None, notional=None, client_order_id=None):
        order = self.trading.submit_order(
            MarketOrderRequest(
                symbol=symbol,
                qty=qty,
                notional=round(notional, 2) if notional else None,
                side=OrderSide.BUY if side == "buy" else OrderSide.SELL,
                time_in_force=TimeInForce.DAY,
                client_order_id=client_order_id,
            )
        )
        return _order_dict(order)

    def bracket_buy(self, symbol, qty, stop_price, target_price, client_order_id=None):
        """Buy with a stop loss and take profit attached, so exits happen at Alpaca even between bot runs."""
        order = self.trading.submit_order(
            MarketOrderRequest(
                symbol=symbol,
                qty=qty,
                side=OrderSide.BUY,
                time_in_force=TimeInForce.DAY,
                order_class=OrderClass.BRACKET,
                stop_loss=StopLossRequest(stop_price=round(stop_price, 2)),
                take_profit=TakeProfitRequest(limit_price=round(target_price, 2)),
                client_order_id=client_order_id,
            )
        )
        return _order_dict(order)

    def bracket_order(self, symbol, side, qty, stop_price, target_price, client_order_id=None):
        """Claude's orders: buy (long) or sell short, with a stop and target that stay at Alpaca until they fill or
        Claude closes the trade (good till cancelled, so they protect overnight positions too)."""
        order = self.trading.submit_order(
            MarketOrderRequest(
                symbol=symbol,
                qty=qty,
                side=OrderSide.BUY if side == "buy" else OrderSide.SELL,
                time_in_force=TimeInForce.GTC,
                order_class=OrderClass.BRACKET,
                stop_loss=StopLossRequest(stop_price=round(stop_price, 2)),
                take_profit=TakeProfitRequest(limit_price=round(target_price, 2)),
                client_order_id=client_order_id,
            )
        )
        return _order_dict(order)

    def asset(self, symbol):
        try:
            a = self.trading.get_asset(symbol)
        except Exception:
            return None
        return {"tradable": bool(a.tradable), "shortable": bool(a.shortable), "easy_to_borrow": bool(a.easy_to_borrow),
                "name": a.name}

    def movers(self, top=10):
        """Today's biggest gainers and losers and the most traded stocks (Alpaca's screener)."""
        from alpaca.data.historical.screener import ScreenerClient
        from alpaca.data.requests import MarketMoversRequest, MostActivesRequest

        client = ScreenerClient(*self._keys)
        movers = client.get_market_movers(MarketMoversRequest(top=top))
        active = client.get_most_actives(MostActivesRequest(top=top))
        row = lambda m: {"symbol": m.symbol, "price": float(m.price), "change_pct": round(float(m.percent_change), 2)}  # noqa: E731
        return {"gainers": [row(m) for m in movers.gainers], "losers": [row(m) for m in movers.losers],
                "most_active": [{"symbol": m.symbol, "volume": int(m.volume)} for m in active.most_actives]}

    def close_position(self, symbol):
        """Cancel the symbol's open orders (e.g. bracket legs), then sell the whole position."""
        for o in self.trading.get_orders():
            if o.symbol == symbol:
                self.trading.cancel_order_by_id(o.id)
        for _ in range(10):  # cancels are asynchronous; shares stay locked until they finish
            if not any(o.symbol == symbol for o in self.trading.get_orders()):
                break
            time.sleep(0.5)
        return _order_dict(self.trading.close_position(symbol))

    def cancel_orders(self, symbol, keep_prefix=None):
        """Cancel the symbol's open orders, except those whose client_order_id starts with keep_prefix (the
        approved strategies' orders, mackie/executor.py), and wait for the cancels to finish."""
        mine = lambda o: o.symbol == symbol and not (keep_prefix and (o.client_order_id or "").startswith(keep_prefix))  # noqa: E731
        for o in self.trading.get_orders():
            if mine(o):
                self.trading.cancel_order_by_id(o.id)
        for _ in range(10):
            if not any(mine(o) for o in self.trading.get_orders()):
                break
            time.sleep(0.5)

    def order_by_client_id(self, client_order_id):
        """An order's status and fill (filled_qty, filled_avg_price), found by the id the bot gave it."""
        o = self.trading.get_order_by_client_id(client_order_id)
        filled, avg = getattr(o, "filled_qty", None), getattr(o, "filled_avg_price", None)
        return {**_order_dict(o), "filled_qty": float(filled) if filled else 0.0,
                "filled_avg_price": float(avg) if avg else None}

    def filled_orders(self, days=30):
        """Every filled order of the last `days` days, oldest first, with its fill price and time (bracket legs
        included, so stops and targets that filled show up too)."""
        after = datetime.now(timezone.utc) - timedelta(days=days)
        orders = self.trading.get_orders(GetOrdersRequest(status=QueryOrderStatus.CLOSED, after=after, limit=500,
                                                          nested=True))
        flat = []
        for o in orders:
            flat += [o] + list(getattr(o, "legs", None) or [])
        out = []
        for o in flat:
            if not getattr(o, "filled_at", None) or not getattr(o, "filled_avg_price", None):
                continue
            out.append({"symbol": o.symbol, "side": str(getattr(o.side, "value", o.side)),
                        "qty": float(o.filled_qty), "price": float(o.filled_avg_price),
                        "filled_at": o.filled_at.isoformat(), "client_order_id": o.client_order_id or ""})
        return sorted(out, key=lambda x: x["filled_at"])


def _order_dict(order):  # the keys match the orders table's columns
    return {
        "alpaca_order_id": str(order.id),
        "symbol": order.symbol,
        "side": str(getattr(order.side, "value", order.side)),
        "qty": float(order.qty) if order.qty else None,
        "notional": float(order.notional) if order.notional else None,
        "status": str(getattr(order.status, "value", order.status)),
        "client_order_id": order.client_order_id,
    }
