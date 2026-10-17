"""Opening range breakout (day trading).

The first 15 minutes after the 9:30 ET open set a high and low (the "opening range"). If price later breaks
above the high, buy, with a stop at the range low and a profit target 2x the risk. One trade per symbol per day,
no new entries after 15:00, and everything is closed by 15:50 so nothing is held overnight.
"""
from datetime import time

import pandas as pd

ET = "America/New_York"
OPEN = time(9, 30)
RANGE_END = time(9, 45)
LAST_ENTRY = time(15, 0)
FLAT_AT = time(15, 50)
REWARD_TO_RISK = 2.0


def opening_range(bars, session_date):
    """High and low of the 9:30-9:45 ET bars, or None if they aren't all in yet."""
    if bars is None or bars.empty:
        return None
    et = bars.tz_convert(ET) if bars.index.tz is not None else bars.tz_localize("UTC").tz_convert(ET)
    today = et[et.index.date == session_date]
    window = today[(today.index.time >= OPEN) & (today.index.time < RANGE_END)]
    if len(window) < 5:  # IEX can skip quiet minutes; need a reasonable sample
        return None
    return float(window["high"].max()), float(window["low"].min())


def decide(bars, now_et, has_position, traded_today):
    """Returns {"action": "buy" | "close" | "hold", ...} for one symbol."""
    bars = bars if bars is not None else pd.DataFrame()
    if has_position and now_et.time() >= FLAT_AT:
        return {"action": "close", "reason": "end of day, flatten"}
    if has_position:
        return {"action": "hold", "reason": "in trade; bracket order manages the exit"}
    if traded_today:
        return {"action": "hold", "reason": "already traded today"}
    if now_et.time() < RANGE_END:
        return {"action": "hold", "reason": "opening range still forming"}
    if now_et.time() >= LAST_ENTRY:
        return {"action": "hold", "reason": "too late for new entries"}
    rng = opening_range(bars, now_et.date())
    if rng is None:
        return {"action": "hold", "reason": "not enough opening-range bars"}
    high, low = rng
    last = float(bars["close"].iloc[-1])
    if last <= high:
        return {"action": "hold", "reason": f"no breakout (last {last:.2f} <= range high {high:.2f})", "range_high": high, "range_low": low}
    risk = last - low
    return {
        "action": "buy",
        "entry": last,
        "stop": low,
        "target": last + REWARD_TO_RISK * risk,
        "range_high": high,
        "range_low": low,
        "reason": f"broke above opening range high {high:.2f}",
    }
