"""Daily backtesting engine and the four strategies from the strategy lab notebook.

Every strategy returns a table of target weights (date x ticker, 1.0 = 100% of the account). The engine holds
those weights from the next day (no look-ahead) and charges a cost on every change.
"""
import numpy as np
import pandas as pd

COST_PER_SIDE = 0.0005


def backtest(weights, close, cost=COST_PER_SIDE):
    weights = weights.reindex(close.index).fillna(0.0)
    daily_returns = close.pct_change().fillna(0.0)
    held = weights.shift(1).fillna(0.0)  # decide today, hold from tomorrow
    gross = (held * daily_returns).sum(axis=1)
    turnover = held.diff().abs().sum(axis=1)
    turnover.iloc[0] = held.iloc[0].abs().sum()
    return gross - turnover * cost, held


def scorecard(net, held, start=None, end=None):
    r, h = net.loc[start:end], held.loc[start:end]
    if r.empty:
        return {}
    equity = (1 + r).cumprod()
    years = max(len(r) / 252, 1e-9)
    entries = ((h > 0) & (h.shift(1).fillna(0) <= 0)).sum().sum()
    return {
        "Growth per year": equity.iloc[-1] ** (1 / years) - 1,
        "Volatility": r.std() * np.sqrt(252),
        "Sharpe": r.mean() / r.std() * np.sqrt(252) if r.std() > 0 else np.nan,
        "Worst drop": (equity / equity.cummax() - 1).min(),
        "Time invested": (h.sum(axis=1) > 0).mean(),
        "Trades per year": entries / years,
        "$10k becomes": 10_000 * equity.iloc[-1],
    }


def _empty(close):
    return pd.DataFrame(0.0, index=close.index, columns=close.columns)


def buy_and_hold(close, ticker="SPY"):
    w = _empty(close)
    w[ticker] = 1.0
    return w


def trend_filter(close, ticker="SPY", days=200):
    w = _empty(close)
    w[ticker] = (close[ticker] > close[ticker].rolling(days).mean()).astype(float)
    return w


def dual_momentum(close, risky=("SPY", "EFA"), safe="AGG", cash="SHY", lookback=252):
    momentum = close.pct_change(lookback)
    month_ends = close.groupby(close.index.to_period("M")).tail(1).index
    w = pd.DataFrame(np.nan, index=close.index, columns=close.columns)
    for day in month_ends:
        m = momentum.loc[day]
        if m[list(risky) + [cash]].isna().any():
            continue
        best = m[list(risky)].idxmax()
        w.loc[day] = 0.0
        w.loc[day, best if m[best] > m[cash] else safe] = 1.0
    return w.ffill().fillna(0.0)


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


def rsi2_reversion(close, tickers=("SPY", "QQQ", "IWM"), entry_below=10, trend_days=200, exit_days=5):
    w = _empty(close)
    for t in tickers:
        p = close[t]
        enter = (rsi(p) < entry_below) & (p > p.rolling(trend_days).mean())
        w[t] = _state_machine(enter, p > p.rolling(exit_days).mean()) / len(tickers)
    return w


def breakout(close, tickers=("SPY", "QQQ", "EFA", "TLT", "GLD"), entry_days=55, exit_days=20):
    w = _empty(close)
    for t in tickers:
        p = close[t]
        enter = p > p.rolling(entry_days).max().shift(1)
        w[t] = _state_machine(enter, p < p.rolling(exit_days).min().shift(1)) / len(tickers)
    return w


STRATEGIES = {
    "Buy & hold SPY": buy_and_hold,
    "Trend filter (200-day)": trend_filter,
    "Dual momentum": dual_momentum,
    "RSI(2) reversion": rsi2_reversion,
    "Breakout (55/20)": breakout,
}
TICKERS = ["SPY", "QQQ", "IWM", "EFA", "TLT", "GLD", "AGG", "SHY"]
