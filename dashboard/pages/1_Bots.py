"""One tab per bot: what it decided, what it traded, and (for the news bot) how Claude scored each headline."""
from datetime import datetime, timedelta, timezone

import plotly.express as px
import streamlit as st
from common import BOT_NAMES, money, read, require_password

st.set_page_config(page_title="Bots", layout="wide")
require_password()
st.title("Bots")
days = st.select_slider("Show the last", options=[1, 3, 7, 14, 30, 90], value=7, format_func=lambda d: f"{d} days")
since = datetime.now(timezone.utc) - timedelta(days=days)

signals = read("signals", order="ts", limit=5000, since=since)
orders = read("orders", order="submitted_at", limit=2000, since=since, ts_col="submitted_at")
positions = read("position_snapshots", order="ts", limit=200)
latest_pos = positions[positions.ts == positions.ts.max()] if not positions.empty else positions


def et(series):
    return series.dt.tz_convert("America/New_York").dt.strftime("%a %d %b %H:%M")


def bot_section(bot, about):
    st.caption(about)
    held = latest_pos[latest_pos.bot == bot] if not latest_pos.empty else latest_pos
    o = orders[orders.bot == bot] if not orders.empty else orders
    s = signals[(signals.bot == bot) & (signals.action != "hold")] if not signals.empty else signals
    c1, c2, c3 = st.columns(3)
    c1.metric("Open positions", 0 if held.empty else len(held))
    c2.metric("Open profit/loss", money(0 if held.empty else held.unrealized_pl.sum()))
    c3.metric(f"Orders (last {days} days)", 0 if o.empty else int((o.status != "rejected_by_risk").sum()))
    st.markdown("**Orders**")
    if o.empty:
        st.write("None in this period.")
    else:
        st.dataframe(o.assign(when=et(o.submitted_at))[["when", "symbol", "side", "qty", "notional", "status", "reason"]].rename(
            columns={"when": "When (ET)", "symbol": "Symbol", "side": "Side", "qty": "Shares", "notional": "Dollars", "status": "Status",
                     "reason": "Why"}), hide_index=True, width="stretch")
    st.markdown("**Decisions** (holds hidden)")
    if s.empty:
        st.write("None in this period.")
    else:
        st.dataframe(s.assign(when=et(s.ts))[["when", "symbol", "action", "reason", "details"]].rename(
            columns={"when": "When (ET)", "symbol": "Symbol", "action": "Decision", "reason": "Why", "details": "Numbers"}),
            hide_index=True, width="stretch")


tab1, tab2, tab3 = st.tabs([BOT_NAMES["intraday"], BOT_NAMES["weekly"], BOT_NAMES["news"]])
with tab1:
    bot_section("intraday", "QQQ, IWM and DIA. Buys a break above the first 15 minutes' high with a stop at its low and a 2x target; "
                            "closes everything by 15:50 ET.")
with tab2:
    bot_section("weekly", "Once a week: holds SPY or EFA, whichever rose more over 12 months, if it beat short-term Treasuries (SHY); "
                          "otherwise holds bonds (AGG).")
with tab3:
    bot_section("news", "Claude scores each headline for 10 large stocks. Strong, material, positive news triggers a buy with a 3% stop "
                        "and 6% target; exits after 3 trading days or on strongly negative news.")
    news = read("news_scores", order="ts", limit=2000, since=since)
    st.markdown("**Scored headlines**")
    if news.empty:
        st.write("None in this period.")
    else:
        fig = px.scatter(news, x="published_at", y="sentiment", color="materiality", hover_data=["symbol", "headline", "confidence"],
                         color_discrete_map={"low": "#c3c2b7", "medium": "#eda100", "high": "#2a78d6"},
                         category_orders={"materiality": ["high", "medium", "low"]})
        fig.add_hline(y=0, line_color="#8a8984", line_width=1)
        fig.update_layout(height=300, margin=dict(l=0, r=0, t=10, b=0), yaxis_range=[-1.05, 1.05], xaxis_title=None)
        st.plotly_chart(fig, width="stretch")
        st.dataframe(
            news.assign(when=et(news.published_at))[["when", "symbol", "headline", "sentiment", "confidence", "materiality", "acted", "reasoning", "url"]].rename(
                columns={"when": "Published (ET)", "symbol": "Symbol", "headline": "Headline", "materiality": "Materiality", "acted": "Traded",
                         "reasoning": "Claude's reasoning"}),
            hide_index=True, width="stretch",
            column_config={"url": st.column_config.LinkColumn("Link", display_text="open"),
                           "sentiment": st.column_config.NumberColumn(format="%+.2f"),
                           "confidence": st.column_config.NumberColumn(format="%.2f")},
        )
