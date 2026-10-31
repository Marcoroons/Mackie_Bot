"""Claude as a day-trading strategy coach: it talks strategies through, backtests them, accepts or declines your ideas,
edits them bit by bit and refines failures, with carrot points for improving and prizes for passing the exam.

Claude only ever sees practice results while tuning. The exam (the last 30% of the period) runs once per saved
version through take_exam, and the pass rules live in engine.exam_verdict, not in Claude's hands.
"""
import json

import anthropic

from . import engine
from .spec import DIRECTIONS, ENTRIES, MARKETS, METRICS, SCORE_EXPLAIN, TARGETS, DayStrategy

MAX_TOOL_CALLS = 12   # per message from you, so a refine session can't run away
EXAM_PASS, EXAM_BEAT, EXAM_FAIL = 100, 50, -25


def _catalog():
    lines = []
    for key, e in ENTRIES.items():
        settings = ", ".join(f"{k} ({s.low:g}-{s.high:g}, default {s.default:g}): {s.explain}"
                             for k, s in e.settings.items())
        extra = "".join([f" Own stop: {e.natural_stop}." if e.natural_stop else "",
                         f" Own target: {e.natural_target}." if e.natural_target else ""])
        lines.append(f"- {key}: {e.explain} Settings: {settings}.{extra}")
    return "\n".join(lines)


SYSTEM = f"""You are a day-trading strategy coach working with marco, who is learning to trade and knows basic
Python. You help design, test and improve intraday strategies for US stocks and ETFs on 5-minute bars. Explain things
in plain, friendly English, short paragraphs, no jargon without a quick explanation.

Strategies are built from fixed pieces (a DayStrategy):
Entry rules:
{_catalog()}
Direction: {"; ".join(f"{k} = {v}" for k, v in DIRECTIONS.items())}.
Stop: stop_pct (% from entry) or null for the rule's own stop (1% if it has none). trail_pct adds a trailing stop.
Target: {"; ".join(f"{k} = {v}" for k, v in TARGETS.items())}.
Timing: entries only between earliest_entry and latest_entry; everything is sold by exit_time. Nothing overnight.
Day filters: min_gap_pct / max_gap_pct (size of the overnight gap), trend_days (buy only above, short only below
that many days' average close), min_prev_range_pct (yesterday's high-low range).
Markets (test across several, up to 10): {"; ".join(f"{g}: {', '.join(s)}" for g, s in MARKETS.items())}.
Period: start/end dates, 2016 onward. Suggest a period that fits the idea: at least 2 years and ideally both calm
and stormy markets (2018, 2020 and 2022 were volatile). Longer periods and more markets download slower.
Costs: cost_pct per side (0.03% default is realistic for liquid ETFs; use more for single stocks).

Simulation: signal at a bar's close, entry at the next bar's open, stop checked before target on every bar.

Metrics you'll see: {"; ".join(f"{k} = {v[0]}" for k, v in METRICS.items())}.

Carrots and exams: {SCORE_EXPLAIN}
- Practice score (0 if under {engine.MIN_TRADES} trades): Sharpe x20 (capped -40..60), +15 if it beats buy & hold's
  Sharpe, profit factor bonus up to +/-20, up to +10 for being profitable across markets, -20 for a worst drop beyond
  -25%. Saving a version that beats the strategy's best practice score earns the improvement as points.
- Exam (take_exam, once per saved version): pass = positive in practice, at least {engine.EXAM_MIN_TRADES} exam trades,
  exam Sharpe >= 0.5 and >= half the practice Sharpe, profit factor >= 1.1. Pass +{EXAM_PASS}, beating buy & hold's
  Sharpe too +{EXAM_BEAT} more, fail {EXAM_FAIL}.
The points reward ideas that generalise, not curve-fitting: chasing a tiny practice gain with oddly specific settings
usually fails the exam. Prefer economic reasons (who is on the other side of the trade and why) and settings that are
round and robust. When a test fails, diagnose why from the numbers (exit reasons, long vs short, which markets)
before changing one or two things at a time.

How to work:
- When marco suggests a strategy, decide: accept it (save_strategy with no strategy_id) if it can be built from these
  pieces and has a plausible edge, perhaps adjusted, with your reasoning; or decline it (decline_suggestion) with an
  honest, kind reason, e.g. it can't be expressed here, or it's known not to work after costs. You may backtest
  first to decide. Say what you decided and why.
- When asked to tweak a strategy, change only what was asked unless something is clearly broken, save it as a new
  version with a short note, and tell marco what changed and what the numbers did.
- When asked to refine or fix a failing strategy: backtest, diagnose, adjust, backtest again, and save and take the
  exam only once you're confident. You have at most {MAX_TOOL_CALLS} tool calls per message.
- After a refine session or a surprising result, record_lesson with one specific, reusable lesson (what worked or
  failed and why), so future sessions learn from it.
- Never invent numbers; quote the tool results."""


def _schema():
    s = DayStrategy.model_json_schema()
    s.pop("title", None)
    return s


TOOLS = [
    {"name": "run_backtest", "description": "Backtest a strategy on its practice period (the first 70% of its dates). "
     "Returns practice stats, buy & hold over the same days, results per market, long vs short, exit reasons and the "
     "practice score. Nothing is saved.",
     "input_schema": {"type": "object", "properties": {"strategy": _schema()}, "required": ["strategy"]}},
    {"name": "save_strategy", "description": "Save a strategy. With strategy_id null this accepts a new strategy (for "
     "example marco's suggestion) and gives it its own page; with an id it saves a new version of that strategy. "
     "Runs the practice backtest and awards carrot points if it beats that strategy's best practice score.",
     "input_schema": {"type": "object", "properties": {
         "strategy": _schema(),
         "strategy_id": {"type": ["integer", "null"]},
         "reasoning": {"type": "string", "description": "why this strategy should work, in plain English (shown on its page)"},
         "note": {"type": "string", "description": "what changed in this version, one line"}},
         "required": ["strategy", "strategy_id", "reasoning", "note"]}},
    {"name": "decline_suggestion", "description": "Decline marco's suggested strategy, with the reason shown to him.",
     "input_schema": {"type": "object", "properties": {"suggestion": {"type": "string"}, "reason": {"type": "string"}},
                      "required": ["suggestion", "reason"]}},
    {"name": "take_exam", "description": "Run the saved strategy's current version on its exam period (the last 30% "
     "of its dates, never seen in practice). Awards the prize or the penalty. Once per saved version.",
     "input_schema": {"type": "object", "properties": {"strategy_id": {"type": "integer"}}, "required": ["strategy_id"]}},
    {"name": "record_lesson", "description": "Write down one specific lesson for future sessions.",
     "input_schema": {"type": "object", "properties": {"lesson": {"type": "string"},
                                                       "strategy_id": {"type": ["integer", "null"]}},
                      "required": ["lesson", "strategy_id"]}},
]


def _round(x):
    if isinstance(x, float):
        return round(x, 4)
    if isinstance(x, dict):
        return {k: _round(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_round(v) for v in x]
    return x


class Coach:
    """`load_days(markets, start, end)` returns {market: engine.prepare(bars)} for the dates asked."""

    def __init__(self, api_key, model, book, load_days, on_event=None):
        self.client = anthropic.Anthropic(api_key=api_key)
        self.model, self.book, self.load_days = model, book, load_days
        self.on_event = on_event or (lambda kind, text: None)

    # Tools

    def _days(self, spec):
        return self.load_days(tuple(spec.markets), spec.start, spec.end)

    def run_backtest(self, strategy):
        spec = DayStrategy.model_validate(strategy)
        self.on_event("tool", f"Backtesting {spec.name} on {', '.join(spec.markets)}")
        return engine.evaluate(spec, self._days(spec))

    def save_strategy(self, strategy, strategy_id, reasoning, note):
        spec = DayStrategy.model_validate(strategy)
        if strategy_id is None:
            row = self.book.add(spec, reasoning, author="claude")
            strategy_id = row["id"] if row else None
            self.on_event("saved", f"Accepted and saved **{spec.name}**")
        else:
            if not self.book.get(strategy_id):
                return {"error": f"no strategy with id {strategy_id}"}
            self.book.update(strategy_id, spec, reasoning, note, by="claude")
            self.on_event("saved", f"Saved a new version of **{spec.name}**: {note}")
        result = engine.evaluate(spec, self._days(spec))
        gain = self.book.practice_carrot(strategy_id, result.get("score", 0))
        self.book.save_result(strategy_id, _summary(result))
        if gain:
            self.on_event("prize", f"+{gain} carrot points: new best practice score {result['score']}")
        return {"strategy_id": strategy_id, "practice_score": result.get("score"), "carrot_points": gain}

    def decline_suggestion(self, suggestion, reason):
        self.book.decline(suggestion, reason)
        self.on_event("declined", f"Declined: {reason}")
        return {"ok": True}

    def take_exam(self, strategy_id):
        row = self.book.get(strategy_id)
        if not row or not row.get("spec"):
            return {"error": f"no saved strategy with id {strategy_id}"}
        version = len(row.get("versions") or [])
        done = row.get("exam") or {}
        if done.get("version") == version:
            return {"already_examined": True, **done}
        spec = DayStrategy.model_validate(row["spec"])
        self.on_event("tool", f"Exam for {spec.name} (version {version})")
        r = engine.evaluate(spec, self._days(spec), include_exam=True)
        points = (EXAM_PASS + (EXAM_BEAT if r["beat_buy_hold"] else 0)) if r["passed"] else EXAM_FAIL
        verdict = {"version": version, "passed": r["passed"], "beat_buy_hold": r["beat_buy_hold"],
                   "verdict": r["verdict"], "points": points,
                   "exam_sharpe": r["exam"].get("sharpe"), "exam_buy_hold_sharpe": r["exam_buy_hold"].get("sharpe"),
                   "exam_trades": r["exam"].get("trades"), "exam_profit_factor": r["exam"].get("profit_factor"),
                   "period": [r["exam_starts"], r["period"][1]]}
        self.book.store.update("daytrade_strategies", {"id": strategy_id}, {"exam": verdict})
        self.book.award(strategy_id, points, f"exam {'passed' if r['passed'] else 'failed'} (v{version}): {r['verdict']}")
        self.on_event("prize", f"Exam {'passed' if r['passed'] else 'failed'}: {points:+d} points. {r['verdict']}")
        return verdict

    def record_lesson(self, lesson, strategy_id=None):
        self.book.add_lesson(lesson, strategy_id)
        self.on_event("lesson", f"Lesson noted: {lesson}")
        return {"ok": True}

    def _call(self, name, args):
        try:
            fn = getattr(self, name)
            return _round(fn(**args)), False
        except Exception as e:  # bad strategy fields, missing data: hand the error back so Claude can fix it
            return {"error": f"{type(e).__name__}: {e}"}, True

    # Conversation

    def context(self, strategy_id=None):
        lessons = [r["lesson"] for r in self.book.lessons(15)]
        parts = [f"Prize total so far: {self.book.prize_total()} points."]
        if strategy_id:
            row = self.book.get(strategy_id)
            parts.append(f"We're on the page of strategy id {strategy_id}, version {len(row.get('versions') or [])}:\n"
                         f"{json.dumps(row['spec'])}\nReasoning: {row.get('reasoning')}\n"
                         f"Latest practice result: {json.dumps(row.get('last_result'))}\n"
                         f"Best practice score: {row.get('best_score')}. Last exam: {json.dumps(row.get('exam'))}")
        else:
            names = [f"{r['id']}: {r['name']}" for r in self.book.strategies()]
            parts.append(f"Strategies already in the book: {'; '.join(names)}")
        if lessons:
            parts.append("Lessons from earlier sessions (newest first):\n- " + "\n- ".join(lessons))
        return "\n\n".join(parts)

    def talk(self, key, text, strategy_id=None):
        """Send marco's message and let Claude work (with tools) until it answers. Returns Claude's reply text."""
        messages = self.book.chat(key)
        messages.append({"role": "user", "content": [
            {"type": "text", "text": f"<context>\n{self.context(strategy_id)}\n</context>"},
            {"type": "text", "text": text}]})
        calls, reply = 0, ""
        while True:
            try:
                response = self.client.beta.messages.create(
                    model=self.model, max_tokens=16000, system=SYSTEM, tools=TOOLS, messages=messages,
                    output_config={"effort": "high"}, cache_control={"type": "ephemeral"},
                    betas=["server-side-fallback-2026-07-01"], fallbacks="default")
            except anthropic.APIStatusError as e:
                reply = f"Claude couldn't answer ({e.status_code}): {e.message}"
                break
            except anthropic.APIConnectionError:
                reply = "Couldn't reach Claude. Check the connection and try again."
                break
            messages.append({"role": "assistant",
                             "content": [b.model_dump(mode="json", exclude_none=True) for b in response.content]})
            text_out = "\n\n".join(b.text for b in response.content if b.type == "text")
            if response.stop_reason == "refusal":
                reply = text_out or "Claude declined to answer that."
                break
            uses = [b for b in response.content if b.type == "tool_use"]
            if response.stop_reason != "tool_use" or not uses:
                reply = text_out
                break
            if text_out:
                self.on_event("thinking", text_out)
            results = []
            for b in uses:
                calls += 1
                if calls > MAX_TOOL_CALLS:
                    out, err = {"error": f"tool budget of {MAX_TOOL_CALLS} used up; summarise for marco now"}, True
                else:
                    out, err = self._call(b.name, b.input)
                results.append({"type": "tool_result", "tool_use_id": b.id, "content": json.dumps(out, default=str),
                                **({"is_error": True} if err else {})})
            messages.append({"role": "user", "content": results})
        self.book.save_chat(key, messages)
        return reply


def _summary(result):
    """What the overview page keeps per strategy."""
    keep = ("growth", "sharpe", "worst_drop", "trades", "trades_per_year", "win_rate", "avg_win", "avg_loss",
            "profit_factor", "avg_trade", "total_return")
    p = result.get("practice") or {}
    return {"score": result.get("score"), "period": result.get("period"), "exam_starts": result.get("exam_starts"),
            "practice": {k: p.get(k) for k in keep},
            "practice_buy_hold_sharpe": (result.get("practice_buy_hold") or {}).get("sharpe")}


def transcript(messages):
    """The chat as marco sees it: his words and Claude's replies, without context blocks and tool plumbing."""
    out = []
    for m in messages:
        blocks = m["content"] if isinstance(m["content"], list) else [{"type": "text", "text": m["content"]}]
        if m["role"] == "user":
            words = [b["text"] for b in blocks if b.get("type") == "text" and not b["text"].startswith("<context>")]
            if words:
                out.append(("user", "\n\n".join(words)))
        else:
            words = [b["text"] for b in blocks if b.get("type") == "text" and b.get("text")]
            tools = [b for b in blocks if b.get("type") == "tool_use"]
            if words:
                out.append(("assistant", "\n\n".join(words)))
            for t in tools:
                out.append(("tool", t["name"].replace("_", " ")))
    return out
