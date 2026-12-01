"""The research-quality fixes from the 2026-11-23 review: duplicates, one locked test per idea, the day-trade
floor, the prop rule built on a real firm, and the factor check."""
from datetime import timedelta

import numpy as np
import pandas as pd
import pytest
from test_intraday_research import FADE, gappy_bars, stored
from daytrade_fakes import fake_bars

from mackie import allocator
from mackie.daytrade import engine as day_engine
from mackie.research import engine, factors, intraday, loop, optimise
from mackie.store import MemoryStore, now


@pytest.fixture(scope="module")
def days():
    return {"SPY": day_engine.prepare(gappy_bars("SPY")),
            "QQQ": day_engine.prepare(fake_bars("QQQ", start="2016-01-04", days=2450))}


def variant(name, gap):
    return (name, "h", stored({**FADE, "name": name, "params": [{"name": "gap_pct", "value": gap}]}))


SWING = {"name": "A", "hypothesis": "one", "universe": ["SPY", "QQQ"], "regime_filter": False, "regime_days": None,
         "signals": [{"type": "trend", "weight": 1.0, "params": {"days": 200}},
                     {"type": "breakout", "weight": 0.5, "params": {"entry_days": 55, "exit_days": 20}}],
         "sizing": "equal", "target_vol": None, "max_leverage": 1.0, "rebalance": "M", "allow_short": False}


def test_the_same_rules_under_another_name_are_one_recipe(days):
    renamed = {**SWING, "name": "B", "hypothesis": "two", "universe": ["QQQ", "SPY"], "signals": SWING["signals"][::-1],
               "max_leverage": 1}
    assert loop._key(SWING) == loop._key(renamed)
    assert loop._key(SWING) != loop._key({**SWING, "rebalance": "W"})

    store = MemoryStore(verbose=False)
    first = loop.score(store, days, [variant("Gap fade", 0.5)], {"model": "m"}, kind="day")
    again = loop.score(store, days, [variant("Fade the gap, renamed", 0.5), variant("Wider", 0.7)], {"model": "m"}, kind="day")
    assert len(first) == 1 and [t["name"] for t in again] == ["Wider"]  # the renamed copy isn't tested twice


def test_the_luck_check_counts_idea_families_not_rows(days, monkeypatch):
    counted = []
    monkeypatch.setattr(loop, "_dsr", lambda v, n, spread: counted.append(n) or 0.0)
    store = MemoryStore(verbose=False)
    recipe = variant("Gap fade", 0.5)[2]
    for name in ("One", "The same again", "And again"):  # saved before names stopped counting
        store.insert("research_trials", {"name": name, "recipe": {**recipe, "name": name}, "status": "tested",
                                         "validation": {"sharpe": 0.1, "spy_sharpe": 0.5}})
    loop.score(store, days, [variant("New", 0.7)], {"model": "m"}, kind="day")
    assert counted == [1]  # three copies of one recipe and a new version of the same idea (another gap size)
    pair = {**variant("Pair", 0.7)[2], "entry": "pair_reversion", "hedge": "SPY"}
    assert len({loop.family(r) for r in (recipe, variant("New", 0.7)[2], pair)}) == 2


def test_an_idea_gets_the_locked_test_once(days, monkeypatch):
    store = MemoryStore(verbose=False)
    parent = store.insert("research_trials", {"name": "Near miss", "recipe": variant("Near miss", 0.9)[2], "status": "tested",
                                              "failed_at": "dsr", "dsr": 0.5, "train": {"sharpe": 1.0},
                                              "validation": {"sharpe": 2.0, "spy_sharpe": 1.9}})
    assert [t["name"] for t in optimise.near_misses(store.rows("research_trials"), 10)] == ["Near miss"]
    looked = []
    real = intraday.evaluate
    monkeypatch.setattr(intraday, "evaluate", lambda r, d, include_holdout=False, **k: (
        looked.append(r["params"]["gap_pct"]) if include_holdout else None, real(r, d, include_holdout=include_holdout, **k))[1])

    # Two improved versions pass every other rule on the same night: one takes the idea's test, the other borrows it
    a, b = loop.score(store, days, [(*variant("Version A", 0.5), parent["id"], "improved"),
                                    (*variant("Version B", 0.6), parent["id"], "improved")], {"model": "m"}, kind="day")
    taker, other = (a, b) if a.get("holdout") else (b, a)
    assert len(looked) == 1 and taker["status"] == "promoted" and not other.get("holdout")
    assert other["checks"]["locked"] == {"used_by": taker["id"], "name": taker["name"], "passed": True}
    assert other["status"] in ("promoted", "not_better")  # judged against the idea's winner, not the locked years
    saved = {t["id"]: t for t in store.rows("research_trials")}
    assert saved[other["id"]]["checks"]["locked"]["used_by"] == taker["id"]

    # A later night: no second look for any version of this idea, and it is no longer sent for improvement
    [c] = loop.score(store, days, [(*variant("Version C", 0.55), other["id"], "improved")], {"model": "m"}, kind="day")
    assert len(looked) == 1 and not c.get("holdout") and c["checks"]["locked"]["used_by"] == taker["id"]
    assert optimise.near_misses(store.rows("research_trials"), 10) == []
    assert loop.roots(store.rows("research_trials"))[c["id"]] == parent["id"]


def test_a_failed_idea_stays_failed_for_later_versions(days):
    store = MemoryStore(verbose=False)
    parent = store.insert("research_trials", {"name": "Near miss", "recipe": variant("Near miss", 0.9)[2], "status": "tested",
                                              "failed_at": "robust", "validation": {"sharpe": 2.0, "spy_sharpe": 1.9}})
    store.insert("research_trials", {"name": "First try", "recipe": variant("First try", 0.8)[2], "parent_id": parent["id"],
                                     "status": "failed_holdout", "failed_at": "holdout",
                                     "validation": {"sharpe": 2.5, "spy_sharpe": 1.9},
                                     "holdout": {"sharpe": 0.2, "spy_sharpe": 1.5, "growth_at_spy_risk": 0.01, "spy_growth": 0.2}})
    [t] = loop.score(store, days, [(*variant("Second try", 0.5), parent["id"], "improved")], {"model": "m"}, kind="day")
    assert t["status"] == "failed_holdout" and t["failed_at"] == "holdout" and not t.get("holdout")
    assert t["checks"]["locked"]["name"] == "First try" and t["checks"]["locked"]["passed"] is False


def test_the_bar_is_steady_profit_of_its_own_not_beating_spy():
    ok = {"sharpe": 0.8, "spy_sharpe": 1.5, "alpha": 0.03, "enough_trades": True}
    assert loop._clears_bar(ok) and not loop._clears_bar(ok, intraday)  # fine for swing whatever SPY did; under the day floor
    assert loop._clears_bar({**ok, "sharpe": 1.2}, intraday)
    assert not loop._clears_bar({**ok, "sharpe": 0.4})                  # under the swing floor
    assert not loop._clears_bar({**ok, "sharpe": 1.4, "alpha": 0.0})    # all of it is SPY's move: leverage, not skill
    assert not loop._clears_bar({**ok, "enough_trades": False})
    locked = {**ok, "growth": 0.08, "cash_growth": 0.02}
    assert loop._beat_locked(locked) and not loop._beat_locked(locked, intraday)
    assert not loop._beat_locked({**locked, "growth": 0.05})            # under 4% a year above cash in the locked years
    old = {"sharpe": 0.9, "spy_sharpe": 1.2, "growth_at_spy_risk": 0.1, "spy_growth": 0.15}
    assert not loop._beat_locked_old(old)  # an idea that failed the old locked test stays failed (loop.looks)


def test_alpha_is_what_spy_does_not_explain():
    import numpy as np
    import pandas as pd

    from mackie.research import engine

    rng = np.random.default_rng(3)
    idx = pd.bdate_range("2015-01-01", periods=1500)
    spy = pd.Series(rng.normal(0.0005, 0.01, 1500), index=idx)
    own = pd.Series(rng.normal(0.0003, 0.003, 1500), index=idx)
    levered, mixed = engine.stats(2 * spy, spy), engine.stats(0.5 * spy + own, spy)
    assert abs(levered["alpha"]) < 1e-9 and round(levered["beta"], 6) == 2  # twice SPY is no skill at all
    assert round(mixed["beta"], 1) == 0.5 and 0.04 < mixed["alpha"] < 0.12   # about 0.03% a day of its own


def test_the_prop_challenge_replay():
    steady = np.full(600, 0.001)  # +0.1% a day: +10% in about 96 days, then +5% in about 49
    out = loop.challenge(steady, 1.0)
    assert out["passed"] > 0.6 and out["failed"] == 0 and 140 <= out["median_days"] <= 150
    assert out["passed"] + out["unfinished"] == pytest.approx(1.0, abs=0.01)  # late starts run out of history
    assert loop.challenge(steady, 0.5)["median_days"] > out["median_days"]   # half the size takes about twice as long

    crash = steady.copy()
    crash[10] = -0.06  # one day down 6%: over the 5% daily limit
    assert loop.challenge(crash, 1.0)["failed"] > 0 and loop.challenge(crash, 0.5)["failed"] == 0
    slow_bleed = np.full(300, -0.002)  # never a bad day, but down 10% within three months
    assert loop.challenge(slow_bleed, 1.0)["failed"] == 1.0

    assert loop.prop_markets({"universe": ["SPY", "TLT", "XLK", "SHY"]}) == ["TLT", "XLK"]  # no FTMO market for these
    assert loop.prop_markets({"markets": ["AAPL"], "hedge": "XLK"}) == ["XLK"]


def french(days=3000, seed=1, start="2012-01-03"):
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range(start, periods=days)
    data = pd.DataFrame({f: rng.normal(0.0003 if f == "market" else 0.0, 0.01 if f == "market" else 0.005, days)
                         for f in factors.FACTORS}, index=idx)
    data["rf"] = 0.0001
    return data


def test_factor_files_are_read_as_decimal_returns():
    text = ("This file was created using the 202609 CRSP database.\nThe Tbill return is the simple daily rate.\n\n"
            ",Mkt-RF,SMB,HML,RF\n19260701,    0.10,   -0.24,   -0.28,    0.009\n19260702,    0.45,   -0.32,   -0.08,    0.009\n"
            "19260706,  -99.99,    0.27,   -0.35,    0.009\n\nCopyright 2026 Eugene F. Fama and Kenneth R. French\n")
    frame = factors.parse(text)
    assert list(frame.columns) == ["market", "small", "value", "rf"] and len(frame) == 3
    assert frame.loc["1926-07-01", "market"] == pytest.approx(0.001) and frame.loc["1926-07-02", "small"] == pytest.approx(-0.0032)
    assert np.isnan(frame.loc["1926-07-06", "market"])  # French's marker for missing
    assert list(factors.parse(",Mom   \n19261103,    0.56\n").columns) == ["momentum"]
    with pytest.raises(ValueError):
        factors.parse("<html>moved</html>")


def test_the_factor_fit_separates_a_factor_bet_from_its_own_return():
    data = french()
    rng = np.random.default_rng(5)
    bet = data["rf"] + 0.9 * data["market"] + 0.5 * data["small"] + rng.normal(0, 0.001, len(data))
    f = factors.fit(bet, data)
    assert f["verdict"] == "factor" and f["r2"] > 0.9 and abs(f["alpha"]) < 0.02
    assert f["leans"]["market"] == pytest.approx(0.9, abs=0.03) and f["leans"]["small"] == pytest.approx(0.5, abs=0.05)
    assert "factor bet" in factors.words(f) and "stock market as a whole" in factors.words(f)

    skill = data["rf"] + 0.0006 + rng.normal(0, 0.003, len(data))  # 15% a year that owes nothing to the factors
    f = factors.fit(skill, data)
    assert f["verdict"] == "own" and f["alpha"] == pytest.approx(0.15, abs=0.04) and f["r2"] < 0.05
    assert factors.fit(skill.tail(100), data) is None            # too few shared days to say anything
    assert factors.fit(skill, None) is None                       # the factors haven't loaded


def test_a_failed_factor_download_is_recorded_and_not_retried_at_once():
    store, calls = MemoryStore(verbose=False), []

    def broken(name):
        calls.append(name)
        raise OSError("server said no")

    at = now()
    assert factors.refresh(store, fetch=broken, at=at) is None
    assert "server said no" in store.get_state(factors.STATE)["error"]
    factors.refresh(store, fetch=broken, at=at + timedelta(minutes=5))
    assert len(calls) == 1                                        # inside the hour: French's server is left alone
    factors.refresh(store, fetch=broken, at=at + timedelta(hours=2))
    assert len(calls) == 2

    def csv(frame):
        rows = "\n".join(f"{d:%Y%m%d}," + ",".join(f"{v * 100:.4f}" for v in r) for d, r in zip(frame.index, frame.to_numpy()))
        return "notes\n\n," + ",".join(frame.columns) + "\n" + rows + "\n\nCopyright\n"

    data = french(400)
    files = {factors.FILES[0]: csv(data[["market", "small", "value", "rf"]].set_axis(["Mkt-RF", "SMB", "HML", "RF"], axis=1)),
             factors.FILES[1]: csv(data[["momentum"]].set_axis(["Mom"], axis=1))}
    loaded = factors.refresh(store, fetch=files.__getitem__, at=at + timedelta(hours=4))
    assert len(loaded) == 400 and store.get_state(factors.STATE)["error"] is None
    assert factors.current() is loaded and loaded["market"].iloc[0] == pytest.approx(data["market"].iloc[0], abs=1e-6)


def test_a_strategy_that_passes_gets_a_factor_check_and_none_without_the_data(days):
    store = MemoryStore(verbose=False)
    [t] = loop.score(store, days, [variant("Gap fade", 0.5)], {"model": "m"}, kind="day")
    assert t["status"] == "promoted" and "factors" not in t["checks"]  # research carries on without the data
    factors.use(french(2600, start="2016-01-04"))
    [t] = loop.score(store, days, [variant("Gap fade wider", 0.6)], {"model": "m"}, kind="day")
    f = t["checks"]["factors"]
    assert f["verdict"] in ("own", "factor", "unclear") and f["to"] <= "2023-12-31" and "volatility" not in f
    assert t["checks"]["prop"]["firm"] == loop.PROP_FIRM and t["checks"]["prop"]["challenge"]["starts"] > 50


def test_the_allocator_counts_a_shared_factor_lean_as_overlap():
    data = french()
    rng = np.random.default_rng(9)
    # Both lean on small companies; over the last year their own noise made them look unrelated
    a = 0.8 * data["small"] + rng.normal(0, 0.004, len(data))
    b = 0.8 * data["small"] + rng.normal(0, 0.004, len(data))
    c = pd.Series(rng.normal(0.0003, 0.006, len(data)), index=data.index)
    implied = factors.implied_overlap({"1": a, "2": b, "3": c}, data)
    assert implied[("1", "2")] == implied[("2", "1")] > 0.3 > abs(implied[("1", "3")])
    items = [{"id": i, "name": str(i), "returns": r.tail(252), "stats": {}} for i, r in ((1, a), (2, b), (3, c))]
    plain, leaning = allocator.weights(items), allocator.weights(items, implied={k: max(v, 0.9) for k, v in implied.items()
                                                                                  if set(k) == {"1", "2"}})
    assert leaning["weights"]["3"] > plain["weights"]["3"]        # the two small-company bets share one slice
    assert "lean on the same factors" in leaning["reasons"]["1"] and "lean" not in leaning["reasons"]["3"]
    assert sum(leaning["weights"].values()) + leaning["cash"] == pytest.approx(1.0)
