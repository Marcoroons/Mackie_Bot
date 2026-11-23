"""The market reader: three states from SPY's returns, logged honestly and used by nothing."""
import numpy as np
import pandas as pd
import pytest

from mackie import market, regime
from mackie.config import Settings
from mackie.store import MemoryStore

MOVES = {"calm": 0.006, "choppy": 0.012, "rough": 0.028}  # a day's usual move in each true state


def made_up(end="2019-12-31", seed=7):
    """A market that really has three states, so the reader can be marked: SPY's closes and each day's true state."""
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2004-01-02", end)
    stay = np.array([[0.985, 0.013, 0.002], [0.03, 0.95, 0.02], [0.01, 0.06, 0.93]])
    drift, s, states = [0.0007, 0.0001, -0.0012], 0, []
    for _ in idx:
        states.append(s)
        s = rng.choice(3, p=stay[s])
    states = np.array(states)
    r = rng.normal(np.take(drift, states), np.take(list(MOVES.values()), states))
    return pd.Series(100 * np.exp(np.cumsum(r)), index=idx), pd.Series(np.take(regime.NAMES, states), index=idx)


@pytest.fixture(scope="module")
def world():
    return made_up()


@pytest.fixture()
def quick(monkeypatch):
    monkeypatch.setattr(regime, "BACKFILL_MONTHS", 4)


def test_it_names_the_true_state_on_days_it_was_not_fitted_on(world, quick):
    spy, truth = world
    out = regime.update(MemoryStore(verbose=False), pd.DataFrame({"SPY": spy}))
    log = pd.DataFrame(out["log"]).set_index("date")
    true = truth.set_axis(truth.index.strftime("%Y-%m-%d")).reindex(log.index)
    assert 80 <= len(log) <= 90 and (log["state"] == true).mean() > 0.75
    assert all(abs(row[list(regime.NAMES)].sum() - 1) < 0.001 for _, row in log.iterrows())
    looks = out["looks"]  # what each state looked like in the years it learned from: close to how the market was made
    assert looks["calm"]["typical_move"] < looks["choppy"]["typical_move"] < looks["rough"]["typical_move"]
    for name, move in MOVES.items():
        assert looks[name]["typical_move"] == pytest.approx(move, rel=0.35)
    assert looks["calm"]["share_of_days"] > 0.5 > looks["rough"]["share_of_days"]
    assert looks["calm"]["usual_length_days"] > looks["rough"]["usual_length_days"] > 3
    assert out["state"] == log["state"].iloc[-1] and out["as_of"] == "2019-12-31"
    assert out["days_in_state"] >= 1 and out["since"] <= out["as_of"]


def test_a_days_reading_never_uses_later_prices(world, quick):
    spy, _ = world
    early = regime.update(MemoryStore(verbose=False), pd.DataFrame({"SPY": spy[:"2019-12-31"]}))
    crash = spy[:"2019-12-31"].copy()
    later = pd.bdate_range("2020-01-01", "2020-02-28")
    crash = pd.concat([crash, pd.Series(crash.iloc[-1] * np.cumprod(np.full(len(later), 0.96)), index=later)])  # -4% a day
    late = regime.update(MemoryStore(verbose=False), pd.DataFrame({"SPY": crash}))
    then, now_ = {x["date"]: x for x in early["log"]}, {x["date"]: x for x in late["log"]}
    shared = sorted(set(then) & set(now_))
    assert len(shared) > 40 and all(then[d] == now_[d] for d in shared)  # the crash changed nothing it said before
    assert late["state"] == "rough" and late["probs"]["rough"] > 0.9 and late["since"] >= "2020-01-01"
    # and the model used for December was fitted on days before December only
    assert early["params"]["month"] == "2019-12" and early["params"]["to"] < "2019-12-01"


def test_one_fit_a_month_and_each_night_adds_one_day(world, quick, monkeypatch):
    spy, _ = world
    store, fits, real = MemoryStore(verbose=False), [], regime.fit
    monkeypatch.setattr(regime, "fit", lambda x, guess: fits.append(len(x)) or real(x, guess))
    first = regime.update(store, pd.DataFrame({"SPY": spy[:"2019-12-16"]}))
    assert len(fits) == 5  # August to December, each fitted on the days before it
    again = regime.update(store, pd.DataFrame({"SPY": spy[:"2019-12-16"]}))
    assert len(fits) == 5 and again["log"] == first["log"]  # the same night twice: nothing fitted, nothing added
    nxt = regime.update(store, pd.DataFrame({"SPY": spy[:"2019-12-17"]}))
    assert len(fits) == 5 and [x["date"] for x in nxt["log"]] == [x["date"] for x in first["log"]] + ["2019-12-17"]
    regime.update(store, pd.DataFrame({"SPY": spy[:"2019-12-31"]}))
    assert len(fits) == 5
    monkeypatch.setattr(regime, "LOG_DAYS", 30)
    assert len(regime.update(store, pd.DataFrame({"SPY": spy[:"2019-12-31"]}))["log"]) == 30  # the log is capped


def test_it_is_shown_and_nothing_trades_on_it(world, quick):
    from mackie.web import views

    spy, _ = world
    store = MemoryStore(verbose=False)
    s = Settings(alpaca_key="k", alpaca_secret="s", anthropic_key="a", supabase_url=None, supabase_key=None)
    assert regime.current(store) is None
    close = pd.DataFrame({"SPY": spy})
    market.update(store, close)
    before = market.exposure_cap(s, store)
    assert views._market_card(store, s)["reader"] is None  # the gauge shows on its own before the first reading
    regime.update(store, close)
    saved = store.get_state(regime.STATE)
    store.set_state(regime.STATE, {**saved, "state": "rough", "probs": {"calm": 0.0, "choppy": 0.0, "rough": 1.0}})
    assert market.exposure_cap(s, store) == before  # only the gauge can cut the desk's cap
    card = views._market_card(store, s)["reader"]
    assert card["state"] == "rough" and card["text"].startswith("Rough") and len(card["recent"]) == regime.RECENT
    assert "params" not in card and "log" not in card and set(card["looks"]) == set(regime.NAMES)


def test_too_little_history_gives_no_reading():
    spy, _ = made_up(end="2006-12-29")
    store = MemoryStore(verbose=False)
    assert regime.update(store, pd.DataFrame({"SPY": spy})) is None and store.get_state(regime.STATE) in (None, {})
    assert regime.update(store, None) is None and regime.update(store, pd.DataFrame({"QQQ": spy})) is None
