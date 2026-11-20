"""Health alerts: tells marco on Telegram when a worker job keeps failing, and when it works again.

Jobs: "claude" (the Claude desk run), "research_submit" and "research_collect" (the nightly research batch),
"paper" (the paper desk update) and "executor" (approved strategies trading, mackie/executor.py).

Rules, kept in bot_state "health" (one small counter per job):
- One failure is ignored (a network blip). The second failure in a row sends one alert with the error's first line.
- Once alerted, nothing more is sent while the job keeps failing. When it next succeeds, one "working again" message.
- At most one failure alert per job every 6 hours, so a job that flaps (fails twice, works, fails twice) can't spam.
  A recovery message is only sent for an outage that was alerted.
"""
from datetime import datetime, timedelta

from .store import now

STATE = "health"
EVERY = timedelta(hours=6)
LABELS = {"claude": "The Claude desk run", "research_submit": "Sending tonight's research batch",
          "research_collect": "Collecting the research batch", "paper": "The paper desk update",
          "executor": "Approved strategies trading (executor)"}


def first_line(error):
    raw = [x for x in str(error or "").splitlines() if x.strip()]
    if not raw:
        return "unknown error"
    if raw[0].startswith("Traceback"):  # a formatted traceback: the error is the first unindented line after it
        rest = [x for x in raw[1:] if not x[0].isspace()]
        return (rest[0] if rest else raw[-1]).strip()[:300]
    return raw[0].strip()[:300]


def record(store, job, ok, error=None):
    """Counts a job's result and sends an alert when one is due. Returns "alerted", "recovered" or None."""
    from .notify import notify

    try:
        state = store.get_state(STATE) or {}
    except Exception:  # storage down: nothing to count with, and nothing worth crashing the worker over
        return None
    j = state.get(job) or {}
    if ok and not j.get("fails") and not j.get("alerted"):
        return None  # nothing to reset: no write (the worker calls this every minute for some jobs)
    label = LABELS.get(job, job)
    out = None
    if ok:
        if j.get("alerted"):
            notify(f"Working again: {label}", f"{label} is working again.",
                   detail=f"{label} worked again after {j.get('fails', 0)} failures in a row.", store=store)
            out = "recovered"
        j = {"fails": 0, "alerted": False, "last_alert": j.get("last_alert"), "last_ok": now().isoformat()}
    else:
        j["fails"] = int(j.get("fails") or 0) + 1
        j["last_error"] = first_line(error)
        j["last_fail"] = now().isoformat()
        last = j.get("last_alert")
        quiet = bool(last) and now() - datetime.fromisoformat(last) < EVERY
        if j["fails"] >= 2 and not j.get("alerted") and not quiet:
            notify(f"Failing: {label}", f"{label} failed twice in a row. Tap to see it.",
                   detail=f"{label} failed {j['fails']} times in a row. Latest error: {j['last_error']}", store=store)
            j["alerted"], j["last_alert"] = True, now().isoformat()
            out = "alerted"
    state[job] = j
    store.set_state(STATE, state)
    return out
