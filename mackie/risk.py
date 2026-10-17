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
            return "TRADING_ENABLED is false"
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
