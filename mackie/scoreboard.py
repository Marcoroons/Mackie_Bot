"""The Claude desk's 3-month test: does Claude trading the account beat simply holding SPY?

The first nightly run saves bot_state "claude_scoreboard" = {start, end (start + 3 months), start_equity, start_spy}.
Every nightly run after that updates the account's growth since the start (the broker's equity, or the latest equity
snapshot) against SPY's (its latest daily close), and the days left. On the end date marco gets one message with the
result and a recommendation: keep Claude trading if it beat SPY, otherwise switch it to overseer only (no trades) in
Settings > Who trades. The code never switches it itself. After the end date the numbers stay as they were.
"""
from datetime import date

import pandas as pd

from .store import now

STATE = "claude_scoreboard"
MONTHS = 3


def _equity(broker, store):
    if broker is not None:
        try:
            return float(broker.account()["equity"])
        except Exception as e:  # Alpaca down: the latest snapshot will do
            print(f"scoreboard: couldn't read the account ({e})")
    snaps = store.recent("equity_snapshots", limit=1)
    return float(snaps[0]["equity"]) if snaps and snaps[0].get("equity") else None


def _spy(close):
    if close is None or "SPY" not in close:
        return None
    spy = close["SPY"].dropna()
    return float(spy.iloc[-1]) if len(spy) else None


def update(store, broker, close, today=None):
    """Starts the scoreboard on the first run, then updates it. Returns it, or None if it couldn't start yet."""
    today = today or now().date()
    sb = store.get_state(STATE) or {}
    if sb.get("verdict_sent"):
        return sb  # the test is over: keep the final numbers
    equity, spy = _equity(broker, store), _spy(close)
    if not sb.get("start"):
        if not equity or not spy:
            return None
        end = (pd.Timestamp(today) + pd.DateOffset(months=MONTHS)).date()
        sb = {"start": today.isoformat(), "end": end.isoformat(), "start_equity": equity, "start_spy": spy}
    if equity:
        sb.update(equity=equity, growth=equity / sb["start_equity"] - 1)
    if spy:
        sb.update(spy=spy, spy_growth=spy / sb["start_spy"] - 1)
    end = date.fromisoformat(sb["end"])
    sb.update(days_left=max(0, (end - today).days), updated=now().isoformat())
    if today >= end and sb.get("growth") is not None and sb.get("spy_growth") is not None:
        sb["beat_spy"] = sb["growth"] > sb["spy_growth"]
        from .notify import notify

        notify("Claude desk: the 3-month test is over", "The Claude desk's test against SPY has ended. Tap to see it.",
               detail=verdict(sb), store=store)
        sb["verdict_sent"] = today.isoformat()
    store.set_state(STATE, sb)
    return sb


def verdict(sb):
    result = (f"From {sb['start']} to {sb['end']} the account grew {sb['growth']:+.1%}, SPY {sb['spy_growth']:+.1%}.")
    if sb["growth"] > sb["spy_growth"]:
        return (f"{result} Claude beat SPY, so my recommendation is to keep it trading. Nothing changes unless you "
                "change it.")
    return (f"{result} Claude didn't beat SPY, so my recommendation is to switch it to overseer only (no trades): "
            "Settings > Who trades > Overseer. Nothing changes until you do.")


def line(store):
    """One line for Telegram /status and the daily report, or None before the first nightly run."""
    sb = store.get_state(STATE) or {}
    if not sb.get("start") or sb.get("growth") is None or sb.get("spy_growth") is None:
        return None
    score = f"{sb['growth']:+.1%} vs SPY {sb['spy_growth']:+.1%}"
    if sb.get("verdict_sent"):
        return (f"Claude desk test (ended {sb['end']}): {score}, "
                + ("beat SPY: keep it trading." if sb.get("beat_spy") else "behind SPY: switch to overseer only."))
    return f"Claude desk test: {score} since {sb['start']}, {sb['days_left']} days left (ends {sb['end']})"
