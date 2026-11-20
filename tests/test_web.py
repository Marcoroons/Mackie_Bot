import time
from datetime import timedelta

import pytest
from daytrade_fakes import FakeClaude, fake_alpaca_bars, text, tool
from fakes import FakeBroker
from fastapi.testclient import TestClient

from mackie.config import Settings
from mackie.daytrade.data import MarketData
from mackie.store import MemoryStore, now
from mackie.web.api import create_app


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "secret")
    monkeypatch.setenv("RUN_WORKER", "false")
    store = MemoryStore(verbose=False)
    t = now()
    for i, (eq, spy) in enumerate([(100_000, 500), (101_000, 502), (102_340, 505)]):
        store.insert("equity_snapshots", {"ts": t - timedelta(days=2 - i), "equity": eq, "last_equity": 101_000,
                                          "spy_price": spy})
    store.insert("orders", {"submitted_at": t, "bot": "intraday", "symbol": "QQQ", "side": "buy", "qty": 12,
                            "status": "filled", "reason": "breakout"})
    store.insert("orders", {"submitted_at": t, "bot": "news", "symbol": "TSLA", "side": "buy",
                            "status": "rejected_by_risk", "reason": "daily loss limit"})
    store.insert("bot_runs", {"started_at": t, "status": "ok"})
    fake = FakeClaude([[text("Testing your idea."), tool("run_backtest", {"strategy": {
        "name": "Dip buyer", "entry": "rsi_reversion", "markets": ["QQQ"], "start": "2023-01-01"}})],
        [tool("decline_suggestion", {"suggestion": "buy dips", "reason": "loses after costs"})],
        [text("I declined it: it loses after costs.")]])
    settings = Settings(alpaca_key="k", alpaca_secret="s", anthropic_key="a", supabase_url=None, supabase_key=None)
    app = create_app(settings, store, FakeBroker(), MarketData("k", "s", fetch=fake_alpaca_bars), coach_client=fake)
    client = TestClient(app)
    token = client.post("/api/login", json={"password": "secret"}).json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"
    return client, store, fake


def wait(client, job):
    for _ in range(200):
        j = client.get(f"/api/jobs/{job}").json()
        if j["status"] != "running":
            return j
        time.sleep(0.05)
    raise AssertionError("job never finished")


def test_password_and_home(setup):
    client, store, _ = setup
    assert TestClient(client.app).post("/api/login", json={"password": "nope"}).status_code == 401
    assert TestClient(client.app).get("/api/home").status_code == 401
    h = client.get("/api/home?period=1W").json()
    assert h["value"] == 102_340 and h["spy_value"] == pytest.approx(101_000)
    assert h["trades_today"] == 1 and h["trades"][0]["what"] == "12 QQQ"
    assert [b["name"] for b in h["bots"]] == ["Minute trader", "Weekly rotation", "News reader"]


def test_strategies_backtest_and_versions(setup):
    client, _, _ = setup
    s = client.get("/api/strategies").json()
    assert len(s["bots"]) == 3 and len(s["daytrade"]) == 3
    sid = s["daytrade"][0]["id"]
    job = wait(client, client.post(f"/api/strategies/{sid}/backtest", json={}).json()["job"])
    assert job["status"] == "done", job
    r = job["result"]
    assert r["exam_starts"] and r["curve"] and set(r["by_market"]) <= {"QQQ", "IWM", "DIA"} and r["trades"]
    assert client.get("/api/strategies").json()["daytrade"][0]["last_result"]["all"]["sharpe"] is not None

    spec = client.get(f"/api/strategies/{sid}").json()["spec"]
    bad = client.put(f"/api/strategies/{sid}", json={"spec": {**spec, "markets": ["BTC"]}})
    assert bad.status_code == 422
    saved = client.put(f"/api/strategies/{sid}", json={"spec": {**spec, "name": "ORB 2"}, "note": "rename"}).json()
    assert saved["name"] == "ORB 2" and len(saved["versions"]) == 2
    back = client.post(f"/api/strategies/{sid}/restore", json={"version": 1}).json()
    assert back["name"] == "Opening range breakout" and len(back["versions"]) == 3
    assert client.get("/api/catalog").json()["entries"]["gap_fade"]["settings"]["gap_pct"]["low"] == 0.1


def test_lab_chat_cards(setup):
    client, _, fake = setup
    job = wait(client, client.post("/api/lab/messages", json={"text": "buy dips on QQQ"}).json()["job"])
    assert job["status"] == "done" and "declined" in job["result"]["reply"]
    assert any(e["kind"] == "declined" for e in job["events"])
    lab = client.get("/api/lab").json()
    kinds = [i.get("kind") or i["role"] for i in lab["items"]]
    assert kinds == ["me", "claude", "backtest", "declined", "claude"]
    assert lab["declined"][0]["reason"] == "loses after costs"
    assert client.post("/api/lab/reset").json()["ok"] and client.get("/api/lab").json()["items"] == []


def test_settings_change_what_the_bots_use(setup):
    client, store, _ = setup
    s = client.get("/api/settings").json()
    assert s["values"]["trading_enabled"] is True and s["connections"]["alpaca"]["ok"]
    assert client.put("/api/settings", json={"daily_loss_limit": 0.5}).status_code == 422
    s = client.put("/api/settings", json={"trading_enabled": False, "risk_per_trade": 0.005}).json()
    assert s["values"] == {**s["values"], "trading_enabled": False, "risk_per_trade": 0.005}
    live = Settings().with_overrides(store)
    assert live.trading_enabled is False and live.risk_per_trade == 0.005
    assert client.get("/api/home").json()["bots"][0]["status"][0] == "Paused"
    a = client.get("/api/activity?days=7").json()
    titles = [i["title"] for i in a["items"]]
    assert "You changed settings" in titles and "Bought 12 QQQ" in titles and a["summary"]["blocked"] == 1


def test_claude_page_and_who_trades(setup):
    client, store, _ = setup
    store.insert("agent_journal", {"ts": now(), "kind": "plan", "text": "Stay patient."})
    store.insert("agent_journal", {"ts": now(), "kind": "lesson", "text": "Wait for the first 30 minutes."})
    store.insert("agent_runs", {"ts": now(), "kind": "check", "status": "ok", "summary": "Bought NVDA on strength.",
                                "cost": 0.12, "actions": [{"tool": "place_trade", "input": {"symbol": "NVDA"},
                                                           "result": {"done": True}}]})
    c = client.get("/api/claude").json()
    assert c["mode"] == "claude" and c["share"] == 1.0 and c["plan"]["text"] == "Stay patient."
    assert c["spend"]["today"] == 0.12 and c["lessons"][0]["text"].startswith("Wait")
    assert client.get("/api/home").json()["trader"]["last"]["summary"] == "Bought NVDA on strength."
    titles = [i["title"] for i in client.get("/api/activity").json()["items"]]
    assert "Claude checked the market" in titles
    assert client.put("/api/settings", json={"trader_mode": "robot"}).status_code == 422
    s = client.put("/api/settings", json={"trader_mode": "share", "max_trades_per_day": 5, "agent_daily_spend": 2}).json()
    assert s["values"]["trader_mode"] == "share" and s["values"]["max_trades_per_day"] == 5
    assert "Who trades: Claude trades the whole account to Claude 60%, code bots 40%" in s["history"][-1]["changes"]
    assert Settings(anthropic_key="a").with_overrides(store).claude_share == 0.6


def test_instructions_and_approving_a_trade(setup):
    client, store, _ = setup
    assert client.put("/api/claude/instructions", json={"text": " No Tesla. "}).json()["text"] == "No Tesla."
    store.insert("agent_proposals", {"ts": now(), "status": "pending", "symbol": "NVDA", "direction": "long",
                                     "dollars": 5000, "stop_pct": 2, "target_pct": 4, "hold": "swing",
                                     "reason": "trend", "report": "full report", "expires_at": now() + timedelta(minutes=20)})
    c = client.get("/api/claude").json()
    assert c["approval_mode"] == "auto" and c["instructions"]["text"] == "No Tesla."
    pid = c["proposals"][0]["id"]
    assert client.get("/api/home").json()["trader"]["waiting"] == 1
    r = client.post(f"/api/claude/proposals/{pid}", json={"approve": True, "note": "go"}).json()
    assert r["status"] == "approved" and r["result"]["qty"] == 50
    assert client.post(f"/api/claude/proposals/{pid}", json={"approve": False}).status_code == 409
    assert client.put("/api/settings", json={"approval_mode": "ask"}).json()["values"]["approval_mode"] == "ask"


def test_desk_chat_and_playbook(setup):
    client, store, fake = setup
    fake.script[:] = [[tool("save_strategy", {"name": "Gap fade", "rules": "Fade 3% gaps on no news.", "hold": "day",
                                              "why": "Gaps without news often fill."})],
                      [text("Saved Gap fade.")]]
    job = client.post("/api/desk", json={"text": "Let's fade gaps"}).json()["job"]
    assert wait(client, job)["result"]["reply"] == "Saved Gap fade."
    d = client.get("/api/desk").json()
    assert [m["role"] for m in d["messages"]] == ["user", "assistant"] and d["playbook"][0]["status"] == "active"
    assert client.get("/api/claude").json()["playbook"][0]["name"] == "Gap fade"
    assert client.post("/api/playbook/1", json={"status": "paused"}).json()["status"] == "paused"
    assert client.post("/api/playbook/7", json={"status": "paused"}).status_code == 404
    assert client.post("/api/playbook/1", json={"status": "gone"}).status_code == 422
    assert client.post("/api/desk/reset").json()["ok"] and client.get("/api/desk").json()["messages"] == []
    assert "telegram" in client.get("/api/settings").json()["connections"]


def test_research_rule_checks(setup):
    client, store, _ = setup
    r = client.get("/api/research/checks").json()
    assert r["funnel"]["all"]["swing"]["total"] == 0 and r["calibration"] is None and r["shadows"]["running"] == 0


def test_strategies_page_lists_paper_strategies_in_plain_words(setup):
    from mackie import paper
    from test_explain import LOWBETA

    client, store, _ = setup
    store.insert("research_trials", {"name": "lowbeta_breakout", "recipe": LOWBETA, "status": "promoted",
                                     "validation": {"sharpe": 0.9, "spy_sharpe": 0.7}})
    paper.add(store, store.rows("research_trials")[-1])
    [p] = client.get("/api/strategies").json()["paper"]
    assert p["title"] == "lowbeta breakout" and p["plain"]["markets"][0]["ticker"] == "SPY" and p["research"]["sharpe"] == 0.9
