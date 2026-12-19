"""The website's Terminal page: charts, quotes, fundamentals, macro and news for any market in the world.

It only uses free data, so nothing here costs money:
- prices, company facts, yearly results, search and non-US news come from Yahoo Finance (yfinance).
  Quotes are delayed (about 15 minutes for most exchanges). Global tickers use Yahoo's suffixes,
  e.g. D05.SI (DBS, Singapore), 7203.T (Toyota, Tokyo), ^N225 (Nikkei), GC=F (gold), EURUSD=X.
- US news comes from Alpaca, the same feed the desks read.
- macro numbers come from FRED's public CSV download, which needs no key.

It only reads data and never trades. Answers are kept for a while (mackie/web/cache.py) so a page view doesn't
download the same thing again. One failing source never breaks the page: its panel shows an error instead.
"""
import csv
import io
import math
import urllib.request
from datetime import datetime, timedelta, timezone

from .cache import cached

# The strip of world markets at the top of the page: (Yahoo symbol, name, group)
MARKETS = [
    ("^GSPC", "S&P 500", "US"), ("^IXIC", "Nasdaq", "US"), ("^DJI", "Dow Jones", "US"), ("^RUT", "Russell 2000", "US"),
    ("^FTSE", "FTSE 100", "Europe"), ("^GDAXI", "DAX", "Europe"), ("^STOXX50E", "Euro Stoxx 50", "Europe"),
    ("^N225", "Nikkei 225", "Asia"), ("^HSI", "Hang Seng", "Asia"), ("000001.SS", "Shanghai", "Asia"),
    ("^STI", "Straits Times", "Asia"), ("^AXJO", "ASX 200", "Asia"),
    ("^TNX", "US 10-year yield", "Rates"), ("DX-Y.NYB", "US dollar index", "FX"), ("EURUSD=X", "EUR/USD", "FX"),
    ("USDSGD=X", "USD/SGD", "FX"), ("USDJPY=X", "USD/JPY", "FX"),
    ("GC=F", "Gold", "Commodities"), ("CL=F", "Crude oil", "Commodities"), ("HG=F", "Copper", "Commodities"),
    ("BTC-USD", "Bitcoin", "Crypto"), ("^VIX", "VIX (fear gauge)", "Volatility"),
]

# Chart ranges: what the buttons say -> (Yahoo period, bar size)
RANGES = {"1D": ("1d", "5m"), "5D": ("5d", "15m"), "1M": ("1mo", "60m"), "6M": ("6mo", "1d"),
          "1Y": ("1y", "1d"), "5Y": ("5y", "1wk"), "Max": ("max", "1mo")}

# Macro panel: FRED series id -> (name, unit, how to show it)
MACRO = [
    ("FEDFUNDS", "Fed funds rate", "%", "level"),
    ("DGS2", "2-year Treasury yield", "%", "level"),
    ("DGS10", "10-year Treasury yield", "%", "level"),
    ("T10Y2Y", "10-year minus 2-year", "%", "level"),
    ("CPIAUCSL", "Inflation (CPI, a year)", "%", "yoy"),
    ("UNRATE", "Unemployment", "%", "level"),
    ("PAYEMS", "Jobs added last month", "k", "change"),
    ("BAMLH0A0HYM2", "Junk bond spread", "%", "level"),
]

PROFILE_KEYS = [  # (Yahoo info key, label, format)
    ("marketCap", "Market value", "big"), ("trailingPE", "P/E (last 12 months)", "x"),
    ("forwardPE", "P/E (next 12 months)", "x"), ("priceToBook", "Price to book", "x"),
    ("dividendYield", "Dividend yield", "yield"), ("beta", "Beta vs market", "x"),
    ("fiftyTwoWeekLow", "52-week low", "price"), ("fiftyTwoWeekHigh", "52-week high", "price"),
    ("averageVolume", "Average daily volume", "big"), ("profitMargins", "Profit margin", "pct"),
    ("revenueGrowth", "Revenue growth", "pct"), ("debtToEquity", "Debt to equity", "x"),
]

FINANCIAL_ROWS = [("Total Revenue", "Revenue"), ("Gross Profit", "Gross profit"), ("Operating Income", "Operating profit"),
                  ("Net Income", "Net income"), ("Diluted EPS", "Earnings per share")]

DEFAULT_WATCHLIST = ["SPY", "QQQ", "AAPL", "NVDA", "D05.SI", "GC=F", "BTC-USD"]
MAX_WATCHLIST = 40


def _clean(v):
    """A number the page can show, or None (NaN, inf and junk become None)."""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) or math.isinf(v) else v


def clean_symbol(symbol):
    s = str(symbol or "").strip().upper()
    if not s or len(s) > 20 or not all(c.isalnum() or c in ".^=-_" for c in s):
        raise ValueError("That doesn't look like a ticker. Try e.g. AAPL, D05.SI, ^N225 or GC=F.")
    return s


class YahooSource:
    """Everything the page downloads. Tests swap in a fake with the same methods."""

    def closes(self, symbols):
        """{symbol: [(date, close), ...]} for the last few trading days."""
        import yfinance as yf

        data = yf.download(symbols, period="7d", interval="1d", progress=False, auto_adjust=False, threads=True)
        close = data["Close"] if "Close" in data else data
        out = {}
        for s in symbols:
            if s not in close:
                continue
            col = close[s].dropna()
            out[s] = [(str(i.date()), float(v)) for i, v in col.items()]
        return out

    def history(self, symbol, period, interval):
        """[(UTC datetime, open, high, low, close, volume), ...]"""
        import yfinance as yf

        df = yf.Ticker(symbol).history(period=period, interval=interval, auto_adjust=False)
        rows = []
        for ts, r in df.iterrows():
            ts = ts.to_pydatetime()
            ts = ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts.astimezone(timezone.utc)
            rows.append((ts, r["Open"], r["High"], r["Low"], r["Close"], r.get("Volume")))
        return rows

    def info(self, symbol):
        import yfinance as yf

        return yf.Ticker(symbol).info or {}

    def income(self, symbol):
        """{row name: {year: value}} from the yearly income statement."""
        import yfinance as yf

        df = yf.Ticker(symbol).income_stmt
        if df is None or df.empty:
            return {}
        return {str(row): {str(col.year): df.loc[row, col] for col in df.columns} for row in df.index}

    def news(self, symbol):
        import yfinance as yf

        return yf.Ticker(symbol).news or []

    def search(self, query):
        import yfinance as yf

        return yf.Search(query, max_results=8, news_count=0, lists_count=0, raise_errors=False).quotes or []

    def fred(self, series):
        """[(date, value), ...] from FRED's public CSV download (no key needed)."""
        url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series}"
        req = urllib.request.Request(url, headers={"User-Agent": "mackie-terminal"})
        with urllib.request.urlopen(req, timeout=20) as r:
            text = r.read().decode()
        rows = []
        for row in list(csv.reader(io.StringIO(text)))[1:]:
            v = _clean(row[1]) if len(row) > 1 else None
            if v is not None:
                rows.append((row[0], v))
        return rows


# What the page asks for

def markets(store, src):
    def make():
        symbols = [m[0] for m in MARKETS]
        closes = src.closes(symbols)
        tiles = []
        for sym, name, group in MARKETS:
            pts = closes.get(sym) or []
            last = pts[-1][1] if pts else None
            prev = pts[-2][1] if len(pts) > 1 else None
            tiles.append({"symbol": sym, "name": name, "group": group, "last": _clean(last),
                          "change": _clean(last / prev - 1) if last and prev else None,
                          "spark": [_clean(p[1]) for p in pts]})
        return {"tiles": tiles, "ts": datetime.now(timezone.utc).isoformat()}

    return cached(store, "terminal:markets", 120, make)


def candles(store, src, symbol, rng="6M"):
    symbol = clean_symbol(symbol)
    if rng not in RANGES:
        raise ValueError(f"Range must be one of {', '.join(RANGES)}.")
    period, interval = RANGES[rng]

    def make():
        bars = []
        for ts, o, h, lo, c, v in src.history(symbol, period, interval):
            o, h, lo, c = (_clean(x) for x in (o, h, lo, c))
            if None in (o, h, lo, c):
                continue
            bars.append({"t": int(ts.timestamp()), "o": o, "h": h, "l": lo, "c": c, "v": _clean(v) or 0})
        if not bars:
            raise LookupError(f"No prices found for {symbol}. Check the ticker (non-US ones need a suffix, e.g. D05.SI).")
        first, last = bars[0]["c"], bars[-1]["c"]
        return {"symbol": symbol, "range": rng, "interval": interval, "bars": bars,
                "change": _clean(last / first - 1) if first else None, "intraday": interval.endswith("m")}

    return cached(store, f"terminal:candles:{symbol}:{rng}", 60 if RANGES[rng][1].endswith("m") else 900, make)


def _fmt(v, how, currency=""):
    v = _clean(v)
    if v is None:
        return None
    if how == "big":
        for div, unit in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
            if abs(v) >= div:
                return f"{v / div:.2f}{unit}"
        return f"{v:,.0f}"
    if how == "pct":
        return f"{v * 100:.1f}%"
    if how == "yield":  # Yahoo gives dividendYield as a percent number (0.45 = 0.45%) in yfinance 1.x
        return f"{v:.2f}%" if v >= 0.2 or v == 0 else f"{v * 100:.2f}%"
    if how == "price":
        return f"{v:,.2f}{(' ' + currency) if currency else ''}"
    return f"{v:.2f}"


def profile(store, src, symbol):
    symbol = clean_symbol(symbol)

    def make():
        i = src.info(symbol) or {}
        cur = i.get("currency") or ""
        price = _clean(i.get("regularMarketPrice") or i.get("currentPrice") or i.get("previousClose"))
        prev = _clean(i.get("regularMarketPreviousClose") or i.get("previousClose"))
        return {
            "symbol": symbol,
            "name": i.get("longName") or i.get("shortName") or symbol,
            "exchange": i.get("fullExchangeName") or i.get("exchange") or "",
            "currency": cur,
            "kind": (i.get("quoteType") or "").lower(),
            "sector": " · ".join(x for x in (i.get("sector"), i.get("industry")) if x),
            "country": i.get("country") or "",
            "about": (i.get("longBusinessSummary") or "")[:900],
            "website": i.get("website") or "",
            "price": price,
            "change": _clean(price / prev - 1) if price and prev else None,
            "stats": [{"label": label, "value": val} for key, label, how in PROFILE_KEYS
                      if (val := _fmt(i.get(key), how, cur)) is not None],
            "analysts": {"target": _clean(i.get("targetMeanPrice")), "view": i.get("recommendationKey") or "",
                         "count": i.get("numberOfAnalystOpinions")} if i.get("targetMeanPrice") else None,
        }

    return cached(store, f"terminal:profile:{symbol}", 1800, make)


def financials(store, src, symbol):
    symbol = clean_symbol(symbol)

    def make():
        table = src.income(symbol) or {}
        years = sorted({y for row in table.values() for y in row}, reverse=True)[:4]
        rows = []
        for key, label in FINANCIAL_ROWS:
            vals = table.get(key) or {}
            cells = [_clean(vals.get(y)) for y in years]
            if any(c is not None for c in cells):
                how = "x" if key == "Diluted EPS" else "big"
                rows.append({"label": label, "values": [_fmt(c, how) for c in cells]})
        return {"symbol": symbol, "years": years, "rows": rows}

    return cached(store, f"terminal:fin:{symbol}", 6 * 3600, make)


def _yahoo_article(n):
    c = n.get("content") if isinstance(n.get("content"), dict) else n  # yfinance 1.x nests it under "content"
    url = (c.get("canonicalUrl") or {}).get("url") if isinstance(c.get("canonicalUrl"), dict) else c.get("link")
    when = c.get("pubDate") or c.get("providerPublishTime")
    if isinstance(when, (int, float)):
        when = datetime.fromtimestamp(when, timezone.utc).isoformat()
    source = (c.get("provider") or {}).get("displayName") if isinstance(c.get("provider"), dict) else c.get("publisher")
    return {"headline": c.get("title") or "", "summary": c.get("summary") or "", "source": source or "Yahoo",
            "url": url or "", "ts": when}


def news(store, src, broker, symbol):
    symbol = clean_symbol(symbol)

    def make():
        items = []
        us = not any(c in symbol for c in ".^=") and "-" not in symbol
        if broker is not None and us:
            try:
                since = datetime.now(timezone.utc) - timedelta(days=7)
                for n in reversed(broker.latest_news([symbol], since, limit=20)):
                    ts = n.get("created_at")
                    items.append({"headline": n.get("headline") or "", "summary": n.get("summary") or "",
                                  "source": n.get("source") or "Alpaca", "url": n.get("url") or "",
                                  "ts": ts.isoformat() if hasattr(ts, "isoformat") else ts})
            except Exception:  # noqa: BLE001 - fall back to Yahoo below
                items = []
        if not items:
            items = [a for a in (_yahoo_article(n) for n in src.news(symbol)) if a["headline"]]
        return {"symbol": symbol, "items": items[:15]}

    return cached(store, f"terminal:news:{symbol}", 600, make)


def macro(store, src):
    def make():
        out = []
        for series, name, unit, how in MACRO:
            try:
                pts = src.fred(series)
            except Exception as e:  # noqa: BLE001 - one series failing shouldn't hide the rest
                out.append({"series": series, "name": name, "error": str(e)[:120]})
                continue
            if how == "yoy" and len(pts) > 12:
                pts = [(pts[i][0], (pts[i][1] / pts[i - 12][1] - 1) * 100) for i in range(12, len(pts))]
            elif how == "change" and len(pts) > 1:
                pts = [(pts[i][0], pts[i][1] - pts[i - 1][1]) for i in range(1, len(pts))]
            if not pts:
                out.append({"series": series, "name": name, "error": "no data"})
                continue
            last, prev = pts[-1], (pts[-2] if len(pts) > 1 else None)
            year_ago = next((p for p in reversed(pts) if p[0] <= str(int(last[0][:4]) - 1) + last[0][4:]), None)
            out.append({"series": series, "name": name, "unit": unit, "date": last[0], "value": round(last[1], 2),
                        "prev": round(prev[1], 2) if prev else None,
                        "year_ago": round(year_ago[1], 2) if year_ago else None,
                        "spark": [round(p[1], 3) for p in pts[-60:]]})
        return {"items": out}

    return cached(store, "terminal:macro", 6 * 3600, make)


def search(store, src, query):
    q = str(query or "").strip()[:40]
    if not q:
        return {"items": []}

    def make():
        return {"items": [{"symbol": r.get("symbol"), "name": r.get("longname") or r.get("shortname") or "",
                           "exchange": r.get("exchDisp") or r.get("exchange") or "",
                           "kind": r.get("typeDisp") or r.get("quoteType") or ""}
                          for r in src.search(q) if r.get("symbol")]}

    return cached(store, f"terminal:search:{q.lower()}", 3600, make)


# Watchlist, kept in bot_state "terminal_watchlist"

def watchlist(store):
    saved = store.get_state("terminal_watchlist")
    return list(saved) if isinstance(saved, list) else list(DEFAULT_WATCHLIST)


def set_watchlist(store, symbols):
    clean, seen = [], set()
    for s in symbols or []:
        s = clean_symbol(s)
        if s not in seen:
            seen.add(s)
            clean.append(s)
    clean = clean[:MAX_WATCHLIST]
    store.set_state("terminal_watchlist", clean)
    return clean


def watch_quotes(store, src):
    symbols = watchlist(store)
    if not symbols:
        return {"symbols": [], "quotes": []}

    def make():
        closes = src.closes(symbols)
        return [{"symbol": s, "last": _clean(p[-1][1]) if (p := closes.get(s)) else None,
                 "change": _clean(p[-1][1] / p[-2][1] - 1) if p and len(p) > 1 and p[-2][1] else None}
                for s in symbols]

    return {"symbols": symbols, "quotes": cached(store, "terminal:watch:" + ",".join(symbols), 120, make)}


# Quick backtest: one rule on one market against buy-and-hold. A sketch to look at, never a reason to trade:
# only nightly research's rules decide what goes on paper.

BT_COST = 0.001  # per side: 0.1% for fees and slippage, twice research's swing cost, to stay on the safe side
BT_RULES = {  # rule -> (name, {param: (low, high, default)}, how to read it)
    "trend": ("Above its average", {"days": (10, 300, 200)}, "Hold while the price is above its {days}-day average."),
    "cross": ("Fast average above slow", {"fast": (5, 100, 50), "slow": (20, 300, 200)},
              "Hold while the {fast}-day average is above the {slow}-day average."),
    "breakout": ("Breakout", {"entry_days": (10, 150, 55), "exit_days": (5, 80, 20)},
                 "Buy a new {entry_days}-day high; sell a new {exit_days}-day low."),
    "mean_reversion": ("Buy the dip", {"rsi_days": (2, 14, 2), "entry": (2, 35, 10), "trend_days": (50, 300, 200),
                                        "exit_days": (2, 20, 5)},
                       "Buy when the {rsi_days}-day RSI falls below {entry} in an uptrend ({trend_days}-day average); "
                       "sell when the price closes above its {exit_days}-day average."),
    "absolute_momentum": ("Up over the past year", {"lookback": (21, 378, 252)},
                          "Hold while the price is higher than {lookback} trading days ago."),
}
BT_YEARS = (1, 30, 10)


def _bt_params(rule, params):
    spec = BT_RULES[rule][1]
    out = {}
    for k, (lo, hi, d) in spec.items():
        v = _clean((params or {}).get(k))
        out[k] = int(min(max(v, lo), hi)) if v is not None else d
    if rule == "cross" and out["fast"] >= out["slow"]:
        raise ValueError("The fast average needs fewer days than the slow one.")
    return out


def _bt_signal(rule, p, close):
    import pandas as pd

    from ..research import engine

    frame = close.to_frame("x")
    if rule == "cross":
        return (close.rolling(p["fast"]).mean() > close.rolling(p["slow"]).mean()).astype(float)
    sig = engine.SIGNALS[rule](frame, **p)["x"]
    return pd.Series(sig, index=close.index).astype(float)


def quick_backtest(store, src, symbol, rule="trend", params=None, years=10, short=False, cost=BT_COST):
    import numpy as np
    import pandas as pd

    from .. import backtest as bt
    from ..research import engine

    symbol = clean_symbol(symbol)
    if rule not in BT_RULES:
        raise ValueError(f"Rule must be one of {', '.join(BT_RULES)}.")
    p = _bt_params(rule, params)
    years = int(min(max(_clean(years) or BT_YEARS[2], BT_YEARS[0]), BT_YEARS[1]))
    cost = min(max(_clean(cost) if _clean(cost) is not None else BT_COST, 0.0), 0.01)

    def prices():
        rows = src.history(symbol, "max", "1d")
        s = pd.Series({ts.date(): _clean(c) for ts, _, _, _, c, _ in rows}, dtype=float).dropna()
        s.index = pd.to_datetime(s.index)
        return s.sort_index()

    close = cached(store, f"terminal:daily:{symbol}", 3600, prices)
    if len(close) < 300:
        raise LookupError(f"{symbol} has under 300 days of prices: not enough to test a rule.")
    warmup = max(v for v in p.values())  # signals need this many days before they mean anything
    start = close.index[-1] - pd.DateOffset(years=years)
    sig = _bt_signal(rule, p, close)
    if not short:
        sig = sig.clip(lower=0.0)
    first = max(close.index.searchsorted(start), warmup)
    close, sig = close.iloc[first:], sig.iloc[first:]
    if len(close) < 120:
        raise LookupError(f"{symbol} doesn't have enough history for {years} years of this rule.")
    w = sig.to_frame("x")
    net, held = bt.backtest(w, close.to_frame("x"), cost)  # decides at the close, holds from the next day
    hold = close.pct_change().fillna(0.0)
    held = held["x"]
    changes = held.diff().abs().fillna(held.abs())
    trades = int((changes > 0).sum())

    def score(r):
        s = engine.stats(r)
        return s and {k: s[k] for k in ("growth", "vol", "sharpe", "worst_drop")}

    yearly = []
    for y, grp in net.groupby(net.index.year):
        h = hold.loc[grp.index]
        yearly.append({"year": int(y), "rule": float((1 + grp).prod() - 1), "hold": float((1 + h).prod() - 1)})
    eq, eq_hold = (1 + net).cumprod(), (1 + hold).cumprod()
    step = max(1, len(eq) // 600)  # about 600 points is plenty for a chart
    curve = [{"t": int(pd.Timestamp(d).timestamp()), "rule": round(float(a), 4), "hold": round(float(b), 4)}
             for d, a, b in list(zip(eq.index, eq.values, eq_hold.values))[::step]]
    if curve[-1]["t"] != int(eq.index[-1].timestamp()):
        curve.append({"t": int(eq.index[-1].timestamp()), "rule": round(float(eq.iloc[-1]), 4),
                      "hold": round(float(eq_hold.iloc[-1]), 4)})
    rule_s, hold_s = score(net), score(hold)
    beats = bool(rule_s and hold_s and rule_s["sharpe"] > hold_s["sharpe"])
    return {
        "symbol": symbol, "rule": rule, "name": BT_RULES[rule][0], "params": p, "short": bool(short),
        "explain": BT_RULES[rule][2].format(**p) + (" Short when the rule says the opposite." if short else ""),
        "from": str(close.index[0].date()), "to": str(close.index[-1].date()), "years": years, "cost": cost,
        "rule_stats": rule_s, "hold_stats": hold_s, "trades": trades,
        "in_market": float((held != 0).mean()), "yearly": yearly, "curve": curve,
        "beats_hold": beats,
        "idea": (f"On {symbol}: {BT_RULES[rule][2].format(**p)} In a quick test over {years} years it "
                 f"{'beat' if beats else 'did not beat'} buy-and-hold on Sharpe "
                 f"({rule_s['sharpe']:.2f} vs {hold_s['sharpe']:.2f})." if rule_s and hold_s else ""),
        "warning": "A quick sketch on one market with no locked test years, made to look at, not to trade. "
                   "Trying many rules on one chart makes one look good by luck; send it to research to test it properly.",
    }


def backtest_rules():
    return {"rules": [{"rule": k, "name": n, "params": [{"name": p, "low": lo, "high": hi, "default": d}
                                                       for p, (lo, hi, d) in spec.items()], "explain": e}
                      for k, (n, spec, e) in BT_RULES.items()],
            "cost": BT_COST, "years": {"low": BT_YEARS[0], "high": BT_YEARS[1], "default": BT_YEARS[2]}}
