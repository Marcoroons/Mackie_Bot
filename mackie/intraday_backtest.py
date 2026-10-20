"""Day-trading backtests on intraday bars: at most one trade per symbol per day, always flat before the close.

A rule looks at one day's bars and returns a Signal: enter at the open of bar `entry_i` (the bar after the one that
triggered it, so nothing is seen early), with a stop and a target. While in the trade, each bar is checked for the
stop first and then the target (the cautious order when a bar touches both). Whatever is still open is sold at the
open of the 15:50 bar.
"""
from dataclasses import dataclass, field
from datetime import time

import numpy as np
import pandas as pd

EXIT_AT = time(15, 50)
LAST_ENTRY = time(15, 0)


@dataclass
class Signal:
    entry_i: int
    stop: float
    target: float


def sessions(bars):
    """Split regular-hours bars (indexed in New York time) into one DataFrame per day."""
    bars = bars.between_time("09:30", "15:59")
    return [day for _, day in bars.groupby(bars.index.date) if len(day) >= 10]


def opening_range_breakout(day, prev_close=None, minutes=15, r_multiple=2.0):
    """The minute bot's rule: buy a break above the first `minutes`' high, stop at its low, target r x the risk."""
    n = max(1, minutes // _bar_minutes(day))
    high, low = day["high"].iloc[:n].max(), day["low"].iloc[:n].min()
    for i in range(n, len(day) - 1):
        if day.index[i].time() >= LAST_ENTRY:
            break
        price = day["close"].iloc[i]
        if price > high:
            return Signal(i + 1, low, price + r_multiple * (price - low))
    return None


def gap_fade(day, prev_close=None, gap_pct=0.5, stop_pct=1.0):
    """Buy a gap down of at least gap_pct% after the first bar, aiming for yesterday's close."""
    if prev_close is None:
        return None
    open_ = day["open"].iloc[0]
    if open_ > prev_close * (1 - gap_pct / 100):
        return None
    return Signal(1, open_ * (1 - stop_pct / 100), prev_close)


def vwap_reversion(day, prev_close=None, drop_pct=0.5, stop_pct=1.0):
    """After 10:00, buy when the price is drop_pct% below the day's volume-weighted average, aiming back to it."""
    typical = (day["high"] + day["low"] + day["close"]) / 3
    vwap = (typical * day["volume"]).cumsum() / day["volume"].cumsum().replace(0, np.nan)
    for i in range(len(day) - 1):
        t = day.index[i].time()
        if t < time(10, 0):
            continue
        if t >= LAST_ENTRY:
            break
        price = day["close"].iloc[i]
        if price < vwap.iloc[i] * (1 - drop_pct / 100):
            return Signal(i + 1, price * (1 - stop_pct / 100), vwap.iloc[i])
    return None


def simulate(day, signal, cost):
    """Play one signal through the day's bars. Returns the trade, or None if there was nothing to enter."""
    if signal is None or signal.entry_i >= len(day):
        return None
    entry_time = day.index[signal.entry_i]
    if entry_time.time() >= EXIT_AT:
        return None
    entry = day["open"].iloc[signal.entry_i]
    if entry <= signal.stop:  # opened through the stop already
        return None
    exit_price, exit_time, why = None, None, "close"
    for i in range(signal.entry_i, len(day)):
        t = day.index[i]
        if t.time() >= EXIT_AT:
            exit_price, exit_time = day["open"].iloc[i], t
            break
        low, high, open_ = day["low"].iloc[i], day["high"].iloc[i], day["open"].iloc[i]
        if low <= signal.stop:
            exit_price, exit_time, why = min(open_, signal.stop), t, "stop"  # a gap through the stop fills worse
            break
        if high >= signal.target:
            exit_price, exit_time, why = max(open_, signal.target), t, "target"
            break
    if exit_price is None:
        exit_price, exit_time = day["close"].iloc[-1], day.index[-1]
    return {"entry_time": entry_time, "entry": entry, "stop": signal.stop, "exit_time": exit_time, "exit": exit_price,
            "exit_reason": why,
            "return": exit_price / entry - 1 - 2 * cost}


def run(bars, rule, cost=0.0003, **params):
    """Backtest one rule on one symbol. Returns (daily returns indexed by date, trades)."""
    trades, daily, prev_close = [], {}, None
    for day in sessions(bars):
        trade = simulate(day, rule(day, prev_close=prev_close, **params), cost)
        date = pd.Timestamp(day.index[0].date())
        daily[date] = trade["return"] if trade else 0.0
        if trade:
            trades.append(trade)
        prev_close = day["close"].iloc[-1]
    return pd.Series(daily, dtype=float), pd.DataFrame(trades)


def hold_returns(bars):
    """Daily close-to-close returns, to compare against simply owning the symbol."""
    closes = pd.Series({pd.Timestamp(d.index[0].date()): d["close"].iloc[-1] for d in sessions(bars)})
    return closes.pct_change().fillna(0.0)


def stats(daily, trades=None):
    if daily.empty:
        return {}
    equity = (1 + daily).cumprod()
    years = max(len(daily) / 252, 1e-9)
    out = {
        "Growth per year": equity.iloc[-1] ** (1 / years) - 1,
        "Sharpe": daily.mean() / daily.std() * np.sqrt(252) if daily.std() > 0 else np.nan,
        "Worst drop": (equity / equity.cummax() - 1).min(),
        "$10k becomes": 10_000 * equity.iloc[-1],
    }
    if trades is not None:
        n = len(trades)
        out["Trades per year"] = n / years
        out["Win rate"] = (trades["return"] > 0).mean() if n else np.nan
        out["Average trade"] = trades["return"].mean() if n else np.nan
    return out


def _bar_minutes(day):
    if len(day) < 2:
        return 1
    return max(1, int((day.index[1] - day.index[0]).total_seconds() // 60))


@dataclass
class DayRule:
    fn: object
    params: dict = field(default_factory=dict)  # name -> (label, default, low, high, step)
    about: str = ""


RULES = {
    "Opening range breakout": DayRule(
        opening_range_breakout,
        {"minutes": ("Opening range (minutes)", 15, 5, 60, 5), "r_multiple": ("Target (x the risk)", 2.0, 0.5, 4.0, 0.5)},
        "The minute bot's rule. Buy a break above the opening range's high, stop at its low."),
    "Gap fade": DayRule(
        gap_fade,
        {"gap_pct": ("Minimum gap down (%)", 0.5, 0.2, 3.0, 0.1), "stop_pct": ("Stop below the open (%)", 1.0, 0.3, 3.0, 0.1)},
        "Buy a gap down after the first bar and aim for yesterday's close."),
    "VWAP reversion": DayRule(
        vwap_reversion,
        {"drop_pct": ("Buy this far below VWAP (%)", 0.5, 0.2, 2.0, 0.1), "stop_pct": ("Stop below entry (%)", 1.0, 0.3, 3.0, 0.1)},
        "After 10:00, buy a stretch below the day's average price and aim back to it."),
}
