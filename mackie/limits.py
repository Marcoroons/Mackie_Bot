"""Claude can ask for a limit to change; only marco can change it.

A desk (in a check or review) or the desk chat calls propose_limit_change with the new value and its evidence. The
code checks the value is inside the range the Settings page allows, saves the proposal and sends marco Approve /
Decline buttons on Telegram (also on the Claude page). Approving writes the new value to the saved settings, exactly
like changing it on the Settings page. A declined change can't be proposed again for COOLDOWN_DAYS.
"""
from datetime import timedelta

from .config import EDITABLE
from .store import now

STATE = "limit_proposals"
COOLDOWN_DAYS = 7
KEYS = ("risk_per_trade", "daily_loss_limit", "max_drawdown", "max_position_pct", "max_exposure", "stress_exposure",
        "max_trades_per_day", "agent_daily_spend")  # the crypto desk's limits left with it when it was parked
WHOLE = {"max_trades_per_day", "crypto_max_trades"}
MONEY = {"agent_daily_spend", "crypto_daily_spend"}

TOOL = {"name": "propose_limit_change",
        "description": "Ask marco to change one of the safety limits, when the evidence says it's wrong for how you "
                       "trade (not to get one trade through). He gets Approve / Decline buttons; nothing changes "
                       "until he approves. Percent limits are fractions (0.02 = 2%).",
        "input_schema": {"type": "object", "properties": {
            "limit": {"type": "string", "enum": list(KEYS)},
            "value": {"type": "number"},
            "reason": {"type": "string", "description": "the evidence: what happened, how often, and what the new "
                                                        "value would have changed"}},
            "required": ["limit", "value", "reason"]}}

PROMPT = ("If a safety limit keeps getting in the way of good trades, or looks too loose for the risk you see, you may "
          "call propose_limit_change once with the evidence. marco decides; until then the limit stands and you work "
          "within it.")


def show(key, value):
    if key in WHOLE:
        return f"{value:g}"
    if key in MONEY:
        return f"${value:g}"
    return f"{value * 100:g}%"


def proposals(store):
    return (store.get_state(STATE) or {}).get("items", [])


def pending(store):
    return [p for p in proposals(store) if p["status"] == "pending"]


def _save(store, items):
    store.set_state(STATE, {"items": items[-100:]})


def propose(store, settings, key, value, reason, by="claude"):
    """Saves a proposal and asks marco. Returns {"ok": bool, ...} for the tool result."""
    from .notify import notify

    if key not in KEYS:
        return {"ok": False, "why": f"{key} isn't a limit Claude can propose changing"}
    label, low, high = EDITABLE[key]
    value = float(value)
    if key in WHOLE:
        value = float(int(round(value)))
    if not low <= value <= high:
        return {"ok": False, "why": f"{label} must be between {show(key, low)} and {show(key, high)}"}
    current = float(getattr(settings, key))
    if value == current:
        return {"ok": False, "why": f"{label} is already {show(key, current)}"}
    items = proposals(store)
    cutoff = (now() - timedelta(days=COOLDOWN_DAYS)).isoformat()
    if any(p["key"] == key and p["status"] == "declined" and p.get("decided", "") >= cutoff for p in items):
        return {"ok": False, "why": f"marco declined a change to {label.lower()} in the last {COOLDOWN_DAYS} days"}
    for p in items:  # a newer proposal for the same limit replaces an unanswered one
        if p["key"] == key and p["status"] == "pending":
            p.update(status="replaced", decided=now().isoformat())
    item = {"id": max([p["id"] for p in items] or [0]) + 1, "key": key, "label": label, "current": current,
            "value": value, "reason": str(reason)[:1500], "by": by, "status": "pending", "ts": now().isoformat()}
    _save(store, items + [item])
    notify(f"Claude asks to change {label.lower()}", "Claude proposed a limit change. Tap to decide.",
           detail=f"{label}: {show(key, current)} to {show(key, value)}. {item['reason']}",
           buttons=[[("Approve", f"limit-yes:{item['id']}"), ("Decline", f"limit-no:{item['id']}")]], store=store)
    return {"ok": True, "id": item["id"], "status": "waiting for marco"}


def decide(store, pid, approve, who="marco"):
    items = proposals(store)
    p = next((x for x in items if x["id"] == int(pid)), None)
    if p is None:
        return {"ok": False, "why": "no such proposal"}
    if p["status"] != "pending":
        return {"ok": False, "why": f"it's {p['status']}, not waiting for a decision"}
    p.update(status="approved" if approve else "declined", decided=now().isoformat())
    if approve:
        saved = store.get_state("settings") or {}
        saved[p["key"]] = int(p["value"]) if p["key"] in WHOLE else p["value"]
        saved["history"] = (saved.get("history") or [])[-49:] + [{
            "ts": now().isoformat(), "changes": [f"{p['label']}: {show(p['key'], p['current'])} to "
                                                f"{show(p['key'], p['value'])} (Claude's proposal, approved by {who})"]}]
        store.set_state("settings", saved)
    _save(store, items)
    return {"ok": True, "proposal": p}
