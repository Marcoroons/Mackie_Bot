"""The research factory: Claude designs RESEARCH_PER_DAY strategies a day, the code tests every one.

Each night the worker sends one Message Batch (half the price of normal calls): about ten requests of ten
strategies, each request focused on a different family so they don't all propose the same thing. Batches usually
finish within an hour. When there are near-misses (mackie/research/optimise.py), up to 30% of the requests ask
Claude to improve them instead of inventing new ideas. The worker then backtests every recipe with the same rules as the nightly loop
(mackie/research/loop.py): validation beats SPY, deflated Sharpe after counting every trial, robust to 20% nudges,
then the locked holdout once. Promoted strategies go straight onto the paper desk (mackie/paper.py), run exactly as
coded, and marco hears about it on Telegram.
"""
import json
import math

import anthropic

from ..notify import notify
from ..store import now
from . import optimise
from .loop import score
from .researcher import SYSTEM, Proposal, Recipe, leaderboard_text, to_dict

STATE = "research_factory"
PER_REQUEST = 10
POLL_MINUTES = 10
IMPROVE_SHARE = 0.3  # up to this share of each night's requests improve near-misses instead of inventing new ideas
FOCUS = [
    "trend following on single ETFs and baskets",
    "cross-sectional momentum and rotation (sectors, countries, asset classes)",
    "mean reversion: buying dips in uptrends, fading spikes",
    "breakouts and channel strategies",
    "defensive mixes: bonds, gold and a market regime filter",
    "blends of two or three signal families",
    "volatility targeting and moderate leverage on the strongest ideas so far",
    "long-short versions of the best long-only ideas",
    "small variations of the current top five, one change each",
    "wildcards: ideas unlike anything tried so far",
]


def _model_cost(model, usage):
    from ..agent.trader import cost_of

    return cost_of(model, usage) * 0.5  # batches are half price


def submit(store, settings, client=None):
    """Sends tonight's batch. Returns its id, or None if one is still being worked on."""
    state = store.get_state(STATE)
    if state.get("batch_id"):
        return None
    client = client or anthropic.Anthropic(api_key=settings.anthropic_key)
    per_day = max(int(settings.research_per_day), 1)
    n = max(1, math.ceil(per_day / PER_REQUEST))
    per = math.ceil(per_day / n)
    trials = store.rows("research_trials")
    rounds = store.rows("research_rounds", order="id", desc=True, limit=5)
    notes = [r["notes"] for r in rounds if r.get("notes")]
    board = leaderboard_text(trials, len(trials), notes)
    system = [{"type": "text", "text": SYSTEM},
              {"type": "text", "text": f"Results so far:\n{board}", "cache_control": {"type": "ephemeral"}}]
    schema = anthropic.transform_schema(Proposal.model_json_schema())

    def request(custom_id, content):
        return {"custom_id": custom_id, "params": {
            "model": settings.research_model, "max_tokens": 16000, "system": system,
            "output_config": {"effort": "medium", "format": {"type": "json_schema", "schema": schema}},
            "messages": [{"role": "user", "content": content}]}}

    # Near-misses first: each improve request carries up to `per` of them, one improved version asked for each
    misses = optimise.near_misses(trials, int(n * IMPROVE_SHARE) * per) if n > 1 else []
    groups = [misses[i:i + per] for i in range(0, len(misses), per)]
    requests = [request(f"improve-{g}", "These strategies nearly passed. For each one, propose one improved version "
                        "that fixes why it failed (one or two changes, with a reason), and set `parent` to its exact "
                        "name. Don't just shrink or stretch every setting; the code already tunes those.\n\n"
                        + json.dumps([optimise.for_claude(t) for t in group], indent=1))
                for g, group in enumerate(groups)]
    day = now().toordinal()
    requests += [request(f"focus-{i}", f"Propose {per} new strategies to test next. Focus this batch on: "
                                       f"{FOCUS[(day + i) % len(FOCUS)]}. Don't repeat a recipe already tried.")
                 for i in range(n - len(requests))]
    batch = client.messages.batches.create(requests=requests)
    store.set_state(STATE, {**state, "batch_id": batch.id, "submitted": now().isoformat(), "model": settings.research_model,
                            "asked_for": n * per, "last_poll": None, "improving": len(misses),
                            "parents": {t["name"]: t["id"] for t in misses}})
    print(f"research factory: batch {batch.id} sent ({n} requests x {per} strategies)")
    return batch.id


def collect(store, settings, load_closes, client=None, force=False):
    """If the batch has finished: backtest every strategy in it, save the round and promote the winners.
    Checks Anthropic at most every POLL_MINUTES. Returns the new trials, or None if nothing was ready."""
    from datetime import datetime, timedelta

    state = store.get_state(STATE)
    batch_id = state.get("batch_id")
    if not batch_id:
        return None
    t = now()
    if not force and state.get("last_poll") and t - datetime.fromisoformat(state["last_poll"]) < timedelta(minutes=POLL_MINUTES):
        return None
    client = client or anthropic.Anthropic(api_key=settings.anthropic_key)
    state["last_poll"] = t.isoformat()
    store.set_state(STATE, state)
    if client.messages.batches.retrieve(batch_id).processing_status != "ended":
        return None

    model = state.get("model") or settings.research_model
    parents = state.get("parents") or {}
    recipes, notes, cost, failed = [], [], 0.0, 0
    for r in client.messages.batches.results(batch_id):
        if r.result.type != "succeeded":
            failed += 1
            continue
        msg = r.result.message
        cost += _model_cost(model, msg.usage)
        text = next((b.text for b in msg.content if b.type == "text"), "")
        if msg.stop_reason == "refusal" or not text:
            failed += 1
            continue
        try:
            data = json.loads(text)
        except ValueError:
            failed += 1
            continue
        notes.append(str(data.get("notes") or ""))
        for raw in data.get("recipes") or []:
            try:  # one bad recipe (say, leverage over the cap) doesn't sink the other nine
                x = Recipe.model_validate(raw)
            except ValueError:
                continue
            parent = parents.get(x.parent) if x.parent and r.custom_id.startswith("improve") else None
            recipes.append((x.name, x.hypothesis, to_dict(x), parent, "improved" if parent else "claude"))

    close = load_closes()  # if this fails (Yahoo down), the batch stays and is collected next time
    new = score(store, close, recipes, {"model": model, "notes": "\n\n".join(notes)[:6000], "cost": round(cost, 4),
                                        "batch_id": batch_id})
    promoted = [x for x in new if x["status"] == "promoted"]
    from ..paper import add as to_paper

    for x in promoted:  # straight to the paper desk, run exactly as coded (not traded by Claude)
        to_paper(store, x)
    day = t.date().isoformat()
    today = state.get("today") if (state.get("today") or {}).get("date") == day else {"date": day, "tested": 0,
                                                                                         "promoted": 0, "cost": 0.0}
    today = {"date": day, "tested": today["tested"] + len(new), "promoted": today["promoted"] + len(promoted),
             "cost": round(today["cost"] + cost, 4)}
    store.set_state(STATE, {"today": today, "last": {"ts": t.isoformat(), "batch_id": batch_id, "tested": len(new),
                                                     "promoted": len(promoted), "failed_requests": failed,
                                                     "improved": sum(1 for x in new if x.get("parent_id")),
                                                     "cost": round(cost, 4)}})
    if promoted:
        names = ", ".join(x["name"] for x in promoted)
        notify("New strategy passed every test", "A strategy passed the research tests. Tap to see it.",
               detail=f"{names} passed every research test (validation, deflated Sharpe, robustness and the locked "
                      f"holdout) and is now on the paper desk, running exactly as coded. It needs "
                      f"{settings.graduate_months_swing} months there before you decide on it.", store=store)
    return new


def describe(recipe):
    """A recipe in plain words, for the playbook."""
    sig = "; ".join(f"{s['type'].replace('_', ' ')} ({', '.join(f'{k} {v:g}' for k, v in s['params'].items())})"
                    for s in recipe["signals"])
    parts = [f"Signals: {sig}.", f"Trade: {', '.join(recipe['universe'])}.",
             f"Rebalance {dict(D='daily', W='weekly', M='monthly').get(recipe.get('rebalance'), 'daily')}, "
             f"{'inverse-volatility' if recipe.get('sizing') == 'inverse_vol' else 'equal'} weights."]
    if recipe.get("regime_filter"):
        parts.append(f"No long stock positions while SPY is below its {recipe.get('regime_days') or 200}-day average.")
    if recipe.get("target_vol"):
        parts.append(f"Scale to {recipe['target_vol']:.0%} yearly volatility, up to {recipe.get('max_leverage', 1):g}x.")
    parts.append("Shorts allowed." if recipe.get("allow_short") else "Long only.")
    return " ".join(parts)


def add_to_playbook(store, trial):
    from ..agent.desk import playbook, save_playbook

    book = playbook(store)
    if any(p.get("trial_id") == trial.get("id") and trial.get("id") for p in book):
        return
    v, h = trial.get("validation") or {}, trial.get("holdout") or {}
    book.append({"id": max([p["id"] for p in book] or [0]) + 1, "status": "active", "desk": "stocks",
                 "source": "research", "trial_id": trial.get("id"), "name": trial["name"][:80],
                 "rules": describe(trial["recipe"]), "symbols": trial["recipe"]["universe"], "hold": "swing",
                 "why": f"{trial.get('hypothesis') or ''} Validation Sharpe {v.get('sharpe', 0):.2f} vs SPY "
                        f"{v.get('spy_sharpe', 0):.2f}; holdout {h.get('sharpe', 0):.2f} vs {h.get('spy_sharpe', 0):.2f}.",
                 "created": now().isoformat(), "updated": now().isoformat()})
    save_playbook(store, book)
