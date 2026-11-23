"""Day-trade research: Claude's intraday ideas go through the same gates as the daily ones, on 5-minute bars."""
import json
from datetime import timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from daytrade_fakes import fake_bars
from test_desks import FakeBatches, settings

from mackie import paper
from mackie.daytrade import engine as day_engine
from mackie.research import factory, intraday, loop, optimise
from mackie.store import MemoryStore

def gappy_bars(symbol, days=2450, seed=3):
    """Every open gaps about 1% and drifts back to the previous close by midday: a gap fade that works."""
    rng = np.random.default_rng(seed)
    out, p = [], 100.0
    for d in pd.bdate_range("2016-01-04", periods=days):
        idx = pd.date_range(f"{d.date()} 09:30", periods=78, freq="5min", tz="America/New_York")
        gap = rng.choice([-1, 1]) * rng.uniform(0.8, 1.2) / 100
        o0 = p * (1 + gap)
        path = np.r_[np.linspace(o0, p, 30), p * np.exp(np.cumsum(rng.normal(0.00002, 0.0004, 48)))]
        c = path * (1 + rng.normal(0, 0.0002, 78))
        o = np.r_[o0, c[:-1]]
        out.append(pd.DataFrame({"open": o, "high": np.maximum(o, c) * 1.0003, "low": np.minimum(o, c) * 0.9997,
                                 "close": c, "volume": 1000.0}, index=idx))
        p = c[-1]
    return pd.concat(out)

@pytest.fixture(scope="module")
def days():
    return {"SPY": day_engine.prepare(gappy_bars("SPY")),
            "QQQ": day_engine.prepare(fake_bars("QQQ", start="2016-01-04", days=2450))}

FADE = {"name": "Gap fade", "hypothesis": "overnight gaps overshoot", "entry": "gap_fade",
        "params": [{"name": "gap_pct", "value": 0.5}], "direction": "both", "target": "natural",
        "earliest_entry": "09:35", "markets": ["SPY"]}
ORB = {"name": "ORB", "hypothesis": "h", "entry": "opening_range_breakout",
       "params": [{"name": "minutes", "value": 30}], "markets": ["QQQ"]}

def stored(raw):
    return intraday.to_dict(intraday.DayIdea.model_validate(raw))

def test_day_recipes_are_the_labs_strategies_split_into_locked_years(days):
    r = stored({**FADE, "params": [{"name": "gap_pct", "value": 99}, {"name": "nonsense", "value": 1}]})
    assert r["engine"] == "day" and intraday.is_day({"recipe": r}) and not intraday.is_day({"recipe": {"universe": []}})
    assert r["params"] == {"gap_pct": intraday.strategy(r).settings()["gap_pct"]}  # clamped
    with pytest.raises(ValueError):
        intraday.DayIdea.model_validate({**FADE, "markets": ["DOGE"]})
    schema = intraday.DayProposal.model_json_schema()["$defs"]["DayIdea"]["properties"]
    assert "hypothesis" in schema and not {"start", "end", "cost_pct"} & set(schema)  # Claude can't move the years

    scores = intraday.evaluate(stored(FADE), days)
    assert "holdout" not in scores  # only computed once, at promotion
    tr, va = scores["train"], scores["validation"]
    assert tr["days"] > va["days"] > 400 and va["trades"] > intraday.MIN_TRADES and va["enough_trades"]
    assert va["sharpe"] > va["spy_sharpe"] and "growth_at_spy_risk" in va
    held = intraday.evaluate(stored(FADE), days, include_holdout=True)["holdout"]
    assert held["days"] > 200

    # Costs are charged per side: the paper desk's doubled cost earns less
    net, trades = intraday.returns(stored(FADE), days)
    worse, _ = intraday.returns(stored(FADE), days, cost_pct=intraday.PAPER_COST_PCT)
    assert len(trades) and worse.sum() < net.sum()
    nudged = intraday.nudge({**stored(FADE), "stop_pct": 4.5, "trend_days": 190}, 1.2)
    assert nudged["params"]["gap_pct"] == pytest.approx(0.6) and nudged["stop_pct"] == 5.0 and nudged["trend_days"] == 200

def test_day_strategies_pass_the_same_gates_and_join_the_paper_desk(days):
    store = MemoryStore(verbose=False)
    rare = {**FADE, "name": "Rare fade", "min_gap_pct": 1.19}  # too few trades to trust
    new = loop.score(store, days, [(x["name"], x["hypothesis"], stored(x)) for x in (FADE, ORB, rare)],
                     {"model": "m"}, kind="day")
    by = {t["name"]: t for t in new}
    assert by["Gap fade"]["status"] == "promoted" and by["Gap fade"]["holdout"]
    assert by["Gap fade"]["monte_carlo"]["passed"] and by["Gap fade"]["monte_carlo"]["without_lucky"] > 0
    assert by["ORB"]["failed_at"] in ("validation", "dsr", "robust") and "holdout" not in by["ORB"]
    assert by["Rare fade"]["failed_at"] == "validation" and not by["Rare fade"]["validation"]["enough_trades"]

    # Swing and day trials don't mix: each is deflated, shown and optimised separately
    trials = store.rows("research_trials")
    assert all(loop.kind_of(t) == "day" for t in trials)
    assert optimise.near_misses(trials, 10, kind="swing") == []
    assert "Gap fade" in intraday.leaderboard_text(trials, [])
    assert "holdout" not in intraday.leaderboard_text(trials, [])

    # On the paper desk it runs as coded on each new day's bars, needing 3 months and 100 trades
    item = paper.add(store, by["Gap fade"], kind="day")
    assert item["kind"] == "day" and paper.day_markets(store) == ["SPY"]
    items = paper.strategies(store)
    last = days["SPY"][-1].date.date()
    items[0]["started"] = (last - timedelta(days=130)).isoformat()
    paper._save(store, items)
    assert paper.update(store, settings(), None, last) == []  # no minute bars tonight: scores kept, nothing decided
    assert "stats" not in paper.strategies(store)[0]
    assert paper.update(store, settings(), None, last, days=days) == []  # 4 months, but under 100 trades
    st = paper.strategies(store)[0]["stats"]
    assert 50 <= st["trades"] < 100 and st["holdings"] == {} and st["band"] is not None and st["growth"] > 0
    changed = paper.update(store, settings(graduate_trades_day=50), None, last, days=days)
    assert [c[1] for c in changed] == ["awaiting"] and "(day)" in paper.describe(changed[0][0])

def test_factory_sends_day_trade_requests_and_scores_them_on_minute_bars(days, monkeypatch):
    monkeypatch.setattr("mackie.notify.notify", lambda *a, **k: None)
    store = MemoryStore(verbose=False)
    batches = FakeBatches([])
    client = SimpleNamespace(messages=SimpleNamespace(batches=batches))
    factory.submit(store, settings(research_per_day=300), client)
    reqs = batches.created[0]
    day_reqs = [r for r in reqs if r["custom_id"].startswith("day-")]
    assert len(reqs) == 30 and len(day_reqs) == 9
    assert "5-minute bars" in day_reqs[0]["params"]["system"][0]["text"]
    assert "DayIdea" in json.dumps(day_reqs[0]["params"]["output_config"]["format"]["schema"])

    batches.status = "ended"

    def reply(custom_id, recipes):
        msg = SimpleNamespace(content=[SimpleNamespace(type="text", text=json.dumps({"notes": "n", "recipes": recipes}))],
                              stop_reason="end_turn", usage=SimpleNamespace(input_tokens=1, output_tokens=1,
                                                                            cache_read_input_tokens=0,
                                                                            cache_creation_input_tokens=0))
        return SimpleNamespace(custom_id=custom_id, result=SimpleNamespace(type="succeeded", message=msg))

    batches.results = lambda bid: iter([reply("day-focus-0", [FADE, ORB, {**ORB, "markets": ["NOPE"]}])])
    asked = []

    def load_days(markets):
        asked.append(markets)
        return days

    from test_desks import closes

    new = factory.collect(store, settings(), closes, client, force=True, load_days=load_days)
    assert asked == [["QQQ", "SPY"]] and sorted(t["name"] for t in new) == ["Gap fade", "ORB"]
    last = store.get_state(factory.STATE)["last"]
    assert last["day_tested"] == 2 and last["day_promoted"] == 1
    assert [s["kind"] for s in paper.strategies(store)] == ["day"]
    assert any(r["notes"].startswith(factory.DAY_NOTE) for r in store.rows("research_rounds"))

    # The next batch shows Claude the day-trade results (and its own notes) only in the day-trade requests
    batches.created.clear()
    assert factory.submit(store, settings(research_per_day=300), client) is None  # one batch a day, even on a rerun
    st = store.get_state(factory.STATE)
    store.set_state(factory.STATE, {**st, "submitted_day": "2000-01-01"})  # the next night
    factory.submit(store, settings(research_per_day=300), client)
    reqs = batches.created[0]
    day_board = next(r for r in reqs if r["custom_id"].startswith("day-"))["params"]["system"][1]["text"]
    swing_board = next(r for r in reqs if r["custom_id"].startswith("focus-"))["params"]["system"][1]["text"]
    assert "Gap fade" in day_board and "Gap fade" not in swing_board

def test_rsi_is_vectorised_without_changing_its_values():
    close = 100 + np.cumsum(np.random.default_rng(1).normal(0, 1, 78))
    got = day_engine._rsi(close, 5)
    diff = np.diff(close)
    for i in range(5, len(close)):
        w = diff[i - 5:i]
        up, down = w[w > 0].sum(), -w[w < 0].sum()
        assert got[i] == pytest.approx(100.0 if down == 0 else 100 - 100 / (1 + up / down))
    assert np.isnan(got[:5]).all()


def test_a_version_of_a_winner_must_be_ten_percent_better(days):
    store = MemoryStore(verbose=False)
    [won] = loop.score(store, days, [(FADE["name"], "h", stored(FADE))], {"model": "m"}, kind="day")
    assert won["status"] == "promoted"
    same = {**FADE, "name": "Gap fade 0.6%", "params": [{"name": "gap_pct", "value": 0.6}]}  # passes too, no better
    [child] = loop.score(store, days, [(same["name"], "h", stored(same), won["id"], "improved")], {"model": "m"},
                         kind="day")
    assert child["validation"]["sharpe"] < optimise.UPGRADE * won["validation"]["sharpe"]
    assert child["status"] == "not_better" and child["failed_at"] == "upgrade"
    # The idea's one locked test went to the winner: the version is judged against it, with no second look
    assert not child.get("holdout") and child["checks"]["locked"] == {"used_by": won["id"], "name": won["name"], "passed": True}
    assert optimise.near_misses(store.rows("research_trials"), 10) == []  # not a near-miss either
