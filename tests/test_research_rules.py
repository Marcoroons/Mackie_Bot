"""The research rules added after validation: money, walk-forward, consistent years, few settings, double costs,
and the capacity estimate. Each rule has a strategy that fails exactly it, beside one that passes every rule."""
from dataclasses import replace

import numpy as np
import pandas as pd
import pytest
from test_intraday_research import FADE, days, stored  # noqa: F401 (days is a fixture)

from mackie.research import checks, downturns, engine, intraday, loop, optimise
from mackie.store import MemoryStore

ALL = ("1994-01-01", "2024-12-31")
TRAIN, LATER = ("1994-01-01", "2012-12-31"), ("2013-01-01", "2024-12-31")


def swing_market(assets=None, seed=0, spy=0.0003):
    """SPY wanders with a small edge over cash and falls in every listed sell-off; SHY is cash at about 2.5% a year.
    `assets` maps a ticker to {(start, end): (daily mean above cash, daily vol)}."""
    idx = pd.bdate_range("1994-01-03", "2024-12-31")
    rng = np.random.default_rng(seed)
    r = {t: rng.normal(0.0002, 0.01, len(idx)) for t in engine.UNIVERSE}
    r["SHY"] = rng.normal(0.0001, 0.0003, len(idx))
    r["SPY"] = rng.normal(spy, 0.012, len(idx))
    for _, lo, hi in downturns.TESTED["swing"] + downturns.LOCKED["swing"]:
        r["SPY"][(idx >= lo) & (idx <= hi)] -= 0.002
    for t, spans in (assets or {}).items():
        for (lo, hi), (mean, vol) in spans.items():
            m = (idx >= lo) & (idx <= hi)
            r[t][m] = r["SHY"][m] + rng.normal(mean, vol, m.sum())
    return pd.DataFrame({t: 100 * np.cumprod(1 + v) for t, v in r.items()}, index=idx)


MOMENTUM = {"type": "momentum", "params": {"lookback": 63, "skip": 0, "top_n": 1}, "weight": 1.0}


def hold(ticker, **kw):
    """Always holds `ticker` (momentum's top 1 of a one-market universe): its result is the market's own."""
    base = {"universe": [ticker], "signals": [MOMENTUM], "regime_filter": False, "regime_days": None, "sizing": "equal",
            "target_vol": None, "max_leverage": 1.0, "rebalance": "M", "allow_short": False}
    return {**base, **kw}


@pytest.fixture(scope="module")
def close():
    return swing_market({"GLD": {ALL: (0.0006, 0.005)},                                # steady and strong: passes
                         "IEF": {ALL: (0.00008, 0.001)},                               # smooth, but ~2% over cash
                         "XLK": {TRAIN: (0.0015, 0.008), LATER: (0.0005, 0.008)},      # great in training only
                         "XLE": {TRAIN: (-0.0004, 0.005), LATER: (0.0008, 0.005)}})    # good only lately


def scored(close, recipe, name="s"):
    [t] = loop.score(MemoryStore(verbose=False), close, [(name, "h", recipe)], {"model": "m"})
    return t


def test_a_steady_strategy_passes_every_rule(close):
    t = scored(close, hold("GLD"))
    assert t["status"] == "promoted" and t["failed_at"] is None
    c = t["checks"]
    assert c["money"]["edge"] > loop.MIN_EDGE_OVER_CASH and c["walk_forward"]["ratio"] > loop.WALK_FORWARD_KEEP
    assert c["consistency"]["good_years"] > c["consistency"]["years"] / 2 and c["consistency"]["years"] == 25
    assert c["params"]["count"] == 3 and c["costs"]["passed"] and c["costs"]["multiple"] == 2
    assert set(c["consistency"]["by_year"]) == {str(y) for y in range(1995, 2020)}  # never the locked years
    assert t["capacity"]["dollars"] is None and "closing prices" in t["capacity"]["note"]


def test_money_needs_four_percent_a_year_over_cash(close):
    t = scored(close, hold("IEF"))
    v = t["validation"]
    assert v["sharpe"] > v["spy_sharpe"]  # a fine Sharpe, but it barely earns more than cash
    assert t["failed_at"] == "money" and 0 < t["checks"]["money"]["edge"] < loop.MIN_EDGE_OVER_CASH
    assert "holdout" not in t and "monte_carlo" not in t
    # Day trades have no cash to beat: growth itself must be 4% a year
    assert not loop.money({"growth": 0.03})["passed"] and loop.money({"growth": 0.05})["passed"]
    assert not loop.money({"growth": 0.07, "cash_growth": 0.04})["passed"]


def test_walk_forward_needs_half_the_training_sharpe(close):
    t = scored(close, hold("XLK"))
    v = t["validation"]
    assert v["sharpe"] > v["spy_sharpe"] and t["checks"]["money"]["passed"]
    assert t["failed_at"] == "walk_forward" and t["checks"]["walk_forward"]["ratio"] < loop.WALK_FORWARD_KEEP
    assert loop.walk_forward({"sharpe": -0.5}, {"sharpe": 0.1})["passed"]  # nothing fitted when training lost
    assert loop.walk_forward(None, {"sharpe": 0.1})["passed"]


def test_consistency_needs_more_than_half_the_years(close):
    t = scored(close, hold("XLE"))
    c = t["checks"]
    assert c["money"]["passed"] and c["walk_forward"]["passed"]  # strong lately, and training lost (nothing fitted)
    assert t["failed_at"] == "consistency" and c["consistency"]["good_years"] <= c["consistency"]["years"] / 2
    assert not loop.consistency({"2020": 0.1, "2021": -0.1})["passed"] and not loop.consistency({})["passed"]


def test_params_allows_at_most_eight_settings(close, monkeypatch):
    busy = hold("GLD", signals=[MOMENTUM, {"type": "mean_reversion", "params": {}, "weight": 0.1}], target_vol=0.1)
    t = scored(close, busy)
    assert t["failed_at"] == "params" and t["checks"]["params"]["count"] == 9  # 3 + 4 + one blend weight + target_vol
    assert t["checks"]["consistency"]["passed"] and "holdout" not in t
    assert engine.count_params(hold("GLD", regime_filter=True, regime_days=200, target_vol=0.1, max_leverage=2.0)) == 6
    assert engine.count_params(hold("GLD", target_vol=0.1)) == 4
    # The code tuner never tries a version that would fail it (here: switching the market filter on makes 7)
    six = hold("GLD", target_vol=0.1, signals=[MOMENTUM, {"type": "absolute_momentum", "params": {}, "weight": 1.0}])
    assert engine.count_params(six) == 6
    seen, orig = [], engine.evaluate
    monkeypatch.setattr(engine, "evaluate", lambda r, c, **kw: seen.append(engine.count_params(r)) or orig(r, c, **kw))
    optimise.tune_one(six, close, max_evals=40)
    assert len(seen) > 5 and max(seen) <= loop.MAX_PARAMS


def test_double_costs_must_still_clear_the_floor(close, monkeypatch):
    # Switching each day to the better of two equally good markets trades about 50x the account a year: over the
    # floor (set to 1.0 here) at the usual cost, under it at double
    monkeypatch.setattr(engine, "MIN_SHARPE", 1.0)
    fast = swing_market({"GLD": {ALL: (0.0005, 0.006)}, "SLV": {ALL: (0.0005, 0.006)}}, spy=0.0009)
    r = hold("GLD", universe=["GLD", "SLV"], rebalance="D",
             signals=[{"type": "momentum", "params": {"lookback": 21, "skip": 0, "top_n": 1}, "weight": 1.0}])
    t = scored(fast, r)
    assert engine.evaluate(r, fast)["turnover"] > 40
    assert t["failed_at"] == "costs" and "monte_carlo" not in t
    c = t["checks"]["costs"]
    assert c["sharpe"] < c["need"] == 1.0 < t["validation"]["sharpe"]
    # The same switching with a bigger edge survives double costs
    assert scored(swing_market({"GLD": {ALL: (0.0006, 0.006)}, "SLV": {ALL: (0.0006, 0.006)}}, spy=0.0009), r)["status"] == "promoted"


def test_rule_lists_funnel_and_reasons_include_the_new_rules():
    new = ["money", "walk_forward", "consistency", "params", "prop", "costs"]
    assert checks.RULES == ["validation", *new[:5], "dsr", "robust", "costs", "monte_carlo", "downturn", "holdout"]
    assert set(checks.RULES) <= set(checks.LABELS) and set(new) <= set(optimise.REASONS)
    assert checks.LABELS["money"] == "Earn 4% a year above cash" and checks.SHADOW_RULES == ("dsr", "monte_carlo", "downturn")
    trials = [{"id": i, "recipe": hold("GLD"), "failed_at": f, "status": "tested", "validation": {"sharpe": 1, "spy_sharpe": 0.5},
               "ts": pd.Timestamp.now(tz="UTC").isoformat()} for i, f in enumerate(["money", "params", "costs", "dsr"], 1)]
    rules = {r["rule"]: r for r in checks.funnel(trials)["recent"]["swing"]["rules"]}
    assert rules["money"]["failed"] == 1 and rules["walk_forward"]["reached"] == 3 and rules["dsr"]["reached"] == 2
    assert rules["costs"]["reached"] == 1 and rules["costs"]["failed"] == 1 and rules["monte_carlo"]["reached"] == 0
    assert loop.why_failed(trials[0]) == "money"
    # Near-misses that failed a new rule are worked on too
    assert {t["id"] for t in optimise.near_misses(trials, 10)} == {1, 2, 3, 4}
    # An old trial (saved before these rules) keeps the result it got then
    old = {"validation": {"sharpe": 1, "spy_sharpe": 0.5}, "dsr": 0.99, "status": "tested"}
    assert loop.why_failed(old) == "robust"


def test_calibration_goes_through_the_new_rules(close):
    state = checks.calibrate(MemoryStore(verbose=False), close)
    assert all(r["failed_at"] in (None, *checks.RULES) for r in state["results"])
    assert any(r["failed_at"] in ("money", "walk_forward", "consistency", "params", "costs") for r in state["results"])


# Day trades: the gap fade from the day-trade research tests passes everything

def day_trial(days, raw):
    [t] = loop.score(MemoryStore(verbose=False), days, [(raw["name"], "h", stored(raw))], {"model": "m"}, kind="day")
    return t


def test_day_strategy_passes_every_rule_and_has_a_capacity(days):
    t = day_trial(days, FADE)
    assert t["status"] == "promoted"
    c, v = t["checks"], t["validation"]
    assert c["money"]["edge"] == v["growth"] and "cash_growth" not in v  # day trades: growth itself
    assert c["params"]["count"] == 2  # the gap size, and the entry time moved from 09:45
    assert c["consistency"]["years"] == 8 and set(c["consistency"]["by_year"]) == {str(y) for y in range(2016, 2024)}
    assert c["costs"]["multiple"] == 2 and c["costs"]["sharpe"] < v["sharpe"]
    cap = t["capacity"]
    lo, hi = (pd.Timestamp(x) for x in intraday.VALIDATION)
    median = np.median([np.sum(d.close * d.volume) for d in days["SPY"] if lo <= d.date <= hi])
    assert cap["market"] == "SPY" and cap["dollars"] == pytest.approx(0.01 * median)
    # Two markets: each trade is half the account, so the least traded market allows twice its 1%
    two = intraday.capacity({"markets": ["SPY", "QQQ"]}, days)
    tight = min(np.median([np.sum(d.close * d.volume) for d in days[m] if lo <= d.date <= hi]) for m in ("SPY", "QQQ"))
    assert two["dollars"] == pytest.approx(2 * 0.01 * tight)
    silent = {"SPY": [replace(d, volume=d.volume * 0) for d in days["SPY"]]}
    none = intraday.capacity(stored(FADE), silent)
    assert none["dollars"] is None and "no volume" in none["note"]


def test_day_strategy_with_too_many_settings_fails_params(days):
    busy = {**FADE, "name": "Busy fade", "max_gap_pct": 10, "min_gap_pct": 0.1, "stop_pct": 5.0, "latest_entry": "15:30",
            "exit_time": "15:55", "trail_pct": 2.0, "trend_days": 5}  # none change its trades much; each is one more to fit
    t = day_trial(days, busy)
    assert t["failed_at"] == "params" and t["checks"]["params"]["count"] == 9
    assert all(t["checks"][r]["passed"] for r in ("money", "walk_forward", "consistency"))


def test_day_costs_are_doubled_through_the_day_engine(days, monkeypatch):
    # At 2x the usual 0.03% the fade is fine; at 16x (0.48% a side) a round trip costs about the ~1% gap it fades
    # (the made-up market is far kinder than a real one, so the floor is raised to sit between the two results)
    monkeypatch.setattr(loop, "COST_STRESS", 16.0)
    monkeypatch.setattr(intraday, "MIN_SHARPE", 10.0)
    t = day_trial(days, FADE)
    assert t["failed_at"] == "costs" and t["checks"]["costs"]["sharpe"] < t["checks"]["costs"]["need"] == intraday.MIN_SHARPE
    assert "monte_carlo" not in t


def test_research_detail_shows_the_checks_and_capacity(close):
    from mackie.web import views

    store = MemoryStore(verbose=False)
    loop.score(store, close, [("Gold", "h", hold("GLD")), ("Bonds", "h", hold("IEF"))], {"model": "m"})
    gold, bonds = views.research_detail(store, 1), views.research_detail(store, 2)
    assert [c["rule"] for c in gold["checks"]] == ["money", "walk_forward", "consistency", "params", "prop", "costs"]
    assert all(c["passed"] for c in gold["checks"]) and gold["capacity"]["dollars"] is None
    money = bonds["checks"][0]
    assert money["label"] == "Earn 4% a year above cash" and not money["passed"] and "above cash" in money["text"]
    assert bonds["failed_at"] == "money" and bonds["why"].startswith("it didn't earn at least 4%")
    assert views.research_detail(store, 1)["why"] == "passed every test"
