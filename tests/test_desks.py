"""The crypto desk (parked: its code is still tested) and the research factory, without real APIs."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pandas as pd
from daytrade_fakes import FakeClaude, text, tool

from mackie.agent import crypto_desk
from mackie.agent.desk import playbook
from mackie.config import Settings
from mackie.research import engine, factory
from mackie.store import MemoryStore


def settings(**kw):
    return Settings(alpaca_key="k", alpaca_secret="s", anthropic_key="a", supabase_url=None, supabase_key=None,
                    crypto_key="ck", crypto_secret="cs", **{"crypto_enabled": True, **kw})


class FakeCrypto:
    def __init__(self, prices=None):
        self.prices = prices or {"BTC/USD": 60_000.0, "ETH/USD": 3_000.0}
        self.held, self.orders = {}, []
        self.acct = {"equity": 100_000.0, "last_equity": 100_000.0, "cash": 100_000.0, "buying_power": 100_000.0}

    def account(self):
        return dict(self.acct)

    def positions(self):
        return {s: {"qty": q, "avg_entry_price": self.prices[s], "market_value": q * self.prices[s],
                    "current_price": self.prices[s], "unrealized_pl": 0.0} for s, q in self.held.items()}

    def clock(self):
        return {"is_open": True}

    def latest_prices(self, symbols):
        return {s: self.prices[s] for s in symbols if s in self.prices}

    def daily_closes(self, symbols, days=400):
        idx = pd.date_range("2025-01-01", periods=300)
        walk = np.cumprod(1 + np.random.default_rng(2).normal(0.001, 0.03, 300))
        return pd.DataFrame({s: self.prices[s] * walk / walk[-1] for s in symbols if s in self.prices}, index=idx)

    def hourly_bars(self, symbol, hours=48):
        return None

    def latest_news(self, symbols, since, until=None, limit=50):
        return []

    def asset(self, symbol):
        return {"tradable": True, "min_order_size": 0.0001}

    def buy(self, symbol, qty, client_order_id=None):
        self.held[symbol] = qty
        self.orders.append(("buy", symbol, qty))
        return {"alpaca_order_id": "1", "symbol": symbol.replace("/", ""), "side": "buy", "qty": qty, "status": "accepted"}

    def close_position(self, symbol):
        self.held.pop(symbol, None)
        self.orders.append(("close", symbol))
        return {"alpaca_order_id": "2", "symbol": symbol, "side": "sell", "status": "accepted"}


def test_crypto_desk_buys_fractions_and_the_code_runs_the_stops(monkeypatch):
    sent = []
    monkeypatch.setattr(crypto_desk, "notify", lambda title, msg, **kw: sent.append(title))
    store, broker = MemoryStore(verbose=False), FakeCrypto()
    buy = {"symbol": "btcusd", "dollars": 50_000, "stop_pct": 5, "target_pct": 12, "reason": "trend", "report": "r"}
    fake = FakeClaude([[tool("place_trade", buy), tool("place_trade", {**buy, "symbol": "PEPE/USD"}, 2)],
                       [text("Bought BTC.")]])
    t = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)
    assert crypto_desk.due(settings(), store, t) == "open"
    r = crypto_desk.run_due(settings(), broker, store, fake, t)
    assert r["kind"] == "open" and r["status"] == "ok"
    ctx = fake.requests[0]["messages"][0]["content"][0]["text"]
    assert '"allowed_symbols"' in ctx and fake.requests[0]["model"] == "claude-sonnet-5-5"
    # 1% risk of $100k at a 5% stop = $20k, under the 20% one-position cap; fractional size
    assert broker.orders == [("buy", "BTC/USD", round(20_000 / 60_000, 6))]
    assert "isn't on the desk's list" in r["actions"][1]["result"]["why"]
    assert sent == ["Claude bought BTC/USD"]
    run = store.recent("agent_runs")[0]
    assert run["desk"] == "crypto"

    # Next checks: nothing due until the hour is up; the stop is checked by the code every loop
    assert crypto_desk.due(settings(), store, t + timedelta(minutes=30)) is None
    assert crypto_desk.due(settings(), store, t + timedelta(minutes=61)) == "check"
    broker.prices["BTC/USD"] = 56_000.0  # below the 5% stop at 57,000
    assert crypto_desk.check_exits(broker, store) == ["BTC/USD"]
    assert "stop hit" in [o for o in store.recent("orders", ts_col="submitted_at") if o.get("side") == "close"][0]["reason"]
    assert crypto_desk.check_exits(broker, store) == []

    # The day after: review yesterday first, then the new plan
    tomorrow = t + timedelta(days=1)
    assert crypto_desk.due(settings(), store, tomorrow) == "review"
    store.set_state("claude_crypto", {**store.get_state("claude_crypto"), "review_date": "2026-11-10"})
    assert crypto_desk.due(settings(), store, tomorrow) == "open"
    assert crypto_desk.due(settings(crypto_enabled=False), store, tomorrow) is None
    assert crypto_desk.due(Settings(anthropic_key="a", crypto_key=None), store, tomorrow) is None


def test_crypto_desk_has_its_own_spend_cap():
    store, broker = MemoryStore(verbose=False), FakeCrypto()
    store.insert("agent_runs", {"ts": crypto_desk.now(), "kind": "check", "desk": "stocks", "cost": 9.0})
    fake = FakeClaude([[text("Nothing to do.")]])
    assert crypto_desk.CryptoTrader(settings(), broker, store, fake).run("check")["status"] == "ok"
    store.insert("agent_runs", {"ts": crypto_desk.now(), "kind": "check", "desk": "crypto", "cost": 2.5})
    assert crypto_desk.CryptoTrader(settings(), broker, store, fake).run("check")["status"] == "skipped"


def closes():
    idx = pd.bdate_range("1995-01-02", "2024-12-31")
    rng = np.random.default_rng(3)
    data = {t: 100 * np.cumprod(1 + rng.normal(0.0003, 0.01, len(idx))) for t in engine.UNIVERSE}
    return pd.DataFrame(data, index=idx)


class FakeBatches:
    def __init__(self, replies):
        self.replies, self.created, self.status = replies, [], "in_progress"

    def create(self, requests):
        self.created.append(requests)
        return SimpleNamespace(id="batch_1")

    def retrieve(self, batch_id):
        return SimpleNamespace(processing_status=self.status)

    def results(self, batch_id):
        for i, reply in enumerate(self.replies):
            msg = SimpleNamespace(content=[SimpleNamespace(type="text", text=reply)], stop_reason="end_turn",
                                  usage=SimpleNamespace(input_tokens=10_000, output_tokens=4_000,
                                                        cache_read_input_tokens=0, cache_creation_input_tokens=0))
            yield SimpleNamespace(custom_id=f"focus-{i}", result=SimpleNamespace(type="succeeded", message=msg))
        yield SimpleNamespace(custom_id="focus-x", result=SimpleNamespace(type="errored"))


def recipe(name, lookback):
    return {"name": name, "hypothesis": "momentum persists", "universe": ["SPY", "QQQ", "TLT", "GLD"],
            "signals": [{"type": "momentum", "params": [{"name": "lookback", "value": lookback}], "weight": 1.0}],
            "regime_filter": False, "regime_days": None, "sizing": "equal", "target_vol": None, "max_leverage": 1.0,
            "rebalance": "M", "allow_short": False}


def test_factory_sends_one_batch_and_tests_every_strategy(monkeypatch):
    store = MemoryStore(verbose=False)
    good = json.dumps({"notes": "momentum batch", "recipes": [recipe("Mom 6m", 126), recipe("Mom 12m", 252),
                                                              {**recipe("Too levered", 63), "max_leverage": 9}]})
    batches = FakeBatches([good, "not json"])
    client = SimpleNamespace(messages=SimpleNamespace(batches=batches))
    s = settings(research_per_day=100)
    assert factory.submit(store, s, client) == "batch_1"
    reqs = batches.created[0]
    assert len(reqs) == 10 and reqs[0]["params"]["model"] == "claude-sonnet-5-5"
    assert reqs[0]["params"]["output_config"]["format"]["type"] == "json_schema"
    assert "Propose 10 new strategies" in reqs[0]["params"]["messages"][0]["content"]
    assert factory.submit(store, s, client) is None  # one batch at a time

    assert factory.collect(store, s, closes, client) is None  # still running
    batches.status = "ended"
    assert factory.collect(store, s, closes, client) is None  # polled less than 10 minutes ago
    new = factory.collect(store, s, closes, client, force=True)
    assert [t["name"] for t in new] == ["Mom 6m", "Mom 12m"]  # the over-levered one is dropped, not the batch
    st = store.get_state(factory.STATE)
    assert "batch_id" not in st and st["last"]["tested"] == 2 and st["last"]["failed_requests"] == 2
    assert st["last"]["cost"] == round(2 * (10_000 * 2 + 4_000 * 10) / 1e6 * 0.5, 4)
    assert store.recent("research_rounds")[0]["batch_id"] == "batch_1"


def test_promoted_strategies_join_the_playbook():
    store = MemoryStore(verbose=False)
    trial = {"id": 7, "name": "Dual momentum", "hypothesis": "Trends persist.", "recipe": {**recipe("x", 252),
             "signals": [{"type": "momentum", "params": {"lookback": 252.0}, "weight": 1.0}]},
             "validation": {"sharpe": 0.9, "spy_sharpe": 0.7}, "holdout": {"sharpe": 0.8, "spy_sharpe": 0.6}}
    factory.add_to_playbook(store, trial)
    factory.add_to_playbook(store, trial)
    book = playbook(store)
    assert len(book) == 1 and book[0]["source"] == "research" and book[0]["desk"] == "stocks"
    assert "momentum (lookback 252)" in book[0]["rules"] and "Rebalance monthly" in book[0]["rules"]


def test_parked_crypto_desk_is_off_by_default_and_out_of_the_app_and_worker(monkeypatch):
    from fakes import FakeBroker
    from fastapi.testclient import TestClient

    from mackie import worker
    from mackie.web.api import create_app

    assert not Settings(alpaca_key="k", alpaca_secret="s", anthropic_key="a").crypto_on  # off unless CRYPTO_DESK=true
    monkeypatch.setenv("DASHBOARD_PASSWORD", "")
    monkeypatch.setenv("RUN_WORKER", "false")
    store = MemoryStore(verbose=False)
    store.set_state(factory.STATE, {"last": {"ts": crypto_desk.now().isoformat(), "tested": 97, "promoted": 1, "cost": 0.4}})
    store.insert("agent_runs", {"ts": crypto_desk.now(), "kind": "check", "desk": "crypto", "status": "ok", "summary": "x"})
    client = TestClient(create_app(settings(), store, FakeBroker()))
    c = client.get("/api/claude").json()
    assert "crypto" not in c and c["research"]["last"]["tested"] == 97 and c["runs"] == []
    s = client.get("/api/settings").json()
    assert "crypto_enabled" not in s["values"] and "crypto" not in s["connections"]
    assert client.put("/api/settings", json={"crypto_enabled": True}).status_code == 422
    s = client.put("/api/settings", json={"research_per_day": 150}).json()
    assert s["values"]["research_per_day"] == 150
    assert client.put("/api/settings", json={"research_per_day": 5000}).status_code == 422

    # The worker never runs the crypto desk, even with it switched on
    called = []
    monkeypatch.setattr(crypto_desk, "run_due", lambda *a, **k: called.append(a) or {"kind": None, "closed": []})
    monkeypatch.setattr(factory, "collect", lambda *a, **k: None)
    state = {"last_nightly": datetime.now(timezone.utc).date().isoformat()}
    worker.step(settings(), FakeBroker(), store, state)
    assert called == []


def stored(name, lookback):
    from mackie.research.researcher import Recipe, to_dict

    return to_dict(Recipe.model_validate(recipe(name, lookback)))


def near_miss(store, name, val, spy=0.8, status="tested", dsr=0.5):
    lookback = 126 + 5 * len(store.rows("research_trials"))  # different rules each time: the name alone doesn't count
    return store.insert("research_trials", {"name": name, "hypothesis": "h", "recipe": stored(name, lookback),
                                            "train": {"sharpe": 0.6}, "validation": {"sharpe": val, "spy_sharpe": spy},
                                            "dsr": dsr, "status": status})


def test_failed_strategies_are_kept_and_near_misses_get_optimised(monkeypatch):
    from mackie.research import loop, optimise

    store = MemoryStore(verbose=False)
    close = closes()
    new = loop.score(store, close, [("Mom 6m", "h", stored("Mom 6m", 126))], {"model": "m"})
    assert new[0]["failed_at"] in ("validation", "dsr", "robust", "no_result") and new[0]["origin"] == "claude"
    assert store.rows("research_trials")[0]["failed_at"] == new[0]["failed_at"]  # kept, with the reason

    store = MemoryStore(verbose=False)
    close_one = near_miss(store, "Close one", 0.75)       # over the floor, failed the luck check: a near-miss
    near_miss(store, "Far off", 0.3)                       # too far off
    near_miss(store, "Beat SPY, lucky", 0.9, dsr=0.4)      # beat SPY but failed the luck check: a near-miss
    near_miss(store, "Failed holdout", 0.9, status="failed_holdout", dsr=0.99)  # never re-tuned
    picks = optimise.near_misses(store.rows("research_trials"), 10)
    assert [t["name"] for t in picks] == ["Beat SPY, lucky", "Close one"]
    assert optimise.for_claude(picks[0])["why_it_failed"].startswith("its edge wasn't strong enough")

    # The code tunes on the training years only and tests the tuned version like any new strategy
    found = optimise.tune_one(close_one["recipe"], close, max_evals=15)
    if found:
        assert found[1] >= 0.0
    monkeypatch.setattr(optimise, "tune_one", lambda r, c: ({**r, "rebalance": "W"}, 1.0))
    tuned = optimise.tune(store, close)
    assert sorted(t["name"] for t in tuned) == ["Beat SPY, lucky (tuned)", "Close one (tuned)"]
    assert all(t["origin"] == "tuned" and t["parent_id"] for t in tuned)
    assert optimise.tune(store, close) == []  # each near-miss is tuned once

    # Claude gets an "improve these" request, and its improved versions keep the link to their parent
    ids = {t["name"]: t["id"] for t in picks}
    improved = {**recipe("Close one v2", 189), "parent": "Close one", "regime_filter": True, "regime_days": 200}
    batches = FakeBatches([])
    client = SimpleNamespace(messages=SimpleNamespace(batches=batches))
    factory.submit(store, settings(research_per_day=100, improve_near_misses=True), client)
    reqs = batches.created[0]
    assert len(reqs) == 10 and reqs[0]["custom_id"] == "improve-0" and reqs[1]["custom_id"].startswith("focus-")
    assert '"Close one"' in reqs[0]["params"]["messages"][0]["content"]
    batches.status = "ended"
    reply = json.dumps({"notes": "n", "recipes": [improved]})
    msg = SimpleNamespace(content=[SimpleNamespace(type="text", text=reply)], stop_reason="end_turn",
                          usage=SimpleNamespace(input_tokens=1, output_tokens=1, cache_read_input_tokens=0,
                                                cache_creation_input_tokens=0))
    batches.results = lambda bid: iter([SimpleNamespace(custom_id="improve-0",
                                                        result=SimpleNamespace(type="succeeded", message=msg))])
    new = factory.collect(store, settings(), closes, client, force=True)
    assert new[0]["parent_id"] == ids["Close one"] and new[0]["origin"] == "improved"
    assert "parent" not in new[0]["recipe"]
    assert store.get_state(factory.STATE)["last"]["improved"] == 1

    from mackie.web.views import _factory
    page = _factory(store, settings())
    assert page["improved_versions"] == 3 and page["near_misses"] >= 0


def test_daily_report_covers_the_stocks_desk_once_a_day(monkeypatch):
    from mackie import report, scoreboard

    sent = []
    monkeypatch.setattr("mackie.notify.notify", lambda title, msg, **kw: sent.append((title, kw.get("detail"))))
    store = MemoryStore(verbose=False)
    t = crypto_desk.now()
    store.insert("equity_snapshots", {"ts": t - timedelta(hours=25), "equity": 100_000, "spy_price": 500.0})
    store.insert("equity_snapshots", {"ts": t - timedelta(minutes=5), "equity": 101_000, "spy_price": 505.0})
    store.insert("orders", {"submitted_at": t - timedelta(hours=2), "bot": "claude", "symbol": "NVDA",
                            "side": "buy", "reason": "pullback"})
    store.insert("orders", {"submitted_at": t - timedelta(hours=2), "bot": "claude-crypto", "symbol": "ETH/USD",
                            "side": "buy", "reason": "range breakout"})
    store.insert("orders", {"submitted_at": t - timedelta(hours=2), "bot": "claude", "symbol": "TSLA",
                            "side": "buy", "status": "rejected_by_risk"})
    store.insert("agent_journal", {"ts": t - timedelta(hours=10), "kind": "review", "desk": "stocks",
                                   "text": "Good day: NVDA pullback worked."})
    store.insert("agent_runs", {"ts": t - timedelta(hours=1), "kind": "check", "desk": "stocks", "cost": 0.5})
    store.set_state(factory.STATE, {"last": {"ts": t.isoformat(), "tested": 97, "improved": 12, "cost": 0.4}})
    store.set_state(scoreboard.STATE, {"start": "2026-11-21", "end": "2027-02-21", "start_equity": 100_000,
                                       "start_spy": 500.0, "growth": 0.03, "spy_growth": 0.01, "days_left": 80})

    text = report.send_due(store, settings(), hour=0)
    assert "Stocks desk: $101,000, +1.00% in the last day (SPY +1.00%)" in text and "Crypto" not in text
    assert "Claude desk test: +3.0% vs SPY +1.0% since 2026-11-21, 80 days left (ends 2027-02-21)" in text
    assert "Trades (1):\n- buy NVDA (pullback)" in text and "TSLA" not in text and "ETH" not in text
    assert "Stocks review: Good day" in text and "97 strategies tested, 12 of them improved" in text
    assert "Claude spend: $0.90 (stocks $0.50, research $0.40)" in text
    assert sent and sent[0][0].startswith("Daily report") and "Stocks desk" in sent[0][1]
    assert report.send_due(store, settings(), hour=0) is None  # once a day
    assert store.recent("agent_journal")[0]["kind"] == "report"


def test_a_batch_that_never_gets_collected_is_dropped_the_next_night(monkeypatch):
    from datetime import timedelta

    store, sent = MemoryStore(verbose=False), []
    monkeypatch.setattr(factory, "notify", lambda title, *a, **kw: sent.append((title, kw.get("detail"))))
    batches = FakeBatches([])
    client = SimpleNamespace(messages=SimpleNamespace(batches=batches))
    s = settings(research_per_day=100)
    assert factory.submit(store, s, client) == "batch_1"
    assert factory.submit(store, s, client) is None and not sent  # a fresh batch is left alone
    st = store.get_state(factory.STATE)
    old = (factory.now() - timedelta(hours=factory.STUCK_HOURS + 1)).isoformat()
    store.set_state(factory.STATE, {**st, "submitted": old, "collect_error": "APIError: no 'checks' column"})
    assert factory.submit(store, s, client) == "batch_1" and len(batches.created) == 2  # no longer blocks tonight
    st = store.get_state(factory.STATE)
    assert st["submitted"] != old and st["dropped"]["submitted"] == old and not st.get("collect_error")
    assert len(sent) == 1 and "checks" in sent[0][1]


def test_supabase_saves_skip_columns_the_database_does_not_have_yet():
    from mackie.store import SupabaseStore

    class Query:
        def __init__(self, db, row):
            self.db, self.row = db, row

        def eq(self, *a):
            return self

        def execute(self):
            bad = [k for k in self.row if k in self.db.missing]
            if bad:
                raise Exception(f"{{'code': 'PGRST204', 'message': \"Could not find the '{bad[0]}' column of 'research_trials' in the schema cache\"}}")
            self.db.saved.append(self.row)
            return SimpleNamespace(data=[{**self.row, "id": 1}])

    class Table:
        def __init__(self, db):
            self.db = db

        def insert(self, row):
            return Query(self.db, row)

        update = insert

        def upsert(self, row, on_conflict=None):
            return Query(self.db, row)

    db = SimpleNamespace(missing={"checks", "capacity"}, saved=[], table=lambda name: Table(db))
    st = SupabaseStore.__new__(SupabaseStore)
    st.db, st.missing = db, set()
    st.set_state = lambda bot, state: db.saved.append({"bot": bot, **state})
    row = st.insert("research_trials", {"name": "x", "checks": {}, "capacity": 5, "status": "tested"})
    assert row["name"] == "x" and "checks" not in db.saved[-1] and db.saved[-1]["status"] == "tested"
    assert st.missing == {"research_trials.checks", "research_trials.capacity"}
    assert any(r.get("bot") == "schema" for r in db.saved)
    st.update("research_trials", {"id": 1}, {"checks": {}, "status": "promoted"})
    assert db.saved[-1] == {"status": "promoted"}


def test_daily_report_says_what_is_being_tested(monkeypatch):
    from mackie import report
    from mackie.agent import desk as desk_mod

    store = MemoryStore(verbose=False)
    t = crypto_desk.now()
    desk_mod.save_playbook(store, [
        {"id": 1, "name": "Opening Range Breakout - test phase (carrots)", "status": "active", "desk": "stocks"},
        {"id": 2, "name": "Gap fade", "status": "active", "desk": "stocks"},
        {"id": 3, "name": "Old idea", "status": "paused", "desk": "stocks"}])
    store.insert("orders", {"submitted_at": t - timedelta(hours=2), "bot": "claude", "symbol": "SPY", "side": "buy",
                            "reason": "ORB long", "details": {"strategy": "Opening Range Breakout - test phase (carrots)"}})
    store.insert("orders", {"submitted_at": t - timedelta(hours=1), "bot": "claude", "symbol": "NVDA", "side": "buy",
                            "reason": "pullback", "details": {"strategy": None}})
    store.set_state("paper_desk", {"strategies": [
        {"id": 7, "name": "Trend A", "kind": "swing", "status": "paper", "months": 1,
         "stats": {"growth": 0.021, "spy_growth": 0.01, "trades": 4}},
        {"id": 8, "name": "Fade B", "kind": "day", "status": "awaiting", "months": 3, "stats": {}},
        {"id": 9, "name": "Shadow C", "kind": "swing", "status": "shadow"},
        {"id": 10, "name": "Gone D", "kind": "swing", "status": "retired"}]})
    text, _ = report.build(store, settings())
    assert "- buy SPY [Opening Range Breakout - test phase (carrots)] (ORB long)" in text
    assert "backtested by research" in text
    assert "- Opening Range Breakout - test phase (carrots) (untested, backtest queued): 1 trade in the last day" in text
    assert "- Gap fade (untested, backtest queued): 0 trades" in text and "Old idea" not in text
    assert "- Claude's own calls (no playbook strategy): 1 trade" in text
    assert "Paper desk (passed every research rule, run exactly as coded): 2" in text
    assert "- Trend A (swing, 1 month on paper): +2.1% vs SPY +1.0%, 4 trades" in text
    assert "- Fade B (day, 3 months on paper): no paper days yet, waiting for your decision" in text
    assert "Shadow desk (failed one research rule, run to check that rule): 1" in text and "Gone D" not in text


def test_near_misses_are_not_reworked_unless_switched_on():
    from mackie.research import optimise

    store = MemoryStore(verbose=False)
    near_miss(store, "Close one", 0.75)
    assert optimise.tune(store, closes(), limit=0) == []  # what the worker asks for while it is off
    batches = FakeBatches([])
    factory.submit(store, settings(research_per_day=100), SimpleNamespace(messages=SimpleNamespace(batches=batches)))
    ids = [r["custom_id"] for r in batches.created[0]]
    assert len(ids) == 10 and not any("improve" in i for i in ids)


def test_the_missing_column_reminder_clears_once_supabase_has_the_column():
    from mackie import watchdog
    from mackie.store import SupabaseStore

    class Query:
        def __init__(self, db, column=None):
            self.db, self.column = db, column

        def select(self, column):
            return Query(self.db, column)

        def limit(self, n):
            return self

        def execute(self):
            if self.column in self.db.missing:
                raise Exception(f"column research_trials.{self.column} does not exist")
            return SimpleNamespace(data=[])

    db = SimpleNamespace(missing={"rechecked", "capacity"})
    db.table = lambda name: Query(db)
    st, state = SupabaseStore.__new__(SupabaseStore), {"schema": {"missing": ["research_trials.capacity", "research_trials.rechecked"]}}
    st.db, st.missing = db, set()
    st.get_state, st.set_state = (lambda bot: state.get(bot) or {}), (lambda bot, s: state.update({bot: s}))
    assert "schema" in watchdog.problems(st)
    db.missing = {"capacity"}  # marco reruns sql/schema.sql, which now adds rechecked
    assert st.recheck_missing() == ["research_trials.capacity"] and state["schema"]["missing"] == ["research_trials.capacity"]
    db.missing = set()
    assert "schema" not in watchdog.problems(st) and state["schema"]["missing"] == []
