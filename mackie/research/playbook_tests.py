"""Backtesting the Claude desk's playbook. A strategy agreed in the desk chat is text rules the desk runs on judgment
(mackie/agent/desk.py, save_strategy). Until 2026-11-25 nothing tested them, so they were the only strategies that
traded without passing a single rule. marco chose "test, pause on fail":

- Every active playbook strategy is sent to the next nightly research batch, once per version of its rules: one
  request asks Claude to build up to VERSIONS testable versions of it from research's pieces, as close to the rules
  as the pieces allow (custom_id "pb-<id>", or "day-pb-<id>" for a day trade).
- The versions go through the same 12 rules as every other strategy (mackie/research/loop.py). A version that passes
  goes on the paper desk like any winner.
- The result is saved on the playbook strategy as `research` {status, rules, why, trials, ...}:
  "waiting" (queued), "sent" (in a batch), "passed", "failed" or "not_tested" (research's pieces can't express it,
  or nothing new could be tested). On "failed" the strategy is paused and marco is told; he can turn it back on in
  the desk chat, and it isn't re-sent until its rules change. While waiting it keeps trading on paper, labelled.
"""
import hashlib

from ..store import now

VERSIONS = 3
PASSED, FAILED, UNTESTED, WAITING, SENT = "passed", "failed", "not_tested", "waiting", "sent"


def _book(store):
    from ..agent.desk import playbook

    return playbook(store)


def _save(store, book):
    from ..agent.desk import save_playbook

    save_playbook(store, book)


def version(p):
    """A short fingerprint of a strategy's rules: a new version of the rules is tested again."""
    text = "|".join(str(p.get(k) or "") for k in ("rules", "symbols", "hold"))
    return hashlib.sha1(text.encode()).hexdigest()[:10]


def kind(p):
    return "swing" if str(p.get("hold") or "").lower() == "swing" else "day"


def _testable(p):
    return p.get("status") == "active" and (p.get("desk") or "stocks") == "stocks" and p.get("source") != "research"


def due(store):
    """Active playbook strategies whose current rules haven't been sent to research yet."""
    out = []
    for p in _book(store):
        r = p.get("research") or {}
        if _testable(p) and (r.get("rules") != version(p) or r.get("status") == WAITING):
            out.append(p)
    return out


def prompt(p):
    syms = ", ".join(p.get("symbols") or []) or "the desk's usual liquid stocks and ETFs"
    return (f"marco and the Claude trading desk agreed this strategy in their chat, and the desk trades it on "
            f"judgment. It has never been backtested. Build up to {VERSIONS} testable versions of it from the pieces "
            f"you have, each as close to these rules as the pieces allow (different reasonable readings of the same "
            f"rules, not new ideas). Name them \"{p['name'][:60]} v1\", \"v2\" and so on, and say in each hypothesis "
            f"which part of the rules it couldn't express exactly. If the pieces can't express the strategy at all, "
            f"return no recipes and say why in `notes`. Leave `parent` empty.\n\n"
            f"Name: {p['name']}\nRules: {p.get('rules')}\nSymbols: {syms}\nHeld: {p.get('hold') or 'day'}\n"
            f"Why: {p.get('why') or ''}")


def requests(store):
    """[(custom_id, kind, prompt, playbook id)] for tonight's batch."""
    return [(f"{'day-' if kind(p) == 'day' else ''}pb-{p['id']}", kind(p), prompt(p), p["id"]) for p in due(store)]


def playbook_id(custom_id):
    """The playbook strategy a batch request tested, or None."""
    tail = custom_id[4:] if custom_id.startswith("day-") else custom_id
    return int(tail[3:]) if tail.startswith("pb-") and tail[3:].isdigit() else None


MAX_TRIES = 3  # batches a strategy is sent in before an error-free result; then it counts as not testable


def retry(store, ids, why):
    """Puts strategies whose request failed, or whose versions couldn't be run, back in the queue for the next
    batch. After MAX_TRIES it is saved as not testable. Returns the ids given up on."""
    book, ids, gave_up = _book(store), set(ids), []
    for p in book:
        if p["id"] not in ids:
            continue
        r = p.get("research") or {}
        tries = int(r.get("tries") or 0) + 1
        if tries >= MAX_TRIES:
            gave_up.append(p["id"])
        p["research"] = {**r, "status": WAITING, "rules": version(p), "tries": tries, "why": str(why)[:300]}
    _save(store, book)
    return gave_up


def mark_sent(store, ids, batch_id):
    book, ids = _book(store), set(ids)
    for p in book:
        if p["id"] in ids:
            p["research"] = {**(p.get("research") or {}), "status": SENT, "rules": version(p), "batch_id": batch_id,
                             "sent": now().isoformat()}
    _save(store, book)


def resolve(store, results):
    """results: {playbook id: {"trials": [new trials of its versions], "notes": [Claude's notes]}}. Saves each
    result on its strategy, pauses the ones research failed and tells marco. Returns {id: research dict}."""
    from ..notify import notify

    book, out = _book(store), {}
    for p in book:
        if p["id"] not in results:
            continue
        res = results[p["id"]]
        trials, notes = res.get("trials") or [], [n for n in res.get("notes") or [] if n]
        won = [x for x in trials if x.get("status") == "promoted"]
        tried = [{"name": x.get("name"), "failed_at": x.get("failed_at"), "status": x.get("status")} for x in trials]
        r = {"rules": (p.get("research") or {}).get("rules") or version(p), "decided": now().isoformat(), "trials": tried,
             "tries": (p.get("research") or {}).get("tries")}
        if won:
            r.update(status=PASSED, why=f"{won[0]['name']} passed every research rule and is on the paper desk")
            title, detail = "Playbook strategy passed research", (
                f"{p['name']}: a coded version ({won[0]['name']}) passed all 12 research rules and now runs on the "
                "paper desk as coded. The desk keeps trading the playbook version by judgment.")
        elif trials:
            stops = ", ".join(f"{x['name']} at {x['failed_at']}" for x in tried)
            r.update(status=FAILED, why=f"every coded version failed a research rule ({stops})")
            p["status"], p["paused_by"], p["updated"] = "paused", "research", now().isoformat()
            title, detail = "Playbook strategy paused: it failed research", (
                f"{p['name']} was backtested in {len(trials)} coded version{'' if len(trials) == 1 else 's'} and "
                f"none passed: {stops}. The desk has stopped trading it. To run it anyway, tell the desk chat to "
                "turn it back on; it won't be re-tested until its rules change.")
        else:
            r.update(status=UNTESTED, why=(notes[0][:300] if notes else "no new version could be tested"))
            title, detail = "Playbook strategy couldn't be backtested", (
                f"{p['name']}: research couldn't test it ({r['why']}). The desk keeps trading it by judgment, "
                "untested.")
        p["research"] = r
        out[p["id"]] = r
        notify(title, "A playbook strategy has its research result. Tap to see it.", detail=detail, store=store)
    _save(store, book)
    return out


def label(p):
    """A few words on a playbook strategy's test, for the report and the desk."""
    r = p.get("research") or {}
    s = r.get("status")
    if not r:
        return "untested, backtest queued"
    if s in (WAITING, SENT) and r.get("rules") == version(p):
        return "untested, backtest queued" if s == WAITING else "untested, in tonight's backtest"
    if r.get("rules") != version(p):
        return "untested (rules changed), backtest queued"
    if s == PASSED:
        return "passed research"
    if s == FAILED:
        return "failed research" + (", running because you turned it back on" if p.get("status") == "active" else "")
    if s == UNTESTED:
        return f"can't be backtested: {r.get('why', '')[:80]}"
    return "untested"
