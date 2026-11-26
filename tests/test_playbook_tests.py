"""The Claude desk's playbook strategies are backtested by research, and paused if they fail."""
from types import SimpleNamespace

import pytest
from test_day_trades_traced import answer, refused
from test_desks import FakeBatches, closes, settings
from test_intraday_research import ORB, gappy_bars

from mackie import report
from mackie.agent import desk
from mackie.daytrade import engine as day_engine
from mackie.research import factory, playbook_tests
from mackie.store import MemoryStore

ORB_PB = {"id": 1, "name": "Opening Range Breakout - test phase (carrots)", "status": "active", "desk": "stocks",
          "rules": "Buy when the 9:45 bar closes above the first 15 minutes' high; stop at the range low; 2R target.",
          "symbols": ["SPY", "QQQ"], "hold": "day", "why": "momentum after the open"}
TREND_PB = {"id": 2, "name": "Weekly trend", "status": "active", "desk": "stocks", "rules": "Hold SPY above its 100-day",
            "symbols": ["SPY"], "hold": "swing", "why": "trend"}


@pytest.fixture(scope="module")
def days():
    return {"SPY": day_engine.prepare(gappy_bars("SPY", days=2100)), "QQQ": day_engine.prepare(gappy_bars("QQQ", days=2100, seed=5))}


def batch(store, results, days=None, monkeypatch=None, sent=None):
    sent = [] if sent is None else sent
    monkeypatch.setattr("mackie.notify.notify", lambda title, msg, **kw: sent.append((title, kw.get("detail"))))
    batches = FakeBatches([])
    client = SimpleNamespace(messages=SimpleNamespace(batches=batches))
    factory.submit(store, settings(research_per_day=300), client)
    batches.status, batches.results = "ended", lambda bid: iter(results)
    factory.collect(store, settings(), closes, client, force=True, load_days=(lambda m: days) if days else None)
    return batches.created[0], sent


def book(*items):
    store = MemoryStore(verbose=False)
    desk.save_playbook(store, [dict(x) for x in items])
    return store


def strategy(store, pid):
    return next(p for p in desk.playbook(store) if p["id"] == pid)


def test_each_active_playbook_strategy_is_sent_once_per_version_of_its_rules(monkeypatch):
    store = book(ORB_PB, TREND_PB, {**TREND_PB, "id": 3, "status": "paused"})
    sent, _ = batch(store, [], monkeypatch=monkeypatch)
    ours = {r["custom_id"]: r for r in sent if "pb-" in r["custom_id"]}
    assert set(ours) == {"day-pb-1", "pb-2"}  # a day trade on the day form, a swing on the swing form, paused left out
    text = ours["day-pb-1"]["params"]["messages"][0]["content"]
    assert ORB_PB["rules"] in text and "never been backtested" in text and "v1" in text
    assert ours["pb-2"]["params"]["output_config"]["format"]["schema"] != ours["day-pb-1"]["params"]["output_config"]["format"]["schema"]
    assert strategy(store, 1)["research"]["status"] == "sent" and playbook_tests.due(store) == []
    assert playbook_tests.label(strategy(store, 1)) == "untested, in tonight's backtest"
    # a new version of the rules is tested again
    desk.save_playbook(store, [{**p, "rules": p["rules"] + " Only before 11:00."} if p["id"] == 1 else p
                               for p in desk.playbook(store)])
    assert [p["id"] for p in playbook_tests.due(store)] == [1]
    assert playbook_tests.label(strategy(store, 1)) == "untested (rules changed), backtest queued"


def test_a_strategy_research_fails_is_paused_and_one_it_passes_keeps_running(days, monkeypatch):
    store = book(ORB_PB)
    v1, v2 = {**ORB, "name": "ORB carrots v1"}, {**ORB, "name": "ORB carrots v2", "params": [{"name": "minutes", "value": 15}]}
    _, told = batch(store, [answer("day-pb-1", [v1, v2])], days=days, monkeypatch=monkeypatch)
    p = strategy(store, 1)
    trials = {t["name"]: t for t in store.rows("research_trials")}
    assert set(trials) == {"ORB carrots v1", "ORB carrots v2"} and all(t["origin"] == "playbook" for t in trials.values())
    assert p["research"]["status"] == "failed" and p["status"] == "paused" and p["paused_by"] == "research"
    assert [x["name"] for x in p["research"]["trials"]] == ["ORB carrots v1", "ORB carrots v2"]
    paused = [d for t, d in told if t == "Playbook strategy paused: it failed research"]
    assert len(paused) == 1 and "turn it back on" in paused[0]
    assert playbook_tests.due(store) == []  # not re-sent while its rules are the same, even if turned back on
    desk.set_status(store, 1, "active")
    assert playbook_tests.due(store) == [] and playbook_tests.label(strategy(store, 1)).startswith("failed research, running")

    won = book(ORB_PB)
    monkeypatch.setattr(factory, "score", lambda store, data, recipes, info, kind="swing", errors=None: [
        {"name": n, "status": "promoted", "failed_at": None} for n, *_ in recipes])
    monkeypatch.setattr(factory, "paper_winners", lambda *a, **k: [])
    batch(won, [answer("day-pb-1", [v1])], days=days, monkeypatch=monkeypatch)
    p = strategy(won, 1)
    assert p["research"]["status"] == "passed" and p["status"] == "active" and playbook_tests.label(p) == "passed research"


def test_one_research_cannot_build_is_marked_and_errors_go_round_again(days, monkeypatch):
    store = book(ORB_PB)
    _, told = batch(store, [answer("day-pb-1", [])], days=days, monkeypatch=monkeypatch)
    p = strategy(store, 1)
    assert p["research"]["status"] == "not_tested" and p["status"] == "active" and "Playbook strategy couldn't be backtested" in [t for t, _ in told]

    store = book(ORB_PB)
    for n in range(1, playbook_tests.MAX_TRIES + 1):
        store.set_state(factory.STATE, {})  # a new night
        batch(store, [refused("day-pb-1", "overloaded")], days=days, monkeypatch=monkeypatch)
        r = strategy(store, 1)["research"]
        if n < playbook_tests.MAX_TRIES:
            assert r["status"] == "waiting" and r["tries"] == n and [p["id"] for p in playbook_tests.due(store)] == [1]
    assert r["status"] == "not_tested" and "tried 3 times" in r["why"]


def test_the_report_and_the_desk_say_how_each_playbook_strategy_was_tested(monkeypatch):
    from mackie.agent.trader import _tested

    store = book(ORB_PB, TREND_PB)
    text, _ = report.build(store, settings())
    assert "each is backtested by research, and paused if it fails" in text
    assert "- Opening Range Breakout - test phase (carrots) (untested, backtest queued): 0 trades" in text
    assert _tested(strategy(store, 2)) == "untested, backtest queued"
