"""Monte Carlo checks: luck vs edge, lucky trades, shuffled order, and the paper range, on made-up returns."""
import numpy as np
import pandas as pd

from mackie.research import montecarlo as mc
from mackie.research.optimise import REASONS


def days(n, mean, vol, seed):
    idx = pd.bdate_range("2013-01-01", periods=n)
    return pd.Series(np.random.default_rng(seed).normal(mean, vol, n), index=idx)


def test_a_real_edge_survives_resampling_and_luck_does_not():
    spy = days(1500, 0.0004, 0.01, 1)
    strong = spy * 0.5 + days(1500, 0.0006, 0.004, 2).values      # half SPY's risk plus a steady extra
    coin = spy + days(1500, 0.00003, 0.004, 4).values               # SPY plus noise: no real edge
    assert mc.edge_chance(strong, spy) > 0.95
    assert mc.edge_chance(coin, spy) < mc.MIN_EDGE_CHANCE
    assert mc.edge_chance(strong.head(20), spy) is None             # too short to judge
    assert mc.edge_chance(strong, spy) == mc.edge_chance(strong, spy)  # fixed seed: same answer every time


def test_lucky_trades_and_shuffled_order():
    steady = [0.002] * 95 + [0.01] * 5
    lottery = [-0.003] * 95 + [0.08] * 5
    assert mc.without_lucky(steady) > 0 and mc.without_lucky(lottery) < 0
    assert mc.shuffled_drop(lottery) < mc.shuffled_drop(steady) <= 0
    assert mc.without_lucky([]) is None and mc.shuffled_drop([0.01]) is None


def test_paper_range_widens_with_time_and_knows_rare_drops():
    past = days(2000, 0.0004, 0.01, 4)
    month, year = mc.outcomes(past, 21), mc.outcomes(past, 252)
    assert month["low"] < month["mid"] < month["high"]
    assert year["high"] - year["low"] > month["high"] - month["low"]
    assert year["rare_drop"] < month["rare_drop"] < 0
    assert year["fan"][-1][0] == 252 and len(year["fan"]) <= 32
    assert mc.outcomes(past, 3) is None and mc.outcomes(past.head(100), 21) is None
    assert "monte_carlo" in REASONS
