"""Asks Claude for the next batch of strategy recipes, given everything tried so far."""
import json
from typing import Literal

import anthropic
from pydantic import BaseModel, Field

from . import engine

SYSTEM = f"""You are a quantitative researcher looking for daily ETF strategies that earn a steady profit of their own:
a Sharpe ratio (measured above cash) of at least {engine.MIN_SHARPE:g} and a positive alpha, meaning a return above
cash that is left after taking away the strategy's share of SPY's move. They are meant for a prop-firm account with a
5% daily and 10% total loss limit, so a smooth return that doesn't depend on the stock market going up is worth more
than a high return. Owning SPY, with or without leverage, has an alpha of 0 and fails.
Leverage (up to {engine.MAX_LEVERAGE:.0f}x) and shorting are allowed. Trading costs, margin interest and borrow fees
are charged.

You build each strategy from fixed pieces:
- universe: tickers from {", ".join(engine.UNIVERSE)}
- signals (1 to 3, blended by weight), each +1 long, -1 short, 0 out:
{chr(10).join(f"  - {k}: params {', '.join(f'{p} ({lo:g}-{hi:g}, default {d:g})' for p, (lo, hi, d) in v.items())}" for k, v in engine.PARAMS.items())}
  trend = above/below its moving average; absolute_momentum = sign of the return over lookback; momentum = rank the
  universe by return over lookback (skipping the latest `skip` days), long the top_n and short the bottom top_n;
  mean_reversion = RSI dips in an uptrend (and spikes in a downtrend); breakout = new highs/lows (Turtle-style).
- regime_filter: hold no long stock positions while SPY is below its regime_days average (bonds are kept)
- sizing: "equal" or "inverse_vol" (calmer assets get more weight)
- target_vol: scale the whole portfolio to this yearly volatility (e.g. 0.15), up to max_leverage; null to skip
- rebalance: "D", "W" or "M"
- allow_short: whether -1 signals become short positions

History is split into training (1995-2012, full results shown), validation (2013-2019, only the Sharpe and a
pass/fail are shown) and a locked holdout you never see. Strategies whose ETFs started late have shorter training.

How to work:
- Each proposal tests one clear hypothesis about why the edge should exist (risk premium, behavioural, structural).
  Prefer economic reasons over fitting. Vary one or two things against the best ideas so far, and keep some
  proposals exploring different families.
- Many trials make lucky results likely, so the leaderboard shows a deflated Sharpe (chance the edge is real after
  counting every idea family tried; it needs 0.85). Don't chase small validation gains or keep re-tuning one idea:
  look for different ideas that are strong in both periods.
- The validation years are also reshuffled in month-long blocks 1,000 times; a strategy must earn more than cash in
  90% of those runs, so an edge that comes from one lucky stretch fails.
- It must also lose no more than SPY in each past sell-off it traded through (2000-02, 2008, 2011, 2015-16 and
  late 2018), so a strategy that is mostly leverage on the market fails. Trend filters, bonds or cash help here.
- Code also checks, before the luck test: validation growth at least 4% a year above cash at the strategy's own
  risk (a near-cash strategy fails); validation Sharpe at least half the training Sharpe; beating cash in more than
  half of the years 1995-2019; and at most 8 tunable settings (each signal's params, one weight per extra signal,
  regime_days, target_vol, leverage above 1x). After the nudge test its Sharpe must still be at least the floor at double trading costs,
  so fast-trading strategies need a big edge. Simple strategies with few settings pass most often.
- Prop-firm limits: a prop account is closed after a 5% day or a 10% drop from the high. Code finds the size that
  keeps the worst day and worst drop of 1995-2019 inside 80% of those, and at that size the strategy must still
  earn 4% a year above cash in validation. Leverage that only adds jumpiness doesn't help; a smooth edge does.
- Write short notes on what you've learned, for your next round."""


class Param(BaseModel):
    name: str
    value: float


class Signal(BaseModel):
    type: Literal["trend", "momentum", "absolute_momentum", "mean_reversion", "breakout"]
    params: list[Param]
    weight: float = Field(default=1.0, ge=0.1, le=1.0)


class Recipe(BaseModel):
    name: str = Field(description="short, readable, unique")
    hypothesis: str = Field(description="one sentence: why this edge should exist and keep paying")
    universe: list[str]
    signals: list[Signal]
    regime_filter: bool
    regime_days: int | None
    sizing: Literal["equal", "inverse_vol"]
    target_vol: float | None
    max_leverage: float = Field(ge=1.0, le=engine.MAX_LEVERAGE)
    rebalance: Literal["D", "W", "M"]
    allow_short: bool
    parent: str | None = Field(default=None, description="for an improved version of an earlier strategy: that "
                                                         "strategy's exact name; otherwise null")


class Proposal(BaseModel):
    notes: str = Field(description="what the results so far suggest, and what this batch tests")
    recipes: list[Recipe]


def to_dict(recipe):
    d = recipe.model_dump(exclude={"parent"})
    d["universe"] = [t for t in dict.fromkeys(d["universe"]) if t in engine.UNIVERSE]
    d["signals"] = [{"type": s["type"], "weight": s["weight"],
                     "params": engine.clean_params(s["type"], {p["name"]: p["value"] for p in s["params"]})}
                    for s in d["signals"]][:3]
    return d


def leaderboard_text(trials, n_trials, notes, top=20, recent=10):
    """What Claude sees: the best and the latest trials with training results and a validation summary.
    Holdout results are never included."""
    from .loop import why_failed

    def row(t):
        tr, va = t.get("train") or {}, t.get("validation") or {}
        return {"name": t["name"], "hypothesis": t.get("hypothesis"), "recipe": t["recipe"],
                "train": {k: round(v, 3) for k, v in tr.items() if k in ("growth", "vol", "sharpe", "worst_drop",
                                                                           "growth_at_spy_risk", "spy_sharpe", "corr_spy", "alpha")},
                "validation_sharpe": round(va.get("sharpe", 0.0), 2) if va else None,
                "validation_spy_sharpe": round(va.get("spy_sharpe", 0.0), 2) if va else None,
                "deflated_sharpe": round(t.get("dsr") or 0.0, 2),
                "passed_validation": t.get("status") in ("promoted", "failed_holdout"),
                "failed_at": why_failed(t) if why_failed(t) != "holdout" else None,  # the holdout stays hidden
                "improved_version": bool(t.get("parent_id"))}
    best = sorted(trials, key=lambda t: (t.get("validation") or {}).get("sharpe", -9), reverse=True)[:top]
    latest = [t for t in sorted(trials, key=lambda t: t.get("id", 0), reverse=True) if t not in best][:recent]
    return json.dumps({"trials_so_far": n_trials, "your_notes_from_recent_rounds": notes,
                       "best_by_validation": [row(t) for t in best], "latest_others": [row(t) for t in latest]}, indent=1)


class Researcher:
    def __init__(self, settings):
        self.client = anthropic.Anthropic(api_key=settings.anthropic_key)
        self.model = settings.claude_model

    def propose(self, trials, n_trials, notes, count=8):
        prompt = (f"Results so far:\n{leaderboard_text(trials, n_trials, notes)}\n\n"
                  f"Propose {count} new strategies to test next. Don't repeat a recipe already tried.")
        try:
            response = self.client.messages.parse(
                model=self.model,
                max_tokens=16000,
                system=SYSTEM,
                output_config={"effort": "high"},
                messages=[{"role": "user", "content": prompt}],
                output_format=Proposal,
            )
        except anthropic.APIStatusError as e:
            print(f"Claude error: {e.status_code} {e.message}")
            return None
        except anthropic.APIConnectionError:
            print("Claude unreachable.")
            return None
        if response.stop_reason == "refusal" or response.parsed_output is None:
            print(f"No proposal (stop reason: {response.stop_reason})")
            return None
        return response.parsed_output
