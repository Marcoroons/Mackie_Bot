"""One-off check (not part of the app): the market reader on real Yahoo data, and one real gate call."""
import json
import time

from mackie import history, regime
from mackie.agent import gate
from mackie.config import Settings
from mackie.store import MemoryStore

t0 = time.time()
close = history.yahoo_closes(["SPY"])
print(f"SPY closes: {len(close)} days, {close.index[0].date()} to {close.index[-1].date()}")
store = MemoryStore(verbose=False)
out = regime.update(store, close)
print(f"reader in {time.time() - t0:.0f}s:", {k: out[k] for k in ("as_of", "state", "probs", "since", "days_in_state", "fitted_on")})
print("looks:", json.dumps(out["looks"]))
log = out["log"]
from collections import Counter
print("last 12 months of states:", dict(Counter(x["state"] for x in log)))
for m in ("2025-04", "2025-08", "2026-03", "2026-10", "2026-11"):
    print(m, "".join(x["state"][0] for x in log if x["date"].startswith(m)))
R = {"universe": ["SPY", "QQQ", "IWM"], "signals": [{"type": "trend", "params": {"days": 100}, "weight": 1.0}],
     "regime_filter": False, "regime_days": None, "sizing": "equal", "target_vol": None, "max_leverage": 1.0,
     "rebalance": "D", "allow_short": False}
B = {**R, "universe": ["TLT", "IEF"], "signals": [{"type": "momentum", "params": {"days": 120}, "weight": 1.0}]}
store.set_state("paper_desk", {"strategies": [
    {"id": 1, "name": "Index trend", "kind": "swing", "status": "graduated", "recipe": R, "started": "2026-09-01"},
    {"id": 2, "name": "Bond momentum", "kind": "swing", "status": "paper", "recipe": B, "started": "2026-09-01"}]})
e = gate.nightly(Settings(), store)
print("gate:", json.dumps(e, indent=1, default=str)[:3000] if e else e)
