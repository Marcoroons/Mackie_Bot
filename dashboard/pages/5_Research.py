"""Research: every strategy Claude has proposed, how it scored, and which ones survived the locked holdout."""
import json

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from common import BENCHMARK, COLORS, require_password, supabase

from mackie import history
from mackie.research import engine

st.set_page_config(page_title="Research", layout="wide")
require_password()
st.title("Strategy research")
st.caption("Each night Claude proposes new strategies, they're backtested with costs, margin interest and borrow fees, "
           "and only those that beat SPY on years Claude never saw (2020 to today) get promoted. "
           "Run a round now from Actions > Strategy research > Run workflow.")


@st.cache_data(ttl=300, show_spinner="Loading research results...")
def load(table):
    rows, page = [], 0
    while True:
        batch = supabase().table(table).select("*").order("id").range(page * 1000, page * 1000 + 999).execute().data
        rows += batch
        if len(batch) < 1000:
            break
        page += 1
    return pd.DataFrame(rows)


@st.cache_data(ttl=12 * 3600, show_spinner="Downloading prices...")
def closes():
    return history.yahoo_closes(engine.UNIVERSE)


try:
    trials, rounds = load("research_trials"), load("research_rounds")
except Exception as e:
    st.error(f"Couldn't read the research tables ({e}). Run sql/schema.sql again in Supabase to add them.")
    st.stop()
if trials.empty:
    st.info("No research rounds yet. Run Actions > Strategy research > Run workflow, or wait for tonight's run.")
    st.stop()


def flat(df, col, prefix):
    part = pd.json_normalize(df[col].apply(lambda x: x if isinstance(x, dict) else {}))
    part.index = df.index
    return part.add_prefix(prefix)


table = pd.concat([trials[["id", "name", "status", "dsr", "hypothesis"]],
                   flat(trials, "train", "train_"), flat(trials, "validation", "val_"), flat(trials, "holdout", "hold_")],
                  axis=1)
c1, c2, c3 = st.columns(3)
c1.metric("Strategies tested", len(trials))
c2.metric("Promoted", int((trials["status"] == "promoted").sum()))
c3.metric("Failed the holdout", int((trials["status"] == "failed_holdout").sum()))

pct, num = "{:.1%}", "{:.2f}"
st.subheader("Promoted: beat SPY on the locked years")
promoted = table[table["status"] == "promoted"]
if promoted.empty:
    st.caption("Nothing yet. That's normal: most ideas don't survive, which is the point of the holdout.")
else:
    cols = {"name": "Strategy", "hold_sharpe": "Sharpe 2020+", "hold_spy_sharpe": "SPY Sharpe 2020+",
            "hold_growth": "Growth/yr 2020+", "hold_growth_at_spy_risk": "Growth at SPY's risk", "hold_spy_growth": "SPY growth/yr",
            "hold_worst_drop": "Worst drop", "hypothesis": "Why it should work"}
    st.dataframe(promoted[list(cols)].rename(columns=cols).style.format(
        {"Sharpe 2020+": num, "SPY Sharpe 2020+": num, "Growth/yr 2020+": pct, "Growth at SPY's risk": pct,
         "SPY growth/yr": pct, "Worst drop": pct}, na_rep="-"), width="stretch", hide_index=True)

st.subheader("Leaderboard")
cols = {"name": "Strategy", "status": "Status", "val_sharpe": "Sharpe 2013-19", "val_spy_sharpe": "SPY Sharpe 2013-19",
        "dsr": "Real-edge odds", "train_sharpe": "Sharpe 1995-2012", "train_spy_sharpe": "SPY Sharpe 1995-2012",
        "train_growth_at_spy_risk": "Growth at SPY's risk (train)", "train_worst_drop": "Worst drop (train)"}
board = table.sort_values("val_sharpe", ascending=False)[list(cols)].rename(columns=cols)
st.dataframe(board.style.format({c: num for c in cols.values() if "Sharpe" in c} |
                                {"Real-edge odds": "{:.0%}", "Growth at SPY's risk (train)": pct, "Worst drop (train)": pct},
                                na_rep="-"), width="stretch", hide_index=True)
st.caption("Real-edge odds is the deflated Sharpe: the chance the 2013-19 result isn't luck, after counting every "
           "strategy tried so far. Promotion needs at least 95%, a robustness check, and then a win on 2020 to today.")

st.subheader("Look at one strategy")
pick = st.selectbox("Strategy", table.sort_values("val_sharpe", ascending=False)["name"])
row = trials[trials["name"] == pick].iloc[-1]
st.markdown(f"**Why:** {row['hypothesis']}")
with st.expander("Recipe"):
    st.code(json.dumps(row["recipe"], indent=2), language="json")
try:
    close = closes()
    net, held = engine.returns(row["recipe"], close)
    start = held.index[held.abs().sum(axis=1) > 0][0]
    show_holdout = row["status"] in ("promoted", "failed_holdout")
    end = None if show_holdout else pd.Timestamp(engine.VALIDATION[1])
    net, spy = net.loc[start:end], close["SPY"].pct_change().fillna(0.0).loc[start:end]
    fig = go.Figure()
    for name, r, color, dash in (("SPY", spy, BENCHMARK, "dot"), (pick, net, COLORS[0], None)):
        equity = 10_000 * (1 + r).cumprod()
        fig.add_trace(go.Scatter(x=equity.index, y=equity, name=name, line=dict(color=color, width=2, dash=dash)))
    for x in (engine.VALIDATION[0], engine.HOLDOUT[0] if show_holdout else None):
        if x:
            fig.add_vline(x=pd.Timestamp(x), line_dash="dash", line_color=BENCHMARK, line_width=1)
    fig.update_layout(height=420, yaxis_type="log", hovermode="x unified", margin=dict(l=0, r=0, t=10, b=0),
                      yaxis_title="Value of $10,000 (log scale)", legend=dict(orientation="h", y=1.08))
    st.plotly_chart(fig, width="stretch")
    st.caption("Dashed lines mark where validation (2013) and the holdout (2020) begin. The holdout is only drawn "
               "once a strategy has been tested on it. Exposure over time:")
    st.line_chart(held.loc[start:end].sum(axis=1).rename("Net exposure (x)"), height=160)
except Exception as e:
    st.warning(f"Couldn't redraw this strategy: {e}")

if not rounds.empty and "notes" in rounds:
    st.subheader("Claude's research notes")
    for r in rounds.sort_values("id", ascending=False).head(10).itertuples():
        st.markdown(f"**Round {r.id}** ({pd.Timestamp(r.ts):%d %b %Y}): {r.notes}")
