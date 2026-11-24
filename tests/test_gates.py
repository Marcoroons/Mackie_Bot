"""The simulated crypto account (parked with the crypto desk), the paper desk's gates and the agreed loss limits, without real APIs."""
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest
from fakes import FakeBroker

from mackie import paper, telegram, worker
from mackie.agent.trader import active_playbook
from mackie.config import Settings
from mackie.crypto import SimCryptoBroker, make_crypto
from mackie.research import engine
from mackie.store import MemoryStore


def settings(**kw):
    return Settings(alpaca_key="k", alpaca_secret="s", anthropic_key="a", supabase_url=None, supabase_key=None, **kw)


class Sim(SimCryptoBroker):
    def __init__(self, store, prices):
        super().__init__(None, None, store)
        self.prices = prices

    def latest_prices(self, symbols):
        return {s: self.prices[s] for s in symbols if s in self.prices}


def test_simulated_crypto_account_charges_fees_and_keeps_its_book():
    store = MemoryStore(verbose=False)
    s = settings(crypto_enabled=True)
    assert s.crypto_on and s.crypto_simulated  # no crypto keys needed: works from Singapore
    assert isinstance(make_crypto(s, store), SimCryptoBroker)
    assert not settings(crypto_key="ck", crypto_secret="cs").crypto_simulated

    sim = Sim(store, {"BTC/USD": 50_000.0})
    assert sim.account()["equity"] == 100_000
    order = sim.buy("btcusd", 1.0)
    assert order["status"] == "filled" and order["symbol"] == "BTC/USD"
    fill = 50_000 * 1.0005
    assert sim.account()["cash"] == pytest.approx(100_000 - fill * 1.0025)
    assert sim.positions()["BTC/USD"]["avg_entry_price"] == pytest.approx(fill)
    with pytest.raises(ValueError, match="not enough cash"):
        sim.buy("BTC/USD", 5.0)
    sim.prices["BTC/USD"] = 60_000.0
    assert sim.positions()["BTC/USD"]["unrealized_pl"] == pytest.approx(60_000 - fill)
    sim.close_position("BTC/USD")
    assert sim.positions() == {}
    assert sim.account()["cash"] == pytest.approx(100_000 - fill * 1.0025 + 60_000 * 0.9995 * 0.9975)
    assert store.get_state("sim_crypto")["last_equity"] == 100_000  # today's change starts from the day's open


def closes(days=3000, seed=4, drift=0.0004):
    idx = pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=days)
    rng = np.random.default_rng(seed)
    return pd.DataFrame({t: 100 * np.cumprod(1 + rng.normal(drift, 0.01, days)) for t in engine.UNIVERSE}, index=idx)


RECIPE = {"name": "Trend", "hypothesis": "trends persist", "universe": ["SPY", "QQQ", "TLT", "GLD"],
          "signals": [{"type": "trend", "params": {"days": 50.0}, "weight": 1.0}], "regime_filter": False,
          "regime_days": None, "sizing": "equal", "target_vol": None, "max_leverage": 1.0, "rebalance": "D",
          "allow_short": False}


def test_paper_desk_runs_the_recipe_as_coded_and_asks_marco_to_graduate(monkeypatch):
    sent = []
    monkeypatch.setattr("mackie.notify.notify", lambda title, msg, **kw: sent.append((title, kw)))
    store, close = MemoryStore(verbose=False), closes()
    trial = {"id": 7, "name": "Trend 50", "hypothesis": "h", "recipe": RECIPE, "validation": {"sharpe": 0.9},
             "holdout": {"sharpe": 0.8, "spy_sharpe": 0.6}}
    item = paper.add(store, trial)
    assert paper.add(store, trial)["id"] == item["id"] and len(paper.strategies(store)) == 1
    assert item["status"] == "paper" and item["kind"] == "swing"

    # Started two months ago: scored, not ready (swing needs 6 months)
    today = date.today()
    items = paper.strategies(store)
    items[0]["started"] = (today - timedelta(days=62)).isoformat()
    paper._save(store, items)
    assert paper.update(store, settings(), close, today) == []
    s = paper.strategies(store)[0]
    st = s["stats"]
    assert s["months"] == 2 and st["days"] > 30 and st["trades"] > 0 and st["band"]["low"] < st["band"]["high"]
    assert st["in_range"] in (True, False) and st["holdings"] and st["equity"][-1][1] > 0
    net, _ = engine.returns(RECIPE, close, cost=paper.PAPER_COST)  # the same engine, the same numbers
    fwd = net[net.index > pd.Timestamp(s["started"])]
    assert st["growth"] == pytest.approx(float((1 + fwd).prod() - 1))

    # Six months and enough trades: waits for marco, with Approve / Decline buttons
    items = paper.strategies(store)
    items[0]["started"] = (today - timedelta(days=190)).isoformat()
    paper._save(store, items)
    changed = paper.update(store, settings(graduate_trades_swing=5), close, today)
    assert [c[1] for c in changed] == ["awaiting"]
    title, kw = sent[-1]
    assert title.startswith("Ready to graduate") and kw["buttons"] == [[("Approve", "grad-yes:1"), ("Decline", "grad-no:1")]]
    assert "The backtest expected" in kw["detail"] and "small size first" in kw["detail"]
    assert paper.decide(store, 1, True)["strategy"]["status"] == "graduated"
    assert not paper.decide(store, 1, False)["ok"]  # already decided
    assert paper.pipeline(store)["graduated"] == 1


def test_paper_desk_retires_a_strategy_that_falls_far_more_than_its_backtest(monkeypatch):
    monkeypatch.setattr("mackie.notify.notify", lambda *a, **k: None)
    store = MemoryStore(verbose=False)
    close = closes(seed=1)
    close.loc[close.index[-5:], ["SPY", "QQQ", "TLT", "GLD"]] *= 0.35  # a 65% overnight fall on paper
    paper.add(store, {"id": 1, "name": "Long everything", "recipe": {**RECIPE, "signals": [
        {"type": "trend", "params": {"days": 400.0}, "weight": 1.0}]}})
    items = paper.strategies(store)
    items[0]["started"] = (date.today() - timedelta(days=90)).isoformat()
    paper._save(store, items)
    changed = paper.update(store, settings(), close)
    assert [c[1] for c in changed] == ["retired"] and "worst backtest drop" in changed[0][0]["reason"]


def test_research_winners_go_to_the_paper_desk_not_to_claude():
    from mackie.agent.desk import save_playbook

    store = MemoryStore(verbose=False)
    save_playbook(store, [{"id": 1, "status": "active", "desk": "stocks", "source": "research", "name": "R"},
                          {"id": 2, "status": "active", "desk": "stocks", "source": "chat", "name": "C"}])
    assert [p["name"] for p in active_playbook(store)] == ["C"]


def test_agreed_limits_replace_looser_saved_settings_once():
    store = MemoryStore(verbose=False)
    store.set_state("settings", {"max_drawdown": 0.15, "risk_per_trade": 0.02, "daily_loss_limit": 0.02})
    assert len(worker.agreed_limits(store)) == 2
    live = settings().with_overrides(store)
    assert live.max_drawdown == 0.07 and live.risk_per_trade == 0.01 and live.daily_loss_limit == 0.02
    store.set_state("settings", {**store.get_state("settings"), "max_drawdown": 0.1})  # marco loosens it later
    assert worker.agreed_limits(store) == [] and settings().with_overrides(store).max_drawdown == 0.1
    assert Settings().research_per_day == 100 and not Settings().improve_near_misses
    old = MemoryStore(verbose=False)
    old.set_state("settings", {"limits_agreed": "2026-11-18", "research_300": True, "research_per_day": 300, "max_drawdown": 0.2})
    assert worker.agreed_limits(old) == []
    assert worker.research_100(old) == ["Strategies tested per day: 300 to 100 (asked by marco)"]
    old.set_state("settings", {**old.get_state("settings"), "research_per_day": 200})  # marco raises it later
    assert worker.research_100(old) == [] and settings().with_overrides(old).research_per_day == 200
    assert settings().with_overrides(old).max_drawdown == 0.2  # limits already applied once are left alone
    assert Settings().max_drawdown == 0.07


def test_page_telegram_and_settings_know_the_paper_desk(monkeypatch):
    from fastapi.testclient import TestClient

    from mackie.web.api import create_app

    monkeypatch.setenv("DASHBOARD_PASSWORD", "")
    monkeypatch.setenv("RUN_WORKER", "false")
    store = MemoryStore(verbose=False)
    paper.add(store, {"id": 3, "name": "Trend 50", "recipe": RECIPE})
    items = paper.strategies(store)
    items[0]["status"] = "awaiting"
    paper._save(store, items)
    client = TestClient(create_app(settings(), store, FakeBroker()))
    page = client.get("/api/claude").json()
    assert page["paper"]["strategies"][0]["months_needed"] == 2 and page["paper"]["pipeline"]["awaiting"] == 1
    assert client.post("/api/paper/1", json={"approve": False, "note": ""}).json()["strategy"]["status"] == "declined"
    assert client.post("/api/paper/1", json={"approve": True, "note": ""}).status_code == 409
    s = client.put("/api/settings", json={"graduate_months_day": 4}).json()
    assert s["values"]["graduate_months_day"] == 4 and "crypto" not in s["connections"]

    calls = []
    monkeypatch.setattr(telegram, "call", lambda method, token=None, **p: calls.append((method, p)) or {"ok": True})
    store.set_state("telegram", {"chat_id": 5})
    bot = telegram.Bot(settings(), FakeBroker(), store, "secret", token="t")
    bot.handle({"message": {"chat": {"id": 5}, "text": "/pipeline"}})
    assert "Paper desk: 0 running, 0 waiting for your decision" in calls[-1][1]["text"]
    paper.add(store, {"id": 4, "name": "Second", "recipe": RECIPE})
    items = paper.strategies(store)
    items[1]["status"] = "awaiting"
    paper._save(store, items)
    bot.handle({"callback_query": {"id": "q", "data": "grad-yes:2", "message": {"chat": {"id": 5}}}})
    assert calls[-1][1]["text"].startswith("Approved: Second") and paper.strategies(store)[1]["status"] == "graduated"
