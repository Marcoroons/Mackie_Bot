"""Settings for the bots, read from environment variables (GitHub Actions secrets or a local .env file)."""
import os
from dataclasses import dataclass, field

try:  # a local .env file is optional
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass


def _env(name, default=None):
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def _float(name, default):
    return float(_env(name, default))


# Settings the website may change, with the range it accepts: (label, low, high)
EDITABLE = {
    "trading_enabled": ("Bots are trading", None, None),
    "risk_per_trade": ("Risk per trade", 0.0025, 0.03),
    "max_position_pct": ("Most in one position", 0.05, 0.5),
    "daily_loss_limit": ("Daily loss limit", 0.005, 0.05),
    "max_drawdown": ("Biggest allowed drop", 0.05, 0.3),
}


@dataclass
class Settings:
    # Keys
    alpaca_key: str = field(default_factory=lambda: _env("ALPACA_API_KEY"))
    alpaca_secret: str = field(default_factory=lambda: _env("ALPACA_SECRET_KEY"))
    alpaca_paper: bool = field(default_factory=lambda: _env("ALPACA_PAPER", "true").lower() != "false")
    live_trading_confirmed: bool = field(default_factory=lambda: _env("LIVE_TRADING_CONFIRMED") == "yes")
    supabase_url: str = field(default_factory=lambda: _env("SUPABASE_URL"))
    supabase_key: str = field(default_factory=lambda: _env("SUPABASE_SERVICE_KEY"))
    anthropic_key: str = field(default_factory=lambda: _env("ANTHROPIC_API_KEY"))
    claude_model: str = field(default_factory=lambda: _env("CLAUDE_MODEL", "claude-opus-5-5"))

    # Kill switch: set TRADING_ENABLED=false to stop all new orders without touching code
    trading_enabled: bool = field(default_factory=lambda: _env("TRADING_ENABLED", "true").lower() != "false")

    # Share of account equity each bot may use (they should add up to 1.0 or less)
    alloc_intraday: float = field(default_factory=lambda: _float("ALLOC_INTRADAY", 0.30))
    alloc_weekly: float = field(default_factory=lambda: _float("ALLOC_WEEKLY", 0.40))
    alloc_news: float = field(default_factory=lambda: _float("ALLOC_NEWS", 0.30))

    # Risk limits (see the roadmap doc)
    risk_per_trade: float = field(default_factory=lambda: _float("RISK_PER_TRADE", 0.01))
    max_position_pct: float = field(default_factory=lambda: _float("MAX_POSITION_PCT", 0.20))
    daily_loss_limit: float = field(default_factory=lambda: _float("DAILY_LOSS_LIMIT", 0.02))
    max_drawdown: float = field(default_factory=lambda: _float("MAX_DRAWDOWN", 0.15))

    # Universes. Each bot trades its own symbols so they never fight over a position.
    intraday_symbols: tuple = ("QQQ", "IWM", "DIA")
    weekly_risky: tuple = ("SPY", "EFA")
    weekly_safe: str = "AGG"
    weekly_cash: str = "SHY"
    news_symbols: tuple = ("AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "TSLA", "JPM", "AMD", "NFLX")

    # News bot thresholds
    news_min_sentiment: float = field(default_factory=lambda: _float("NEWS_MIN_SENTIMENT", 0.6))
    news_min_confidence: float = field(default_factory=lambda: _float("NEWS_MIN_CONFIDENCE", 0.7))
    news_max_positions: int = 4
    news_hold_days: int = 3
    news_stop_pct: float = 0.03
    news_target_pct: float = 0.06

    @property
    def weekly_symbols(self):
        return (*self.weekly_risky, self.weekly_safe, self.weekly_cash)

    def bot_for_symbol(self, symbol):
        if symbol in self.intraday_symbols:
            return "intraday"
        if symbol in self.weekly_symbols:
            return "weekly"
        if symbol in self.news_symbols:
            return "news"
        return "other"

    def with_overrides(self, store):
        """These settings with any changes made on the website's Settings page (saved in bot_state "settings")."""
        from dataclasses import replace

        try:
            saved = store.get_state("settings") or {}
        except Exception:  # storage down: keep the environment's settings
            return self
        changes = {k: type(getattr(self, k))(saved[k]) for k in EDITABLE if saved.get(k) is not None}
        return replace(self, **changes) if changes else self

    def check(self):
        if not (self.alpaca_key and self.alpaca_secret):
            raise SystemExit("Set ALPACA_API_KEY and ALPACA_SECRET_KEY.")
        if not self.alpaca_paper and not self.live_trading_confirmed:
            raise SystemExit("ALPACA_PAPER is false. Live trading also needs LIVE_TRADING_CONFIRMED=yes.")
