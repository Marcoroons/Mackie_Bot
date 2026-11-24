"""The desk: marco talks strategy with Claude, on the Claude page or on Telegram.

What they agree on goes in the playbook (bot_state "claude_playbook"). Active playbook strategies are in front of the
trader at every check, so it runs all of them at the same time, each trade tagged with the strategy it came from.
The chat itself is kept in daytrade_chats under the key "desk" so it carries on across the app and Telegram.
The newest exchanges go back to Claude word for word; older ones without their long tool results (_shorten_old).

Desk calls count toward the same daily Claude spend cap as the trader (saved in agent_runs as kind "chat").
"""
import json

import anthropic

from ..limits import TOOL as LIMIT_TOOL
from ..store import now
from .trader import ClaudeTrader, _market, _reader, cost_of, spent_today

KEY = "desk"
MAX_TOOL_CALLS = 12
KEEP_MESSAGES = 40  # older chat is dropped (the playbook and journal keep what matters)
FULL_TURNS = 4  # this many of the newest exchanges always go back to Claude word for word
SHORTEN_AFTER = 4  # older exchanges are shortened once this many of them still carry their full tool results
LONG_RESULT = 300  # characters: a tool result longer than this is what gets shortened
OLD_RESULT = "(This result was left out of the chat history to keep it short. Call the tool again if you need it.)"
OLD_CONTEXT = "<context>\n(Left out of older messages. The newest message has the current account and playbook.)\n</context>"

SYSTEM = """You are Claude, the trader running marco's Alpaca paper-trading account (practice money, US stocks and
ETFs). This is your desk chat with marco: he talks to you here (in the app or on Telegram) like a trading partner.

Your job here:
- Discuss ideas and strategies with him honestly. Say what you think of an idea, what the edge is (or why there
  isn't one), and how it could go wrong. Use the price and news tools when real numbers would help.
- When you both agree on a strategy, save it with save_strategy: a short name, when it trades (the setup), how
  you enter, size, stop and exit, and which symbols. Active strategies in the playbook are run by you at every
  check, all at the same time, alongside your own judgement. Pause or retire them with set_strategy_status when
  marco asks or when they stop making sense.
- If marco gives a standing instruction ("stay out of Tesla"), save it with set_instructions (it replaces the old
  text, so keep what still applies).
- If he wants you to act now, use run_check_now: it runs a full check with the trading tools.
- Backtests run in code every night (the research factory): about 300 strategies, swing on daily history since
  1995 and day trades on 5-minute bars since 2016, each through 12 rules. Before saying anything about backtests or
  what has been tested, call research_status. Every playbook strategy you save is backtested automatically in the next
  nightly batch (a new version of its rules is tested again) and paused if research fails it. Never ask marco
  to run scripts on his own computer.
- For your own results, call my_trades: it has every fill and round trip. Don't estimate results from equity.

Your desk trades US stocks and ETFs in market hours (the crypto desk is parked). You don't place trades from this
chat. The code's safety net (position cap, loss per trade, total invested, daily trade limit, daily loss and drawdown
stops) applies to every trade and you can't change it. If marco asks for a
limit change, or you think one is wrong, use propose_limit_change: he gets Approve / Decline buttons.

Write like a person in a chat: short, plain English, no headings. A few sentences unless he asks for detail."""

_SYMBOLS = {"type": "array", "items": {"type": "string"}, "maxItems": 15}
TOOLS = [
    {"name": "look_up_prices", "description": "Latest price and recent history for up to 15 symbols.",
     "input_schema": {"type": "object", "properties": {"symbols": _SYMBOLS}, "required": ["symbols"]}},
    {"name": "read_news", "description": "Recent headlines (with summaries) for up to 15 symbols.",
     "input_schema": {"type": "object", "properties": {"symbols": _SYMBOLS,
                      "hours": {"type": "integer", "minimum": 1, "maximum": 72}}, "required": ["symbols"]}},
    {"name": "find_movers", "description": "Today's biggest gainers and losers and the most traded stocks.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "save_strategy", "description": "Add a strategy to the playbook, or update one by passing its id. "
     "Active strategies are traded at every check.",
     "input_schema": {"type": "object", "properties": {
         "id": {"type": "integer", "description": "Only to update an existing strategy."},
         "name": {"type": "string"},
         "rules": {"type": "string", "description": "Setup, entry, size, stop, target or exit, and when it's off."},
         "symbols": {"type": "array", "items": {"type": "string"}, "description": "Empty means any."},
         "hold": {"type": "string", "enum": ["day", "swing", "either"]},
         "why": {"type": "string", "description": "The edge, in one or two sentences."}},
         "required": ["name", "rules", "hold", "why"]}},
    {"name": "set_strategy_status", "description": "Turn a playbook strategy on or off.",
     "input_schema": {"type": "object", "properties": {"id": {"type": "integer"},
                      "status": {"type": "string", "enum": ["active", "paused", "retired"]}},
                      "required": ["id", "status"]}},
    {"name": "set_instructions", "description": "Replace marco's standing instructions (read at every check).",
     "input_schema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
    {"name": "research_status", "description": "What the code's nightly research has backtested: how many "
     "strategies were tested, which rule each recent one failed, the best recent results, and every strategy on the "
     "paper desk with how it's doing. Use it before saying anything about backtests.",
     "input_schema": {"type": "object", "properties": {"recent": {"type": "integer", "minimum": 1, "maximum": 40}}}},
    {"name": "my_trades", "description": "Your exact trade history from Alpaca: every fill with price and time, "
     "matched into round trips with profit and loss, plus why you placed each order. Use it instead of guessing "
     "results from equity changes.",
     "input_schema": {"type": "object", "properties": {"days": {"type": "integer", "minimum": 1, "maximum": 90}}}},
    {"name": "send_to_research", "description": "Send a strategy (for example a playbook strategy) to tonight's "
     "research batch, where it is turned into testable recipes and backtested on history (swing from 1995, day "
     "trades on 5-minute bars from 2016) through every research rule. Results show in research_status after the "
     "batch is collected, usually the next day.",
     "input_schema": {"type": "object", "properties": {"text": {"type": "string", "description": "the strategy in "
                      "plain words: setup, entry, stop, exit, markets"}}, "required": ["text"]}},
    {"name": "run_check_now", "description": "Run a full trading check now (looks at the market and may trade).",
     "input_schema": {"type": "object", "properties": {}}},
    LIMIT_TOOL,
]


def playbook(store):
    return (store.get_state("claude_playbook") or {}).get("strategies") or []


def save_playbook(store, strategies):
    store.set_state("claude_playbook", {"strategies": strategies})


def set_status(store, strategy_id, status):
    book = playbook(store)
    s = next((x for x in book if x["id"] == strategy_id), None)
    if not s:
        return None
    s["status"], s["updated"] = status, now().isoformat()
    save_playbook(store, book)
    return s


def active(store):
    return [s for s in playbook(store) if s.get("status") == "active"]


class Desk:
    def __init__(self, settings, broker, store, client=None):
        self.s, self.broker, self.store = settings, broker, store
        self.client = client or anthropic.Anthropic(api_key=settings.anthropic_key)
        self.trader = ClaudeTrader(settings, broker, store, self.client)

    def messages(self):
        from ..daytrade.book import StrategyBook

        return StrategyBook(self.store).chat(KEY)

    def _save(self, messages):
        from ..daytrade.book import StrategyBook

        StrategyBook(self.store).save_chat(KEY, _trim(messages))

    def reset(self):
        self._save([])

    def context(self):
        try:
            account, positions = self.broker.account(), self.broker.positions()
            acct = {"equity": round(account["equity"], 2), "cash": round(account.get("cash", 0), 2),
                    "positions": {s: {"qty": p["qty"], "pl": round(p["unrealized_pl"], 2)} for s, p in positions.items()}}
        except Exception as e:
            acct = f"account not available ({e})"[:200]
        last = next((r for r in self.store.recent("agent_runs", limit=20) if r.get("kind") != "chat"), None)
        return json.dumps({
            "time": now().isoformat()[:16], "account": acct,
            "trading_enabled": self.s.trading_enabled, "approval_mode": self.s.approval_mode,
            "playbook": playbook(self.store),
            "market_stress": _market(self.store),
            "market_reader": _reader(self.store),
            "marcos_instructions": (self.store.get_state("claude_instructions") or {}).get("text") or "none",
            "your_last_check": last and {"ts": str(last.get("ts"))[:16], "summary": (last.get("summary") or "")[:800]},
            "spent_on_claude_today": f"${spent_today(self.store):.2f} of ${self.s.agent_daily_spend:.2f}",
        }, default=str, indent=1)

    def _call(self, name, a):
        try:
            if name == "look_up_prices":
                return self.trader._prices(a["symbols"]), False
            if name == "read_news":
                return self.trader._news(a["symbols"], a.get("hours", 24)), False
            if name == "find_movers":
                return self.broker.movers(), False
            if name == "save_strategy":
                book = playbook(self.store)
                fields = {"name": a["name"][:80], "rules": a["rules"][:3000], "hold": a["hold"], "why": a["why"][:600],
                          "symbols": [x.upper() for x in a.get("symbols") or []][:20], "updated": now().isoformat(),
                          "desk": a.get("desk") or "stocks"}
                s = next((x for x in book if x["id"] == a.get("id")), None) if a.get("id") else None
                if s:
                    s.update(fields)
                else:
                    s = {"id": max([x["id"] for x in book] or [0]) + 1, "status": "active",
                         "created": now().isoformat(), **fields}
                    book.append(s)
                save_playbook(self.store, book)
                return {"saved": True, "id": s["id"], "status": s["status"]}, False
            if name == "set_strategy_status":
                s = set_status(self.store, int(a["id"]), a["status"])
                return ({"saved": True, "id": s["id"], "status": s["status"]}, False) if s else (
                    {"error": f"no strategy {a['id']}"}, True)
            if name == "set_instructions":
                self.store.set_state("claude_instructions", {"text": a["text"][:2000], "updated": now().isoformat()})
                return {"saved": True}, False
            if name == "propose_limit_change":
                from ..limits import propose

                out = propose(self.store, self.s, a["limit"], a["value"], a["reason"], by="desk chat")
                return out, not out["ok"]
            if name == "research_status":
                return research_status(self.store, int(a.get("recent") or 15)), False
            if name == "my_trades":
                return my_trades(self.broker, self.store, int(a.get("days") or 30)), False
            if name == "send_to_research":
                from ..research.ideas import add

                idea = add(self.store, a["text"])
                return ({"saved": True, "idea_id": idea["id"], "note": "goes into tonight's research batch"}, False) \
                    if idea else ({"error": "empty idea"}, True)
            if name == "run_check_now":
                if not self.broker.clock()["is_open"]:
                    return {"error": "the market is closed, so a check can't trade now"}, True
                r = self.trader.run("check")
                return {"status": r.get("status"), "summary": r.get("summary"), "actions": r.get("actions")}, False
            return {"error": f"unknown tool {name}"}, True
        except Exception as e:
            return {"error": f"{type(e).__name__}: {e}"[:500]}, True

    def talk(self, text, source="app"):
        """marco's message in, Claude's reply out. The chat is saved after every message."""
        spent = spent_today(self.store)
        if spent >= self.s.agent_daily_spend:
            return f"I've used today's Claude budget (${spent:.2f}), so I can't answer until tomorrow."
        # Old reasoning is bound to the prompt it was made with, and old tool results are only worth their length once
        messages = _shorten_old(_without_thinking(self.messages()))
        start, failed = len(messages), False
        messages.append({"role": "user", "content": [
            {"type": "text", "text": f"<context>\n{self.context()}\n</context>"},
            {"type": "text", "text": text if source == "app" else f"(from {source}) {text}"}]})
        reply, calls, cost = "", 0, 0.0
        while True:
            try:
                response = self.client.beta.messages.create(
                    model=self.s.trader_model, max_tokens=16000, system=SYSTEM, tools=TOOLS, messages=messages,
                    output_config={"effort": "medium"}, cache_control={"type": "ephemeral"},
                    betas=["server-side-fallback-2026-07-01"], fallbacks="default")
            except anthropic.APIStatusError as e:
                reply, failed = f"Claude couldn't answer ({e.status_code}): {e.message}", True
                break
            except anthropic.APIConnectionError:
                reply, failed = "Couldn't reach Claude. Try again in a minute.", True
                break
            cost += cost_of(self.s.trader_model, response.usage)
            messages.append({"role": "assistant",
                             "content": [b.model_dump(mode="json", exclude_none=True) for b in response.content]})
            out_text = "\n\n".join(b.text for b in response.content if b.type == "text")
            uses = [b for b in response.content if b.type == "tool_use"]
            if response.stop_reason == "refusal":
                reply = out_text or "Claude declined to answer that."
                break
            if response.stop_reason != "tool_use" or not uses:
                reply = out_text
                break
            results = []
            for b in uses:
                calls += 1
                if calls > MAX_TOOL_CALLS:
                    out, err = {"error": "tool budget used; answer marco now"}, True
                elif spent + cost >= self.s.agent_daily_spend:
                    out, err = {"error": "daily Claude budget used; answer marco now"}, True
                else:
                    out, err = self._call(b.name, b.input)
                results.append({"type": "tool_result", "tool_use_id": b.id, "content": json.dumps(out, default=str),
                                **({"is_error": True} if err else {})})
            messages.append({"role": "user", "content": results})
        if failed:  # an API error: keep the chat as it was, so it never ends on an unanswered turn
            messages = messages[:start]
        self._save(_without_thinking(messages))
        self.store.insert("agent_runs", {"ts": now(), "kind": "chat", "status": "ok", "cost": round(cost, 4),
                                         "summary": f"chat ({source}): {text[:200]}", "tool_calls": calls})
        return reply


def research_status(store, recent=15):
    """The research pipeline as numbers: counts at each stage, the latest trials and the rule each failed, the best
    recent ones, and the paper desk."""
    from ..paper import pipeline, strategies
    from ..trials import index

    trials = index(store)[:500]  # the newest 500, from the small columns kept in memory (mackie/trials.py)

    def row(t):
        v = t.get("validation") or {}
        return {"id": t.get("id"), "name": t.get("name"), "kind": "day" if (t.get("recipe") or {}).get("engine") == "day"
                else "swing", "status": t.get("status"), "failed_at": t.get("failed_at"), "tested": str(t.get("ts"))[:10],
                "validation_sharpe": v.get("sharpe") and round(v["sharpe"], 2),
                "spy_sharpe": v.get("spy_sharpe") and round(v["spy_sharpe"], 2),
                "validation_growth": v.get("growth") and round(v["growth"], 4), "trades": v.get("trades")}

    best = sorted((t for t in trials if (t.get("validation") or {}).get("sharpe") is not None),
                  key=lambda t: t["validation"]["sharpe"], reverse=True)[:5]
    paper = [{"name": x.get("name"), "kind": x.get("kind"), "status": x.get("status"), "growth": x.get("growth"),
              "spy_growth": x.get("spy_growth"), "started": str(x.get("started"))[:10]} for x in strategies(store)]
    factory = store.get_state("research_factory") or {}
    return {"pipeline": pipeline(store), "latest": [row(t) for t in trials[:recent]], "best_recent": [row(t) for t in best],
            "paper_desk": paper, "last_batch": factory.get("last"),
            "batch_waiting": {"submitted": factory.get("submitted"), "asked_for": factory.get("asked_for")}
            if factory.get("batch_id") else None}


def my_trades(broker, store, days=30):
    """Fills from Alpaca matched into round trips (first in, first out, per symbol), with the reason saved for each
    order the desk placed. Open positions are listed as still open."""
    fills = broker.filled_orders(days)
    reasons = {o.get("client_order_id"): (o.get("reason") or "")[:200]
               for o in store.recent("orders", ts_col="submitted_at", limit=500) if o.get("client_order_id")}
    trips, open_lots = [], {}
    for f in fills:
        signed = f["qty"] if f["side"] == "buy" else -f["qty"]
        lots = open_lots.setdefault(f["symbol"], [])
        while signed and lots and (lots[0]["qty"] > 0) != (signed > 0):
            lot, take = lots[0], min(abs(signed), abs(lots[0]["qty"]))
            side = 1 if lot["qty"] > 0 else -1
            trips.append({"symbol": f["symbol"], "direction": "long" if side == 1 else "short", "qty": take,
                          "entry": lot["price"], "exit": f["price"], "opened": lot["at"][:16], "closed": f["filled_at"][:16],
                          "pnl": round(side * take * (f["price"] - lot["price"]), 2),
                          "return": round(side * (f["price"] / lot["price"] - 1), 4), "why": lot["why"],
                          "strategy_sleeve": lot["sleeve"]})
            lot["qty"] -= side * take
            signed += side * take
            if abs(lot["qty"]) < 1e-9:
                lots.pop(0)
        if abs(signed) > 1e-9:
            lots.append({"qty": signed, "price": f["price"], "at": f["filled_at"],
                         "why": reasons.get(f["client_order_id"], ""), "sleeve": f["client_order_id"].startswith("strat-")})
    wins = [t for t in trips if t["pnl"] > 0]
    return {"days": days, "round_trips": trips[-40:], "closed_trades": len(trips),
            "won": len(wins), "total_pnl": round(sum(t["pnl"] for t in trips), 2),
            "still_open": {s: [{"qty": lot["qty"], "price": lot["price"], "since": lot["at"][:16]} for lot in lots]
                           for s, lots in open_lots.items() if lots},
            "note": "strategy_sleeve trades belong to the approved strategies, not to you"}


THINKING = ("thinking", "redacted_thinking")


def _without_thinking(messages):
    """The chat without Claude's reasoning blocks from finished turns. The API signs each one to the exact system
    prompt, tools and history it was made with, so after any deploy that changes those (or a fallback to another
    model) a saved block is rejected with "Invalid signature in thinking block". Only a turn still waiting on tool
    results needs its reasoning, and that never gets saved, so dropping them is always safe."""
    out = []
    for m in messages:
        c = m.get("content")
        if m.get("role") == "assistant" and isinstance(c, list):
            kept = [b for b in c if not (isinstance(b, dict) and b.get("type") in THINKING)]
            m = {**m, "content": kept or [{"type": "text", "text": "(no reply)"}]}
        out.append(m)
    return out


def _is_start(m):
    """A user turn that starts with marco's words (not tool results), so the chat can safely begin there."""
    c = m.get("content")
    return m.get("role") == "user" and isinstance(c, list) and c and c[0].get("type") == "text"


def _short(m):
    """One older message with its long tool results and its account context replaced by a line saying they were
    left out. Everything else stays: the words, which tools were called with what, and each result's id, so every
    tool call is still followed by its result (the API refuses a chat where one isn't). Returns `m` itself when
    there is nothing to shorten."""
    c = m.get("content")
    if m.get("role") != "user" or not isinstance(c, list):
        return m
    out = []
    for b in c:
        if isinstance(b, dict) and b.get("type") == "tool_result" and len(str(b.get("content") or "")) > LONG_RESULT:
            b = {**b, "content": OLD_RESULT}
        elif (isinstance(b, dict) and b.get("type") == "text" and str(b.get("text") or "").startswith("<context>")
              and b["text"] != OLD_CONTEXT):
            b = {**b, "text": OLD_CONTEXT}
        out.append(b)
    return m if all(a is b for a, b in zip(out, c)) else {**m, "content": out}


def _shorten_old(messages):
    """The chat as it is sent to Claude: the newest FULL_TURNS exchanges word for word, older ones with their long
    tool results and account context left out (see _short). Every message used to carry every old price table and
    research summary again, which is most of what a long chat cost.

    Older exchanges are shortened several at a time, not one at every message: Claude's servers keep the start of a
    chat ready for a few minutes and charge a tenth for it, and that only works while the start doesn't change.
    What is shortened here is saved that way, so it stays the same from then on."""
    starts = [i for i, m in enumerate(messages) if _is_start(m)]
    if len(starts) <= FULL_TURNS:
        return messages
    cut = starts[-FULL_TURNS]
    older = [_short(m) for m in messages[:cut]]
    bounds = [i for i in starts if i < cut] + [cut]
    changed = sum(any(older[i] is not messages[i] for i in range(lo, hi)) for lo, hi in zip(bounds, bounds[1:]))
    return older + messages[cut:] if changed >= SHORTEN_AFTER else messages


def _trim(messages):
    if len(messages) <= KEEP_MESSAGES:
        return messages
    for i in range(len(messages) - KEEP_MESSAGES, len(messages)):
        if _is_start(messages[i]):
            return messages[i:]
    return messages[-1:] if messages and _is_start(messages[-1]) else []


def transcript(messages):
    """What the app shows: marco's words and Claude's replies, without context and tool plumbing."""
    out = []
    for m in messages:
        blocks = m["content"] if isinstance(m["content"], list) else [{"type": "text", "text": m["content"]}]
        words = [b["text"] for b in blocks if b.get("type") == "text" and b.get("text")
                 and not b["text"].startswith("<context>")]
        if words:
            out.append({"role": m["role"], "text": "\n\n".join(words)})
    return out
