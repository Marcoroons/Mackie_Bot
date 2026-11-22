"""The desk chat, the playbook, Telegram and alerts, all without real APIs."""
import numpy as np
import pandas as pd
from daytrade_fakes import FakeClaude, text, tool
from fakes import FakeBroker

from mackie import notify as notify_mod
from mackie import telegram
from mackie.agent import desk, trader
from mackie.config import Settings
from mackie.store import MemoryStore


def settings(**kw):
    return Settings(alpaca_key="k", alpaca_secret="s", anthropic_key="a", supabase_url=None, supabase_key=None, **kw)


def closes():
    walk = 100 * np.cumprod(1 + np.random.default_rng(1).normal(0.0005, 0.01, 260))
    return pd.DataFrame({"SPY": walk, "NVDA": walk * 1.1}, index=pd.bdate_range("2025-01-01", periods=260))


ORB = {"name": "Opening range breakout", "rules": "Buy a break of the first 30 minutes' high on 2x volume; stop "
       "under the range; sell by the close.", "symbols": ["nvda"], "hold": "day", "why": "Momentum days run."}


def test_desk_saves_a_strategy_the_trader_then_runs(monkeypatch):
    sent = []
    monkeypatch.setattr(trader, "notify", lambda title, msg, **kw: sent.append((title, kw.get("detail"))))
    store, broker = MemoryStore(verbose=False), FakeBroker(closes=closes())
    fake = FakeClaude([[text("Good idea."), tool("look_up_prices", {"symbols": ["NVDA"]}), tool("save_strategy", ORB, 2)],
                       [text("Saved it. I'll run it from the next check.")]])
    d = desk.Desk(settings(), broker, store, fake)
    assert d.talk("Let's trade opening range breakouts on NVDA", source="telegram").startswith("Saved it")
    book = desk.playbook(store)
    assert book[0]["id"] == 1 and book[0]["status"] == "active" and book[0]["symbols"] == ["NVDA"]
    assert "(from telegram) Let's trade" in fake.requests[0]["messages"][0]["content"][1]["text"]
    assert [m["role"] for m in desk.transcript(d.messages())] == ["user", "assistant", "assistant"]
    assert store.recent("agent_runs")[0]["kind"] == "chat"

    # The trader sees the active strategy and tags the trade with it; marco gets the full report.
    trade = {"symbol": "NVDA", "direction": "long", "dollars": 10_000, "stop_pct": 2, "target_pct": 4, "hold": "day",
             "reason": "range broke", "report": "Broke the range on volume.", "strategy": "Opening range breakout"}
    fake = FakeClaude([[tool("place_trade", trade)], [text("Took the breakout.")]])
    trader.ClaudeTrader(settings(), broker, store, fake).run("check")
    assert "Opening range breakout" in fake.requests[0]["messages"][0]["content"][0]["text"]
    assert broker.orders and broker.orders[0][1] == "NVDA"  # auto is the default: no waiting
    order = [o for o in store.recent("orders", ts_col="submitted_at") if o["symbol"] == "NVDA"][0]
    assert order["details"]["strategy"] == "Opening range breakout"
    assert sent[0][0] == "Claude opened a trade (Opening range breakout)" and "on volume" in sent[0][1]

    # Paused strategies drop out of the trader's context.
    desk.set_status(store, 1, "paused")
    assert trader.active_playbook(store) == []


def test_desk_keeps_the_chat_clean_on_errors_and_trims():
    import anthropic

    class Down:
        class beta:
            class messages:
                @staticmethod
                def create(**kw):
                    raise anthropic.APIConnectionError(request=None)

    store = MemoryStore(verbose=False)
    d = desk.Desk(settings(), FakeBroker(closes=closes()), store, Down())
    assert "Couldn't reach" in d.talk("hello") and d.messages() == []
    long = [{"role": "user", "content": [{"type": "text", "text": f"m{i}"}]} if i % 2 == 0
            else {"role": "assistant", "content": [{"type": "text", "text": "ok"}]} for i in range(60)]
    trimmed = desk._trim(long)
    assert len(trimmed) <= desk.KEEP_MESSAGES and trimmed[0]["role"] == "user"


def test_telegram_pairs_and_only_listens_to_marco(monkeypatch):
    calls = []
    monkeypatch.setattr(telegram, "call", lambda method, token=None, **p: calls.append((method, p)) or {"ok": True})
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    store, broker = MemoryStore(verbose=False), FakeBroker(closes=closes())
    fake = FakeClaude([[text("I'd wait for the open.")]])
    bot = telegram.Bot(settings(), broker, store, "secret", client=fake, token="t")
    msg = lambda cid, t: {"message": {"chat": {"id": cid}, "text": t}}  # noqa: E731

    bot.handle(msg(5, "/start wrong"))
    assert telegram.chat_id(store) is None and "password" in calls[-1][1]["text"]
    bot.handle(msg(5, "/start secret"))
    assert telegram.chat_id(store) == 5
    n = len(calls)
    bot.handle(msg(9, "/pause"))  # a stranger
    assert len(calls) == n and (store.get_state("settings") or {}).get("trading_enabled") is None
    bot.handle(msg(5, "/pause"))
    assert store.get_state("settings")["trading_enabled"] is False and "Paused" in calls[-1][1]["text"]
    bot.handle(msg(5, "/status"))
    assert "PAUSED" in calls[-1][1]["text"]
    bot.handle(msg(5, "should I buy NVDA?"))
    assert calls[-1][1]["text"] == "I'd wait for the open." and calls[-2][0] == "sendChatAction"

    # notify() goes to Telegram with the full detail and buttons
    assert notify_mod.notify("Trade", "short", detail="full report", buttons=[[("Approve", "approve:1")]], store=store)
    assert calls[-1][1]["text"] == "Trade\n\nfull report"
    assert calls[-1][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "approve:1"


def test_telegram_buttons_decide_proposals(monkeypatch):
    calls = []
    monkeypatch.setattr(telegram, "call", lambda method, token=None, **p: calls.append((method, p)) or {"ok": True})
    monkeypatch.setattr(trader, "notify", lambda *a, **k: None)
    store, broker = MemoryStore(verbose=False), FakeBroker(closes=closes())
    store.set_state("telegram", {"chat_id": 5})
    p = store.insert("agent_proposals", {"ts": trader.now(), "status": "pending", "symbol": "NVDA", "direction": "long",
                                         "dollars": 5000, "stop_pct": 2, "target_pct": 4, "hold": "swing",
                                         "reason": "trend", "expires_at": trader.now() + pd.Timedelta(minutes=20)})
    bot = telegram.Bot(settings(), broker, store, "secret", token="t")
    bot.handle({"callback_query": {"id": "q", "data": f"decline:{p['id']}", "message": {"chat": {"id": 9}}}})
    assert not calls  # not marco's chat
    bot.handle({"callback_query": {"id": "q", "data": f"approve:{p['id']}", "message": {"chat": {"id": 5}}}})
    assert calls[-1][1]["text"] == "Approved and placed." and broker.orders


def test_notify_falls_back_to_ntfy_without_details(monkeypatch):
    posted = []

    class Resp:
        def close(self):
            pass

    monkeypatch.setattr(notify_mod.urllib.request, "urlopen", lambda req, timeout: posted.append(req) or Resp())
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    assert notify_mod.notify("Trade", "short", detail="secret report", store=MemoryStore(verbose=False)) is False
    monkeypatch.setenv("NTFY_TOPIC", "abc")
    assert notify_mod.notify("Trade", "short", detail="secret report", store=MemoryStore(verbose=False))
    assert posted[0].data == b"short"


def test_desk_never_resends_old_reasoning_blocks():
    """Saved thinking blocks are signed to the prompt they were made with; after a deploy the API rejects them
    ("Invalid signature in thinking block"), so the chat drops them from finished turns."""
    from mackie.daytrade.book import StrategyBook

    store = MemoryStore(verbose=False)
    StrategyBook(store).save_chat(desk.KEY, [
        {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "hmm", "signature": "old"},
                                          {"type": "text", "text": "hello"}]}])
    fake = FakeClaude([[text("Still here.")]])
    d = desk.Desk(settings(), FakeBroker(closes=closes()), store, fake)
    assert d.talk("you there?") == "Still here."
    sent = fake.requests[0]["messages"]
    assert all(b.get("type") != "thinking" for m in sent if isinstance(m["content"], list) for b in m["content"])
    assert sent[1]["content"] == [{"type": "text", "text": "hello"}]
    assert all(b.get("type") != "thinking" for m in d.messages() for b in m["content"])
