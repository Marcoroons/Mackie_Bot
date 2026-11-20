"""The market stress gauge: how nervous the US stock market is, from SPY's own prices.

Two plain signals, both from daily closes, worked out every night by the worker and saved in bot_state
"market_stress":
- Trend: is SPY below its 200-day average?
- Swings: how big SPY's daily moves were over the last 20 trading days, against their usual size over the last
  five years (the median of every 20-day stretch). STRESS_SWINGS (1.5) times usual or more counts as big.

Levels: "calm" (neither), "cautious" (one of the two) and "stressed" (both). While the market is stressed the
stocks desk may only have STRESS_EXPOSURE (Settings; default 100%, so no cut until marco lowers it) of its usual "most invested at once" in
positions. Prices react to news faster than any headline reader, so a CEO change or an election shock shows up
here within a day without reading a single headline. The desks still read the news themselves; this is the code
rule underneath them.
"""
import numpy as np
import pandas as pd

from .store import now

STATE = "market_stress"
TREND_DAYS = 200
SWING_DAYS = 20
NORMAL_YEARS = 5
STRESS_SWINGS = 1.5
LEVELS = {"calm": "Calm: SPY is above its 200-day average and its swings are normal",
          "cautious": "Cautious: one warning sign (SPY under its 200-day average, or swings much bigger than usual)",
          "stressed": "Stressed: SPY is under its 200-day average and swinging much more than usual"}


def gauge(spy):
    """The stress level from SPY's daily closes (a Series, oldest first). None if there isn't enough history."""
    spy = pd.Series(spy).dropna()
    if len(spy) < TREND_DAYS + SWING_DAYS:
        return None
    r = spy.pct_change().dropna()
    vol = r.rolling(SWING_DAYS).std() * np.sqrt(252)
    usual = float(vol.tail(252 * NORMAL_YEARS).median())
    price, avg = float(spy.iloc[-1]), float(spy.tail(TREND_DAYS).mean())
    swings = float(vol.iloc[-1]) / usual if usual > 0 else 1.0
    below, wild = price < avg, swings >= STRESS_SWINGS
    level = "stressed" if below and wild else "cautious" if below or wild else "calm"
    return {"level": level, "text": LEVELS[level], "as_of": spy.index[-1].date().isoformat(),
            "spy": round(price, 2), "spy_vs_200d": round(price / avg - 1, 4),
            "swings_vs_usual": round(swings, 2), "spy_from_high": round(price / float(spy.tail(252).max()) - 1, 4)}


def update(store, close):
    """Tonight's gauge, saved for the desks and the website. Returns it."""
    if close is None or "SPY" not in close:
        return None
    g = gauge(close["SPY"])
    if g:
        store.set_state(STATE, {**g, "updated": now().isoformat()})
    return g


def current(store):
    return store.get_state(STATE) or None


def exposure_cap(settings, store):
    """The share of equity the stocks desk may have invested right now."""
    g = current(store)
    cut = settings.stress_exposure if g and g.get("level") == "stressed" else 1.0
    return settings.max_exposure * cut
