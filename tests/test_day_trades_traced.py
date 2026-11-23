"""A batch that tests no day trades must say why, and one recipe the engine can't run must not lose the rest."""
import json
from types import SimpleNamespace

import anthropic
import pytest
from test_desks import FakeBatches, closes, recipe, settings
from test_intraday_research import FADE, ORB, gappy_bars

from mackie import watchdog
from mackie.daytrade import engine as day_engine
from mackie.research import factory, intraday, loop
from mackie.research.researcher import Proposal
from mackie.store import MemoryStore
from mackie.web import status


@pytest.fixture(scope="module")
def days():
    return {"SPY": day_engine.prepare(gappy_bars("SPY", days=2100)), "QQQ": day_engine.prepare(gappy_bars("QQQ", days=2100, seed=5))}


def answer(custom_id, recipes, stop_reason="end_turn", text=None):
    text = json.dumps({"notes": "n", "recipes": recipes}) if text is None else text
    msg = SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], stop_reason=stop_reason,
                          usage=SimpleNamespace(input_tokens=1, output_tokens=1, cache_read_input_tokens=0,
                                                cache_creation_input_tokens=0))
    return SimpleNamespace(custom_id=custom_id, result=SimpleNamespace(type="succeeded", message=msg))


def refused(custom_id, message="Schema is too complex for compilation."):
    error = SimpleNamespace(type="error", error=SimpleNamespace(type="invalid_request_error", message=message))
    return SimpleNamespace(custom_id=custom_id, result=SimpleNamespace(type="errored", error=error))


def collected(results, days=None, sent=True, monkeypatch=None):
    """A store after one batch with these results has been collected, and the trials it saved."""
    monkeypatch.setattr("mackie.notify.notify", lambda *a, **k: None)
    store, batches = MemoryStore(verbose=False), FakeBatches([])
    client = SimpleNamespace(messages=SimpleNamespace(batches=batches))
    if sent:
        factory.submit(store, settings(research_per_day=300), client)
    else:
        store.set_state(factory.STATE, {"batch_id": "batch_1"})  # a batch sent by the code before this change
    batches.status, batches.results = "ended", lambda bid: iter(results)
    new = factory.collect(store, settings(), closes, client, force=True, load_days=(lambda m: days) if days else None)
    return store, new


def shape(node, out=None):
    """How many optional fields and "this or that" fields a schema has: what makes Anthropic's grammar big."""
    out = {"optional": 0, "unions": 0} if out is None else out
    if isinstance(node, dict):
        out["unions"] += "anyOf" in node or isinstance(node.get("type"), list)
        if node.get("type") == "object":
            out["optional"] += len(set(node.get("properties", {})) - set(node.get("required", [])))
        for v in node.values():
            shape(v, out)
    elif isinstance(node, list):
        for v in node:
            shape(v, out)
    return out


def test_the_form_claude_fills_in_stays_small_enough_to_compile():
    day = anthropic.transform_schema(intraday.ask_schema())
    assert shape(day) == {"optional": 0, "unions": 0}  # was 17 and 8: each one roughly doubles the grammar
    assert shape(anthropic.transform_schema(Proposal.model_json_schema())) == {"optional": 2, "unions": 3}  # works live
    idea = day["$defs"]["DayIdea"]
    assert set(idea["required"]) == set(idea["properties"]) and not {"start", "end", "cost_pct"} & set(idea["properties"])
    assert idea["properties"]["stop_pct"]["type"] == "number" and "0 uses the rule's own stop" in idea["properties"]["stop_pct"]["description"]
    assert idea["properties"]["trend_days"]["description"].endswith("0 = not used, otherwise 5 to 200")
    assert "null" not in json.dumps(day) and "null" not in intraday.SYSTEM


def test_zero_and_empty_mean_off_when_claude_fills_in_every_field():
    filled = {**FADE, "stop_pct": 0, "trail_pct": 0.0, "min_gap_pct": 0, "max_gap_pct": 0, "trend_days": 0,
              "min_prev_range_pct": 0, "hedge": "", "parent": "", "target_value": 2, "latest_entry": "15:00",
              "exit_time": "15:50", "max_trades_per_day": 1}
    idea = intraday.from_claude(filled)
    assert idea.parent is None and intraday.to_dict(idea) == intraday.to_dict(intraday.DayIdea.model_validate(FADE))
    kept = intraday.to_dict(intraday.from_claude({**filled, "stop_pct": 0.5, "trend_days": 50, "max_trades_per_day": 2}))
    assert (kept["stop_pct"], kept["trend_days"], kept["max_trades_per_day"]) == (0.5, 50, 2)
    pair = intraday.from_claude({**filled, "entry": "pair_reversion", "params": [], "markets": ["AAPL"], "hedge": "xlk"})
    assert pair.hedge == "XLK"
    with pytest.raises(ValueError):  # a two-legged rule still needs its hedge
        intraday.from_claude({**filled, "entry": "pair_reversion", "params": [], "markets": ["AAPL"]})


def test_a_batch_whose_day_requests_all_fail_says_so_everywhere(monkeypatch):
    results = [answer("focus-0", [recipe("Mom 6m", 126)])] + [refused(f"day-focus-{i}") for i in range(9)]
    store, new = collected(results, monkeypatch=monkeypatch)
    state = store.get_state(factory.STATE)
    last = state["last"]
    assert [t["name"] for t in new] == ["Mom 6m"] and last["day_tested"] == 0 and "day_requests" not in state
    assert last["day_error"] == ("all 9 requests to Claude failed (invalid_request_error: Schema is too complex for "
                                 "compilation.)")
    assert last["kinds"]["day"]["failed"] == 9 and last["kinds"]["swing"] == {
        "requests": 1, "failed": 0, "proposed": 1, "rejected": 0, "errors": 0, "tested": 1, "why": None}

    alarms = watchdog.problems(store)
    assert "Schema is too complex" in alarms["no_day_trades"] and "Swing strategies are not affected" in alarms["no_day_trades"]
    assert status._research(state, alarms, watchdog.now())[0] == status.BAD
    text = watchdog.digest(store, new, last)
    assert "Day trades not tested: all 9 requests to Claude failed" in text
    assert "Day trades lost on the way: 9 requests failed. First reason: invalid_request_error" in text
    assert "Swing lost" not in text
    printed = watchdog.summary(store)
    assert printed["research"]["last"]["day_error"] == last["day_error"] and printed["trials"] == {"swing": 1}
    assert json.dumps(printed, default=str)  # it is printed as JSON by `python -m mackie watchdog`


def test_each_way_of_testing_no_day_trades_has_its_own_reason(days, monkeypatch):
    def why(results, **kw):
        store, _ = collected(results, days=days, monkeypatch=monkeypatch, **kw)
        return store.get_state(factory.STATE)["last"]["day_error"]

    assert why([answer("focus-0", [])]) == "none of the 9 requests came back in the batch"
    assert why([answer("focus-0", [])], sent=False) is None  # an old batch with no day requests: nothing to report
    assert why([refused("day-focus-0", "boom")], sent=False) == "all 1 requests to Claude failed (invalid_request_error: boom)"
    cut = why([answer("day-focus-0", None, stop_reason="max_tokens", text='{"notes": "n", "recipes": [{"name"')])
    assert cut == "all 1 requests to Claude failed (Claude's answer was cut off or not JSON (stop reason: max_tokens))"
    assert why([answer("day-focus-0", [])]) == "Claude's answers held no strategies"
    bad = why([answer("day-focus-0", [{**ORB, "markets": ["NOPE"]}, {**FADE, "entry": "pair_reversion"}])])
    assert bad.startswith("none of the 2 strategies Claude proposed were valid (ORB was not valid:") and "unknown markets" in bad
    store, new = collected([answer("day-focus-0", [FADE, ORB])], days=days, monkeypatch=monkeypatch)
    assert len(new) == 2 and store.get_state(factory.STATE)["last"]["day_error"] is None and "no_day_trades" not in watchdog.problems(store)
    store.set_state(factory.STATE, {**store.get_state(factory.STATE), "batch_id": "batch_1"})
    client = SimpleNamespace(messages=SimpleNamespace(batches=SimpleNamespace(
        retrieve=lambda b: SimpleNamespace(processing_status="ended"), results=lambda b: iter([answer("day-focus-0", [FADE, ORB])]))))
    factory.collect(store, settings(), closes, client, force=True, load_days=lambda m: days)
    assert store.get_state(factory.STATE)["last"]["day_error"] == "all 2 valid strategies had been tested before"


def test_one_recipe_the_engine_cannot_run_does_not_lose_the_others(days, monkeypatch):
    real = intraday.evaluate

    def evaluate(recipe, data, **kw):
        if recipe["name"] == "ORB":
            raise KeyError("XLK")
        return real(recipe, data, **kw)

    monkeypatch.setattr(intraday, "evaluate", evaluate)
    store, new = collected([answer("day-focus-0", [FADE, ORB])], days=days, monkeypatch=monkeypatch)
    last = store.get_state(factory.STATE)["last"]
    assert [t["name"] for t in new] == ["Gap fade"] and [t["name"] for t in store.rows("research_trials")] == ["Gap fade"]
    assert last["day_tested"] == 1 and last["day_error"] is None and last["kinds"]["day"]["errors"] == 1
    assert last["kinds"]["day"]["why"] == "ORB: backtest failed, KeyError: 'XLK'"
    assert "Day trades lost on the way: 1 couldn't be backtested. First reason: ORB: backtest failed" in watchdog.digest(store, new, last)
    # ORB was not saved as tried, so the same recipe is tested once the engine can run it
    monkeypatch.setattr(intraday, "evaluate", real)
    errors = []
    again = loop.score(store, days, [("ORB", "h", intraday.to_dict(intraday.DayIdea.model_validate(ORB)))], {}, kind="day",
                       errors=errors)
    assert [t["name"] for t in again] == ["ORB"] and errors == []


def test_a_recipe_that_breaks_a_rule_check_is_left_out_and_nothing_tested_is_a_failure(days, monkeypatch):
    real = loop.gates

    def gates(t, data, lab, yearly):
        if t["name"] == "ORB":
            raise ZeroDivisionError("float division by zero")
        return real(t, data, lab, yearly)

    monkeypatch.setattr(loop, "gates", gates)
    store, errors = MemoryStore(verbose=False), []
    recipes = [(x["name"], "h", intraday.to_dict(intraday.DayIdea.model_validate(x))) for x in (FADE, ORB)]
    new = loop.score(store, days, recipes, {}, kind="day", errors=errors)
    assert [t["name"] for t in new] == ["Gap fade"] and errors == ["ORB: rules failed, ZeroDivisionError: float division by zero"]

    monkeypatch.setattr(intraday, "evaluate", lambda *a, **k: 1 / 0)  # the engine itself is broken: every recipe fails
    three = [(f"R{i}", "h", {**recipes[1][2], "name": f"R{i}", "target_value": 2 + i}) for i in range(3)]
    with pytest.raises(RuntimeError, match="none of the 3 day recipes could be tested"):
        loop.score(MemoryStore(verbose=False), days, three, {}, kind="day")
    store, new = collected([answer("day-focus-0", [{**ORB, "name": f"R{i}", "target_value": 2 + i} for i in range(3)])],
                           days=days, monkeypatch=monkeypatch)
    assert "none of the 3 day recipes could be tested (R0: backtest failed" in store.get_state(factory.STATE)["last"]["day_error"]
    assert "no_day_trades" in watchdog.problems(store)
