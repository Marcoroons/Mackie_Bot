"""The daily backtest engine that research runs every strategy through (mackie/research/engine.py).

A strategy is a table of target weights (date x ticker, 1.0 = 100% of the account). The engine holds those weights
from the next day (no look-ahead) and charges a cost on every change. `rsi` and `_state_machine` are the two pieces
of signal maths the research recipes share.
"""
import numpy as np

COST_PER_SIDE = 0.0005


def backtest(weights, close, cost=COST_PER_SIDE):
    weights = weights.reindex(close.index).fillna(0.0)
    daily_returns = close.pct_change().fillna(0.0)
    held = weights.shift(1).fillna(0.0)  # decide today, hold from tomorrow
    gross = (held * daily_returns).sum(axis=1)
    turnover = held.diff().abs().sum(axis=1)
    turnover.iloc[0] = held.iloc[0].abs().sum()
    return gross - turnover * cost, held


def rsi(price, days=2):
    change = price.diff()
    up = change.clip(lower=0).ewm(alpha=1 / days, adjust=False).mean()
    down = (-change.clip(upper=0)).ewm(alpha=1 / days, adjust=False).mean()
    return 100 - 100 / (1 + up / down)


def _state_machine(enter, leave):
    in_trade, out = False, []
    for e, x in zip(enter, leave):
        if not in_trade and e:
            in_trade = True
        elif in_trade and x:
            in_trade = False
        out.append(1.0 if in_trade else 0.0)
    return np.array(out)
