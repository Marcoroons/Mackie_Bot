"""Always-on runner for Railway (or any server that keeps a process alive).

    python -m mackie worker

- While the market is open: runs the bots every TICK_SECONDS (default 60).
- While it's closed: records an account snapshot every 30 minutes.
- Claude, when it's the trader (TRADER_MODE, or Settings > Who trades): a plan at the first check of the day, a
  check every AGENT_EVERY_MINUTES while the market is open, and a review after the close (mackie/agent/trader.py).
- The crypto desk (its own account, when ALPACA_CRYPTO_API_KEY is set): stops and targets checked every loop, a
  plan each UTC day, a check every CRYPTO_EVERY_MINUTES and a review of the day before (mackie/agent/crypto_desk.py).
- Once a night (after RESEARCH_HOUR_UTC, default 6, after the US close): scores the paper desk (mackie/paper.py), tunes the near-misses (mackie/research/optimise.py), sends the research factory's batch of RESEARCH_PER_DAY
  strategies and precomputes the dashboards. When the batch is done (usually within the hour) the worker
  backtests every strategy in it (mackie/research/factory.py).
- Once a day (after REPORT_HOUR_UTC, default 12): the daily report on Telegram and the Claude page (mackie/report.py).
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


def _closes():
    from . import history
    from .research import engine

    return history.yahoo_closes(engine.UNIVERSE)


_MINUTE_DATA = {}


def _minute_days(settings):
    """A loader of 5-minute days by market since 2016 (Alpaca), kept in memory for 12 hours between calls."""
    from .daytrade.data import MarketData
    from .daytrade.spec import DATA_START

    if "data" not in _MINUTE_DATA:
        _MINUTE_DATA["data"] = MarketData(settings.alpaca_key, settings.alpaca_secret)
    return lambda markets: _MINUTE_DATA["data"](markets, DATA_START)


def nightly(settings, store):
    try:
        close = _closes()
    except Exception:
        close = None
        print(f"price history failed\n{traceback.format_exc(limit=3)}")
    from .paper import day_markets, update

    days = None
    markets = day_markets(store)
    if len(markets) > 1:  # SPY alone means no day strategies on paper
        try:
            days = _minute_days(settings)(markets)
        except Exception:
            print(f"minute bars failed\n{traceback.format_exc(limit=3)}")
    if close is not None:
        try:  # how stressed the market is, for the stocks desk's cap and the website
            from .market import update as market_update

            market_update(store, close)
        except Exception:
            print(f"market gauge failed\n{traceback.format_exc(limit=3)}")
    try:  # yesterday's prices for every strategy on the paper desk, run exactly as coded
        update(store, settings, close, days=days)
    except Exception:
        print(f"paper desk failed\n{traceback.format_exc(limit=3)}")
    if close is not None:
        try:  # once: re-score every swing trial with Sharpe measured above cash (mackie/research/recheck.py)
            from .research.recheck import run as recheck

            recheck(store, close)
        except Exception:
            print(f"sharpe recheck failed\n{traceback.format_exc(limit=3)}")
        try:  # tune near-misses (free, code only) so tonight's batch sees how the tuned versions did
            from .research.factory import paper_winners
            from .research.optimise import tune

            paper_winners(store, settings.with_overrides(store), tune(store, close))
        except Exception:
            print(f"research tuning failed\n{traceback.format_exc(limit=3)}")
        try:  # well-known strategies through the same rules, to see if the bar is too high or too low
            from .research.checks import calibrate

            calibrate(store, close)
        except Exception:
            print(f"rule calibration failed\n{traceback.format_exc(limit=3)}")
    if settings.anthropic_key:
        try:
            from .research.factory import submit

            submit(store, settings)
        except Exception:
            print(f"research batch failed\n{traceback.format_exc(limit=3)}")
    from .precompute import run

    run(settings, store)


def step(settings, broker, store, scorer, state, clock=None, crypto=None):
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
    live = settings.with_overrides(store)
    if live.claude_share > 0:
        try:
            from .agent.trader import run_due

            result = run_due(live, broker, store)
            if result.get("kind") or result.get("closed"):
                print(f"{t:%H:%M:%S} claude: {result.get('kind')} {result.get('status', '')} "
                      f"closed={result.get('closed')} {str(result.get('summary', ''))[:200]}")
                ran.append(f"claude:{result.get('kind')}")
        except Exception:
            print(f"claude run failed\n{traceback.format_exc(limit=5)}")
    if crypto is not None and live.crypto_on:
        try:
            from .agent.crypto_desk import run_due as crypto_due

            result = crypto_due(live, crypto, store)
            if result.get("kind") or result.get("closed"):
                print(f"{t:%H:%M:%S} crypto: {result.get('kind')} {result.get('status', '')} "
                      f"closed={result.get('closed')} {str(result.get('summary', ''))[:200]}")
                ran.append(f"crypto:{result.get('kind')}")
        except Exception:
            print(f"crypto desk failed\n{traceback.format_exc(limit=5)}")
    if settings.anthropic_key:
        try:
            from .research.factory import collect

            if collect(store, live, _closes, load_days=_minute_days(live)) is not None:
                ran.append("research")
        except Exception:
            print(f"research collect failed\n{traceback.format_exc(limit=3)}")
    try:
        from .report import send_due

        if send_due(store, live, crypto, int(os.environ.get("REPORT_HOUR_UTC", "12")), t):
            ran.append("report")
    except Exception:
        print(f"daily report failed\n{traceback.format_exc(limit=3)}")
    hour = int(os.environ.get("RESEARCH_HOUR_UTC", "6"))
    today = t.date().isoformat()
    if t.hour >= hour and state.get("last_nightly") != today:
        state["last_nightly"] = today
        store.set_state("worker", {"heartbeat": t.isoformat(), "started": state["started"], "last_nightly": today})
        nightly(live, store)
        ran.append("nightly")
    return ran


def agreed_limits(store):
    """Once: marco's limits from 2026-11-18 (each trade risks at most 1%, everything stops after a 7% drop) replace
    looser values saved earlier on the Settings page. They can be changed there again afterwards."""
    saved = store.get_state("settings") or {}
    if saved.get("limits_agreed") and saved.get("research_300"):
        return []
    changes = []
    for key, cap, label in (("max_drawdown", 0.07, "Biggest allowed drop"), ("risk_per_trade", 0.01, "Risk per trade")):
        if not saved.get("limits_agreed") and saved.get(key) is not None and float(saved[key]) > cap:
            changes.append(f"{label}: {float(saved[key]):.0%} to {cap:.0%} (limits agreed with marco)")
            saved[key] = cap
    saved["limits_agreed"] = now().date().isoformat()
    if not saved.get("research_300") and saved.get("research_per_day") is not None and int(saved["research_per_day"]) < 300:
        changes.append(f"Strategies tested per day: {int(saved['research_per_day'])} to 300 (asked by marco)")
        saved["research_per_day"] = 300
    saved["research_300"] = True
    if changes:
        saved["history"] = (saved.get("history") or [])[-49:] + [{"ts": now().isoformat(), "changes": changes}]
    store.set_state("settings", saved)
    return changes


def run(settings, broker, store, scorer):
    every = int(os.environ.get("TICK_SECONDS", "60"))
    state = {}
    crypto = None
    from .crypto import make_crypto

    agreed_limits(store)

    crypto = make_crypto(settings, store)
    print(f"worker started: ticking every {every}s while the market is open"
          + ("" if settings.trading_enabled else " (TRADING_ENABLED=false: no new buys)"))
    while True:
        try:
            step(settings, broker, store, scorer, state, crypto=crypto)
        except Exception:
            print(f"worker step failed\n{traceback.format_exc(limit=5)}")
        time.sleep(every)
