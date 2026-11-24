"""Research summaries and silent-breakage alarms reach marco without him asking."""
from datetime import timedelta

from mackie import watchdog
from mackie.store import MemoryStore, now


def alerts(monkeypatch):
    sent = []
    monkeypatch.setattr("mackie.notify.notify", lambda title, msg, **kw: sent.append(kw.get("detail") or msg))
    return sent


def test_digest_says_what_was_tested_and_where_it_stopped():
    store = MemoryStore(verbose=False)
    new = [{"name": "A", "recipe": {}, "status": "tested", "failed_at": "validation"},
           {"name": "B", "recipe": {}, "status": "tested", "failed_at": "validation", "parent_id": 1},
           {"name": "C", "recipe": {"engine": "day"}, "status": "tested", "failed_at": "prop"},
           {"name": "Winner", "recipe": {}, "status": "promoted", "failed_at": None}]
    text = watchdog.digest(store, new, {"cost": 1.234, "failed_requests": 1})
    assert "Tested 4 strategies (3 swing, 1 day trades; 1 were improved" in text
    assert "Steady profit in the test years: 2" in text and "Fit prop-firm limits: 1" in text
    assert text.index("Steady profit") < text.index("prop-firm")  # in the order the rules run
    assert "Passed every test: 1: Winner" in text and "$1.23" in text and "1 of Claude's requests" in text


def test_alarms_fire_once_remind_daily_and_say_when_fixed(monkeypatch):
    store, sent, t = MemoryStore(verbose=False), alerts(monkeypatch), now()
    store.set_state("worker", {"heartbeat": t.isoformat(), "commit": "old1234567"})
    store.set_state("research_factory", {"batch_id": "b1", "submitted": (t - timedelta(hours=40)).isoformat(),
                                         "collect_error": "APIError: no 'checks' column",
                                         "last": {"ts": (t - timedelta(days=3)).isoformat()}})
    main = {"sha": "new7654321", "time": (t - timedelta(hours=2)).isoformat()}
    out = watchdog.check(store, t, main)
    assert sorted(out["sent"]) == ["old_code", "research_stale"]
    assert any("3 days" in s and "no 'checks' column" in s for s in sent) and any("old code (old1234)" in s for s in sent)
    store.set_state("worker", {"heartbeat": (t + timedelta(hours=1)).isoformat(), "commit": "old1234567"})
    assert watchdog.check(store, t + timedelta(hours=1), main)["sent"] == []  # no repeat within a day
    assert watchdog.check(store, t + timedelta(hours=1))["fixed"] == []  # the worker can't judge old code
    store.set_state("worker", {"heartbeat": (t + timedelta(hours=25)).isoformat(), "commit": "new7654321"})
    store.set_state("research_factory", {"last": {"ts": (t + timedelta(hours=25)).isoformat()}})
    out = watchdog.check(store, t + timedelta(hours=25), main)
    assert sorted(out["fixed"]) == ["old_code", "research_stale"] and out["sent"] == []


def test_a_dead_worker_and_missing_columns_are_reported(monkeypatch):
    store, sent, t = MemoryStore(verbose=False), alerts(monkeypatch), now()
    store.set_state("worker", {"heartbeat": (t - timedelta(hours=3)).isoformat()})
    store.set_state("schema", {"missing": ["research_trials.checks"]})
    assert sorted(watchdog.check(store, t)["sent"]) == ["schema", "worker_down"]
    assert any("3 hours" in s for s in sent) and any("sql/schema.sql" in s for s in sent)
