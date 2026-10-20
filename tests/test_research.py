import numpy as np
import pandas as pd

from mackie.research import engine, loop
from mackie.research.researcher import Param, Proposal, Recipe, Signal, leaderboard_text, to_dict
from mackie.store import MemoryStore


def market(seed=0):
    idx = pd.bdate_range("1994-01-03", "2024-12-31")
    rng = np.random.default_rng(seed)
    drift = {t: 0.0002 + 0.0002 * (i % 3) for i, t in enumerate(engine.UNIVERSE)}
    return pd.DataFrame({t: 100 * np.exp(np.cumsum(rng.normal(drift[t], 0.01, len(idx)))) for t in engine.UNIVERSE}, index=idx)


def recipe(**kw):
    base = {"universe": ["SPY", "TLT", "GLD"], "signals": [{"type": "trend", "params": {"days": 100}, "weight": 1.0}],
            "regime_filter": False, "regime_days": None, "sizing": "equal", "target_vol": None, "max_leverage": 1.0,
            "rebalance": "D", "allow_short": False}
    return {**base, **kw}


def test_weights_respect_shorting_leverage_and_lookahead():
    close = market()
    w = engine.weights(recipe(), close)
    assert (w >= 0).all().all() and (w.abs().sum(axis=1) <= 1 + 1e-9).all()
    ws = engine.weights(recipe(allow_short=True), close)
    assert (ws < 0).any().any()
    wl = engine.weights(recipe(target_vol=0.5, max_leverage=2.0), close)
    assert wl.abs().sum(axis=1).max() <= 2 + 1e-9 and wl.abs().sum(axis=1).max() > 1.5
    # Changing a future price must not change earlier weights
    bumped = close.copy()
    bumped.iloc[-100:] *= 1.5
    w2 = engine.weights(recipe(), bumped)
    pd.testing.assert_frame_equal(w.iloc[:-100], w2.iloc[:-100])


def test_momentum_long_top_short_bottom():
    idx = pd.bdate_range("2020-01-01", periods=300)
    close = pd.DataFrame({t: 100 * np.exp(np.arange(300) * g) for t, g in zip("ABCDEF", [0.003, 0.002, 0.001, 0, -0.001, -0.002])}, index=idx)
    s = engine.momentum(close, lookback=100, skip=0, top_n=2)
    assert list(s.iloc[-1]) == [1, 1, 0, 0, -1, -1]


def test_leverage_pays_cash_rate_and_shorts_pay_fee():
    idx = pd.bdate_range("2010-01-01", periods=400)
    close = pd.DataFrame({t: 100.0 for t in engine.UNIVERSE}, index=idx)
    close["SHY"] = 100 * np.exp(np.arange(400) * 0.0001)  # cash earns ~2.5% a year
    close["SPY"] = 100 * np.exp(np.arange(400) * 0.0005)
    net, held = engine.returns(recipe(universe=["SPY"], target_vol=0.5, max_leverage=2.0,
                                      signals=[{"type": "trend", "params": {"days": 20}}]), close, cost=0.0)
    lev = held["SPY"].iloc[-1]
    assert abs(lev - 2.0) < 1e-9
    spy_r = close["SPY"].pct_change().iloc[-1]
    cash_r = close["SHY"].pct_change().iloc[-1]
    assert abs(net.iloc[-1] - (2 * spy_r - cash_r)) < 1e-12


def test_deflated_sharpe_falls_with_more_trials():
    one = engine.deflated_sharpe(1.0, 1760, 0.0, 3.0, 1, 0.5)
    many = engine.deflated_sharpe(1.0, 1760, 0.0, 3.0, 500, 0.5)
    assert one > 0.99 and many < one


def test_to_dict_clips_and_filters():
    r = Recipe(name="x", hypothesis="h", universe=["SPY", "BTC", "SPY"],
               signals=[Signal(type="trend", params=[Param(name="days", value=5000), Param(name="bogus", value=1)])],
               regime_filter=False, regime_days=None, sizing="equal", target_vol=None, max_leverage=1.0,
               rebalance="M", allow_short=False)
    d = to_dict(r)
    assert d["universe"] == ["SPY"] and d["signals"][0]["params"] == {"days": 300.0}


class FakeResearcher:
    model = "fake"

    def __init__(self, recipes):
        self.recipes, self.seen = recipes, []

    def propose(self, trials, n_trials, notes, count):
        self.seen.append(leaderboard_text(trials, n_trials, notes))
        return Proposal(notes="try trend", recipes=self.recipes)


def test_round_saves_trials_and_never_shows_holdout():
    close = market()
    r = Recipe(name="trend", hypothesis="h", universe=["SPY", "TLT"],
               signals=[Signal(type="trend", params=[Param(name="days", value=150)])],
               regime_filter=False, regime_days=None, sizing="equal", target_vol=None, max_leverage=1.0,
               rebalance="W", allow_short=False)
    store, researcher = MemoryStore(verbose=False), FakeResearcher([r, r])
    new = loop.run_round(store, researcher, close)
    assert len(new) == 1  # the duplicate is skipped
    t = store.tables["research_trials"][0]
    assert t["train"]["days"] > 2000 and t["validation"]["days"] > 1500 and 0 <= t["dsr"] <= 1
    assert t["status"] in ("tested", "promoted", "failed_holdout")
    # Force a holdout result into the store, then check Claude's next prompt doesn't include it
    t["holdout"] = {"sharpe": 123.456}
    loop.run_round(store, researcher, close)
    assert "123.456" not in researcher.seen[-1] and "try trend" in researcher.seen[-1]
    assert len(store.tables["research_trials"]) == 1  # same recipe again is skipped
