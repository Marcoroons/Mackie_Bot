"""One-off, read-only (not part of the app): how the luck check would score near-winners if it counted idea
families instead of every distinct recipe."""
from collections import Counter

import numpy as np

from mackie.config import Settings
from mackie.research import engine
from mackie.research.loop import _key, kind_of
from mackie.store import make_store
from mackie.trials import full, index

store = make_store(Settings())
light = index(store)
rows = full(store, [t["id"] for t in light if kind_of(t) == "swing"]).values()
rows = [t for t in rows if t.get("validation") and t.get("recipe")]


def family(r):
    return (tuple(sorted(r.get("universe") or [])), tuple(sorted(s.get("type") for s in r.get("signals") or [])),
            bool(r.get("regime_filter")), bool(r.get("allow_short")))


def fam2(r):  # coarser: signal types and filter only
    return (tuple(sorted(s.get("type") for s in r.get("signals") or [])), bool(r.get("regime_filter")))


distinct = {_key(t["recipe"]): t for t in rows}
fams, fams2 = Counter(family(t["recipe"]) for t in rows), Counter(fam2(t["recipe"]) for t in rows)
sh = [t["validation"]["sharpe"] for t in rows]
best_by_fam = {}
for t in rows:
    f = family(t["recipe"])
    if f not in best_by_fam or t["validation"]["sharpe"] > best_by_fam[f]["validation"]["sharpe"]:
        best_by_fam[f] = t
sh_f = [t["validation"]["sharpe"] for t in best_by_fam.values()]
print("swing rows", len(rows), "distinct", len(distinct), "families", len(fams), "coarse families", len(fams2))
print("spread all", round(float(np.std(sh)), 3), "spread of family bests", round(float(np.std(sh_f)), 3),
      "spread of family means", round(float(np.std([np.mean([x["validation"]["sharpe"] for x in rows if family(x["recipe"]) == f]) for f in fams])), 3))
print("biggest families", [(n, f[0][:6], f[1]) for f, n in fams.most_common(6)])
top = sorted(rows, key=lambda t: -t["validation"]["sharpe"])
want = [t for t in top if t.get("failed_at") in ("dsr", "robust", "costs", "monte_carlo", "downturn")][:15]
for t in want:
    v = t["validation"]
    out = []
    for n, sp in ((len(distinct), float(np.std(sh))), (len(fams), float(np.std(sh))), (len(fams), float(np.std(sh_f))),
                  (len(fams2), float(np.std(sh_f)))):
        out.append(round(engine.deflated_sharpe(v["sharpe"], v["days"], v["skew"], v["kurtosis"], n, sp), 3))
    print("dsr:", t["name"][:45], t["failed_at"], round(v["sharpe"], 2), "now/fam/fam+bestspread/coarse:", out,
          "stored", round(t.get("dsr") or 0, 3))
print("failed_at all swing:", dict(Counter(t.get("failed_at") for t in rows)))
print("params failures:", [(t["name"][:40], (t.get("checks") or {}).get("params")) for t in rows if t.get("failed_at") == "params"][:8])
