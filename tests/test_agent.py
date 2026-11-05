from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from daytrade_fakes import FakeClaude, text, tool
from fakes import FakeBroker

from mackie.agent import trader
from mackie.config import Settings
from mackie.store import MemoryStore

ET = ZoneInfo("America/New_York")


def settings(**kw):
    return Settings(alpaca_key="k", alpaca_secret="s", anthropic_key="a", supabase_url=None, supabase_key=None, **kw)


def closes():
    idx = pd.bdate_range("2025-01-01", periods=260)
    walk = 100 * np.cumprod(1 + np.random.default_rng(1).normal(0.0005, 0.01, 260))
    return pd.DataFrame({"SPY": walk, "NVDA": walk * 1.1, "GME": walk})


def test_claude_trades_through_the_safety_net():
    store, broker = MemoryStore(verbose=False), FakeBroker(closes=closes())
    fake = FakeClaude([
        [text("Checking."), tool("look_up_prices", {"symbols": ["NVDA", "SPY"]}), tool("find_movers", {}, 2)],
        [tool("write_journal", {"kind": "plan", "text": "Lean long tech."}),
         tool("place_trade", {"symbol": "NVDA", "direction": "long", "dollars": 50_000, "stop_pct": 2,
                              "target_pct": 5, "hold": "swing", "reason": "strong trend", "report": "r"}, 2),
         tool("place_trade", {"symbol": "GME", "direction": "short", "dollars": 5_000, "stop_pct": 3,
                              "target_pct": 6, "hold": "day", "reason": "fade", "report": "r"}, 3)],
        [text("Bought NVDA; GME couldn't be shorted.")]])
    r = trader.ClaudeTrader(settings(approval_mode="auto"), broker, store, fake).run("open")
    assert r["status"] == "ok" and "Bought NVDA" in r["summary"]
    ctx = fake.requests[0]["messages"][0]["content"][0]["text"]
    assert '"your_budget": 100000.0' in ctx and '"run": "open"' in ctx
    # 1% of $100k at a 2% stop allows $50k, but one position is capped at 20% of equity
    bracket = [o for o in broker.orders if o[0] == "bracket"]
    assert bracket == [("bracket", "NVDA", "buy", 200, 98.0, 105.0)]
    orders = store.recent("orders", ts_col="submitted_at")
    assert {o["symbol"]: o["status"] for o in orders} == {"NVDA": "accepted", "GME": "rejected_by_risk"}
    assert store.get_state("claude")["positions"]["NVDA"]["hold"] == "swing"
    assert store.recent("agent_journal")[0]["text"] == "Lean long tech."
    run = store.recent("agent_runs")[0]
    assert run["status"] == "ok" and run["tool_calls"] == 5 and run["cost"] > 0


def test_schedule_spend_cap_and_day_trade_close(monkeypatch):
    store, broker = MemoryStore(verbose=False), FakeBroker(closes=closes())
    s = settings()
    t = datetime(2026, 11, 5, 9, 31, tzinfo=ET)
    assert trader.due(s, store, True, t) == "open"
    store.set_state("claude", {"open_date": "2026-11-05", "last_check": t.isoformat(),
                               "positions": {"QQQ": {"hold": "day"}}})
    assert trader.due(s, store, True, t.replace(minute=45)) is None
    assert trader.due(s, store, True, t.replace(minute=55)) == "check"
    assert trader.due(s, store, False, t.replace(hour=16, minute=5)) == "review"
    assert trader.due(settings(trader_mode="code"), store, True, t) is None

    broker._fill("QQQ", 10)
    assert trader.close_day_trades(s, broker, store, t.replace(hour=15, minute=51)) == ["QQQ"]
    assert "QQQ" not in broker.pos and store.get_state("claude")["positions"] == {}

    store.insert("agent_runs", {"ts": trader.now(), "cost": 6.0})
    assert trader.ClaudeTrader(s, broker, store, FakeClaude([])).run("check")["status"] == "skipped"


def test_review_cannot_trade_and_code_bots_step_aside():
    from fakes import minute_bars

    from mackie.bots import tick

    store, broker = MemoryStore(verbose=False), FakeBroker(closes=closes())
    fake = FakeClaude([[tool("place_trade", {"symbol": "SPY", "direction": "long", "dollars": 1000, "stop_pct": 1,
                                             "target_pct": 2, "hold": "day", "reason": "x"})],
                       [tool("write_journal", {"kind": "lesson", "text": "Don't chase gaps."})], [text("Quiet day.")]])
    r = trader.ClaudeTrader(settings(), broker, store, fake).run("review")
    assert r["actions"][0]["result"]["error"].startswith("the market is closed") and not broker.orders
    assert store.recent("agent_journal")[0]["kind"] == "lesson"

    day = datetime.now(ET).date()
    broker._bars = {"QQQ": minute_bars(day, [102] * 5)}
    assert tick(settings(), broker, store) == "ok"
    assert store.recent("bot_runs", ts_col="started_at")[0]["bots"] == []
    tick(settings(trader_mode="code"), broker, store)
    assert store.recent("bot_runs", ts_col="started_at")[0]["bots"] == ["intraday", "weekly", "news"]


def test_ask_mode_waits_for_marco(monkeypatch):
    sent = []
    monkeypatch.setattr(trader, "notify", lambda title, msg, **kw: sent.append((title, kw.get("buttons"))))
    store, broker = MemoryStore(verbose=False), FakeBroker(closes=closes())
    store.set_state("claude_instructions", {"text": "No shorts this week."})
    trade = {"symbol": "NVDA", "direction": "long", "dollars": 10_000, "stop_pct": 2, "target_pct": 5,
             "hold": "swing", "reason": "trend", "report": "## Plan\nBuy the trend."}
    fake = FakeClaude([[tool("place_trade", trade)], [tool("place_trade", trade, 2)], [text("Asked marco.")]])
    t = trader.ClaudeTrader(settings(approval_mode="ask"), broker, store, fake)
    r = t.run("check")
    assert '"marcos_instructions": "No shorts this week."' in fake.requests[0]["messages"][0]["content"][0]["text"]
    assert r["actions"][0]["result"]["sent_for_approval"] and "already waiting" in r["actions"][1]["result"]["why"]
    p = trader.pending_proposals(store)[0]
    assert not broker.orders and sent == [("Claude has a trade for you",
                                           [[("Approve", f"approve:{p['id']}"), ("Decline", f"decline:{p['id']}")]])]
    assert p["qty"] == 100 and p["report"].startswith("## Plan")

    assert t.decide(p["id"], approve=True)["status"] == "approved"
    assert broker.orders == [("bracket", "NVDA", "buy", 100, 98.0, 105.0)] and len(sent) == 1  # no second alert
    assert t.decide(p["id"], approve=True)["why"] == "already approved"

    store.insert("agent_proposals", {"ts": trader.now(), "status": "pending", "symbol": "AMD",
                                     "expires_at": trader.now() - timedelta(minutes=1)})
    assert trader.pending_proposals(store) == []
    assert [x["status"] for x in trader.proposals(store)][:1] == ["expired"]
