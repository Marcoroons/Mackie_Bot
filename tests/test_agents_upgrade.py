"""Claude asking for limit changes, winners improved on opportunity, and the Research page, without real APIs."""
from datetime import date, timedelta
from types import SimpleNamespace

from daytrade_fakes import FakeClaude, text, tool
from fakes import FakeBroker
from test_agent import closes as stock_closes
from test_desks import FakeBatches
from test_gates import RECIPE, settings

from mackie import limits, paper, telegram
from mackie.agent import trader
from mackie.research import factory, optimise
from mackie.store import MemoryStore


def test_claude_can_ask_for_a_limit_change_but_only_marco_changes_it(monkeypatch):
    sent = []
    monkeypatch.setattr("mackie.notify.notify", lambda title, msg, **kw: sent.append((title, kw)))
    store, s = MemoryStore(verbose=False), settings()
    assert not limits.propose(store, s, "daily_loss_limit", 0.5, "why")["ok"]  # outside the Settings page's range
    assert not limits.propose(store, s, "trading_enabled", 1, "why")["ok"]     # not a limit
    assert not limits.propose(store, s, "daily_loss_limit", 0.02, "why")["ok"]  # already that

    # The stocks desk asks through its tool during a run; nothing changes yet
    fake = FakeClaude([[tool("propose_limit_change", {"limit": "daily_loss_limit", "value": 0.03,
                                                      "reason": "halted twice by 11am this week"})],
                       [text("Asked marco to raise the daily loss stop.")]])
    trader.ClaudeTrader(settings(approval_mode="auto"), FakeBroker(closes=stock_closes()), store, fake).run("review")
    assert any(t["name"] == "propose_limit_change" for t in fake.requests[0]["tools"])
    [p] = limits.pending(store)
    assert p["by"] == "stocks desk" and p["current"] == 0.02 and p["value"] == 0.03
    assert sent[-1][1]["buttons"] == [[("Approve", f"limit-yes:{p['id']}"), ("Decline", f"limit-no:{p['id']}")]]
    assert settings().with_overrides(store).daily_loss_limit == 0.02

    # marco approves on Telegram: the saved settings change, with a history line
    calls = []
    monkeypatch.setattr(telegram, "call", lambda method, token=None, **kw: calls.append((method, kw)) or {"ok": True})
    store.set_state("telegram", {"chat_id": 5})
    bot = telegram.Bot(settings(), FakeBroker(), store, "secret", token="t")
    bot.handle({"callback_query": {"id": "q", "data": f"limit-yes:{p['id']}", "message": {"chat": {"id": 5}}}})
    assert calls[-1][1]["text"].startswith("Approved") and settings().with_overrides(store).daily_loss_limit == 0.03
    assert "approved by marco on Telegram" in store.get_state("settings")["history"][-1]["changes"][0]
    assert not limits.decide(store, p["id"], True)["ok"]  # already decided

    # A declined change can't be asked for again for a week
    second = limits.propose(store, settings().with_overrides(store), "max_trades_per_day", 14.4, "busy days")
    assert second["ok"] and limits.pending(store)[0]["value"] == 14
    limits.decide(store, second["id"], False)
    again = limits.propose(store, s, "max_trades_per_day", 15, "still busy")
    assert not again["ok"] and "declined" in again["why"]


def winner(store, name, sharpe, **extra):
    return store.insert("research_trials", {"name": name, "status": "promoted", "recipe": RECIPE, "hypothesis": "h",
                                            "train": {"sharpe": sharpe}, "validation": {"sharpe": sharpe, "spy_sharpe": 0.6},
                                            "dsr": 0.97, **extra})


def test_winners_get_improved_on_opportunity_not_only_failures(monkeypatch):
    monkeypatch.setattr("mackie.notify.notify", lambda *a, **k: None)
    store = MemoryStore(verbose=False)
    lagging, fine = winner(store, "Lagging on paper", 0.9), winner(store, "Doing fine", 1.1)
    paper.add(store, lagging)
    items = paper.strategies(store)
    items[0]["stats"] = {"days": 60, "growth": 0.01, "spy_growth": 0.03, "band": {"low": -0.02, "high": 0.10}}
    paper._save(store, items)
    trials = store.rows("research_trials")
    today = date(2026, 11, 19)
    picks = optimise.opportunities(store, trials, 10, today=today)
    assert [t["name"] for t, _ in picks] == ["Lagging on paper", "Doing fine"]  # paper trouble first
    assert "bottom half" in picks[0][1] and "routine" in picks[1][1]

    optimise.mark_looked(store, [fine, lagging], today)
    assert optimise.opportunities(store, trials, 10, today=today + timedelta(days=3)) == []
    later = optimise.opportunities(store, trials, 10, today=today + timedelta(days=8))
    assert [t["name"] for t, _ in later] == ["Lagging on paper"]  # lagging: looked at again weekly
    assert len(optimise.opportunities(store, trials, 10, today=today + timedelta(days=31))) == 2  # routine: monthly

    # The bar for a better version: every rule again, and 10% more validation Sharpe than the original
    assert optimise.is_upgrade({"validation": {"sharpe": 1.0}}, {"validation": {"sharpe": 0.9}})
    assert not optimise.is_upgrade({"validation": {"sharpe": 0.95}}, {"validation": {"sharpe": 0.9}})

    # Claude gets an "improve these winners" request with the reason for each
    fresh = MemoryStore(verbose=False)
    winner(fresh, "Doing fine", 1.1)
    batches = FakeBatches([])
    factory.submit(fresh, settings(research_per_day=300), SimpleNamespace(messages=SimpleNamespace(batches=batches)))
    reqs = batches.created[0]
    ask = next(r for r in reqs if r["custom_id"] == "improve-w-0")["params"]["messages"][0]["content"]
    assert "passed every test" in ask and "routine monthly look" in ask and len(reqs) == 30
    assert fresh.get_state(factory.STATE)["parents"]["Doing fine"] == 1
    assert optimise.opportunities(fresh, fresh.rows("research_trials"), 10) == []  # marked as looked at


def test_research_page_lists_every_strategy_and_paper_desk_draws_against_spy(monkeypatch):
    from fastapi.testclient import TestClient

    from mackie.web.api import create_app
    from test_gates import closes

    monkeypatch.setenv("DASHBOARD_PASSWORD", "")
    monkeypatch.setenv("RUN_WORKER", "false")
    monkeypatch.setattr("mackie.notify.notify", lambda *a, **k: None)
    store = MemoryStore(verbose=False)
    w = winner(store, "Trend winner", 1.1, holdout={"sharpe": 0.8, "spy_sharpe": 0.6})
    store.insert("research_trials", {"name": "Close miss", "status": "tested", "recipe": RECIPE, "dsr": 0.4,
                                     "validation": {"sharpe": 0.58, "spy_sharpe": 0.6}})
    store.insert("research_trials", {"name": "Trend winner v2", "status": "not_better", "failed_at": "upgrade",
                                     "parent_id": w["id"], "recipe": RECIPE, "validation": {"sharpe": 1.12, "spy_sharpe": 0.6}})
    store.insert("research_trials", {"name": "Day idea", "status": "tested", "dsr": 0.1,
                                     "recipe": {"engine": "day", "entry": "gap_fade", "params": {}, "markets": ["SPY"]},
                                     "validation": {"sharpe": 0.2, "spy_sharpe": 0.6, "trades": 80}})
    paper.add(store, w)
    items = paper.strategies(store)
    items[0]["started"] = (date.today() - timedelta(days=55)).isoformat()  # under the 2 months a swing strategy needs
    paper._save(store, items)
    paper.update(store, settings(), closes())
    st = paper.strategies(store)[0]["stats"]
    assert len(st["spy_equity"]) == len(st["equity"]) > 30 and st["spy_growth"] is not None
    mc = st["monte_carlo"]  # the backtest reshuffled over the same paper days: a range and a retire line
    assert mc["low"] < mc["high"] and mc["rare_drop"] < 0 and st["fan_low"][-1][0] == st["equity"][-1][0]

    client = TestClient(create_app(settings(), store, FakeBroker()))
    page = client.get("/api/research").json()
    assert page["counts"] == {"all": 4, "swing": 3, "day": 1, "promoted": 1, "near": 1, "improved": 1}
    assert [x["name"] for x in page["items"]][:2] == ["Trend winner v2", "Trend winner"]
    assert client.get("/api/research?kind=day").json()["items"][0]["name"] == "Day idea"
    near = client.get("/api/research?status=near").json()["items"]
    assert [x["name"] for x in near] == ["Close miss"] and near[0]["near"]
    d = client.get(f"/api/research/{w['id']}").json()
    assert d["paper"]["status"] == "paper" and d["scores"]["holdout"]["sharpe"] == 0.8 and d["rank"]["of"] == 3
    assert d["children"][0]["why"].startswith("it passed every test but wasn't 10% better")
    assert "Rebalance daily" in d["rules"]
    assert client.get("/api/research/999").status_code == 404
    claude = client.get("/api/claude").json()
    assert claude["paper"]["strategies"][0]["spy_equity"] and claude["limit_proposals"] == []
