"""A strategy in plain English, rule by rule, for the Strategies page: what it trades, when it buys, when it sells,
how much it puts in and where the rest of the money waits."""

NAMES = {
    "SPY": "S&P 500: the 500 biggest US companies", "QQQ": "Nasdaq 100: the 100 biggest Nasdaq companies, mostly tech",
    "IWM": "Russell 2000: 2,000 small US companies", "DIA": "Dow Jones: 30 large US companies",
    "EFA": "Developed markets outside the US (Europe, Japan, Australia)", "EEM": "Emerging markets (China, India, Brazil...)",
    "XLK": "US technology companies", "XLF": "US banks and insurers", "XLE": "US oil and gas companies",
    "XLV": "US healthcare companies", "XLI": "US industrial companies (machinery, airlines, defence)",
    "XLP": "US consumer staples (food, drinks, household goods)", "XLY": "US consumer discretionary (shops, cars, travel)",
    "XLU": "US utilities (electricity, water, gas)", "XLB": "US materials companies (chemicals, mining)",
    "TLT": "Long-term US government bonds (20+ years)", "IEF": "Mid-term US government bonds (7 to 10 years)",
    "SHY": "Short-term US government bonds (1 to 3 years), close to cash", "AGG": "The whole US bond market",
    "LQD": "Bonds of large US companies", "GLD": "Gold", "SLV": "Silver", "DBC": "A basket of commodities (oil, metals, crops)",
    "USO": "Crude oil", "VNQ": "US property (real estate companies)",
    "AAPL": "Apple", "MSFT": "Microsoft", "NVDA": "Nvidia", "AMZN": "Amazon", "META": "Meta (Facebook)",
    "GOOGL": "Alphabet (Google)", "TSLA": "Tesla", "JPM": "JPMorgan Chase", "AMD": "AMD", "NFLX": "Netflix", "XOM": "ExxonMobil",
}
EVERY = {"D": "every day", "W": "once a week", "M": "once a month"}


def _months(days):
    days = float(days)
    return f"about {days / 21:.0f} months" if days >= 42 else f"about {days / 5:.0f} weeks" if days >= 10 else f"{days:g} days"


def _p(s, k, default):
    return float((s.get("params") or {}).get(k, default))


def _signal(s, short):
    """(buy, sell) sentences for one signal."""
    t = s["type"]
    if t == "trend":
        n = _p(s, "days", 200)
        buy = f"Buys a market when its price is above its average price of the last {n:g} trading days ({_months(n)})."
        sell = "Sells it when the price falls below that average."
        if short:
            sell += " Below the average it bets on the price falling instead."
    elif t == "absolute_momentum":
        n = _p(s, "lookback", 252)
        buy = f"Buys a market when it's higher than it was {n:g} trading days ago ({_months(n)})."
        sell = "Sells it when it's lower than it was back then." + (" It then bets on a further fall." if short else "")
    elif t == "momentum":
        n, skip, top = _p(s, "lookback", 252), _p(s, "skip", 21), int(_p(s, "top_n", 3))
        skipped = f", leaving out the most recent {skip:g} days because short-term moves tend to reverse" if skip else ""
        buy = (f"Ranks its markets by how much each rose over the last {n:g} trading days ({_months(n)}){skipped}, "
               f"and buys the top {top}.")
        sell = f"Sells a market once it drops out of the top {top}."
        if short:
            sell += f" It also bets against the bottom {top}."
    elif t == "mean_reversion":
        rsi, entry, trend, out = _p(s, "rsi_days", 2), _p(s, "entry", 10), _p(s, "trend_days", 200), _p(s, "exit_days", 5)
        buy = (f"Buys after a sharp short-term drop (its {rsi:g}-day RSI, a 0 to 100 gauge of recent moves, falls under "
               f"{entry:g}), but only while the price is above its {trend:g}-day average, so it buys dips in an uptrend.")
        sell = f"Sells once the price closes back above its {out:g}-day average, usually within days."
        if short:
            sell += " It does the mirror image (bets on a fall after a sharp rise) in a downtrend."
    elif t == "breakout":
        n, out = _p(s, "entry_days", 55), _p(s, "exit_days", 20)
        buy = f"Buys a market when it closes above its highest close of the previous {n:g} trading days ({_months(n)}): a breakout to a new high."
        sell = f"Sells it when it closes below its lowest close of the previous {out:g} trading days ({_months(out)})."
        if short:
            sell += " It also bets on a fall after a break to a new low."
    else:
        buy, sell = f"Uses the {t.replace('_', ' ')} signal.", ""
    return buy, sell


def swing(recipe):
    short = bool(recipe.get("allow_short"))
    signals = recipe.get("signals") or []
    parts = [_signal(s, short) for s in signals]
    buy, sell = " ".join(b for b, _ in parts), " ".join(x for _, x in parts if x)
    if len(signals) > 1:
        buy = f"Combines {len(signals)} rules and holds a market when they add up to a buy. " + buy
    if recipe.get("regime_filter"):
        buy += (f" Whatever the rules say, it holds no stock funds while SPY is below its "
                f"{recipe.get('regime_days') or 200}-day average (bonds are still allowed).")
    size = ("Puts more money into calmer markets and less into jumpy ones, so each carries about the same risk."
            if recipe.get("sizing") == "inverse_vol" else "Splits the money equally between the markets it holds.")
    lev = float(recipe.get("max_leverage") or 1.0)
    tv = recipe.get("target_vol")
    warning = None
    if tv:
        size += f" Then it grows or shrinks the whole portfolio so it swings about {tv:.0%} a year"
        size += f", borrowing up to {lev:g}x the account." if lev > 1 else ", never borrowing."
        if tv < 0.05:
            warning = (f"At {tv:.0%} a year most of the money sits in near-cash, so expect returns close to the "
                       "interest rate, not the stock market's.")
    elif lev > 1:
        size += f" It may borrow up to {lev:g}x the account."
    return {"markets": [{"ticker": t, "name": NAMES.get(t, t)} for t in recipe.get("universe", [])],
            "buy": buy, "sell": sell, "size": size,
            "cash": "Money it isn't using sits in SHY (short-term US government bonds), which earns interest like cash.",
            "when": f"Looks at the closing prices {EVERY.get(recipe.get('rebalance'), 'every day')} and trades the next day.",
            "direction": "Can bet on falls (shorting) as well as rises." if short else "Only buys; never bets on falls.",
            "warning": warning}


def day(recipe):
    from ..daytrade.spec import DIRECTIONS, ENTRIES
    from .intraday import strategy

    s = strategy(recipe)
    e = ENTRIES[s.entry]
    stop = f"a stop {s.stop_pct:g}% against it" if s.stop_pct else f"its stop at {e.natural_stop or '1% against it'}"
    target = {"r": f"a profit {s.target_value:g}x what it risked", "pct": f"a {s.target_value:g}% profit",
              "natural": f"{e.natural_target or 'a profit twice what it risked'}"}[s.target]
    sell = f"Sells at {stop}, or at {target}"
    sell += f", with a stop that follows the price up by {s.trail_pct:g}%" if s.trail_pct else ""
    sell += f", and closes anything still open at {s.exit_time} New York time, so nothing is held overnight."
    buy = f"{e.title}: {e.explain}"
    if s.hedge:
        buy += (f" Here every market is paired against {s.hedge} ({NAMES.get(s.hedge, s.hedge)}): each trade buys one "
                "and shorts the other at the same time.")
        sell = sell.replace("Sells at", "Closes both legs at", 1)
    return {"markets": [{"ticker": t, "name": NAMES.get(t, t)} for t in s.markets],
            "buy": buy, "sell": sell,
            "size": "Each trade risks the same small slice of the account between entry and stop.",
            "cash": "Out of the market every night; the money waits as cash.",
            "when": f"Watches 5-minute prices and only opens trades between {s.earliest_entry} and {s.latest_entry} New York time.",
            "direction": DIRECTIONS[s.direction] + ".", "warning": None}


def explain(recipe):
    return day(recipe) if (recipe or {}).get("engine") == "day" else swing(recipe or {})
