"""The executor: approved ("graduated") swing strategies trade the Alpaca paper account for real.

Once a day, at the first worker step while the market is open (`run_due`, called from worker.step):
1. Each approved swing strategy's target weights come from the same engine.weights() its backtest and paper book
   use (mackie/research/engine.py), on the daily closes up to yesterday's close: the backtest decides at a close
   and holds from the next day, so trading after today's open is the live version of exactly that. Weekly and
   monthly strategies keep last period's weights until a new period starts, as in the backtest.
2. Each strategy's weights are scaled by its allocation (mackie/allocator.py) times the strategy sleeve's equity,
   and every strategy's dollars are added up per symbol.
3. The total is compared with what the sleeve holds (the ledger below, not the whole account), and a market order
   is sent for each difference of at least $100 and 0.5% of the sleeve's equity (smaller ones aren't worth the
   churn). Whole shares only; an order that would flip a position from long to short goes as two orders.
4. Safety: TRADING_ENABLED off (Settings > Trading, /pause) sends nothing. After the daily loss stop or the 7%
   drawdown stop (RiskManager, mackie/risk.py, on the whole account) only orders that shrink a position go. The
   market stress cap (mackie/market.py exposure_cap) limits the sleeve's total invested to that share of its equity.
   New shorts need Alpaca to say the stock is easy to borrow. A symbol the Claude desk holds the other way round
   is skipped (one Alpaca account has one position per symbol, so the two would cancel out).

The strategy sleeve ledger (bot_state "strategy_book") keeps the strategies' money apart from the Claude desk's,
in the same Alpaca account:
- share / capital / cash: the sleeve's share of the account (Settings > strategy_share, default 50%, only taken
  once a strategy is approved), the money moved into it, and its cash. Changing strategy_share moves cash in or out
  at the next run; capital records it, so a transfer is never counted as profit.
- positions: shares per symbol that belong to the sleeve, and the price they were last valued at.
- owners: which strategies each symbol's shares belong to (their share of the last target), for the P&L split.
- pnl: each strategy's profit so far; marks: one value per day, for "today" and "this month".
- pending: orders sent but not yet settled; fills are read back from Alpaca at later steps.
- rebalances: the last 60 runs, with every order.
Orders carry a client_order_id starting "strat-<paper ids>-" and are saved in the orders table (bot "strategies")
with the price the decision used, the backtest's price (yesterday's close) and, once known, the fill price, so
slippage against the backtest can be measured per strategy (`fills_vs_backtest`).

The Claude desk sees the account minus the sleeve (`desk_view`): it can't open a trade in a symbol the sleeve
holds (off limits in AgentGuard), its closes only sell its own shares, and its budget and total-invested cap apply
to its own share of the account (`desk_fraction`).

TODO (day strategies): approved day-trade strategies (kind "day") are NOT executed. Trading them needs intraday
scheduling on 5-minute bars, entries and exits inside the session and a forced flat before the close, which is a
separate design. They keep running on the paper desk only.
"""
import math
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd

from .store import now

ET = ZoneInfo("America/New_York")
STATE = "strategy_book"
PREFIX = "strat-"
BOT = "strategies"
MIN_ORDER = 100.0
MIN_ORDER_PCT = 0.005
MAX_TRIES = 3  # a run that fails before it finishes is retried at the next steps, at most this many times a day
KEEP_MARKS = 400
KEEP_REBALANCES = 60
DONE = {"filled", "canceled", "cancelled", "expired", "rejected", "done_for_day", "replaced"}


# The ledger

def empty():
    return {"share": 0.0, "capital": 0.0, "cash": 0.0, "positions": {}, "owners": {}, "pnl": {}, "marks": [],
            "pending": [], "rebalances": [], "transfers": []}


def book(store):
    return {**empty(), **(store.get_state(STATE) or {})}


def save(store, b):
    store.set_state(STATE, b)


def sleeve_qty(b):
    return {s: float(p["qty"]) for s, p in b.get("positions", {}).items() if abs(float(p.get("qty") or 0)) > 1e-9}


def equity(b):
    return float(b.get("cash") or 0) + sum(float(p["qty"]) * float(p.get("price") or 0)
                                           for p in b.get("positions", {}).values())


def _attribute(b, symbol, dollars):
    owners = b.get("owners", {}).get(symbol) or {}
    if not owners or not dollars:
        if dollars:
            b["pnl"]["unassigned"] = b["pnl"].get("unassigned", 0.0) + dollars
        return
    for sid, share in owners.items():
        b["pnl"][sid] = b["pnl"].get(sid, 0.0) + dollars * float(share)


def mark(b, prices, t=None):
    """Values the sleeve's shares at `prices`, adds the change to each owner's profit and saves today's mark."""
    for sym, p in b.get("positions", {}).items():
        price = prices.get(sym)
        if price is None or not price > 0:
            continue
        _attribute(b, sym, float(p["qty"]) * (float(price) - float(p.get("price") or price)))
        p["price"] = float(price)
    day = (t or now()).astimezone(ET).date().isoformat()
    entry = {"date": day, "equity": round(equity(b), 2), "capital": round(float(b.get("capital") or 0), 2),
             "pnl": {k: round(v, 2) for k, v in b.get("pnl", {}).items()}}
    marks = b.setdefault("marks", [])
    if marks and marks[-1]["date"] == day:
        marks[-1] = entry
    else:
        marks.append(entry)
    b["marks"] = marks[-KEEP_MARKS:]
    return b


def mark_from_positions(store, positions, t=None):
    """Called with every account snapshot, so the sleeve's value (and the home page split) stays current."""
    b = store.get_state(STATE) or {}
    if not b.get("positions") and not b.get("capital"):
        return None
    b = {**empty(), **b}
    mark(b, {s: p.get("current_price") for s, p in positions.items()}, t)
    save(store, b)
    return b


def desk_fraction(store):
    """The Claude desk's share of the account: everything but the strategy sleeve's share, once that is funded."""
    b = store.get_state(STATE) or {}
    return max(0.0, 1.0 - float(b.get("share") or 0.0))


def desk_view(store, positions):
    """The broker's positions minus the sleeve's shares: what belongs to the Claude desk."""
    mine = sleeve_qty(store.get_state(STATE) or {})
    out = {}
    for sym, p in positions.items():
        q = float(p["qty"]) - mine.get(sym, 0.0)
        if abs(q) < 1e-9:
            continue
        part = q / float(p["qty"]) if p.get("qty") else 1.0
        out[sym] = {**p, "qty": q, "market_value": float(p.get("market_value") or 0) * part,
                    "unrealized_pl": float(p.get("unrealized_pl") or 0) * part}
    return out


def sleeve_symbols(store):
    return set(sleeve_qty(store.get_state(STATE) or {}))


def _reconcile(b, positions):
    """If the account holds fewer shares than the ledger says (something outside the executor sold them), the
    ledger believes the account, valuing the missing shares at their last price."""
    notes = []
    for sym, p in list(b["positions"].items()):
        q, held = float(p["qty"]), float((positions.get(sym) or {}).get("qty") or 0)
        keep = q if (q > 0 and held >= q) or (q < 0 and held <= q) else (
            max(0.0, min(q, held)) if q > 0 else min(0.0, max(q, held)))
        if keep != q:
            b["cash"] = float(b["cash"]) + (q - keep) * float(p.get("price") or 0)
            notes.append(f"{sym}: ledger had {q:g}, account has {held:g}; using {keep:g}")
            p["qty"] = keep
        if abs(float(p["qty"])) < 1e-9:
            b["positions"].pop(sym)
    return notes


def _fund(b, settings, account_equity, active, t):
    """Moves money between the Claude desk and the sleeve when strategy_share (or whether anything is live) changes."""
    want = float(settings.strategy_share) if active else (b["share"] if b["positions"] else 0.0)
    if abs(want - float(b["share"])) < 1e-9:
        return None
    if not active and not b["positions"]:  # nothing live and nothing held: the sleeve's cash goes back to the desk
        move = -float(b["cash"])
    else:
        move = (want - float(b["share"])) * account_equity
    b["cash"], b["capital"], b["share"] = float(b["cash"]) + move, float(b["capital"]) + move, want
    note = {"ts": t.isoformat(), "dollars": round(move, 2), "share": want}
    b["transfers"] = (b.get("transfers") or [])[-49:] + [note]
    return note


# Target weights, exactly as the backtest holds them

def history_before(close, today):
    """Closes up to yesterday: a row for today (a partial day from the price feed) is dropped."""
    return close[close.index < pd.Timestamp(today)]


def target_weights(recipe, close, today):
    """The weights the backtest holds on `today`, from closes up to the day before."""
    from .research import engine

    w = engine.weights(recipe, close)
    if not len(w):
        return pd.Series(dtype=float)
    every = recipe.get("rebalance", "D")
    if every in ("W", "M"):
        periods = w.index.to_period(every)
        if pd.Timestamp(today).to_period(every) == periods[-1]:  # mid-period: last period's final weights still hold
            before = w.index[periods < periods[-1]]
            return w.loc[before[-1]] if len(before) else w.iloc[-1] * 0.0
    return w.iloc[-1]


def targets(store, close, today, sleeve_equity, alloc):
    """Dollars per symbol for the whole sleeve, and each strategy's part of each symbol's dollars."""
    from .allocator import live_swing

    total, parts = {}, {}
    for s in live_swing(store):
        a = float((alloc.get("weights") or {}).get(str(s["id"]), 0.0))
        if a <= 0:
            continue
        w = target_weights(s["recipe"], close, today)
        for sym, x in w.items():
            if abs(float(x)) < 1e-6:
                continue
            d = a * sleeve_equity * float(x)
            total[sym] = total.get(sym, 0.0) + d
            parts.setdefault(sym, {})[str(s["id"])] = d
    return total, parts


# One run

def _cid(ids, sym, day, n):
    """The same order on the same day always gets the same id (n: 0, or 1 for the second half of a flip), so a
    rebalance run again after a crash can tell what it already sent."""
    tag = "_".join(sorted(ids, key=lambda x: int(x) if str(x).isdigit() else 0))[:40] or "0"
    return f"{PREFIX}{tag}-{sym}-{day:%Y%m%d}-{n}"


def _sent_before(broker, cid):
    """The order with this id if the broker already has it, else None."""
    try:
        o = broker.order_by_client_id(cid)
    except Exception:  # Alpaca answers "not found" with an error
        return None
    return o if o and o.get("client_order_id") == cid else None


def run(settings, broker, store, close, t=None):
    """Rebalances the sleeve toward today's targets. Returns a summary of what it did."""
    from .allocator import current as current_allocation
    from .allocator import live_swing
    from .allocator import update as allocate
    from .market import exposure_cap
    from .risk import RiskManager

    t = t or now()
    today = t.astimezone(ET).date()
    b = book(store)
    account, positions = broker.account(), broker.positions()
    notes = _reconcile(b, positions)
    live = live_swing(store)
    hist = history_before(close, today) if close is not None else None
    alloc = current_allocation(store)
    if live and hist is not None and any(str(s["id"]) not in (alloc.get("weights") or {}) for s in live):
        alloc = allocate(store, hist)  # a strategy was approved since last night
    transfer = _fund(b, settings, account["equity"], bool(live), t)

    want = set()
    if hist is not None:
        for s in live:
            want |= set(s["recipe"].get("universe") or [])
    symbols = sorted(set(b["positions"]) | (want & set(hist.columns) if hist is not None else set()))
    prices = broker.latest_prices(symbols) if symbols else {}
    mark(b, prices, t)
    sleeve_eq = equity(b)
    goal, parts = targets(store, hist, today, sleeve_eq, alloc) if hist is not None and sleeve_eq > 0 else ({}, {})
    from .agent import gate  # the gate's holds (mackie/agent/gate.py): a held strategy can't add today

    held = gate.holds(store, [s["id"] for s in live], t)
    held_back = []
    if held:
        goal, parts, held_back = gate.apply(held, goal, parts, b["owners"], b["positions"], prices)
        notes.append("gate held " + ", ".join(f"#{k} ({why[:80]})" for k, why in held.items()))
        gate.record_applied(store, (gate.latest(store) or {}).get("date"), held_back)

    cap = exposure_cap(settings, store)
    gross = sum(abs(v) for v in goal.values())
    if sleeve_eq > 0 and gross > cap * sleeve_eq:
        scale = cap * sleeve_eq / gross
        goal = {k: v * scale for k, v in goal.items()}
        parts = {k: {i: d * scale for i, d in v.items()} for k, v in parts.items()}
        notes.append(f"total invested cut to {cap:.0%} of the sleeve (market stress cap)")

    risk = RiskManager(settings, account, store.peak_equity())
    retry = int((b.get("tries") or {}).get(today.isoformat(), 0)) > 1
    recorded = list((b.get("sent") or {}).get(today.isoformat(), []))  # order ids already in the ledger today
    floor = max(MIN_ORDER, MIN_ORDER_PCT * sleeve_eq)
    desk = desk_view(store, positions)
    buying = float(account.get("buying_power") or 0)
    orders, skipped = [], []
    for sym in sorted(set(goal) | set(b["positions"])):
        price = prices.get(sym)
        have = float(b["positions"].get(sym, {}).get("qty") or 0)
        if not price or price <= 0:
            skipped.append(f"{sym}: no price")
            continue
        diff = goal.get(sym, 0.0) - have * price
        if abs(diff) < floor:
            continue
        new = have + math.trunc(diff / price)
        if new == have:
            continue
        if not settings.trading_enabled:
            skipped.append(f"{sym}: trading is turned off")
            continue
        if risk.halted and (abs(new) > abs(have) or new * have < 0):
            if have != 0 and new * have < 0:
                new = 0.0  # still allowed to get out
            else:
                skipped.append(f"{sym}: {risk.halt_reason}; only orders that shrink a position go")
                continue
        theirs = float((desk.get(sym) or {}).get("qty") or 0)
        if theirs and new and theirs * new < 0:
            skipped.append(f"{sym}: the Claude desk holds the other side")
            continue
        if new < 0 and min(have, 0) > new:
            a = broker.asset(sym) if hasattr(broker, "asset") else None
            if a is not None and not (a.get("shortable") and a.get("easy_to_borrow")):
                skipped.append(f"{sym}: can't be shorted right now")
                new = max(new, 0.0) if have >= 0 else have
                if new == have:
                    continue
        steps = [0.0, new] if have * new < 0 else [new]  # flip long to short (or back) in two orders
        owners = parts.get(sym) or {}
        for n, step_to in enumerate(steps):
            delta = step_to - float(b["positions"].get(sym, {}).get("qty") or 0)
            if abs(delta) < 1e-9:
                continue
            adds = abs(step_to) > abs(step_to - delta)
            if adds and abs(delta) * price > buying:
                skipped.append(f"{sym}: not enough buying power")
                break
            side = "buy" if delta > 0 else "sell"
            cid = _cid(owners or b["owners"].get(sym, {}), sym, today, n)
            if cid in recorded:  # sent and counted earlier today (this is a retry): one order per symbol a day
                continue
            backtest_price = float(hist[sym].dropna().iloc[-1]) if hist is not None and sym in hist else None
            details = {"strategies": {k: round(v, 2) for k, v in owners.items()}, "target": round(goal.get(sym, 0.0), 2),
                       "intended_price": price, "backtest_price": backtest_price, "from_qty": step_to - delta,
                       "to_qty": step_to}
            row = {"bot": BOT, "symbol": sym, "side": side, "submitted_at": t,
                   "reason": "strategy rebalance: " + ", ".join(f"#{k}" for k in owners) if owners else "strategy rebalance: exit",
                   "details": details}
            try:
                # A retry (an earlier try today died after the order went out but before the ledger was saved):
                # take the order already at the broker, at the size it was sent, instead of sending it again.
                order = _sent_before(broker, cid) if retry else None
                if order:
                    side = "buy" if "buy" in str(order.get("side")).lower() else "sell"
                    delta = (1 if side == "buy" else -1) * float(order.get("qty") or abs(delta))
                    adds = abs(float(b["positions"].get(sym, {}).get("qty") or 0) + delta) > abs(
                        float(b["positions"].get(sym, {}).get("qty") or 0))
                else:
                    order = broker.market_order(sym, side, qty=abs(delta), client_order_id=cid)
            except Exception as e:  # one refused order shouldn't stop the others
                store.insert("orders", {**row, "status": "rejected", "qty": abs(delta), "client_order_id": cid,
                                        "details": {**details, "error": str(e)[:300]}})
                skipped.append(f"{sym}: order refused ({str(e)[:80]})")
                break
            if adds:
                buying -= abs(delta) * price
            pos = b["positions"].setdefault(sym, {"qty": 0.0, "price": price})
            pos["qty"], pos["price"] = float(pos["qty"]) + delta, price
            b["cash"] = float(b["cash"]) - delta * price
            b["pending"].append({"cid": cid, "symbol": sym, "qty": delta, "price": price, "details": details,
                                 "ts": t.isoformat()})
            orders.append({"symbol": sym, "side": side, "qty": abs(delta), "price": price, "cid": cid})
            if abs(pos["qty"]) < 1e-9:
                b["positions"].pop(sym, None)
            recorded.append(cid)
            b["sent"] = {today.isoformat(): recorded}
            save(store, b)  # after every order, so a crash here can't lose more than the order in flight
            try:  # the orders table is a record for the app; the ledger above is what trading relies on
                sent = {k: v for k, v in order.items() if k not in ("filled_qty", "filled_avg_price")}
                store.insert("orders", {**row, **sent, "side": side, "client_order_id": cid, "details": details})
            except Exception as e:
                print(f"executor: order {cid} sent but not saved to the orders table ({e})")
    for sym in set(goal) | set(b["owners"]):
        if goal.get(sym) and parts.get(sym):
            tot = sum(abs(v) for v in parts[sym].values())
            b["owners"][sym] = {k: abs(v) / tot for k, v in parts[sym].items()}
        elif sym not in b["positions"]:
            b["owners"].pop(sym, None)
    summary = {"ts": t.isoformat(), "date": today.isoformat(), "sleeve_equity": round(sleeve_eq, 2),
               "allocation": alloc.get("weights") or {}, "orders": orders, "skipped": skipped, "notes": notes,
               "transfer": transfer, "halted": risk.halt_reason,
               "gate": {"held": held, "held_back": held_back}}
    b["rebalances"] = (b.get("rebalances") or [])[-(KEEP_REBALANCES - 1):] + [summary]
    b["run_date"] = today.isoformat()
    save(store, b)
    return summary


def settle(broker, store, t=None):
    """Reads back fills for orders sent earlier and corrects the ledger to what actually filled, at what price."""
    b = store.get_state(STATE) or {}
    if not b.get("pending") or not hasattr(broker, "order_by_client_id"):
        return []
    b = {**empty(), **b}
    t = t or now()
    left, done = [], []
    for p in b["pending"]:
        try:
            o = broker.order_by_client_id(p["cid"])
        except Exception:
            o = None
        status = str((o or {}).get("status") or "").lower()
        old = t - datetime.fromisoformat(p["ts"]) > timedelta(days=2)
        if status not in DONE and not old:
            left.append(p)
            continue
        sign = 1 if p["qty"] > 0 else -1
        filled = sign * float((o or {}).get("filled_qty") or 0)
        fill_price = (o or {}).get("filled_avg_price")
        fill_price = float(fill_price) if fill_price else p["price"]
        sym = p["symbol"]
        pos = b["positions"].setdefault(sym, {"qty": 0.0, "price": p["price"]})
        pos["qty"] = float(pos["qty"]) + filled - p["qty"]
        b["cash"] = float(b["cash"]) + p["qty"] * p["price"] - filled * fill_price
        _attribute(b, sym, -filled * (fill_price - p["price"]))  # paying more than the decision price costs profit
        if abs(pos["qty"]) < 1e-9:
            b["positions"].pop(sym, None)
        d = p["details"]
        bt = d.get("backtest_price")
        details = {**d, "filled_price": fill_price if filled else None, "filled_qty": abs(filled),
                   "slippage_bps": round(sign * (fill_price / bt - 1) * 1e4, 1) if bt and filled else None,
                   "vs_decision_bps": round(sign * (fill_price / p["price"] - 1) * 1e4, 1) if filled else None}
        store.update("orders", {"client_order_id": p["cid"]}, {"status": status or "unknown", "details": details})
        done.append({"cid": p["cid"], "status": status, "filled_qty": abs(filled), "price": fill_price})
    b["pending"] = left
    save(store, b)
    return done


def due(store, is_open, t=None):
    if not is_open:
        return False
    b = store.get_state(STATE) or {}
    today = (t or now()).astimezone(ET).date().isoformat()
    tries = b.get("tries") or {}
    return b.get("run_date") != today and int(tries.get(today, 0)) < MAX_TRIES


def run_due(settings, broker, store, load_closes, t=None, is_open=None):
    """Called by the worker every step. Settles fills, and runs the day's rebalance at the first step while the
    market is open. Returns the run's summary, or None when nothing was due."""
    from .allocator import live_swing

    t = t or now()
    is_open = broker.clock()["is_open"] if is_open is None else is_open
    if not is_open:
        return None
    settle(broker, store, t)
    if not due(store, is_open, t):
        return None
    today = t.astimezone(ET).date().isoformat()
    b = book(store)
    if not live_swing(store) and not b["positions"] and not b["share"]:
        b["run_date"] = today  # nothing approved and nothing held: no prices needed
        save(store, b)
        return {"date": today, "orders": [], "idle": True}
    b["tries"] = {today: int((b.get("tries") or {}).get(today, 0)) + 1}
    save(store, b)
    return run(settings, broker, store, load_closes(), t)


# What it shows

def fills_vs_backtest(store, limit=2000):
    """Per strategy: how many fills, and the average slippage in basis points against the price the backtest
    assumes (yesterday's close) and against the price when the order was decided, weighted by each strategy's part."""
    out = {}
    for o in store.recent("orders", "submitted_at", limit=limit):
        d = o.get("details") or {}
        if o.get("bot") != BOT or d.get("slippage_bps") is None:
            continue
        parts = d.get("strategies") or {}
        tot = sum(abs(float(v)) for v in parts.values()) or 1.0
        for sid, v in parts.items():
            w = abs(float(v)) / tot
            x = out.setdefault(str(sid), {"fills": 0, "_w": 0.0, "_bt": 0.0, "_dec": 0.0})
            x["fills"] += 1
            x["_w"] += w
            x["_bt"] += w * float(d["slippage_bps"])
            x["_dec"] += w * float(d.get("vs_decision_bps") or 0)
    return {k: {"fills": v["fills"], "avg_slippage_bps": round(v["_bt"] / v["_w"], 1) if v["_w"] else None,
                "vs_decision_bps": round(v["_dec"] / v["_w"], 1) if v["_w"] else None} for k, v in out.items()}


def _base_mark(marks, before):
    """The last daily mark dated before `before` (an ISO date), or None."""
    old = [m for m in marks if m["date"] < before]
    return old[-1] if old else None


def money_split(store, t=None):
    """Where the money comes from: the account's growth today, this month and since the first snapshot, against
    SPY, split into the Claude desk and each approved strategy (from the sleeve ledger), with the allocation.
    The desk's part is the account's change minus the strategies'. None before the first account snapshot."""
    from .allocator import current as current_allocation
    from .paper import strategies
    from .store import _as_time

    snaps = sorted(store.recent("equity_snapshots", "ts", limit=20000), key=lambda r: _as_time(r.get("ts")))
    if not snaps:
        return None
    t = (t or now()).astimezone(ET)
    day = t.replace(hour=0, minute=0, second=0, microsecond=0)
    month = day.replace(day=1)
    last = snaps[-1]
    eq, spy = float(last["equity"]), last.get("spy_price")

    def before(when):
        old = [r for r in snaps if _as_time(r.get("ts")) < when]
        return old[-1] if old else snaps[0]

    bases = {"today": before(day), "month": before(month), "start": snaps[0]}
    b = book(store)
    marks, pnl_now = b.get("marks") or [], b.get("pnl") or {}
    mark_bases = {"today": _base_mark(marks, day.date().isoformat()),
                  "month": _base_mark(marks, month.date().isoformat()), "start": None}
    names = {str(s["id"]): s["name"] for s in strategies(store)}
    alloc = current_allocation(store)
    weights = alloc.get("weights") or {}
    keys = sorted({k for k in pnl_now if k != "unassigned"} | {k for k, w in weights.items() if w > 0},
                  key=lambda k: int(k) if str(k).isdigit() else 0)
    periods, rows = {}, {k: {} for k in ["claude", *keys]}
    for name, base in bases.items():
        start = float(base["equity"])
        if name == "today" and last.get("last_equity"):
            start = float(last["last_equity"])  # Alpaca's equity at yesterday's close
        s0 = base.get("spy_price")
        dollars = eq - start
        old = (mark_bases[name] or {}).get("pnl") or {}
        strat = {k: float(pnl_now.get(k, 0.0)) - float(old.get(k, 0.0)) for k in keys}
        other = float(pnl_now.get("unassigned", 0.0)) - float(old.get("unassigned", 0.0))
        periods[name] = {"account_dollars": round(dollars, 2), "account_pct": dollars / start if start else None,
                         "spy_pct": float(spy) / float(s0) - 1 if spy and s0 else None,
                         "strategies_dollars": round(sum(strat.values()) + other, 2)}
        rows["claude"][name] = round(dollars - sum(strat.values()) - other, 2)
        for k in keys:
            rows[k][name] = round(strat[k], 2)
    share = float(b.get("share") or 0.0)
    fills = fills_vs_backtest(store)
    out_rows = [{"key": "claude", "name": "Claude desk", "share": 1 - share, **rows["claude"]}]
    for k in keys:
        out_rows.append({"key": k, "name": names.get(k, f"Strategy #{k}"), "weight": weights.get(k, 0.0),
                         "share": share * float(weights.get(k, 0.0)), "reason": (alloc.get("reasons") or {}).get(k),
                         "fills": fills.get(k), **rows[k]})
    return {"periods": periods, "rows": out_rows, "since": str(snaps[0]["ts"]),
            "sleeve": {"share": share, "equity": round(equity(b), 2), "capital": round(float(b.get("capital") or 0), 2),
                       "cash_weight": alloc.get("cash")},
            "allocation_as_of": alloc.get("as_of")}


def money_line(store, t=None):
    """One line for the daily report and /status: today's change and who made it."""
    m = money_split(store, t)
    if not m:
        return None
    p = m["periods"]["today"]
    parts = [f"{r['name']} ${r['today']:+,.0f}" for r in m["rows"]
             if r["key"] == "claude" or r.get("today") or r.get("weight")]
    spy = f", SPY {p['spy_pct']:+.2%}" if p.get("spy_pct") is not None else ""
    pct = f" ({p['account_pct']:+.2%}{spy})" if p.get("account_pct") is not None else ""
    return f"Where the money came from today: ${p['account_dollars']:+,.0f}{pct}: " + ", ".join(parts)
