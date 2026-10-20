"""Bot backtests: the three live bots replayed on history with their real rules, sizes and allocations."""
import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from common import BENCHMARK, BOT_COLORS, BOT_NAMES, require_password, secret, supabase

from mackie import bot_backtest as rb
from mackie import history
from mackie import intraday_backtest as ib
from mackie.config import Settings

st.set_page_config(page_title="Bot backtests", layout="wide")
require_password()
st.title("Bot backtests")
st.caption("Each bot replayed with the same rules, position sizes and share of the account as the live version, "
           "against simply holding SPY. Past results don't predict future ones.")

S = Settings()
# When the scoring model's training data ends. Headlines before this may be scored with hindsight.
MODEL_CUTOFFS = {"claude-opus-5-5": pd.Timestamp("2026-06-30", tz="UTC")}

if not (secret("ALPACA_API_KEY") and secret("ALPACA_SECRET_KEY")):
    st.error("Add ALPACA_API_KEY and ALPACA_SECRET_KEY to the app's secrets.")
    st.stop()
KEY, SECRET = secret("ALPACA_API_KEY"), secret("ALPACA_SECRET_KEY")


@st.cache_data(ttl=12 * 3600, show_spinner="Downloading 5-minute bars for the minute trader...")
def intraday_bars(years):
    return history.alpaca_bars(KEY, SECRET, S.intraday_symbols, pd.Timestamp.now() - pd.Timedelta(days=365 * years), minutes=5)


@st.cache_data(ttl=12 * 3600, show_spinner="Downloading daily prices...")
def daily_closes():
    return history.yahoo_closes(sorted({*S.weekly_symbols, "SPY"}))


@st.cache_data(ttl=3600, show_spinner="Loading scored headlines...")
def news_scores():
    rows, page = [], 0
    while True:
        batch = (supabase().table("news_history").select("*").order("published_at")
                 .range(page * 1000, page * 1000 + 999).execute().data)
        rows += batch
        if len(batch) < 1000:
            break
        page += 1
    df = pd.DataFrame(rows)
    if not df.empty:
        df["published_at"] = pd.to_datetime(df["published_at"], utc=True)
        for col in ("sentiment", "confidence"):
            df[col] = df[col].astype(float)
    return df


@st.cache_data(ttl=12 * 3600, show_spinner="Downloading daily prices for the news trader...")
def news_ohlc(start):
    return history.alpaca_bars(KEY, SECRET, S.news_symbols, start)


with st.form("settings"):
    c1, c2 = st.columns(2)
    years = c1.slider("Years for the minute trader (5-minute bars)", 1, 10, 3)
    cost = c2.slider("Cost per side incl. slippage (%)", 0.0, 0.2, 0.03, 0.01) / 100
    after_cutoff = st.checkbox("News trader: only headlines published after the scoring model's training data ends",
                               value=False)
    st.form_submit_button("Run backtest", type="primary")

# Minute trader
try:
    bars = intraday_bars(years)
    intraday, intraday_trades = rb.replay_intraday(bars, S, cost)
except Exception as e:
    st.warning(f"Minute trader skipped: couldn't download bars ({e})")
    intraday, intraday_trades = pd.Series(dtype=float), pd.DataFrame()

# Weekly trader and the SPY benchmark
try:
    closes = daily_closes()
except Exception as e:
    st.error(f"Couldn't download daily prices: {e}")
    st.stop()
weekly, _ = rb.replay_weekly(closes, S, cost)
spy = closes["SPY"].pct_change().fillna(0.0)

# News trader
scores = pd.DataFrame()
try:
    scores = news_scores()
except Exception as e:
    st.warning(f"Couldn't read news_history from Supabase ({e}). Run sql/schema.sql again to add the table.")
news, news_trades, news_note = pd.Series(dtype=float), pd.DataFrame(), ""
if scores.empty:
    news_note = ("No scored headlines yet. Run Actions > Backfill news scores > Run workflow, then reload this page. "
                 "Each headline is one Claude call, so start with the default 500.")
else:
    if after_cutoff:
        cutoffs = scores["model"].map(MODEL_CUTOFFS)
        scores = scores[cutoffs.notna() & (scores["published_at"] > cutoffs)]
    if scores.empty:
        news_note = "No headlines published after the scoring model's training cutoff yet."
    else:
        ohlc = news_ohlc(scores["published_at"].min().tz_convert(None).normalize() - pd.Timedelta(days=5))
        news, news_trades = rb.replay_news(scores, ohlc, S, cost)
        news = news.loc[scores["published_at"].min().tz_convert(None).normalize():]

daily = {"intraday": intraday, "weekly": weekly, "news": news}
fmt = {"Growth per year": "{:.1%}", "Sharpe": "{:.2f}", "Worst drop": "{:.1%}", "$10k becomes": "${:,.0f}",
       "Trades per year": "{:.0f}", "Win rate": "{:.0%}", "Average trade": "{:+.2%}"}


def scored(series, trades=None):
    return ib.stats(series, trades)


def chart(series_by_name, colors):
    fig = go.Figure()
    for name, series in series_by_name.items():
        equity = 10_000 * (1 + series).cumprod()
        dash = "dot" if name == "SPY" else None
        fig.add_trace(go.Scatter(x=equity.index, y=equity, name=name, line=dict(color=colors[name], width=2, dash=dash)))
    fig.update_layout(height=380, hovermode="x unified", margin=dict(l=0, r=0, t=10, b=0), yaxis_title="Value of $10,000",
                      legend=dict(orientation="h", y=1.08))
    st.plotly_chart(fig, width="stretch")


tabs = st.tabs(["All three together", BOT_NAMES["intraday"], BOT_NAMES["weekly"], BOT_NAMES["news"]])

with tabs[0]:
    have = {b: d for b, d in daily.items() if not d.empty}
    if len(have) < 3:
        st.info("The combined account needs all three bots. " + (news_note or ""))
    account = rb.combine(have, S) if have else pd.Series(dtype=float)
    if not account.empty:
        bench = spy.reindex(account.index).fillna(0.0)
        st.markdown(f"**{account.index[0]:%b %Y} to {account.index[-1]:%b %Y}**, the dates every included bot has data for. "
                    f"Allocations: minute {S.alloc_intraday:.0%}, weekly {S.alloc_weekly:.0%}, news {S.alloc_news:.0%}.")
        rows = {"Hold SPY": scored(bench), "Bots combined": scored(account)}
        rows.update({BOT_NAMES[b]: scored(d.reindex(account.index).fillna(0.0)) for b, d in have.items()})
        st.dataframe(pd.DataFrame(rows).T.style.format(fmt, na_rep="-"), width="stretch")
        st.caption("Each bot's row is on its own budget. The combined row is the whole account, so money a bot isn't "
                   "using sits idle, which is the main reason the account lags SPY in rising markets.")
        chart({"SPY": bench, "Bots combined": account}, {"SPY": BENCHMARK, "Bots combined": BOT_COLORS["weekly"]})

with tabs[1]:
    if intraday.empty:
        st.info("No minute-trader results.")
    else:
        bench = spy.reindex(intraday.index).fillna(0.0)
        st.dataframe(pd.DataFrame({"Hold SPY": scored(bench), "Minute trader": scored(intraday, intraday_trades)})
                     .T.style.format(fmt, na_rep="-"), width="stretch")
        chart({"SPY": bench, "Minute trader": intraday}, {"SPY": BENCHMARK, "Minute trader": BOT_COLORS["intraday"]})
        st.dataframe(intraday_trades.sort_values("entry_time", ascending=False)
                     [["symbol", "entry_time", "entry", "stop", "exit_time", "exit", "exit_reason", "share", "return"]]
                     .style.format({"entry": "{:.2f}", "stop": "{:.2f}", "exit": "{:.2f}", "share": "{:.0%}",
                                    "return": "{:+.2%}"}), width="stretch", hide_index=True)
        st.caption("Share is the part of the bot's budget in the trade: sized so the stop loses 1% of the budget, "
                   "and capped at 20% of the account.")

with tabs[2]:
    start = weekly.index[weekly.ne(0).argmax()] if weekly.ne(0).any() else weekly.index[0]
    w, bench = weekly.loc[start:], spy.loc[start:]
    st.dataframe(pd.DataFrame({"Hold SPY": scored(bench), "Weekly trader": scored(w)}).T.style.format(fmt, na_rep="-"),
                 width="stretch")
    st.caption(f"From {start:%b %Y}, once all four ETFs have a year of prices. Rebalances at each week's last close.")
    chart({"SPY": bench, "Weekly trader": w}, {"SPY": BENCHMARK, "Weekly trader": BOT_COLORS["weekly"]})

with tabs[3]:
    if news.empty:
        st.info(news_note)
    else:
        bench = spy.reindex(news.index).fillna(0.0)
        st.dataframe(pd.DataFrame({"Hold SPY": scored(bench), "News trader": scored(news, news_trades)})
                     .T.style.format(fmt, na_rep="-"), width="stretch")
        st.caption(f"{len(scores):,} scored headlines from {scores['published_at'].min():%d %b %Y}. News during the "
                   "session is bought at that day's close here, later than the live bot would, so results lean cautious. "
                   "Headlines from before the scoring model's training cutoff (June 2026 for claude-opus-5-5) may be "
                   "scored with hindsight; tick the box above to see only the clean period.")
        chart({"SPY": bench, "News trader": news}, {"SPY": BENCHMARK, "News trader": BOT_COLORS["news"]})
        if not news_trades.empty:
            st.dataframe(news_trades.sort_values("entry_date", ascending=False)
                         [["symbol", "entry_date", "entry", "exit_date", "exit", "exit_reason", "return", "headline"]]
                         .style.format({"entry": "{:.2f}", "exit": "{:.2f}", "return": "{:+.2%}"}),
                         width="stretch", hide_index=True)
