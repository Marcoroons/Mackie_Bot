"""Telegram bot: talk to Claude, get each trade and the daily review, approve trades and pause trading from your phone.

Setup (README > Telegram): make a bot with @BotFather, put its token in TELEGRAM_BOT_TOKEN on Railway, then send your
bot "/start <your app password>". Only that chat is listened to after that; everyone else is ignored.

The bot polls Telegram (no webhook), from the same Railway service as the API and the worker.
"""
import json
import os
import time
import traceback
import urllib.request

API = "https://api.telegram.org"
HELP = ("Talk to me like a trading partner: ask what I'm doing, suggest a strategy, or tell me to stay out of "
        "something.\n\n/status: account, positions and today's activity\n/report: the latest daily report\n/pipeline: how many strategies are at each stage\n/pause: stop new trades\n"
        "/resume: allow new trades again\n/check: look at the market now\n/idea <text>: a strategy idea for tonight's "
        "research\n/new: start a fresh conversation")


def _token():
    return os.environ.get("TELEGRAM_BOT_TOKEN")


def call(method, token=None, **params):
    token = token or _token()
    data = json.dumps(params).encode()
    req = urllib.request.Request(f"{API}/bot{token}/{method}", data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=params.get("timeout", 0) + 15) as r:
        return json.loads(r.read())


def chat_id(store):
    try:
        return (store.get_state("telegram") or {}).get("chat_id")
    except Exception:
        return None


def send(store, text, buttons=None):
    """Message marco's chat. buttons: [[(label, callback_data), ...], ...]. Returns True if sent."""
    cid = chat_id(store) if _token() else None
    if not cid:
        return False
    params = {"chat_id": cid, "text": text[:4000], "disable_web_page_preview": True}
    if buttons:
        params["reply_markup"] = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]}
    try:
        call("sendMessage", **params)
        return True
    except Exception as e:
        print(f"telegram send failed: {e}")
        return False


class Bot:
    def __init__(self, settings, broker, store, password, client=None, token=None):
        self.s, self.broker, self.store, self.password = settings, broker, store, password
        self.client, self.token = client, token or _token()

    def reply(self, cid, text, buttons=None):
        params = {"chat_id": cid, "text": text[:4000], "disable_web_page_preview": True}
        if buttons:
            params["reply_markup"] = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row]
                                                          for row in buttons]}
        call("sendMessage", self.token, **params)

    def handle(self, update):
        """One update from Telegram: a message or a button press."""
        if "callback_query" in update:
            return self._button(update["callback_query"])
        msg = update.get("message") or {}
        cid, text = (msg.get("chat") or {}).get("id"), (msg.get("text") or "").strip()
        if not cid or not text:
            return None
        paired = chat_id(self.store)
        if text.startswith("/start"):
            given = text[len("/start"):].strip()
            if self.password and given == self.password:
                self.store.set_state("telegram", {"chat_id": cid, "paired_at": time.time()})
                return self.reply(cid, "Connected. I'll send you each trade, my plan and my daily review here.\n\n" + HELP)
            return self.reply(cid, "Send /start followed by your Mackie app password to connect.")
        if cid != paired:
            return None  # not marco's chat
        if text == "/help":
            return self.reply(cid, HELP)
        if text in ("/pause", "/resume"):
            on = text == "/resume"
            saved = self.store.get_state("settings") or {}
            saved["trading_enabled"] = on
            saved["history"] = (saved.get("history") or [])[-49:] + [{"ts": _iso(), "changes": [
                f"Bots are trading: {'off to on' if on else 'on to off'} (from Telegram)"]}]
            self.store.set_state("settings", saved)
            return self.reply(cid, "Trading is back on." if on else "Paused: no new trades. Open trades keep their stops.")
        if text == "/status":
            return self.reply(cid, self.status())
        if text == "/report":
            last = next((j for j in self.store.recent("agent_journal", limit=300) if j.get("kind") == "report"), None)
            return self.reply(cid, last["text"] if last else "No report yet. The first one arrives tomorrow morning.")
        if text == "/pipeline":
            from .paper import pipeline

            p = pipeline(self.store)
            waiting = (f" ({p['passed_not_on_paper']} of them passed before the paper desk existed and are re-tested on "
                       "today's rules tonight)" if p["passed_not_on_paper"] else "")
            return self.reply(cid, f"Research: {p['tested']} strategies tested, {p['near_misses']} near-misses being "
                                   f"optimised, {p['passed_research']} passed every test{waiting}.\nPaper desk: {p['on_paper']} "
                                   f"running, {p['awaiting']} waiting for your decision, {p['graduated']} approved, "
                                   f"{p['retired']} retired.")
        if text == "/idea" or text.startswith("/idea "):
            from .research.ideas import add

            idea = add(self.store, text[len("/idea"):])
            return self.reply(cid, f"Saved idea {idea['id']}. Tonight's research batch asks Claude to design testable "
                                   "strategies from it; they go through the same tests as every other strategy."
                              if idea else "Write the idea after the command, e.g. /idea buy gold when the dollar falls")
        if text == "/new":
            from .agent.desk import Desk

            Desk(self.s.with_overrides(self.store), self.broker, self.store, self.client).reset()
            return self.reply(cid, "Fresh conversation started.")
        if text == "/check":
            from .agent.trader import ClaudeTrader

            self.reply(cid, "Looking at the market now...")
            r = ClaudeTrader(self.s.with_overrides(self.store), self.broker, self.store, self.client).run("check")
            return self.reply(cid, r.get("summary") or r.get("status"))
        from .agent.desk import Desk

        call("sendChatAction", self.token, chat_id=cid, action="typing")
        answer = Desk(self.s.with_overrides(self.store), self.broker, self.store, self.client).talk(text, source="telegram")
        return self.reply(cid, answer or "(no answer)")

    def _button(self, q):
        cid = ((q.get("message") or {}).get("chat") or {}).get("id")
        data = q.get("data") or ""
        if cid != chat_id(self.store) or ":" not in data:
            return None
        action, pid = data.split(":", 1)
        if action in ("grad-yes", "grad-no"):  # a paper strategy that's ready to graduate (mackie/paper.py)
            from .paper import decide

            out = decide(self.store, int(pid), action == "grad-yes", "from Telegram")
            call("answerCallbackQuery", self.token, callback_query_id=q["id"])
            if not out.get("ok"):
                return self.reply(cid, f"Nothing changed: {out.get('why')}.")
            return self.reply(cid, f"Approved: {out['strategy']['name']} is marked ready for real money, small size "
                                   "first." if action == "grad-yes" else f"Declined: {out['strategy']['name']} is retired.")
        if action in ("limit-yes", "limit-no"):  # Claude asked to change a safety limit (mackie/limits.py)
            from .limits import decide as decide_limit

            out = decide_limit(self.store, int(pid), action == "limit-yes", "marco on Telegram")
            call("answerCallbackQuery", self.token, callback_query_id=q["id"])
            if not out.get("ok"):
                return self.reply(cid, f"Nothing changed: {out.get('why')}.")
            p = out["proposal"]
            return self.reply(cid, f"Approved: {p['label'].lower()} is now set." if action == "limit-yes"
                              else f"Declined: {p['label'].lower()} stays as it is.")
        from .agent.trader import ClaudeTrader

        out = ClaudeTrader(self.s.with_overrides(self.store), self.broker, self.store, client=object()).decide(
            int(pid), action == "approve", "from Telegram")
        call("answerCallbackQuery", self.token, callback_query_id=q["id"])
        if out.get("ok"):
            return self.reply(cid, "Approved and placed." if action == "approve" else "Declined.")
        why = out.get("why") or (out.get("result") or {}).get("why")
        return self.reply(cid, f"Not traded: {why}.")

    def status(self):
        a, pos = self.broker.account(), self.broker.positions()
        live = self.s.with_overrides(self.store)
        lines = [f"Account ${a['equity']:,.0f} ({100 * (a['equity'] / a['last_equity'] - 1):+.2f}% today)"
                 if a.get("last_equity") else f"Account ${a['equity']:,.0f}",
                 "Trading is ON" if live.trading_enabled else "Trading is PAUSED"]
        for s, p in pos.items():
            lines.append(f"{s}: {'short' if p['qty'] < 0 else 'long'} {abs(p['qty']):g}, {p['unrealized_pl']:+,.0f}")
        if not pos:
            lines.append("No open positions.")
        from .scoreboard import line as scoreboard_line

        board = scoreboard_line(self.store)
        if board:
            lines.append(board)
        from .executor import money_line, sleeve_symbols

        money = money_line(self.store)
        if money:
            lines.append(money)
        sleeve = sleeve_symbols(self.store)
        if sleeve:
            lines.append("Approved strategies hold: " + ", ".join(sorted(sleeve)))
        factory = self.store.get_state("research_factory") or {}
        last_batch = factory.get("last")
        if last_batch:
            lines.append(f"Research: last batch tested {last_batch['tested']}, promoted {last_batch['promoted']} "
                         f"({str(last_batch.get('ts'))[:16].replace('T', ' ')} UTC)")
            if last_batch.get("day_error"):
                lines.append(f"Day trades not tested in it: {str(last_batch['day_error'])[:300]}")
        if factory.get("batch_id"):
            lines.append(f"Research batch waiting since {str(factory.get('submitted'))[:16].replace('T', ' ')} UTC"
                         + (f", collecting it fails: {factory['collect_error'][:200]}" if factory.get("collect_error") else ""))
        behind = (self.store.get_state("schema") or {}).get("missing")
        if behind:
            lines.append(f"Supabase is missing {len(behind)} columns ({', '.join(behind[:4])}): rerun sql/schema.sql")
        factor_error = (self.store.get_state("factors") or {}).get("error")
        if factor_error:
            lines.append(f"Factor check is off: the factor data didn't download ({factor_error[:120]})")
        beat = (self.store.get_state("worker") or {}).get("heartbeat")
        lines.append(f"Worker last checked in: {str(beat)[:16].replace('T', ' ')} UTC" if beat else "Worker: no check-in recorded")
        from .agent.gate import line as gate_line

        gate = gate_line(self.store)
        if gate:
            lines.append(gate)
        g = self.store.get_state("market_stress") or {}
        if g.get("level"):
            lines.append(f"Market mood: {g['level']} (as of {g.get('as_of')})")
        last = next((r for r in self.store.recent("agent_runs", limit=20) if r.get("kind") != "chat"), None)
        if last:
            lines.append(f"\nLast desk run: {last.get('kind')} at {str(last.get('ts'))[:16].replace('T', ' ')} UTC, "
                         f"{last.get('status')}")
        if last and last.get("summary"):
            lines.append(f"Last check: {last['summary'][:600]}")
        from .agent.desk import active

        if active(self.store):
            lines.append("\nRunning: " + ", ".join(p["name"] for p in active(self.store)))
        return "\n".join(lines)

    def run(self):
        offset = None
        print("telegram bot listening")
        while True:
            try:
                params = {"timeout": 50, "allowed_updates": ["message", "callback_query"]}
                if offset:
                    params["offset"] = offset
                for u in call("getUpdates", self.token, **params).get("result", []):
                    offset = u["update_id"] + 1
                    try:
                        self.handle(u)
                    except Exception:
                        print(f"telegram update failed\n{traceback.format_exc(limit=4)}")
            except Exception as e:
                print(f"telegram poll failed: {e}")
                time.sleep(10)


def _iso():
    from .store import now

    return now().isoformat()


