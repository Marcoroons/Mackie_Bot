"""One-off, read-only (not part of the app): research funnel, calibration and costs from production."""
import json
from collections import Counter
from datetime import timedelta

from mackie.config import Settings
from mackie.research.checks import CALIBRATION, funnel, shadow_report
from mackie.research.factory import STATE as FACTORY
from mackie.research.loop import kind_of
from mackie.store import make_store, now
from mackie.trials import index

store = make_store(Settings())
trials = index(store)
print("trials:", len(trials), dict(Counter(kind_of(t) for t in trials)))
print("status:", dict(Counter(t.get("status") for t in trials)))
print("origin:", dict(Counter(t.get("origin") for t in trials)))
f = funnel(trials)
print("funnel:", json.dumps(f, default=str)[:6000])
print("calibration:", json.dumps(store.get_state(CALIBRATION), default=str)[:3000])
print("shadows:", shadow_report(store))
fs = store.get_state(FACTORY) or {}
print("factory today/last:", json.dumps({k: fs.get(k) for k in ("today", "last")}, default=str)[:3000])
rounds = store.rows("research_rounds", order="id", desc=True, limit=40)
print("rounds:", [(str(r.get("ts"))[:10], r.get("cost")) for r in rounds])
since = now() - timedelta(days=7)
runs = store.recent("agent_runs", since=since, limit=5000)
by = Counter()
for r in runs:
    by[r.get("kind")] += float(r.get("cost") or 0)
print("agent spend 7d by kind:", {k: round(v, 2) for k, v in by.items()}, "runs:", len(runs))
best = sorted([t for t in trials if (t.get("validation") or {}).get("sharpe") is not None],
              key=lambda t: -t["validation"]["sharpe"])[:12]
for t in best:
    v = t["validation"]
    print("best:", t.get("name"), "|", t.get("status"), t.get("failed_at"), "| val sharpe", round(v["sharpe"], 2),
          "spy", round(v.get("spy_sharpe") or 0, 2), "| ret", v.get("annual_return") or v.get("cagr"))
from mackie.paper import pipeline
print("pipeline:", pipeline(store))

# Since the new bar (PR #40 merged 2026-11-24 20:11 UTC)
cut = "2026-11-24T20:11"
new = [t for t in trials if str(t.get("ts") or "") >= cut]
print("since new bar:", len(new), dict(Counter(kind_of(t) for t in new)))
for k in ("swing", "day"):
    print(f"  {k} failed_at:", dict(Counter(t.get("failed_at") or t.get("status") for t in new if kind_of(t) == k)))
print("  origin:", dict(Counter(t.get("origin") for t in new)))
full = __import__("mackie.trials", fromlist=["full"]).full(store, [t["id"] for t in new])
def vrow(t):
    v = t.get("validation") or {}
    return (t.get("name"), kind_of(t), t.get("failed_at"), round(v.get("sharpe") or 0, 2), round(v.get("alpha") or 0, 3),
            round(v.get("growth") or 0, 3), round(v.get("cash_growth") or 0, 3), v.get("trades"))
rows = sorted(full.values(), key=lambda t: -((t.get("validation") or {}).get("sharpe") or -9))
for t in rows[:15]:
    print("  top:", vrow(t))
import statistics
for k in ("swing", "day"):
    sh = [(t.get("validation") or {}).get("sharpe") for t in full.values() if kind_of(t) == k and (t.get("validation") or {}).get("sharpe") is not None]
    al = [(t.get("validation") or {}).get("alpha") for t in full.values() if kind_of(t) == k and (t.get("validation") or {}).get("alpha") is not None]
    if sh:
        print(f"  {k} sharpe median", round(statistics.median(sh), 2), ">=0.5:", sum(s >= 0.5 for s in sh), ">=1:", sum(s >= 1 for s in sh), "of", len(sh),
              "| alpha>0:", sum(a > 0 for a in al), "of", len(al))
# reasons inside the later rules
for t in rows[:40]:
    c = t.get("checks") or {}
    if t.get("failed_at") in ("money", "walk_forward", "consistency", "prop", "dsr", "costs", "monte_carlo", "downturn", "holdout"):
        print("  why:", t.get("name")[:40], t.get("failed_at"), "dsr", round(t.get("dsr") or 0, 3),
              {r: {kk: (round(vv, 3) if isinstance(vv, float) else vv) for kk, vv in (c.get(r) or {}).items() if kk in ("edge", "need", "ratio", "good_years", "years", "size", "passed")} for r in ("money", "walk_forward", "consistency", "prop")},
              {kk: t.get("monte_carlo", {}).get(kk) for kk in ("edge_chance", "why")} if t.get("monte_carlo") else "", (t.get("downturns") or {}).get("why"))
print("schema state:", store.get_state("schema"))
print("factory errors:", {k: fs.get(k) for k in ("day_error", "error", "submitted_day", "batch_id")})
