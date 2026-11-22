"""Ways the system used to lose work without saying so (review of 2026-11-23)."""
import threading
import time
from datetime import datetime, timezone

from fakes import FakeBroker

from mackie import migrate, paper, worker
from mackie.agent import trader
from mackie.config import Settings
from mackie.research import backfill, factory
from mackie.store import MemoryStore, _clean


def test_not_a_number_is_saved_as_blank_wherever_it_hides():
    import json

    row = _clean({"name": "no trades", "validation": {"sharpe": 0.0, "corr_spy": float("nan"), "years": [float("inf"), 1.5]},
                  "ts": datetime(2026, 11, 23, tzinfo=timezone.utc)})
    assert row["validation"] == {"sharpe": 0.0, "corr_spy": None, "years": [None, 1.5]}
    json.dumps(row, allow_nan=False)  # what the Supabase client does; it used to raise and sink the whole batch


def test_a_day_trade_with_no_trades_scores_without_breaking_the_save():
    import json

    import numpy as np
    import pandas as pd

    from mackie.research import engine

    days = pd.bdate_range("2022-01-03", periods=300)
    flat = pd.Series(0.0, index=days)
    spy = pd.Series(np.random.default_rng(0).normal(0, 0.01, 300), index=days)
    stats = engine.stats(flat, spy)
    assert stats["corr_spy"] != stats["corr_spy"]  # NaN: nothing to correlate
    json.dumps(_clean({"validation": stats}), allow_nan=False)


def test_winners_a_cut_short_collect_left_behind_reach_the_paper_desk(monkeypatch):
    monkeypatch.setattr(factory, "notify", lambda *a, **k: None)
    store = MemoryStore(verbose=False)
    recipe = {"universe": ["SPY"], "signals": [{"type": "trend", "params": {"days": 100}, "weight": 1.0}]}
    for name, status in (("Orphan", "promoted"), ("Loser", "tested"), ("Already there", "promoted")):
        store.insert("research_trials", {"name": name, "recipe": recipe, "status": status,
                                         "validation": {"sharpe": 1.0}, "holdout": {"sharpe": 1.0}})
    paper.add(store, store.rows("research_trials")[2])
    s = Settings()
    assert factory.adopt_orphans(store, s) == []  # the one-off re-test of old winners hasn't run: left to it
    store.set_state(backfill.DONE, {"swing": "2026-11-23", "day": "2026-11-23"})
    assert [t["name"] for t in factory.adopt_orphans(store, s)] == ["Orphan"]
    assert sorted(x["name"] for x in paper.strategies(store)) == ["Already there", "Orphan"]
    assert factory.adopt_orphans(store, s) == []  # once


def test_research_waits_for_the_market_to_close(monkeypatch):
    calls = []
    monkeypatch.setattr(factory, "collect", lambda *a, **k: calls.append("collect"))
    monkeypatch.setattr(worker, "nightly", lambda *a, **k: calls.append("nightly"))
    s = Settings(anthropic_key="a", trader_mode="overseer")  # no desk run, so only research is in play
    store, t = MemoryStore(verbose=False), datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)
    worker.step(s, FakeBroker(is_open=True), store, {}, clock=t)
    assert calls == []  # a batch takes minutes to backtest: the trading loop must not wait on it
    worker.step(s, FakeBroker(is_open=False), store, {}, clock=t)
    assert calls == ["collect", "nightly"]


def test_only_one_desk_run_at_a_time():
    order = []

    @trader.one_at_a_time
    def run(name):
        order.append(f"{name} in")
        time.sleep(0.05)
        order.append(f"{name} out")

    threads = [threading.Thread(target=run, args=(n,)) for n in ("worker", "telegram")]
    [x.start() for x in threads]
    [x.join() for x in threads]
    assert order[0][:-3] == order[1][:-4] and order[2][:-3] == order[3][:-4]  # never interleaved
    assert all(getattr(f, "__wrapped__", None) for f in (trader.ClaudeTrader.run, trader.ClaudeTrader.decide,
                                                         trader.ClaudeTrader.close, trader.run_due,
                                                         trader.close_day_trades))


def test_the_database_is_brought_up_to_date_when_the_worker_starts(tmp_path):
    ran = []

    class Db:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql):
            ran.append(sql)

    schema = tmp_path / "schema.sql"
    schema.write_text("alter table research_trials add column if not exists checks jsonb;")
    store = MemoryStore(verbose=False)
    store.set_state("schema", {"missing": ["research_trials.checks"]})
    assert migrate.apply(store, url=None, connect=lambda u: Db(), path=schema) == "off"  # no SUPABASE_DB_URL
    assert migrate.apply(store, url="postgres://x", connect=lambda u: Db(), path=schema) == "applied"
    assert "add column if not exists checks" in ran[0] and "reload schema" in ran[1]
    assert store.get_state("schema")["missing"] == []  # the watchdog's reminder clears
    assert migrate.apply(store, url="postgres://x", connect=lambda u: Db(), path=schema) == "current" and len(ran) == 2
    schema.write_text("alter table research_trials add column if not exists extra jsonb;")
    assert migrate.apply(store, url="postgres://x", connect=lambda u: Db(), path=schema) == "applied"  # the file changed

    def broken(url):
        raise OSError("could not connect")

    schema.write_text("-- changed again")
    assert migrate.apply(store, url="postgres://x", connect=broken, path=schema) == "failed"  # the worker carries on
    assert "could not connect" in store.get_state(migrate.STATE)["error"]
