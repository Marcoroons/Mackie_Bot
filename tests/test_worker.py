from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
from fakes import FakeBroker

from mackie import precompute, worker
from mackie import backtest as bt
from mackie.config import Settings
from mackie.store import MemoryStore


def test_step_ticks_when_open_snapshots_when_closed_and_runs_nightly_once(monkeypatch):
    calls = []
    monkeypatch.setattr(worker, "tick", lambda *a, **k: calls.append("tick") or "ok")
    monkeypatch.setattr(worker, "nightly", lambda *a, **k: calls.append("nightly"))
    s, store, state = Settings(), MemoryStore(verbose=False), {}
    t = datetime(2026, 10, 20, 14, 0, tzinfo=timezone.utc)
    assert worker.step(s, FakeBroker(is_open=True), store, None, state, clock=t) == ["tick", "report", "nightly"]
    assert worker.step(s, FakeBroker(is_open=True), store, None, state, clock=t + timedelta(minutes=1)) == ["tick"]
    closed = FakeBroker(is_open=False)
    assert worker.step(s, closed, store, None, state, clock=t + timedelta(hours=8)) == ["snapshot"]
    assert worker.step(s, closed, store, None, state, clock=t + timedelta(hours=8, minutes=10)) == []
    # A restart the same day doesn't rerun the nightly job; the next day does
    assert worker.step(s, closed, store, None, {}, clock=t + timedelta(hours=9)) == ["snapshot"]
    assert "nightly" in worker.step(s, closed, store, None, {}, clock=t + timedelta(hours=17))


def test_worker_alive_uses_a_fresh_heartbeat():
    store = MemoryStore(verbose=False)
    assert not worker.worker_alive(store)
    store.set_state("worker", {"heartbeat": datetime.now(timezone.utc).isoformat()})
    assert worker.worker_alive(store)
    store.set_state("worker", {"heartbeat": (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()})
    assert not worker.worker_alive(store)


def test_backtest_lab_payload_is_plain_json():
    import json

    idx = pd.bdate_range("2004-01-01", "2020-12-31")
    rng = np.random.default_rng(0)
    close = pd.DataFrame({t: 100 * np.exp(np.cumsum(rng.normal(0.0003, 0.01, len(idx)))) for t in bt.TICKERS}, index=idx)
    out = precompute._clean(precompute.backtest_lab(close))
    json.dumps(out, allow_nan=False)
    assert len(out["strategies"]) == len(bt.STRATEGIES)
    first = out["strategies"][0]
    assert first["name"] == "Buy & hold SPY" and first["curve"][0][1] > 0 and "Sharpe" in first["all"]
