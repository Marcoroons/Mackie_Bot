"""marco's strategy ideas, in plain words, for the next nightly research batch.

He types one on the Research page or sends /idea <text> on Telegram. It waits in bot_state "research_ideas"
({"items": [{id, text, ts, status}]}, status "waiting" or "sent"). The research factory's next batch
(mackie/research/factory.py, submit) asks Claude to design testable strategies from every waiting idea, then marks
them "sent". The strategies Claude designs from them go through the same tests as every other strategy.
"""
from ..store import now

STATE = "research_ideas"
MAX_TEXT = 1000
KEEP = 100


def items(store):
    return (store.get_state(STATE) or {}).get("items") or []


def waiting(store):
    return [i for i in items(store) if i.get("status") == "waiting"]


def add(store, text):
    """Saves an idea. Returns it, or None if the text is empty."""
    text = " ".join(str(text or "").split())[:MAX_TEXT]
    if not text:
        return None
    rows = items(store)
    idea = {"id": max([i["id"] for i in rows] or [0]) + 1, "text": text, "ts": now().isoformat(), "status": "waiting"}
    store.set_state(STATE, {"items": (rows + [idea])[-KEEP:]})
    return idea


def mark_sent(store, ids, batch_id=None):
    ids = set(ids)
    rows = items(store)
    for i in rows:
        if i["id"] in ids and i.get("status") == "waiting":
            i.update(status="sent", sent=now().isoformat(), batch_id=batch_id)
    store.set_state(STATE, {"items": rows})


def prompt(ideas, per, kind):
    """The request text that asks Claude to turn marco's ideas into testable strategies of one kind."""
    listed = "\n".join(f"- {i['text']}" for i in ideas)
    pieces = "day-trade pieces" if kind == "day" else "pieces"
    return (f"marco, who owns this account, suggested these ideas in his own words:\n{listed}\n\n"
            f"Design up to {per} testable strategies from them with the {pieces} you have, at least one per idea "
            f"where the pieces allow it. Stay close to what he meant, and say in each hypothesis which idea it comes "
            f"from. If an idea can't be built from these pieces, skip it and say why in `notes`.")
