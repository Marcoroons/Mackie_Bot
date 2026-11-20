"""Risk limits. Every buy goes through RiskManager.approve_buy; nothing else can place a new position.

Sells (closing positions) are always allowed, so the bots can still get out when trading is halted.
"""
import math


class RiskManager:
    def __init__(self, settings, account, peak_equity=None):
        self.s = settings
        self.account = account
        self.peak = max(peak_equity or 0, account["equity"])
        self.halt_reason = self._halt_reason()

    def _halt_reason(self):
        equity, last = self.account["equity"], self.account["last_equity"]
        if not self.s.trading_enabled:
            return "trading is turned off"
        if last and (equity - last) / last <= -self.s.daily_loss_limit:
            return f"daily loss limit hit ({(equity - last) / last:.1%} today)"
        if self.peak and (equity - self.peak) / self.peak <= -self.s.max_drawdown:
            return f"max drawdown hit ({(equity - self.peak) / self.peak:.1%} from peak)"
        return None

    @property
    def halted(self):
        return self.halt_reason is not None

    def bot_budget(self, allocation):
        return self.account["equity"] * allocation

    def size_by_risk(self, allocation, entry, stop):
        """Whole shares so that hitting the stop loses at most RISK_PER_TRADE of the bot's budget."""
        if stop >= entry or entry <= 0:
            return 0
        budget = self.bot_budget(allocation)
        by_risk = (budget * self.s.risk_per_trade) / (entry - stop)
        by_size = (self.account["equity"] * self.s.max_position_pct) / entry
        by_budget = budget / entry
        return max(0, math.floor(min(by_risk, by_size, by_budget)))

    def approve_buy(self, symbol, value, last_price, quote_price=None, max_pct=None):
        """Returns (ok, reason). value = dollars to buy. max_pct overrides the size cap (used for broad index ETFs)."""
        max_pct = max_pct or self.s.max_position_pct
        if self.halted:
            return False, f"halted: {self.halt_reason}"
        if value <= 0 or last_price <= 0:
            return False, "nothing to buy"
        if value > self.account["equity"] * max_pct * 1.001:
            return False, f"over max position size ({max_pct:.0%} of equity)"
        if value > self.account["buying_power"]:
            return False, "not enough buying power"
        if quote_price and abs(quote_price - last_price) / last_price > 0.02:
            return False, "price moved more than 2% from the signal price"
        return True, "ok"


class AgentGuard:
    """The safety net around Claude's trades. Claude picks what to trade, how much and where the stop goes; this
    code decides whether that is allowed, and Claude can't change it. Closing a position is always allowed."""

    MIN_PRICE = 5.0
    STOP_RANGE = (0.005, 0.10)

    def __init__(self, settings, account, positions, peak_equity=None, trades_today=0, off_limits=(), max_exposure=None,
                 share=1.0):
        self.s = settings
        self.max_exposure = settings.max_exposure if max_exposure is None else max_exposure  # lower while stressed
        self.account = account
        self.positions = positions  # the desk's own positions (the strategy sleeve's shares taken out)
        self.trades_today = trades_today
        self.off_limits = set(off_limits)  # symbols Claude may not trade: those the strategy sleeve holds
        self.share = share  # the desk's share of the account; approved strategies trade the rest (mackie/executor.py)
        self.risk = RiskManager(settings, account, peak_equity)

    @property
    def budget(self):
        return self.account["equity"] * self.share * self.s.claude_share

    @property
    def max_invested(self):
        return self.account["equity"] * self.share * self.max_exposure

    @property
    def invested(self):
        return sum(abs(p["market_value"]) for p in self.positions.values())

    def limits(self):
        """What Claude is told about the net, so it can plan inside it."""
        eq = self.account["equity"]
        return {
            "your_budget": round(self.budget, 2),
            "max_in_one_position": round(eq * self.s.max_position_pct, 2),
            "max_loss_per_trade_at_stop": round(self.budget * self.s.risk_per_trade, 2),
            "max_total_invested": round(self.max_invested, 2),
            **({"share_of_account_for_you": f"{self.share:.0%} (approved strategies trade the rest; symbols they "
                                            f"hold are off limits: {', '.join(sorted(self.off_limits)) or 'none'})"}
               if self.share < 1 or self.off_limits else {}),
            **({"total_invested_cut_for_market_stress": f"{self.max_exposure / self.s.max_exposure:.0%} of the usual cap"}
               if self.max_exposure < self.s.max_exposure else {}),
            "invested_now": round(self.invested, 2),
            "trades_left_today": max(0, self.s.max_trades_per_day - self.trades_today),
            "stop_pct_allowed": [self.STOP_RANGE[0] * 100, self.STOP_RANGE[1] * 100],
            "new_trades_halted": self.risk.halt_reason,
            "daily_loss_stop_pct": self.s.daily_loss_limit * 100,
            "drawdown_stop_pct": self.s.max_drawdown * 100,
        }

    def approve(self, symbol, direction, dollars, price, stop_pct, asset=None):
        """Returns (ok, reason, qty). direction is long or short; stop_pct a fraction (0.02 = 2%)."""
        if self.risk.halted:
            return False, f"halted: {self.risk.halt_reason}", 0
        if self.s.claude_share <= 0:
            return False, "Claude isn't the trader right now (Settings > Who trades)", 0
        if self.trades_today >= self.s.max_trades_per_day:
            return False, f"already made {self.trades_today} trades today (limit {self.s.max_trades_per_day})", 0
        if symbol in self.off_limits:
            return False, f"{symbol} is off limits (the approved strategies hold it)", 0
        if symbol in self.positions:
            return False, f"already holding {symbol}; close it first to change it", 0
        if direction not in ("long", "short"):
            return False, "direction must be long or short", 0
        if not price or price < self.MIN_PRICE:
            return False, f"price under ${self.MIN_PRICE:g} (no penny stocks)", 0
        if not self.STOP_RANGE[0] <= stop_pct <= self.STOP_RANGE[1]:
            return False, f"stop must be {self.STOP_RANGE[0]:.1%} to {self.STOP_RANGE[1]:.0%} from entry", 0
        if asset is not None:
            if not asset.get("tradable"):
                return False, f"{symbol} isn't tradable on Alpaca", 0
            if direction == "short" and not (asset.get("shortable") and asset.get("easy_to_borrow")):
                return False, f"{symbol} can't be shorted right now", 0
        eq = self.account["equity"]
        caps = {"the one-position cap": eq * self.s.max_position_pct,
                "the loss-per-trade cap": self.budget * self.s.risk_per_trade / stop_pct,
                "your budget": self.budget - self.invested,
                "the total-invested cap": self.max_invested - self.invested,
                "buying power": self.account["buying_power"]}
        allowed = min(caps.values())
        qty = math.floor(min(dollars, allowed) / price)
        if qty < 1:
            return False, f"no room: {min(caps, key=caps.get)} leaves ${max(allowed, 0):,.0f}", 0
        trimmed = "" if dollars <= allowed else f" (trimmed from ${dollars:,.0f} by {min(caps, key=caps.get)})"
        return True, f"ok: {qty} shares, about ${qty * price:,.0f}{trimmed}", qty
