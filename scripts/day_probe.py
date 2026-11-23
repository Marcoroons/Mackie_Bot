"""One-off check (not part of the app): why did last night's day-trade requests fail, and does the new form work?"""
import json
import os
import sys

import anthropic

from mackie.research import intraday
from mackie.research.factory import _request_error

key = os.environ.get("ANTHROPIC_API_KEY")
if not key:
    sys.exit("ANTHROPIC_API_KEY is not set as a GitHub secret")
client = anthropic.Anthropic(api_key=key)
model = os.environ.get("RESEARCH_MODEL") or "claude-sonnet-5-5"

print("== last night's batch ==")
try:
    for r in client.messages.batches.results(sys.argv[1]):
        if r.custom_id.startswith("day"):
            print(r.custom_id, r.result.type, (_request_error(r.result) if r.result.type != "succeeded" else "")[:400])
except Exception as e:
    print("could not read the batch:", type(e).__name__, str(e)[:400])

print("== one day request on the new form ==")
ok = []
schema = anthropic.transform_schema(intraday.ask_schema())
try:
    with client.messages.stream(
            model=model, max_tokens=16000, system=intraday.SYSTEM,
            output_config={"effort": "medium", "format": {"type": "json_schema", "schema": schema}},
            messages=[{"role": "user", "content": "Propose 3 new day-trade strategies to test next."}]) as s:
        msg = s.get_final_message()
    text = next((b.text for b in msg.content if b.type == "text"), "")
    print("stop:", msg.stop_reason, "usage:", msg.usage.input_tokens, msg.usage.output_tokens)
    data = json.loads(text)
    for raw in data.get("recipes") or []:
        try:
            x = intraday.from_claude(raw)
            ok.append((x.name, x.hypothesis, intraday.to_dict(x), None, "claude"))
            print("valid:", x.name)
        except Exception as e:
            print("rejected:", raw.get("name"), str(e).splitlines()[0][:300])
except Exception as e:
    print("request failed:", type(e).__name__, str(e)[:600])

print("== backtest them on Alpaca 5-minute bars, as tonight's batch will ==")
if ok:
    import time
    from mackie.daytrade.data import MarketData
    from mackie.daytrade.spec import DATA_START
    from mackie.research.loop import score
    from mackie.store import MemoryStore

    t0 = time.time()
    try:
        markets = intraday.markets([x[2] for x in ok])
        print("markets:", markets)
        days = MarketData(os.environ.get("ALPACA_API_KEY"), os.environ.get("ALPACA_SECRET_KEY"))(markets, DATA_START)
        print(f"bars loaded in {time.time() - t0:.0f}s:", {m: len(d) for m, d in days.items()})
        errors = []
        tested = score(MemoryStore(verbose=False), days, ok, {"notes": "probe"}, kind="day", errors=errors)
        print(f"tested {len(tested)} in {time.time() - t0:.0f}s; errors: {errors}")
        for t in tested:
            print(" ", t.get("name"), "| failed at:", t.get("failed_at"), "| promoted:", t.get("promoted"))
    except Exception as e:
        import traceback
        print("backtest failed:", type(e).__name__, str(e)[:600]); traceback.print_exc(limit=6)
