"""The strategy book: saved day-trading strategies with their version history, Claude's chats, prizes and lessons.

Tables (see sql/schema.sql): daytrade_strategies, daytrade_chats, daytrade_prizes, daytrade_lessons.
"""
from ..store import now
from .spec import DayStrategy

STARTERS = [
    (DayStrategy(name="Opening range breakout", entry="opening_range_breakout", direction="long", target="r",
                 target_value=2.0, markets=["QQQ", "IWM", "DIA"]),
     "The minute bot's current rule: the first 15 minutes' high is where early sellers gave up, so a close above it "
     "tends to keep going."),
    (DayStrategy(name="Gap fade", entry="gap_fade", direction="long", target="natural", stop_pct=1.0,
                 earliest_entry="09:35", markets=["QQQ", "IWM", "DIA"]),
     "Overnight gaps down are often an overreaction, so buying after the first bar and aiming for yesterday's close "
     "catches the snap-back."),
    (DayStrategy(name="VWAP reversion", entry="vwap_reversion", direction="long", target="natural", stop_pct=1.0,
                 earliest_entry="10:05", markets=["QQQ", "IWM", "DIA"]),
     "Big funds trade around the day's average price, so stretches well below it tend to be pulled back."),
]


class StrategyBook:
    def __init__(self, store):
        self.store = store

    # Strategies

    def strategies(self, include_declined=False):
        rows = self.store.rows("daytrade_strategies", order="id")
        if not rows:
            for spec, reasoning in STARTERS:
                self.add(spec, reasoning, author="starter")
            rows = self.store.rows("daytrade_strategies", order="id")
        return [r for r in rows if include_declined or r.get("status") != "declined"]

    def get(self, strategy_id):
        return next((r for r in self.store.rows("daytrade_strategies", order="id") if r["id"] == strategy_id), None)

    def add(self, spec, reasoning, author="you", status="active", suggestion=None):
        spec = DayStrategy.model_validate(spec)
        t = now()
        return self.store.insert("daytrade_strategies", {
            "created_at": t, "updated_at": t, "name": spec.name, "spec": spec.model_dump(mode="json"),
            "reasoning": reasoning, "author": author, "status": status, "suggestion": suggestion,
            "versions": [{"ts": t.isoformat(), "spec": spec.model_dump(mode="json"), "reasoning": reasoning,
                          "note": "created", "by": author}]})

    def decline(self, suggestion, reason):
        t = now()
        return self.store.insert("daytrade_strategies", {
            "created_at": t, "updated_at": t, "name": suggestion[:60], "spec": None, "reasoning": reason,
            "author": "you", "status": "declined", "suggestion": suggestion, "versions": []})

    def update(self, strategy_id, spec, reasoning=None, note="", by="you"):
        """Save a new version. The old one stays in `versions`, so any change can be undone."""
        row = self.get(strategy_id)
        spec = DayStrategy.model_validate(spec)
        reasoning = reasoning or row.get("reasoning")
        versions = (row.get("versions") or []) + [{"ts": now().isoformat(), "spec": spec.model_dump(mode="json"),
                                                   "reasoning": reasoning, "note": note, "by": by}]
        self.store.update("daytrade_strategies", {"id": strategy_id},
                          {"spec": spec.model_dump(mode="json"), "name": spec.name, "reasoning": reasoning,
                           "versions": versions, "updated_at": now()})

    def set_status(self, strategy_id, status):
        self.store.update("daytrade_strategies", {"id": strategy_id}, {"status": status, "updated_at": now()})

    def save_result(self, strategy_id, result):
        """Latest backtest summary, for the overview page."""
        self.store.update("daytrade_strategies", {"id": strategy_id}, {"last_result": result})

    # Claude's chats (the API message list, kept exactly as sent so it can be resumed)

    def chat(self, key):
        row = next((r for r in self.store.rows("daytrade_chats", order="key") if r["key"] == key), None)
        return (row or {}).get("messages") or []

    def save_chat(self, key, messages):
        self.store.upsert("daytrade_chats", {"key": key, "updated_at": now(), "messages": messages}, on_conflict="key")

    # Carrots

    def award(self, strategy_id, points, reason):
        self.store.insert("daytrade_prizes", {"ts": now(), "strategy_id": strategy_id, "points": int(points),
                                              "reason": reason})

    def prizes(self):
        return self.store.rows("daytrade_prizes", order="id", desc=True, limit=500)

    def prize_total(self):
        return sum(int(r["points"]) for r in self.store.rows("daytrade_prizes", order="id"))

    def practice_carrot(self, strategy_id, score):
        """Points for beating this strategy's best practice score so far (the improvement, not the score)."""
        row = self.get(strategy_id) if strategy_id else None
        if row is None:
            return 0
        best = row.get("best_score")
        if best is not None and score <= best:
            return 0
        gain = score - (best if best is not None else 0)
        self.store.update("daytrade_strategies", {"id": strategy_id}, {"best_score": int(score)})
        if gain > 0:
            self.award(strategy_id, gain, f"practice: new best score {score}")
        return max(gain, 0)

    def add_lesson(self, lesson, strategy_id=None):
        self.store.insert("daytrade_lessons", {"ts": now(), "strategy_id": strategy_id, "lesson": lesson})

    def lessons(self, limit=20):
        return self.store.rows("daytrade_lessons", order="id", desc=True, limit=limit)
