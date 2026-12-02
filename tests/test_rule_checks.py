"""Checks on the research rules: the pass-rate funnel, the shadow paper desk and the known-strategy check."""
from datetime import date, timedelta

from test_gates import settings
from test_research import market

from mackie import paper
from mackie.research import checks
from mackie.store import MemoryStore, now

RECIPE = {"universe": ["SPY"], "signals": [{"type": "trend", "params": {"days": 50}, "weight": 1.0}],
          "regime_filter": False, "regime_days": None, "sizing": "equal", "target_vol": None, "max_leverage": 1.0,
          "rebalance": "M", "allow_short": False}


def trial(i, failed_at=None, status="tested", days_ago=1):
    return {"id": i, "name": f"S{i}", "recipe": RECIPE, "status": status, "failed_at": failed_at,
            "validation": {"sharpe": 1.0, "spy_sharpe": 0.5}, "ts": (now() - timedelta(days=days_ago)).isoformat()}


def idea(i):
    """A recipe of its own idea family (loop.family): a different blend of signal kinds or market filter for each i."""
    from itertools import combinations

    kinds = ["trend", "momentum", "absolute_momentum", "mean_reversion", "breakout"]
    blends = [c for n in range(1, 6) for c in combinations(kinds, n)]
    return {**RECIPE, "signals": [{"type": k, "params": {}, "weight": 1.0} for k in blends[i % 31]],
            "regime_filter": i >= 31}


def test_funnel_counts_each_rule():
    trials = ([trial(i, "validation") for i in range(6)] + [trial(10, "dsr"), trial(11, "monte_carlo"),
              trial(12, None, "promoted"), trial(13, "validation", days_ago=30)])
    f = checks.funnel(trials)
    swing = f["recent"]["swing"]
    assert swing["total"] == 9 and swing["passed"] == 1
    rules = {r["rule"]: r for r in swing["rules"]}
    assert rules["validation"]["reached"] == 9 and rules["validation"]["failed"] == 6
    assert rules["dsr"]["reached"] == 3 and rules["dsr"]["pass_rate"] == round(2 / 3, 3)
    assert rules["monte_carlo"]["reached"] == 2 and rules["holdout"]["reached"] == 1
    assert f["all"]["swing"]["total"] == 10 and f["recent"]["day"]["total"] == 0


def test_shadows_run_on_paper_and_get_a_verdict(monkeypatch):
    store, sent = MemoryStore(verbose=False), []
    monkeypatch.setattr("mackie.notify.notify", lambda title, *a, **kw: sent.append(title))
    near, far, clone = trial(3, "dsr"), trial(5, "dsr"), trial(6, "monte_carlo")
    near.update(dsr=0.6, recipe=idea(3)); far.update(dsr=0.2, recipe=idea(5))
    found = [trial(1, "monte_carlo"), trial(2, "downturn"), near, far, clone, trial(4, None, "promoted")]
    found[1]["recipe"] = idea(2)
    added = checks.shadows(store, found)
    # one per idea family (6 is a version of 1's idea); a luck-check failure only if it came close (3, not 5)
    assert sorted(t["id"] for t in added) == [1, 2, 3]
    assert checks.shadows(store, [trial(7, "downturn")]) == []  # its idea already has a shadow running
    for s in (items := paper.strategies(store)):
        if s["failed_at"] == "dsr":
            items.remove(s)
    paper._save(store, items)
    items = paper.strategies(store)
    assert {s["status"] for s in items} == {"shadow"} and items[0]["failed_at"] == "monte_carlo"
    assert paper.pipeline(store)["shadows"] == 2

    stats = {"growth": 0.12, "spy_growth": 0.05, "trades": 50, "days": 130, "worst_drop": -0.03,
             "backtest_worst_drop": -0.2, "monte_carlo": {}}
    monkeypatch.setattr(paper, "evaluate", lambda s, close, days: dict(stats))
    for s in items:
        s["started"] = (date.today() - timedelta(days=200)).isoformat()
    paper._save(store, items)
    changed = paper.update(store, settings(graduate_trades_swing=5), market(), date.today())
    assert [c[1] for c in changed] == ["shadow_done", "shadow_done"]  # never "awaiting": shadows can't graduate
    assert all(s["verdict"] == {"made_money": True, "beat_spy": True} for s in paper.strategies(store))
    assert sent and sent[0].startswith("A rejected strategy beat SPY")
    r = checks.shadow_report(store)
    assert r["finished"] == 2 and r["beat_spy"] == 2 and r["running"] == 0 and r["by_rule"]["downturn"] == 1

    store2 = MemoryStore(verbose=False)
    many = [trial(i, "downturn") for i in range(checks.SHADOW_MAX + 5)]
    for i, t in enumerate(many):
        t["recipe"] = idea(i)
    checks.shadows(store2, many)
    assert len(paper.strategies(store2)) == checks.SHADOW_MAX


def test_near_winners_go_on_as_shadows_once(monkeypatch):
    store, sent = MemoryStore(verbose=False), []
    monkeypatch.setattr("mackie.notify.notify", lambda title, *a, **kw: sent.append(title))
    for i, (sharpe, rec) in enumerate([(1.4, idea(1)), (1.43, idea(1)), (1.2, idea(2)), (0.9, idea(3))], 1):
        store.insert("research_trials", {"name": f"N{i}", "recipe": rec, "status": "tested", "failed_at": "dsr",
                                         "dsr": 0.4, "validation": {"sharpe": sharpe, "spy_sharpe": 1.0}})
    store.insert("research_trials", {"name": "Other", "recipe": idea(4), "status": "tested", "failed_at": "money",
                                     "validation": {"sharpe": 2.0}})
    assert checks.shadow_near_winners(store, limit=2) == ["N2", "N3"]  # best of each idea, best ideas first
    assert {s["status"] for s in paper.strategies(store)} == {"shadow"} and len(sent) == 1
    assert checks.shadow_near_winners(store) is None  # once


def test_calibrate_runs_the_known_strategies():
    store = MemoryStore(verbose=False)
    state = checks.calibrate(store, market())
    assert [r["name"] for r in state["results"]] == [k[0] for k in checks.KNOWN]
    assert all(r["failed_at"] in (None, *checks.RULES) and r["result"] for r in state["results"])
    assert store.get_state(checks.CALIBRATION)["passed"] == state["passed"]
