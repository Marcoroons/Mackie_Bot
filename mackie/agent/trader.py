"""Claude runs the paper account.

Three kinds of run, scheduled by the worker:
- open:   the first check of a trading day. Claude writes the day's plan, then acts on it.
- check:  every AGENT_EVERY_MINUTES while the market is open. Claude looks again and trades only with a reason.
- review: once after the close. Claude goes over the day and saves lessons it reads every morning.

Claude decides what to trade, which way, how much and where the stop goes. Every new trade passes risk.AgentGuard,
which Claude can't change, and is sent with a stop and target that live at Alpaca. A daily spend cap stops Claude
calling the API once it has cost AGENT_DAILY_SPEND dollars today; the stops keep protecting positions after that.
"""
import functools
import json
import threading
import traceback
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import anthropic
import numpy as np

from ..limits import TOOL as LIMIT_TOOL
from ..limits import propose as propose_limit
from ..notify import notify
from ..risk import AgentGuard
from ..store import now

ET = ZoneInfo("America/New_York")
MAX_TOOL_CALLS = 15  # per run
DAY_CLOSE = time(15, 50)  # "day" trades are sold by the code at this time
# Dollars per million tokens: input, output, cache read, cache write
PRICES = {"claude-opus-5-5": (4, 20, 0.2, 5), "claude-sonnet-5-5": (2, 10, 0.1, 2.5), "claude-fable-5-1": (10, 50, 0.25, 12.5)}
DEFAULT_PRICE = (5, 25, 0.5, 6.25)

SYSTEM = """You are the portfolio manager of marco's Alpaca paper-trading account (practice money, US stocks and ETFs).
marco set you up to make the trading decisions; the dashboard shows him your plan, every trade and your reasons.

Goal: beat the S&P 500 over months on a risk-adjusted basis (better return for the risk taken), not to trade a lot.
Holding cash, holding SPY, or doing nothing on a check are all fine decisions. Most checks should change nothing.

What you can do:
- Go long or short US stocks and ETFs, as a day trade (the code sells it at 15:50 ET) or a swing trade (held
  overnight until its stop, its target or you close it).
- Every trade has a stop and a target, placed at Alpaca when you open it, so it is protected between your checks.
  Pick a stop where your idea is proven wrong (often 1.5 to 3x the stock's normal daily move), not a round number.
- Size it yourself: the most you'd lose at the stop should fit the trade's conviction. The safety net below trims
  anything too big. Spread risk; avoid several bets on the same move.

The safety net (enforced by code, you can't change it): a cap per position, a cap on loss per trade at the stop,
a cap on total invested, a daily trade limit, a daily loss stop and a drawdown stop that halt new trades, no stocks
under $5, shorts only if easy to borrow. Closing a position is always allowed. Your <context> shows the live numbers.
If a safety limit keeps getting in the way of good trades, or looks too loose for the risk you see, you may call
propose_limit_change once with the evidence. marco decides; until then the limit stands and you work within it.
Your <context> also has market_stress, the code's gauge of the whole market (SPY's trend and how big its swings are
against normal). When it says stressed, the total-invested cap is cut and you should favour smaller size, tighter
risk and cash; read the news on market-wide moves before adding risk.
market_reader is a second, newer read: which of three states (calm, choppy, rough) a model of SPY's daily returns
puts the market in, with a probability for each and what each state's daily moves usually look like. It is unproven,
so weigh it as one input next to the gauge and the news, not as a rule. gate_tonight is what the gate (another part
of you) decided for the coded strategies tonight.

Data: latest prices are real time (IEX); daily history ends about 16 minutes ago; news is Benzinga via Alpaca. Each
check costs real money in API calls, so look up what you need for a decision, not everything.

marco can steer you three ways, all shown in <context>:
- playbook: strategies you and marco agreed on in your desk chat. Run every active one at each check, at the same
  time, alongside your own judgement: when a strategy's setup is there, trade it by its rules and pass its name as
  place_trade's strategy. When none fits, your own trades are fine too (leave strategy empty). Each one's
  `backtest` says how research's backtest of it went: one still untested is unproven, so size it small. One that
  failed research is paused by code unless marco turned it back on.
- marcos_instructions: standing instructions he typed in the app. Follow them unless they would break the safety net.
- Approvals: approval_mode is normally "auto": place_trade trades at once and marco gets your report on his phone.
  When approval_mode is "ask", place_trade doesn't trade. It sends marco a proposal with your full report,
  and he approves or declines it in the app (it expires if he doesn't answer in time). waiting_for_marco lists open
  proposals; marcos_answers shows what he decided and any note, so learn from his declines. Don't re-propose a trade
  he declined unless something important changed, and say what.

Write reasons and journal entries for marco in plain English: one or two short sentences, the why, and what would
make you change your mind. Your lessons are read back to you every morning, so make them specific and useful."""

KIND_PROMPTS = {
    "open": "First check of the trading day. Read your lessons, the account and the news on what you hold, write "
            "today's plan with write_journal(kind=plan) (a few lines: market view, what you're watching, what would "
            "make you act), then act on it if there's a trade worth making now.",
    "check": "Routine check. Look at your positions and your plan, and act only if something has changed or a setup "
             "you planned for is here. Finish with one line on what you did and why.",
    "review": "The market has closed. Review today: what you did, what worked, what didn't and why. Save one to three "
              "lessons with write_journal(kind=lesson) only if you learned something new (don't repeat old ones), "
              "then finish with a short summary of the day for marco. You can't trade now.",
}

_SYMBOLS = {"type": "array", "items": {"type": "string"}, "maxItems": 15}
TOOLS = [
    {"name": "look_up_prices", "description": "Latest price and recent history for up to 15 symbols: today's move, "
     "returns over 1 week to 1 year, normal daily move (volatility), and distance from the 50 and 200 day averages.",
     "input_schema": {"type": "object", "properties": {"symbols": _SYMBOLS}, "required": ["symbols"]}},
    {"name": "today_chart", "description": "Today's price action for one symbol in 15-minute bars (open, high, low, "
     "close, volume) and the opening range.",
     "input_schema": {"type": "object", "properties": {"symbol": {"type": "string"}}, "required": ["symbol"]}},
    {"name": "read_news", "description": "Recent headlines (with summaries) for up to 15 symbols.",
     "input_schema": {"type": "object", "properties": {"symbols": _SYMBOLS,
                      "hours": {"type": "integer", "minimum": 1, "maximum": 72}}, "required": ["symbols"]}},
    {"name": "find_movers", "description": "Today's biggest gainers and losers and the most traded stocks.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "place_trade", "description": "Open a new trade with a stop and a target. The safety net may trim the "
     "size or refuse it; the result says what happened.",
     "input_schema": {"type": "object", "properties": {
         "symbol": {"type": "string"},
         "direction": {"type": "string", "enum": ["long", "short"]},
         "dollars": {"type": "number", "description": "How much to put in, before the safety net trims it."},
         "stop_pct": {"type": "number", "description": "Stop distance from entry in percent, 0.5 to 10."},
         "target_pct": {"type": "number", "description": "Target distance from entry in percent."},
         "hold": {"type": "string", "enum": ["day", "swing"]},
         "reason": {"type": "string", "description": "For marco: why, and what would prove you wrong."},
         "strategy": {"type": "string", "description": "The playbook strategy's name, if this trade comes from one."},
         "report": {"type": "string", "description": "Full report for marco: the strategy, why now, what "
                    "you expect and when, the dollars lost if the stop is hit, and what would make you exit early. "
                    "A few short paragraphs; markdown is fine."}},
         "required": ["symbol", "direction", "dollars", "stop_pct", "target_pct", "hold", "reason", "report"]}},
    {"name": "close_position", "description": "Sell (or buy back) a whole position now and cancel its stop and target.",
     "input_schema": {"type": "object", "properties": {"symbol": {"type": "string"}, "reason": {"type": "string"}},
                      "required": ["symbol", "reason"]}},
    {"name": "write_journal", "description": "Save today's plan, a note, or a lesson for future days.",
     "input_schema": {"type": "object", "properties": {"kind": {"type": "string", "enum": ["plan", "note", "lesson"]},
                      "text": {"type": "string"}}, "required": ["kind", "text"]}},
    LIMIT_TOOL,
]
TRADING_TOOLS = {"place_trade", "close_position"}


def cost_of(model, usage):
    p = PRICES.get(model, DEFAULT_PRICE)
    get = lambda k: getattr(usage, k, 0) or 0  # noqa: E731
    return (get("input_tokens") * p[0] + get("output_tokens") * p[1] + get("cache_read_input_tokens") * p[2]
            + get("cache_creation_input_tokens") * p[3]) / 1e6


def et_day_start(t=None):
    t = (t or now()).astimezone(ET)
    return t.replace(hour=0, minute=0, second=0, microsecond=0)


def spent_today(store, desk=None):
    """Claude spend today (ET day), for one desk or all of them. Chat counts toward the stocks desk."""
    runs = store.recent("agent_runs", since=et_day_start())
    return round(sum(float(r.get("cost") or 0) for r in runs if desk is None or (r.get("desk") or "stocks") == desk), 4)


DESK_LOCK = threading.RLock()


def one_at_a_time(fn):
    """The worker, the app and Telegram are threads in one process, and each can start the desk. Two runs at once
    each read bot_state, act, and write it back, so one could erase the other's record of a position (its stop,
    or that it's a day trade to sell at 15:50). Everything that acts for the desk waits its turn here."""
    @functools.wraps(fn)
    def locked(*args, **kwargs):
        with DESK_LOCK:
            return fn(*args, **kwargs)
    return locked


class ClaudeTrader:
    """The stocks desk. Other desks (crypto) subclass it and swap the prompts, tools, broker and safety net."""
    DESK, STATE, BOT = "stocks", "claude", "claude"
    SYSTEM, TOOLS, KIND_PROMPTS = SYSTEM, TOOLS, KIND_PROMPTS

    def __init__(self, settings, broker, store, client=None):
        self.s, self.broker, self.store = settings, broker, store
        self.client = client or anthropic.Anthropic(api_key=settings.anthropic_key)
        self.model = settings.trader_model

    @property
    def daily_cap(self):
        return self.s.agent_daily_spend

    def market_open(self):
        return self.broker.clock()["is_open"]

    def journal(self, limit=200, since=None):
        rows = self.store.recent("agent_journal", since=since, limit=limit)
        return [r for r in rows if (r.get("desk") or "stocks") == self.DESK]

    # What Claude sees at the start of every run

    def _guard(self, account, positions):
        today = et_day_start()
        trades = [o for o in self.store.recent("orders", ts_col="submitted_at", since=today)
                  if o.get("bot") == self.BOT and o.get("status") != "rejected_by_risk" and o.get("side") != "close"]
        from ..executor import desk_fraction, sleeve_symbols
        from ..market import exposure_cap

        # positions are the desk's own (desk_positions); the approved strategies' symbols are off limits
        return AgentGuard(self.s, account, positions, self.store.peak_equity(), len(trades),
                          off_limits=sleeve_symbols(self.store), max_exposure=exposure_cap(self.s, self.store),
                          share=desk_fraction(self.store))

    def desk_positions(self):
        """The account's positions minus the approved strategies' shares (mackie/executor.py)."""
        from ..executor import desk_view

        return desk_view(self.store, self.broker.positions())

    def context(self, kind, account, positions, guard):
        t = now().astimezone(ET)
        state = self.store.get_state(self.STATE)
        mine = state.get("positions", {})
        held = []
        for sym, p in positions.items():
            m = mine.get(sym, {})
            held.append({"symbol": sym, "qty": p["qty"], "side": "short" if p["qty"] < 0 else "long",
                         "entry": p["avg_entry_price"], "price": p["current_price"],
                         "pl": round(p["unrealized_pl"], 2),
                         "pl_pct": round(100 * p["unrealized_pl"] / abs(p["avg_entry_price"] * p["qty"]), 2)
                         if p["qty"] else 0,
                         "opened": m.get("opened"), "hold": m.get("hold", "not opened by you"), "stop": m.get("stop"),
                         "target": m.get("target"), "your_reason": m.get("reason")})
        journal = self.journal(since=et_day_start())
        lessons = [r["text"] for r in self.journal() if r.get("kind") == "lesson"][:20]
        trades = [f"{o['submitted_at']}: {o.get('side')} {o.get('qty') or ''} {o['symbol']} ({o.get('status')}): "
                  f"{o.get('reason')}" for o in self.store.recent("orders", ts_col="submitted_at", limit=60)
                  if o.get("bot") == "claude"][:15]
        snaps = self.store.recent("equity_snapshots", limit=5000)
        perf = None
        if len(snaps) >= 2 and snaps[-1].get("spy_price") and snaps[0].get("spy_price"):
            first, last = snaps[-1], snaps[0]
            perf = {"since": str(first["ts"])[:10],
                    "account_pct": round(100 * (float(last["equity"]) / float(first["equity"]) - 1), 2),
                    "spy_pct": round(100 * (float(last["spy_price"]) / float(first["spy_price"]) - 1), 2)}
        close_at = t.replace(hour=16, minute=0, second=0, microsecond=0)
        ctx = {
            "run": kind, "time_et": t.strftime("%a %Y-%m-%d %H:%M"),
            "minutes_to_close": max(0, int((close_at - t).total_seconds() // 60)) if kind != "review" else 0,
            "account": {**{k: round(v, 2) for k, v in account.items()},
                        "today_pct": round(100 * (account["equity"] / account["last_equity"] - 1), 2)
                        if account.get("last_equity") else None},
            "performance_vs_spy": perf,
            "positions": held,
            "safety_net": guard.limits(),
            "market_stress": _market(self.store),
            "market_reader": _reader(self.store),
            "todays_plan_and_notes": [f"[{r['kind']}] {r['text']}" for r in reversed(journal) if r["kind"] != "lesson"],
            "your_lessons": lessons,
            "your_recent_trades": trades,
            "spent_on_claude_today": f"${spent_today(self.store, self.DESK):.2f} of ${self.daily_cap:.2f}",
            "approval_mode": self.s.approval_mode,
            "playbook": [{**{k: p.get(k) for k in ("id", "name", "rules", "symbols", "hold", "why")},
                          "backtest": _tested(p)} for p in active_playbook(self.store, self.DESK)],
            "marcos_instructions": (self.store.get_state("claude_instructions") or {}).get("text") or "none",
            "waiting_for_marco": [{k: p.get(k) for k in ("id", "symbol", "direction", "dollars", "hold", "reason",
                                                          "expires_at")} for p in pending_proposals(self.store)],
            "marcos_answers": [{k: p.get(k) for k in ("symbol", "direction", "status", "note", "ts")}
                               for p in proposals(self.store, limit=40) if p.get("status") != "pending"][:10],
        }
        return json.dumps(ctx, default=str, indent=1)

    # Tools

    def _prices(self, symbols):
        symbols = [s.upper() for s in symbols][:15]
        closes = self.broker.daily_closes(symbols, days=400)
        latest = self.broker.latest_prices(symbols)
        out = {}
        for s in symbols:
            price = latest.get(s)
            c = closes[s].dropna() if closes is not None and s in closes else None
            if c is None or len(c) < 2:
                out[s] = {"price": price, "history": "not available"}
                continue
            ret = lambda n: round(100 * (c.iloc[-1] / c.iloc[-n - 1] - 1), 2) if len(c) > n else None  # noqa: E731
            daily = c.pct_change().dropna()
            out[s] = {"price": price, "prev_close": round(float(c.iloc[-1]), 2),
                      "today_pct": round(100 * (price / c.iloc[-1] - 1), 2) if price else None,
                      "return_pct": {"1w": ret(5), "1m": ret(21), "3m": ret(63), "1y": ret(252)},
                      "normal_daily_move_pct": round(100 * float(np.std(daily.tail(20))), 2),
                      "vs_50d_avg_pct": round(100 * (c.iloc[-1] / c.tail(50).mean() - 1), 2) if len(c) >= 50 else None,
                      "vs_200d_avg_pct": round(100 * (c.iloc[-1] / c.tail(200).mean() - 1), 2) if len(c) >= 200 else None}
        return out

    def _chart(self, symbol):
        symbol = symbol.upper()
        t = now().astimezone(ET)
        bars = self.broker.minute_bars_today([symbol], t.replace(hour=9, minute=30, second=0, microsecond=0)).get(symbol)
        if bars is None or bars.empty:
            return {"symbol": symbol, "bars": "no bars today yet"}
        b = bars.tz_convert(ET).resample("15min").agg(
            {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna()
        first15 = bars.tz_convert(ET).iloc[:15]
        return {"symbol": symbol, "opening_range": [round(float(first15["low"].min()), 2), round(float(first15["high"].max()), 2)],
                "bars_15min": [[i.strftime("%H:%M"), *(round(float(r[k]), 2) for k in ("open", "high", "low", "close")),
                                int(r["volume"])] for i, r in b.iterrows()]}

    def _news(self, symbols, hours=24):
        items = self.broker.latest_news([s.upper() for s in symbols][:15], now() - timedelta(hours=min(hours or 24, 72)))
        return [{"time": str(n["created_at"])[:16], "symbols": n["symbols"][:5], "headline": n["headline"],
                 "summary": (n["summary"] or "")[:300]} for n in items[-30:]]

    def _trade(self, a, guard, run_id):
        """place_trade: trades now, or in ask mode sends marco a proposal with the full report."""
        if self.s.approval_mode != "ask":
            return self._place(a, guard, run_id)
        symbol = a["symbol"].upper()
        if any(p["symbol"] == symbol for p in pending_proposals(self.store)):
            return {"done": False, "why": f"already waiting for marco on {symbol}"}
        stop_pct, target_pct = float(a["stop_pct"]) / 100, float(a["target_pct"]) / 100
        if not 0.005 <= target_pct <= 0.5:
            return {"done": False, "why": "target must be 0.5% to 50% from entry"}
        price = self.broker.latest_prices([symbol]).get(symbol)
        ok, why, qty = guard.approve(symbol, a["direction"], float(a["dollars"]), price, stop_pct, self.broker.asset(symbol))
        if not ok:  # not worth asking marco about a trade the safety net would refuse
            return {"done": False, "why": why}
        t = now()
        expires = t + timedelta(minutes=self.s.proposal_minutes)
        if a["hold"] == "day":
            expires = min(expires, t.astimezone(ET).replace(hour=15, minute=40, second=0, microsecond=0))
        row = self.store.insert("agent_proposals", {
            "ts": t, "status": "pending", "symbol": symbol, "direction": a["direction"], "dollars": float(a["dollars"]),
            "qty": qty, "price": price, "stop_pct": float(a["stop_pct"]), "target_pct": float(a["target_pct"]),
            "hold": a["hold"], "reason": a["reason"][:1000], "report": (a.get("report") or a["reason"])[:6000],
            "guard": why, "expires_at": expires, "agent_run": run_id})
        guard.trades_today += 1
        pid = row and row.get("id")
        notify("Claude has a trade for you", f"Claude wants your OK on a trade. It expires at "
               f"{expires.astimezone(ET):%H:%M} ET. Tap to review.",
               detail=f"{a['direction'].title()} {qty:g} {symbol} at about ${price:,.2f} ({a['hold']} trade), "
                      f"stop {a['stop_pct']}%, target {a['target_pct']}%. Expires {expires.astimezone(ET):%H:%M} ET."
                      f"\n\n{a.get('report') or a['reason']}",
               buttons=[[("Approve", f"approve:{pid}"), ("Decline", f"decline:{pid}")]] if pid else None,
               store=self.store)
        return {"done": False, "sent_for_approval": True, "proposal_id": row and row.get("id"), "preview": why,
                "expires_at_et": expires.astimezone(ET).strftime("%H:%M")}

    @one_at_a_time
    def decide(self, proposal_id, approve, note=""):
        """marco's answer to a proposal. Approving re-checks the safety net at today's price, then trades."""
        p = next((x for x in proposals(self.store, limit=500) if x.get("id") == proposal_id), None)
        if not p:
            return {"ok": False, "why": "no such proposal"}
        if p["status"] != "pending":
            return {"ok": False, "why": f"already {p['status']}"}
        if not approve:
            self.store.update("agent_proposals", {"id": proposal_id}, {"status": "declined", "note": note[:500],
                                                                      "decided_at": now()})
            return {"ok": True, "status": "declined"}
        if not self.broker.clock()["is_open"]:
            return {"ok": False, "why": "the market is closed, so it can't trade now"}
        account, positions = self.broker.account(), self.desk_positions()
        guard = self._guard(account, positions)
        guard.trades_today = max(0, guard.trades_today)
        a = {k: p[k] for k in ("symbol", "direction", "dollars", "stop_pct", "target_pct", "hold", "reason")}
        result = self._place(a, guard, p.get("agent_run"), tell=False)
        status = "approved" if result.get("done") else "failed"
        self.store.update("agent_proposals", {"id": proposal_id}, {"status": status, "note": note[:500],
                                                                  "decided_at": now(), "result": result})
        return {"ok": result.get("done", False), "status": status, "result": result}

    def _place(self, a, guard, run_id, tell=True):
        symbol, direction = a["symbol"].upper(), a["direction"]
        stop_pct, target_pct = float(a["stop_pct"]) / 100, float(a["target_pct"]) / 100
        if not 0.005 <= target_pct <= 0.5:
            return {"done": False, "why": "target must be 0.5% to 50% from entry"}
        price = self.broker.latest_prices([symbol]).get(symbol)
        ok, why, qty = guard.approve(symbol, direction, float(a["dollars"]), price, stop_pct, self.broker.asset(symbol))
        row = {"bot": "claude", "symbol": symbol, "side": "buy" if direction == "long" else "sell_short",
               "submitted_at": now(), "reason": a["reason"][:1000],
               "details": {"direction": direction, "dollars_asked": a["dollars"], "stop_pct": a["stop_pct"],
                           "target_pct": a["target_pct"], "hold": a["hold"], "guard": why, "agent_run": run_id,
                           "strategy": a.get("strategy") or None}}
        if not ok:
            self.store.insert("orders", {**row, "status": "rejected_by_risk"})
            return {"done": False, "why": why}
        sign = 1 if direction == "long" else -1
        stop, target = price * (1 - sign * stop_pct), price * (1 + sign * target_pct)
        order = self.broker.bracket_order(symbol, "buy" if direction == "long" else "sell", qty, stop, target,
                                          f"claude-{symbol}-{now():%Y%m%d%H%M%S}")
        self.store.insert("orders", {**row, **order, "side": row["side"],
                                     "details": {**row["details"], "stop": round(stop, 2), "target": round(target, 2)}})
        state = self.store.get_state(self.STATE)
        state.setdefault("positions", {})[symbol] = {
            "direction": direction, "hold": a["hold"], "stop": round(stop, 2), "target": round(target, 2),
            "reason": a["reason"][:500], "opened": now().astimezone(ET).strftime("%Y-%m-%d %H:%M")}
        self.store.set_state(self.STATE, state)
        guard.trades_today += 1
        guard.positions[symbol] = {"market_value": sign * qty * price}
        if tell:
            label = f" ({a['strategy']})" if a.get("strategy") else ""
            notify(f"Claude opened a trade{label}", "Claude opened a new trade. Tap to see it.",
                   detail=f"{'Bought' if direction == 'long' else 'Shorted'} {qty:g} {symbol} at about ${price:,.2f} "
                          f"({a['hold']} trade). Stop ${stop:,.2f}, target ${target:,.2f}."
                          f"\n\n{a.get('report') or a['reason']}", store=self.store)
        return {"done": True, "qty": qty, "price": price, "stop": round(stop, 2), "target": round(target, 2), "note": why}

    @one_at_a_time
    def close(self, symbol, reason, run_id=None):
        from ..executor import PREFIX, sleeve_qty

        symbol = symbol.upper()
        mine = self.desk_positions().get(symbol)
        if not mine:
            return {"done": False, "why": f"not holding {symbol}"}
        if sleeve_qty(self.store.get_state("strategy_book") or {}).get(symbol):
            # the approved strategies hold this symbol too: cancel only the desk's stop and target, sell only its shares
            self.broker.cancel_orders(symbol, keep_prefix=PREFIX)
            qty = mine["qty"]
            order = self.broker.market_order(symbol, "sell" if qty > 0 else "buy", qty=abs(qty),
                                             client_order_id=f"claude-close-{symbol}-{now():%Y%m%d%H%M%S}")
        else:
            order = self.broker.close_position(symbol)
        self.store.insert("orders", {**order, "bot": self.BOT, "side": "close", "submitted_at": now(),
                                     "reason": reason[:1000], "details": {"agent_run": run_id}})
        state = self.store.get_state(self.STATE)
        state.get("positions", {}).pop(symbol, None)
        self.store.set_state(self.STATE, state)
        notify(f"Claude closed {symbol}", "Claude closed a trade. Tap to see it.", detail=reason, store=self.store)
        return {"done": True, "order_status": order.get("status")}

    def _call(self, name, a, guard, run_id, kind):
        if name in TRADING_TOOLS and kind == "review":
            return {"error": "the market is closed; no trading in the review"}, True
        if name in TRADING_TOOLS and not self.market_open():
            return {"error": "the market is closed"}, True
        try:
            if name == "look_up_prices":
                return self._prices(a["symbols"]), False
            if name == "today_chart":
                return self._chart(a["symbol"]), False
            if name == "read_news":
                return self._news(a["symbols"], a.get("hours", 24)), False
            if name == "find_movers":
                return self.broker.movers(), False
            if name == "place_trade":
                return self._trade(a, guard, run_id), False
            if name == "close_position":
                return self.close(a["symbol"], a["reason"], run_id), False
            if name == "write_journal":
                self.store.insert("agent_journal", {"ts": now(), "kind": a["kind"], "text": a["text"][:4000],
                                                    "desk": self.DESK})
                return {"saved": True}, False
            if name == "propose_limit_change":
                out = propose_limit(self.store, self.s, a["limit"], a["value"], a["reason"], by=f"{self.DESK} desk")
                return out, not out["ok"]
            return {"error": f"unknown tool {name}"}, True
        except Exception as e:
            return {"error": f"{type(e).__name__}: {e}"[:500]}, True

    # One run

    @one_at_a_time
    def run(self, kind="check"):
        """Let Claude look and act. Saves the run (what it did, why, and what it cost) to agent_runs."""
        spent = spent_today(self.store, self.DESK)
        if spent >= self.daily_cap:
            return {"kind": kind, "status": "skipped", "summary": f"daily Claude budget used (${spent:.2f})"}
        run = self.store.insert("agent_runs", {"ts": now(), "kind": kind, "status": "running", "cost": 0,
                                               "desk": self.DESK})
        run_id = run["id"] if run else None
        account, positions = self.broker.account(), self.desk_positions()
        state = self.store.get_state(self.STATE)
        if any(s not in positions for s in state.get("positions", {})):  # a stop or target filled at Alpaca
            state["positions"] = {s: p for s, p in state["positions"].items() if s in positions}
            self.store.set_state(self.STATE, state)
        guard = self._guard(account, positions)
        messages = [{"role": "user", "content": [
            {"type": "text", "text": f"<context>\n{self.context(kind, account, positions, guard)}\n</context>"},
            {"type": "text", "text": self.KIND_PROMPTS[kind]}]}]
        actions, summary, status, cost, calls, tokens = [], "", "ok", 0.0, 0, [0, 0]
        try:
            while True:
                response = self.client.beta.messages.create(
                    model=self.model, max_tokens=16000, system=self.SYSTEM, tools=self.TOOLS, messages=messages,
                    output_config={"effort": "medium" if kind == "check" else "high"},
                    cache_control={"type": "ephemeral"},
                    betas=["server-side-fallback-2026-07-01"], fallbacks="default")
                cost += cost_of(self.model, response.usage)
                tokens[0] += getattr(response.usage, "input_tokens", 0) or 0
                tokens[1] += getattr(response.usage, "output_tokens", 0) or 0
                messages.append({"role": "assistant",
                                 "content": [b.model_dump(mode="json", exclude_none=True) for b in response.content]})
                text = "\n\n".join(b.text for b in response.content if b.type == "text")
                uses = [b for b in response.content if b.type == "tool_use"]
                if response.stop_reason == "refusal":
                    summary, status = text or "Claude declined to continue.", "refused"
                    break
                if response.stop_reason != "tool_use" or not uses:
                    summary = text
                    break
                results = []
                for b in uses:
                    calls += 1
                    if calls > MAX_TOOL_CALLS:
                        out, err = {"error": f"tool budget of {MAX_TOOL_CALLS} used; finish with a summary"}, True
                    elif spent + cost >= self.daily_cap:
                        out, err = {"error": "daily Claude budget used; finish with a summary now"}, True
                    else:
                        out, err = self._call(b.name, b.input, guard, run_id, kind)
                    if b.name in ("place_trade", "close_position", "write_journal") or err:
                        actions.append({"tool": b.name, "input": b.input, "result": out})
                    results.append({"type": "tool_result", "tool_use_id": b.id,
                                    "content": json.dumps(out, default=str), **({"is_error": True} if err else {})})
                messages.append({"role": "user", "content": results})
        except anthropic.APIStatusError as e:
            summary, status = f"Claude API error {e.status_code}: {e.message}"[:500], "error"
        except anthropic.APIConnectionError:
            summary, status = "Couldn't reach the Claude API.", "error"
        except Exception:
            summary, status = traceback.format_exc(limit=3)[-800:], "error"
        result = {"kind": kind, "status": status, "summary": summary[:4000], "actions": actions,
                  "cost": round(cost, 6), "tokens_in": tokens[0], "tokens_out": tokens[1], "tool_calls": calls}
        self.store.update("agent_runs", {"id": run_id}, {k: v for k, v in result.items() if k != "kind"})
        return result


def _market(store):
    from ..market import current

    g = current(store)
    return {k: g.get(k) for k in ("level", "text", "as_of", "spy_vs_200d", "swings_vs_usual", "spy_from_high")} if g else "not measured yet"


def _tested(p):
    from ..research.playbook_tests import label

    return label(p)


def _reader(store):
    """The market reader (mackie/regime.py) and tonight's gate calls (mackie/agent/gate.py), for the desks."""
    from ..regime import current

    r = current(store)
    if not r:
        return "no reading yet"
    out = {k: r.get(k) for k in ("as_of", "state", "probs", "since", "days_in_state")}
    out["typical_daily_move"] = {k: (v or {}).get("typical_move") for k, v in (r.get("looks") or {}).items()}
    out["caution"] = "new and unproven: a model of SPY's daily returns, not yet judged against results"
    from .gate import latest

    g = latest(store)
    if g:
        out["gate_tonight"] = {"summary": g.get("summary"),
                               "held": [c["name"] for c in g["calls"].values() if c["call"] == "hold"]}
    return out


def proposals(store, limit=100):
    """Newest first. Pending ones past their time are marked expired as they are read."""
    rows = store.recent("agent_proposals", limit=limit)
    t = now()
    for p in rows:
        if p.get("status") == "pending" and p.get("expires_at") and _time(p["expires_at"]) <= t:
            p["status"] = "expired"
            store.update("agent_proposals", {"id": p["id"]}, {"status": "expired"})
    return rows


def active_playbook(store, desk="stocks"):
    from .desk import active

    # Strategies from research run on the paper desk as coded (mackie/paper.py), so Claude doesn't trade them
    return [p for p in active(store) if (p.get("desk") or "stocks") == desk and p.get("source") != "research"]


def pending_proposals(store):
    return [p for p in proposals(store) if p.get("status") == "pending"]


def _time(v):
    v = datetime.fromisoformat(v) if isinstance(v, str) else v
    return v if v.tzinfo else v.replace(tzinfo=ZoneInfo("UTC"))


@one_at_a_time
def close_day_trades(settings, broker, store, t=None):
    """At 15:50 ET the code sells Claude's day trades, so nothing meant for one day is held overnight."""
    t = (t or now()).astimezone(ET)
    if t.time() < DAY_CLOSE:
        return []
    state = store.get_state("claude")
    trader = ClaudeTrader(settings, broker, store, client=object())  # closing needs no API calls
    held = trader.desk_positions()
    day = [s for s, p in state.get("positions", {}).items() if p.get("hold") == "day" and s in held]
    return [s for s in day if trader.close(s, "day trade: sold before the close (15:50 ET rule)")["done"]]


def due(settings, store, is_open, t=None):
    """Which run, if any, is due now: open, check, review or None."""
    if settings.claude_share <= 0:
        return None
    t = (t or now()).astimezone(ET)
    today = t.date().isoformat()
    state = store.get_state("claude")
    if is_open:
        if state.get("open_date") != today:
            return "open"
        last = state.get("last_check")
        if not last or t - datetime.fromisoformat(last) >= timedelta(minutes=settings.agent_every_minutes):
            return "check"
        return None
    if state.get("open_date") == today and state.get("review_date") != today and t.time() >= time(16, 0):
        return "review"
    return None


@one_at_a_time
def run_due(settings, broker, store, client=None, t=None):
    """Called by the worker every loop. Runs whatever is due and records it in bot_state "claude"."""
    is_open = broker.clock()["is_open"]
    closed = close_day_trades(settings, broker, store, t) if is_open else []
    kind = due(settings, store, is_open, t)
    if kind is None:
        return {"kind": None, "closed": closed}
    t = (t or now()).astimezone(ET)
    state = store.get_state("claude")
    state.update({"open_date": t.date().isoformat()} if kind == "open" else {})
    state.update({"review_date": t.date().isoformat()} if kind == "review" else {"last_check": t.isoformat()})
    store.set_state("claude", state)  # saved first, so a crash can't make it retry every minute
    result = ClaudeTrader(settings, broker, store, client).run(kind)
    if kind == "review" and result.get("status") == "ok":
        notify("Claude's day is reviewed", "Claude reviewed today's trading. Tap to read it.",
               detail=result.get("summary"), store=store)
    return {**result, "closed": closed}
