"""Downturn tests: how a strategy did when the market fell hard, and in calm vs stressed markets.

Research gate 6 (after Monte Carlo, before the locked test). For every past sell-off inside the years the
strategy was built and tested on (TESTED), and in which it was already trading, it must lose no more than SPY
did over the same dates. A strategy that beats SPY on average but falls harder in a crash is mostly leverage.

Sell-offs inside the locked years (LOCKED) are only replayed after the strategy has passed every rule and taken
the locked test, so they never decide anything; they're shown on its page, for you.

Calm vs stressed: every day is labelled stressed when SPY closed under its 200-day average (the same trend signal
as the market gauge in mackie/market.py), and the strategy's Sharpe is shown separately for each. Shown, not
gated: some good strategies simply sit out stressed markets.

Dates are SPY's peak to trough (close to close).
"""
import numpy as np
import pandas as pd

TESTED = {"swing": [("Dot-com crash", "2000-03-24", "2002-10-09"),
                    ("Financial crisis", "2007-10-09", "2009-03-09"),
                    ("2011 debt-ceiling scare", "2011-04-29", "2011-10-03"),
                    ("2015-16 sell-off", "2015-05-21", "2016-02-11"),
                    ("Late-2018 sell-off", "2018-09-20", "2018-12-24")],
          "day": [("Late-2018 sell-off", "2018-09-20", "2018-12-24"),
                  ("Covid crash", "2020-02-19", "2020-03-23"),
                  ("2022 bear market", "2022-01-03", "2022-10-12")]}
LOCKED = {"swing": [("Covid crash", "2020-02-19", "2020-03-23"),
                    ("2022 bear market", "2022-01-03", "2022-10-12"),
                    ("2025 tariff shock", "2025-02-19", "2025-04-08")],
          "day": [("2025 tariff shock", "2025-02-19", "2025-04-08")]}


def _growth(r):
    return float(np.prod(1 + r.to_numpy()) - 1) if len(r) else 0.0


def _drop(r):
    if not len(r):
        return 0.0
    equity = (1 + r).cumprod()
    return float((equity / equity.cummax() - 1).min())


def replay(net, bench, windows, active_from=None):
    """[{name, start, end, growth, spy_growth, worst_drop, spy_worst_drop}] for each window the strategy traded in."""
    out = []
    for name, start, end in windows:
        lo, hi = pd.Timestamp(start), pd.Timestamp(end)
        if active_from is not None and active_from > lo:
            continue
        r, b = net[(net.index > lo) & (net.index <= hi)], bench[(bench.index > lo) & (bench.index <= hi)]
        if len(b) < 10 or len(r) < 0.8 * len(b):
            continue
        out.append({"name": name, "start": start, "end": end, "growth": round(_growth(r), 4),
                    "spy_growth": round(_growth(b), 4), "worst_drop": round(_drop(r), 4),
                    "spy_worst_drop": round(_drop(b), 4)})
    return out


def regimes(net, spy_close, span):
    """The strategy's yearly Sharpe on calm days (SPY above its 200-day average) and on stressed days, in `span`."""
    avg = spy_close.rolling(200).mean()
    stressed = (spy_close < avg).shift(1)  # known at the previous close, so no peeking
    lo, hi = pd.Timestamp(span[0]), pd.Timestamp(span[1]) if span[1] else pd.Timestamp.max
    r = net[(net.index >= lo) & (net.index <= hi)]
    flag = stressed.reindex(r.index).fillna(False).astype(bool)
    out = {}
    for label, part in (("calm", r[~flag]), ("stressed", r[flag])):
        out[label] = {"days": int(len(part)),
                      "sharpe": round(float(part.mean() / part.std() * np.sqrt(252)), 2) if len(part) > 20 and part.std() > 0 else None}
    return out


def _series(t, data, lab):
    from . import engine, intraday

    if lab is intraday:
        net, _ = intraday.returns(t["recipe"], data)
        bench = intraday.bench(data)
        spy_close = (1 + bench.fillna(0.0)).cumprod()
    else:
        net, _ = engine.returns(t["recipe"], data)
        spy_close = data["SPY"].dropna()
        bench = spy_close.pct_change()
    traded = net[net != 0]
    return net, bench.fillna(0.0), spy_close, (traded.index[0] if len(traded) else None)


def check(t, data, lab):
    """Gate 6. Returns {"crises", "regimes", "passed", "why"?}."""
    from . import intraday

    kind = "day" if lab is intraday else "swing"
    net, bench, spy_close, first = _series(t, data, lab)
    crises = replay(net, bench, TESTED[kind], first)
    worse = [c["name"] for c in crises if c["growth"] < c["spy_growth"]]
    out = {"crises": crises, "regimes": regimes(net, spy_close, (lab.TRAIN[0], lab.VALIDATION[1]))}
    if worse:
        out.update(passed=False, why=f"lost more than SPY in: {', '.join(worse)}")
    else:
        out["passed"] = True
    return out


def locked(t, data, lab):
    """The sell-offs in the locked years, replayed once the strategy has taken the locked test (shown, never gated)."""
    from . import intraday

    kind = "day" if lab is intraday else "swing"
    net, bench, _, first = _series(t, data, lab)
    return replay(net, bench, LOCKED[kind], first)
