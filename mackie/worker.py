"""Always-on runner for Railway (or any server that keeps a process alive).

    python -m mackie worker

- Account snapshots (equity, SPY and positions, for the home page and the daily report): every TICK_SECONDS
  (default 60) while the market is open, every 30 minutes while it's closed.
- Claude, when it's the trader (TRADER_MODE, or Settings > Who trades): a plan at the first check of the day, a
  check every AGENT_EVERY_MINUTES while the market is open, and a review after the close (mackie/agent/trader.py).
- Once a night (after RESEARCH_HOUR_UTC, default 6, after the US close): scores the paper desk (mackie/paper.py),
  tunes the near-misses (mackie/research/optimise.py), updates the Claude desk scoreboard (mackie/scoreboard.py) and
  sends the research factory's batch of RESEARCH_PER_DAY strategies, with marco's waiting ideas
  (mackie/research/ideas.py). When the batch is done (usually within the hour) the worker backtests every strategy
  in it (mackie/research/factory.py).
- Once a day, at the first check after the open: approved swing strategies rebalance the strategy sleeve
  (mackie/executor.py), with each one's share from the nightly allocation (mackie/allocator.py).
- Health (mackie/health.py): a job that fails twice in a row sends one Telegram alert, and one when it recovers.
- Once a day (after REPORT_HOUR_UTC, default 12): the daily report on Telegram and the Claude page (mackie/report.py).
- Every loop writes a heartbeat, so GitHub's scheduled research run stands down while the worker is alive.

The crypto desk (mackie/agent/crypto_desk.py) is parked: the worker doesn't run it.
"""
import os
import time
import traceback
from datetime import datetime, timedelta, timezone

from .store import now

HEARTBEAT_FRESH = timedelta(minutes=5)


NIGHTLY_TRIES = 3  # a nightly cut short (redeploy, crash, no prices) is run again, at most this many times a day
NIGHTLY_RETRY = timedelta(minutes=20)  # and not sooner than this after the last try
COMMIT = os.environ.get("RAILWAY_GIT_COMMIT_SHA")  # the code this worker runs, so the watchdog can spot old code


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


def snapshot(broker, store):
    """Saves the account's equity (with SPY's price, for the home page's comparison) and its positions."""
    account, positions = broker.account(), broker.positions()
    spy = None
    try:
        spy = broker.latest_prices(["SPY"]).get("SPY")
    except Exception as e:  # the benchmark price is nice to have, never worth losing a snapshot over
        print(f"Could not fetch SPY price: {e}")
    ts = now()
    store.insert("equity_snapshots", {"ts": ts, **account, "spy_price": spy})
    claude = (store.get_state("claude") or {}).get("positions", {})
    from .executor import mark_from_positions, sleeve_symbols

    sleeve = sleeve_symbols(store)
    for symbol, p in positions.items():
        bot = "claude" if symbol in claude else "strategies" if symbol in sleeve else "other"
        store.insert("position_snapshots", {"ts": ts, "bot": bot, "symbol": symbol, **p})
    try:  # the strategy sleeve's value, kept current for the home page's split
        mark_from_positions(store, positions, ts)
    except Exception:
        print(f"strategy sleeve mark failed\n{traceback.format_exc(limit=3)}")


def _still_alive(store):
    """The nightly job can run for many minutes; this keeps the heartbeat fresh so the watchdog doesn't report a
    stopped worker in the middle of it."""
    try:
        store.set_state("worker", {**(store.get_state("worker") or {}), "heartbeat": now().isoformat()})
    except Exception:
        pass


def nightly(settings, store, broker=None):
    """Returns False when the price history didn't load (most stages were skipped), so the worker tries again."""
    from .health import record

    price_error = None
    try:
        close = _closes()
    except Exception:
        close = None
        price_error = traceback.format_exc(limit=3)
        print(f"price history failed\n{price_error}")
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
        try:  # which of three states the market is in (mackie/regime.py), read by the gate and the desks
            from .regime import update as reader_update

            reader_update(store, close)
        except Exception:
            print(f"market reader failed\n{traceback.format_exc(limit=3)}")
    try:  # yesterday's prices for every strategy on the paper desk, run exactly as coded
        update(store, settings, close, days=days)
        record(store, "paper", close is not None, f"price history failed: {price_error}" if close is None else None)
    except Exception:
        record(store, "paper", False, traceback.format_exc(limit=3))
        print(f"paper desk failed\n{traceback.format_exc(limit=3)}")
    try:  # the gate (mackie/agent/gate.py): Claude reads the market reader and says go or hold for each strategy
        from .agent.gate import nightly as gate_calls

        gate_calls(settings.with_overrides(store), store)
    except Exception:
        print(f"gate failed\n{traceback.format_exc(limit=3)}")
    _still_alive(store)
    try:  # the Fama-French factors, at most one download a day (shown on winners, used by the allocator)
        from .research.factors import refresh as load_factors

        load_factors(store)
    except Exception:
        print(f"factor data failed\n{traceback.format_exc(limit=3)}")
    if close is not None:
        try:  # each approved strategy's share of the strategy sleeve, for tomorrow's rebalance (mackie/allocator.py)
            from .allocator import update as allocate

            allocate(store, close)
        except Exception:
            print(f"allocation failed\n{traceback.format_exc(limit=3)}")
    if close is not None:
        try:  # once: re-score every swing trial with Sharpe measured above cash (mackie/research/recheck.py)
            from .research.recheck import run as recheck

            recheck(store, close)
        except Exception:
            print(f"sharpe recheck failed\n{traceback.format_exc(limit=3)}")
        try:  # once: near-winners that failed only the luck check run on paper as shadows (marco, 2026-12-01)
            from .research.checks import shadow_near_winners

            shadow_near_winners(store)
        except Exception:
            print(f"near-winner shadows failed\n{traceback.format_exc(limit=3)}")
        try:  # once: old winners that never reached the paper desk, re-tested on today's rules (research/backfill.py)
            from .research.backfill import run as backfill

            backfill(store, close, load_days=_minute_days(settings))
        except Exception:
            print(f"paper backfill failed\n{traceback.format_exc(limit=3)}")
        try:  # winners a cut-short collect saved but never put on paper
            from .research.factory import adopt_orphans

            adopt_orphans(store, settings.with_overrides(store))
        except Exception:
            print(f"adopting orphaned winners failed\n{traceback.format_exc(limit=3)}")
        _still_alive(store)
        try:  # tune near-misses (free, code only) so tonight's batch sees how the tuned versions did
            from .research.factory import paper_winners
            from .research.optimise import tune

            live = settings.with_overrides(store)
            paper_winners(store, live, tune(store, close, **({} if live.improve_near_misses else {"limit": 0})))
        except Exception:
            print(f"research tuning failed\n{traceback.format_exc(limit=3)}")
        try:  # well-known strategies through the same rules, to see if the bar is too high or too low
            from .research.checks import calibrate

            calibrate(store, close)
        except Exception:
            print(f"rule calibration failed\n{traceback.format_exc(limit=3)}")
    _still_alive(store)
    try:  # the Claude desk's 3-month test against SPY (mackie/scoreboard.py)
        from .scoreboard import update as scoreboard_update

        scoreboard_update(store, broker, close)
    except Exception:
        print(f"claude scoreboard failed\n{traceback.format_exc(limit=3)}")
    if settings.anthropic_key and settings.with_overrides(store).research_enabled:  # off on the Settings page: no spend
        try:
            from .research.factory import submit

            submit(store, settings)
            record(store, "research_submit", True)
        except Exception:
            record(store, "research_submit", False, traceback.format_exc(limit=3))
            print(f"research batch failed\n{traceback.format_exc(limit=3)}")
    return close is not None  # False: no price history, so most of the above was skipped and it's worth another try


def step(settings, broker, store, state, clock=None):
    """One pass of the loop. `state` carries what's been done between passes. Returns what ran."""
    ran = []
    t = clock or datetime.now(timezone.utc)
    if "last_nightly" not in state:  # survives restarts, so a redeploy doesn't rerun a nightly that finished
        saved = store.get_state("worker")
        state["last_nightly"], state["nightly_try"] = saved.get("last_nightly"), saved.get("nightly_try") or {}
    state.setdefault("started", t.isoformat())
    _beat(store, state, t)
    is_open = broker.clock()["is_open"]
    if is_open or state.get("last_snapshot") is None or t - state["last_snapshot"] >= timedelta(minutes=30):
        try:
            snapshot(broker, store)
            state["last_snapshot"] = t
            ran.append("snapshot")
        except Exception:
            print(f"account snapshot failed\n{traceback.format_exc(limit=3)}")
    live = settings.with_overrides(store)
    from .health import record

    if is_open:
        try:  # approved swing strategies: the day's rebalance at the first step after the open (mackie/executor.py)
            from .executor import run_due as execute

            result = execute(live, broker, store, _closes, t, is_open=True)
            if result is not None and not result.get("idle"):
                record(store, "executor", True)
                print(f"{t:%H:%M:%S} executor: {len(result.get('orders', []))} orders, "
                      f"skipped {len(result.get('skipped', []))}")
                ran.append("executor")
        except Exception:
            record(store, "executor", False, traceback.format_exc(limit=3))
            print(f"executor failed\n{traceback.format_exc(limit=5)}")
    if live.claude_share > 0:
        try:
            from .agent.trader import run_due

            result = run_due(live, broker, store)
            if result.get("kind") or result.get("closed"):
                print(f"{t:%H:%M:%S} claude: {result.get('kind')} {result.get('status', '')} "
                      f"closed={result.get('closed')} {str(result.get('summary', ''))[:200]}")
                ran.append(f"claude:{result.get('kind')}")
            if result.get("kind"):
                record(store, "claude", result.get("status") != "error", result.get("summary"))
        except Exception:
            record(store, "claude", False, traceback.format_exc(limit=5))
            print(f"claude run failed\n{traceback.format_exc(limit=5)}")
    if settings.anthropic_key and not is_open:  # backtesting a batch takes minutes: never while the market is open
        try:
            from .research.factors import refresh as load_factors
            from .research.factory import collect

            load_factors(store)  # in memory already unless the worker just restarted; never raises
            if collect(store, live, _closes, load_days=_minute_days(live)) is not None:
                ran.append("research")
            record(store, "research_collect", True)
        except Exception as e:
            record(store, "research_collect", False, traceback.format_exc(limit=3))
            try:  # kept on the batch, so /status and a dropped batch say why
                fs = store.get_state("research_factory") or {}
                if fs.get("batch_id"):
                    store.set_state("research_factory", {**fs, "collect_error": f"{type(e).__name__}: {e}"[:300]})
            except Exception:
                pass
            print(f"research collect failed\n{traceback.format_exc(limit=3)}")
    if state.get("last_watchdog") is None or t - state["last_watchdog"] >= timedelta(hours=1):
        state["last_watchdog"] = t
        try:  # silent breakage: research gone quiet, Supabase behind the code (mackie/watchdog.py)
            from .watchdog import check

            check(store, t)
        except Exception:
            print(f"watchdog failed\n{traceback.format_exc(limit=3)}")
    try:
        from .report import send_due

        if send_due(store, live, int(os.environ.get("REPORT_HOUR_UTC", "12")), t):
            ran.append("report")
    except Exception:
        print(f"daily report failed\n{traceback.format_exc(limit=3)}")
    hour = int(os.environ.get("RESEARCH_HOUR_UTC", "6"))
    today = t.date().isoformat()
    tried = state.get("nightly_try") or {}
    tries, last_try = int(tried.get(today, 0)), tried.get("at")
    waited = not last_try or tries == 0 or t - datetime.fromisoformat(last_try) >= NIGHTLY_RETRY
    if t.hour >= hour and state.get("last_nightly") != today and not is_open and tries < NIGHTLY_TRIES and waited:
        # Marked done only after it finishes with prices: a redeploy halfway through, or Yahoo being down, used to
        # skip that night's paper update, allocation and research batch. Every stage is safe to run twice;
        # NIGHTLY_TRIES and NIGHTLY_RETRY stop a crash loop.
        state["nightly_try"] = {today: tries + 1, "at": t.isoformat()}
        _beat(store, state, t)
        done = nightly(live, store, broker)
        if done is not False:
            state["last_nightly"] = today
        _beat(store, state, datetime.now(timezone.utc) if clock is None else t)
        ran.append("nightly")
    return ran


def _beat(store, state, t):
    store.set_state("worker", {"heartbeat": t.isoformat(), "started": state["started"], "commit": COMMIT,
                               "last_nightly": state.get("last_nightly"), "nightly_try": state.get("nightly_try") or {}})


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
    saved["research_300"] = True  # an earlier one-off raised this to 300; research_100 below replaced it
    if changes:
        saved["history"] = (saved.get("history") or [])[-49:] + [{"ts": now().isoformat(), "changes": changes}]
    store.set_state("settings", saved)
    return changes


def research_paused(store):
    """Once: nightly research off (marco, 2026-12-15: nothing was passing and it cost money every night; he will
    come back with ideas). It can be switched on again on the Settings page."""
    saved = store.get_state("settings") or {}
    if saved.get("research_paused_once"):
        return []
    saved["research_paused_once"] = now().isoformat()
    changes = []
    if saved.get("research_enabled") is not False:
        saved["research_enabled"] = False
        changes.append("Nightly research: on to off (asked by marco)")
        saved["history"] = (saved.get("history") or [])[-49:] + [{"ts": now().isoformat(), "changes": changes}]
    store.set_state("settings", saved)
    return changes


def research_100(store):
    """Once: 100 strategies a night, not 300 (marco, 2026-11-24). Every extra trial raises the "was this luck" bar
    for all the others, and nothing was passing. Lowers a value saved earlier on the Settings page; it can be
    changed there again afterwards."""
    saved = store.get_state("settings") or {}
    if saved.get("research_100"):
        return []
    changes = []
    old = saved.get("research_per_day")
    if old is None or int(old) > 100:  # also when nothing was saved: a RESEARCH_PER_DAY=300 left on Railway loses
        if old is not None:
            changes.append(f"Strategies tested per day: {int(old)} to 100 (asked by marco)")
        saved["research_per_day"] = 100
    saved["research_100"] = True
    if changes:
        saved["history"] = (saved.get("history") or [])[-49:] + [{"ts": now().isoformat(), "changes": changes}]
    store.set_state("settings", saved)
    return changes


def swing_months(store):
    """Once: swing strategies need 2 months on paper, not 6 (marco, 2026-11-21). Lowers a value saved earlier on the
    Settings page; day strategies keep their 3. It can be changed there again afterwards."""
    saved = store.get_state("settings") or {}
    if saved.get("swing_months_2"):
        return []
    changes = []
    old = saved.get("graduate_months_swing")
    if old is not None and float(old) > 2:
        changes.append(f"Months on paper: swing strategies: {float(old):g} to 2 (asked by marco)")
        saved["graduate_months_swing"] = 2
    saved["swing_months_2"] = True
    if changes:
        saved["history"] = (saved.get("history") or [])[-49:] + [{"ts": now().isoformat(), "changes": changes}]
    store.set_state("settings", saved)
    return changes


def run(settings, broker, store):
    every = int(os.environ.get("TICK_SECONDS", "60"))
    state = {}
    from .migrate import apply as migrate

    migrate(store)  # sql/schema.sql, when SUPABASE_DB_URL is set (mackie/migrate.py)
    agreed_limits(store)
    swing_months(store)
    research_100(store)
    research_paused(store)
    print(f"worker started: checking every {every}s"
          + ("" if settings.trading_enabled else " (TRADING_ENABLED=false: no new trades)"))
    while True:
        try:
            step(settings, broker, store, state)
        except Exception:
            print(f"worker step failed\n{traceback.format_exc(limit=5)}")
        time.sleep(every)
