"""The market stress gauge, the stocks desk's cut cap, and the downturn tests, on made-up prices."""
import numpy as np
import pandas as pd

from fakes import FakeBroker
from test_gates import settings

from mackie import market
from mackie.agent import trader
from mackie.research import downturns
from mackie.store import MemoryStore


def spy(calm_days=1500, tail=None, seed=1):
    rng = np.random.default_rng(seed)
    r = list(rng.normal(0.0005, 0.008, calm_days)) + list(tail if tail is not None else [])
    idx = pd.bdate_range("2015-01-01", periods=len(r))
    return pd.Series(100 * np.cumprod(1 + np.array(r)), index=idx)


def test_gauge_levels():
    assert market.gauge(spy(tail=np.full(250, 0.001)))["level"] == "calm"  # a steady climb
    slide = np.full(150, -0.002)                                       # a slow slide: under the 200-day, swings normal
    assert market.gauge(spy(tail=slide))["level"] == "cautious"
    crash = np.random.default_rng(2).normal(-0.004, 0.03, 40)         # falling and swinging wildly
    g = market.gauge(spy(tail=np.concatenate([slide, crash])))
    assert g["level"] == "stressed" and g["spy_vs_200d"] < 0 and g["swings_vs_usual"] >= market.STRESS_SWINGS
    assert market.gauge(spy(100)) is None


def test_stressed_market_cuts_the_stocks_desk_cap():
    store = MemoryStore(verbose=False)
    assert settings().stress_exposure == 1.0                           # default: the desk sees the level, no cut
    s = settings(stress_exposure=0.5)                                  # marco can turn the cut on in Settings
    assert market.exposure_cap(s, store) == s.max_exposure            # not measured yet: no cut
    crash = np.concatenate([np.full(150, -0.002), np.random.default_rng(2).normal(-0.004, 0.03, 40)])
    market.update(store, pd.DataFrame({"SPY": spy(tail=crash)}))
    assert market.current(store)["level"] == "stressed"
    assert market.exposure_cap(s, store) == s.max_exposure * s.stress_exposure
    desk = trader.ClaudeTrader(s, FakeBroker(), store, None)
    account = {"equity": 100_000.0, "buying_power": 200_000.0, "last_equity": 100_000.0, "cash": 100_000.0}
    guard = desk._guard(account, {})
    assert guard.limits()["max_total_invested"] == 100_000 * s.max_exposure * s.stress_exposure
    ctx = desk.context("check", account, {}, guard)
    assert '"level": "stressed"' in ctx and "total_invested_cut_for_market_stress" in ctx


def test_downturn_replays_and_regimes():
    idx = pd.bdate_range("2017-01-01", "2019-06-30")
    bench = pd.Series(0.0004, index=idx)
    bench[(idx > "2018-09-20") & (idx <= "2018-12-24")] = -0.003      # the late-2018 sell-off
    hedged, levered = bench.clip(lower=0) * 0.8, bench * 2
    [h] = downturns.replay(hedged, bench, downturns.TESTED["swing"])
    [lev] = downturns.replay(levered, bench, downturns.TESTED["swing"])
    assert h["name"] == "Late-2018 sell-off" and h["growth"] >= h["spy_growth"] and lev["growth"] < lev["spy_growth"]
    assert downturns.replay(hedged, bench, downturns.TESTED["swing"], active_from=pd.Timestamp("2019-01-01")) == []
    close = (1 + bench).cumprod()
    reg = downturns.regimes(levered, close, ("2017-01-01", "2019-06-30"))
    assert reg["calm"]["days"] > reg["stressed"]["days"] > 0
