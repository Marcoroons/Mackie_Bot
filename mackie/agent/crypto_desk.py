"""The crypto desk: Claude trading crypto in its own Alpaca paper account, around the clock.

Same loop as the stocks desk (mackie/agent/trader.py), with these differences:
- It runs every day of the week: a plan at the first check of each UTC day, a check every CRYPTO_EVERY_MINUTES,
  and a review of the previous day before the next plan.
- Long only, because Alpaca can't short crypto. Sizes can be fractional.
- Alpaca can't attach a stop and target to a crypto order, so the worker checks them every minute and sells
  (check_exits). If the worker is down, nothing protects the position until it's back.
- Its own safety net (CryptoGuard), daily spend cap (CRYPTO_DAILY_SPEND) and trade limit (CRYPTO_MAX_TRADES).
"""
import json
from datetime import datetime, timedelta, timezone

import numpy as np

from ..limits import TOOL as LIMIT_TOOL

from ..notify import notify
from ..risk import AgentGuard
from ..store import now
from .trader import ClaudeTrader, _market, active_playbook, et_day_start, spent_today

SYSTEM = """You run the crypto desk of marco's Alpaca paper-trading account (practice money): a separate account
that trades crypto against the US dollar, around the clock, every day.

Goal: beat buying and holding bitcoin over months on a risk-adjusted basis (better return for the risk taken), not
to trade a lot. Holding cash, holding BTC, or doing nothing on a check are all fine decisions. Most checks should
change nothing.

What you can do:
- Buy the coins listed in <context> allowed_symbols, as a swing trade held until its stop, its target or you sell.
  You can't short crypto on Alpaca.
- Every trade has a stop and a target. The code checks them every minute and sells when one is hit. Crypto moves a
  lot, so pick a stop where the idea is proven wrong (often 1.5 to 3x the coin's normal daily move).
- Size it yourself: the most you'd lose at the stop should fit the trade's conviction. The safety net trims
  anything too big. Coins move together, so several coins at once is mostly one bet on crypto.

The safety net (enforced by code, you can't change it): a cap per position, a cap on loss per trade at the stop,
a cap on total invested, a daily trade limit, a daily loss stop and a drawdown stop that halt new trades. Selling is
always allowed. Your <context> shows the live numbers. If a limit keeps getting in the way of good trades, or looks
too loose, you may call propose_limit_change once with the evidence; marco decides and the limit stands until then.

Costs: each buy and sell costs about 0.25% in fees and spread, so a round trip is about 0.5%. Trade only when the
expected move is well above that. Each check also costs real money in API calls.

marco steers you through the playbook (strategies you agreed on in the desk chat: run every active one, and pass its
name as place_trade's strategy) and marcos_instructions (follow them unless they'd break the safety net).

Write reasons and journal entries for marco in plain English: one or two short sentences, the why, and what would
make you change your mind. Your lessons are read back to you every morning, so make them specific and useful."""

KIND_PROMPTS = {
    "open": "First check of the day (UTC). Read your lessons, the account and the news on what you hold, write "
            "today's plan with write_journal(kind=plan) (a few lines: market view, what you're watching, what would "
            "make you act), then act on it if there's a trade worth making now.",
    "check": "Routine check. Look at your positions and your plan, and act only if something has changed or a setup "
             "you planned for is here. Finish with one line on what you did and why.",
    "review": "Yesterday (UTC) is over. Review it: what you did, what worked, what didn't and why. Save one to three "
              "lessons with write_journal(kind=lesson) only if you learned something new (don't repeat old ones), "
              "then finish with a short summary for marco. Don't trade in the review.",
}

_SYMBOLS = {"type": "array", "items": {"type": "string"}, "maxItems": 12}
TOOLS = [
    {"name": "look_up_prices", "description": "Latest price and recent history for up to 12 coins: today's move, "
     "returns over 1 week to 1 year, normal daily move (volatility), and distance from the 50 and 200 day averages.",
     "input_schema": {"type": "object", "properties": {"symbols": _SYMBOLS}, "required": ["symbols"]}},
    {"name": "today_chart", "description": "The last 24 hours of one coin in 1-hour bars (open, high, low, close, "
     "volume).", "input_schema": {"type": "object", "properties": {"symbol": {"type": "string"}}, "required": ["symbol"]}},
    {"name": "read_news", "description": "Recent crypto headlines (with summaries) for up to 12 coins.",
     "input_schema": {"type": "object", "properties": {"symbols": _SYMBOLS,
                      "hours": {"type": "integer", "minimum": 1, "maximum": 72}}, "required": ["symbols"]}},
    {"name": "place_trade", "description": "Buy a coin with a stop and a target. The safety net may trim the size "
     "or refuse it; the result says what happened.",
     "input_schema": {"type": "object", "properties": {
         "symbol": {"type": "string", "description": "e.g. BTC/USD"},
         "dollars": {"type": "number", "description": "How much to put in, before the safety net trims it."},
         "stop_pct": {"type": "number", "description": "Stop distance below entry in percent, 1 to 20."},
         "target_pct": {"type": "number", "description": "Target distance above entry in percent."},
         "reason": {"type": "string", "description": "For marco: why, and what would prove you wrong."},
         "strategy": {"type": "string", "description": "The playbook strategy's name, if this trade comes from one."},
         "report": {"type": "string", "description": "Full report for marco: the strategy, why now, what you expect "
                    "and when, the dollars lost if the stop is hit, and what would make you exit early. A few short "
                    "paragraphs."}},
         "required": ["symbol", "dollars", "stop_pct", "target_pct", "reason", "report"]}},
    {"name": "close_position", "description": "Sell a whole position now.",
     "input_schema": {"type": "object", "properties": {"symbol": {"type": "string"}, "reason": {"type": "string"}},
                      "required": ["symbol", "reason"]}},
    {"name": "write_journal", "description": "Save today's plan, a note, or a lesson for future days.",
     "input_schema": {"type": "object", "properties": {"kind": {"type": "string", "enum": ["plan", "note", "lesson"]},
                      "text": {"type": "string"}}, "required": ["kind", "text"]}},
    LIMIT_TOOL,
]


def utc_day_start(t=None):
    t = (t or now()).astimezone(timezone.utc)
    return t.replace(hour=0, minute=0, second=0, microsecond=0)


class CryptoGuard(AgentGuard):
    """The stocks safety net, adapted: the whole crypto account is the budget, long only, fractional sizes,
    wider stops, and its own daily trade limit."""

    STOP_RANGE = (0.01, 0.20)
    MIN_ORDER = 10.0  # dollars

    @property
    def budget(self):
        return self.account["equity"]

    def limits(self):
        out = super().limits()
        out["trades_left_today"] = max(0, self.s.crypto_max_trades - self.trades_today)
        return out

    def approve(self, symbol, dollars, price, stop_pct, asset=None, allowed=()):
        if self.risk.halted:
            return False, f"halted: {self.risk.halt_reason}", 0
        if self.trades_today >= self.s.crypto_max_trades:
            return False, f"already made {self.trades_today} trades today (limit {self.s.crypto_max_trades})", 0
        if allowed and symbol not in allowed:
            return False, f"{symbol} isn't on the desk's list ({', '.join(allowed)})", 0
        if symbol in self.positions:
            return False, f"already holding {symbol}; sell it first to change it", 0
        if not price or price <= 0:
            return False, f"no price for {symbol}", 0
        if not self.STOP_RANGE[0] <= stop_pct <= self.STOP_RANGE[1]:
            return False, f"stop must be {self.STOP_RANGE[0]:.0%} to {self.STOP_RANGE[1]:.0%} below entry", 0
        if asset is not None and not asset.get("tradable"):
            return False, f"{symbol} isn't tradable on Alpaca", 0
        eq = self.account["equity"]
        caps = {"the one-position cap": eq * self.s.max_position_pct,
                "the loss-per-trade cap": self.budget * self.s.risk_per_trade / stop_pct,
                "the total-invested cap": eq * self.s.max_exposure - self.invested,
                "cash": self.account["buying_power"]}
        room = min(caps.values())
        amount = min(dollars, room)
        if amount < self.MIN_ORDER:
            return False, f"no room: {min(caps, key=caps.get)} leaves ${max(room, 0):,.0f}", 0
        qty = float(np.floor(amount / price * 1e6) / 1e6)
        if asset and asset.get("min_order_size") and qty < asset["min_order_size"]:
            return False, f"below Alpaca's minimum order for {symbol}", 0
        trimmed = "" if dollars <= room else f" (trimmed from ${dollars:,.0f} by {min(caps, key=caps.get)})"
        return True, f"ok: {qty:g} {symbol.split('/')[0]}, about ${qty * price:,.0f}{trimmed}", qty


class CryptoTrader(ClaudeTrader):
    DESK, STATE, BOT = "crypto", "claude_crypto", "claude-crypto"
    SYSTEM, TOOLS, KIND_PROMPTS = SYSTEM, TOOLS, KIND_PROMPTS

    @property
    def daily_cap(self):
        return self.s.crypto_daily_spend

    def market_open(self):
        return True

    def _guard(self, account, positions):
        trades = [o for o in self.store.recent("orders", ts_col="submitted_at", since=et_day_start())
                  if o.get("bot") == self.BOT and o.get("status") != "rejected_by_risk" and o.get("side") != "close"]
        state = self.store.get_state(self.STATE)
        peak = max(float(state.get("peak") or 0), account["equity"])
        if peak != state.get("peak"):
            state["peak"] = peak
            self.store.set_state(self.STATE, state)
        return CryptoGuard(self.s, account, positions, peak, len(trades))

    def context(self, kind, account, positions, guard):
        t = now().astimezone(timezone.utc)
        state = self.store.get_state(self.STATE)
        mine = state.get("positions", {})
        held = [{"symbol": sym, "qty": p["qty"], "entry": p["avg_entry_price"], "price": p["current_price"],
                 "pl": round(p["unrealized_pl"], 2),
                 "pl_pct": round(100 * p["unrealized_pl"] / abs(p["avg_entry_price"] * p["qty"]), 2) if p["qty"] else 0,
                 "opened": mine.get(sym, {}).get("opened"), "stop": mine.get(sym, {}).get("stop"),
                 "target": mine.get(sym, {}).get("target"), "your_reason": mine.get(sym, {}).get("reason")}
                for sym, p in positions.items()]
        journal = self.journal(since=utc_day_start())
        lessons = [r["text"] for r in self.journal() if r.get("kind") == "lesson"][:20]
        trades = [f"{o['submitted_at']}: {o.get('side')} {o.get('qty') or ''} {o['symbol']} ({o.get('status')}): "
                  f"{o.get('reason')}" for o in self.store.recent("orders", ts_col="submitted_at", limit=60)
                  if o.get("bot") == self.BOT][:15]
        perf = None
        start = state.get("start")
        if start and start.get("btc"):
            btc = self.broker.latest_prices(["BTC/USD"]).get("BTC/USD")
            if btc:
                perf = {"since": start["date"], "account_pct": round(100 * (account["equity"] / start["equity"] - 1), 2),
                        "btc_pct": round(100 * (btc / start["btc"] - 1), 2)}
        return json.dumps({
            "run": kind, "time_utc": t.strftime("%a %Y-%m-%d %H:%M"),
            "account": {**{k: round(v, 2) for k, v in account.items()},
                        "today_pct": round(100 * (account["equity"] / account["last_equity"] - 1), 2)
                        if account.get("last_equity") else None},
            "performance_vs_btc": perf, "positions": held, "allowed_symbols": list(self.s.crypto_symbols),
            "safety_net": guard.limits(),
            "us_stock_market_stress": _market(self.store),  # for context only; crypto's cap isn't cut
            "todays_plan_and_notes": [f"[{r['kind']}] {r['text']}" for r in reversed(journal) if r["kind"] != "lesson"],
            "your_lessons": lessons, "your_recent_trades": trades,
            "spent_on_claude_today": f"${spent_today(self.store, self.DESK):.2f} of ${self.daily_cap:.2f}",
            "playbook": [{k: p.get(k) for k in ("id", "name", "rules", "symbols", "why")}
                         for p in active_playbook(self.store, self.DESK)],
            "marcos_instructions": (self.store.get_state("claude_instructions") or {}).get("text") or "none",
        }, default=str, indent=1)

    def _prices(self, symbols):
        from ..crypto import slash

        symbols = [slash(s) for s in symbols][:12]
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
            out[s] = {"price": price, "today_pct": round(100 * (price / c.iloc[-1] - 1), 2) if price else None,
                      "return_pct": {"1w": ret(7), "1m": ret(30), "3m": ret(90), "1y": ret(365)},
                      "normal_daily_move_pct": round(100 * float(np.std(daily.tail(30))), 2),
                      "vs_50d_avg_pct": round(100 * (c.iloc[-1] / c.tail(50).mean() - 1), 2) if len(c) >= 50 else None,
                      "vs_200d_avg_pct": round(100 * (c.iloc[-1] / c.tail(200).mean() - 1), 2) if len(c) >= 200 else None}
        return out

    def _chart(self, symbol):
        from ..crypto import slash

        bars = self.broker.hourly_bars(slash(symbol), hours=24)
        if bars is None or bars.empty:
            return {"symbol": slash(symbol), "bars": "no bars"}
        return {"symbol": slash(symbol), "bars_1h_utc": [
            [i.strftime("%m-%d %H:%M"), *(round(float(r[k]), 6) for k in ("open", "high", "low", "close")),
             round(float(r["volume"]), 4)] for i, r in bars.tail(24).iterrows()]}

    def _news(self, symbols, hours=24):
        items = self.broker.latest_news(symbols[:12], now() - timedelta(hours=min(hours or 24, 72)))
        return [{"time": str(n["created_at"])[:16], "symbols": n["symbols"][:5], "headline": n["headline"],
                 "summary": (n["summary"] or "")[:300]} for n in items[-30:]]

    def _trade(self, a, guard, run_id):
        return self._place(a, guard, run_id)

    def _place(self, a, guard, run_id, tell=True):
        from ..crypto import slash

        symbol = slash(a["symbol"])
        stop_pct, target_pct = float(a["stop_pct"]) / 100, float(a["target_pct"]) / 100
        if not 0.01 <= target_pct <= 1.0:
            return {"done": False, "why": "target must be 1% to 100% above entry"}
        price = self.broker.latest_prices([symbol]).get(symbol)
        ok, why, qty = guard.approve(symbol, float(a["dollars"]), price, stop_pct, self.broker.asset(symbol),
                                     tuple(self.s.crypto_symbols))
        row = {"bot": self.BOT, "symbol": symbol, "side": "buy", "submitted_at": now(), "reason": a["reason"][:1000],
               "details": {"direction": "long", "dollars_asked": a["dollars"], "stop_pct": a["stop_pct"],
                           "target_pct": a["target_pct"], "hold": "swing", "guard": why, "agent_run": run_id,
                           "strategy": a.get("strategy") or None}}
        if not ok:
            self.store.insert("orders", {**row, "status": "rejected_by_risk"})
            return {"done": False, "why": why}
        stop, target = price * (1 - stop_pct), price * (1 + target_pct)
        order = self.broker.buy(symbol, qty, f"claude-crypto-{symbol.replace('/', '')}-{now():%Y%m%d%H%M%S}")
        self.store.insert("orders", {**row, **order, "symbol": symbol, "side": "buy",
                                     "details": {**row["details"], "stop": stop, "target": target}})
        state = self.store.get_state(self.STATE)
        state.setdefault("positions", {})[symbol] = {
            "direction": "long", "hold": "swing", "stop": stop, "target": target, "reason": a["reason"][:500],
            "strategy": a.get("strategy") or None, "opened": now().astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")}
        self.store.set_state(self.STATE, state)
        guard.trades_today += 1
        guard.positions[symbol] = {"market_value": qty * price}
        if tell:
            label = f" ({a['strategy']})" if a.get("strategy") else ""
            notify(f"Claude bought {symbol}{label}", "The crypto desk opened a trade. Tap to see it.",
                   detail=f"Bought {qty:g} {symbol} at about ${price:,.2f}. Stop ${stop:,.2f}, target ${target:,.2f}."
                          f"\n\n{a.get('report') or a['reason']}", store=self.store)
        return {"done": True, "qty": qty, "price": price, "stop": stop, "target": target, "note": why}

    def close(self, symbol, reason, run_id=None):
        from ..crypto import slash

        return super().close(slash(symbol), reason, run_id)


def check_exits(broker, store):
    """Sells any crypto position whose stop or target was hit. The worker calls it every minute."""
    state = store.get_state(CryptoTrader.STATE)
    mine = state.get("positions", {})
    if not mine:
        return []
    held = broker.positions()
    for sym in [s for s in mine if s not in held]:  # sold elsewhere (Alpaca dashboard, or by hand)
        mine.pop(sym)
    if not mine:
        store.set_state(CryptoTrader.STATE, state)
        return []
    prices = broker.latest_prices(list(mine))
    trader = CryptoTrader.__new__(CryptoTrader)  # selling needs no API calls
    trader.broker, trader.store = broker, store
    done = []
    for sym, p in list(mine.items()):
        price = prices.get(sym)
        if price is None:
            continue
        if p.get("stop") and price <= p["stop"]:
            why = f"stop hit: {sym} at ${price:,.2f}, stop ${p['stop']:,.2f}"
        elif p.get("target") and price >= p["target"]:
            why = f"target hit: {sym} at ${price:,.2f}, target ${p['target']:,.2f}"
        else:
            continue
        if trader.close(sym, why)["done"]:
            done.append(sym)
    return done


def due(settings, store, t=None):
    """open (first check of a UTC day), check, review (yesterday, before the next plan) or None."""
    if not settings.crypto_on:
        return None
    t = (t or now()).astimezone(timezone.utc)
    today, yesterday = t.date().isoformat(), (t.date() - timedelta(days=1)).isoformat()
    state = store.get_state(CryptoTrader.STATE)
    if state.get("open_date") == yesterday and state.get("review_date") != yesterday:
        return "review"
    if state.get("open_date") != today:
        return "open"
    last = state.get("last_check")
    if not last or t - datetime.fromisoformat(last) >= timedelta(minutes=settings.crypto_every_minutes):
        return "check"
    return None


def run_due(settings, broker, store, client=None, t=None):
    """Called by the worker every loop: checks stops and targets, then runs whatever is due."""
    closed = check_exits(broker, store)
    kind = due(settings, store, t)
    if kind is None:
        return {"kind": None, "closed": closed}
    t = (t or now()).astimezone(timezone.utc)
    state = store.get_state(CryptoTrader.STATE)
    if kind == "review":
        state["review_date"] = (t.date() - timedelta(days=1)).isoformat()
    else:
        state["last_check"] = t.isoformat()
        if kind == "open":
            state["open_date"] = t.date().isoformat()
    if not state.get("start"):  # first run: the point performance vs bitcoin is measured from
        try:
            state["start"] = {"date": t.date().isoformat(), "equity": broker.account()["equity"],
                              "btc": broker.latest_prices(["BTC/USD"]).get("BTC/USD")}
        except Exception:
            pass
    store.set_state(CryptoTrader.STATE, state)  # saved first, so a crash can't make it retry every minute
    result = CryptoTrader(settings, broker, store, client).run(kind)
    if kind == "review" and result.get("status") == "ok":
        notify("Crypto desk: yesterday reviewed", "The crypto desk reviewed yesterday. Tap to read it.",
               detail=result.get("summary"), store=store)
    return {**result, "closed": closed}
