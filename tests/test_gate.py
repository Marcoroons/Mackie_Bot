"""The gate: Claude reads the market reader each night and says go or hold for every coded strategy."""
import json

from daytrade_fakes import FakeClaude, text
from fakes import FakeBroker

from mackie import executor, regime
from mackie.agent import gate
from mackie.agent.trader import _reader
from mackie.store import MemoryStore, now
from test_executor import RECIPE, T, close, expected, settings  # noqa: F401 (close is a fixture)

READING = {"as_of": "2025-01-01", "state": "rough", "probs": {"calm": 0.02, "choppy": 0.1, "rough": 0.88},
           "since": "2024-12-27", "days_in_state": 3, "fitted_on": "2009-12-01 to 2024-11-29",
           "looks": {"rough": {"typical_move": 0.025}}, "log": [{"date": "2025-01-01", "state": "rough"}]}


def world(*items):
    store = MemoryStore(verbose=False)
    store.set_state(regime.STATE, READING)
    store.set_state("paper_desk", {"strategies": [
        {"id": i, "name": f"strategy {i}", "kind": "swing", "status": status, "recipe": RECIPE, "started": "2024-06-03",
         "stats": {}} for i, status in items]})
    return store


def answer(*calls, summary="Rough market: trend rules hold."):
    return [text(json.dumps({"summary": summary, "calls": [{"id": i, "call": c, "why": w} for i, c, w in calls]}))]


def test_each_strategy_gets_a_call_and_only_graduated_holds_are_applied():
    store = world((1, "graduated"), (2, "paper"), (3, "shadow"))
    fake = FakeClaude([answer((1, "hold", "breakouts lose in rough markets"), (2, "hold", "same"), (9, "hold", "?"))])
    e = gate.nightly(settings(anthropic_key="a"), store, fake)
    assert e["date"] == "2025-01-01" and e["holds"] == 2 and e["reader"]["state"] == "rough"
    assert {k: (c["call"], c["applied"]) for k, c in e["calls"].items()} == {
        "1": ("hold", True), "2": ("hold", False), "3": ("go", False)}  # 3 wasn't answered: go; 9 isn't a strategy
    sent = json.loads(fake.requests[0]["messages"][0]["content"][0]["text"])
    assert sent["market_reader"]["state"] == "rough" and [s["id"] for s in sent["strategies"]] == [1, 2, 3]
    assert sent["strategies"][0]["rules"]["buy"]  # its rules in plain words
    assert fake.requests[0]["output_config"]["format"]["type"] == "json_schema"
    run = store.recent("agent_runs")[0]
    assert run["kind"] == "gate" and "cost" in run and fake.requests[0]["model"] == "claude-sonnet-5-5"
    assert gate.nightly(settings(anthropic_key="a"), store, fake) is None and len(fake.requests) == 1  # once a night
    assert gate.holds(store, [1, 2, 3], T) == {"1": "breakouts lose in rough markets", "2": "same"}
    assert "2 of 3 strategies held" in gate.line(store)


def test_it_is_skipped_without_a_reading_a_strategy_or_budget():
    fake = FakeClaude([])
    bare = MemoryStore(verbose=False)
    assert gate.nightly(settings(anthropic_key="a"), bare, fake) is None  # no reading yet
    assert gate.nightly(settings(anthropic_key="a"), world(), fake) is None  # nothing to judge
    store = world((1, "paper"))
    store.insert("agent_runs", {"ts": now(), "kind": "check", "cost": 99.0})
    assert gate.nightly(settings(anthropic_key="a", agent_daily_spend=5.0), store, fake) is None
    assert store.get_state(gate.STATE)["skipped"]["why"] == "daily Claude budget used" and not fake.requests


def test_a_hold_stops_adding_but_never_stops_getting_out():
    owners = {"SPY": {"1": 1.0}, "QQQ": {"1": 0.5, "2": 0.5}, "IWM": {"1": 1.0}}
    positions = {"SPY": {"qty": 10}, "QQQ": {"qty": 20}, "IWM": {"qty": 5}}
    prices = {"SPY": 100.0, "QQQ": 100.0, "IWM": 100.0, "GLD": 100.0}
    parts = {"SPY": {"1": 1500.0}, "QQQ": {"1": 600.0, "2": 1500.0}, "IWM": {"1": -400.0}, "GLD": {"1": 800.0}}
    goal = {k: sum(v.values()) for k, v in parts.items()}
    goal, parts, blocked = gate.apply({"1": "rough"}, goal, parts, owners, positions, prices)
    assert goal == {"SPY": 1000.0, "QQQ": 2100.0}  # SPY kept at $1,000; QQQ cut to $600 is allowed; 2 isn't held
    assert "IWM" not in goal and "GLD" not in goal  # a flip to short becomes flat; nothing new opens
    assert {b["symbol"] for b in blocked} == {"SPY", "IWM", "GLD"}


def test_the_executor_trades_as_coded_unless_the_gate_holds(close):  # noqa: F811
    store = world((1, "graduated"))
    store.set_state("allocation", {"weights": {"1": 1.0}, "cash": 0.0, "reasons": {}})
    gate.nightly(settings(anthropic_key="a"), store, FakeClaude([answer((1, "hold", "rough"))]))
    broker = FakeBroker()
    out = executor.run_due(settings(), broker, store, lambda: close, T)
    assert broker.orders == [] and out["gate"]["held"] == {"1": "rough"} and out["gate"]["held_back"]
    assert gate.latest(store)["held_back"] == out["gate"]["held_back"]

    store = world((1, "graduated"))
    store.set_state("allocation", {"weights": {"1": 1.0}, "cash": 0.0, "reasons": {}})
    gate.nightly(settings(anthropic_key="a"), store, FakeClaude([answer((1, "go", "fine"))]))
    broker = FakeBroker()
    executor.run_due(settings(), broker, store, lambda: close, T)
    assert {o[1]: o[3] for o in broker.orders} == expected(RECIPE, close, 50_000)


def test_the_desks_see_the_reader_and_the_gate():
    store = world((1, "paper"))
    assert _reader(MemoryStore(verbose=False)) == "no reading yet"
    gate.nightly(settings(anthropic_key="a"), store, FakeClaude([answer((1, "hold", "rough"))]))
    r = _reader(store)
    assert r["state"] == "rough" and "unproven" in r["caution"] and r["gate_tonight"]["held"] == ["strategy 1"]
