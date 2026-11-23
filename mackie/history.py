"""Price history for backtests.

Yahoo has daily closes back to each ETF's launch (SPY: 1993) and needs no key: one column per ticker, indexed by
date. Alpaca has minute and daily bars from 2016. Both are adjusted for dividends and splits.
"""
from datetime import datetime, timedelta, timezone

import pandas as pd


def yahoo_closes(tickers, start="1993-01-01"):
    import yfinance as yf

    df = yf.download(list(tickers), start=start, auto_adjust=True, progress=False, threads=False)
    if df is None or df.empty:
        raise RuntimeError("Yahoo returned no data (it sometimes rate-limits cloud servers; try again or switch to Alpaca)")
    closes = df["Close"] if isinstance(df.columns, pd.MultiIndex) else df[["Close"]].set_axis(list(tickers), axis=1)
    closes.index = pd.DatetimeIndex(closes.index).tz_localize(None).normalize()
    return closes[list(tickers)].sort_index()


def alpaca_bars(key, secret, symbols, start, minutes=None):
    """OHLCV bars per symbol from Alpaca's full-market feed: `minutes`-minute bars in New York time, or daily bars
    indexed by date when minutes is None. Minute data starts in 2016."""
    from alpaca.data.enums import DataFeed
    from alpaca.data.historical.stock import StockHistoricalDataClient
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

    client = StockHistoricalDataClient(key, secret)
    end = datetime.now(timezone.utc) - timedelta(minutes=16)
    timeframe = TimeFrame(minutes, TimeFrameUnit.Minute) if minutes else TimeFrame.Day
    df = client.get_stock_bars(StockBarsRequest(symbol_or_symbols=list(symbols), timeframe=timeframe,
                                                start=pd.Timestamp(start).to_pydatetime(), end=end,
                                                adjustment="all", feed=DataFeed.SIP)).df
    out = {}
    for s in symbols:
        if df.empty or s not in df.index.get_level_values("symbol"):
            continue
        bars = df.xs(s, level="symbol").tz_convert("America/New_York")
        if not minutes:
            bars.index = bars.index.normalize().tz_localize(None)
        out[s] = bars
    return out
