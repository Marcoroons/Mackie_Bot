"""Strategies explained in plain English, for the Strategies page."""
from mackie.research.explain import explain

LOWBETA = {"universe": ["SPY", "DIA", "XLV", "XLP", "XLU", "TLT", "IEF"],
           "signals": [{"type": "breakout", "params": {"entry_days": 150, "exit_days": 80}, "weight": 1.0}],
           "regime_filter": False, "regime_days": None, "sizing": "inverse_vol", "target_vol": 0.01, "max_leverage": 1.0,
           "rebalance": "M", "allow_short": False}


def test_swing_strategy_in_plain_words():
    x = explain(LOWBETA)
    assert [m["ticker"] for m in x["markets"]] == LOWBETA["universe"] and "utilities" in x["markets"][4]["name"]
    assert "150" in x["buy"] and "new high" in x["buy"] and "80" in x["sell"]
    assert "calmer" in x["size"] and "1%" in x["size"] and x["warning"] and "near-cash" in x["warning"]
    assert "once a month" in x["when"] and "never bets on falls" in x["direction"]


def test_every_signal_and_a_day_trade_explain():
    for sig in ("trend", "momentum", "absolute_momentum", "mean_reversion"):
        x = explain({**LOWBETA, "signals": [{"type": sig, "params": {}}], "target_vol": None, "allow_short": True})
        assert x["buy"] and x["sell"] and x["warning"] is None
    d = explain({"engine": "day", "name": "ORB", "entry": "opening_range_breakout", "markets": ["NVDA", "QQQ"]})
    assert d["markets"][0]["name"] == "Nvidia" and "overnight" in d["sell"] and "Opening range" in d["buy"]
