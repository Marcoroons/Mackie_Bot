"""Saved chats with Claude: the desk conversation (mackie/agent/desk.py), shared by the Claude page and Telegram.

This used to be the Lab's day-trade strategy book as well; the Lab is gone and only the chats are left. Its old
tables (daytrade_strategies, daytrade_prizes, daytrade_lessons) stay in Supabase but nothing reads them.
"""
from ..store import now


class StrategyBook:
    def __init__(self, store):
        self.store = store

    # Claude's chats (the API message list, kept exactly as sent so it can be resumed)

    def chat(self, key):
        rows = self.store.rows("daytrade_chats", order="key", where={"key": key}, limit=1)  # only this chat
        return (rows[0] if rows else {}).get("messages") or []

    def save_chat(self, key, messages):
        self.store.upsert("daytrade_chats", {"key": key, "updated_at": now(), "messages": messages}, on_conflict="key")
