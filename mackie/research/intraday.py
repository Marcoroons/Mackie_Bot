"""Day-trade research: the same factory, gates and paper desk as the daily strategies, on 5-minute bars.

Claude designs day-trade strategies from the day-trading lab's fixed pieces (mackie/daytrade/spec.py: an entry
rule, stop, target, entry window, day filters and markets). The code backtests each one on Alpaca's 5-minute bars
since 2016 with the lab's engine (mackie/daytrade/engine.py: signal at a bar's close, entry at the next bar's open,
stop checked before target, everything sold by the exit time, nothing held overnight).

The years are split like the daily research, and the same rules decide (mackie/research/loop.py, gates):
- training 2016-2021: full results shown to Claude
- validation 2022-2023: Sharpe must be at least MIN_SHARPE (1.0) with an alpha above 0 against SPY (loop._bar), with
  at least MIN_TRADES trades;
  growth at least 4% a year (no cash to beat: nothing is held overnight), also at a size inside prop-firm loss
  limits; at least half the training Sharpe;
  a positive return in more than half of the years 2016-2023; at most 8 tunable settings (count_params); the
  deflated Sharpe after counting every day-trade idea family tried; the 20% nudge test; the same Sharpe floor at twice
  COST_PCT; then Monte Carlo and the sell-offs
- capacity (capacity(), shown only): dollars it could run before its average trade is over 1% of the least traded
  market's median daily dollar volume in the validation years, from the 5-minute bars' volume
- holdout 2024 onward: locked, checked once per idea, must clear the same bar again and the money rule
  (until 2026-11-24: beat SPY's Sharpe and grow more than SPY at SPY's risk)
Winners go to the paper desk as "day" strategies (3 months there, then marco decides).
"""
import copy
import json
from datetime import date

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field
from pydantic.json_schema import SkipJsonSchema

from ..daytrade import engine as day_engine
from ..daytrade.spec import DATA_START, DIRECTIONS, ENTRIES, MARKETS, TARGETS, DayStrategy
from . import engine

TRAIN = ("2016-01-01", "2021-12-31")
VALIDATION = ("2022-01-01", "2023-12-31")
HOLDOUT = ("2024-01-01", None)
COST_PCT = 0.03        # per side, incl. slippage: the lab's default for liquid ETFs and big stocks
PAPER_COST_PCT = 0.06  # twice that on the paper desk, like the daily strategies
MIN_TRADES = 40        # in the two validation years; fewer and the Sharpe can't be trusted
MIN_SHARPE = 1.0       # the Sharpe a day trade needs in the test years and the locked years (loop._bar)
HOLDOUT_MIN_TRADES = 20
BENCH = "SPY"
CAPACITY_SHARE = 0.01  # capacity: the average trade may be at most this share of a market's median daily dollar volume


def is_day(t):
    """True for a day-trade trial (its recipe says engine "day"); daily ETF recipes have no engine key."""
    return (t.get("recipe") or {}).get("engine") == "day"


class Param(BaseModel):
    name: str
    value: float


class DayIdea(DayStrategy):
    """What Claude fills in for one day-trade strategy (the lab's DayStrategy, with research's extra fields)."""
    hypothesis: str = Field(description="one sentence: who is on the other side of this trade and why it pays")
    params: list[Param] = Field(default_factory=list, description="settings of the entry rule, by name")
    parent: str | None = Field(default=None, description="for an improved version of an earlier strategy: that "
                                                         "strategy's exact name; otherwise null")
    start: SkipJsonSchema[date] = DATA_START
    end: SkipJsonSchema[date | None] = None
    cost_pct: SkipJsonSchema[float] = COST_PCT


class DayProposal(BaseModel):
    notes: str = Field(description="what the results so far suggest, and what this batch tests")
    recipes: list[DayIdea]


# The settings that can be left off (null in a stored recipe). Claude writes 0, or "" for text, to leave one off.
OFF = tuple(k for k, p in DayProposal.model_json_schema()["$defs"]["DayIdea"]["properties"].items() if "anyOf" in p)


def ask_schema():
    """The form Claude fills in for a batch of day-trade ideas: DayProposal's schema with every field required and no
    "this or null" fields. Anthropic turns the form into a grammar before Claude writes, and each optional or
    nullable field roughly doubles that grammar. A DayIdea has 17 optional fields and 8 nullable ones (the daily
    recipe has 2 and 3), which Anthropic can refuse as "Schema is too complex for compilation" even though its
    published limits (24 and 16) are met; every request then comes back as an error and no day trade is tested.
    Here Claude writes the default itself and uses 0 (or "") for a setting that is off; from_claude turns those back."""
    schema = copy.deepcopy(DayProposal.model_json_schema())
    idea = schema["$defs"]["DayIdea"]
    for name, p in idea["properties"].items():
        options = p.pop("anyOf", None)
        if options:
            real = next(o for o in options if o.get("type") != "null")
            text = real["type"] == "string"
            lo, hi = real.get("minimum"), real.get("maximum")
            p["type"] = real["type"]
            said = "null" in p.get("description", "")  # the description already says what leaving it off does
            p["description"] = (p.get("description", "").replace("null", '""' if text else "0")
                                + ("" if text and said else '; "" when not used' if text else
                                   f"; otherwise {lo:g} to {hi:g}" if said else f"; 0 = not used, otherwise {lo:g} to {hi:g}"))
            p.pop("default", None)
    idea["required"] = list(idea["properties"])
    return schema


def from_claude(raw):
    """One idea as Claude wrote it on ask_schema's form, as a DayIdea: 0 and "" on a setting that can be off mean off."""
    return DayIdea.model_validate({k: None if k in OFF and v in (0, "") else v for k, v in dict(raw).items()})


def to_dict(idea):
    """A validated idea as the recipe stored with its trial: DayStrategy fields plus engine "day"."""
    d = idea.model_dump(mode="json", exclude={"hypothesis", "parent", "start", "end", "cost_pct"})
    d["params"] = {p["name"]: p["value"] for p in d["params"] if p["name"] in ENTRIES[idea.entry].settings}
    strategy = DayStrategy.model_validate({**d, "start": DATA_START})
    d["params"] = strategy.settings()  # defaults filled in, values kept in range
    return {"engine": "day", **d}


def strategy(recipe, cost_pct=COST_PCT):
    fields = {k: v for k, v in recipe.items() if k != "engine"}
    return DayStrategy.model_validate({**fields, "start": DATA_START, "end": None, "cost_pct": cost_pct})


def markets(recipes):
    """Every market these recipes trade, plus SPY for the benchmark."""
    return sorted({m for r in recipes for m in r.get("markets", [])} | {r["hedge"] for r in recipes if r.get("hedge")}
                  | {BENCH})


def returns(recipe, days, cost_pct=COST_PCT):
    """Daily account returns (0 on days with no trade) and the trades, over all the history in `days`."""
    daily, _, trades = day_engine.run(strategy(recipe, cost_pct), days)
    return daily, trades


def bench(days):
    """SPY bought and held, close to close."""
    spy = days.get(BENCH) or []
    return pd.Series({d.date: d.close[-1] / d.prev_close - 1 for d in spy if d.prev_close == d.prev_close},
                     dtype=float)


def _profit_factor(r):
    wins, losses = r[r > 0].sum(), -r[r <= 0].sum()
    return float(wins / losses) if losses > 0 else (9.99 if wins > 0 else 0.0)


def _slice(daily, trades, spy, span, min_trades):
    lo, hi = pd.Timestamp(span[0]), pd.Timestamp(span[1]) if span[1] else pd.Timestamp.max
    r = daily[(daily.index >= lo) & (daily.index <= hi)]
    out = engine.stats(r, spy)
    if out is None:
        return None
    t = trades[(trades["date"] >= lo) & (trades["date"] <= hi)] if len(trades) else trades
    n = int(len(t))
    out.update({"trades": n, "win_rate": float((t["return"] > 0).mean()) if n else 0.0,
                "avg_trade": float(t["return"].mean()) if n else 0.0,
                "profit_factor": _profit_factor(t["return"]) if n else 0.0, "enough_trades": n >= min_trades})
    return out


def evaluate(recipe, days, include_holdout=False, cost_pct=COST_PCT):
    """Scores for each slice, the same shape as the daily engine's. The holdout only when asked (once)."""
    daily, trades = returns(recipe, days, cost_pct)
    if daily.empty:
        return {"train": None, "validation": None}
    spy = bench(days)
    out = {"train": _slice(daily, trades, spy, TRAIN, 0), "validation": _slice(daily, trades, spy, VALIDATION, MIN_TRADES),
           "years": engine.yearly(daily, None, (TRAIN[0], VALIDATION[1]))}
    if include_holdout:
        out["holdout"] = _slice(daily, trades, spy, HOLDOUT, HOLDOUT_MIN_TRADES)
    return out


FILTERS = ("stop_pct", "trail_pct", "min_gap_pct", "max_gap_pct", "trend_days", "min_prev_range_pct")
TIMING = ("earliest_entry", "latest_entry", "exit_time", "max_trades_per_day")


def count_params(recipe):
    """Settings that could be tuned: every setting of the entry rule (defaults count, the rule always uses them),
    each optional stop or day filter that is switched on, target_value unless the rule's own target is used, and
    each entry/exit time or trades-per-day limit moved from the lab's default. Pick-one choices (entry rule,
    direction, target type, markets) aren't counted."""
    s = strategy(recipe)
    n = len(ENTRIES[s.entry].settings) + sum(getattr(s, k) not in (None, 0) for k in FILTERS)
    n += s.target != "natural"
    return n + sum(getattr(s, k) != DayStrategy.model_fields[k].default for k in TIMING)


def capacity(recipe, days, share=CAPACITY_SHARE):
    """Roughly how many dollars the strategy could run before its average trade is more than `share` of the median
    daily dollar volume (close x volume, summed over the 5-minute bars) of the least traded of its markets, in the
    validation years. Each market gets an equal slice of the account, so a trade is the account / number of markets.
    Shown only, not a rule. {"dollars": None, "note": ...} when the bars carry no volume."""
    markets = (recipe.get("markets") or []) + ([recipe["hedge"]] if recipe.get("hedge") else [])
    lo, hi = (pd.Timestamp(x) for x in VALIDATION)
    medians = {}
    for m in markets:
        dollars = [float(np.sum(d.close * d.volume)) for d in days.get(m, []) if lo <= d.date <= hi]
        dollars = [x for x in dollars if x > 0]
        if dollars:
            medians[m] = float(np.median(dollars))
    missing = [m for m in markets if m not in medians]
    if not markets or missing:
        return {"dollars": None, "note": f"no volume in the 5-minute bars for {', '.join(missing) or 'its markets'}"}
    tight = min(medians, key=medians.get)
    return {"dollars": share * medians[tight] * len(markets), "market": tight, "median_dollar_volume": medians[tight],
            "share": share, "note": f"each trade at most {share:.0%} of {tight}'s median day of trading"}


NUDGED = ("stop_pct", "target_value", "trail_pct", "min_gap_pct", "max_gap_pct", "min_prev_range_pct")


def nudge(recipe, factor):
    """Every setting moved by `factor` (the robustness test), kept inside the lab's limits."""
    r = copy.deepcopy(recipe)
    limits = ENTRIES[r["entry"]].settings
    r["params"] = {k: min(max(v * factor, limits[k].low), limits[k].high) for k, v in r["params"].items() if k in limits}
    for k in NUDGED:
        if r.get(k):
            info = DayStrategy.model_fields[k].metadata
            lo = next((m.ge for m in info if hasattr(m, "ge")), 0)
            hi = next((m.le for m in info if hasattr(m, "le")), 1e9)
            r[k] = min(max(r[k] * factor, lo), hi)
    if r.get("trend_days"):
        r["trend_days"] = int(min(max(round(r["trend_days"] * factor), 5), 200))
    return r


def _catalog():
    lines = []
    for key, e in ENTRIES.items():
        settings = ", ".join(f"{k} ({s.low:g}-{s.high:g}, default {s.default:g}): {s.explain}"
                             for k, s in e.settings.items())
        extra = "".join([f" Own stop: {e.natural_stop}." if e.natural_stop else "",
                         f" Own target: {e.natural_target}." if e.natural_target else ""])
        lines.append(f"  - {key}: {e.explain} Settings: {settings}.{extra}")
    return "\n".join(lines)


SYSTEM = f"""You are a quantitative researcher looking for intraday (day-trade) strategies on US stocks and ETFs that
earn a steady profit of their own: a Sharpe ratio of at least {MIN_SHARPE:g} and a positive alpha (a return that is
left after taking away the strategy's share of SPY's move that day). They are meant for a prop-firm account with a 5%
daily and 10% total loss limit. Every position is closed the same day, so nothing is held overnight. Each market in a
strategy gets an equal share of the account. Costs of {COST_PCT}% per side are charged on every trade.

You build each strategy from fixed pieces:
- entry rule (with its settings, given as a list of name/value pairs):
{_catalog()}
- direction: {"; ".join(f"{k} = {v}" for k, v in DIRECTIONS.items())}
- stop: stop_pct (% from the entry) or 0 for the rule's own stop (1% if it has none); trail_pct adds a trailing stop
- target: {"; ".join(f"{k} = {v}" for k, v in TARGETS.items())}; target_value is the multiple or %
- timing: entries only between earliest_entry and latest_entry (HH:MM New York time); everything is sold at exit_time
- day filters: min_gap_pct / max_gap_pct (size of the overnight gap), trend_days (buy only above, short only below
  that many days' average close), min_prev_range_pct (yesterday's high-low range); max_trades_per_day per market
- hedge (pair_reversion and residual_reversion only, "" otherwise): the market every traded market is paired
  against. These two rules trade two legs at once (buy one, short the other), so they earn when a gap between related
  markets closes, whichever way the market goes. Pick pairs with an economic link: a stock and its sector ETF (AAPL,
  MSFT, NVDA against XLK; JPM against XLF; XOM against XLE), gold and silver (SLV against GLD), or two index ETFs (QQQ
  against SPY). They pay costs on both legs, so the gap must be wide enough to cover twice the usual costs.
- markets, 1 to 10 of: {"; ".join(f"{g}: {', '.join(s)}" for g, s in MARKETS.items())}
- fill in every field of the form. A stop, filter or trend_days you don't want is 0; hedge and parent are "" when
  not used.

Simulation: 5-minute bars since 2016; a signal is read at a bar's close and the trade enters at the next bar's open;
the stop is checked before the target on every bar.

History is split into training (2016-2021, full results shown), validation (2022-2023, only the Sharpe, trade count
and a pass/fail are shown) and a locked holdout you never see. A strategy needs at least {MIN_TRADES} trades in the
validation years to count, so very rare setups fail. Its validation Sharpe must be at least {MIN_SHARPE:g} and
its alpha above 0.

How to work:
- Each proposal tests one clear hypothesis about why the edge exists intraday (who is forced to trade, overnight
  news being digested, opening auctions, index rebalancing, short-term overreaction). Prefer economic reasons and
  round, robust settings over fitting. Vary one or two things against the best ideas so far, and keep some proposals
  exploring different entry rules and markets.
- Many trials make lucky results likely, so the leaderboard shows a deflated Sharpe (chance the edge is real after
  counting every idea family tried; it needs 0.85). Don't chase small validation gains or keep re-tuning one idea:
  look for different ideas that are strong in both periods.
- Costs matter most for day trades: an average trade has to clear {2 * COST_PCT:.2f}% comfortably.
- A strategy must still make money without its best 5% of trades, and make money in 90% of 1,000 reshuffles of
  its validation years, so many small reliable wins beat a few big lucky ones.
- It must lose no more than SPY over the late-2018 sell-off, the 2020 Covid crash and the 2022 bear market.
- It must also grow at least 4% a year in validation, keep at least half its training Sharpe there, make money in
  more than half of the years 2016-2023, keep that Sharpe at double the costs, and have at most 8 tunable settings
  (the entry rule's settings, each stop or day filter switched on, target_value unless the target is "natural",
  and each time or trades-per-day limit moved from its default).
- Prop-firm limits: sized to keep its worst day under 4% and its worst drop under 8% of the account (80% of a prop
  firm's 5% daily and 10% total limits) over 2016-2023, it must still grow 4% a year in validation. Tight stops and
  steady wins fit this; a strategy that loses big on some days doesn't.
- Write short notes on what you've learned, for your next round."""

FOCUS = [
    "opening range breakouts on index ETFs, with trend or gap filters",
    "fading overnight gaps back toward the previous close",
    "gap and go: following strong gaps on big stocks",
    "VWAP reversion and VWAP trend entries",
    "short-term RSI reversion inside the day",
    "first-hour momentum that carries into the afternoon",
    "sector ETFs and commodities instead of the index ETFs",
    "wildcards: combinations of filters, directions and markets unlike anything tried so far",
]


def leaderboard_text(trials, notes, top=20, recent=10):
    """What Claude sees for day trades: the best and latest with training results and a validation summary.
    Holdout results are never included."""
    from .loop import why_failed

    def row(t):
        tr, va = t.get("train") or {}, t.get("validation") or {}
        return {"name": t["name"], "hypothesis": t.get("hypothesis"), "recipe": {k: v for k, v in t["recipe"].items() if k != "engine"},
                "train": {k: round(v, 3) for k, v in tr.items() if k in ("growth", "sharpe", "alpha", "worst_drop", "spy_sharpe",
                                                                           "trades", "win_rate", "avg_trade", "profit_factor")},
                "validation_sharpe": round(va.get("sharpe", 0.0), 2) if va else None,
                "validation_spy_sharpe": round(va.get("spy_sharpe", 0.0), 2) if va else None,
                "validation_trades": va.get("trades") if va else None,
                "deflated_sharpe": round(t.get("dsr") or 0.0, 2),
                "passed_validation": t.get("status") in ("promoted", "failed_holdout"),
                "failed_at": why_failed(t) if why_failed(t) != "holdout" else None,
                "improved_version": bool(t.get("parent_id"))}
    best = sorted(trials, key=lambda t: (t.get("validation") or {}).get("sharpe", -9), reverse=True)[:top]
    latest = [t for t in sorted(trials, key=lambda t: t.get("id", 0), reverse=True) if t not in best][:recent]
    return json.dumps({"day_trade_trials_so_far": len(trials), "your_notes_from_recent_rounds": notes,
                       "best_by_validation": [row(t) for t in best], "latest_others": [row(t) for t in latest]}, indent=1)


def for_claude(t, why=None):
    """A day-trade near-miss (or, with `why`, a winner) as Claude sees it in an "improve these" request."""
    from .optimise import REASONS
    from .loop import why_failed

    tr, v = t.get("train") or {}, t.get("validation") or {}
    return {"name": t["name"], "hypothesis": t.get("hypothesis"),
            "recipe": {k: x for k, x in t["recipe"].items() if k != "engine"},
            "train": {k: round(tr[k], 3) for k in ("growth", "sharpe", "worst_drop", "spy_sharpe", "trades", "profit_factor")
                      if k in tr},
            "validation_sharpe": round(v.get("sharpe", 0), 2), "validation_spy_sharpe": round(v.get("spy_sharpe", 0), 2),
            "validation_trades": v.get("trades"), "deflated_sharpe": round(t.get("dsr") or 0, 2),
            **({"passed_every_test": True, "why_look_again": why} if why else {"why_it_failed": REASONS[why_failed(t)]})}


def describe(recipe):
    """A day-trade recipe in plain words."""
    return f"{strategy(recipe).describe()}. Markets: {', '.join(recipe.get('markets', []))}."

