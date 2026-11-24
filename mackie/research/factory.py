"""The research factory: Claude designs RESEARCH_PER_DAY strategies a day, the code tests every one.

Each night the worker sends one Message Batch (half the price of normal calls): about ten requests of ten
strategies, each request focused on a different family so they don't all propose the same thing. Batches usually
finish within an hour. When there are near-misses (mackie/research/optimise.py), up to 30% of the requests ask
Claude to improve them instead of inventing new ideas. The worker then backtests every recipe with the same rules as the nightly loop
(mackie/research/loop.py): validation clears the bar (a floor Sharpe and a return SPY doesn't explain), deflated
Sharpe after counting every trial, robust to 20% nudges,
then the locked holdout, once per idea. Promoted strategies go straight onto the paper desk (mackie/paper.py), run exactly as
coded, and marco hears about it on Telegram.

DAY_SHARE of the requests are day-trade requests (mackie/research/intraday.py): Claude designs intraday strategies
from the day-trading lab's pieces, and the code backtests them on 5-minute bars since 2016 with the same rules.
Day-trade winners join the paper desk as "day" strategies.

marco's waiting ideas (mackie/research/ideas.py) go first: one swing request and one day-trade request ask Claude to
design testable strategies from them, and they're marked "sent" once the batch is on its way.
"""
import json
import math

import anthropic

from ..notify import notify
from ..store import now
from . import ideas as marco_ideas
from . import intraday, optimise
from .loop import kind_of, score
from .researcher import SYSTEM, Proposal, Recipe, leaderboard_text, to_dict

STATE = "research_factory"
PER_REQUEST = 10
POLL_MINUTES = 10
STUCK_HOURS = 22  # a batch not collected by the next night is dropped (Anthropic expires batches after 24 hours)
IMPROVE_SHARE = 0.3  # up to this share of each night's requests improve near-misses instead of inventing new ideas
DAY_SHARE = 0.3      # this share of each night's requests design day-trade strategies (5-minute bars)
DAY_NOTE = "[day trades] "  # day-trade rounds' notes start with this, so each kind reads only its own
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
    "strategies that use only markets a prop firm can trade as index, gold, silver or oil contracts: SPY, QQQ, IWM, "
    "DIA, GLD, SLV, USO (cash still waits in SHY)",
    "wildcards: ideas unlike anything tried so far",
]


def _model_cost(model, usage):
    from ..agent.trader import cost_of

    return cost_of(model, usage) * 0.5  # batches are half price


def submit(store, settings, client=None):
    """Sends tonight's batch. Returns its id, or None if one is still being worked on."""
    state = store.get_state(STATE)
    if state.get("batch_id") and not _stuck(store, state):
        return None
    state = store.get_state(STATE)
    if state.get("submitted_day") == now().date().isoformat():
        return None  # tonight's batch already went (the nightly job can run twice after a redeploy)
    client = client or anthropic.Anthropic(api_key=settings.anthropic_key)
    per_day = max(int(settings.research_per_day), 1)
    n = max(1, math.ceil(per_day / PER_REQUEST))
    per = math.ceil(per_day / n)
    everything = store.rows("research_trials")
    trials = [t for t in everything if kind_of(t) == "swing"]
    day_trials = [t for t in everything if kind_of(t) == "day"]
    rounds = store.rows("research_rounds", order="id", desc=True, limit=10)
    notes = [r["notes"] for r in rounds if r.get("notes") and not r["notes"].startswith(DAY_NOTE)][:5]
    day_notes = [r["notes"][len(DAY_NOTE):] for r in rounds if (r.get("notes") or "").startswith(DAY_NOTE)][:5]

    def system(prompt, board):
        return [{"type": "text", "text": prompt},
                {"type": "text", "text": f"Results so far:\n{board}", "cache_control": {"type": "ephemeral"}}]

    swing_system = system(SYSTEM, leaderboard_text(trials, len(trials), notes))
    day_system = system(intraday.SYSTEM, intraday.leaderboard_text(day_trials, day_notes))
    schemas = {"swing": anthropic.transform_schema(Proposal.model_json_schema()),
               "day": anthropic.transform_schema(intraday.ask_schema())}

    def request(custom_id, content, kind="swing"):
        return {"custom_id": custom_id, "params": {
            "model": settings.research_model, "max_tokens": 16000,
            "system": day_system if kind == "day" else swing_system,
            "output_config": {"effort": "medium", "format": {"type": "json_schema", "schema": schemas[kind]}},
            "messages": [{"role": "user", "content": content}]}}

    improve = ("These strategies nearly passed. For each one, propose one improved version that fixes why it failed "
               "(one or two changes, with a reason), and set `parent` to its exact name. Don't just shrink or stretch "
               "every setting{}.\n\n")
    n_day = round(n * DAY_SHARE) if n > 1 else 0
    n_swing = n - n_day
    upgrade = ("These strategies passed every test. Look for an opportunity to make each one better (one or two "
               "changes, with a reason), and set `parent` to its exact name. The original keeps running: your version "
               "must pass every test again AND beat the original's validation Sharpe by "
               f"{optimise.UPGRADE - 1:.0%} to run on paper beside it. `why_look_again` says what prompted the look.\n\n")
    # Winners due a look first (one request per kind), then near-misses: up to `per` strategies per improve request
    wins = optimise.opportunities(store, trials, per, kind="swing") if n_swing > 2 else []
    again = settings.improve_near_misses  # off: every request that isn't a winner's or marco's is a new idea
    misses = optimise.near_misses(trials, max(int(n_swing * IMPROVE_SHARE) - bool(wins), 0) * per, kind="swing") if again and n_swing > 1 else []
    groups = [misses[i:i + per] for i in range(0, len(misses), per)]
    suggested = marco_ideas.waiting(store)
    requests = [request("idea-0", marco_ideas.prompt(suggested, per, "swing"))] if suggested else []
    requests += [request("improve-w-0", upgrade + json.dumps([optimise.for_claude(t, why) for t, why in wins], indent=1))] if wins else []
    requests += [request(f"improve-{g}", improve.format("; the code already tunes those")
                         + json.dumps([optimise.for_claude(t) for t in group], indent=1))
                 for g, group in enumerate(groups)]
    day = now().toordinal()
    requests += [request(f"focus-{i}", f"Propose {per} new strategies to test next. Focus this batch on: "
                                       f"{FOCUS[(day + i) % len(FOCUS)]}. Don't repeat a recipe already tried.")
                 for i in range(n_swing - len(requests))]
    day_wins = optimise.opportunities(store, day_trials, per, kind="day") if n_day > 2 else []
    day_misses = optimise.near_misses(day_trials, max(int(n_day * IMPROVE_SHARE) - bool(day_wins), 0) * per,
                                      kind="day") if again and n_day > 1 else []
    day_groups = [day_misses[i:i + per] for i in range(0, len(day_misses), per)]
    day_requests = [request("day-idea-0", marco_ideas.prompt(suggested, per, "day"), "day")] if suggested and n_day else []
    day_requests += [request("day-improve-w-0", upgrade + json.dumps([intraday.for_claude(t, why) for t, why in day_wins],
                                                                    indent=1), "day")] if day_wins else []
    day_requests += [request(f"day-improve-{g}", improve.format("")
                             + json.dumps([intraday.for_claude(t) for t in group], indent=1), "day")
                     for g, group in enumerate(day_groups)]
    day_requests += [request(f"day-focus-{i}", f"Propose {per} new day-trade strategies to test next. Focus this batch "
                                               f"on: {intraday.FOCUS[(day + i) % len(intraday.FOCUS)]}. Don't repeat a "
                                               "recipe already tried.", "day")
                     for i in range(n_day - len(day_requests))]
    from . import playbook_tests  # the Claude desk's playbook strategies, backtested once per version of their rules

    tests = playbook_tests.requests(store)
    requests += day_requests + [request(cid, text, k) for cid, k, text, _ in tests]
    looked = [t for t, _ in wins + day_wins]
    optimise.mark_looked(store, looked)
    misses += day_misses + looked
    batch = client.messages.batches.create(requests=requests)
    marco_ideas.mark_sent(store, [i["id"] for i in suggested], batch.id)
    playbook_tests.mark_sent(store, [x[3] for x in tests], batch.id)
    store.set_state(STATE, {**state, "batch_id": batch.id, "submitted": now().isoformat(),
                            "submitted_day": now().date().isoformat(), "model": settings.research_model,
                            "asked_for": n * per, "last_poll": None, "improving": len(misses),
                            "day_requests": len(day_requests) + sum(1 for x in tests if x[1] == "day"),
                            "parents": {t["name"]: t["id"] for t in misses if kind_of(t) == "swing"},
                            "day_parents": {t["name"]: t["id"] for t in misses if kind_of(t) == "day"}})
    print(f"research factory: batch {batch.id} sent ({n} requests x {per} strategies, {n_day} of them day trades)")
    return batch.id


def _stuck(store, state):
    """A batch still not collected after STUCK_HOURS (a failed save, an expired batch, a key from another
    workspace) would block every later night. Drop it, keep why, tell marco once. Returns True if dropped."""
    from datetime import datetime, timedelta

    sent = state.get("submitted")
    if sent and now() - datetime.fromisoformat(sent) < timedelta(hours=STUCK_HOURS):
        return False
    rest = {k: v for k, v in state.items() if k not in ("batch_id", "submitted", "submitted_day", "last_poll", "parents",
                                                         "day_parents", "day_requests")}
    dropped = {"batch_id": state["batch_id"], "submitted": sent, "dropped": now().isoformat(),
               "error": state.get("collect_error")}
    store.set_state(STATE, {**rest, "collect_error": None, "dropped": dropped})
    notify("Last night's research batch was dropped", "It couldn't be collected, so tonight's batch goes out instead.",
           detail=f"The research batch sent {str(sent)[:16].replace('T', ' ')} UTC was never collected"
                  + (f" ({dropped['error']})" if dropped["error"] else "") + ". It would have blocked every later "
                  "night, so it was dropped and tonight's batch was sent.", store=store)
    return True


def _first_line(e):
    """A validation error in one line: pydantic's start with a count, then one line per field."""
    lines = [x.strip() for x in str(e).splitlines() if x.strip()]
    return " ".join(lines[1:3] if len(lines) > 2 else lines)[:200]


def _request_error(result):
    """Why one request in the batch gave no message: Anthropic's own error text when it sent one."""
    e = getattr(getattr(result, "error", None), "error", None)
    text = ": ".join(str(x) for x in (getattr(e, "type", None), getattr(e, "message", None)) if x)
    return text[:240] or f"the request {result.type}"


def _nothing_tested(t, sent):
    """Why a batch tested no strategy of one kind, from where its ideas were lost (the `trace` in collect)."""
    why = f" ({t['why']})" if t["why"] else ""
    if not t["requests"]:
        return f"none of the {sent} requests came back in the batch"
    if t["failed"] == t["requests"]:
        return f"all {t['requests']} requests to Claude failed{why}"
    if not t["proposed"]:
        return f"Claude's answers held no strategies{why}"
    if t["rejected"] == t["proposed"]:
        return f"none of the {t['proposed']} strategies Claude proposed were valid{why}"
    if t["errors"]:
        return f"{t['errors']} strategies couldn't be backtested{why}"
    return f"all {t['proposed'] - t['rejected']} valid strategies had been tested before"


def collect(store, settings, load_closes, client=None, force=False, load_days=None):
    """If the batch has finished: backtest every strategy in it, save the round and promote the winners.
    Checks Anthropic at most every POLL_MINUTES. Returns the new trials, or None if nothing was ready.
    `load_days(markets)` gives 5-minute days by market for the day-trade strategies."""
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
    parents = {"swing": state.get("parents") or {}, "day": state.get("day_parents") or {}}
    recipes = {"swing": [], "day": []}
    notes, cost, failed = {"swing": [], "day": []}, {"swing": 0.0, "day": 0.0}, 0
    # Where each kind's ideas were lost on the way to a backtest, and the first reason: research must never again
    # test nothing of one kind without saying why (see _nothing_tested)
    trace = {k: {"requests": 0, "failed": 0, "proposed": 0, "rejected": 0, "errors": 0, "tested": 0, "why": None}
             for k in recipes}

    def lost(kind, stage, why):
        trace[kind][stage] += 1
        trace[kind]["why"] = trace[kind]["why"] or str(why)[:240]

    from . import playbook_tests

    # The playbook strategies tested in this batch: {id: {"names": versions proposed, "notes": [...], "error": why}}
    tested_pb = {}
    for r in client.messages.batches.results(batch_id):
        kind = "day" if r.custom_id.startswith("day") else "swing"
        trace[kind]["requests"] += 1
        pid = playbook_tests.playbook_id(r.custom_id)
        if pid is not None:
            tested_pb[pid] = {"names": set(), "notes": [], "error": None}
        if r.result.type != "succeeded":
            failed += 1
            lost(kind, "failed", _request_error(r.result))
            if pid is not None:
                tested_pb[pid]["error"] = _request_error(r.result)
            continue
        msg = r.result.message
        cost[kind] += _model_cost(model, msg.usage)
        text = next((b.text for b in msg.content if b.type == "text"), "")
        if msg.stop_reason == "refusal" or not text:
            failed += 1
            lost(kind, "failed", f"Claude gave no answer (stop reason: {msg.stop_reason})")
            continue
        try:
            data = json.loads(text)
        except ValueError:
            failed += 1
            lost(kind, "failed", f"Claude's answer was cut off or not JSON (stop reason: {msg.stop_reason})")
            continue
        notes[kind].append(str(data.get("notes") or ""))
        if pid is not None:
            tested_pb[pid]["notes"].append(str(data.get("notes") or ""))
        improving = "improve" in r.custom_id
        for raw in data.get("recipes") or []:
            trace[kind]["proposed"] += 1
            try:  # one bad recipe (say, leverage over the cap) doesn't sink the other nine
                x = intraday.from_claude(raw) if kind == "day" else Recipe.model_validate(raw)
                recipe = intraday.to_dict(x) if kind == "day" else to_dict(x)
            except (ValueError, TypeError, AttributeError) as e:
                lost(kind, "rejected", f"{(raw.get('name') if isinstance(raw, dict) else None) or 'a recipe'} was not valid: "
                                       f"{_first_line(e)}")
                continue
            parent = parents[kind].get(x.parent) if x.parent and improving else None
            recipes[kind].append((x.name, x.hypothesis, recipe, parent,
                                  "playbook" if pid is not None else "improved" if parent else "claude"))
            if pid is not None:
                tested_pb[pid]["names"].add(x.name)

    close = load_closes()  # if this fails (Yahoo down), the batch stays and is collected next time
    days, day_error = None, None
    if recipes["day"]:
        try:  # minute bars failing only loses tonight's day-trade ideas, never the whole batch
            if load_days is None:
                raise RuntimeError("no minute data loader")
            days = load_days(intraday.markets([x[2] for x in recipes["day"]]))
        except Exception as e:
            day_error = str(e)[:200]
            print(f"research factory: {len(recipes['day'])} day-trade strategies not tested ({day_error})")
    info = {"model": model, "batch_id": batch_id}
    broken = {"swing": [], "day": []}  # recipes the engine couldn't run: left out, the rest are still tested
    new = score(store, close, recipes["swing"], {**info, "notes": "\n\n".join(notes["swing"])[:6000],
                                                 "cost": round(cost["swing"], 4)}, errors=broken["swing"])
    new_day = []
    if days is not None:
        try:  # the swing half is already saved: a day-trade failure must not leave the batch half collected
            new_day = score(store, days, recipes["day"], {**info, "notes": (DAY_NOTE + "\n\n".join(notes["day"]))[:6000],
                                                          "cost": round(cost["day"], 4)}, kind="day", errors=broken["day"])
        except Exception as e:
            day_error = f"{type(e).__name__}: {e}"[:200]
            print(f"research factory: day-trade scoring failed ({day_error})")
    for kind, tested in (("swing", new), ("day", new_day)):
        trace[kind]["tested"] = len(tested)
        for why in broken[kind]:
            lost(kind, "errors", why)
    sent_day = state.get("day_requests", trace["day"]["requests"])  # batches sent before this was saved: what came back
    if not new_day and not day_error and (sent_day or trace["day"]["requests"]):
        day_error = _nothing_tested(trace["day"], sent_day)
        print(f"research factory: no day-trade strategy tested ({day_error})")
    everything = new + new_day
    if tested_pb:
        try:  # each playbook strategy's result: passed, failed (paused) or not testable; errors go round again
            _playbook_results(store, tested_pb, everything)
        except Exception as e:
            print(f"research factory: saving playbook results failed ({e})")
    promoted = paper_winners(store, settings, everything)
    total = cost["swing"] + cost["day"]
    day = t.date().isoformat()
    today = state.get("today") if (state.get("today") or {}).get("date") == day else {"date": day, "tested": 0,
                                                                                         "promoted": 0, "cost": 0.0}
    today = {"date": day, "tested": today["tested"] + len(everything), "promoted": today["promoted"] + len(promoted),
             "cost": round(today["cost"] + total, 4)}
    last = {"ts": t.isoformat(), "batch_id": batch_id, "tested": len(everything), "promoted": len(promoted),
            "failed_requests": failed, "improved": sum(1 for x in everything if x.get("parent_id")),
            "day_tested": len(new_day), "day_error": day_error, "kinds": trace,
            "day_promoted": sum(1 for x in new_day if x["status"] == "promoted"), "cost": round(total, 4)}
    store.set_state(STATE, {"today": today, "last": last, "submitted_day": state.get("submitted_day")})
    from ..watchdog import send_digest

    send_digest(store, everything, last)  # what was tested and where it stopped, on Telegram (no Claude spend)
    return everything


def _playbook_results(store, tested_pb, everything):
    from . import playbook_tests

    results, again = {}, {}
    for pid, got in tested_pb.items():
        trials = [x for x in everything if x.get("name") in got["names"]]
        if trials:
            results[pid] = {"trials": trials}
        elif got["error"]:
            again[pid] = got["error"]
        elif got["names"]:  # versions were proposed but none could be run (minute bars down, a broken recipe)
            again[pid] = "its versions couldn't be backtested this time"
        else:  # Claude couldn't build it from research's pieces
            results[pid] = {"trials": [], "notes": got["notes"]}
    for pid in playbook_tests.retry(store, list(again), "; ".join(set(again.values()))) if again else []:
        results[pid] = {"trials": [], "notes": [f"tried {playbook_tests.MAX_TRIES} times: {again[pid]}"]}
    if results:
        playbook_tests.resolve(store, results)


def paper_winners(store, settings, new):
    """Puts the new trials that passed every rule on the paper desk and tells marco. Returns them."""
    from ..paper import add as to_paper

    promoted = [x for x in new if x["status"] == "promoted"]
    by_id = {t.get("id"): t for t in store.rows("research_trials")} if any(x.get("parent_id") for x in promoted) else {}
    for x in promoted:  # straight to the paper desk, run exactly as coded (not traded by Claude)
        kind = kind_of(x)
        to_paper(store, x, kind=kind)
        months = settings.graduate_months_day if kind == "day" else settings.graduate_months_swing
        parent = by_id.get(x.get("parent_id"))
        better = (f" It's an improved version of {parent['name']} (validation Sharpe "
                  f"{x['validation']['sharpe']:.2f} vs {parent['validation']['sharpe']:.2f}); the original keeps running "
                  "beside it so you can compare." if parent and parent.get("status") == "promoted" else "")
        locked = (x.get("checks") or {}).get("locked")
        tests = ("every research test before the locked one; its idea already passed the locked test once, so it "
                 "wasn't run again" if locked else "every research test, the locked one included,")
        notify("New strategy passed every test", "A strategy passed the research tests. Tap to see it.",
               detail=f"{x['name']} ({'day trade' if kind == 'day' else 'swing'}) passed {tests} and is now on the "
                      f"paper desk, running exactly as coded. It needs {months} months there before you decide on it."
                      f"{better}", store=store)
    from .checks import shadows

    shadows(store, new)  # failed only Monte Carlo or downturns: run on paper as a shadow, to check those rules
    return promoted


def adopt_orphans(store, settings):
    """Puts on paper any promoted trial that isn't there. A collect cut short after a trial was saved (a redeploy,
    a failed save further on) never reached paper_winners, and the retry skips the trial as already tested. Kinds
    whose one-off re-test (backfill.py) hasn't run yet are left to it. Returns the trials adopted."""
    from ..paper import strategies
    from .backfill import DONE as BACKFILL

    retested = store.get_state(BACKFILL) or {}
    on_desk = {s.get("trial_id") for s in strategies(store)}
    orphans = [t for t in store.rows("research_trials") if t.get("status") == "promoted" and t.get("id")
               and t["id"] not in on_desk and retested.get(kind_of(t))]
    return paper_winners(store, settings, orphans) if orphans else []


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
