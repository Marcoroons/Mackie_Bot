"""The Home page's two status panels: is everything running, and how much risk is the account carrying right now.

`health` has one row per part of the system (the worker, research, the code version, the database, Claude spend),
each green ("ok"), amber ("warn") or red ("bad") with one plain sentence. "idle" means not set up or not started
yet. The red states come straight from mackie/watchdog.py: `problems(store)` for the worker, research and the
database, and what the hourly check saved in bot_state "watchdog" for old code (only the check that runs on GitHub
knows the latest version). So this panel and the Telegram alarms can never disagree, and the thresholds live in one
place.

`risk` measures the account against the limits in Settings: the drop from its highest value against the drawdown
stop, today's loss limit, how much is invested (long plus short, and long minus short), the largest position, and
how closely the account moves with SPY. The account comes from Alpaca; if Alpaca can't be reached it falls back to
the last saved snapshot, and anything it still can't work out says "not available" instead of breaking the page.
The limits themselves are read with the same code that enforces them (mackie/risk.py, mackie/market.py).
"""
from datetime import timedelta
from zoneinfo import ZoneInfo

from ..store import now
from .cache import cached

ET = ZoneInfo("America/New_York")
OK, WARN, BAD, IDLE = "ok", "warn", "bad", "idle"
LABELS = {"drawdown": "Drop from the highest value", "daily_loss": "Today's loss limit", "invested": "Total invested",
          "net": "Net invested", "largest": "Largest position", "spy": "Moves with SPY"}
NEAR_STOP = 0.6  # a stop (drawdown, daily loss) this far used turns amber; at 100% it is hit, and red
NEAR_CAP = 0.9  # a cap (invested, one position) turns amber this close to it; only over the cap is red
SPY_DAYS = 20  # trading days of account history needed before "moves with SPY" means anything
SPY_LOOKBACK = timedelta(days=120)
SPEND_FRESH, SPY_FRESH = 120, 600  # seconds the month's spend and the SPY comparison are kept (mackie/web/cache.py)


def _pct(v, digits=1):
    """0.07 -> "7%", 0.075 -> "7.5%"."""
    text = f"{v * 100:.{digits}f}"
    text = text.rstrip("0").rstrip(".") if "." in text else text
    return ("0" if text in ("-0", "") else text) + "%"


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _time(v):
    """A saved time as a timezone-aware datetime (UTC if it was saved without a zone), or None."""
    import pandas as pd

    try:
        t = pd.Timestamp(v) if v else None
    except (TypeError, ValueError):
        return None
    if t is None or t is pd.NaT:
        return None
    return (t.tz_localize("UTC") if t.tzinfo is None else t).to_pydatetime()


def _since(t, at):
    """"5 minutes ago", in the same words the watchdog's alarms use."""
    from ..watchdog import _ago

    return "just now" if (at - t).total_seconds() < 90 else f"{_ago(t, at)} ago"


# System health

def _row(key, label, state, text):
    return {"key": key, "label": label, "state": state, "text": text}


def _worker(worker, found, at):
    from ..worker import HEARTBEAT_FRESH

    if "worker_down" in found:
        return BAD, found["worker_down"]
    beat = _time(worker.get("heartbeat"))
    if at - beat > HEARTBEAT_FRESH:
        return WARN, (f"Quiet: it last checked in {_since(beat, at)}, and it normally checks in every minute. "
                      "You get a Telegram alarm if it stays quiet.")
    return OK, f"Running. It last checked in {_since(beat, at)}."


def _research(factory, found, at):
    if "research_stale" in found:
        return BAD, found["research_stale"]
    last = factory.get("last") or {}
    tested = _time(last.get("ts"))
    if not tested:
        return IDLE, "No research batch has been tested yet. The first one goes out tonight."
    text = (f"The last batch was tested {_since(tested, at)}: {int(last.get('tested') or 0)} strategies tested, "
            f"{int(last.get('promoted') or 0)} passed every test.")
    state = OK
    if last.get("day_error"):  # red when not one day trade was tested (the alarm's own test), amber when some were
        state = BAD if "no_day_trades" in found else WARN
        text = f"{text} Its day-trade strategies weren't tested: {str(last['day_error'])[:300]}."
    if factory.get("batch_id"):
        sent = _time(factory.get("submitted"))
        when = f" (sent {_since(sent, at)})" if sent else ""
        if factory.get("collect_error"):
            return WARN, (f"{text} The next batch is waiting{when} and collecting it failed: "
                          f"{str(factory['collect_error'])[:200]}. It is tried again while the market is closed.")
        text += f" The next batch is with Claude{when}."
    return state, text


def _version(worker, flagged, at):
    from ..watchdog import _ago

    commit = worker.get("commit")
    short = str(commit)[:7] if commit else None
    if "old_code" in flagged:
        since = _time((flagged.get("old_code") or {}).get("since"))
        return BAD, (f"Railway is running old code{f' ({short})' if short else ''}: a newer version has been waiting"
                     f"{f' for {_ago(since, at)}' if since else ''}. The last deploy failed or is paused: check Railway.")
    if not short:
        return IDLE, "The worker hasn't recorded which version it runs (it only does that on Railway)."
    started = _time(worker.get("started"))
    return OK, (f"Running version {short}{f', started {_since(started, at)}' if started else ''}. "
                "The hourly check hasn't flagged it as old.")


def _database(s, found):
    if "schema" in found:
        return BAD, found["schema"]
    if not (s.supabase_url and s.supabase_key):
        return WARN, "No database is connected, so nothing is saved between restarts."
    return OK, "Supabase has every column the code saves."


def month_spend(store, at=None):
    """Claude spend this calendar month (New York time) from what is already saved: every desk check and chat
    message (agent_runs.cost) and every nightly research batch (research_rounds.cost)."""
    from ..agent.trader import et_day_start

    day = et_day_start(at)
    month = day.replace(day=1)

    def work():
        runs = store.rows("agent_runs", columns="ts,cost", since=month)
        rounds = store.rows("research_rounds", since=month)  # a row a night; whole rows, as cost was added later
        cost = lambda rows: sum(_num(r.get("cost")) or 0.0 for r in rows)  # noqa: E731
        return {"month": f"{month:%B}", "desk": round(cost(runs), 2), "research": round(cost(rounds), 2),
                "today": round(cost([r for r in runs if (_time(r.get("ts")) or month) >= day]), 2)}

    return cached(store, ("spend", month.isoformat(), day.isoformat()), SPEND_FRESH, work)


def _spend(store, s, at):
    m = month_spend(store, at)
    text = (f"${m['desk'] + m['research']:,.2f} so far in {m['month']} (${m['desk']:,.2f} trading desk and chat, "
            f"${m['research']:,.2f} nightly research). Today: ${m['today']:,.2f} of the ${s.agent_daily_spend:,.2f} "
            "daily cap for the desk and chat. A research round started by hand from GitHub isn't counted.")
    if m["today"] >= s.agent_daily_spend:
        return WARN, f"Claude has used today's budget, so it stops checking until tomorrow. {text}"
    return OK, text


def health(store, s, at=None):
    """{"state": "bad" if any row is, else "warn" if any is, else "ok", "rows": [{key, label, state, text}]}."""
    from ..watchdog import STATE as WATCHDOG
    from ..watchdog import problems

    at = at or now()
    read = {}

    def once(name, work):  # each saved state is read once, and only by the rows that need it
        if name not in read:
            read[name] = work()
        return read[name]

    alarms = lambda: once("alarms", lambda: problems(store, at))  # noqa: E731  the same test the Telegram alarms use
    worker = lambda: once("worker", lambda: store.get_state("worker") or {})  # noqa: E731
    parts = [("worker", "Worker", lambda: _worker(worker(), alarms(), at)),
             ("research", "Research", lambda: _research(store.get_state("research_factory") or {}, alarms(), at)),
             ("version", "Code version", lambda: _version(worker(), (store.get_state(WATCHDOG) or {}).get("open") or {}, at)),
             ("database", "Database", lambda: _database(s, alarms())),
             ("spend", "Claude spend this month", lambda: _spend(store, s, at))]
    rows = []
    for key, label, work in parts:
        try:
            rows.append(_row(key, label, *work()))
        except Exception as e:  # one part that can't be read must not hide the others
            rows.append(_row(key, label, IDLE, f"Not available right now ({type(e).__name__})."))
    states = {r["state"] for r in rows}
    return {"state": BAD if BAD in states else WARN if WARN in states else OK, "rows": rows, "checked": at.isoformat()}


# Risk right now

def _line(key, text, value=None, limit=None, state=OK):
    used = value / limit if value is not None and limit else None
    return {"key": key, "label": LABELS[key], "available": True, "text": text, "value": value, "limit": limit,
            "used": None if used is None else round(abs(used), 4), "state": state}


def _missing(key, why):
    """A line that can't be worked out: the page shows "Not available" where the number would be, and why."""
    return {"key": key, "label": LABELS[key], "available": False, "text": f"{why[:1].upper()}{why[1:]}.", "value": None,
            "limit": None, "used": None, "state": IDLE}


def _stop_level(used):
    return BAD if used >= 1 else WARN if used >= NEAR_STOP else OK


def _cap_level(used):
    return BAD if used > 1.005 else WARN if used >= NEAR_CAP else OK


def _account(store, broker):
    """(account, positions, where they came from). Alpaca first; if it can't be reached, the last saved snapshot.
    account is {"equity", "last_equity"} and positions {symbol: {"market_value"}}; either can be None."""
    from .views import held_at

    if broker is not None:
        try:
            a = broker.account()
            return ({"equity": float(a["equity"]), "last_equity": _num(a.get("last_equity"))}, broker.positions(),
                    {"from": "alpaca", "ts": now().isoformat()})
        except Exception as e:
            print(f"risk panel: couldn't read the account from Alpaca ({type(e).__name__}: {e})")
    snap = (store.recent("equity_snapshots", limit=1, columns="ts,equity,last_equity") or [None])[0]
    if not snap or not _num(snap.get("equity")):
        return None, None, {"from": None, "ts": None}
    account = {"equity": _num(snap["equity"]), "last_equity": _num(snap.get("last_equity"))}
    try:
        positions = {p["symbol"]: p for p in held_at(store, snap["ts"])}
    except Exception:
        positions = None
    return account, positions, {"from": "saved", "ts": str(snap["ts"])}


def _drawdown(s, account, manager):
    if manager is None:
        return _missing("drawdown", "the account's highest value couldn't be read")
    peak = manager.peak  # the same high the drawdown stop measures from (mackie/risk.py)
    drop = max(0.0, (peak - account["equity"]) / peak) if peak else 0.0
    where = (f"Down {_pct(drop)} from the account's highest value (${peak:,.0f})" if drop >= 0.0005
             else f"At its highest value (${peak:,.0f})")
    return _line("drawdown", f"{where}. New trades stop at {_pct(s.max_drawdown)}.", drop, s.max_drawdown,
                 _stop_level(drop / s.max_drawdown))


def _daily_loss(s, account):
    from .views import loss_used

    equity, last = account["equity"], account.get("last_equity")
    if not last:
        return _missing("daily_loss", "yesterday's closing value isn't known yet")
    today, used = equity / last - 1, loss_used(equity, last, s)
    text = (f"Down {_pct(-today, 2)} today: {_pct(min(used, 9.99), 0)} of today's {_pct(s.daily_loss_limit)} loss limit "
            "is used. New trades stop for the day at 100%." if today < 0 else
            f"Up {_pct(today, 2)} today, so none of today's {_pct(s.daily_loss_limit)} loss limit is used.")
    return _line("daily_loss", text, max(0.0, -today), s.daily_loss_limit, _stop_level(used))


def _invested(store, s, account, positions):
    """Three lines: total invested (long plus short), net invested (long minus short) and the largest position."""
    from ..executor import sleeve_symbols
    from ..market import exposure_cap

    if positions is None:
        return [_missing(k, "the positions couldn't be read") for k in ("invested", "net", "largest")]
    equity = account["equity"]
    values = {sym: _num(p.get("market_value")) or 0.0 for sym, p in positions.items()}
    long_, short = sum(v for v in values.values() if v > 0) / equity, -sum(v for v in values.values() if v < 0) / equity
    cap = exposure_cap(s, store)  # lower than the setting while the market gauge says stressed
    cut = f" (cut from {_pct(s.max_exposure)} while the market is stressed)" if cap < s.max_exposure else ""
    gross, net = long_ + short, long_ - short
    out = [_line("invested",
                 f"{_pct(gross)} of the account is in positions ({_pct(long_)} long, {_pct(short)} short). "
                 f"The most allowed at once is {_pct(cap)}{cut}." if values else
                 f"Nothing is invested. The most allowed at once is {_pct(cap)}{cut}.", gross, cap, _cap_level(gross / cap)),
           _line("net",
                 "Nothing is invested." if not values else
                 f"Long minus short is {_pct(abs(net))} of the account"
                 f"{', net short' if net < 0 else ''}: roughly how much a move in the whole market moves the account.",
                 net, cap, _cap_level(abs(net) / cap))]
    if not values:
        return out + [_line("largest",
                            f"No open positions. The most allowed in one is {_pct(s.max_position_pct)}.", 0.0,
                            s.max_position_pct)]
    symbol = max(values, key=lambda k: abs(values[k]))
    share = abs(values[symbol]) / equity
    if symbol in sleeve_symbols(store):  # approved strategies hold the funds they were tested with, uncapped
        return out + [_line("largest",
                            f"{symbol} is {_pct(share)} of the account, held by the approved strategies. The "
                            f"{_pct(s.max_position_pct)} cap on one position applies to Claude's own trades, not to them.",
                            share, s.max_position_pct)]
    return out + [_line("largest",
                        f"{symbol} is {_pct(share)} of the account. The most allowed in one position is "
                        f"{_pct(s.max_position_pct)}.", share, s.max_position_pct,
                        _cap_level(share / s.max_position_pct))]


def spy_link(store, at=None):
    """How the account's daily moves compare with SPY's, from the saved account values and the SPY price saved
    with each one: {"days", "beta", "fit"}. beta 0.6 = when SPY moves 1% the account moved about 0.6% the same way;
    fit is how much of the account's moves SPY explains (the correlation). Both are None under SPY_DAYS days."""
    import numpy as np

    at = at or now()

    def work():
        days = {}  # New York weekday -> (account value, SPY price) at the last saved value that day
        for r in store.sample("equity_snapshots", since=at - SPY_LOOKBACK, n=400, columns="ts,equity,spy_price"):
            value, spy, t = _num(r.get("equity")), _num(r.get("spy_price")), _time(r.get("ts"))
            day = t and t.astimezone(ET)
            if value and spy and day and day.weekday() < 5:
                days[day.date()] = (value, spy)
        series = [days[d] for d in sorted(days)]
        moves = [(a1 / a0 - 1, s1 / s0 - 1) for (a0, s0), (a1, s1) in zip(series, series[1:]) if s1 != s0]  # holidays out
        if len(moves) < SPY_DAYS:
            return {"days": len(moves), "beta": None, "fit": None}
        acct, spy = np.array(moves).T
        if not spy.var() > 0:
            return {"days": len(moves), "beta": None, "fit": None}
        fit = float(np.corrcoef(acct, spy)[0, 1]) if acct.var() > 0 else 0.0
        return {"days": len(moves), "beta": float(np.cov(acct, spy)[0, 1] / spy.var(ddof=1)), "fit": fit}

    return cached(store, ("spy_link", at.date().isoformat()), SPY_FRESH, work)


def _with_spy(store, at):
    try:
        link = spy_link(store, at)
    except Exception:
        return _missing("spy", "the account's history couldn't be read")
    if link["beta"] is None:
        short = SPY_DAYS - link["days"]
        if short <= 0:
            return _missing("spy", "SPY's price didn't change over the saved days")
        return {**_missing("spy", ""), "days": link["days"], "days_needed": SPY_DAYS,
                "text": f"Needs {short} more trading day{'' if short == 1 else 's'} of account history before this "
                        f"can be worked out (it has {link['days']} of {SPY_DAYS})."}
    beta, fit = link["beta"], abs(link["fit"])
    how = "closely" if fit >= 0.7 else "partly" if fit >= 0.3 else "hardly"
    return {**_line("spy",
                    f"The account follows SPY {how}: when SPY moved 1%, the account moved about {abs(beta):.2f}% the "
                    f"{'same' if beta >= 0 else 'opposite'} way (last {link['days']} trading days).", round(beta, 3), 1.0),
            "days": link["days"], "days_needed": SPY_DAYS}


def risk(store, s, broker=None, at=None):
    """{"lines": [{key, label, available, text, value, limit, used, state}], "source", "halted"}. value and limit
    are shares of the account (0.07 = 7%); used = value / limit, for the bar."""
    from ..risk import RiskManager

    at = at or now()
    try:
        account, positions, source = _account(store, broker)
    except Exception as e:
        print(f"risk panel: no account ({type(e).__name__}: {e})")
        account, positions, source = None, None, {"from": None, "ts": None}
    if not account or not account["equity"] or account["equity"] <= 0:
        why = "Alpaca couldn't be reached and no account value has been saved yet"
        lines = [_missing(k, why) for k in ("drawdown", "daily_loss", "invested", "net", "largest")]
        return {"lines": lines + [_with_spy(store, at)], "source": source, "halted": None}
    try:  # the code that stops new trades (mackie/risk.py): its highest value, and its reason when it has stopped them
        manager = RiskManager(s, account, store.peak_equity())
    except Exception as e:
        print(f"risk panel: no highest value ({type(e).__name__}: {e})")
        manager = None
    lines = []
    for keys, work in ((["drawdown"], lambda: [_drawdown(s, account, manager)]),
                       (["daily_loss"], lambda: [_daily_loss(s, account)]),
                       (["invested", "net", "largest"], lambda: _invested(store, s, account, positions)),
                       (["spy"], lambda: [_with_spy(store, at)])):
        try:
            lines += work()
        except Exception as e:  # one line that can't be worked out must not hide the others
            print(f"risk panel: {keys[0]} failed ({type(e).__name__}: {e})")
            lines += [_missing(k, "it couldn't be worked out") for k in keys]
    return {"lines": lines, "source": source, "halted": manager.halt_reason if manager else None}


def panels(store, s, broker=None):
    """Both panels for /api/status. One that fails comes back as {"error"}, so the other still shows."""
    out = {}
    for name, work in (("health", lambda: health(store, s)), ("risk", lambda: risk(store, s, broker))):
        try:
            out[name] = work()
        except Exception as e:
            print(f"status panel {name} failed: {type(e).__name__}: {e}")
            out[name] = {"error": f"{type(e).__name__}: {e}"[:200]}
    return out
