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
