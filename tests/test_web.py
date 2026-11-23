import os
import time
from datetime import timedelta

import pytest
from daytrade_fakes import FakeClaude, text, tool
from fakes import FakeBroker
from fastapi.testclient import TestClient

from mackie.config import Settings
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
    store.insert("orders", {"submitted_at": t, "bot": "claude", "symbol": "QQQ", "side": "buy", "qty": 12,
                            "status": "filled", "reason": "breakout"})
    store.insert("orders", {"submitted_at": t, "bot": "claude", "symbol": "TSLA", "side": "buy",
                            "status": "rejected_by_risk", "reason": "daily loss limit"})
    fake = FakeClaude([])
    settings = Settings(alpaca_key="k", alpaca_secret="s", anthropic_key="a", supabase_url=None, supabase_key=None)
    app = create_app(settings, store, FakeBroker(), claude_client=fake)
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
    assert h["trades_today"] == 1 and h["trades"][0]["what"] == "12 QQQ" and h["trades"][0]["bot"] == "Claude"
    assert "bots" not in h and h["trader"]["share"] == 1.0
    assert h["money"]["rows"][0]["key"] == "claude"  # where the money comes from


def test_lab_is_gone(setup):
    client, _, _ = setup
    for path in ("/api/lab", "/api/catalog", "/api/strategies/1"):
        assert client.get(path).status_code == 404
    assert client.post("/api/lab/messages", json={"text": "hi"}).status_code in (404, 405)
    assert set(client.get("/api/strategies").json()) == {"paper"}


def test_ideas_box(setup):
    client, store, _ = setup
    assert client.post("/api/ideas", json={"text": "  "}).status_code == 422
    out = client.post("/api/ideas", json={"text": "Buy the dip in QQQ after three red days"}).json()
    assert out["ideas"][0]["text"] == "Buy the dip in QQQ after three red days" and out["ideas"][0]["status"] == "waiting"
    client.post("/api/ideas", json={"text": "Second idea"})
    assert [i["text"] for i in client.get("/api/ideas").json()["ideas"]] == ["Second idea",
                                                                             "Buy the dip in QQQ after three red days"]
    assert store.get_state("research_ideas")["items"][0]["id"] == 1


def test_settings_change_what_the_bots_use(setup):
    client, store, _ = setup
    s = client.get("/api/settings").json()
    assert s["values"]["trading_enabled"] is True and s["connections"]["alpaca"]["ok"]
    assert client.put("/api/settings", json={"daily_loss_limit": 0.5}).status_code == 422
    s = client.put("/api/settings", json={"trading_enabled": False, "risk_per_trade": 0.005}).json()
    assert s["values"] == {**s["values"], "trading_enabled": False, "risk_per_trade": 0.005}
    live = Settings().with_overrides(store)
    assert live.trading_enabled is False and live.risk_per_trade == 0.005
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
    assert c["scoreboard"] is None
    store.set_state("claude_scoreboard", {"start": "2026-11-21", "end": "2027-02-21", "growth": 0.02, "spy_growth": 0.01})
    assert client.get("/api/claude").json()["scoreboard"]["end"] == "2027-02-21"
    assert c["spend"]["today"] == 0.12 and c["lessons"][0]["text"].startswith("Wait")
    assert client.get("/api/home").json()["trader"]["last"]["summary"] == "Bought NVDA on strength."
    titles = [i["title"] for i in client.get("/api/activity").json()["items"]]
    assert "Claude checked the market" in titles
    assert client.put("/api/settings", json={"trader_mode": "robot"}).status_code == 422
    s = client.put("/api/settings", json={"trader_mode": "share", "max_trades_per_day": 5, "agent_daily_spend": 2}).json()
    assert s["values"]["trader_mode"] == "share" and s["values"]["max_trades_per_day"] == 5
    assert "Who trades: Claude trades the whole account to Claude trades 60%, the rest stays in cash" in s["history"][-1]["changes"]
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


# Home's "System health" and "Risk right now" panels (mackie/web/status.py, /api/status)

def status_of(store, broker=None, **changes):
    """/api/status from an app on this store with Supabase "connected" (the fixture's has none)."""
    settings = Settings(**{"alpaca_key": "k", "alpaca_secret": "s", "anthropic_key": "a",
                           "supabase_url": "https://x.supabase.co", "supabase_key": "k", **changes})
    client = TestClient(create_app(settings, store, broker))
    token = client.post("/api/login", json={"password": os.environ["DASHBOARD_PASSWORD"]}).json()["token"]
    out = client.get("/api/status", headers={"Authorization": f"Bearer {token}"})
    assert out.status_code == 200
    out = out.json()
    return {r["key"]: r for r in out["health"]["rows"]}, {r["key"]: r for r in out["risk"]["lines"]}, out


@pytest.fixture
def open_app(monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", "")
    monkeypatch.setenv("RUN_WORKER", "false")
    return MemoryStore(verbose=False), now()


def healthy(store, t):
    store.set_state("worker", {"heartbeat": t.isoformat(), "started": (t - timedelta(hours=2)).isoformat(),
                               "commit": "abc1234def5678"})
    store.set_state("research_factory", {"last": {"ts": (t - timedelta(hours=8)).isoformat(), "tested": 300, "promoted": 2}})


def test_health_panel_when_everything_runs(open_app):
    store, t = open_app
    healthy(store, t)
    store.insert("agent_runs", {"ts": t, "kind": "check", "status": "ok", "cost": 0.75})
    store.insert("agent_runs", {"ts": t - timedelta(days=40), "kind": "check", "status": "ok", "cost": 9.0})  # last month
    store.insert("research_rounds", {"ts": t, "notes": "n", "cost": 0.6})
    rows, _, out = status_of(store)
    assert out["health"]["state"] == "ok" and [r["state"] for r in rows.values()] == ["ok"] * 5
    assert list(rows) == ["worker", "research", "version", "database", "spend"]
    assert rows["worker"]["text"] == "Running. It last checked in just now."
    assert "300 strategies tested, 2 passed every test" in rows["research"]["text"]
    assert "abc1234" in rows["version"]["text"] and "abc1234d" not in rows["version"]["text"]
    assert "$1.35 so far in" in rows["spend"]["text"] and "Today: $0.75 of the $5.00" in rows["spend"]["text"]
    assert "$0.75 trading desk and chat, $0.60 nightly research" in rows["spend"]["text"]


def test_health_panel_is_red_exactly_when_the_watchdog_alarms(open_app):
    from mackie import watchdog

    store, t = open_app
    store.set_state("worker", {"heartbeat": (t - timedelta(hours=3)).isoformat(), "commit": "old1234567"})
    store.set_state("research_factory", {"last": {"ts": (t - timedelta(days=3)).isoformat(), "tested": 5},
                                         "batch_id": "b1", "submitted": (t - timedelta(hours=20)).isoformat(),
                                         "collect_error": "APIError: no 'checks' column"})
    store.set_state("schema", {"missing": ["research_trials.checks"]})
    store.set_state("watchdog", {"open": {"old_code": {"sent": t.isoformat(), "since": (t - timedelta(hours=5)).isoformat()}}})
    rows, _, out = status_of(store)
    alarms = watchdog.problems(store)
    assert set(alarms) == {"worker_down", "research_stale", "schema"} and out["health"]["state"] == "bad"
    for key, alarm in (("worker", "worker_down"), ("research", "research_stale"), ("database", "schema")):
        assert rows[key]["state"] == "bad" and rows[key]["text"] == alarms[alarm]  # the alarm's own words
    assert rows["version"]["state"] == "bad" and "old code (old1234)" in rows["version"]["text"]
    assert "waiting for 5 hours" in rows["version"]["text"] and rows["spend"]["state"] == "ok"
    healthy(store, t)  # each one fixed: green again
    store.set_state("schema", {"missing": []})
    store.set_state("watchdog", {"open": {}})
    rows, _, out = status_of(store)
    assert watchdog.problems(store) == {} and out["health"]["state"] == "ok"
    assert {r["state"] for r in rows.values()} == {"ok"}


def test_health_panel_amber_states(open_app):
    store, t = open_app
    waiting = {"last": {"ts": (t - timedelta(hours=8)).isoformat(), "tested": 300, "promoted": 0}, "batch_id": "b2",
               "submitted": (t - timedelta(hours=1)).isoformat()}
    store.set_state("worker", {"heartbeat": (t - timedelta(minutes=12)).isoformat(), "commit": "abc1234def"})
    store.set_state("research_factory", {**waiting, "collect_error": "ConnectionError: Yahoo is down"})
    store.insert("agent_runs", {"ts": t, "kind": "chat", "status": "ok", "cost": 5.5})
    rows, _, out = status_of(store, supabase_url=None)
    assert out["health"]["state"] == "warn" and rows["version"]["state"] == "ok"
    assert rows["worker"]["state"] == "warn" and "12 minutes ago" in rows["worker"]["text"]
    assert rows["research"]["state"] == "warn" and "Yahoo is down" in rows["research"]["text"]
    assert rows["database"]["state"] == "warn" and "nothing is saved" in rows["database"]["text"]
    assert rows["spend"]["state"] == "warn" and rows["spend"]["text"].startswith("Claude has used today's budget")
    store.set_state("research_factory", waiting)
    rows, _, _ = status_of(store)
    assert rows["research"]["state"] == "ok" and "The next batch is with Claude (sent 60 minutes ago)" in rows["research"]["text"]


def test_status_and_home_work_on_a_fresh_install(open_app):
    store, _ = open_app  # nothing saved, no Alpaca keys, no Claude key
    client = TestClient(create_app(Settings(alpaca_key=None, alpaca_secret=None, anthropic_key=None, supabase_url=None,
                                            supabase_key=None), store))
    assert client.get("/api/home").json()["empty"] is True
    out = client.get("/api/status").json()
    rows, lines = {r["key"]: r for r in out["health"]["rows"]}, {r["key"]: r for r in out["risk"]["lines"]}
    assert rows["worker"]["state"] == "bad" and "never checked in" in rows["worker"]["text"]
    assert rows["research"]["state"] == "idle" and rows["version"]["state"] == "idle"
    assert rows["spend"]["state"] == "ok" and "$0.00 so far" in rows["spend"]["text"]
    assert list(lines) == ["drawdown", "daily_loss", "invested", "net", "largest", "spy"]
    assert all(not x["available"] and x["text"].startswith("Alpaca couldn't be reached and no account value")
               for k, x in lines.items() if k != "spy")
    assert lines["spy"]["text"].startswith("Needs 20 more trading days") and out["risk"]["halted"] is None


def test_status_survives_state_it_cannot_read(open_app):
    store, t = open_app
    store.set_state("worker", {"heartbeat": "2026-11-20T10:00:00"})  # no time zone: the watchdog can't compare it
    store.insert("agent_runs", {"ts": t, "cost": None})
    store.insert("equity_snapshots", {"ts": t, "equity": None, "last_equity": None, "spy_price": None})
    rows, lines, _ = status_of(store, FakeBroker(equity=0.0, last_equity=0.0))
    assert rows["worker"]["state"] == "idle" and rows["worker"]["text"].startswith("Not available right now")
    assert rows["spend"]["state"] == "ok" and not lines["drawdown"]["available"]


def test_risk_panel_against_the_limits(setup):
    client, store, _ = setup  # snapshots up to $102,340: the account's highest value
    assert TestClient(client.app).get("/api/status").status_code == 401  # behind the login like every other page
    broker = FakeBroker(equity=95_000.0, last_equity=96_000.0)
    broker._fill("NVDA", 200, 100.0)
    broker._fill("TSLA", -50, 100.0)
    _, lines, out = status_of(store, broker)
    assert out["risk"]["source"]["from"] == "alpaca" and "max drawdown hit" in out["risk"]["halted"]
    d = lines["drawdown"]
    assert d["value"] == pytest.approx(1 - 95_000 / 102_340) and d["limit"] == 0.07 and d["state"] == "bad"
    assert d["text"] == "Down 7.2% from the account's highest value ($102,340). New trades stop at 7%."
    loss = lines["daily_loss"]
    assert loss["used"] == pytest.approx(0.5208, abs=1e-4) and loss["state"] == "ok" and "52% of today's 2% loss" in loss["text"]
    assert lines["invested"]["value"] == pytest.approx(25_000 / 95_000) and lines["invested"]["limit"] == 1.0
    assert "21.1% long, 5.3% short" in lines["invested"]["text"] and lines["invested"]["state"] == "ok"
    assert lines["net"]["value"] == pytest.approx(15_000 / 95_000)
    big = lines["largest"]
    assert big["value"] == pytest.approx(20_000 / 95_000) and big["limit"] == 0.2 and big["state"] == "bad"
    assert big["text"].startswith("NVDA is 21.1% of the account. The most allowed in one position is 20%")
    store.set_state("strategy_book", {"positions": {"NVDA": {"qty": 200, "price": 100.0}}})
    _, lines, _ = status_of(store, broker)  # an approved strategy's holding isn't held to the one-position cap
    assert lines["largest"]["state"] == "ok" and "held by the approved strategies" in lines["largest"]["text"]
    store.set_state("market_stress", {"level": "stressed"})
    store.set_state("settings", {"stress_exposure": 0.25})
    _, lines, _ = status_of(store, broker)  # the cap in force while the market is stressed, not just the setting
    assert lines["invested"]["limit"] == 0.25 and lines["invested"]["state"] == "bad"
    assert "cut from 100%" in lines["invested"]["text"]


def test_risk_panel_without_alpaca_uses_the_last_saved_account(setup):
    client, store, _ = setup

    class Down(FakeBroker):
        def account(self):
            raise ConnectionError("Alpaca timed out")

    t = now()
    store.insert("position_snapshots", {"ts": t - timedelta(hours=3), "symbol": "QQQ", "qty": 10, "market_value": 5_000.0})
    _, lines, out = status_of(store, Down())
    assert out["risk"]["source"]["from"] == "saved" and out["risk"]["halted"] is None
    assert lines["drawdown"]["text"].startswith("At its highest value ($102,340)")
    assert lines["daily_loss"]["text"].startswith("Up 1.33% today") and lines["daily_loss"]["value"] == 0
    assert lines["invested"]["text"].startswith("Nothing is invested")  # QQQ was sold: no positions at the last snapshot
    assert client.get("/api/home").json()["open_positions"] == 0
    snap = store.insert("equity_snapshots", {"ts": t + timedelta(seconds=1), "equity": 100_000, "last_equity": 102_340})
    store.insert("position_snapshots", {"ts": snap["ts"], "symbol": "SPY", "qty": -40, "market_value": -20_000.0})
    _, lines, out = status_of(store, Down())
    assert lines["net"]["value"] == pytest.approx(-0.2) and "net short" in lines["net"]["text"]
    assert lines["largest"]["text"].startswith("SPY is 20% of the account")
    home = client.get("/api/home").json()
    assert home["open_positions"] == 1 and lines["daily_loss"]["state"] == "bad"
    assert lines["daily_loss"]["used"] == pytest.approx(home["risk_used"], abs=1e-4)  # the same sum as Home's tile
    assert "daily loss limit hit" in out["risk"]["halted"]


def weekdays_back(n, t):
    out, day = [], t.replace(hour=15, minute=0, second=0, microsecond=0) - timedelta(days=1)
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day)
        day -= timedelta(days=1)
    return list(reversed(out))


def test_moves_with_spy_needs_twenty_days_then_gives_a_number():
    from mackie.web import cache, status

    s, t = Settings(alpaca_key="k", alpaca_secret="s"), now()
    store = MemoryStore(verbose=False)
    equity, spy = 100_000.0, 500.0
    for i, day in enumerate(weekdays_back(31, t)):
        move = 0.01 if i % 3 else -0.012
        spy, equity = spy * (1 + move), equity * (1 + 0.5 * move)  # the account moves half as much as SPY
        store.insert("equity_snapshots", {"ts": day - timedelta(hours=1), "equity": equity * 0.999, "spy_price": spy * 0.998})
        store.insert("equity_snapshots", {"ts": day, "equity": equity, "spy_price": spy})
        if day.weekday() == 4:  # weekend snapshots (the market is closed) don't count as days
            store.insert("equity_snapshots", {"ts": day + timedelta(days=1), "equity": equity * 1.001, "spy_price": spy * 1.001})
        if i == 5:
            line = status.risk(store, s)["lines"][-1]
            assert line["key"] == "spy" and not line["available"] and line["days"] == 5
            assert line["text"] == ("Needs 15 more trading days of account history before this can be worked out "
                                    "(it has 5 of 20).")
            cache.clear(store)
    line = status.risk(store, s)["lines"][-1]
    assert line["available"] and line["value"] == pytest.approx(0.5, abs=0.01) and line["days"] == 30
    assert line["text"] == ("The account follows SPY closely: when SPY moved 1%, the account moved about 0.50% the same "
                            "way (last 30 trading days).")
