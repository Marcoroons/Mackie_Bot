"""The website's API, run on Railway:  uvicorn mackie.web.api:app --host 0.0.0.0 --port $PORT

It reads and writes the same Supabase tables as the bots, runs day-trading backtests and the Claude lab, and (unless
RUN_WORKER=false) also runs the always-on bot worker in the background, so one Railway service does everything.
Every route except /api/health and /api/login needs the token from /api/login (the DASHBOARD_PASSWORD).
"""
import hashlib
import hmac
import os
import threading
import time
from contextlib import asynccontextmanager
from datetime import timedelta
from zoneinfo import ZoneInfo

import pandas as pd
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from ..config import APPROVAL_MODES, EDITABLE, TRADER_MODES, Settings
from ..daytrade import engine
from ..daytrade.book import StrategyBook
from ..daytrade.coach import Coach, _summary
from ..daytrade.data import MarketData
from ..daytrade.spec import (DIRECTIONS, ENTRIES, MARKETS, METRICS, SCORE_EXPLAIN, TARGETS, DayStrategy)
from ..store import make_store, now
from .jobs import Jobs
from .views import activity, bots_overview, chat_items, claude_page, home

ET = ZoneInfo("America/New_York")
TOKEN_DAYS = 30


class Login(BaseModel):
    password: str


class SaveStrategy(BaseModel):
    spec: dict
    reasoning: str | None = None
    note: str | None = None


class Backtest(BaseModel):
    spec: dict | None = None  # unsaved settings to try; the saved version when left out


class Message(BaseModel):
    text: str
    key: str = "coach"
    strategy_id: int | None = None


class Instructions(BaseModel):
    text: str


class Decision(BaseModel):
    approve: bool
    note: str = ""


class Restore(BaseModel):
    version: int


class Status(BaseModel):
    status: str


def _token(password, expires):
    sig = hmac.new(password.encode(), str(expires).encode(), hashlib.sha256).hexdigest()
    return f"{expires}.{sig}"


def create_app(settings=None, store=None, broker=None, data=None, coach_client=None, crypto=None):
    settings = settings or Settings()
    store = store or make_store(settings)
    if broker is None and settings.alpaca_key:
        from ..broker import AlpacaBroker

        broker = AlpacaBroker(settings)
    if crypto is None:
        from ..crypto import make_crypto

        crypto = make_crypto(settings, store)
    data = data or MarketData(settings.alpaca_key, settings.alpaca_secret)
    book, jobs = StrategyBook(store), Jobs()
    password = os.environ.get("DASHBOARD_PASSWORD", "")

    def start_worker():
        if os.environ.get("RUN_WORKER", "true").lower() == "false" or broker is None:
            return
        from ..worker import run

        scorer = None
        if settings.anthropic_key:
            from ..sentiment import SentimentScorer

            scorer = SentimentScorer(settings)
        threading.Thread(target=run, args=(settings, broker, store, scorer), daemon=True, name="worker").start()
        if os.environ.get("TELEGRAM_BOT_TOKEN") and settings.anthropic_key:
            from ..telegram import Bot

            bot = Bot(settings, broker, store, password)
            threading.Thread(target=bot.run, daemon=True, name="telegram").start()

    @asynccontextmanager
    async def lifespan(_app):
        start_worker()
        yield

    app = FastAPI(title="Mackie", lifespan=lifespan)
    origins = [o.strip() for o in os.environ.get("FRONTEND_ORIGINS", "").split(",") if o.strip()]
    if origins:  # only needed if the website calls Railway directly instead of through Vercel's /api rewrite
        app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["*"], allow_headers=["*"])

    def authed(authorization: str = Header(default="")):
        if not password:
            return
        token = authorization.removeprefix("Bearer ").strip()
        expires, _, _ = token.partition(".")
        if not (expires.isdigit() and int(expires) > time.time()
                and hmac.compare_digest(token, _token(password, int(expires)))):
            raise HTTPException(401, "Please log in again.")

    guard = [Depends(authed)]

    def strategy_or_404(strategy_id):
        row = book.get(strategy_id)
        if not row or not row.get("spec"):
            raise HTTPException(404, "No such strategy.")
        return row

    def coach(event):
        if not settings.anthropic_key:
            raise HTTPException(400, "Add ANTHROPIC_API_KEY on Railway to chat with Claude.")
        c = Coach(settings.anthropic_key, settings.claude_model, book, data, on_event=event)
        if coach_client is not None:
            c.client = coach_client
        return c

    # Session

    @app.get("/api/health")
    def health():
        return {"ok": True, "auth": bool(password)}

    @app.post("/api/login")
    def login(body: Login):
        if password and not hmac.compare_digest(body.password, password):
            raise HTTPException(401, "Wrong password.")
        expires = int(time.time()) + TOKEN_DAYS * 86400
        return {"token": _token(password, expires) if password else ""}

    # Home and activity

    @app.get("/api/home", dependencies=guard)
    def get_home(period: str = "1M"):
        live = settings.with_overrides(store)
        h = home(store, live, book, period)
        runs = [r for r in store.recent("agent_runs", limit=10) if r.get("status") == "ok" and r.get("summary")]
        from ..agent.trader import pending_proposals

        h["trader"] = {"mode": live.trader_mode, "share": live.claude_share, "waiting": len(pending_proposals(store)),
                       "last": runs[0] and {"ts": str(runs[0]["ts"]), "kind": runs[0]["kind"], "summary": runs[0]["summary"]}
                       if runs else None}
        return h

    @app.get("/api/activity", dependencies=guard)
    def get_activity(days: int = 1):
        return activity(store, book, settings, max(1, min(days, 90)))

    # Strategies

    @app.get("/api/catalog", dependencies=guard)
    def catalog():
        return {"entries": {k: {"title": e.title, "summary": e.summary, "explain": e.explain,
                                "natural_stop": e.natural_stop, "natural_target": e.natural_target,
                                "settings": {n: vars(s) for n, s in e.settings.items()}} for k, e in ENTRIES.items()},
                "metrics": {k: {"label": v[0], "explain": v[1]} for k, v in METRICS.items()},
                "markets": MARKETS, "directions": DIRECTIONS, "targets": TARGETS, "score_explain": SCORE_EXPLAIN,
                "defaults": DayStrategy(name="New strategy", entry="opening_range_breakout").model_dump(mode="json")}

    @app.get("/api/strategies", dependencies=guard)
    def strategies():
        live = settings.with_overrides(store)
        rows = []
        for r in book.strategies():
            spec = DayStrategy.model_validate(r["spec"])
            version = len(r.get("versions") or [])
            exam = r.get("exam") or {}
            rows.append({"id": r["id"], "name": r["name"], "status": r.get("status"), "author": r.get("author"),
                         "entry": spec.entry, "rule": ENTRIES[spec.entry].title, "summary": ENTRIES[spec.entry].summary,
                         "explain": ENTRIES[spec.entry].explain, "describe": spec.describe(), "markets": spec.markets,
                         "version": version, "best_score": r.get("best_score"), "last_result": r.get("last_result"),
                         "exam": exam if exam.get("version") == version else None})
        from .views import paper_cards

        return {"bots": bots_overview(store, live), "daytrade": rows, "paper": paper_cards(store, live)}

    @app.get("/api/strategies/{strategy_id}", dependencies=guard)
    def strategy(strategy_id: int):
        r = strategy_or_404(strategy_id)
        return {k: r.get(k) for k in ("id", "name", "spec", "reasoning", "author", "status", "versions", "best_score",
                                      "exam", "last_result", "suggestion")}

    @app.post("/api/strategies", dependencies=guard)
    def new_strategy(body: SaveStrategy):
        try:
            row = book.add(body.spec, body.reasoning or "", author="you")
        except ValueError as e:
            raise HTTPException(422, str(e))
        return {"id": row["id"]}

    @app.put("/api/strategies/{strategy_id}", dependencies=guard)
    def save_strategy(strategy_id: int, body: SaveStrategy):
        strategy_or_404(strategy_id)
        try:
            book.update(strategy_id, body.spec, body.reasoning, note=body.note or "edited settings", by="you")
        except ValueError as e:
            raise HTTPException(422, str(e))
        return strategy(strategy_id)

    @app.post("/api/strategies/{strategy_id}/restore", dependencies=guard)
    def restore(strategy_id: int, body: Restore):
        r = strategy_or_404(strategy_id)
        versions = r.get("versions") or []
        if not 1 <= body.version <= len(versions):
            raise HTTPException(404, "No such version.")
        v = versions[body.version - 1]
        book.update(strategy_id, v["spec"], v.get("reasoning"), note=f"restored version {body.version}", by="you")
        return strategy(strategy_id)

    @app.post("/api/strategies/{strategy_id}/status", dependencies=guard)
    def set_status(strategy_id: int, body: Status):
        strategy_or_404(strategy_id)
        if body.status not in ("active", "archived"):
            raise HTTPException(422, "Status must be active or archived.")
        book.set_status(strategy_id, body.status)
        return {"ok": True}

    @app.post("/api/strategies/{strategy_id}/backtest", dependencies=guard)
    def backtest(strategy_id: int, body: Backtest):
        r = strategy_or_404(strategy_id)
        saved = body.spec is None
        try:
            spec = DayStrategy.model_validate(body.spec or r["spec"])
        except ValueError as e:
            raise HTTPException(422, str(e))

        def work(event):
            event("tool", f"Loading 5-minute bars for {', '.join(spec.markets)}")
            report = engine.full_report(spec, data(tuple(spec.markets), spec.start, spec.end))
            if report is None:
                raise ValueError("No market data for these markets and dates.")
            if saved:
                book.save_result(strategy_id, {**_summary(report), "all": report["all"],
                                               "all_buy_hold": report["all_buy_hold"]})
            return report_json(report)

        return {"job": jobs.start(work, "backtest")}

    # Lab

    @app.get("/api/lab", dependencies=guard)
    def lab(key: str = "coach"):
        rows = book.strategies(include_declined=True)
        names = {r["id"]: r["name"] for r in rows}
        tested = [{"id": r["id"], "name": r["name"], "passed": (r.get("exam") or {}).get("passed"),
                   "exam_version": (r.get("exam") or {}).get("version"), "version": len(r.get("versions") or [])}
                  for r in rows if r.get("status") == "active"]
        prizes = book.prizes()
        week = now() - timedelta(days=7)
        return {"items": chat_items(book.chat(key), names),
                "carrots": {"total": book.prize_total(), "this_week": sum(int(p["points"]) for p in prizes
                                                                          if _ts(p["ts"]) >= week),
                            "recent": [{"points": p["points"], "reason": p["reason"],
                                        "strategy": names.get(p.get("strategy_id")), "ts": str(p["ts"])}
                                       for p in prizes[:10]]},
                "strategies": tested, "lessons": [l["lesson"] for l in book.lessons(10)],
                "declined": [{"suggestion": r.get("suggestion"), "reason": r.get("reasoning")}
                             for r in rows if r.get("status") == "declined"][-10:]}

    @app.post("/api/lab/messages", dependencies=guard)
    def send(body: Message):
        if not body.text.strip():
            raise HTTPException(422, "Write a message first.")
        if body.strategy_id is not None:
            strategy_or_404(body.strategy_id)

        def work(event):
            return {"reply": coach(event).talk(body.key, body.text, body.strategy_id)}

        coach(lambda *a: None)  # fail now, not in the background, if there's no key
        return {"job": jobs.start(work, "chat")}

    @app.post("/api/lab/reset", dependencies=guard)
    def reset(key: str = "coach"):
        book.save_chat(key, [])
        return {"ok": True}

    @app.get("/api/jobs/{job_id}", dependencies=guard)
    def job(job_id: str):
        j = jobs.get(job_id)
        if not j:
            raise HTTPException(404, "That job has finished and been cleared. Try again.")
        return j

    # Settings

    # Claude as the trader

    @app.get("/api/claude", dependencies=guard)
    def get_claude():
        return claude_page(store, settings.with_overrides(store), broker, crypto)

    @app.put("/api/claude/instructions", dependencies=guard)
    def put_instructions(body: Instructions):
        saved = {"text": body.text.strip()[:4000], "updated_at": now().isoformat()}
        store.set_state("claude_instructions", saved)
        return saved

    @app.post("/api/paper/{strategy_id}", dependencies=guard)
    def decide_paper(strategy_id: int, body: Decision):
        from ..paper import decide as paper_decide

        out = paper_decide(store, strategy_id, body.approve, body.note or "")
        if not out["ok"]:
            raise HTTPException(409, f"Nothing changed: {out['why']}.")
        return out

    @app.post("/api/limits/{proposal_id}", dependencies=guard)
    def decide_limit(proposal_id: int, body: Decision):
        from ..limits import decide as limit_decide

        out = limit_decide(store, proposal_id, body.approve, "marco on the website")
        if not out["ok"]:
            raise HTTPException(409, f"Nothing changed: {out['why']}.")
        return out

    @app.get("/api/research", dependencies=guard)
    def research_trials(kind: str = "all", status: str = "all", q: str = "", sort: str = "validation",
                        offset: int = 0, limit: int = 50):
        from .views import research_list

        return research_list(store, kind, status, q, sort, offset, min(max(limit, 1), 200))

    @app.get("/api/research/checks", dependencies=guard)
    def research_checks():
        from .views import rule_checks

        return rule_checks(store)

    @app.get("/api/research/{trial_id}", dependencies=guard)
    def research_trial(trial_id: int):
        from .views import research_detail

        out = research_detail(store, trial_id)
        if out is None:
            raise HTTPException(404, "No such strategy.")
        return out

    @app.post("/api/claude/proposals/{proposal_id}", dependencies=guard)
    def decide(proposal_id: int, body: Decision):
        if broker is None:
            raise HTTPException(400, "Add the Alpaca keys on Railway first.")
        from ..agent.trader import ClaudeTrader

        out = ClaudeTrader(settings.with_overrides(store), broker, store, client=object()).decide(
            proposal_id, body.approve, body.note)
        if not out["ok"]:
            why = out.get("why") or (out.get("result") or {}).get("why") or "it couldn't be placed"
            raise HTTPException(409, f"Not traded: {why}.")
        return out

    # Desk: talk strategy with Claude. Agreed strategies go in the playbook, which Claude trades at every check.

    def desk():
        live = settings.with_overrides(store)
        if not live.anthropic_key or broker is None:
            raise HTTPException(400, "Claude needs ANTHROPIC_API_KEY and the Alpaca keys on Railway.")
        from ..agent.desk import Desk

        return Desk(live, broker, store, coach_client)

    @app.get("/api/desk", dependencies=guard)
    def get_desk():
        from ..agent.desk import playbook, transcript
        from ..daytrade.book import StrategyBook

        return {"messages": transcript(StrategyBook(store).chat("desk"))[-60:], "playbook": playbook(store)}

    @app.post("/api/desk", dependencies=guard)
    def talk(body: Message):
        if not body.text.strip():
            raise HTTPException(422, "Write a message first.")
        d = desk()

        def work(event):
            event("thinking", "Claude is thinking...")
            return {"reply": d.talk(body.text.strip()[:4000])}

        return {"job": jobs.start(work, "desk chat")}

    @app.post("/api/desk/reset", dependencies=guard)
    def reset_desk():
        from ..daytrade.book import StrategyBook

        StrategyBook(store).save_chat("desk", [])
        return {"ok": True}

    @app.post("/api/playbook/{strategy_id}", dependencies=guard)
    def playbook_status(strategy_id: int, body: Status):
        from ..agent.desk import set_status

        if body.status not in ("active", "paused", "retired"):
            raise HTTPException(422, "Status must be active, paused or retired.")
        s = set_status(store, strategy_id, body.status)
        if not s:
            raise HTTPException(404, "No such strategy.")
        return s

    @app.post("/api/claude/check", dependencies=guard)
    def claude_check():
        live = settings.with_overrides(store)
        if not live.anthropic_key or broker is None:
            raise HTTPException(400, "Claude needs ANTHROPIC_API_KEY and the Alpaca keys on Railway.")
        from ..agent.trader import ClaudeTrader

        def work(event):
            event("thinking", "Claude is looking at the account and the market...")
            return ClaudeTrader(live, broker, store, coach_client).run("check")

        return {"job": jobs.start(work, "Claude check")}

    @app.get("/api/settings", dependencies=guard)
    def get_settings():
        live = settings.with_overrides(store)
        state = store.get_state("worker")
        beat = state.get("heartbeat")
        return {"values": {k: getattr(live, k) for k in EDITABLE}, "modes": TRADER_MODES,
                "approval_modes": APPROVAL_MODES,
                "limits": {k: {"label": v[0], "low": v[1], "high": v[2]} for k, v in EDITABLE.items()},
                "paper": settings.alpaca_paper, "allocations": {"intraday": live.alloc_intraday,
                                                                "weekly": live.alloc_weekly, "news": live.alloc_news},
                "connections": connections(), "worker": {"heartbeat": beat, "last_nightly": state.get("last_nightly")},
                "history": (store.get_state("settings") or {}).get("history", [])[-10:]}

    def _show(k, v):
        if k in ("trading_enabled", "crypto_enabled"):
            return "on" if v else "off"
        if k == "trader_mode":
            return TRADER_MODES.get(v, v)
        if k == "approval_mode":
            return APPROVAL_MODES.get(v, v)
        if k in ("agent_daily_spend", "crypto_daily_spend"):
            return f"${v:g}"
        if k in ("max_trades_per_day", "crypto_max_trades", "research_per_day", "graduate_months_day",
                  "graduate_months_swing", "graduate_trades_day", "graduate_trades_swing"):
            return f"{v:g}"
        return f"{v * 100:g}%"

    @app.put("/api/settings", dependencies=guard)
    def put_settings(values: dict):
        saved = store.get_state("settings") or {}
        changed = []
        for k, v in values.items():
            if k not in EDITABLE:
                raise HTTPException(422, f"{k} can't be changed here.")
            label, low, high = EDITABLE[k]
            if k in ("trading_enabled", "crypto_enabled"):
                v = bool(v)
            elif k == "trader_mode":
                if v not in TRADER_MODES:
                    raise HTTPException(422, f"Who trades must be one of {', '.join(TRADER_MODES)}.")
            elif k == "approval_mode":
                if v not in APPROVAL_MODES:
                    raise HTTPException(422, f"Claude's trades must be one of {', '.join(APPROVAL_MODES)}.")
            else:
                v = float(v)
                if not low <= v <= high:
                    raise HTTPException(422, f"{label} must be between {low:g} and {high:g}.")
                if k in ("max_trades_per_day", "crypto_max_trades", "research_per_day", "graduate_months_day",
                  "graduate_months_swing", "graduate_trades_day", "graduate_trades_swing"):
                    v = int(v)
            old = saved.get(k, getattr(settings, k))
            if old != v:
                changed.append(f"{label}: {_show(k, old)} to {_show(k, v)}")
            saved[k] = v
        if changed:
            saved["history"] = (saved.get("history") or [])[-49:] + [{"ts": now().isoformat(), "changes": changed}]
        store.set_state("settings", saved)
        return get_settings()

    def connections():
        out = {"alpaca": {"ok": False, "detail": "Add ALPACA_API_KEY and ALPACA_SECRET_KEY on Railway."},
               "supabase": {"ok": bool(settings.supabase_url and settings.supabase_key),
                            "detail": "Where trades and results are saved"},
               "claude": {"ok": bool(settings.anthropic_key),
                          "detail": f"{settings.claude_model}: lab chat, news reading and nightly research"
                          if settings.anthropic_key else "Add ANTHROPIC_API_KEY on Railway."}}
        from ..telegram import chat_id

        tg = os.environ.get("TELEGRAM_BOT_TOKEN")
        out["telegram"] = {"ok": bool(tg and chat_id(store)),
                           "detail": "Connected: trades, reviews and chat on your phone" if tg and chat_id(store)
                           else "Send your bot /start and your app password to connect." if tg
                           else "Optional: add TELEGRAM_BOT_TOKEN on Railway (see README > Telegram)."}
        out["crypto"] = {"ok": False, "detail": "Needs the Alpaca keys (ALPACA_API_KEY) for crypto prices."}
        if crypto is not None:
            try:
                kind = "simulated paper account (Alpaca prices)" if settings.crypto_simulated else "Alpaca crypto account"
                out["crypto"] = {"ok": True, "detail": f"Crypto desk: {kind}, ${crypto.account()['equity']:,.0f}"}
            except Exception as e:
                out["crypto"] = {"ok": False, "detail": f"Couldn't reach the crypto account: {type(e).__name__}"}
        if broker is not None:
            try:
                account = broker.account()
                out["alpaca"] = {"ok": True, "detail": f"{'Paper' if settings.alpaca_paper else 'LIVE'} account, "
                                                       f"${account['equity']:,.0f}"}
            except Exception as e:
                out["alpaca"] = {"ok": False, "detail": f"Couldn't reach Alpaca: {type(e).__name__}"}
        if not out["supabase"]["ok"]:
            out["supabase"]["detail"] = "Not set up: nothing is saved between restarts."
        return out

    return app


def _ts(v):
    t = pd.Timestamp(v)
    return t.tz_localize("UTC") if t.tzinfo is None else t


def report_json(r):
    """A full_report() as JSON: stats, both slices, curves, per-market results and the latest trades."""
    t = r["trades"]
    per = {}
    for sym, g in (t.groupby("symbol") if len(t) else []):
        per[sym] = {"trades": int(len(g)), "win_rate": float((g["return"] > 0).mean()),
                    "avg_trade": float(g["return"].mean()), "total": float((1 + g["return"]).prod() - 1)}
    trades = []
    if len(t):
        for row in t.sort_values(["date", "entry_time"], ascending=False).head(200).to_dict("records"):
            trades.append({"date": row["date"].strftime("%Y-%m-%d"), "symbol": row["symbol"], "side": row["side"],
                           "entry_time": row["entry_time"], "entry": round(row["entry"], 2),
                           "exit": round(row["exit"], 2), "exit_reason": row["exit_reason"],
                           "return": float(row["return"])})
    keep = ("period", "exam_starts", "practice", "practice_buy_hold", "exam", "exam_buy_hold", "passed",
            "beat_buy_hold", "verdict", "score", "score_breakdown", "all", "all_buy_hold", "curve", "bench_curve",
            "by_side", "exit_reasons")
    return {**{k: r.get(k) for k in keep}, "by_market": per, "trades": trades}


app = create_app()
