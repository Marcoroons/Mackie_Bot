"""The website's API, run on Railway:  uvicorn mackie.web.api:app --host 0.0.0.0 --port $PORT

It reads and writes the same Supabase tables as the worker, runs the desk chat with Claude, and (unless
RUN_WORKER=false) also runs the always-on worker in the background, so one Railway service does everything.
Every route except /api/health and /api/login needs the token from /api/login (the DASHBOARD_PASSWORD).
"""
import hashlib
import hmac
import os
import threading
import time
from contextlib import asynccontextmanager
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from ..config import APPROVAL_MODES, EDITABLE, TRADER_MODES, Settings
from ..store import make_store, now
from .jobs import Jobs
from .views import activity, claude_page, home

ET = ZoneInfo("America/New_York")
TOKEN_DAYS = 30


class Login(BaseModel):
    password: str


class Message(BaseModel):
    text: str


class Instructions(BaseModel):
    text: str


class Decision(BaseModel):
    approve: bool
    note: str = ""


class Status(BaseModel):
    status: str


def _token(password, expires):
    sig = hmac.new(password.encode(), str(expires).encode(), hashlib.sha256).hexdigest()
    return f"{expires}.{sig}"


def create_app(settings=None, store=None, broker=None, claude_client=None, terminal_source=None):
    settings = settings or Settings()
    store = store or make_store(settings)
    if broker is None and settings.alpaca_key:
        from ..broker import AlpacaBroker

        broker = AlpacaBroker(settings)
    jobs = Jobs()
    password = os.environ.get("DASHBOARD_PASSWORD", "")

    def start_worker():
        if os.environ.get("RUN_WORKER", "true").lower() == "false" or broker is None:
            return
        from ..worker import run

        threading.Thread(target=run, args=(settings, broker, store), daemon=True, name="worker").start()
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
        h = home(store, live, period)
        runs = [r for r in store.recent("agent_runs", limit=10) if r.get("status") == "ok" and r.get("summary")]
        from ..agent.trader import pending_proposals

        h["trader"] = {"mode": live.trader_mode, "share": live.claude_share, "waiting": len(pending_proposals(store)),
                       "last": runs[0] and {"ts": str(runs[0]["ts"]), "kind": runs[0]["kind"], "summary": runs[0]["summary"]}
                       if runs else None}
        return h

    @app.get("/api/status", dependencies=guard)
    def get_status():
        """Home's "System health" and "Risk right now" panels. Its own route, so changing the chart's period
        doesn't ask Alpaca for the account again, and a problem here can't stop the rest of Home loading."""
        from .status import panels

        return panels(store, settings.with_overrides(store), broker)

    @app.get("/api/activity", dependencies=guard)
    def get_activity(days: int = 1):
        return activity(store, settings, max(1, min(days, 90)))

    # Strategies: everything on the paper desk, explained rule by rule

    @app.get("/api/strategies", dependencies=guard)
    def strategies():
        from .views import paper_cards

        return {"paper": paper_cards(store, settings.with_overrides(store))}

    # Ideas: marco's strategy ideas for the next nightly research batch (mackie/research/ideas.py)

    @app.get("/api/ideas", dependencies=guard)
    def get_ideas():
        from ..research.ideas import items

        return {"ideas": list(reversed(items(store)))[:30]}

    @app.post("/api/ideas", dependencies=guard)
    def add_idea(body: Message):
        from ..research.ideas import add

        if add(store, body.text) is None:
            raise HTTPException(422, "Write the idea first.")
        return get_ideas()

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
        return claude_page(store, settings.with_overrides(store), broker)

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

        return Desk(live, broker, store, claude_client)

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
            return ClaudeTrader(live, broker, store, claude_client).run("check")

        return {"job": jobs.start(work, "Claude check")}

    @app.get("/api/settings", dependencies=guard)
    def get_settings():
        live = settings.with_overrides(store)
        state = store.get_state("worker")
        beat = state.get("heartbeat")
        return {"values": {k: getattr(live, k) for k in EDITABLE}, "modes": TRADER_MODES,
                "approval_modes": APPROVAL_MODES,
                "limits": {k: {"label": v[0], "low": v[1], "high": v[2]} for k, v in EDITABLE.items()},
                "paper": settings.alpaca_paper,
                "connections": connections(), "worker": {"heartbeat": beat, "last_nightly": state.get("last_nightly")},
                "history": (store.get_state("settings") or {}).get("history", [])[-10:]}

    def _show(k, v):
        if k in ("trading_enabled", "research_enabled"):
            return "on" if v else "off"
        if k == "trader_mode":
            return TRADER_MODES.get(v, v)
        if k == "approval_mode":
            return APPROVAL_MODES.get(v, v)
        if k == "agent_daily_spend":
            return f"${v:g}"
        if k in ("max_trades_per_day", "research_per_day", "graduate_months_day",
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
            if k in ("trading_enabled", "research_enabled"):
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
                if k in ("max_trades_per_day", "research_per_day", "graduate_months_day",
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

    # Terminal: charts, quotes, fundamentals, macro and news from free sources (mackie/web/terminal.py)

    from . import terminal as term

    source = terminal_source or term.YahooSource()

    def _term(fn, *args):
        try:
            return fn(store, source, *args)
        except ValueError as e:
            raise HTTPException(422, str(e))
        except LookupError as e:
            raise HTTPException(404, str(e))
        except Exception as e:  # noqa: BLE001 - a data source being down shows as a message, not a crash
            print(f"terminal {getattr(fn, '__name__', 'call')}{args}: {type(e).__name__}: {e}", flush=True)
            raise HTTPException(502, f"Couldn't get that data right now ({type(e).__name__}). Try again in a minute.")

    @app.get("/api/terminal/markets", dependencies=guard)
    def term_markets():
        return _term(term.markets)

    @app.get("/api/terminal/chart/{symbol}", dependencies=guard)
    def term_chart(symbol: str, range: str = "6M"):  # noqa: A002 - matches the page's ?range=
        return _term(term.candles, symbol, range)

    @app.get("/api/terminal/profile/{symbol}", dependencies=guard)
    def term_profile(symbol: str):
        return _term(term.profile, symbol)

    @app.get("/api/terminal/financials/{symbol}", dependencies=guard)
    def term_financials(symbol: str):
        return _term(term.financials, symbol)

    @app.get("/api/terminal/news/{symbol}", dependencies=guard)
    def term_news(symbol: str):
        return _term(lambda st, src, sym: term.news(st, src, broker, sym), symbol)

    @app.get("/api/terminal/macro", dependencies=guard)
    def term_macro():
        return _term(term.macro)

    @app.get("/api/terminal/search", dependencies=guard)
    def term_search(q: str = ""):
        return _term(term.search, q)

    @app.get("/api/terminal/backtest", dependencies=guard)
    def term_backtest_rules():
        return term.backtest_rules()

    @app.post("/api/terminal/backtest/{symbol}", dependencies=guard)
    def term_backtest(symbol: str, body: dict):
        return _term(lambda st, src, sym: term.quick_backtest(st, src, sym, body.get("rule", "trend"), body.get("params"),
                                                              body.get("years", 10), bool(body.get("short")),
                                                              body.get("cost", term.BT_COST)), symbol)

    @app.get("/api/terminal/watchlist", dependencies=guard)
    def term_watchlist():
        return _term(term.watch_quotes)

    @app.put("/api/terminal/watchlist", dependencies=guard)
    def term_set_watchlist(symbols: list[str]):
        try:
            term.set_watchlist(store, symbols)
        except ValueError as e:
            raise HTTPException(422, str(e))
        return term_watchlist()

    def connections():
        out = {"alpaca": {"ok": False, "detail": "Add ALPACA_API_KEY and ALPACA_SECRET_KEY on Railway."},
               "supabase": {"ok": bool(settings.supabase_url and settings.supabase_key),
                            "detail": "Where trades and results are saved"},
               "claude": {"ok": bool(settings.anthropic_key),
                          "detail": f"{settings.trader_model}: the desk and its chat; {settings.research_model}: "
                                    "nightly research" if settings.anthropic_key else "Add ANTHROPIC_API_KEY on Railway."}}
        from ..telegram import chat_id

        tg = os.environ.get("TELEGRAM_BOT_TOKEN")
        out["telegram"] = {"ok": bool(tg and chat_id(store)),
                           "detail": "Connected: trades, reviews and chat on your phone" if tg and chat_id(store)
                           else "Send your bot /start and your app password to connect." if tg
                           else "Optional: add TELEGRAM_BOT_TOKEN on Railway (see README > Telegram)."}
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


app = create_app()
