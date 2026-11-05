"""Runs the three bots. One `tick` = check the market, run each bot once, save a snapshot for the dashboard.

GitHub Actions calls `python -m mackie tick` every 10 minutes during market hours.
"""
import math
import traceback
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from .risk import RiskManager
from .store import now
from .strategies import intraday_orb, news_sentiment, weekly_momentum

ET = ZoneInfo("America/New_York")
WEEKLY_NOT_BEFORE = time(10, 0)  # let the open settle before rebalancing
NEWS_MAX_ARTICLES_PER_RUN = 25
NEWS_MAX_AGE = timedelta(hours=18)  # don't trade on stale news


@dataclass
class Context:
    settings: object
    broker: object
    store: object
    risk: RiskManager
    run_id: object
    now_et: datetime
    positions: dict

    def refresh_positions(self):
        self.positions = self.broker.positions()

    def bot_positions(self, bot):
        return {s: p for s, p in self.positions.items() if self.settings.bot_for_symbol(s) == bot}

    def signal(self, bot, symbol, decision):
        self.store.insert(
            "signals",
            {"run_id": self.run_id, "bot": bot, "symbol": symbol, "ts": now(), "action": decision.get("action", "hold"),
             "reason": decision.get("reason", ""),
             "details": {k: round(v, 4) if isinstance(v, float) else v for k, v in decision.items() if k not in ("action", "reason")}},
        )

    def order(self, bot, order, reason):
        self.store.insert("orders", dict(order, bot=bot, reason=reason, submitted_at=now(), run_id=self.run_id))

    def rejected(self, bot, symbol, side, reason):
        self.store.insert("orders", {"bot": bot, "symbol": symbol, "side": side, "status": "rejected_by_risk",
                                     "reason": reason, "submitted_at": now(), "run_id": self.run_id})

    def close(self, bot, symbol, reason):
        self.order(bot, self.broker.close_position(symbol), reason)

    def order_id(self, bot, symbol):
        return f"{bot}-{symbol}-{self.now_et:%Y%m%d%H%M%S}"


# Intraday: opening range breakout

def run_intraday(ctx):
    s = ctx.settings
    state = ctx.store.get_state("intraday")
    today = ctx.now_et.date().isoformat()
    if state.get("date") != today:
        state = {"date": today, "traded": []}
    session_open = ctx.now_et.replace(hour=9, minute=30, second=0, microsecond=0)
    bars = ctx.broker.minute_bars_today(s.intraday_symbols, session_open)
    held = ctx.bot_positions("intraday")
    budget_left = ctx.risk.bot_budget(s.alloc_intraday) - sum(p["market_value"] for p in held.values())

    for symbol in s.intraday_symbols:
        d = intraday_orb.decide(bars.get(symbol), ctx.now_et, symbol in held, symbol in state["traded"])
        ctx.signal("intraday", symbol, d)
        if d["action"] == "close":
            ctx.close("intraday", symbol, d["reason"])
        elif d["action"] == "buy":
            qty = ctx.risk.size_by_risk(s.alloc_intraday, d["entry"], d["stop"])
            qty = min(qty, math.floor(max(budget_left, 0) / d["entry"]))
            ok, why = ctx.risk.approve_buy(symbol, qty * d["entry"], d["entry"])
            if not ok or qty < 1:
                ctx.rejected("intraday", symbol, "buy", why if not ok else "position size rounds to 0 shares")
                continue
            order = ctx.broker.bracket_buy(symbol, qty, d["stop"], d["target"], ctx.order_id("intraday", symbol))
            ctx.order("intraday", order, d["reason"])
            state["traded"].append(symbol)
            budget_left -= qty * d["entry"]
    ctx.store.set_state("intraday", state)


# Weekly: dual momentum

def run_weekly(ctx, force=False):
    s = ctx.settings
    state = ctx.store.get_state("weekly")
    year, week, _ = ctx.now_et.isocalendar()
    week_key = f"{year}-W{week:02d}"
    if not force and (state.get("week") == week_key or ctx.now_et.time() < WEEKLY_NOT_BEFORE):
        return
    closes = ctx.broker.daily_closes(s.weekly_symbols)
    pick, momentum = weekly_momentum.decide(closes, s.weekly_risky, s.weekly_safe, s.weekly_cash)
    if pick is None:
        ctx.signal("weekly", "-", {"action": "hold", "reason": "not enough price history"})
        return
    ctx.signal("weekly", pick, {"action": "target", "reason": f"hold {pick} this week", "momentum": momentum})

    held = ctx.bot_positions("weekly")
    for symbol in held:
        if symbol != pick:
            ctx.close("weekly", symbol, f"rotating into {pick}")
    target = ctx.risk.bot_budget(s.alloc_weekly)
    current = held.get(pick, {}).get("market_value", 0.0)
    to_buy = target - current
    if to_buy > max(100.0, 0.02 * target):
        price = float(closes[pick].iloc[-1])
        ok, why = ctx.risk.approve_buy(pick, to_buy, price, max_pct=s.alloc_weekly)
        if ok:
            order = ctx.broker.market_order(pick, "buy", notional=to_buy, client_order_id=ctx.order_id("weekly", pick))
            ctx.order("weekly", order, f"rebalance to {s.alloc_weekly:.0%} of equity")
        else:
            ctx.rejected("weekly", pick, "buy", why)
    ctx.store.set_state("weekly", {"week": week_key, "pick": pick, "momentum": momentum})


# News: Claude-scored headlines

def run_news(ctx, scorer):
    s = ctx.settings
    state = ctx.store.get_state("news")
    held = ctx.bot_positions("news")
    holdings = {k: v for k, v in state.get("holdings", {}).items() if k in held}  # bracket exits drop out
    for symbol in held:
        holdings.setdefault(symbol, {"entry_date": ctx.now_et.date().isoformat()})

    since = datetime.fromisoformat(state["last_seen"]) if state.get("last_seen") else now() - timedelta(hours=1)
    articles = ctx.broker.latest_news(s.news_symbols, since + timedelta(seconds=1))
    seen = ctx.store.seen_news_ids([a["id"] for a in articles])
    fresh = [a for a in articles if a["id"] not in seen][:NEWS_MAX_ARTICLES_PER_RUN]

    scored = []
    if fresh and scorer is None:
        print("ANTHROPIC_API_KEY not set: news is fetched but not scored or traded.")
    for article in fresh if scorer else []:
        for symbol in [x for x in article["symbols"] if x in s.news_symbols][:2]:
            result = scorer.score(symbol, article)
            if result is None:
                continue
            row = {"news_id": article["id"], "symbol": symbol, "ts": now(), "published_at": article["created_at"],
                   "headline": article["headline"], "source": article["source"], "url": article["url"],
                   "model": s.claude_model, "acted": False, **result}
            ctx.store.insert("news_scores", row)
            scored.append(row)
    if scorer and fresh:
        state["last_seen"] = max(a["created_at"] for a in fresh).isoformat()
    elif articles:
        state["last_seen"] = max(a["created_at"] for a in articles).isoformat()

    for symbol, reason in news_sentiment.exits(holdings, scored, ctx.now_et.date(), s).items():
        ctx.close("news", symbol, reason)
        holdings.pop(symbol, None)

    recent = [r for r in scored if now() - _aware(r["published_at"]) <= NEWS_MAX_AGE]
    picks = news_sentiment.entries(recent, holdings, len(holdings), s)
    if picks:
        prices = ctx.broker.latest_prices([p["symbol"] for p in picks])
        slot = min(ctx.risk.bot_budget(s.alloc_news) / s.news_max_positions, ctx.risk.account["equity"] * s.max_position_pct)
        for p in picks:
            symbol, price = p["symbol"], prices.get(p["symbol"])
            qty = math.floor(slot / price) if price else 0
            ok, why = ctx.risk.approve_buy(symbol, qty * (price or 0), price or 0)
            if not ok or qty < 1:
                ctx.rejected("news", symbol, "buy", why if not ok else "position size rounds to 0 shares")
                continue
            order = ctx.broker.bracket_buy(symbol, qty, price * (1 - s.news_stop_pct), price * (1 + s.news_target_pct),
                                           ctx.order_id("news", symbol))
            ctx.order("news", order, f"news {p['sentiment']:+.2f} ({p['materiality']}): {p['headline'][:80]}")
            ctx.store.update("news_scores", {"news_id": p["news_id"], "symbol": symbol}, {"acted": True})
            holdings[symbol] = {"entry_date": ctx.now_et.date().isoformat()}
    state["holdings"] = holdings
    ctx.store.set_state("news", state)


def _aware(ts):
    ts = datetime.fromisoformat(ts) if isinstance(ts, str) else ts
    return ts if ts.tzinfo else ts.replace(tzinfo=ZoneInfo("UTC"))


# Snapshot for the dashboard

def snapshot(ctx, account):
    spy = None
    try:
        spy = ctx.broker.latest_prices(["SPY"]).get("SPY")
    except Exception as e:  # benchmark price is nice to have, never worth failing a run over
        print(f"Could not fetch SPY price: {e}")
    ts = now()
    ctx.store.insert("equity_snapshots", {"ts": ts, **account, "spy_price": spy})
    for symbol, p in ctx.positions.items():
        ctx.store.insert("position_snapshots", {"ts": ts, "bot": ctx.settings.bot_for_symbol(symbol), "symbol": symbol, **p})


BOTS = ("intraday", "weekly", "news")


def tick(settings, broker, store, scorer=None, only=None, force_weekly=False):
    settings = settings.with_overrides(store)  # the website's Settings page can turn trading off or tighten limits
    share = settings.claude_share  # the part of the account Claude trades (mackie/agent); the code bots get the rest
    if share >= 1:
        only = []
    elif share > 0:
        from dataclasses import replace

        settings = replace(settings, alloc_intraday=settings.alloc_intraday * (1 - share),
                           alloc_weekly=settings.alloc_weekly * (1 - share), alloc_news=settings.alloc_news * (1 - share))
    started = now()
    bots = list(BOTS if only is None else only)
    run = store.insert("bot_runs", {"started_at": started, "status": "running", "bots": bots})
    run_id = run["id"] if run else None
    errors, notes = [], []
    try:
        account = broker.account()
        risk = RiskManager(settings, account, store.peak_equity())
        ctx = Context(settings, broker, store, risk, run_id, datetime.now(ET), broker.positions())
        if risk.halted:
            notes.append(f"new buys halted: {risk.halt_reason}")
        if broker.clock()["is_open"]:
            for name in bots:
                try:
                    ctx.refresh_positions()
                    if name == "intraday":
                        run_intraday(ctx)
                    elif name == "weekly":
                        run_weekly(ctx, force=force_weekly)
                    elif name == "news":
                        run_news(ctx, scorer)
                except Exception:
                    errors.append(f"{name}: {traceback.format_exc(limit=3)}")
        else:
            notes.append("market closed")
        ctx.refresh_positions()
        snapshot(ctx, broker.account())
    except Exception:
        errors.append(traceback.format_exc(limit=5))
    status = "error" if errors else "ok"
    store.update("bot_runs", {"id": run_id}, {"finished_at": now(), "status": status, "message": "\n".join(notes + errors)[:4000]})
    for e in errors:
        print(e)
    return status
