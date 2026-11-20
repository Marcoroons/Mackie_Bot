"""Monte Carlo checks: what else could the backtest have looked like?

A backtest is one path through history. These checks reshuffle that history thousands of times to see how much of
a result was luck. They run in code, cost nothing in Claude spend, and use only the training and validation
years, so the locked holdout stays untouched.

1. Edge under resampling (research gate 5, every strategy). The validation years are cut into blocks of
   BLOCK trading days (about a month, so streaks and calm spells stay intact) and stitched back together at random,
   RUNS times. The same blocks are used for the strategy and for SPY, so each run is a fair head-to-head. The
   strategy must beat SPY's Sharpe in at least MIN_EDGE_CHANCE of runs.
2. Lucky trades (research gate 5, day strategies). Take away the best LUCKY_SHARE of validation trades: what is
   left must still make money. A strategy that lives on a handful of big wins is fragile.
3. Shuffled trade order (day strategies, shown on the page). The same trades in a random order: the worst drop
   in the bad 5% of orders. It tells you how deep a losing streak the strategy can hand you by chance.
4. Range of outcomes (paper desk). For a strategy on paper, its backtest is resampled over the same number of days
   it has been trading, which gives the band its paper results should sit in (5th to 95th percentile) and the
   drop it should almost never see (1st percentile). A paper drop past that retires it.

Everything uses a fixed seed, so the same returns always give the same answer.
"""
import numpy as np
import pandas as pd

BLOCK = 20
RUNS = 1000
MIN_EDGE_CHANCE = 0.8
LUCKY_SHARE = 0.05
SEED = 7


def _paths(n, length, runs=RUNS, block=BLOCK, seed=SEED):
    """runs x length index array: random blocks of consecutive days from a series of n days, stitched together."""
    rng = np.random.default_rng(seed)
    block = max(1, min(block, n))
    starts = rng.integers(0, n - block + 1, size=(runs, -(-length // block)))
    idx = (starts[:, :, None] + np.arange(block)).reshape(runs, -1)
    return idx[:, :length]


def _sharpe(r):
    sd = r.std(axis=-1)
    return np.where(sd > 0, r.mean(axis=-1) / np.where(sd > 0, sd, 1) * np.sqrt(252), 0.0)


def _drops(r):
    """Worst drop of each row of daily returns."""
    equity = np.cumprod(1 + r, axis=-1)
    return (equity / np.maximum.accumulate(equity, axis=-1) - 1).min(axis=-1)


def edge_chance(r, bench, runs=RUNS):
    """Share of resampled paths where the strategy's Sharpe beats SPY's on the same days (0 to 1)."""
    both = pd.concat([pd.Series(r), pd.Series(bench)], axis=1).dropna()
    if len(both) < 3 * BLOCK:
        return None
    s, b = both.iloc[:, 0].to_numpy(), both.iloc[:, 1].to_numpy()
    idx = _paths(len(s), len(s), runs)
    return float((_sharpe(s[idx]) > _sharpe(b[idx])).mean())


def without_lucky(trade_returns, share=LUCKY_SHARE):
    """Total return (compounded) after removing the best `share` of trades."""
    t = np.sort(np.asarray(trade_returns, dtype=float))
    if not len(t):
        return None
    keep = t[: len(t) - int(np.ceil(share * len(t)))]
    return float(np.prod(1 + keep) - 1)


def shuffled_drop(trade_returns, runs=RUNS, pct=5):
    """Worst drop in the bad `pct`% of random orderings of the same trades."""
    t = np.asarray(trade_returns, dtype=float)
    if len(t) < 2:
        return None
    rng = np.random.default_rng(SEED)
    orders = np.argsort(rng.random((runs, len(t))), axis=1)
    return float(np.percentile(_drops(t[orders]), pct))


def outcomes(r, days, runs=RUNS, points=30):
    """What `days` trading days of this strategy usually look like, resampled from its past returns `r`:
    growth percentiles, the 1st-percentile worst drop, and a fan (5th, 50th, 95th percentile growth by day)."""
    r = pd.Series(r).dropna().to_numpy()
    if days < 5 or len(r) < max(250, 3 * BLOCK):
        return None
    paths = r[_paths(len(r), days, runs)]
    growth = np.cumprod(1 + paths, axis=1) - 1
    end = growth[:, -1]
    step = max(1, days // points)
    cols = sorted(set(range(step - 1, days, step)) | {days - 1})
    fan = [[c + 1, *(round(float(np.percentile(growth[:, c], p)), 4) for p in (5, 50, 95))] for c in cols]
    return {"days": days, "low": float(np.percentile(end, 5)), "mid": float(np.median(end)),
            "high": float(np.percentile(end, 95)), "loss_chance": float((end < 0).mean()),
            "rare_drop": float(np.percentile(_drops(paths), 1)), "fan": fan}


def check(t, data, lab):
    """Gate 5 for a trial that passed the first three. Returns the result, with "passed" and, if not, "why"."""
    from . import engine, intraday

    day = lab is intraday
    if day:
        net, trades = intraday.returns(t["recipe"], data)
        bench = intraday.bench(data)
    else:
        net, _ = engine.returns(t["recipe"], data)
        trades = None
        cash = data[engine.CASH].pct_change(fill_method=None).reindex(net.index).fillna(0.0)
        net = net - cash  # both measured above cash, like the Sharpe in engine.stats
        bench = data["SPY"].pct_change(fill_method=None).fillna(0.0).reindex(net.index).fillna(0.0) - cash
    lo, hi = (pd.Timestamp(x) for x in lab.VALIDATION)
    v = net[(net.index >= lo) & (net.index <= hi)]
    out = {"edge_chance": edge_chance(v, bench.reindex(v.index).fillna(0.0)), "need": MIN_EDGE_CHANCE}
    if day and trades is not None and len(trades):
        vt = trades[(trades["date"] >= lo) & (trades["date"] <= hi)]["return"]
        out.update(without_lucky=without_lucky(vt), shuffled_drop=shuffled_drop(vt))
    if out["edge_chance"] is None or out["edge_chance"] < MIN_EDGE_CHANCE:
        out.update(passed=False, why="edge")
    elif out.get("without_lucky") is not None and out["without_lucky"] <= 0:
        out.update(passed=False, why="lucky")
    else:
        out["passed"] = True
    return out
