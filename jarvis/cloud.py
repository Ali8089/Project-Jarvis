"""Jarvis on a server, with the laptop off: the app's own page (over Tailscale), and Telegram if it is set up. LOCKED CORE FILE.

    python -m jarvis.cloud

There is no screen, terminal, file access or signed-in browser here: a job has only the tools in TOOLS. The page
listens on this machine only, `tailscale serve` passes on the owner's own devices, and every call needs the key. Only one
Telegram account is listened to (TELEGRAM_OWNER_ID); everyone else gets no answer. Optional settings, in .env:
    TELEGRAM_BOT_TOKEN   from @BotFather
    TELEGRAM_OWNER_ID    your numeric id (send the bot a message and run  python -m jarvis.cloud --whoami)
"""

import json
import os
import re
import sys
import threading
import time
import types
import urllib.request

# what a job may use here. No terminal, files, browser clicks, sending, or writing to long-term memory.
TOOLS = ["web_search", "read_page", "read_pdf", "current_time", "recall", "remind", "canvas", "update_plan",
         "read_result", "goal", "move_task"]


def _without_windows() -> None:
    """The Windows-only libraries are stood in for: nothing that uses them is reachable from TOOLS."""
    if sys.platform == "win32":
        return
    for name in ("uiautomation", "uiautomation.uiautomation", "comtypes", "comtypes.client"):
        module = types.ModuleType(name)
        module.__getattr__ = lambda attr, name=name: _Absent(f"{name}.{attr}")
        sys.modules.setdefault(name, module)


class _Absent:
    def __init__(self, what):
        self.what = what

    def __getattr__(self, attr):
        return _Absent(f"{self.what}.{attr}")

    def __call__(self, *args, **kwargs):
        raise OSError(f"{self.what} needs Windows")


class Telegram:
    """The bot API, long polling. The token is part of every address, so errors are never printed with it."""

    def __init__(self, token: str, owner: int):
        self.base, self.owner, self.offset = f"https://api.telegram.org/bot{token}/", owner, None

    def call(self, method: str, **params):
        req = urllib.request.Request(self.base + method, data=json.dumps(params).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)["result"]
        except Exception as exc:
            raise OSError(f"Telegram {method} failed ({type(exc).__name__} {getattr(exc, 'code', '')})") from None

    def send(self, text: str) -> None:
        text = text or "(nothing to say)"
        for i in range(0, min(len(text), 12000), 4000):
            try:
                self.call("sendMessage", chat_id=self.owner, text=text[i:i + 4000])
            except OSError as exc:
                print(f"  [telegram] {exc}")
                return

    def texts(self, updates: list) -> list:
        """The owner's own typed messages: private chat, not forwarded (someone else's words are not a request)."""
        out = []
        for u in updates:
            self.offset = u["update_id"] + 1
            m = u.get("message") or {}
            if (m.get("from") or {}).get("id") == self.owner and (m.get("chat") or {}).get("type") == "private" \
                    and m.get("text") and not (m.get("forward_origin") or m.get("forward_date")):
                out.append(m["text"])
        return out

    def poll(self) -> list:
        params = {"timeout": 25, "allowed_updates": ["message"]}
        if self.offset is not None:
            params["offset"] = self.offset
        return self.texts(self.call("getUpdates", **params))


class Chat:
    """The owner's messages in, jobs run side by side, results and questions out."""

    def __init__(self, engine, send):
        self.engine, self.send = engine, send
        self.told: dict = {}  # task id -> what was last said about it

    def take(self, text: str) -> None:
        from . import longrun, unprompted

        reply = unprompted.command(text)
        if reply is None:
            reply = longrun.command(text, tell=self.send, only=TOOLS)
        if reply is not None:
            return self.send(reply)
        low = text.strip().lower()
        if low in ("/start", "/jobs"):
            open_ = [f"{t['id']}: {t['state']} - {t['text'][:80]}" for t in self.engine.public()
                     if t["state"] in ("queued", "running", "approval")]
            return self.send("\n".join(open_) or "Nothing running. /help lists what I can do unprompted.")
        m = re.fullmatch(r"/?(yes|no|stop)\s*#?(\d*)", low)
        if m:
            states = ("queued", "running", "approval") if m[1] == "stop" else ("approval",)
            open_ = [t["id"] for t in self.engine.public() if t["state"] in states]
            job = int(m[2]) if m[2] else (open_[0] if len(open_) == 1 else None)
            if job not in open_:
                return self.send(f"Which one? {', '.join(map(str, open_))}" if open_ else "Nothing is waiting.")
            if m[1] == "stop":
                return self.engine.stop(job)
            return self.engine.answer(job, m[1] == "yes")
        if low.startswith("/"):
            return self.send("I don't know that command. /help lists them.")
        self.job(text)

    def job(self, text: str) -> None:
        self.engine.start_side(self.engine.add(text, side=True), only=TOOLS)

    def report(self) -> None:
        """Say what changed: a question waiting for yes or no, or a finished job."""
        for t in self.engine.public():
            key = (t["state"], t["question"])
            if self.told.get(t["id"]) == key or t["state"] in ("queued", "running"):
                continue
            self.told[t["id"]] = key
            if t["state"] == "approval":
                self.send(f"Job {t['id']} asks: {t['question']}\nReply yes {t['id']} or no {t['id']}.")
            else:
                self.send(f"Job {t['id']}: {t['answer'] or t['state']}")


def main() -> None:
    os.environ["JARVIS_CLOUD"] = "1"
    os.environ.setdefault("JARVIS_LITE", "1")
    _without_windows()
    from . import config  # reads .env
    token, owner = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(), os.environ.get("TELEGRAM_OWNER_ID", "").strip()
    bot = Telegram(token, int(owner) if owner.isdigit() else 0) if token else None
    if "--whoami" in sys.argv:
        if not bot:
            sys.exit("Set TELEGRAM_BOT_TOKEN in .env first (see CLOUD.md).")
        ids = {u["message"]["from"]["id"] for u in bot.call("getUpdates") if u.get("message")}
        print("Ids that have written to the bot:", ", ".join(map(str, ids)) or "none yet - send it a message first")
        return
    if bot and not bot.owner:
        sys.exit("Set TELEGRAM_OWNER_ID in .env (python -m jarvis.cloud --whoami shows it).")

    from . import app, goals, link, longrun, phone, reminders, tasks, unprompted, web

    web.PLAIN = True  # pages are fetched with plain HTTP: no browser to install, none signed in anywhere
    engine = app.Engine(store=config.ROOT / "tmp" / "app_tasks.json", only=TOOLS)
    engine.phone = True  # the page is for the owner's own devices, through Tailscale
    engine.load()
    tasks.ENGINE = engine
    link.Cloud(engine, config.ROOT / "tmp" / "for_laptop.json")
    chat = Chat(engine, bot.send if bot else lambda text: None)
    for t in engine.public():  # what was over before the restart is not told again
        chat.told[t["id"]] = (t["state"], t["question"])

    def tell(text: str) -> None:
        engine.told(text)

    # a reminder's words were written by the model: they start a job or are shown, never read as a command or a yes
    reminders.start(lambda row: chat.job(row["text"]) if row["run"] else tell("Reminder: " + row["text"]))
    unprompted.start(tell)
    goals.start(engine, tell)
    engine.carry_on()
    longrun.resume(tell)  # long jobs that were running when the server restarted carry on
    server = app.make_server(engine, phone.key())
    print("  [cloud] Jarvis is running")
    if not bot:
        return server.serve_forever()
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def reporting():
        while True:
            try:
                chat.report()
            except Exception as exc:
                print(f"  [cloud] {type(exc).__name__}: {str(exc)[:120]}")
            time.sleep(1)
    threading.Thread(target=reporting, daemon=True).start()

    # messages sent while the server was off are not run late
    try:
        bot.texts(bot.call("getUpdates", offset=-1))
    except OSError as exc:
        print(f"  [telegram] {exc}")
    while True:
        try:
            for text in bot.poll():
                try:
                    chat.take(text)
                except Exception as exc:
                    bot.send(f"That went wrong: {type(exc).__name__}: {str(exc)[:200]}")
        except OSError as exc:
            print(f"  [telegram] {exc}")
            time.sleep(5)


if __name__ == "__main__":
    main()
