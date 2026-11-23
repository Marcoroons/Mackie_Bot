"""The gate: a bit of Claude that reads the market reader each night and says, for every coded strategy, whether it
may add risk tomorrow. marco chose this on 2026-11-24 ("agents gate all"), against the advice to wait for months of
the reader's log first: an agent's judgment can't be backtested, so the only way to know if it helps is to record
every call and score it later. So:

- Each night after the reader and the paper desk, one Claude call sees the reader (mackie/regime.py), the stress
  gauge (mackie/market.py) and every live strategy's rules in plain words, and answers "go" or "hold" for each, with
  a reason. "go" is the default; "hold" means the strategy may keep or cut what it holds, but not add.
- Holds on graduated strategies are applied by the executor (mackie/executor.py): it trades the strategy as coded,
  except that a held strategy's part of a symbol can't grow or flip side. Getting out is never blocked.
- Holds on paper, awaiting and shadow strategies are only recorded. The paper desk keeps running them exactly as
  coded, so the evidence marco approves graduation on stays honest. The record is what scores the gate later: did
  held strategies do worse the next day than when they were let go?

Everything is saved in bot_state "gate" (one entry a night, two years kept). It counts toward the daily Claude
spend cap, and the gate is skipped when that is used up, when there's no reader yet or no strategy to judge.
"""
import json

from ..store import now

STATE = "gate"
KEEP = 504          # nights of calls kept (two years)
MAX_STRATEGIES = 80  # judged a night: graduated first, then by status
FRESH_DAYS = 4       # the executor only applies a call made this recently (calendar days)
CALLS = ("go", "hold")
ORDER = {"graduated": 0, "awaiting": 1, "paper": 2, "shadow": 3}

SYSTEM = """You are the gate between marco's market reader and his coded trading strategies (paper trading).
Each night you see what the market reader says about the US stock market, the code's stress gauge, and every live
strategy's rules in plain words. For each strategy, answer:
- "go": it runs exactly as coded tomorrow. This is the default.
- "hold": it may keep or cut what it holds tomorrow, but not add to it or open anything new.

Hold a strategy only when the market's state gives a specific reason to expect its rules to lose money in it: for
example a breakout or trend rule when the reader says the market has turned rough or choppy, or a strategy that
buys dips when large daily moves have just started. Name that reason in `why`, tied to this strategy's rules and
tonight's numbers. Without one, say go. A strategy that holds bonds or cash-like funds rarely needs a hold.

Know the limits of what you're reading: the market reader is new and unproven (a three-state model of SPY's daily
returns; its probabilities use prices up to tonight only). States tend to last, so tonight's state says something
about tomorrow, but not when it will change. Every call you make is recorded and later scored against what each
strategy actually did the next day: a hold that would have made money counts against you as much as a go that lost.
Holding everything every night is as wrong as never holding.

Your holds are applied only to graduated strategies (real money later, paper now). For the others they are recorded
but not applied, so judge them all the same way."""

SCHEMA = {"type": "object", "additionalProperties": False, "required": ["summary", "calls"], "properties": {
    "summary": {"type": "string", "description": "one or two sentences: what tonight's market state means for these "
                                                 "strategies"},
    "calls": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["id", "call", "why"],
        "properties": {"id": {"type": "integer", "description": "the strategy's id"},
                       "call": {"type": "string", "enum": list(CALLS)},
                       "why": {"type": "string", "description": "for a hold, the specific reason; for go, a few words"}}}}}}


def _strategies(store):
    from ..paper import LIVE, strategies

    live = [s for s in strategies(store) if s.get("status") in LIVE]
    return sorted(live, key=lambda s: (ORDER.get(s.get("status"), 9), -int(s.get("id") or 0)))[:MAX_STRATEGIES]


def _rules(s):
    from ..research.explain import explain

    try:
        e = explain(s.get("recipe") or {})
    except Exception:  # a recipe the explainer can't read is still judged, from its name
        return {}
    return {k: e.get(k) for k in ("buy", "sell", "size", "when", "direction")} | {
        "markets": [m["ticker"] for m in e.get("markets") or []]}


def _context(reader, gauge, items):
    look = {k: reader.get(k) for k in ("as_of", "state", "probs", "since", "days_in_state", "looks", "fitted_on")}
    look["recent_states"] = [x["state"] for x in reader.get("recent") or []][-20:]
    return {"market_reader": look, "stress_gauge": gauge or "not measured",
            "strategies": [{"id": s["id"], "name": s.get("name"), "kind": s.get("kind", "swing"),
                            "status": s.get("status"), "rules": _rules(s)} for s in items]}


def nightly(settings, store, client=None):
    """Tonight's calls, saved in bot_state "gate". Returns the new entry, or None when skipped."""
    from ..market import current as gauge
    from ..regime import current as reader
    from .trader import cost_of, spent_today

    r = reader(store)
    if not r or not settings.anthropic_key and client is None:
        return None
    state = store.get_state(STATE) or {}
    log = list(state.get("log") or [])
    if log and log[-1].get("date") == r["as_of"]:
        return None  # tonight's calls are made (the nightly job can run twice)
    items = _strategies(store)
    if not items:
        return None
    if spent_today(store) >= settings.agent_daily_spend:
        store.set_state(STATE, {**state, "skipped": {"date": r["as_of"], "why": "daily Claude budget used"}})
        return None
    if client is None:
        import anthropic

        client = anthropic.Anthropic(api_key=settings.anthropic_key)
    g = gauge(store)
    ctx = _context(r, {k: g.get(k) for k in ("level", "text", "as_of")} if g else None, items)
    model = settings.trader_model
    msg = client.beta.messages.create(
        model=model, max_tokens=8000, system=SYSTEM,
        messages=[{"role": "user", "content": [{"type": "text", "text": json.dumps(ctx, default=str)}]}],
        output_config={"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}})
    cost = cost_of(model, msg.usage)
    text = next((b.text for b in msg.content if b.type == "text"), "")
    try:
        data = json.loads(text)
    except ValueError:
        data = {"summary": f"no readable answer (stop reason: {msg.stop_reason})", "calls": []}
    said = {int(c["id"]): c for c in data.get("calls") or [] if isinstance(c, dict) and c.get("call") in CALLS
            and str(c.get("id", "")).lstrip("-").isdigit()}
    calls = {}
    for s in items:
        c = said.get(int(s["id"]))
        calls[str(s["id"])] = {"name": s.get("name"), "kind": s.get("kind", "swing"), "status": s.get("status"),
                               "call": c["call"] if c else "go",
                               "why": (c.get("why") or "")[:400] if c else "not answered: go by default",
                               "applied": s.get("status") == "graduated" and bool(c) and c["call"] == "hold"}
    entry = {"date": r["as_of"], "made": now().isoformat(), "reader": {"state": r["state"], "probs": r["probs"]},
             "gauge": (g or {}).get("level"), "summary": str(data.get("summary") or "")[:600], "calls": calls,
             "holds": sum(1 for c in calls.values() if c["call"] == "hold"), "cost": round(cost, 4), "model": model}
    store.set_state(STATE, {**state, "log": (log + [entry])[-KEEP:], "skipped": None})
    store.insert("agent_runs", {"ts": now(), "kind": "gate", "status": "ok", "cost": round(cost, 4), "desk": "stocks",
                                "summary": f"gate: {entry['holds']} of {len(calls)} held. {entry['summary']}"[:4000]})
    return entry


def latest(store):
    log = (store.get_state(STATE) or {}).get("log") or []
    return log[-1] if log else None


def holds(store, ids, t=None):
    """{strategy id: why} for the strategies among `ids` that the latest fresh call says to hold."""
    e = latest(store)
    if not e:
        return {}
    import datetime as dt

    made = dt.date.fromisoformat(e["date"])
    if ((t or now()).date() - made).days > FRESH_DAYS:
        return {}  # an old call says nothing about today
    return {i: e["calls"][i]["why"] for i in map(str, ids) if (e["calls"].get(i) or {}).get("call") == "hold"}


def apply(held, goal, parts, owners, positions, prices):
    """The executor's targets with held strategies kept from adding: each held strategy's dollars in a symbol are
    capped at what it holds there now (same side), and a flip to the other side becomes flat. Returns
    (goal, parts, [what was held back]). `owners` is the ledger's {symbol: {strategy id: share}}."""
    blocked = []
    for sym in list(parts):
        price = float(prices.get(sym) or 0)
        have = float((positions.get(sym) or {}).get("qty") or 0) * price
        changed = False
        for sid in [k for k in parts[sym] if k in held]:
            want = parts[sym][sid]
            now_ = have * float((owners.get(sym) or {}).get(sid, 0.0))
            keep = 0.0 if want * now_ < 0 else (want if abs(want) <= abs(now_) else (now_ if now_ else 0.0))
            if abs(keep - want) > 1e-6:
                blocked.append({"strategy": sid, "symbol": sym, "wanted": round(want, 2), "kept_to": round(keep, 2)})
                parts[sym][sid], changed = keep, True
        if changed:
            parts[sym] = {k: v for k, v in parts[sym].items() if abs(v) > 1e-6}
            goal[sym] = sum(parts[sym].values())
            if not parts[sym]:
                parts.pop(sym)
                goal.pop(sym, None)
    return goal, parts, blocked


def record_applied(store, date, blocked):
    """What the executor actually held back, added to that night's entry."""
    state = store.get_state(STATE) or {}
    log = list(state.get("log") or [])
    if log and log[-1].get("date") == date:
        log[-1] = {**log[-1], "held_back": blocked}
        store.set_state(STATE, {**state, "log": log})


def line(store):
    """One line for Telegram /status."""
    e = latest(store)
    if not e:
        return None
    held = [c["name"] for c in e["calls"].values() if c["call"] == "hold"]
    return (f"Gate ({e['date']}, market {e['reader']['state']}): {len(held)} of {len(e['calls'])} strategies held"
            + (f" ({', '.join(held[:3])}{'...' if len(held) > 3 else ''})" if held else ""))
