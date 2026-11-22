"""The executor (approved strategies trading), the allocator, health alerts and the home page's money split."""
from dataclasses import replace
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import pytest

from mackie import allocator, executor, health
from mackie.config import Settings
from mackie.research import engine
from mackie.risk import AgentGuard
from mackie.store import MemoryStore
from fakes import FakeBroker
from test_research import market

T = datetime(2025, 1, 2, 15, 0, tzinfo=timezone.utc)  # 10:00 in New York, the first step after the open


def settings(**kw):
    return replace(Settings(alpaca_key="k", alpaca_secret="s", anthropic_key=None, supabase_url=None,
                            supabase_key=None), **kw)


RECIPE = {"universe": ["SPY", "QQQ", "IWM"], "signals": [{"type": "trend", "params": {"days": 100}, "weight": 1.0}],
          "regime_filter": False, "regime_days": None, "sizing": "equal", "target_vol": None, "max_leverage": 1.0,
          "rebalance": "D", "allow_short": False}


@pytest.fixture(scope="module")
def close():
    return market()


def desk(store, *items):
    store.set_state("paper_desk", {"strategies": [
        {"id": i, "name": f"strategy {i}", "kind": "swing", "status": "graduated", "recipe": r, "started": "2024-06-03",
         "stats": {}} for i, r in items]})


def expected(recipe, close, sleeve, alloc=1.0):
    w = engine.weights(recipe, close).iloc[-1]
    return {s: int(alloc * sleeve * x / 100.0) for s, x in w.items() if int(alloc * sleeve * x / 100.0)}


def test_executor_trades_the_backtest_weights_once_a_day(close):
    store, broker = MemoryStore(verbose=False), FakeBroker()
    desk(store, (1, RECIPE))
    store.set_state("allocation", {"weights": {"1": 1.0}, "cash": 0.0, "reasons": {}})
    out = executor.run_due(settings(), broker, store, lambda: close, T)
    want = expected(RECIPE, close, 50_000)  # half the $100,000 account, at $100 a share
    assert want and {o[1]: o[3] for o in broker.orders} == want and all(o[2] == "buy" for o in broker.orders)
    b = executor.book(store)
    assert b["share"] == 0.5 and b["capital"] == 50_000 and executor.sleeve_qty(b) == want
    assert all(o["client_order_id"].startswith("strat-1-") for o in store.tables["orders"])
    assert executor.run_due(settings(), broker, store, lambda: close, T) is None  # once a day
    assert len(broker.orders) == len(want) and out["sleeve_equity"] == 50_000

    # the Claude desk sees the account without the sleeve's shares and can't trade its symbols
    broker._fill("NVDA", 10)
    view = executor.desk_view(store, broker.positions())
    assert set(view) == {"NVDA"}
    guard = AgentGuard(settings(trader_mode="claude", anthropic_key="a"), broker.account(), view,
                       off_limits=executor.sleeve_symbols(store), share=executor.desk_fraction(store))
    sym = next(iter(want))
    assert not guard.approve(sym, "long", 5_000, 100.0, 0.02)[0]
    assert guard.limits()["max_total_invested"] == 50_000


def test_fills_are_settled_and_slippage_measured(close):
    store, broker = MemoryStore(verbose=False), FakeBroker()
    broker.slip = 0.10  # pays 10 cents a share more than the $100 decision price
    desk(store, (1, RECIPE))
    store.set_state("allocation", {"weights": {"1": 1.0}, "cash": 0.0, "reasons": {}})
    executor.run_due(settings(), broker, store, lambda: close, T)
    done = executor.settle(broker, store, T)
    assert done and all(d["status"] == "filled" for d in done) and not executor.book(store)["pending"]
    f = executor.fills_vs_backtest(store)["1"]
    assert f["fills"] == len(done) and f["vs_decision_bps"] == pytest.approx(10.0)
    assert f["avg_slippage_bps"] is not None
    assert executor.book(store)["pnl"]["1"] < 0  # the slippage is the strategy's cost


def test_executor_respects_the_stops_and_the_stress_cap(close):
    def go(s=None, acct=None, peak=None, stress=None):
        store, broker = MemoryStore(verbose=False), FakeBroker(**(acct or {}))
        desk(store, (1, RECIPE))
        store.set_state("allocation", {"weights": {"1": 1.0}, "cash": 0.0, "reasons": {}})
        if peak:
            store.insert("equity_snapshots", {"ts": T, "equity": peak})
        if stress:
            store.set_state("market_stress", {"level": "stressed"})
        out = executor.run(s or settings(), broker, store, close, T)
        return out, broker, store

    out, broker, _ = go(settings(trading_enabled=False))
    assert not broker.orders and any("turned off" in x for x in out["skipped"])
    out, broker, _ = go(peak=110_000)  # 9% below the high: past the 7% drawdown stop
    assert not broker.orders and out["halted"].startswith("max drawdown")
    out, broker, _ = go(acct={"equity": 100_000, "last_equity": 103_000})  # lost 2.9% today
    assert not broker.orders and out["halted"].startswith("daily loss")
    out, broker, _ = go(s=settings(stress_exposure=0.5), stress=True)
    assert 0 < sum(o[3] * 100 for o in broker.orders) <= 0.5 * 50_000 + 1

    # halted with shares held: selling is still allowed, buying isn't
    store, broker = MemoryStore(verbose=False), FakeBroker(equity=100_000, last_equity=103_000)
    desk(store)  # nothing approved any more
    broker._fill("SPY", 100)
    store.set_state(executor.STATE, {**executor.empty(), "share": 0.5, "capital": 50_000, "cash": 40_000,
                                     "positions": {"SPY": {"qty": 100, "price": 100.0}}})
    executor.run(settings(), broker, store, close, T)
    assert broker.orders == [("market", "SPY", "sell", 100.0, None)]


def test_small_differences_are_not_traded(close):
    store, broker = MemoryStore(verbose=False), FakeBroker()
    desk(store, (1, RECIPE))
    store.set_state("allocation", {"weights": {"1": 1.0}, "cash": 0.0, "reasons": {}})
    executor.run(settings(), broker, store, close, T)
    n = len(broker.orders)
    b = executor.book(store)
    b["run_date"] = None
    sym = next(iter(b["positions"]))
    b["positions"][sym]["qty"] -= 2  # $200 short of target: under 0.5% of a $50,000 sleeve
    b["cash"] += 200
    store.set_state(executor.STATE, b)
    broker.pos[sym]["qty"] -= 2
    executor.run(settings(), broker, store, close, T)
    assert len(broker.orders) == n


def test_weekly_strategies_hold_last_weeks_weights_mid_week(close):
    weekly = {**RECIPE, "rebalance": "W"}
    hist = close[close.index < "2024-12-26"]  # through Tuesday 24 Dec; trading on Thursday the 26th
    w = engine.weights(weekly, hist)
    mid = executor.target_weights(weekly, hist, pd.Timestamp("2024-12-26").date())
    full = engine.weights(weekly, close[close.index <= "2024-12-26"])
    held = full.shift(1).loc["2024-12-26"]  # what the backtest holds that day
    pd.testing.assert_series_equal(mid, held, check_names=False)
    nxt = executor.target_weights(weekly, close[close.index < "2024-12-30"], pd.Timestamp("2024-12-30").date())
    pd.testing.assert_series_equal(nxt, engine.weights(weekly, close[close.index < "2024-12-30"]).iloc[-1],
                                   check_names=False)
    assert w is not None


def test_desk_close_sells_only_its_own_shares():
    from mackie.agent.trader import ClaudeTrader

    store, broker = MemoryStore(verbose=False), FakeBroker()
    broker._fill("SPY", 130)  # 100 for the strategies, 30 the desk bought
    store.set_state(executor.STATE, {**executor.empty(), "share": 0.5, "positions": {"SPY": {"qty": 100, "price": 100.0}}})
    out = ClaudeTrader(settings(), broker, store, client=object()).close("SPY", "done with it")
    assert out["done"] and ("cancel", "SPY", "strat-") in broker.orders
    assert broker.orders[-1] == ("market", "SPY", "sell", 30, None) and broker.pos["SPY"]["qty"] == 100
    assert not ClaudeTrader(settings(), broker, store, client=object()).close("SPY", "again")["done"]


def returns(seed, vol=0.01, base=None, n=300):
    r = np.random.default_rng(seed).normal(0.0004, vol, n)
    if base is not None:
        r = 0.9 * base + 0.1 * r
    return pd.Series(r, index=pd.bdate_range("2024-01-01", periods=n))


def test_allocator_inverse_vol_overlap_cap_and_zero_rules():
    a, b, c, d = returns(1, 0.005), returns(2, 0.01), returns(3, 0.02), returns(4, 0.01)
    out = allocator.weights([{"id": i, "name": str(i), "returns": r, "stats": {}} for i, r in
                             ((1, a), (2, b), (3, c), (4, d))])
    w = out["weights"]
    assert sum(w.values()) + out["cash"] == pytest.approx(1) and out["cash"] == pytest.approx(0)
    assert max(w.values()) <= 0.4 + 1e-9 and w["1"] == pytest.approx(0.4)  # the calmest one is capped
    assert w["2"] > w["3"]  # less volatile gets more

    # two strategies that are the same bet are shrunk against a third that isn't
    twin = returns(5, 0.01, base=b.values)
    out = allocator.weights([{"id": i, "name": str(i), "returns": r} for i, r in ((2, b), (5, twin), (4, d))])
    assert out["weights"]["4"] > out["weights"]["2"]

    # zero: outside the Monte Carlo band, or deeper than the 1-in-100 drop
    outside = {"growth": 0.30, "monte_carlo": {"low": -0.05, "high": 0.10, "days": 60, "rare_drop": -0.2}}
    deep = {"growth": 0.0, "monte_carlo": {"low": -0.1, "high": 0.1, "days": 60, "rare_drop": -0.05},
            "equity": [["2025-01-01", 100_000], ["2025-02-01", 110_000], ["2025-03-01", 100_000]]}
    out = allocator.weights([{"id": 1, "name": "a", "returns": a, "stats": outside},
                             {"id": 2, "name": "b", "returns": b, "stats": deep},
                             {"id": 3, "name": "c", "returns": c}, {"id": 4, "name": "d", "returns": d}])
    assert out["weights"]["1"] == 0 and out["weights"]["2"] == 0
    assert "Monte Carlo band" in out["reasons"]["1"] and "1-in-100" in out["reasons"]["2"]
    # two left, capped at 40% each: the rest stays as cash, and everything still adds up to 1
    assert out["weights"]["3"] == out["weights"]["4"] == pytest.approx(0.4) and out["cash"] == pytest.approx(0.2)


def test_allocator_update_saves_reasons(close):
    store = MemoryStore(verbose=False)
    desk(store, (1, RECIPE), (2, {**RECIPE, "universe": ["EFA", "EEM"]}), (3, {**RECIPE, "universe": ["XLK", "XLF"]}))
    saved = allocator.update(store, close)
    assert sum(saved["weights"].values()) + saved["cash"] == pytest.approx(1)
    assert set(saved["reasons"]) == {"1", "2", "3"} and store.get_state("allocation")["as_of"] == "2024-12-31"


def test_health_alerts_on_second_failure_and_recovery_only(monkeypatch):
    sent = []
    monkeypatch.setattr("mackie.notify.notify", lambda title, *a, **k: sent.append(title))
    store = MemoryStore(verbose=False)
    assert health.record(store, "paper", False, "Traceback (most recent call last):\n  x\nValueError: bad") is None
    assert health.record(store, "paper", False, "ValueError: bad") == "alerted"
    assert health.record(store, "paper", False, "ValueError: bad") is None
    assert health.record(store, "paper", True) == "recovered"
    assert health.record(store, "paper", True) is None
    assert sent == ["Failing: The paper desk update", "Working again: The paper desk update"]
    assert health.first_line("Traceback (most recent call last):\n  x\nValueError: bad") == "ValueError: bad"
    # it fails twice again within 6 hours: no second alert, so no recovery message either
    health.record(store, "paper", False, "x")
    assert health.record(store, "paper", False, "x") is None
    assert health.record(store, "paper", True) is None and len(sent) == 2
    # other jobs count separately
    health.record(store, "executor", False, "a")
    assert health.record(store, "executor", False, "b") == "alerted"


def test_home_shows_where_the_money_comes_from():
    from mackie.web.views import home

    store = MemoryStore(verbose=False)
    now = datetime.now(timezone.utc)
    store.insert("equity_snapshots", {"ts": datetime(2026, 1, 5, tzinfo=timezone.utc), "equity": 100_000,
                                      "last_equity": 100_000, "spy_price": 500.0})
    store.insert("equity_snapshots", {"ts": now, "equity": 103_000, "last_equity": 102_000, "spy_price": 510.0})
    store.set_state("paper_desk", {"strategies": [{"id": 1, "name": "trend", "kind": "swing", "status": "graduated"}]})
    store.set_state("allocation", {"weights": {"1": 0.4}, "cash": 0.6, "reasons": {"1": "40% (capped at 40%)"}})
    store.set_state(executor.STATE, {**executor.empty(), "share": 0.5, "capital": 50_000, "cash": 30_000,
                                     "positions": {"SPY": {"qty": 205, "price": 100.0}}, "pnl": {"1": 500.0},
                                     "marks": [{"date": "2026-01-05", "equity": 50_000, "capital": 50_000,
                                                "pnl": {"1": 0.0}}]})
    h = home(store, settings())
    m = h["money"]
    start = m["periods"]["start"]
    assert start["account_dollars"] == 3_000 and start["spy_pct"] == pytest.approx(0.02)
    rows = {r["key"]: r for r in m["rows"]}
    assert rows["1"]["start"] == 500 and rows["claude"]["start"] == 2_500 and rows["1"]["weight"] == 0.4
    assert m["periods"]["today"]["account_dollars"] == 1_000
    assert executor.money_line(store).startswith("Where the money came from today: $+1,000")


def test_worker_runs_the_executor_after_the_open_and_alerts_on_repeated_failure(monkeypatch, close):
    from mackie import worker

    sent = []
    monkeypatch.setattr("mackie.notify.notify", lambda title, *a, **k: sent.append(title))
    monkeypatch.setattr(worker, "nightly", lambda *a, **k: None)
    store, broker = MemoryStore(verbose=False), FakeBroker()
    desk(store, (1, RECIPE))
    store.set_state("allocation", {"weights": {"1": 1.0}, "cash": 0.0, "reasons": {}})
    store.set_state("daily_report", {"date": T.date().isoformat()})  # already sent today

    def broken():
        raise RuntimeError("Yahoo returned no data\nmore")

    monkeypatch.setattr(worker, "_closes", broken)
    state = {}
    worker.step(settings(), broker, store, state, clock=T)
    assert not sent
    worker.step(settings(), broker, store, state, clock=T.replace(minute=1))
    assert sent == ["Failing: Approved strategies trading (executor)"]
    assert store.get_state("health")["executor"]["last_error"] == "RuntimeError: Yahoo returned no data"
    monkeypatch.setattr(worker, "_closes", lambda: close)
    assert "executor" in worker.step(settings(), broker, store, state, clock=T.replace(minute=2))
    assert sent[-1] == "Working again: Approved strategies trading (executor)" and broker.orders
    assert "executor" not in worker.step(settings(), broker, store, state, clock=T.replace(minute=3))


def test_a_rebalance_that_dies_halfway_does_not_resend_filled_orders(close):
    class Flaky(MemoryStore):
        fail_on = None  # the nth save of the ledger raises, as when Supabase drops out mid-rebalance

        def set_state(self, bot, state):
            if bot == executor.STATE and state.get("pending"):
                self.saves = getattr(self, "saves", 0) + 1
                if self.saves == self.fail_on:
                    raise ConnectionError("supabase went away")
            super().set_state(bot, state)

    store, broker = Flaky(verbose=False), FakeBroker()
    desk(store, (1, RECIPE))
    store.set_state("allocation", {"weights": {"1": 1.0}, "cash": 0.0, "reasons": {}})
    want = expected(RECIPE, close, 50_000)
    assert len(want) >= 2
    store.fail_on = 2  # the second order reaches the broker, then the ledger save fails
    with pytest.raises(ConnectionError):
        executor.run_due(settings(), broker, store, lambda: close, T)
    assert len(broker.orders) == 2 and len(executor.sleeve_qty(executor.book(store))) == 1
    store.fail_on = None
    out = executor.run_due(settings(), broker, store, lambda: close, T)  # the retry
    assert len(broker.orders) == len(want)  # nothing sent twice
    assert executor.sleeve_qty(executor.book(store)) == want and len(out["orders"]) == len(want) - 1
    assert {o[1]: o[3] for o in broker.orders} == want


def test_a_decision_made_during_the_nightly_paper_update_is_kept():
    from mackie import paper

    saved = [{"id": 1, "status": "graduated", "decided": "2026-11-23T06:01:00", "note": "ok"},
             {"id": 2, "status": "paper"}, {"id": 3, "status": "paper", "name": "added by tonight's batch"}]
    ours = [{"id": 1, "status": "awaiting", "stats": {"growth": 0.1}}, {"id": 2, "status": "retired", "reason": "fell"}]
    merged = {s["id"]: s for s in paper._merge(saved, ours)}
    assert merged[1]["status"] == "graduated" and merged[1]["stats"] == {"growth": 0.1} and merged[1]["note"] == "ok"
    assert merged[2]["status"] == "retired" and merged[3]["name"] == "added by tonight's batch"
