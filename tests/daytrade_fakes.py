"""Random-walk 5-minute bars, so the day trading pages and engine can be tested without Alpaca."""
import numpy as np
import pandas as pd


def fake_bars(symbol, start="2023-01-02", days=320, seed=None):
    rng = np.random.default_rng(seed if seed is not None else sum(map(ord, symbol)))
    out, p = [], 100.0
    for d in pd.bdate_range(start, periods=days):
        idx = pd.date_range(f"{d.date()} 09:30", periods=78, freq="5min", tz="America/New_York")
        c = p * np.exp(np.cumsum(rng.normal(0, 0.002, 78)))
        o = np.r_[p * (1 + rng.normal(0, 0.004)), c[:-1]]
        out.append(pd.DataFrame({"open": o, "high": np.maximum(o, c) * 1.0005, "low": np.minimum(o, c) * 0.9995,
                                 "close": c, "volume": 1000.0}, index=idx))
        p = c[-1]
    return pd.concat(out)


def fake_alpaca_bars(key, secret, symbols, start, minutes=None):
    return {s: fake_bars(s) for s in symbols}


class FakeClaude:
    """Stands in for anthropic.Anthropic: replays scripted replies (lists of content blocks) in order."""

    def __init__(self, script):
        from types import SimpleNamespace

        self.script, self.requests = list(script), []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        from anthropic.types.beta import BetaMessage

        self.requests.append(kwargs)
        blocks = self.script.pop(0)
        stop = "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn"
        return BetaMessage.model_validate({"id": f"msg_{len(self.requests)}", "type": "message", "role": "assistant",
                                           "model": kwargs["model"], "content": blocks, "stop_reason": stop,
                                           "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}})


def tool(name, args, i=1):
    return {"type": "tool_use", "id": f"toolu_{name}_{i}", "name": name, "input": args}


def text(t):
    return {"type": "text", "text": t}
