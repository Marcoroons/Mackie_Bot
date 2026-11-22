"""One research round: Claude proposes recipes, the engine scores them, the best are checked once on the holdout.

    python -m mackie research --per-round 8

Promotion rules (all in code, none up to Claude), cheapest first. The keys are what a trial's `failed_at` says:
1. validation: validation Sharpe beats SPY's over the same years (a day trade also needs enough trades).
2. money: validation growth beats cash's by at least MIN_EDGE_OVER_CASH (4%) a year, at the risk the strategy
   actually runs (a day trade, which holds no cash overnight, must grow at least 4% a year).
3. walk_forward: validation Sharpe at least WALK_FORWARD_KEEP (half) of the training Sharpe, when that is above 0.
   Out of sample falling to under half of in sample usually means the settings were fitted to the training years.
4. consistency: a positive return above cash (day: a positive return) in more than half of the calendar years of
   training and validation together (never the holdout).
5. params: at most MAX_PARAMS (6) settings that could be tuned (engine.count_params, intraday.count_params).
6. prop: a prop-firm account fails you on one bad day (PROP_DAILY_LOSS, 5%) or a deep drop (PROP_MAX_DRAWDOWN, 10% from
   the high). Over training and validation, on the return above cash (a prop account pays no interest), the size
   that keeps the worst day and the worst drop inside PROP_BUFFER (80%) of those limits must still earn
   MIN_EDGE_OVER_CASH (4%) a year in the validation years.
7. dsr: deflated Sharpe on validation is at least MIN_DSR after counting every trial so far.
8. robust: nudging every setting 20% up or down keeps at least 70% of the validation Sharpe.
9. costs: at COST_STRESS (2x) the trading costs, the validation Sharpe still beats SPY's.
10. monte_carlo (mackie/research/montecarlo.py): resampling the validation years, it beats SPY's Sharpe in at least
   80% of runs; a day trade must also still make money without its best 5% of trades.
11. downturn (mackie/research/downturns.py): in every past sell-off inside its tested years, it lost no more than
    SPY over the same dates.
12. holdout: then, once only, promoted if its Sharpe beats SPY's and it grows more than SPY at SPY's risk.

Each trial also keeps the numbers behind rules 2-6 and 9 (t["checks"]) and a capacity estimate (t["capacity"],
shown only, never a rule: the dollars it could run before its average trade is over 1% of a market's median daily
dollar volume; None for swing strategies, whose daily history has no volume).

Day-trade strategies (mackie/research/intraday.py) go through the same rules with their own engine and years, and
also need enough trades. Each kind is deflated by its own number of trials. Trials scored before a rule existed
keep the result they got then; they aren't retested.
"""
import numpy as np

from ..store import now
from . import downturns, engine, intraday, montecarlo
from .researcher import to_dict

MIN_DSR = 0.95
ROBUST_KEEP = 0.7
MIN_EDGE_OVER_CASH = 0.04  # a year, above cash (day trades: growth itself)
WALK_FORWARD_KEEP = 0.5    # validation Sharpe must be at least this share of the training Sharpe
MAX_PARAMS = 6
COST_STRESS = 2.0          # the cost test runs the validation years at this multiple of the usual costs
PROP_DAILY_LOSS = 0.05     # a typical prop-firm daily loss limit, as a share of the account
PROP_MAX_DRAWDOWN = 0.10   # a typical prop-firm maximum loss, measured here from the high (the stricter, trailing kind)
PROP_BUFFER = 0.8          # stay inside 80% of each limit, so one day worse than history doesn't end the account


def _dsr(validation, n_trials, spread):
    if not validation:
        return 0.0
    return engine.deflated_sharpe(validation["sharpe"], validation["days"], validation["skew"], validation["kurtosis"],
                                  n_trials, spread)


def _beats_spy(v):
    return bool(v) and v["sharpe"] > v["spy_sharpe"] and v.get("enough_trades", True)


def why_failed(t):
    """Which rule a trial failed: no_result, validation, money, walk_forward, consistency, params, prop, dsr, robust,
    costs, monte_carlo, downturn, holdout or upgrade (None if it was promoted). New trials always carry failed_at;
    the fallback below is for trials saved before it existed."""
    if t.get("failed_at") or t.get("status") == "promoted":
        return t.get("failed_at")
    v = t.get("validation")
    if not v:
        return "no_result"
    if t.get("status") == "failed_holdout":
        return "holdout"
    if not _beats_spy(v):
        return "validation"
    return "dsr" if (t.get("dsr") or 0) < MIN_DSR else "robust"


def _robust(recipe, data, base_sharpe, lab=engine):
    for factor in (0.8, 1.2):
        v = lab.evaluate(lab.nudge(recipe, factor), data)["validation"]
        if not v or v["sharpe"] < ROBUST_KEEP * base_sharpe:
            return False
    return True


def money(v):
    """Validation growth above cash (day trades: growth), against MIN_EDGE_OVER_CASH a year."""
    edge = v["growth"] - (v["cash_growth"] if "cash_growth" in v else 0.0)
    return {"edge": edge, "need": MIN_EDGE_OVER_CASH, "passed": edge >= MIN_EDGE_OVER_CASH}


def walk_forward(train, v):
    """Validation Sharpe against the training Sharpe. Passes when the training Sharpe is 0 or less (nothing fitted)."""
    ts = (train or {}).get("sharpe")
    if ts is None or ts <= 0:
        return {"train_sharpe": ts, "ratio": None, "need": WALK_FORWARD_KEEP, "passed": True}
    return {"train_sharpe": ts, "ratio": v["sharpe"] / ts, "need": WALK_FORWARD_KEEP,
            "passed": v["sharpe"] >= WALK_FORWARD_KEEP * ts}


def consistency(years):
    """Training and validation years with a positive return above cash (day: positive return); must be over half."""
    years = years or {}
    good = sum(r > 0 for r in years.values())
    return {"good_years": good, "years": len(years), "by_year": years, "passed": bool(years) and good > len(years) / 2}


def params(recipe, lab=engine):
    n = lab.count_params(recipe)
    return {"count": n, "max": MAX_PARAMS, "passed": n <= MAX_PARAMS}


def costs(recipe, data, lab=engine):
    """The validation years again at COST_STRESS times the costs: must still beat SPY's Sharpe."""
    if lab is intraday:
        v = intraday.evaluate(recipe, data, cost_pct=COST_STRESS * intraday.COST_PCT)["validation"]
    else:
        v = engine.evaluate(recipe, data, cost=COST_STRESS * engine.COST)["validation"]
    return {"multiple": COST_STRESS, "sharpe": v and v["sharpe"], "spy_sharpe": v and v["spy_sharpe"],
            "passed": bool(v) and v["sharpe"] > v["spy_sharpe"]}


def _drop(x):
    equity = (1 + x).cumprod()
    return float(-(equity / equity.cummax() - 1).min())


def prop(t, data, lab=engine):
    """The largest size (at most the strategy's own) that keeps the worst day and the worst drop of training and
    validation inside PROP_BUFFER of a prop firm's limits, and what the validation years earn at that size.
    Measured on the return above cash, because a prop account pays no interest on idle money."""
    from .downturns import _series  # the strategy's own daily returns, from its first trade

    net, _, _, first = _series(t, data, lab)
    x = net.loc[first:lab.VALIDATION[1]] if first is not None else net.iloc[:0]
    if lab is engine:
        cash = data[engine.CASH].pct_change(fill_method=None).fillna(0.0)
        x = x - cash.reindex(x.index).fillna(0.0)
    limits = {"daily_limit": PROP_DAILY_LOSS, "drawdown_limit": PROP_MAX_DRAWDOWN, "buffer": PROP_BUFFER,
              "need": MIN_EDGE_OVER_CASH}
    if len(x) < 60:
        return {**limits, "size": 0.0, "edge": None, "passed": False}
    worst_day, worst_drop = float(-x.min()), _drop(x)
    size = 1.0 if worst_day <= 0 else min(1.0, PROP_BUFFER * PROP_DAILY_LOSS / worst_day)
    if _drop(size * x) > PROP_BUFFER * PROP_MAX_DRAWDOWN:  # a drop doesn't shrink exactly in step with size
        lo, hi = 0.0, size
        for _ in range(30):
            mid = (lo + hi) / 2
            lo, hi = (mid, hi) if _drop(mid * x) <= PROP_BUFFER * PROP_MAX_DRAWDOWN else (lo, mid)
        size = lo
    v = x.loc[lab.VALIDATION[0]:lab.VALIDATION[1]]
    edge = float((1 + size * v).prod() ** (252 / len(v)) - 1) if len(v) else None
    return {**limits, "worst_day": worst_day, "worst_drop": worst_drop, "size": size, "edge": edge,
            "passed": edge is not None and edge >= MIN_EDGE_OVER_CASH}


def gates(t, data, lab=engine, years=None):
    """Every rule before the holdout, cheapest first. Needs t["recipe"], t["train"], t["validation"] and t["dsr"];
    `years` is the evaluation's yearly returns. Fills t["checks"] (and t["monte_carlo"], t["downturns"] when
    reached) and returns the first rule failed, or None if it passed them all."""
    v = t.get("validation")
    if not v:
        return "no_result"
    if not _beats_spy(v):
        return "validation"
    c = t["checks"] = {"money": money(v), "walk_forward": walk_forward(t.get("train"), v),
                       "consistency": consistency(years), "params": params(t["recipe"], lab)}
    for rule in ("money", "walk_forward", "consistency", "params"):
        if not c[rule]["passed"]:
            return rule
    c["prop"] = prop(t, data, lab)
    if not c["prop"]["passed"]:
        return "prop"
    if (t.get("dsr") or 0) < MIN_DSR:
        return "dsr"
    if not _robust(t["recipe"], data, v["sharpe"], lab):
        return "robust"
    c["costs"] = costs(t["recipe"], data, lab)
    if not c["costs"]["passed"]:
        return "costs"
    t["monte_carlo"] = montecarlo.check(t, data, lab)
    if not t["monte_carlo"]["passed"]:
        return "monte_carlo"
    t["downturns"] = downturns.check(t, data, lab)
    if not t["downturns"]["passed"]:
        return "downturn"
    return None


def run_round(store, researcher, close, count=8):
    """One round, right now (python -m mackie research). The worker uses the batch factory instead."""
    trials = store.rows("research_trials")
    rounds = store.rows("research_rounds", order="id", desc=True, limit=5)
    notes = [r["notes"] for r in rounds if r.get("notes")]
    proposal = researcher.propose(trials, len(trials), notes, count)
    if proposal is None:
        return None
    return score(store, close, [(r.name, r.hypothesis, to_dict(r)) for r in proposal.recipes],
                 {"model": researcher.model, "notes": proposal.notes})


def kind_of(t):
    return "day" if intraday.is_day(t) else "swing"


def score(store, close, recipes, round_info, kind="swing"):
    """Backtests new recipes [(name, hypothesis, recipe dict[, parent trial id, origin])], saves them as one round
    and promotes the ones that pass every rule. Every trial is kept, with the rule it failed. Returns the new trials.
    `close` is the daily closes for swing recipes, or the 5-minute days by market for day recipes (kind "day")."""
    lab = intraday if kind == "day" else engine
    trials = [t for t in store.rows("research_trials") if kind_of(t) == kind]
    round_row = store.insert("research_rounds", {"ts": now(), **round_info})
    round_id = round_row["id"] if round_row else None

    seen = {_key(t["recipe"]) for t in trials}
    new, years = [], []
    for name, hypothesis, recipe, *extra in recipes:
        empty = not recipe.get("markets") if kind == "day" else not recipe["universe"] or not recipe["signals"]
        if empty or _key(recipe) in seen:
            continue
        seen.add(_key(recipe))
        scores = lab.evaluate(recipe, close)
        new.append({"round_id": round_id, "ts": now(), "name": name, "hypothesis": hypothesis, "recipe": recipe,
                    "train": scores["train"], "validation": scores["validation"], "status": "tested",
                    "parent_id": extra[0] if extra else None, "origin": extra[1] if len(extra) > 1 else "claude"})
        years.append(scores.get("years"))

    # Deflate every validation Sharpe by the total number of trials and how spread out their Sharpes are
    by_id = {t.get("id"): t for t in trials}
    everything = trials + new
    sharpes = [t["validation"]["sharpe"] for t in everything if t.get("validation")]
    spread = float(np.std(sharpes)) if len(sharpes) > 1 else 0.0
    for t, yearly in zip(new, years):
        t["dsr"] = _dsr(t["validation"], len(everything), spread)
        t["capacity"] = lab.capacity(t["recipe"], close)
        t["failed_at"] = gates(t, close, lab, yearly)
        if t["failed_at"] is None:
            t["holdout"] = lab.evaluate(t["recipe"], close, include_holdout=True)["holdout"]
            h = t["holdout"]
            beat = bool(h and h["sharpe"] > h["spy_sharpe"] and h["growth_at_spy_risk"] > h["spy_growth"]
                        and h.get("enough_trades", True))
            t["status"], t["failed_at"] = ("promoted", None) if beat else ("failed_holdout", "holdout")
            t["downturns"]["locked"] = downturns.locked(t, close, lab)  # shown only, after the one locked test
            from .optimise import is_upgrade  # optimise imports this module, so not at the top

            parent = by_id.get(t.get("parent_id"))
            if beat and parent and parent.get("status") == "promoted" and not is_upgrade(t, parent):
                t["status"], t["failed_at"] = "not_better", "upgrade"  # passed, but not 10% better than its winner
        row = store.insert("research_trials", t)
        if row and row.get("id"):
            t["id"] = row["id"]
    print(f"round {round_id} ({kind}): {len(new)} new recipes, {sum(t['status'] == 'promoted' for t in new)} promoted")
    return new


def _key(recipe):
    import json

    return json.dumps(recipe, sort_keys=True)
