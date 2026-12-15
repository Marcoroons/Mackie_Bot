"""Telling marco what research did, and when something has gone quiet. All in code: no Claude credits.

Two parts:

1. `digest`: after every research batch is tested, one Telegram message: how many strategies were tested (swing and
   day, new and improved), how many stopped at each rule, which passed every test, what the batch cost, and the
   totals so far.

2. `check`: alarms for things that break silently, which the job-failure alerts (mackie/health.py) can't see
   because nothing crashes:
   - worker_down: the Railway worker hasn't checked in for WORKER_QUIET.
   - research_stale: no research batch has been tested for RESEARCH_QUIET (a batch stuck, never sent, or failing).
   - old_code: Railway is running a different commit from the latest one on main, OLD_CODE_AFTER after that commit
     (a failed or paused deploy).
   - schema: Supabase is missing columns the code saves (sql/schema.sql not rerun).
   Each problem is sent once when it starts, again every REMIND while it lasts, and a "fixed" message when it clears.
   The worker runs it every hour; GitHub Actions also runs it every hour (.github/workflows/watchdog.yml), so a dead
   worker or old code still gets reported, and it also knows the latest commit on main.
"""
from collections import Counter
from datetime import datetime, timedelta

from .store import now

STATE = "watchdog"
WORKER_QUIET = timedelta(minutes=30)
RESEARCH_QUIET = timedelta(hours=30)  # research runs once a day; a day and a bit without a tested batch is a problem
OLD_CODE_AFTER = timedelta(minutes=45)
REMIND = timedelta(hours=24)
FIXED = {"worker_down": "The Railway worker is running again.", "research_stale": "Research batches are being tested again.",
         "old_code": "Railway is running the latest code on main.", "schema": "Supabase has every column the code saves.",
         "no_day_trades": "Day-trade strategies are being tested again."}


def _time(v):
    try:
        return datetime.fromisoformat(str(v)) if v else None
    except ValueError:
        return None


def _ago(t, at):
    hours = (at - t).total_seconds() / 3600
    return f"{hours * 60:.0f} minutes" if hours < 2 else f"{hours:.0f} hours" if hours < 48 else f"{hours / 24:.0f} days"


def digest(store, new, last):
    """The message sent after a research batch is tested. `new` is the batch's trials, `last` the factory summary."""
    from .paper import pipeline
    from .research.checks import LABELS, RULES
    from .research.loop import kind_of

    kinds = Counter(kind_of(t) for t in new)
    stopped = Counter(t.get("failed_at") for t in new if t.get("status") != "promoted")
    passed = [t for t in new if t.get("status") == "promoted"]
    lines = [f"Tested {len(new)} strategies ({kinds.get('swing', 0)} swing, {kinds.get('day', 0)} day trades; "
             f"{sum(1 for t in new if t.get('parent_id'))} were improved versions of near-misses)."]
    if last.get("day_error"):
        lines.append(f"Day trades not tested: {last['day_error']}")
    if last.get("failed_requests"):
        lines.append(f"{last['failed_requests']} of Claude's requests came back unusable.")
    lines += lost(last)
    if stopped:
        lines.append("\nWhere they stopped:")
        order = RULES + sorted(k for k in stopped if k not in RULES and k)
        lines += [f"  {LABELS.get(r, r)}: {stopped[r]}" for r in order if stopped.get(r)]
        if stopped.get(None):
            lines.append(f"  No result: {stopped[None]}")
    lines.append(f"\nPassed every test: {len(passed)}" + (": " + "; ".join(t["name"] for t in passed[:10]) if passed else ""))
    p = pipeline(store)
    lines.append(f"\nSo far: {p['tested']} tested, {p['passed_research']} passed every test, {p['on_paper']} on the "
                 f"paper desk, {p['awaiting']} waiting for you, {p['graduated']} approved. Batch cost ${last.get('cost', 0):.2f}.")
    return "\n".join(lines)


def lost(last):
    """One line per kind for the ideas of a batch that never reached a backtest, with the first reason (the trace
    mackie/research/factory.py collect saves in last["kinds"]). Nothing when every idea was tested."""
    lines = []
    for kind, label in (("swing", "Swing"), ("day", "Day trades")):
        t = (last.get("kinds") or {}).get(kind) or {}
        parts = [f"{t[k]} {text}" for k, text in (("failed", "requests failed"), ("rejected", "ideas weren't valid"),
                                                  ("errors", "couldn't be backtested")) if t.get(k)]
        if parts:
            lines.append(f"{label} lost on the way: {', '.join(parts)}" + (f". First reason: {t['why']}" if t.get("why") else "."))
    return lines


def send_digest(store, new, last):
    from .notify import notify

    try:
        notify("Research batch tested", f"Tested {len(new)} strategies.", page="research",
               detail=digest(store, new, last), store=store)
    except Exception as e:  # a summary is never worth losing the batch over
        print(f"research digest failed: {e}")


def problems(store, at=None, main=None):
    """{key: text} for every problem right now. `main` = {"sha", "time"} of the latest commit on main, if known."""
    at = at or now()
    out = {}
    worker = store.get_state("worker") or {}
    beat = _time(worker.get("heartbeat"))
    if not beat or at - beat > WORKER_QUIET:
        out["worker_down"] = ("The Railway worker has stopped: " + (f"last check-in {_ago(beat, at)} ago" if beat else
                              "it has never checked in") + ". Nothing trades or researches until it runs. Check the "
                              "Railway deploy logs.")
    factory = store.get_state("research_factory") or {}
    tested = _time((factory.get("last") or {}).get("ts"))
    paused = (store.get_state("settings") or {}).get("research_enabled") is False  # switched off on purpose
    if factory and not paused and (not tested or at - tested > RESEARCH_QUIET):  # an empty factory: never set up
        why = "No research batch has been tested " + (f"for {_ago(tested, at)}" if tested else "yet") + "."
        if factory.get("batch_id"):
            sent = _time(factory.get("submitted"))
            why += f" A batch was sent {_ago(sent, at) + ' ago' if sent else ''} and hasn't been collected"
            why += f": {factory['collect_error']}" if factory.get("collect_error") else "."
        else:
            why += " No batch is waiting either, so tonight's may not have been sent (see /status)."
        out["research_stale"] = why
    last = factory.get("last") or {}
    if last.get("day_error") and not last.get("day_tested"):
        out["no_day_trades"] = (f"The last research batch tested no day-trade strategies: {str(last['day_error'])[:300]}. "
                                "Swing strategies are not affected.")
    commit = worker.get("commit")
    if main and main.get("sha") and commit and commit != main["sha"]:
        since = _time(main.get("time"))
        if since and at - since > OLD_CODE_AFTER:
            out["old_code"] = (f"Railway is running old code ({commit[:7]}), not the latest on main ({main['sha'][:7]}, "
                               f"merged {_ago(since, at)} ago). The last deploy failed or is paused: check Railway.")
    try:  # forget columns Supabase has had added since (the record is only ever written when a save drops one)
        missing = store.recheck_missing() if hasattr(store, "recheck_missing") else (store.get_state("schema") or {}).get("missing")
    except Exception:
        missing = (store.get_state("schema") or {}).get("missing")
    if missing:
        out["schema"] = (f"Supabase is missing {len(missing)} columns the code saves ({', '.join(missing[:5])}). "
                         "Those values are being dropped. Rerun sql/schema.sql in Supabase's SQL editor.")
    return out


def check(store, at=None, main=None):
    """Sends an alert for each new problem, a reminder every REMIND, and a message when one is fixed.
    Returns {"sent": [keys], "fixed": [keys]}."""
    from .notify import notify

    at = at or now()
    state = store.get_state(STATE) or {}
    open_ = dict(state.get("open") or {})
    found = problems(store, at, main)
    sent, fixed = [], []
    for key, text in found.items():
        last = _time((open_.get(key) or {}).get("sent"))
        if not last or at - last > REMIND:
            notify("Something needs a look", text, detail=text, store=store)
            open_[key] = {"sent": at.isoformat(), "since": (open_.get(key) or {}).get("since") or at.isoformat()}
            sent.append(key)
    for key in [k for k in open_ if k not in found and (main or k != "old_code")]:
        notify("Fixed", FIXED.get(key, f"This is working again: {key}."), store=store)
        open_.pop(key)
        fixed.append(key)
    if sent or fixed or state.get("open") != open_:
        store.set_state(STATE, {"open": open_, "checked": at.isoformat()})
    return {"sent": sent, "fixed": fixed}


def summary(store):
    """What the hourly check prints to its log on GitHub: the state of the worker and research in a few plain values,
    with no keys or account numbers, so a fault can be read there without opening Railway or Supabase."""
    from .trials import index

    def safe(work):
        try:
            return work()
        except Exception as e:
            return f"not available ({type(e).__name__}: {e})"[:200]

    worker, factory = safe(lambda: store.get_state("worker") or {}), safe(lambda: store.get_state("research_factory") or {})
    out = {"worker": {k: worker.get(k) for k in ("heartbeat", "commit")} if isinstance(worker, dict) else worker,
           "research": {"last": factory.get("last"), "waiting_batch": bool(factory.get("batch_id")),
                        "sent": factory.get("submitted"), "day_requests": factory.get("day_requests"),
                        "collect_error": factory.get("collect_error")} if isinstance(factory, dict) else factory,
           "trials": safe(lambda: dict(Counter((t.get("recipe") or {}).get("engine") or "swing" for t in index(store)))),
           "factors": safe(lambda: {k: (store.get_state("factors") or {}).get(k) for k in ("loaded", "last_day", "error")}),
           "missing_columns": safe(lambda: (store.get_state("schema") or {}).get("missing"))}
    return out
