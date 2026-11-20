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
TRADER_MODES = {"claude": "Claude trades the whole account", "share": "Claude 60%, code bots 40%",
                "code": "Only the code bots trade"}
CLAUDE_SHARE = {"claude": 1.0, "share": 0.6, "code": 0.0}
APPROVAL_MODES = {"ask": "Claude asks you before each new trade", "auto": "Claude trades on its own"}
EDITABLE = {
    "trading_enabled": ("Bots are trading", None, None),
    "trader_mode": ("Who trades", None, None),
    "approval_mode": ("Claude's trades", None, None),
    "agent_daily_spend": ("Claude spend per day ($)", 0.5, 50),
    "max_exposure": ("Most invested at once", 0.25, 2.0),
    "stress_exposure": ("Share of that allowed while the market is stressed", 0.25, 1.0),
    "max_trades_per_day": ("Claude trades per day", 1, 40),
    "crypto_enabled": ("Crypto desk", None, None),
    "crypto_daily_spend": ("Crypto desk spend per day ($)", 0.5, 20),
    "crypto_max_trades": ("Crypto trades per day", 1, 20),
    "research_per_day": ("Strategies tested per day", 10, 500),
    "graduate_months_day": ("Months on paper: day strategies", 1, 12),
    "graduate_months_swing": ("Months on paper: swing strategies", 1, 24),
    "graduate_trades_day": ("Trades on paper: day strategies", 10, 500),
    "graduate_trades_swing": ("Trades on paper: swing strategies", 5, 200),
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
    max_drawdown: float = field(default_factory=lambda: _float("MAX_DRAWDOWN", 0.07))

    # Claude as the trader (mackie/agent): who trades, how often it checks, and the safety net it can't change
    trader_mode: str = field(default_factory=lambda: _env("TRADER_MODE", "claude"))
    approval_mode: str = field(default_factory=lambda: _env("APPROVAL_MODE", "auto"))  # ask = you approve each trade
    proposal_minutes: int = field(default_factory=lambda: int(_env("PROPOSAL_MINUTES", 30)))
    agent_every_minutes: int = field(default_factory=lambda: int(_env("AGENT_EVERY_MINUTES", 20)))
    agent_daily_spend: float = field(default_factory=lambda: _float("AGENT_DAILY_SPEND", 5.0))
    max_exposure: float = field(default_factory=lambda: _float("MAX_EXPOSURE", 1.0))  # total positions / equity
    stress_exposure: float = field(default_factory=lambda: _float("STRESS_EXPOSURE", 1.0))  # share of max_exposure when stressed (1.0 = no cut) (mackie/market.py)
    max_trades_per_day: int = field(default_factory=lambda: int(_env("MAX_TRADES_PER_DAY", 10)))
    trader_model: str = field(default_factory=lambda: _env("TRADER_MODEL", "claude-sonnet-5-5"))  # desks + chat

    # Crypto desk (mackie/agent/crypto_desk.py), checked around the clock. With ALPACA_CRYPTO_* keys it trades that
    # Alpaca account; without them, Mackie's own simulated paper account priced from Alpaca (mackie/crypto.py)
    crypto_key: str = field(default_factory=lambda: _env("ALPACA_CRYPTO_API_KEY"))
    crypto_secret: str = field(default_factory=lambda: _env("ALPACA_CRYPTO_SECRET_KEY"))
    crypto_enabled: bool = field(default_factory=lambda: _env("CRYPTO_DESK", "true").lower() != "false")
    crypto_every_minutes: int = field(default_factory=lambda: int(_env("CRYPTO_EVERY_MINUTES", 60)))
    crypto_daily_spend: float = field(default_factory=lambda: _float("CRYPTO_DAILY_SPEND", 2.0))
    crypto_max_trades: int = field(default_factory=lambda: int(_env("CRYPTO_MAX_TRADES", 6)))
    crypto_symbols: tuple = ("BTC/USD", "ETH/USD", "SOL/USD", "LTC/USD", "BCH/USD", "LINK/USD", "AVAX/USD",
                             "DOGE/USD", "DOT/USD", "UNI/USD", "AAVE/USD", "XRP/USD")

    # Research factory (mackie/research/factory.py): strategies Claude designs per day, tested by the code
    research_model: str = field(default_factory=lambda: _env("RESEARCH_MODEL", "claude-sonnet-5-5"))
    research_per_day: int = field(default_factory=lambda: int(_env("RESEARCH_PER_DAY", 300)))

    # Paper desk (mackie/paper.py): how long a strategy runs on paper before marco decides on it
    graduate_months_day: int = field(default_factory=lambda: int(_env("GRADUATE_MONTHS_DAY", 3)))
    graduate_months_swing: int = field(default_factory=lambda: int(_env("GRADUATE_MONTHS_SWING", 6)))
    graduate_trades_day: int = field(default_factory=lambda: int(_env("GRADUATE_TRADES_DAY", 100)))
    graduate_trades_swing: int = field(default_factory=lambda: int(_env("GRADUATE_TRADES_SWING", 30)))

    @property
    def crypto_on(self):
        has_account = (self.crypto_key and self.crypto_secret) or (self.alpaca_key and self.alpaca_secret)
        return bool(self.crypto_enabled and has_account and self.anthropic_key)

    @property
    def crypto_simulated(self):
        return not (self.crypto_key and self.crypto_secret)

    @property
    def claude_share(self):
        return CLAUDE_SHARE.get(self.trader_mode, 0.0) if self.anthropic_key else 0.0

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
