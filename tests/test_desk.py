"""The desk chat, the playbook, Telegram and alerts, all without real APIs."""
import json

import numpy as np
import pandas as pd
from daytrade_fakes import FakeClaude, text, tool
from fakes import FakeBroker

from mackie import notify as notify_mod
from mackie import telegram
from mackie.agent import desk, trader
from mackie.config import Settings
from mackie.research import ideas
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


def test_desk_can_see_research_its_trades_and_send_ideas():
    """The chat answers from research and Alpaca's fills instead of guessing."""
    store = MemoryStore(verbose=False)
    store.insert("research_trials", {"name": "Gold trend", "status": "failed_holdout", "failed_at": "holdout",
                                     "recipe": {}, "validation": {"sharpe": 0.9, "spy_sharpe": 0.6, "growth": 0.08}})
    store.insert("research_trials", {"name": "ORB QQQ", "status": "tested", "failed_at": "costs",
                                     "recipe": {"engine": "day"}, "validation": {"sharpe": 0.4, "trades": 80}})
    store.insert("orders", {"submitted_at": "2026-11-10T15:00:00+00:00", "bot": "claude", "symbol": "NVDA",
                            "client_order_id": "claude-NVDA-1", "reason": "range broke on volume"})
    broker = FakeBroker(closes=closes())
    broker.filled = [
        {"symbol": "NVDA", "side": "buy", "qty": 10, "price": 100.0, "filled_at": "2026-11-10T15:00:00+00:00",
         "client_order_id": "claude-NVDA-1"},
        {"symbol": "NVDA", "side": "sell", "qty": 10, "price": 104.0, "filled_at": "2026-11-10T19:00:00+00:00",
         "client_order_id": "claude-NVDA-1-target"},
        {"symbol": "QQQ", "side": "sell", "qty": 5, "price": 500.0, "filled_at": "2026-11-11T15:00:00+00:00",
         "client_order_id": "claude-QQQ-2"},
        {"symbol": "SPY", "side": "buy", "qty": 3, "price": 600.0, "filled_at": "2026-11-12T15:00:00+00:00",
         "client_order_id": "strat-1-SPY-x"}]
    fake = FakeClaude([[tool("research_status", {}), tool("my_trades", {"days": 30}, 2),
                        tool("send_to_research", {"text": "ORB on QQQ: 15-minute range, stop at the low"}, 3)],
                       [text("Two tested so far; NVDA made $40; sent ORB to research.")]])
    d = desk.Desk(settings(), broker, store, fake)
    d.talk("have we backtested anything?")
    results = {b["tool_use_id"]: json.loads(b["content"]) for m in d.messages() for b in m["content"]
               if b.get("type") == "tool_result"}
    research, trades, sent = (results[f"toolu_{n}_{i}"] for i, n in
                              enumerate(("research_status", "my_trades", "send_to_research"), 1))
    assert research["pipeline"]["tested"] == 2 and research["latest"][0]["failed_at"] == "costs"
    assert research["best_recent"][0]["name"] == "Gold trend"
    trip = trades["round_trips"][0]
    assert (trip["symbol"], trip["pnl"], trip["why"]) == ("NVDA", 40.0, "range broke on volume")
    assert trades["closed_trades"] == 1 and trades["still_open"]["QQQ"][0]["qty"] == -5
    assert trades["still_open"]["SPY"][0]["qty"] == 3
    assert sent["saved"] and ideas.waiting(store)[0]["text"].startswith("ORB on QQQ")
    assert "Never ask marco" in desk.SYSTEM and "research_status" in desk.SYSTEM


def test_desk_stops_resending_old_tool_results_and_keeps_every_tool_call_paired():
    """A long chat used to send every old price table and research summary again with every message. Older
    exchanges now go without them; the newest ones are untouched, and every tool call still has its result."""
    from mackie.daytrade.book import StrategyBook

    def exchange(i):
        return [{"role": "user", "content": [{"type": "text", "text": f"<context>\n{{\"equity\": {i}}}\n</context>"},
                                             {"type": "text", "text": f"question {i}"}]},
                {"role": "assistant", "content": [{"type": "text", "text": "Let me look."},
                                                  tool("look_up_prices", {"symbols": ["SPY"]}, i),
                                                  tool("set_strategy_status", {"id": 1, "status": "paused"}, i)]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": f"toolu_look_up_prices_{i}", "content": "9" * 5000},
                    {"type": "tool_result", "tool_use_id": f"toolu_set_strategy_status_{i}", "is_error": True,
                     "content": json.dumps({"error": "no strategy 1"})}]},
                {"role": "assistant", "content": [{"type": "text", "text": f"answer {i}"}]}]

    def check(history, sent):
        assert len(sent) == len(history) + 2 and desk.transcript(sent[:-2]) == desk.transcript(history)
        for before, after in zip(history, sent):  # nothing but long results and old context ever changes
            for b, a in zip(before["content"], after["content"], strict=True):
                assert a == b or (a["type"] == b["type"] and a.get("tool_use_id") == b.get("tool_use_id")
                                  and a.get("is_error") == b.get("is_error"))
        for m, following in zip(sent, sent[1:]):  # every tool call is answered in the very next message
            asked = [b["id"] for b in m["content"] if b.get("type") == "tool_use"]
            if asked:
                assert [b["tool_use_id"] for b in following["content"]] == asked and following["role"] == "user"

    store = MemoryStore(verbose=False)
    history = [m for i in range(1, 9) for m in exchange(i)]
    StrategyBook(store).save_chat(desk.KEY, history)
    fake = FakeClaude([[text("One.")], [text("Two.")]])
    d = desk.Desk(settings(), FakeBroker(closes=closes()), store, fake)
    assert d.talk("and now?") == "One."
    sent = fake.requests[0]["messages"]
    check(history, sent)
    old, new = sent[:16], sent[16:32]  # 8 exchanges: the 4 oldest shortened, the 4 newest word for word
    assert new == history[16:]
    assert [m["content"][0]["content"] for m in old[2::4]] == [desk.OLD_RESULT] * 4
    assert all(m["content"][1]["content"] == json.dumps({"error": "no strategy 1"}) for m in old[2::4])  # short: kept
    assert all(m["content"][0]["text"] == desk.OLD_CONTEXT and m["content"][1]["text"].startswith("question")
               for m in old[0::4])
    assert len(json.dumps(sent)) < len(json.dumps(history)) - 4 * 4500
    # It is saved shortened, so the start of the chat is the same next time (and still gets the cache's discount)
    saved = d.messages()
    assert saved[:32] == sent[:32] and len(saved) == 34
    assert d.talk("again") == "Two."
    again = fake.requests[1]["messages"]
    assert again[:16] == old and again[16:34] == saved[16:]
    check(saved, again)
    # A short chat is sent exactly as it was, and so is one with too few older exchanges to be worth changing
    assert desk._shorten_old(history[:16]) == history[:16] and desk._shorten_old([]) == []
    assert desk._shorten_old(history[:28]) == history[:28]
