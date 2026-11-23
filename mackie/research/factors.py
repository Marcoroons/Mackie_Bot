"""The factor check: how much of a strategy's return is skill, and how much is a well-known bet in disguise.

Kenneth French's data library publishes, for every trading day since 1926, what four simple bets on US stocks
earned (the Fama-French factors, plus momentum):

- market:   all US stocks minus Treasury bills
- small:    small companies minus big ones (SMB)
- value:    cheap companies minus expensive ones (HML)
- momentum: last year's winners minus last year's losers

A strategy whose whole return is explained by these could be bought as a cheap ETF, and it will lose when that
factor loses (value lost 2.6% a year from 2010 to 2019). "Beat SPY" catches a plain bet on the market, but not a
hidden lean on small or cheap companies. So every strategy that passes the research rules before the locked test
gets its daily returns (first trade to the end of validation, never the locked years) compared with the four
factors by ordinary least squares:

    return above cash = alpha + lean_market * market + lean_small * small + lean_value * value + lean_momentum * momentum

`alpha` is what is left once the factors are taken out; `r2` is how much of the day-to-day movement they explain.
It is SHOWN, not a rule (t["checks"]["factors"]): a low alpha is a reason to be careful with a strategy, not proof
it is bad, and two years of day-trade returns measure alpha loosely.

The allocator uses the same leans (implied_overlap): two approved strategies that both lean on small companies
are one bet, even in a year when their returns happened not to move together.

The files are downloaded at most once a day (refresh) and kept in memory. French publishes with a delay of a
month or two, which is fine: only tested history is compared. If the download fails, research carries on without
the check and bot_state "factors" says why (shown by Telegram /status).
"""
import io
import re
import urllib.request
import zipfile
from datetime import timedelta

import numpy as np
import pandas as pd

from ..store import now

BASE = "https://mba.tuck.dartmouth.edu/pages/faculty/ken.french/ftp/"
FILES = ("F-F_Research_Data_Factors_daily_CSV.zip", "F-F_Momentum_Factor_daily_CSV.zip")
COLUMNS = {"Mkt-RF": "market", "SMB": "small", "HML": "value", "Mom": "momentum", "RF": "rf"}
FACTORS = ("market", "small", "value", "momentum")
STATE = "factors"
MAX_AGE = timedelta(hours=24)
RETRY = timedelta(hours=1)  # after a failed download, wait this long before asking French's server again
MIN_DAYS = 250      # fewer shared days than this and the fit says nothing
T_REAL = 2.0        # alpha this many standard errors above zero counts as its own return
R2_FACTOR = 0.5     # the factors explaining this much of the movement, with no clear alpha, is a factor bet
COVARIANCE_DAYS = 2520  # ten years of factor history for the allocator's overlap: steadier than one year of returns

_cache = {"data": None, "loaded": None, "tried": None}


def parse(text):
    """One of French's daily CSV files as a frame of decimal returns indexed by date. The files have a few lines of
    notes, a header row starting with a comma, rows like `19260701,    0.10,   -0.24`, in percent, and a copyright
    line at the end. Missing values are -99.99 or -999."""
    names, rows = None, []
    for line in text.splitlines():
        cells = [c.strip() for c in line.split(",")]
        if re.fullmatch(r"\d{8}", cells[0]) and len(cells) > 1:
            rows.append(cells)
        elif not rows and cells[0] == "" and len(cells) > 1 and any(cells[1:]):
            names = cells[1:]
    if not rows or not names:
        raise ValueError("no daily rows found in the factor file")
    frame = pd.DataFrame([r[1:len(names) + 1] for r in rows], columns=names,
                         index=pd.to_datetime([r[0] for r in rows], format="%Y%m%d")).astype(float)
    frame = frame.where(frame > -99).rename(columns=COLUMNS) / 100.0
    return frame[[c for c in frame.columns if c in COLUMNS.values()]]


def _fetch(name):
    request = urllib.request.Request(BASE + name, headers={"User-Agent": "Mozilla/5.0 (research data download)"})
    with urllib.request.urlopen(request, timeout=60) as response:
        archive = zipfile.ZipFile(io.BytesIO(response.read()))
    return archive.read(archive.namelist()[0]).decode("latin-1")


def download(fetch=None):
    """The four factors and the Treasury bill rate, on the days all of them have."""
    fetch = fetch or _fetch
    frame = pd.concat([parse(fetch(name)) for name in FILES], axis=1).dropna()
    missing = [c for c in FACTORS + ("rf",) if c not in frame.columns]
    if missing or len(frame) < MIN_DAYS:
        raise ValueError(f"factor files are missing {', '.join(missing) or 'rows'}")
    return frame.sort_index()


def refresh(store=None, fetch=None, at=None):
    """Loads the factors if they are older than MAX_AGE. Never raises: on failure the last good copy stays and
    bot_state "factors" keeps the error. Returns the data, or None if it has never loaded."""
    at = at or now()
    if _cache["data"] is not None and _cache["loaded"] and at - _cache["loaded"] < MAX_AGE:
        return _cache["data"]
    if _cache["tried"] and at - _cache["tried"] < RETRY:
        return _cache["data"]
    _cache["tried"] = at
    try:
        data = download(fetch)
        _cache["data"], _cache["loaded"] = data, at
        note = {"loaded": at.isoformat(), "days": int(len(_cache["data"])),
                "last_day": _cache["data"].index[-1].date().isoformat(), "error": None}
    except Exception as e:
        note = {**((store.get_state(STATE) or {}) if store else {}), "error": f"{type(e).__name__}: {e}"[:200],
                "failed": at.isoformat()}
        print(f"factor data failed: {note['error']}")
    if store is not None:
        try:
            store.set_state(STATE, note)
        except Exception:
            pass
    return _cache["data"]


def current():
    """The factors already in memory (None until refresh has worked once). Never downloads."""
    return _cache["data"]


def use(data):
    """Puts a frame in memory as the current factors (tests, and anything that loads them another way)."""
    _cache.update(data=data, loaded=now() if data is not None else None, tried=None)


def fit(returns, data=None, above_cash=True):
    """Daily returns against the four factors. `above_cash` takes the Treasury bill rate off first (a swing strategy
    earns interest on idle money; a day trade is measured as it is). None without MIN_DAYS shared days."""
    data = current() if data is None else data
    if data is None or returns is None or len(returns) == 0:
        return None
    r = pd.Series(returns, dtype=float).dropna()
    r.index = pd.DatetimeIndex(r.index).tz_localize(None).normalize()
    both = pd.concat([r.rename("r"), data], axis=1, join="inner").dropna()
    if len(both) < MIN_DAYS:
        return None
    y = (both["r"] - both["rf"] if above_cash else both["r"]).to_numpy()
    x = np.column_stack([np.ones(len(both))] + [both[f].to_numpy() for f in FACTORS])
    beta, *_ = np.linalg.lstsq(x, y, rcond=None)
    resid = y - x @ beta
    total = float(((y - y.mean()) ** 2).sum())
    dof = max(len(y) - x.shape[1], 1)
    try:
        se = float(np.sqrt(resid @ resid / dof * np.linalg.inv(x.T @ x)[0, 0]))
    except np.linalg.LinAlgError:
        se = 0.0
    alpha, alpha_t = float(beta[0] * 252), float(beta[0] / se) if se > 0 else 0.0
    r2 = float(1 - (resid @ resid) / total) if total > 0 else 0.0
    leans = {f: round(float(b), 3) for f, b in zip(FACTORS, beta[1:])}
    from_factors = float(sum(beta[i + 1] * both[f].mean() for i, f in enumerate(FACTORS)) * 252)
    if alpha > 0 and alpha_t >= T_REAL:
        verdict = "own"       # return the factors don't explain, and enough of it to tell from noise
    elif r2 >= R2_FACTOR:
        verdict = "factor"    # moves with the factors, and what's left can't be told from zero
    else:
        verdict = "unclear"
    return {"alpha": round(alpha, 4), "alpha_t": round(alpha_t, 2), "r2": round(r2, 3), "leans": leans,
            "from_factors": round(from_factors, 4), "total": round(float(y.mean() * 252), 4), "days": int(len(both)),
            "volatility": float(np.std(y, ddof=1)), "verdict": verdict,
            "from": both.index[0].date().isoformat(), "to": both.index[-1].date().isoformat()}


def check(t, data, lab):
    """The factor fit for one trial over the days it traded up to the end of validation. None if the factors
    haven't loaded or there is too little history."""
    from . import intraday
    from .downturns import _series

    if current() is None:
        return None
    net, _, _, first = _series(t, data, lab)
    if first is None:
        return None
    out = fit(net.loc[first:lab.VALIDATION[1]], above_cash=lab is not intraday)
    if out:
        out.pop("volatility", None)
    return out


def words(f):
    """One plain sentence for a strategy's page."""
    big = max(f["leans"], key=lambda k: abs(f["leans"][k]))
    lean = {"market": "the stock market as a whole", "small": "small companies over big ones",
            "value": "cheap companies over expensive ones", "momentum": "last year's winners over its losers"}[big]
    side = "" if f["leans"][big] >= 0 else " (the opposite way)"
    start = {"own": "Has return the well-known factors don't explain",
             "factor": "Mostly a well-known factor bet",
             "unclear": "Too close to call"}[f["verdict"]]
    return (f"{start}: {f['alpha']:+.1%} a year is left after taking out the market, size, value and momentum factors, "
            f"which explain {f['r2']:.0%} of its day-to-day moves. Its biggest lean is on {lean}{side} "
            f"({f['leans'][big]:+.2f}).")


def implied_overlap(series, data=None):
    """{(a, b): correlation} that two strategies' factor leans alone would give them, for every pair in
    `series` ({id: daily returns}). Leans come from each strategy's own returns; how the factors move together
    comes from the last COVARIANCE_DAYS of factor history. Pairs without a fit are left out."""
    data = current() if data is None else data
    if data is None:
        return {}
    fits = {k: fit(v, data) for k, v in series.items()}
    fits = {k: f for k, f in fits.items() if f and f["volatility"] > 0}
    cov = data[list(FACTORS)].tail(COVARIANCE_DAYS).cov().to_numpy()
    out = {}
    for a in fits:
        for b in fits:
            if a < b:
                ba = np.array([fits[a]["leans"][f] for f in FACTORS])
                bb = np.array([fits[b]["leans"][f] for f in FACTORS])
                c = float(ba @ cov @ bb / (fits[a]["volatility"] * fits[b]["volatility"]))
                out[(a, b)] = out[(b, a)] = max(-1.0, min(1.0, c))
    return out
