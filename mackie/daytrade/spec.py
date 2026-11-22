"""What a day-trading strategy is made of, in plain English.

A strategy is a `DayStrategy`: one entry rule from ENTRIES with its settings, which way it may trade, when it may
enter, how it exits, optional day filters, the markets it trades and the period it's tested on. Everything is built
from these fixed pieces, so any strategy (yours or Claude's) is safe to run and easy to read.

The `explain` texts here feed the info buttons on the dashboard and Claude's instructions, so both describe the
strategies the same way.
"""
from dataclasses import dataclass, field
from datetime import date
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

DATA_START = date(2016, 1, 1)  # Alpaca's minute history starts here

MARKETS = {
    "Index ETFs": ["SPY", "QQQ", "IWM", "DIA"],
    "Sectors": ["XLK", "XLF", "XLE", "XLV", "XLY", "XLI"],
    "Big tech stocks": ["AAPL", "MSFT", "NVDA", "AMZN", "META", "GOOGL", "TSLA"],
    "Other stocks": ["JPM", "AMD", "NFLX", "XOM"],
    "Commodities & bonds": ["GLD", "SLV", "USO", "TLT"],
}
ALL_MARKETS = [s for group in MARKETS.values() for s in group]
MAX_MARKETS = 10


@dataclass
class Setting:
    label: str
    default: float
    low: float
    high: float
    step: float
    explain: str


@dataclass
class Entry:
    title: str
    summary: str
    explain: str
    settings: dict = field(default_factory=dict)  # name -> Setting
    natural_stop: str = ""    # where the rule's own stop sits, if it has one
    natural_target: str = ""  # where the rule's own target sits, if it has one


ENTRIES = {
    "opening_range_breakout": Entry(
        "Opening range breakout",
        "Trade a break above the first minutes' high (or below their low).",
        "The first minutes after 9:30 set a range while overnight orders settle. When the price closes above that "
        "range's high, buyers have won the opening fight, so the rule buys and expects the move to continue. A close "
        "below the low is the same idea for a short. This is what the minute bot trades today.",
        {"minutes": Setting("Opening range (minutes)", 15, 5, 60, 5,
                            "How many minutes after 9:30 make up the range. Shorter ranges trigger more often but "
                            "give more false breaks.")},
        natural_stop="the other side of the opening range"),
    "gap_fade": Entry(
        "Gap fade",
        "Bet that an overnight gap closes back toward yesterday's close.",
        "When a market opens well below yesterday's close (a gap down), part of that move is often an overreaction "
        "to overnight news, and the price drifts back. The rule buys after the first 5-minute bar of a big enough "
        "gap down and aims for yesterday's close; a gap up is shorted the same way.",
        {"gap_pct": Setting("Minimum gap (%)", 0.5, 0.1, 3.0, 0.1,
                            "How far the open must be from yesterday's close before the rule trades.")},
        natural_target="yesterday's close (where the gap is filled)"),
    "gap_and_go": Entry(
        "Gap and go",
        "Follow a big overnight gap when the first bar confirms it.",
        "The opposite bet to the gap fade: a gap caused by real news keeps going. If the market gaps up and the first "
        "5-minute bar also closes higher, the rule buys; a gap down with a falling first bar is shorted.",
        {"gap_pct": Setting("Minimum gap (%)", 0.5, 0.1, 3.0, 0.1,
                            "How far the open must be from yesterday's close before the rule trades.")},
        natural_stop="the far side of the first 5-minute bar"),
    "vwap_reversion": Entry(
        "VWAP reversion",
        "Buy a stretch below the day's average price and aim back to it.",
        "VWAP is the average price everyone has paid today, weighted by volume. Big funds benchmark against it, so "
        "prices that stretch far from it tend to snap back. The rule buys when the price closes a set distance below "
        "VWAP and sells as it returns; a stretch above VWAP is shorted.",
        {"stretch_pct": Setting("Distance from VWAP (%)", 0.5, 0.1, 2.0, 0.1,
                                "How far below (or above) VWAP the price must close before the rule trades.")},
        natural_target="VWAP at the time of entry"),
    "vwap_trend": Entry(
        "VWAP trend",
        "Buy when the price crosses up through VWAP (short when it crosses down).",
        "Trading above VWAP means today's buyers are in profit and in control. The rule buys when the price closes "
        "back above VWAP after having been below it for a few bars, and shorts the opposite cross.",
        {"confirm_bars": Setting("Bars on the other side first", 3, 1, 12, 1,
                                 "How many 5-minute bars the price must have spent on the other side of VWAP before a "
                                 "cross counts. More bars means fewer, cleaner signals.")}),
    "rsi_reversion": Entry(
        "RSI reversion",
        "Buy short-term oversold dips, short overbought spikes.",
        "RSI measures how one-sided the recent bars have been, from 0 (all down) to 100 (all up). Very low readings "
        "on 5-minute bars often mean sellers are exhausted for now. The rule buys when RSI drops below the level and "
        "shorts when it rises above 100 minus the level.",
        {"rsi_bars": Setting("RSI length (bars)", 6, 2, 20, 1, "How many 5-minute bars RSI looks back over."),
         "level": Setting("Oversold level", 20, 5, 40, 1,
                          "Buy below this RSI reading; short above 100 minus it.")}),
    "first_hour_momentum": Entry(
        "First-hour momentum",
        "If the market moved strongly in the first hour, ride that direction.",
        "Big funds work large orders through the day, so a strong move in the first hour often continues into the "
        "afternoon. At the end of the window, if the price is up at least the set amount from the open the rule buys; "
        "if it's down that much it shorts.",
        {"minutes": Setting("Window after the open (minutes)", 60, 15, 120, 15,
                            "How long after 9:30 the move is measured."),
         "move_pct": Setting("Minimum move (%)", 0.4, 0.1, 2.0, 0.1,
                             "How far the price must have moved from the open by then.")},
        natural_stop="the day's low so far (high, for a short)"),
    "pair_reversion": Entry(
        "Pair reversion",
        "Two markets that move together drift apart today: buy the laggard, short the leader, wait for the gap to close.",
        "Some markets normally move almost in step (gold and silver, a sector ETF and its biggest stock, two index "
        "ETFs). When one runs ahead of the other during the day, it is usually one big order pushing one side, and "
        "the gap tends to close before the bell. Each market is paired with the hedge market: if the market is down "
        "more than the hedge since the open by the set distance, the rule buys it and shorts the same dollars of the "
        "hedge (the mirror image when it is ahead). It profits when the gap closes, whichever way the market moves.",
        {"stretch_pct": Setting("Gap between the two since the open (%)", 0.6, 0.2, 3.0, 0.1,
                                "How far apart the two markets' moves since the open must be before the rule trades.")},
        natural_stop="1% of the market's leg against it",
        natural_target="the gap since the open closed back to zero"),
    "residual_reversion": Entry(
        "Residual reversion",
        "Strip out the part of a stock's move its sector explains; trade the leftover when it stretches too far.",
        "A stock moves partly because its sector moves and partly for its own reasons. The rule works out how much "
        "the market usually moves with the hedge market (its beta, from the last 60 days), and takes the move since "
        "the open that the hedge does not explain (the residual). A big residual is often one large order rather "
        "than news, and tends to snap back within the day. The rule buys a stock that lags what its sector explains "
        "and shorts beta-matched dollars of the hedge (the mirror image when it is ahead). This is the core of how "
        "statistical-arbitrage desks trade.",
        {"stretch_pct": Setting("Leftover move since the open (%)", 0.8, 0.2, 3.0, 0.1,
                                "How large the move the hedge doesn't explain must be before the rule trades.")},
        natural_stop="1% of the market's leg against it",
        natural_target="the leftover move closed back to zero"),
}
PAIR_ENTRIES = ("pair_reversion", "residual_reversion")  # trade each market against `hedge`, two legs at once

DIRECTIONS = {"long": "Buys only (profits when prices rise)", "short": "Shorts only (profits when prices fall)",
              "both": "Buys and shorts, whichever the rule signals"}
TARGETS = {"r": "A multiple of the risk (distance from entry to the stop)", "pct": "A fixed % from the entry",
           "natural": "The rule's own target (falls back to 2x the risk when it has none)"}


def _time(value):
    h, m = (int(x) for x in str(value).split(":"))
    if not (9 <= h <= 16 and 0 <= m < 60):
        raise ValueError("use HH:MM between 09:30 and 16:00")
    return f"{h:02d}:{m:02d}"


class DayStrategy(BaseModel):
    """One day-trading strategy. Also the input schema Claude fills in."""
    name: str = Field(description="short and readable")
    entry: Literal[tuple(ENTRIES)] = Field(description="which entry rule")
    params: dict[str, float] = Field(default_factory=dict, description="settings of the entry rule, by name")
    direction: Literal["long", "short", "both"] = "both"
    stop_pct: float | None = Field(None, ge=0.1, le=5.0,
                                   description="stop this % from the entry; null uses the rule's own stop (1% if none)")
    target: Literal["r", "pct", "natural"] = "r"
    target_value: float = Field(2.0, ge=0.2, le=10.0, description="risk multiple for 'r', % for 'pct'")
    trail_pct: float | None = Field(None, ge=0.1, le=5.0, description="trailing stop this % behind the best price")
    earliest_entry: str = Field("09:45", description="HH:MM New York time; gap rules signal on the first bar, so "
                                                      "they need 09:35 to trade at all")
    latest_entry: str = Field("15:00", description="HH:MM New York time")
    exit_time: str = Field("15:50", description="HH:MM: anything still open is sold at this bar's open")
    max_trades_per_day: int = Field(1, ge=1, le=3, description="per market")
    min_gap_pct: float | None = Field(None, ge=0, le=5, description="only trade days whose open gaps at least this %")
    max_gap_pct: float | None = Field(None, ge=0, le=10, description="skip days whose open gaps more than this %")
    trend_days: int | None = Field(None, ge=5, le=200,
                                   description="only buy above (short below) this many days' average close")
    min_prev_range_pct: float | None = Field(None, ge=0, le=10,
                                             description="only trade after a day whose high-low range was at least this %")
    hedge: str | None = Field(None, description="pair and residual reversion only: the market every traded market is "
                                                "paired against (e.g. XLK for AAPL, MSFT, NVDA; GLD for SLV); null for "
                                                "every other entry")
    markets: list[str] = Field(default_factory=lambda: ["QQQ", "IWM", "DIA"],
                               description=f"up to {MAX_MARKETS} of: {', '.join(ALL_MARKETS)}")
    start: date = Field(date(2023, 1, 1), description="first day tested (2016 or later)")
    end: date | None = Field(None, description="last day tested; null means today")
    cost_pct: float = Field(0.03, ge=0, le=0.5, description="cost per side incl. slippage, in %")

    @field_validator("earliest_entry", "latest_entry", "exit_time")
    @classmethod
    def _check_time(cls, v):
        return _time(v)

    @field_validator("markets")
    @classmethod
    def _check_markets(cls, v):
        v = [s.upper().strip() for s in dict.fromkeys(v) if s.strip()]
        unknown = [s for s in v if s not in ALL_MARKETS]
        if unknown:
            raise ValueError(f"unknown markets {unknown}; choose from {ALL_MARKETS}")
        if not v or len(v) > MAX_MARKETS:
            raise ValueError(f"pick 1 to {MAX_MARKETS} markets")
        return v

    @model_validator(mode="after")
    def _check_hedge(self):
        if self.entry not in PAIR_ENTRIES:
            self.hedge = None  # only the two-legged rules use one
            return self
        h = (self.hedge or "").upper().strip()
        if h not in ALL_MARKETS:
            raise ValueError(f"{self.entry} needs a hedge market, one of {ALL_MARKETS}")
        if h in self.markets:
            raise ValueError(f"the hedge {h} can't also be one of the traded markets")
        self.hedge = h
        return self

    @field_validator("start")
    @classmethod
    def _check_start(cls, v):
        return max(v, DATA_START)

    def settings(self):
        """The entry rule's settings with defaults filled in and values kept in range."""
        out = {}
        for k, s in ENTRIES[self.entry].settings.items():
            v = self.params.get(k, s.default)
            out[k] = min(max(float(v), s.low), s.high)
        return out

    def describe(self):
        e = ENTRIES[self.entry]
        bits = [f"{e.title} ({', '.join(f'{ENTRIES[self.entry].settings[k].label.lower()} {v:g}' for k, v in self.settings().items())})"
                + (f" against {self.hedge}" if self.hedge else ""),
                DIRECTIONS[self.direction].split(" (")[0].lower()]
        bits.append(f"stop {self.stop_pct:g}%" if self.stop_pct else f"stop at {e.natural_stop or '1%'}")
        bits.append({"r": f"target {self.target_value:g}x risk", "pct": f"target {self.target_value:g}%",
                     "natural": f"target at {e.natural_target or '2x risk'}"}[self.target])
        if self.trail_pct:
            bits.append(f"trailing stop {self.trail_pct:g}%")
        bits.append(f"enter {self.earliest_entry}-{self.latest_entry}, out by {self.exit_time}")
        return "; ".join(bits)


# Plain-English meaning of every number on the results, for the info buttons and for Claude
METRICS = {
    "growth": ("Growth per year", "How much $1 grew per year on average, after costs. Compare with buy & hold."),
    "total_return": ("Total return", "Gain or loss over the whole test period."),
    "final_10k": ("$10k becomes", "What $10,000 would have turned into over the test period."),
    "sharpe": ("Sharpe ratio", "Return per unit of risk (yearly average return divided by how much it swings). "
                               "Above 1 is good, above 2 is excellent. It's the fairest way to compare a day trader, "
                               "which is out of the market overnight, with buying and holding."),
    "worst_drop": ("Worst drop", "The biggest fall from a high point to a later low. Tells you the worst losing "
                                 "streak you'd have had to sit through."),
    "trades": ("Trades", "Number of trades in the period, across all markets."),
    "trades_per_year": ("Trades per year", "How often it trades. Fewer than ~20 trades makes every other number "
                                           "unreliable."),
    "win_rate": ("Win rate", "Share of trades that made money after costs. A low win rate can still pay if the "
                             "wins are much bigger than the losses."),
    "avg_trade": ("Average trade", "Average result per trade after costs. It has to clear the costs comfortably to "
                                   "survive real trading."),
    "avg_win": ("Average win", "Average gain on the winning trades."),
    "avg_loss": ("Average loss", "Average loss on the losing trades."),
    "profit_factor": ("Profit factor", "Money made on winners divided by money lost on losers. Above 1 means it "
                                       "made money; 1.3 or more is solid for a day-trading rule."),
}

SCORE_EXPLAIN = (
    "Claude earns carrot points for good practice results and prizes for passing the exam. Each test splits the "
    "period: the first 70% is the practice period Claude can study and tune on, and the last 30% is the exam it "
    "never sees until it submits. A strategy only passes if it still works on the exam. Points can't change the "
    "model itself; they're a scoreboard Claude sees every time, together with the lessons it wrote down, so it "
    "learns from what worked across sessions.")
