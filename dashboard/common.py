"""Shared helpers for the dashboard pages: password gate, Supabase reads, colors."""
import os
import sys
from pathlib import Path

import pandas as pd
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # so pages can import the mackie package

# Fixed series colors (same entity, same color on every page)
BENCHMARK = "#8a8984"
COLORS = ["#2a78d6", "#eb6834", "#1baf7a", "#eda100", "#e87ba4", "#6250d6"]
BOT_COLORS = {"intraday": COLORS[0], "weekly": COLORS[1], "news": COLORS[2]}
BOT_NAMES = {"intraday": "Minute trader (opening range)", "weekly": "Weekly trader (dual momentum)", "news": "News trader (Claude-scored)"}


def secret(name, default=None):
    try:
        if name in st.secrets:
            return st.secrets[name]
    except FileNotFoundError:
        pass
    return os.environ.get(name, default)


def require_password():
    password = secret("DASHBOARD_PASSWORD")
    if not password or st.session_state.get("authed"):
        return
    entered = st.text_input("Password", type="password")
    if entered == password:
        st.session_state["authed"] = True
        st.rerun()
    st.stop()


@st.cache_resource
def supabase():
    url, key = secret("SUPABASE_URL"), secret("SUPABASE_SERVICE_KEY")
    if not (url and key):
        st.error("Add SUPABASE_URL and SUPABASE_SERVICE_KEY to the app's secrets.")
        st.stop()
    from supabase import create_client

    return create_client(url, key)


@st.cache_resource
def store():
    """The same storage the bots use. MACKIE_TEST_STORE=memory keeps everything in memory (tests)."""
    if os.environ.get("MACKIE_TEST_STORE") == "memory":
        from mackie.store import MemoryStore

        return MemoryStore(verbose=False)
    url, key = secret("SUPABASE_URL"), secret("SUPABASE_SERVICE_KEY")
    if not (url and key):
        st.error("Add SUPABASE_URL and SUPABASE_SERVICE_KEY to the app's secrets.")
        st.stop()
    from mackie.store import SupabaseStore

    return SupabaseStore(url, key)


def info(label, text):
    """A small info button that opens an explanation when clicked."""
    with st.popover(f":material/info: {label}"):
        st.markdown(text)


@st.cache_data(ttl=60)
def read(table, order="id", desc=True, limit=1000, since=None, ts_col="ts"):
    q = supabase().table(table).select("*")
    if since is not None:
        q = q.gte(ts_col, since.isoformat())
    rows = q.order(order, desc=desc).limit(limit).execute().data
    df = pd.DataFrame(rows)
    for col in ("ts", "started_at", "finished_at", "submitted_at", "published_at"):
        if col in df:
            df[col] = pd.to_datetime(df[col], utc=True)
    return df


def money(x):
    return "-" if x is None or pd.isna(x) else f"${x:,.0f}"


def pct(x):
    return "-" if x is None or pd.isna(x) else f"{x:+.2%}"
