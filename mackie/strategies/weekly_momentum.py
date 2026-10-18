"""Dual momentum (weekly rebalance).

Compare the last 12 months' return of US stocks (SPY) and international stocks (EFA). Hold the winner if it beat
short-term Treasuries (SHY); otherwise hold bonds (AGG). Checked once a week.
"""

LOOKBACK_DAYS = 252


def decide(closes, risky, safe, cash, lookback=LOOKBACK_DAYS):
    """closes: DataFrame of daily closes (columns = symbols). Returns the symbol to hold and the momentum numbers."""
    needed = [*risky, cash]
    if len(closes) <= lookback or any(s not in closes for s in needed):
        return None, {}
    momentum = (closes.iloc[-1] / closes.iloc[-1 - lookback] - 1).to_dict()
    best = max(risky, key=lambda s: momentum[s])
    pick = best if momentum[best] > momentum[cash] else safe
    return pick, {s: round(float(v), 4) for s, v in momentum.items() if s in (*risky, safe, cash)}
