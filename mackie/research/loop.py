"""One research round: Claude proposes recipes, the engine scores them, the best are checked once on the holdout.

    python -m mackie research --per-round 8

Promotion rules (all in code, none up to Claude), cheapest first. The keys are what a trial's `failed_at` says:
1. validation: steady profit of its own. The validation Sharpe (above cash) is at least the kind's floor
   (engine.MIN_SHARPE 0.5 for swing, intraday.MIN_SHARPE 1.0 for a day trade, which also needs enough trades), and
   its alpha is above 0: the yearly return above cash that is left after taking away its share of SPY's move
   (engine.stats "alpha"). Until 2026-11-24 the rule was "a higher Sharpe than SPY": 0 of 1,221 strategies passed
   it and the locked test, and the textbook strategies failed it too (SPY's Sharpe was 1.03 in 2013-2019). marco
   plans to trade prop-firm money, which pays for steady profit inside a loss limit, not for beating SPY in a bull
   run, so he chose this bar instead. Owning SPY with leverage still fails: its alpha is 0.
2. money: validation growth beats cash's by at least MIN_EDGE_OVER_CASH (4%) a year, at the risk the strategy
   actually runs (a day trade, which holds no cash overnight, must grow at least 4% a year).
3. walk_forward: validation Sharpe at least WALK_FORWARD_KEEP (half) of the training Sharpe, when that is above 0.
   Out of sample falling to under half of in sample usually means the settings were fitted to the training years.
4. consistency: a positive return above cash (day: a positive return) in more than half of the calendar years of
   training and validation together (never the holdout).
5. params: at most MAX_PARAMS (8; 6 until 2026-12-01) settings that could be tuned (engine.count_params, intraday.count_params).
6. prop: the limits of the prop firm marco plans to use, PROP_FIRM (FTMO's 2-Step Challenge on a Swing account, read
   from ftmo.com on 2026-11-23): the account is lost on one day down PROP_DAILY_LOSS (5%) or once it is down
   PROP_MAX_DRAWDOWN (10%). FTMO counts the 10% from the starting balance; here it is counted from the high, which
   is stricter and is what the limit amounts to once profits are paid out. Over training and validation, on the
   return above cash (a prop account pays no interest), the size that keeps the worst day and the worst drop inside
   PROP_BUFFER (80%) of those limits must still earn MIN_EDGE_OVER_CASH (4%) a year in the validation years.
   Shown with it, never a rule: `challenge` (started on every month of its history at that size, how often it would
   have reached FTMO's two profit targets, 10% then 5%, before breaking a limit, and how long that took),
   `best_day` (the best day's share of the validation profit: FTMO's 1-Step and most other firms cap it at 50%)
   and `unmapped` (markets it trades that FTMO has no market for: FTMO trades index, gold, oil and big-stock CFDs,
   not ETFs).
7. dsr: deflated Sharpe on validation is at least MIN_DSR (0.85) after counting every idea family tried so far
   (family(): which kinds of signal it blends and whether it uses the market filter, for swing; the entry rule, side
   and whether it is a pair, for day trades). Until 2026-12-01 it counted every distinct recipe and needed 0.95:
   research had tried about 1,450 recipes but only about 40 families, most of them small changes to one breakout
   idea, so each tweak raised the bar as if it were a new idea and the best family scored 0.4. marco chose to
   loosen it on 2026-12-01; strategies that fail it (and Monte Carlo or downturns) still run as shadows.
8. robust: nudging every setting 20% up or down keeps at least 70% of the validation Sharpe.
9. costs: at COST_STRESS (2x) the trading costs, the validation Sharpe is still at least the floor.
10. monte_carlo (mackie/research/montecarlo.py): resampling the validation years, it earns more than cash in at
   least 90% of runs; a day trade must also still make money without its best 5% of trades.
11. downturn (mackie/research/downturns.py): in every past sell-off inside its tested years, it lost no more than
    SPY over the same dates.
12. holdout: then, once only, promoted if in the locked years its Sharpe is at least the floor, its alpha is above
    0 and it passes the money rule (rule 2) again. An idea that took this test under the old rule (beat SPY's
    Sharpe and SPY's growth at SPY's risk) keeps the result it got then: the locked years are spent for it, and a
    second look under an easier rule would be choosing the rule by the answer. Once per IDEA, not per version: a strategy and every improved version of it (parent_id)
    are one idea, and the locked years are only unseen the first time. The first version to pass rules 1-11 takes the
    test, the one with the best validation Sharpe if several pass on the same night. If it fails, later versions stop
    here without a second look (failed_at "holdout") and the idea is no longer sent for improvement. If it passes,
    later versions are judged against the idea's winner instead: 10% better validation Sharpe (optimise.UPGRADE)
    puts them on paper beside it; otherwise "not_better". t["checks"]["locked"] says whose result was used.

Two recipes with the same rules are one trial whatever they're called (_key leaves the name and the hypothesis out
and ignores the order of markets and signals), so a duplicate isn't tested twice. The deflated Sharpe counts idea
families (family()), not recipes, so a new version of an idea doesn't raise the bar for everything else.

A strategy that passes rules 1-11 also gets a factor check (t["checks"]["factors"], mackie/research/factors.py):
how much of its return the market, size, value and momentum factors explain. Shown, never a rule.

Each trial also keeps the numbers behind rules 2-6 and 9 (t["checks"]) and a capacity estimate (t["capacity"],
shown only, never a rule: the dollars it could run before its average trade is over 1% of a market's median daily
dollar volume; None for swing strategies, whose daily history has no volume).

Day-trade strategies (mackie/research/intraday.py) go through the same rules with their own engine and years, and
also need enough trades. Each kind is deflated by its own number of trials. Trials scored before a rule existed
keep the result they got then; they aren't retested.
"""
import numpy as np

from ..store import now
from . import downturns, engine, factors, intraday, montecarlo
from .researcher import to_dict

MIN_DSR = 0.85
ROBUST_KEEP = 0.7
MIN_EDGE_OVER_CASH = 0.04  # a year, above cash (day trades: growth itself)
WALK_FORWARD_KEEP = 0.5    # validation Sharpe must be at least this share of the training Sharpe
MAX_PARAMS = 8
COST_STRESS = 2.0          # the cost test runs the validation years at this multiple of the usual costs
PROP_FIRM = "FTMO 2-Step (Swing account)"  # the firm and account the prop rule is built on (ftmo.com, 2026-11-23)
PROP_DAILY_LOSS = 0.05     # FTMO 2-Step: the account may not lose more than 5% of its starting balance in one day
PROP_MAX_DRAWDOWN = 0.10   # FTMO 2-Step: never down more than 10%; measured here from the high (stricter than FTMO's
                           # "from the start", and what it comes to once profits have been paid out)
PROP_BUFFER = 0.8          # stay inside 80% of each limit, so one day worse than history doesn't end the account
PROP_TARGETS = (0.10, 0.05)  # FTMO 2-Step: reach +10%, then +5% on a fresh account, with no time limit
PROP_MIN_DAYS = 4          # FTMO: at least 4 trading days in each step
PROP_START_EVERY = 21      # the challenge replay starts a new attempt every 21 trading days (about a month)
# FTMO trades CFDs, not ETFs. The nearest FTMO market for each market research uses; anything missing has none.
# From a third-party list of FTMO's symbols (ftmo.com's own table would not load): check it on a free trial account.
PROP_MARKETS = {"SPY": "US500", "QQQ": "US100", "IWM": "US2000", "DIA": "US30", "GLD": "XAUUSD", "SLV": "XAGUSD",
                "USO": "USOIL", "AAPL": "AAPL", "MSFT": "MSFT", "NVDA": "NVDA", "AMZN": "AMZN", "META": "META",
                "GOOGL": "GOOGL", "TSLA": "TSLA", "JPM": "JPM", "AMD": "AMD", "NFLX": "NFLX", "XOM": "XOM"}


def _dsr(validation, n_trials, spread):
    if not validation:
        return 0.0
    return engine.deflated_sharpe(validation["sharpe"], validation["days"], validation["skew"], validation["kurtosis"],
                                  n_trials, spread)


def _bar(v=None, lab=engine):
    """The Sharpe above cash a slice needs: the kind's own floor (engine.MIN_SHARPE, intraday.MIN_SHARPE)."""
    return lab.MIN_SHARPE


def _clears_bar(v, lab=engine):
    """Rule 1: a Sharpe at least the floor, a return SPY doesn't explain (alpha above 0) and enough trades. Scores
    saved before alpha was measured are judged on the floor alone."""
    return bool(v) and v["sharpe"] >= _bar(v, lab) and v.get("alpha", 1.0) > 0 and v.get("enough_trades", True)


def _beat_locked(h, lab=engine):
    """The locked test: rule 1 and the money rule again, on the locked years."""
    return bool(h and _clears_bar(h, lab) and money(h)["passed"])


def _beat_locked_old(h, lab=engine):
    """The locked test as it was until 2026-11-24, for ideas that took it then (looks): a better Sharpe than SPY
    (and the floor a day trade had) and more growth than SPY at SPY's risk."""
    floor = lab.MIN_SHARPE if lab is intraday else float("-inf")
    return bool(h["sharpe"] > max(h["spy_sharpe"], floor) and h["growth_at_spy_risk"] > h["spy_growth"]
                and h.get("enough_trades", True))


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
    if not _clears_bar(v):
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
    """The validation years again at COST_STRESS times the costs: the Sharpe must still be at least the floor."""
    if lab is intraday:
        v = intraday.evaluate(recipe, data, cost_pct=COST_STRESS * intraday.COST_PCT)["validation"]
    else:
        v = engine.evaluate(recipe, data, cost=COST_STRESS * engine.COST)["validation"]
    return {"multiple": COST_STRESS, "sharpe": v and v["sharpe"], "spy_sharpe": v and v["spy_sharpe"],
            "need": v and _bar(v, lab), "passed": bool(v) and v["sharpe"] >= _bar(v, lab)}


def _drop(x):
    equity = (1 + x).cumprod()
    return float(-(equity / equity.cummax() - 1).min())


def challenge(x, size):
    """A prop challenge started every PROP_START_EVERY trading days of daily returns `x`, run at `size`: reach each
    of PROP_TARGETS in turn (a fresh account for each step, at least PROP_MIN_DAYS days in each) before a day loses
    PROP_DAILY_LOSS of the starting balance or the account is down PROP_MAX_DRAWDOWN from its start. Returns
    {"starts", "passed", "failed", "unfinished" (shares), "median_days" (trading days to pass both steps)}."""
    r = size * np.asarray(x, dtype=float)
    outcomes, took = [], []
    for start in range(0, max(len(r) - 60, 0), PROP_START_EVERY):
        i, result = start, "passed"
        for target in PROP_TARGETS:
            equity, days = 1.0, 0
            while True:
                if i >= len(r):
                    result = "unfinished"
                    break
                pnl = equity * r[i]
                equity, days, i = equity + pnl, days + 1, i + 1
                if pnl <= -PROP_DAILY_LOSS or equity <= 1 - PROP_MAX_DRAWDOWN:
                    result = "failed"
                    break
                if equity >= 1 + target and days >= PROP_MIN_DAYS:
                    break
            if result != "passed":
                break
        outcomes.append(result)
        if result == "passed":
            took.append(i - start)
    n = len(outcomes)
    if not n:
        return None
    return {"starts": n, **{k: round(outcomes.count(k) / n, 3) for k in ("passed", "failed", "unfinished")},
            "median_days": int(np.median(took)) if took else None, "targets": list(PROP_TARGETS)}


def prop_markets(recipe):
    """The markets a recipe trades that the prop firm has no market for (PROP_MARKETS)."""
    traded = list(recipe.get("universe") or recipe.get("markets") or []) + ([recipe["hedge"]] if recipe.get("hedge") else [])
    return sorted({m for m in traded if m not in PROP_MARKETS and m != engine.CASH})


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
    limits = {"firm": PROP_FIRM, "daily_limit": PROP_DAILY_LOSS, "drawdown_limit": PROP_MAX_DRAWDOWN,
              "buffer": PROP_BUFFER, "need": MIN_EDGE_OVER_CASH, "unmapped": prop_markets(t["recipe"])}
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
    profit = float(v.sum())
    best_day = float(v.max() / profit) if len(v) and profit > 0 else None
    return {**limits, "worst_day": worst_day, "worst_drop": worst_drop, "size": size, "edge": edge,
            "challenge": challenge(x.to_numpy(), size) if size > 0 else None, "best_day": best_day,
            "passed": edge is not None and edge >= MIN_EDGE_OVER_CASH}


def gates(t, data, lab=engine, years=None):
    """Every rule before the holdout, cheapest first. Needs t["recipe"], t["train"], t["validation"] and t["dsr"];
    `years` is the evaluation's yearly returns. Fills t["checks"] (and t["monte_carlo"], t["downturns"] when
    reached) and returns the first rule failed, or None if it passed them all."""
    v = t.get("validation")
    if not v:
        return "no_result"
    if not _clears_bar(v, lab):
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
    try:  # shown, never a rule: how much of the return is a well-known factor bet (mackie/research/factors.py)
        fit = factors.check(t, data, lab)
        if fit:
            c["factors"] = fit
    except Exception as e:
        print(f"factor check failed: {e}")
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


LOOKED = ("promoted", "failed_holdout", "not_better")  # statuses only a version that reached the locked test gets


def roots(trials):
    """{trial id: id of the first strategy of its idea}. An improved version (parent_id) belongs to its parent's idea."""
    by_id = {t["id"]: t for t in trials if t.get("id")}
    out = {}
    for tid, t in by_id.items():
        seen = {tid}
        while t.get("parent_id") in by_id and t["parent_id"] not in seen:
            seen.add(t["parent_id"])
            t = by_id[t["parent_id"]]
        out[tid] = t["id"]
    return out


def looks(trials, lab=engine):
    """{root id: {"id", "name", "passed", "best"}} for every idea that has used its one locked test. The earliest
    version to reach it decides `passed`; `best` is the idea's promoted version with the highest validation Sharpe
    (None if it has none left), the one a later version has to beat."""
    root, out = roots(trials), {}
    for t in sorted((t for t in trials if t.get("id")), key=lambda t: t["id"]):
        r = root[t["id"]]
        if r not in out and (t.get("holdout") or t.get("status") in LOOKED) and not (t.get("checks") or {}).get("locked"):
            if t.get("status") in LOOKED:
                passed = t["status"] != "failed_holdout"
            else:  # it took the test, then a later re-test moved it back to "tested": go by the numbers it got
                h = t["holdout"]
                if "alpha" in h:  # scored since the bar changed
                    passed = _beat_locked(h, lab)
                else:
                    passed = _beat_locked_old(h, lab) if {"sharpe", "spy_sharpe", "growth_at_spy_risk", "spy_growth"} <= set(h) else False
            out[r] = {"id": t["id"], "name": t.get("name"), "passed": passed, "best": None}
    for t in trials:
        look = out.get(root.get(t.get("id")))
        if look and t.get("status") == "promoted" and t.get("validation"):
            if look["best"] is None or t["validation"]["sharpe"] > look["best"]["validation"]["sharpe"]:
                look["best"] = t
    return out


def score(store, close, recipes, round_info, kind="swing", errors=None):
    """Backtests new recipes [(name, hypothesis, recipe dict[, parent trial id, origin])], saves them as one round
    and promotes the ones that pass every rule. Every trial is kept, with the rule it failed. Returns the new trials.
    `close` is the daily closes for swing recipes, or the 5-minute days by market for day recipes (kind "day").

    A recipe whose backtest or rules raise is left out, not saved: one recipe the engine can't run must not lose the
    other 89 tested with it (they are only saved at the end). It is not counted as tried, so it can be proposed again
    once the engine is fixed. Each one is added to `errors` as "name: what went wrong" for the batch's summary."""
    from .optimise import is_upgrade  # optimise imports this module, so not at the top

    lab = intraday if kind == "day" else engine
    trials = [t for t in store.rows("research_trials") if kind_of(t) == kind]
    round_row = store.insert("research_rounds", {"ts": now(), **round_info})
    round_id = round_row["id"] if round_row else None

    seen = {_key(t["recipe"]) for t in trials}
    errors = [] if errors is None else errors
    new, years = [], []
    for name, hypothesis, recipe, *extra in recipes:
        empty = not recipe.get("markets") if kind == "day" else not recipe["universe"] or not recipe["signals"]
        if empty or _key(recipe) in seen:
            continue
        try:
            scores = lab.evaluate(recipe, close)
        except Exception as e:
            _could_not(errors, name, "backtest", e)
            continue
        seen.add(_key(recipe))
        new.append({"round_id": round_id, "ts": now(), "name": name, "hypothesis": hypothesis, "recipe": recipe,
                    "train": scores["train"], "validation": scores["validation"], "status": "tested",
                    "parent_id": extra[0] if extra else None, "origin": extra[1] if len(extra) > 1 else "claude"})
        years.append(scores.get("years"))

    # Deflate every validation Sharpe by the number of idea families tried and how spread out their Sharpes are
    everything = trials + new
    families = {family(t["recipe"]) for t in everything if t.get("recipe")}
    sharpes = [t["validation"]["sharpe"] for t in everything if t.get("validation")]
    spread = float(np.std(sharpes)) if len(sharpes) > 1 else 0.0
    broken = set()
    for t, yearly in zip(new, years):
        try:
            t["dsr"] = _dsr(t["validation"], len(families), spread)
            t["capacity"] = lab.capacity(t["recipe"], close)
            t["failed_at"] = gates(t, close, lab, yearly)
        except Exception as e:
            _could_not(errors, t["name"], "rules", e)
            broken.add(id(t))
    if errors and len(new) == len(broken) and len(errors) >= 3:
        # Not one recipe could be tested: the engine or the data is broken, not the recipes. Raising reports it as
        # that (and a daily batch stays with Claude to be collected again) instead of saving a round of nothing.
        raise RuntimeError(f"none of the {len(errors)} {kind} recipes could be tested ({errors[0]})")
    new = [t for t in new if id(t) not in broken]

    # The locked test, once per idea: the best version first, so it is the one that takes an unused test
    root, used = roots(trials), looks(trials, lab)
    passed = sorted((t for t in new if t["failed_at"] is None), key=lambda t: -t["validation"]["sharpe"])
    borrowed = {}
    for t in passed:
        idea = root.get(t.get("parent_id")) or ("new", id(t))  # a new strategy with no parent starts its own idea
        look = used.get(idea)
        if look is None:
            try:
                t["holdout"] = lab.evaluate(t["recipe"], close, include_holdout=True)["holdout"]
                beat = _beat_locked(t["holdout"], lab)
                t["downturns"]["locked"] = downturns.locked(t, close, lab)  # shown only, after the one locked test
            except Exception as e:  # left out and not saved, so the idea's one locked test is still unused
                _could_not(errors, t["name"], "locked test", e)
                broken.add(id(t))
                continue
            look = used[idea] = {"id": None, "name": t["name"], "passed": beat, "best": None, "taker": t}
        else:
            beat = look["passed"]  # no second look: the idea's own result stands for every later version
            t["checks"]["locked"] = {"used_by": look["id"], "name": look["name"], "passed": beat}
            borrowed[id(t)] = look
        best = look["best"]
        if not beat:
            t["status"], t["failed_at"] = "failed_holdout", "holdout"
        elif best is not None and not is_upgrade(t, best):
            t["status"], t["failed_at"] = "not_better", "upgrade"  # passed, but not 10% better than the idea's winner
        else:
            t["status"], t["failed_at"] = "promoted", None
            if best is None or t["validation"]["sharpe"] > best["validation"]["sharpe"]:
                look["best"] = t
    new = [t for t in new if id(t) not in broken]
    took = {id(t) for t in passed}
    for t in [t for t in passed if id(t) not in broken] + [t for t in new if id(t) not in took]:  # takers before borrowers
        look = borrowed.get(id(t))
        if look and look["id"] is None:
            t["checks"]["locked"]["used_by"] = look["taker"].get("id")
        row = store.insert("research_trials", t)
        if row and row.get("id"):
            t["id"] = row["id"]
    print(f"round {round_id} ({kind}): {len(new)} new recipes, {sum(t['status'] == 'promoted' for t in new)} promoted")
    return new


def _could_not(errors, name, stage, e):
    text = f"{name}: {stage} failed, {type(e).__name__}: {e}"[:240]
    print(f"research: {text}")
    if errors is not None:
        errors.append(text)


LABEL = ("name", "hypothesis")  # what a strategy is called and why, not what it does


def _same(v):
    """A recipe value with the things that don't change what it does ironed out: 20 and 20.0 are one setting."""
    if isinstance(v, bool) or v is None or isinstance(v, str):
        return v
    if isinstance(v, (int, float)):
        return round(float(v), 6)
    if isinstance(v, dict):
        return {k: _same(x) for k, x in v.items() if k not in LABEL}
    return [_same(x) for x in v]


def family(recipe):
    """The idea a recipe belongs to, for counting how many ideas were tried (the luck check) and for picking one
    shadow per idea. Swing: the kinds of signal it blends and whether it uses the market filter. Day: the entry rule,
    the side and whether it trades a pair. Settings, markets and sizing are versions of the same idea."""
    if recipe.get("engine") == "day" or recipe.get("entry"):
        return f"day:{recipe.get('entry')}:{recipe.get('direction')}:{bool(recipe.get('hedge'))}"
    kinds = sorted({str(s.get("type")) for s in recipe.get("signals") or [] if isinstance(s, dict)})
    return f"swing:{'+'.join(kinds)}:{bool(recipe.get('regime_filter'))}"


def _key(recipe):
    """What a recipe does, as one string. Two recipes with the same rules give the same key whatever they're called
    and whatever order their markets or signals are listed in."""
    import json

    r = _same(recipe)
    for k in ("universe", "markets"):
        if isinstance(r.get(k), list):
            r[k] = sorted(r[k])
    if isinstance(r.get("signals"), list):
        r["signals"] = sorted(r["signals"], key=lambda x: json.dumps(x, sort_keys=True))
    return json.dumps(r, sort_keys=True)
