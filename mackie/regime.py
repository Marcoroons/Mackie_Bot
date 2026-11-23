"""The market reader: which of three states the US stock market is in tonight.

A hidden Markov model assumes the market is always in one of a few states that can't be seen directly, only through
what prices do. Here there are three, read from one number a day: SPY's return. The model learns what each state
looks like (how big its daily moves are, and its average return) and how likely each is to last another day or
switch. The states are then named by the size of their moves, smallest first: "calm", "choppy", "rough". Each night
it gives a probability for each, saved in bot_state "market_reader" and shown under the market gauge.

Why the return alone, and not also SPY's 20-day swings as first planned: a 20-day measure shares 19 of its 20 days
with yesterday's, and the model assumes each day's numbers are fresh. Tried on made-up markets whose true state was
known, the two-number version cut the calm state into pieces and named the right state on 38% to 69% of later days;
the return alone named it on 81% to 90%. The 20-day swings are still used, only to give the fit its starting guess.

It changes no limits. Two parts of Claude read it (marco's choice, 2026-11-24): the gate (mackie/agent/gate.py), which
each night says go or hold for every coded strategy, and the desks, which see it as context. Its log is still the
honest record that "does it tell good days from bad better than the gauge?" will be answered from.

Honest means two things, and both are kept by construction:
1. The model used for a day was fitted only on days before that day's month began. It is fitted again on the first
   night of each month (`params`), on the TRAIN_YEARS before it.
2. A day's probabilities use prices up to that day only (`filtered`, the forward pass). The better-looking kind,
   which goes back over the whole history after the fact, appears to call every crash because it has seen what came
   next. It is never computed here.

What it can't do: say when the state will change. Its use is that states last (tomorrow is usually the same state
as today), so knowing today's is worth something.

No library is needed: the model is small enough to fit in plain numpy (`fit`).
"""
import numpy as np
import pandas as pd

from .store import now

STATE = "market_reader"
NAMES = ("calm", "choppy", "rough")  # the states, by the size of their swings
SWING_DAYS = 20
TRAIN_YEARS = 15      # each monthly fit uses this much history before the month
MIN_DAYS = 252 * 5    # fewer days of history than this and nothing is fitted
BACKFILL_MONTHS = 12  # on the first night, the log is filled in for this many months back (each with its own fit)
LOG_DAYS = 756        # days of log kept (three years)
MAX_STEPS = 300       # of the fit, at most
TOLERANCE = 1e-7      # the fit stops when a step improves the fit by less than this per day
MIN_VAR = 1e-3        # a state's moves are never treated as smaller than this (in scaled units): keeps the fit stable
TEXT = {"calm": "Calm: small daily moves", "choppy": "Choppy: moves bigger than usual", "rough": "Rough: large daily moves"}
RECENT = 60           # days of the log the website's strip shows


def features(spy):
    """Two columns a day from SPY's closes (oldest first): its log return, which the model reads, and its swings
    over the last SWING_DAYS days, which only give the fit its starting guess."""
    spy = pd.Series(spy, dtype=float).dropna()
    r = np.log(spy).diff()
    return pd.DataFrame({"return": r, "swings": r.rolling(SWING_DAYS).std()}).dropna()


def _likelihood(x, mean, var):
    """How likely each day's return is under each state: (days, states)."""
    z = (x[:, None] - mean[None]) ** 2 / var[None]
    return np.exp(-0.5 * (z + np.log(2 * np.pi * var[None]))).clip(min=1e-300)


def _forward(like, start, trans):
    """Each day's state probabilities given prices up to that day, and each day's scale (for the fit)."""
    days, states = like.shape
    out, scale = np.empty((days, states)), np.empty(days)
    a = start * like[0]
    for t in range(days):
        if t:
            a = (out[t - 1] @ trans) * like[t]
        scale[t] = a.sum() or 1e-300
        out[t] = a / scale[t]
    return out, scale


def fit(x, guess):
    """A three-state model fitted to the scaled returns `x`: {"start", "trans", "mean", "var"}, states in order of
    the size of their moves. The usual method (Baum-Welch), started from the thirds of the days with the smallest,
    middle and largest `guess` (their 20-day swings), so the same history always gives the same model."""
    x = np.asarray(x, dtype=float)
    days, states = len(x), len(NAMES)
    third = np.argsort(np.argsort(np.asarray(guess, dtype=float))) * states // days
    mean = np.array([x[third == k].mean() for k in range(states)])
    var = np.array([x[third == k].var() for k in range(states)]).clip(min=MIN_VAR)
    trans = np.full((states, states), 0.05 / (states - 1)) + np.eye(states) * (0.95 - 0.05 / (states - 1))
    start, before = np.full(states, 1 / states), -np.inf
    for _ in range(MAX_STEPS):
        like = _likelihood(x, mean, var)
        alpha, scale = _forward(like, start, trans)
        beta = np.ones((days, states))
        for t in range(days - 2, -1, -1):
            beta[t] = (trans @ (like[t + 1] * beta[t + 1])) / scale[t + 1]
        gamma = alpha * beta
        gamma /= gamma.sum(axis=1, keepdims=True)
        moves = (alpha[:-1, :, None] * trans[None] * (like[1:] * beta[1:] / scale[1:, None])[:, None, :]).sum(axis=0)
        trans = moves / moves.sum(axis=1, keepdims=True)
        weight = gamma.sum(axis=0)
        mean = (gamma.T @ x) / weight
        var = ((gamma.T @ x ** 2) / weight - mean ** 2).clip(min=MIN_VAR)
        start = gamma[0]
        total = float(np.log(scale).sum())
        if total - before < TOLERANCE * days:
            break
        before = total
    order = np.argsort(var)  # by the size of the moves, smallest first
    return {"start": start[order].tolist(), "trans": trans[np.ix_(order, order)].tolist(),
            "mean": mean[order].tolist(), "var": var[order].tolist()}


def filtered(x, model):
    """(days, 3): each day's probability of each state, from prices up to that day only."""
    like = _likelihood(np.asarray(x, dtype=float), np.array(model["mean"]), np.array(model["var"]))
    return _forward(like, np.array(model["start"]), np.array(model["trans"]))[0]


def params(feats, month):
    """The model for one month ("2026-11"), fitted on the TRAIN_YEARS of days before the month began, with the
    scaling it was fitted under and what each state looked like in those years. None with too little history."""
    train = feats[feats.index < pd.Timestamp(f"{month}-01")].tail(252 * TRAIN_YEARS)
    if len(train) < MIN_DAYS:
        return None
    spread = float(train["return"].std()) or 1.0  # returns are scaled by their usual size in the training years
    scaled = (train["return"] / spread).to_numpy()
    model = fit(scaled, train["swings"])
    probs = filtered(scaled, model)
    best = probs.argmax(axis=1)
    looks = {}
    for k, name in enumerate(NAMES):
        days = train[best == k]
        stay = model["trans"][k][k]
        looks[name] = {"share_of_days": round(float((best == k).mean()), 3),
                       "typical_move": round(float(days["return"].std()), 5) if len(days) > 1 else None,  # one day's
                       "average_day": round(float(days["return"].mean()), 5) if len(days) else None,
                       "usual_length_days": round(1 / (1 - stay), 1) if stay < 1 else None,
                       "chance_it_lasts_a_day": round(float(stay), 3)}
    return {"month": month, "model": model, "spread": spread,
            "from": train.index[0].date().isoformat(), "to": train.index[-1].date().isoformat(), "days": int(len(train)),
            "looks": looks}


def read(feats, p):
    """Every day up to the end of p's month as [(date, {state: probability})], under that month's model."""
    month_end = pd.Timestamp(f"{p['month']}-01") + pd.offsets.MonthEnd(1)
    upto = feats[feats.index <= month_end]
    probs = filtered((upto["return"] / p["spread"]).to_numpy(), p["model"])
    return [(d, dict(zip(NAMES, (round(float(v), 4) for v in row)))) for d, row in zip(upto.index, probs)]


def update(store, close, at=None):
    """Tonight's reading added to the log (and, on the first night, the last BACKFILL_MONTHS filled in, each month
    under the model that could have been fitted before it). Returns what was saved, or None without SPY's history."""
    if close is None or "SPY" not in close:
        return None
    feats = features(close["SPY"])
    if len(feats) < MIN_DAYS:
        return None
    saved = store.get_state(STATE) or {}
    log = list(saved.get("log") or [])
    last = pd.Timestamp(log[-1]["date"]) if log else feats.index[-1] - pd.DateOffset(months=BACKFILL_MONTHS)
    todo = feats.index[feats.index > last]
    months = sorted({d.strftime("%Y-%m") for d in todo}) or [feats.index[-1].strftime("%Y-%m")]
    kept = saved.get("params") if (saved.get("params") or {}).get("month") == months[-1] else None
    current = None
    for month in months:
        p = kept if kept and month == months[-1] else params(feats, month)  # one fit a month: later nights reuse it
        if p is None:
            continue
        current = p
        for day, probs in read(feats, p):
            if day > last and day.strftime("%Y-%m") == month:
                log.append({"date": day.date().isoformat(), **probs, "state": max(probs, key=probs.get)})
    if not log or current is None:
        return None
    log = log[-LOG_DAYS:]
    today = log[-1]
    since = next((log[i + 1]["date"] for i in range(len(log) - 2, -1, -1) if log[i]["state"] != today["state"]),
                 log[0]["date"])
    out = {"as_of": today["date"], "state": today["state"], "probs": {k: today[k] for k in NAMES},
           "since": since, "days_in_state": sum(1 for x in log if x["date"] >= since),
           "fitted_on": f"{current['from']} to {current['to']}", "looks": current["looks"],
           "params": current, "log": log, "updated": (at or now()).isoformat()}
    store.set_state(STATE, out)
    return out


def current(store):
    """What the website shows: tonight's reading without the model or the full log, plus the last 60 days."""
    s = store.get_state(STATE) or None
    if not s or not s.get("state"):
        return None
    return {**{k: s.get(k) for k in ("as_of", "state", "probs", "since", "days_in_state", "fitted_on", "looks")},
            "text": TEXT[s["state"]], "recent": [{"date": x["date"], "state": x["state"]} for x in (s.get("log") or [])[-RECENT:]]}
