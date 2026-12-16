from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
from fakes import FakeBroker

from mackie import scoreboard, worker
from mackie.config import Settings
from mackie.store import MemoryStore


def test_step_snapshots_the_account_and_runs_nightly_once(monkeypatch):
    calls = []
    monkeypatch.setattr(worker, "nightly", lambda *a, **k: calls.append("nightly"))
    s, store, state = Settings(), MemoryStore(verbose=False), {}
    t = datetime(2026, 10, 20, 14, 0, tzinfo=timezone.utc)
    broker = FakeBroker(is_open=True)
    broker._fill("NVDA", 10)
    assert worker.step(s, broker, store, state, clock=t) == ["snapshot", "report"]  # nightly waits for the close
    assert worker.step(s, broker, store, state, clock=t + timedelta(minutes=1)) == ["snapshot"]  # every loop while open
    snap = store.tables["equity_snapshots"][-1]
    assert snap["equity"] == 100_000 and snap["spy_price"] == 100.0
    assert store.tables["position_snapshots"][-1]["symbol"] == "NVDA"
    closed = FakeBroker(is_open=False)
    assert worker.step(s, closed, store, state, clock=t + timedelta(hours=8)) == ["snapshot", "nightly"]
    assert worker.step(s, closed, store, state, clock=t + timedelta(hours=8, minutes=10)) == []  # every 30 min closed
    # A restart the same day doesn't rerun the nightly job; the next day does
    assert worker.step(s, closed, store, {}, clock=t + timedelta(hours=9)) == ["snapshot"]
    assert "nightly" in worker.step(s, closed, store, {}, clock=t + timedelta(hours=17))
    assert calls == ["nightly", "nightly"]


def test_a_nightly_cut_short_runs_again_but_not_forever(monkeypatch):
    calls = []

    def nightly(*a, **k):
        calls.append(1)
        raise RuntimeError("redeployed halfway")

    monkeypatch.setattr(worker, "nightly", nightly)
    s, store, closed = Settings(), MemoryStore(verbose=False), FakeBroker(is_open=False)
    t = datetime(2026, 10, 20, 7, 0, tzinfo=timezone.utc)
    for i in range(5):  # each pass is a fresh process, as after a redeploy
        try:
            worker.step(s, closed, store, {}, clock=t + timedelta(minutes=30 * i))
            worker.step(s, closed, store, {}, clock=t + timedelta(minutes=30 * i + 1))  # too soon: no retry yet
        except RuntimeError:
            pass
    assert len(calls) == worker.NIGHTLY_TRIES and store.get_state("worker")["last_nightly"] is None
    monkeypatch.setattr(worker, "nightly", lambda *a, **k: calls.append(2))
    assert "nightly" in worker.step(s, closed, store, {}, clock=t + timedelta(days=1))  # the next day starts clean
    assert store.get_state("worker")["last_nightly"] == "2026-10-21"


def test_worker_alive_uses_a_fresh_heartbeat():
    store = MemoryStore(verbose=False)
    assert not worker.worker_alive(store)
    store.set_state("worker", {"heartbeat": datetime.now(timezone.utc).isoformat()})
    assert worker.worker_alive(store)
    store.set_state("worker", {"heartbeat": (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()})
    assert not worker.worker_alive(store)


def test_swing_strategies_need_two_months_and_a_saved_six_is_lowered_once():
    assert Settings().graduate_months_swing == 2 and Settings().graduate_months_day == 3
    store = MemoryStore(verbose=False)
    store.set_state("settings", {"graduate_months_swing": 6, "graduate_months_day": 3})
    assert worker.swing_months(store) == ["Months on paper: swing strategies: 6 to 2 (asked by marco)"]
    saved = store.get_state("settings")
    assert saved["graduate_months_swing"] == 2 and saved["graduate_months_day"] == 3
    assert saved["history"][-1]["changes"] == ["Months on paper: swing strategies: 6 to 2 (asked by marco)"]
    assert Settings().with_overrides(store).graduate_months_swing == 2
    store.set_state("settings", {**saved, "graduate_months_swing": 5})  # marco raises it again on the Settings page
    assert worker.swing_months(store) == [] and store.get_state("settings")["graduate_months_swing"] == 5
    fresh = MemoryStore(verbose=False)
    assert worker.swing_months(fresh) == [] and fresh.get_state("settings")["swing_months_2"]


def spy(*prices):
    return pd.DataFrame({"SPY": list(prices)}, index=pd.bdate_range("2026-11-02", periods=len(prices)))


def test_scoreboard_starts_once_tracks_spy_and_sends_one_verdict(monkeypatch):
    sent = []
    monkeypatch.setattr("mackie.notify.notify", lambda title, msg, **kw: sent.append((title, kw.get("detail"))))
    store, broker = MemoryStore(verbose=False), FakeBroker(equity=100_000)
    assert scoreboard.line(store) is None
    sb = scoreboard.update(store, broker, spy(500.0), today=date(2026, 11, 21))
    assert sb["start"] == "2026-11-21" and sb["end"] == "2027-02-21" and sb["start_equity"] == 100_000
    assert sb["start_spy"] == 500.0 and sb["days_left"] == 92

    broker.acct["equity"] = 103_000
    scoreboard.update(store, broker, spy(500.0, 505.0), today=date(2026, 12, 1))
    assert scoreboard.line(store) == "Claude desk test: +3.0% vs SPY +1.0% since 2026-11-21, 82 days left (ends 2027-02-21)"
    assert store.get_state(scoreboard.STATE)["start"] == "2026-11-21"  # the start is kept
    kept = scoreboard.update(store, None, None, today=date(2026, 12, 2))  # nothing readable: the last numbers stay
    assert round(kept["growth"], 4) == 0.03 and kept["days_left"] == 81
    assert not sent

    broker.acct["equity"] = 99_000
    sb = scoreboard.update(store, broker, spy(510.0), today=date(2027, 2, 21))
    assert sb["beat_spy"] is False and sb["days_left"] == 0 and len(sent) == 1
    assert "switch it to overseer only (no trades): Settings > Who trades" in sent[0][1]
    scoreboard.update(store, broker, spy(600.0), today=date(2027, 2, 22))
    assert len(sent) == 1 and store.get_state(scoreboard.STATE)["spy"] == 510.0  # one message, numbers frozen
    assert "behind SPY: switch to overseer only" in scoreboard.line(store)
    assert Settings().with_overrides(store).trader_mode == "claude"  # never switched by the code


def test_scoreboard_falls_back_to_the_latest_snapshot_and_recommends_keeping_a_winner(monkeypatch):
    sent = []
    monkeypatch.setattr("mackie.notify.notify", lambda title, msg, **kw: sent.append(kw.get("detail")))
    store = MemoryStore(verbose=False)
    assert scoreboard.update(store, None, spy(500.0), today=date(2026, 11, 21)) is None  # nothing to start from
    store.insert("equity_snapshots", {"ts": datetime.now(timezone.utc), "equity": 100_000})
    scoreboard.update(store, None, spy(500.0), today=date(2026, 11, 21))
    store.insert("equity_snapshots", {"ts": datetime.now(timezone.utc) + timedelta(seconds=1), "equity": 110_000})
    scoreboard.update(store, None, spy(505.0), today=date(2027, 2, 21))
    assert len(sent) == 1 and "beat SPY, so my recommendation is to keep it trading" in sent[0]


def test_nightly_updates_the_scoreboard(monkeypatch):
    store, broker = MemoryStore(verbose=False), FakeBroker(equity=100_000)
    monkeypatch.setattr(worker, "_closes", lambda: spy(500.0))
    monkeypatch.setattr("mackie.paper.update", lambda *a, **k: None)
    for name in ("mackie.market.update", "mackie.research.recheck.run", "mackie.research.optimise.tune",
                 "mackie.research.checks.calibrate"):
        monkeypatch.setattr(name, lambda *a, **k: [])
    worker.nightly(Settings(anthropic_key=None), store, broker)
    assert store.get_state(scoreboard.STATE)["start_equity"] == 100_000


def test_ideas_wait_for_the_next_batch_and_are_marked_sent():
    from mackie.research import factory, ideas

    store = MemoryStore(verbose=False)
    assert ideas.add(store, "   ") is None
    first = ideas.add(store, "Buy gold miners when gold is above its 200-day average")
    ideas.add(store, "Fade the opening gap on QQQ when there's no news")
    assert first["status"] == "waiting" and len(ideas.waiting(store)) == 2

    created = []
    batches = SimpleNamespace(create=lambda requests: created.append(requests) or SimpleNamespace(id="batch_9"))
    client = SimpleNamespace(messages=SimpleNamespace(batches=batches))
    s = Settings(anthropic_key="a", research_per_day=100)
    factory.submit(store, s, client)
    reqs = {r["custom_id"]: r["params"]["messages"][0]["content"] for r in created[0]}
    assert len(created[0]) == 10 and "Buy gold miners" in reqs["idea-0"] and "Fade the opening gap" in reqs["day-idea-0"]
    assert ideas.waiting(store) == []
    assert {i["status"] for i in ideas.items(store)} == {"sent"} and ideas.items(store)[0]["batch_id"] == "batch_9"

    store.set_state(factory.STATE, {})  # the batch came back: the next one has no ideas to send
    factory.submit(store, s, client)
    assert not any(r["custom_id"].endswith("idea-0") for r in created[1])


def test_telegram_takes_ideas_and_shows_the_scoreboard_not_crypto(monkeypatch):
    from mackie import telegram

    calls = []
    monkeypatch.setattr(telegram, "call", lambda method, token=None, **p: calls.append(p.get("text")) or {"ok": True})
    store = MemoryStore(verbose=False)
    store.set_state("telegram", {"chat_id": 5})
    store.set_state(scoreboard.STATE, {"start": "2026-11-21", "end": "2027-02-21", "growth": -0.01, "spy_growth": 0.02,
                                       "days_left": 30})
    bot = telegram.Bot(Settings(anthropic_key="a", crypto_enabled=True), FakeBroker(), store, "secret", token="t")
    assert "/idea <text>" in telegram.HELP
    bot.handle({"message": {"chat": {"id": 5}, "text": "/idea Buy XLE when oil breaks out"}})
    assert calls[-1].startswith("Saved idea 1") and store.get_state("research_ideas")["items"][0]["text"] == "Buy XLE when oil breaks out"
    bot.handle({"message": {"chat": {"id": 5}, "text": "/idea"}})
    assert calls[-1].startswith("Write the idea after the command")
    bot.handle({"message": {"chat": {"id": 5}, "text": "/status"}})
    assert "Claude desk test: -1.0% vs SPY +2.0% since 2026-11-21, 30 days left" in calls[-1]
    assert "rypto" not in calls[-1]


def test_research_pauses_once_and_sends_no_batch_while_off(monkeypatch):
    from mackie import watchdog

    store, broker, sent = MemoryStore(verbose=False), FakeBroker(equity=100_000), []
    store.set_state("settings", {"research_per_day": 100})
    assert worker.research_paused(store) == ["Nightly research: on to off (asked by marco)"]
    assert Settings().with_overrides(store).research_enabled is False and worker.research_paused(store) == []
    monkeypatch.setattr(worker, "_closes", lambda: spy(500.0))
    monkeypatch.setattr("mackie.paper.update", lambda *a, **k: None)
    for name in ("mackie.market.update", "mackie.research.recheck.run", "mackie.research.optimise.tune",
                 "mackie.research.checks.calibrate"):
        monkeypatch.setattr(name, lambda *a, **k: [])
    monkeypatch.setattr("mackie.research.factory.submit", lambda *a, **k: sent.append(1))
    worker.nightly(Settings(anthropic_key="a"), store, broker)
    assert sent == []  # off: nothing goes to Claude
    old = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
    store.set_state("research_factory", {"last": {"ts": old}})
    assert "research_stale" not in watchdog.problems(store)  # switched off on purpose: no alarm
    store.set_state("settings", {**store.get_state("settings"), "research_enabled": True})  # marco turns it back on
    assert worker.research_paused(store) == [] and "research_stale" in watchdog.problems(store)
    worker.nightly(Settings(anthropic_key="a"), store, broker)
    assert sent == [1]
