"""The prop-firm rule: the size that keeps the worst day and worst drop inside 80% of a prop firm's 5% daily and
10% total loss limits must still earn 4% a year in the validation years."""
import numpy as np
import pandas as pd
import pytest

from mackie.research import downturns, engine, intraday, loop

IDX = pd.bdate_range("1995-01-02", "2023-12-29")


def run(monkeypatch, x, lab=engine):
    """loop.prop on daily returns x (cash pays nothing here, so x is also the return above cash)."""
    net = pd.Series(x, index=IDX[:len(x)])
    monkeypatch.setattr(downturns, "_series", lambda t, data, lab: (net, None, None, net.index[0]))
    data = pd.DataFrame({engine.CASH: 100.0}, index=net.index)
    return loop.prop({"recipe": {}}, data, lab)


def steady(mean, vol, seed=1):
    return np.random.default_rng(seed).normal(mean, vol, len(IDX))


def test_a_calm_strategy_runs_at_full_size(monkeypatch):
    p = run(monkeypatch, steady(0.0005, 0.003))
    assert p["size"] == 1.0 and p["passed"] and p["edge"] > 0.04
    assert p["worst_day"] < loop.PROP_BUFFER * loop.PROP_DAILY_LOSS


def test_one_crash_day_shrinks_the_size(monkeypatch):
    x = steady(0.0008, 0.004)
    x[1000] = -0.20  # one day like 1987: at full size it would end a prop account
    p = run(monkeypatch, x)
    assert p["size"] == pytest.approx(0.8 * 0.05 / 0.20)
    assert -(p["size"] * x.min()) <= 0.04 + 1e-12


def test_a_deep_slow_drop_shrinks_the_size_too(monkeypatch):
    x = steady(0.0006, 0.002)
    x[2000:2100] = -0.004  # no single bad day, but about a third lost over 100 days
    p = run(monkeypatch, x)
    assert p["size"] < 1.0
    equity = (1 + p["size"] * x).cumprod()
    assert -(equity / np.maximum.accumulate(equity) - 1).min() <= 0.08 + 1e-6


def test_wild_strategy_with_a_thin_edge_fails(monkeypatch):
    p = run(monkeypatch, steady(0.0004, 0.03))  # fine on paper at full size, but too jumpy to run big on a prop account
    assert p["size"] < 0.5 and not p["passed"] and p["edge"] < 0.04


def test_day_trades_use_their_own_years(monkeypatch):
    p = run(monkeypatch, steady(0.0005, 0.003), lab=intraday)
    assert p["passed"] and p["size"] == 1.0


def test_too_little_history_fails(monkeypatch):
    p = run(monkeypatch, steady(0.001, 0.001)[:30])
    assert not p["passed"] and p["edge"] is None
