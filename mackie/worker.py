"""Always-on runner for Railway (or any server that keeps a process alive).

    python -m mackie worker

- While the market is open: runs the bots every TICK_SECONDS (default 60).
- While it's closed: records an account snapshot every 30 minutes.
- Once a night (after RESEARCH_HOUR_UTC, default 6): one Claude research round, then precomputes the dashboards.
- Every loop writes a heartbeat, so GitHub's scheduled runs stand down while the worker is alive.
"""
import os
import time
import traceback
from datetime import datetime, timedelta, timezone

from .bots import tick
from .store import now

HEARTBEAT_FRESH = timedelta(minutes=5)


def worker_alive(store):
    """True if a worker wrote a heartbeat in the last few minutes (used by GitHub Actions to skip its run)."""
    beat = store.get_state("worker").get("heartbeat")
    return bool(beat) and now() - datetime.fromisoformat(beat) < HEARTBEAT_FRESH


def nightly(settings, store):
    if settings.anthropic_key:
        try:
            from . import history
            from .research import engine
            from .research.loop import run_round
            from .research.researcher import Researcher

            run_round(store, Researcher(settings), history.yahoo_closes(engine.UNIVERSE))
        except Exception:
            print(f"research round failed\n{traceback.format_exc(limit=3)}")
    from .precompute import run

    run(settings, store)


def step(settings, broker, store, scorer, state, clock=None):
    """One pass of the loop. `state` carries what's been done between passes. Returns what ran."""
    ran = []
    t = clock or datetime.now(timezone.utc)
    if "last_nightly" not in state:  # survives restarts, so a redeploy doesn't rerun tonight's research
        state["last_nightly"] = store.get_state("worker").get("last_nightly")
    state.setdefault("started", t.isoformat())
    store.set_state("worker", {"heartbeat": t.isoformat(), "started": state["started"], "last_nightly": state["last_nightly"]})
    if broker.clock()["is_open"]:
        print(f"{t:%H:%M:%S} tick: {tick(settings, broker, store, scorer)}")
        ran.append("tick")
    elif state.get("last_snapshot") is None or t - state["last_snapshot"] >= timedelta(minutes=30):
        tick(settings, broker, store, scorer)  # market closed: records a snapshot only
        state["last_snapshot"] = t
        ran.append("snapshot")
    hour = int(os.environ.get("RESEARCH_HOUR_UTC", "6"))
    today = t.date().isoformat()
    if t.hour >= hour and state.get("last_nightly") != today:
        state["last_nightly"] = today
        store.set_state("worker", {"heartbeat": t.isoformat(), "started": state["started"], "last_nightly": today})
        nightly(settings, store)
        ran.append("nightly")
    return ran


def run(settings, broker, store, scorer):
    every = int(os.environ.get("TICK_SECONDS", "60"))
    state = {}
    print(f"worker started: ticking every {every}s while the market is open"
          + ("" if settings.trading_enabled else " (TRADING_ENABLED=false: no new buys)"))
    while True:
        try:
            step(settings, broker, store, scorer, state)
        except Exception:
            print(f"worker step failed\n{traceback.format_exc(limit=5)}")
        time.sleep(every)
