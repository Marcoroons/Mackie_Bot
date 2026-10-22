"""Suggest a strategy: describe an idea in your own words, Claude backtests it and accepts or declines it."""
import streamlit as st
from common import info
from studio import PAGES, book, chat

from mackie.daytrade.spec import ENTRIES, MARKETS

st.title("Suggest a strategy")
st.caption("Describe a day-trading idea in your own words, for example \"buy QQQ when it drops 1% in the first "
           "half hour and sell at noon\". Claude builds it from the available pieces, backtests it over a period it "
           "suggests, and either accepts it (it gets its own page) or declines it and tells you why.")
c1, c2 = st.columns(2)
with c1:
    info("What strategies can be built", "**Entry rules**\n\n" + "\n".join(
        f"- **{e.title}:** {e.summary}" for e in ENTRIES.values())
         + "\n\nEach can buy, short or both, with a stop, a target or trailing stop, an entry time window, day "
           "filters (gap size, trend, yesterday's range) and any mix of markets.")
with c2:
    info("Markets you can test on", "\n".join(f"- **{g}:** {', '.join(s)}" for g, s in MARKETS.items()))

chat("coach", quick=[
    ("Suggest one for me", "Suggest one new strategy you think has a real edge, backtest it over a period you pick, "
                           "and save it if it holds up."),
    ("Which works best so far?", "Look at the strategies in the book and tell me which looks most promising and why."),
])
if book().chat("coach") and st.button("Start a new conversation", help="Clears this chat. Strategies stay saved."):
    book().save_chat("coach", [])
    st.rerun()

rows = book().strategies(include_declined=True)
accepted = [r for r in rows if r.get("author") == "claude" and r.get("status") != "declined"]
declined = [r for r in rows if r.get("status") == "declined"]
c1, c2 = st.columns(2)
with c1:
    st.subheader("Accepted")
    if not accepted:
        st.caption("Nothing yet.")
    for r in reversed(accepted):
        if r["id"] in PAGES:
            st.page_link(PAGES[r["id"]], label=r["name"], icon=":material/check_circle:")
        st.caption(r.get("reasoning") or "")
with c2:
    st.subheader("Declined")
    if not declined:
        st.caption("Nothing yet.")
    for r in reversed(declined):
        with st.container(border=True):
            st.markdown(f"**Idea:** {r.get('suggestion')}")
            st.caption(f"Claude: {r.get('reasoning')}")
