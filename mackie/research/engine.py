"""Turns a strategy recipe into daily returns, and scores it on separate slices of history.

A recipe is built from fixed, tested pieces (signals, a market filter, sizing), so anything Claude proposes is
safe to run and easy to read. Every signal only uses prices up to the close it decides on; the backtest holds
from the next day. Leverage costs the cash rate, and shorting costs a yearly borrow fee.
"""
from statistics import NormalDist

import numpy as np
import pandas as pd

from .. import backtest as bt

# ETFs with long histories: US and world stocks, sectors, bonds, gold, commodities, real estate
UNIVERSE = ["SPY", "QQQ", "IWM", "DIA", "EFA", "EEM", "XLK", "XLF", "XLE", "XLV", "XLI", "XLP", "XLY", "XLU", "XLB",
            "TLT", "IEF", "SHY", "AGG", "LQD", "GLD", "SLV", "DBC", "USO", "VNQ"]
BONDS = {"TLT", "IEF", "SHY", "AGG", "LQD"}
CASH = "SHY"

# History slices. Claude sees full results for TRAIN, a summary of VALIDATION, and never HOLDOUT.
TRAIN = ("1995-01-01", "2012-12-31")
VALIDATION = ("2013-01-01", "2019-12-31")
HOLDOUT = ("2020-01-01", None)

COST = 0.0005      # per unit of turnover: the backtest's trading cost
SHORT_FEE = 0.005  # yearly cost of borrowing shares to short (an estimate; hard-to-borrow stocks cost far more)
MAX_LEVERAGE = 3.0
MIN_SHARPE = 0.5   # the Sharpe above cash a swing strategy needs in the test years and the locked years (loop._bar)

# name -> (low, high, default); values outside the range are clipped
PARAMS = {
    "trend": {"days": (20, 300, 200)},
    "momentum": {"lookback": (21, 378, 252), "skip": (0, 42, 21), "top_n": (1, 8, 3)},
    "absolute_momentum": {"lookback": (21, 378, 252)},
    "mean_reversion": {"rsi_days": (2, 14, 2), "entry": (2, 35, 10), "trend_days": (50, 300, 200), "exit_days": (2, 20, 5)},
    "breakout": {"entry_days": (10, 150, 55), "exit_days": (5, 80, 20)},
}


# Signals: +1 long, -1 short, 0 out, one column per ticker

def trend(close, days=200):
    return np.sign(close / close.rolling(int(days)).mean() - 1).fillna(0.0)


def absolute_momentum(close, lookback=252):
    return np.sign(close.pct_change(int(lookback), fill_method=None)).fillna(0.0)


def momentum(close, lookback=252, skip=21, top_n=3):
    """Cross-sectional: long the top_n performers over `lookback` days (ignoring the latest `skip`), short the bottom."""
    past = close.shift(int(skip)).pct_change(int(lookback) - int(skip), fill_method=None)
    ranks = past.rank(axis=1, ascending=False)
    count = past.notna().sum(axis=1)
    n = int(top_n)
    long = (ranks <= n).astype(float)
    short = ((ranks > count.values[:, None] - n) & (count.values[:, None] >= 2 * n)).astype(float)
    return long - short


def mean_reversion(close, rsi_days=2, entry=10, trend_days=200, exit_days=5):
    """Buy deep dips in an uptrend and sell the bounce; short spikes in a downtrend and cover the drop."""
    out = pd.DataFrame(0.0, index=close.index, columns=close.columns)
    for t in close.columns:
        p = close[t]
        r, ma, fast = bt.rsi(p, int(rsi_days)), p.rolling(int(trend_days)).mean(), p.rolling(int(exit_days)).mean()
        long = bt._state_machine(((r < entry) & (p > ma)).values, (p > fast).values)
        short = bt._state_machine(((r > 100 - entry) & (p < ma)).values, (p < fast).values)
        out[t] = long - short
    return out


def breakout(close, entry_days=55, exit_days=20):
    out = pd.DataFrame(0.0, index=close.index, columns=close.columns)
    for t in close.columns:
        p = close[t]
        hi, lo = p.rolling(int(entry_days)).max().shift(1), p.rolling(int(entry_days)).min().shift(1)
        exit_hi, exit_lo = p.rolling(int(exit_days)).max().shift(1), p.rolling(int(exit_days)).min().shift(1)
        out[t] = bt._state_machine((p > hi).values, (p < exit_lo).values) - bt._state_machine((p < lo).values, (p > exit_hi).values)
    return out


SIGNALS = {"trend": trend, "momentum": momentum, "absolute_momentum": absolute_momentum,
           "mean_reversion": mean_reversion, "breakout": breakout}


def clean_params(kind, params):
    spec = PARAMS[kind]
    out = {k: d for k, (_, _, d) in spec.items()}
    for k, v in (params or {}).items():
        if k in spec and v is not None and np.isfinite(v):
            lo, hi, _ = spec[k]
            out[k] = float(min(max(v, lo), hi))
    return out


def weights(recipe, close):
    """Target weights (date x ticker) for a recipe dict. Gross exposure is capped at max_leverage."""
    universe = [t for t in recipe["universe"] if t in close.columns]
    px = close[universe]
    raw = sum(s.get("weight", 1.0) * SIGNALS[s["type"]](px, **clean_params(s["type"], s.get("params"))) for s in recipe["signals"])
    raw = raw / sum(abs(s.get("weight", 1.0)) for s in recipe["signals"])
    if not recipe.get("allow_short"):
        raw = raw.clip(lower=0.0)
    raw = raw.where(px.notna(), 0.0)

    if recipe.get("regime_filter"):  # out of stocks (not bonds) while SPY is below its average
        spy = close["SPY"]
        risk_on = (spy > spy.rolling(int(recipe.get("regime_days") or 200)).mean()).astype(float)
        stocks = [t for t in universe if t not in BONDS]
        raw[stocks] = raw[stocks].clip(upper=0.0).add(raw[stocks].clip(lower=0.0).mul(risk_on, axis=0))

    if recipe.get("sizing") == "inverse_vol":
        vol = px.pct_change(fill_method=None).rolling(60).std()
        raw = raw / vol.replace(0, np.nan)
    gross = raw.abs().sum(axis=1).replace(0, np.nan)
    w = raw.div(gross, axis=0).fillna(0.0)  # fully invested at 1x across the chosen positions

    target_vol, cap = recipe.get("target_vol"), min(float(recipe.get("max_leverage") or 1.0), MAX_LEVERAGE)
    if target_vol:
        returns = close[universe].pct_change(fill_method=None).fillna(0.0)
        realized = (w.shift(1) * returns).sum(axis=1).rolling(60).std() * np.sqrt(252)
        scale = (float(target_vol) / realized.replace(0, np.nan)).clip(upper=cap).fillna(1.0)
        w = w.mul(scale, axis=0)
    w = w.mul((cap / w.abs().sum(axis=1)).clip(upper=1.0).fillna(1.0), axis=0)

    every = recipe.get("rebalance", "D")
    if every in ("W", "M"):
        keep = close.groupby(close.index.to_period(every)).tail(1).index
        w = w.copy()
        w.loc[~w.index.isin(keep)] = np.nan
        w = w.ffill().fillna(0.0)
    return w.reindex(columns=close.columns, fill_value=0.0)


def returns(recipe, close, cost=COST):
    """Daily net returns after trading costs, financing on leverage and borrow fees on shorts."""
    w = weights(recipe, close)
    net, held = bt.backtest(w, close.ffill(), cost)
    cash = close[CASH].pct_change(fill_method=None).fillna(0.0)
    longs, shorts = held.clip(lower=0).sum(axis=1), -held.clip(upper=0).sum(axis=1)
    borrowed = (longs - 1).clip(lower=0)  # long exposure above 100% is bought on margin
    idle = (1 - longs).clip(lower=0)      # unused money sits in short-term Treasuries
    net = net - borrowed * cash + idle * cash - shorts * SHORT_FEE / 252
    return net, held


# Scoring

def stats(r, bench=None, cash=None):
    """Scores for daily returns r. Sharpe is measured on the return above cash (short-term Treasuries) when `cash`
    is given, so a strategy that mostly sits in cash doesn't look skilful just because cash pays interest."""
    r = r.dropna()
    if len(r) < 60:
        return None
    c = cash.reindex(r.index).fillna(0.0) if cash is not None else pd.Series(0.0, index=r.index)
    equity = (1 + r).cumprod()
    years = len(r) / 252
    vol = r.std() * np.sqrt(252)
    x = r - c
    out = {"growth": float(equity.iloc[-1] ** (1 / years) - 1), "vol": float(vol),
           "sharpe": float(x.mean() / x.std() * np.sqrt(252)) if x.std() > 0 else 0.0,
           "worst_drop": float((equity / equity.cummax() - 1).min()), "days": int(len(r)),
           "skew": float(x.skew()), "kurtosis": float(x.kurt() + 3)}
    if cash is not None:
        out["cash_growth"] = float((1 + c).prod() ** (1 / years) - 1)
    if bench is not None:
        b = bench.reindex(r.index).fillna(0.0)
        b_vol = b.std() * np.sqrt(252)
        scaled = c + x * (b_vol / vol) if vol > 0 else r
        out["growth_at_spy_risk"] = float((1 + scaled).prod() ** (1 / years) - 1)
        out["spy_growth"] = float((1 + b).prod() ** (1 / years) - 1)
        bx = b - c
        out["spy_sharpe"] = float(bx.mean() / bx.std() * np.sqrt(252)) if bx.std() > 0 else 0.0
        out["corr_spy"] = float(r.corr(b))
        # What SPY doesn't explain: beta is how much of SPY's move (above cash) the strategy carries, alpha the
        # yearly return above cash left once that share of SPY's is taken away. Owning SPY has an alpha of 0.
        beta = float(x.cov(bx) / bx.var()) if bx.var() > 0 else 0.0
        out["beta"], out["alpha"] = beta, float((x.mean() - beta * bx.mean()) * 252)
    return out


def window(series, span):
    start, end = span
    return series.loc[start:end]


def yearly(r, cash, span, min_days=60):
    """Each calendar year's return inside `span` (training and validation, never the holdout), above cash when
    `cash` is given: {"2003": 0.04, ...}. Years with under `min_days` trading days are left out."""
    r = r.dropna()
    lo, hi = pd.Timestamp(span[0]), pd.Timestamp(span[1])
    r = r[(r.index >= lo) & (r.index <= hi)]
    c = cash.reindex(r.index).fillna(0.0) if cash is not None else pd.Series(0.0, index=r.index)
    out = {}
    for year, g in r.groupby(r.index.year):
        if len(g) >= min_days:
            out[str(int(year))] = float((1 + g).prod() - (1 + c.loc[g.index]).prod())
    return out


def count_params(recipe):
    """Settings that could be tuned: every setting of every signal (defaults count, they're still choices), one
    blend weight per extra signal, regime_days when the market filter is on, target_vol when set and max_leverage
    when above 1x. Yes/no and pick-one choices (sizing, rebalance, shorting, the markets) aren't counted."""
    signals = recipe.get("signals") or []
    n = sum(len(PARAMS.get(s.get("type"), {})) for s in signals) + max(len(signals) - 1, 0)
    n += bool(recipe.get("regime_filter")) + bool(recipe.get("target_vol"))
    return n + (float(recipe.get("max_leverage") or 1.0) > 1.0)


def capacity(recipe, close):
    """How many dollars the strategy could run before its trades get too big for its markets. The daily ETF history
    here is closing prices only (mackie/history.py), with no volume, so it can't be worked out for swing strategies."""
    return {"dollars": None, "note": "daily ETF history here is closing prices only, with no volume"}


def deflated_sharpe(sharpe, days, skew, kurtosis, n_trials, sharpe_spread):
    """Chance the true Sharpe is above zero after allowing for how many strategies were tried
    (Bailey and Lopez de Prado). sharpe and sharpe_spread are yearly; returns 0 to 1."""
    nd = NormalDist()
    sr, spread = sharpe / np.sqrt(252), sharpe_spread / np.sqrt(252)
    n = max(int(n_trials), 1)
    if n > 1 and spread > 0:
        gamma = 0.5772156649
        expected_max = spread * ((1 - gamma) * nd.inv_cdf(1 - 1 / n) + gamma * nd.inv_cdf(1 - 1 / (n * np.e)))
    else:
        expected_max = 0.0
    denom = np.sqrt(max(1 - skew * sr + (kurtosis - 1) / 4 * sr ** 2, 1e-12))
    return float(nd.cdf((sr - expected_max) * np.sqrt(max(days - 1, 1)) / denom))


def evaluate(recipe, close, cost=COST, include_holdout=False):
    """Scores for each slice. The holdout is only computed when asked (once, at promotion)."""
    net, held = returns(recipe, close, cost)
    first = held.index[held.abs().sum(axis=1) > 0]
    if first.empty:
        return {"train": None, "validation": None}
    net = net.loc[first[0]:]
    spy = close["SPY"].pct_change(fill_method=None).fillna(0.0)
    cash = close[CASH].pct_change(fill_method=None).fillna(0.0)
    out = {"train": stats(window(net, TRAIN), spy, cash), "validation": stats(window(net, VALIDATION), spy, cash),
           "turnover": float(held.diff().abs().sum(axis=1).mean() * 252), "gross": float(held.abs().sum(axis=1).mean()),
           "years": yearly(net, cash, (TRAIN[0], VALIDATION[1]))}
    if include_holdout:
        out["holdout"] = stats(window(net, HOLDOUT), spy, cash)
    return out


def nudge(recipe, factor):
    """The same recipe with every numeric setting scaled by `factor`, to check the result isn't a fluke."""
    import copy

    r = copy.deepcopy(recipe)
    for s in r["signals"]:
        s["params"] = {k: v * factor for k, v in clean_params(s["type"], s.get("params")).items()}
    if r.get("regime_days"):
        r["regime_days"] = int(r["regime_days"] * factor)
    return r
