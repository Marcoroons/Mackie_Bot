"""Pair and residual reversion: two-legged day trades that earn when a gap between related markets closes."""
import numpy as np
import pandas as pd
import pytest

from mackie.daytrade import engine
from mackie.daytrade.spec import ALL_MARKETS, DayStrategy
from mackie.research import explain, intraday


def bars(paths, start="2023-01-02"):
    """{symbol: 5-minute bars} from {symbol: per-day arrays of 78 log-price steps}."""
    out = {}
    for sym, steps in paths.items():
        frames, p = [], 100.0
        for d, st in zip(pd.bdate_range(start, periods=len(steps)), steps):
            idx = pd.date_range(f"{d.date()} 09:30", periods=78, freq="5min", tz="America/New_York")
            c = p * np.exp(np.cumsum(st))
            o = np.r_[p, c[:-1]]
            frames.append(pd.DataFrame({"open": o, "high": np.maximum(o, c), "low": np.minimum(o, c), "close": c,
                                        "volume": 1e6}, index=idx))
            p = c[-1]
        out[sym] = engine.prepare(pd.concat(frames))
    return out


def market(days=160, reverting=True, beta=1.0, seed=3):
    """GLD wanders; SLV follows it times beta plus its own wobble. With reverting=True the wobble is pulled back
    toward zero within each day (a gap that closes), otherwise it is a random walk (no edge)."""
    rng = np.random.default_rng(seed)
    hedge, mkt = [], []
    for _ in range(days):
        h = rng.normal(0, 0.002, 78)
        e, x = np.zeros(78), 0.0
        for i in range(78):
            x = (0.7 * x if reverting else x) + rng.normal(0, 0.003)
            e[i] = x
        mkt.append(beta * h + np.diff(np.r_[0.0, e]))
        hedge.append(h)
    return bars({"GLD": hedge, "SLV": mkt})


def pair(**kw):
    return DayStrategy(**{"name": "silver vs gold", "entry": "pair_reversion", "hedge": "GLD", "markets": ["SLV"],
                          "target": "natural", "earliest_entry": "09:45", "max_trades_per_day": 3,
                          "start": "2023-01-01", "cost_pct": 0.01, **kw})


def test_a_gap_that_closes_pays_and_a_random_one_does_not():
    good, _, t = engine.run(pair(), market(reverting=True))
    assert len(t) > 100 and t["return"].mean() > 0 and good.sum() > 0
    bad, _, t2 = engine.run(pair(), market(reverting=False))
    assert t2["return"].mean() < t["return"].mean()


def test_both_legs_cancel_when_the_two_move_together():
    """When SLV moves exactly with GLD there is never a gap, so it never trades, however far the market runs."""
    rng = np.random.default_rng(1)
    trend = [rng.normal(0.001, 0.002, 78) for _ in range(40)]
    days = bars({"GLD": trend, "SLV": trend})
    _, _, t = engine.run(pair(), days)
    assert len(t) == 0


def test_a_pair_trade_is_two_legs_with_costs_on_both():
    _, _, t = engine.run(pair(cost_pct=0.05), market(days=40))
    row = t.iloc[0]
    side = 1 if row["side"] == "long" else -1
    gross = side * ((row["exit"] / row["entry"] - 1) - (row["hedge_exit"] / row["hedge_entry"] - 1))
    assert row["return"] == pytest.approx((gross - 2 * 0.0005 * 2) / 2)
    assert row["beta"] == 1.0 and {"hedge_entry", "hedge_exit"} <= set(t.columns)


def test_residual_reversion_uses_each_days_beta_from_the_past():
    days = market(days=160, beta=2.0)
    _, _, t = engine.run(pair(entry="residual_reversion"), days)
    assert len(t) and t["date"].min() > days["SLV"][engine.BETA_DAYS].date  # needs 60 days of history first
    assert t["beta"].between(1.6, 2.4).all()  # finds SLV moves about 2x GLD
    assert t["return"].mean() > 0


def test_the_hedge_is_required_checked_and_loaded():
    with pytest.raises(ValueError):
        DayStrategy(name="x", entry="residual_reversion", markets=["AAPL"])
    with pytest.raises(ValueError):
        DayStrategy(name="x", entry="pair_reversion", hedge="XLK", markets=["XLK", "AAPL"])
    assert DayStrategy(name="x", entry="vwap_trend", hedge="XLK").hedge is None  # other rules don't use one
    recipe = {"engine": "day", **pair(markets=["AAPL", "MSFT"], hedge="XLK").model_dump(mode="json")}
    assert "XLK" in intraday.markets([recipe])
    assert intraday.count_params(recipe) == 2  # the stretch, and 3 trades a day moved from the default
    plain = explain.explain(recipe)
    assert "XLK" in plain["buy"] and "shorts the other" in plain["buy"]
    assert "pair_reversion" in intraday.SYSTEM and "hedge" in intraday.SYSTEM and "XLK" in ALL_MARKETS
