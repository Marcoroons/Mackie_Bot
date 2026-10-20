"""Replays the three live bots on history, with the same rules, sizes and limits as mackie/bots.py.

Each replay returns the bot's daily return on its own budget (its share of the account) plus its trades.
`combine` blends them by allocation into one account, like the shared Alpaca paper account.
"""
from datetime import time
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from . import backtest as bt
from . import intraday_backtest as ib

ET = ZoneInfo("America/New_York")
OPEN, CLOSE = time(9, 30), time(16, 0)


# Minute trader: opening range breakout, sized like RiskManager.size_by_risk

def replay_intraday(bars_by_symbol, settings, cost=0.0003):
    """bars_by_symbol: {symbol: 5-minute bars in New York time}."""
    trades = []
    for symbol in settings.intraday_symbols:
        bars = bars_by_symbol.get(symbol)
        if bars is None or bars.empty:
            continue
        _, t = ib.run(bars, ib.opening_range_breakout, cost=cost, minutes=15, r_multiple=2.0)
        if not t.empty:
            trades.append(t.assign(symbol=symbol))
    if not trades:
        return pd.Series(dtype=float), pd.DataFrame()
    trades = pd.concat(trades).sort_values("entry_time").reset_index(drop=True)
    # Share of the bot's budget per trade: lose at most risk_per_trade at the stop, at most max_position_pct of the
    # whole account, and never more than the budget left that day
    max_share = settings.max_position_pct / settings.alloc_intraday
    risk = (trades["entry"] - trades["stop"]) / trades["entry"]
    trades["share"] = np.minimum(settings.risk_per_trade / risk, max_share)
    trades["date"] = trades["entry_time"].dt.tz_localize(None).dt.normalize()
    for _, day in trades.groupby("date"):
        left = 1.0
        for i in day.index:
            trades.loc[i, "share"] = min(trades.loc[i, "share"], left)
            left -= trades.loc[i, "share"]
    trades = trades[trades["share"] > 1e-9]  # the live bot skips a trade once the day's budget is used up
    days = sorted({pd.Timestamp(d) for bars in bars_by_symbol.values() for d in np.unique(bars.index.date)})
    daily = (trades["share"] * trades["return"]).groupby(trades["date"]).sum().reindex(days, fill_value=0.0)
    return daily, trades


# Weekly trader: dual momentum, rebalanced weekly

def replay_weekly(close, settings, cost=0.0005):
    weights = bt.dual_momentum(close, settings.weekly_risky, settings.weekly_safe, settings.weekly_cash, every="W")
    net, held = bt.backtest(weights, close, cost)
    return net, held


# News trader: Claude-scored headlines on daily prices

def _entry_slot(published, days):
    """When the live bot could act on news published at `published`, using daily bars:
    before the open -> that day's open; during the session -> that day's close (the live bot is quicker, so this
    is cautious); after the close -> the next day's open. Returns (date index, "open"|"close") or None."""
    ts = pd.Timestamp(published)
    ts = (ts.tz_localize("UTC") if ts.tzinfo is None else ts).tz_convert(ET)
    day = pd.Timestamp(ts.date())
    i = days.searchsorted(day)
    if i >= len(days):
        return None
    if days[i] != day or ts.time() < OPEN:
        return i, "open"
    if ts.time() < CLOSE:
        return i, "close"
    return (i + 1, "open") if i + 1 < len(days) else None


def replay_news(scores, ohlc, settings, cost=0.0005, max_age_hours=18):
    """scores: rows like news_history (symbol, published_at, sentiment, confidence, materiality, headline).
    ohlc: {symbol: daily DataFrame with open/high/low/close, indexed by date}."""
    days = pd.DatetimeIndex(sorted(set().union(*[set(df.index) for df in ohlc.values()]))) if ohlc else pd.DatetimeIndex([])
    if scores.empty or days.empty:
        return pd.Series(dtype=float), pd.DataFrame()
    s = settings
    share = min(1 / s.news_max_positions, s.max_position_pct / s.alloc_news)
    events = []
    for row in scores.sort_values("published_at").itertuples():
        slot = _entry_slot(row.published_at, days)
        if slot is None or row.symbol not in ohlc:
            continue
        acted_at = days[slot[0]] + (pd.Timedelta(hours=9.5) if slot[1] == "open" else pd.Timedelta(hours=16))
        published = pd.Timestamp(row.published_at)
        published = (published.tz_localize("UTC") if published.tzinfo is None else published).tz_convert(ET).tz_localize(None)
        if acted_at - published > pd.Timedelta(hours=max_age_hours):
            continue  # the live bot ignores stale news
        events.append((slot, row))

    open_trades, trades = {}, []
    daily = pd.Series(0.0, index=days)

    def close_trade(sym, i, price, reason):
        t = open_trades.pop(sym)
        t.update(exit_date=days[i], exit=price, exit_reason=reason)
        trades.append(t)

    by_day = {}
    for (i, when), row in events:
        by_day.setdefault(i, []).append((when, row))

    for i, day in enumerate(days):
        # Exits for positions entered on earlier days: time limit at the open, then gap, stop, target, negative news
        for sym in list(open_trades):
            t, bar = open_trades[sym], ohlc[sym].loc[day] if day in ohlc[sym].index else None
            if bar is None:
                continue
            if np.busday_count(t["entry_date"].date(), day.date()) >= s.news_hold_days:
                close_trade(sym, i, bar["open"], f"held {s.news_hold_days} trading days")
                continue
            if t["entry_date"] == day and t["entry_when"] == "close":
                continue
            stop, target = t["entry"] * (1 - s.news_stop_pct), t["entry"] * (1 + s.news_target_pct)
            check_from_open = t["entry_date"] != day
            if check_from_open and bar["open"] <= stop:
                close_trade(sym, i, bar["open"], "stop (gap)")
            elif bar["low"] <= stop:
                close_trade(sym, i, stop, "stop")
            elif check_from_open and bar["open"] >= target:
                close_trade(sym, i, bar["open"], "target (gap)")
            elif bar["high"] >= target:
                close_trade(sym, i, target, "target")
        # News acted on today, in the order the bot would see it
        for when, row in sorted(by_day.get(i, []), key=lambda x: (x[0] != "open", x[1].published_at)):
            sym = row.symbol
            if day not in ohlc[sym].index:
                continue
            price = ohlc[sym].loc[day, when]
            negative = row.sentiment <= -s.news_min_sentiment and row.confidence >= s.news_min_confidence
            if negative and sym in open_trades:
                close_trade(sym, i, price, f"negative news: {row.headline[:80]}")
                continue
            if (sym in open_trades or len(open_trades) >= s.news_max_positions or row.sentiment < s.news_min_sentiment
                    or row.confidence < s.news_min_confidence or row.materiality not in ("medium", "high")):
                continue
            open_trades[sym] = {"symbol": sym, "entry_date": day, "entry_when": when, "entry": price,
                                "headline": row.headline, "sentiment": row.sentiment}
            if when == "open":  # can still hit its stop or target the same day
                bar = ohlc[sym].loc[day]
                stop, target = price * (1 - s.news_stop_pct), price * (1 + s.news_target_pct)
                if bar["low"] <= stop:
                    close_trade(sym, i, stop, "stop")
                elif bar["high"] >= target:
                    close_trade(sym, i, target, "target")
    for sym in list(open_trades):  # still open at the end: value at the last close
        last = ohlc[sym]["close"].iloc[-1]
        close_trade(sym, len(days) - 1, last, "still open")

    # Daily returns: mark each trade to the close every day it's held, plus costs on entry and exit
    for t in trades:
        closes = ohlc[t["symbol"]]["close"].loc[t["entry_date"]:t["exit_date"]]
        path = closes.copy()
        path.iloc[-1] = t["exit"]
        prev = pd.concat([pd.Series([t["entry"]], index=[t["entry_date"] - pd.Timedelta(days=1)]), path.iloc[:-1]])
        moves = path.values / prev.values - 1
        daily.loc[path.index] += share * moves
        daily.loc[t["entry_date"]] -= share * cost
        daily.loc[t["exit_date"]] -= share * cost
        t["return"] = t["exit"] / t["entry"] - 1 - 2 * cost
    return daily, pd.DataFrame(trades)


def combine(daily_by_bot, settings):
    """One account: each bot's daily return weighted by its allocation; unused money earns nothing."""
    alloc = {"intraday": settings.alloc_intraday, "weekly": settings.alloc_weekly, "news": settings.alloc_news}
    frame = pd.DataFrame(daily_by_bot).dropna()  # only the days every bot has data for
    return sum(frame[b] * alloc[b] for b in frame.columns)
