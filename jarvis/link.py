"""The laptop's Jarvis and the cloud's, as one. LOCKED CORE FILE.

The laptop calls the cloud, never the other way round: nothing on the laptop is opened to the internet. Each call stays
open until something has changed there, so news arrives at once; its own news it sends as it happens. What is asked of the laptop while it is off
waits in the cloud until it is back. Both pages show both lists, and a job or a goal can be moved across.

The address and the cloud's own key are in ~/.jarvis-tokens/cloud.json. It goes over Tailscale; a VPN on the laptop can
block that, and then it goes through an SSH tunnel to the same server ("ssh" in that file: who to, and the key file).
What a job in the cloud wants done on the laptop is the model's wish, not the owner's: it waits here for their yes.
"""

import hashlib
import http.client
import json
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from . import config, goals

FILE = Path.home() / ".jarvis-tokens" / "cloud.json"  # a hidden folder Jarvis's file tools refuse to read
TUNNEL = 8794  # the laptop's end of the tunnel (the safety door blocks Jarvis's own tools from it, like the app's port)
GONE_S = 90    # not heard from for this long: it is off
HOLD_S = 20    # how long the cloud keeps a call open while it has no news
OPEN = ("queued", "running", "approval", "paused")
NAMES = {"laptop": "your laptop", "cloud": "the cloud"}
OVER_THERE = ("task", "stop", "answer", "resume", "goal", "move")


def address() -> dict:
    """{"url", "key"} of the cloud, or {}."""
    try:
        got = json.loads(FILE.read_text(encoding="utf-8"))
        return got if got.get("url") and got.get("key") else {}
    except (OSError, ValueError, AttributeError):
        return {}


def do(engine, what: str, data: dict) -> dict:
    """One thing the owner asked for, from either page."""
    if what == "task":
        mode = {"mode": data["mode"]} if data.get("mode") in ("fast", "work") else {}
        if data.get("progress") is not None:  # moved here: it goes on by itself
            task = engine.add(str(data["text"]), side=True, progress=list(data["progress"])[-30:])
            task.update(mode, skill=str(data.get("skill", "")))
            engine.start_side(task)
            return {"id": task["id"]}
        return {"id": engine.typed(str(data["text"]), phone=data.get("phone") is True, **mode)["id"]}
    if what == "stop":
        engine.stop(int(data["id"]))
    elif what == "answer":
        engine.answer(int(data["id"]), data.get("yes") is True)
    elif what == "resume":
        engine.resume(int(data["id"]))
    elif what == "goal":
        if data.get("take"):
            goals.take(data["take"])
        else:
            goals.act({"action": str(data["action"]), "id": str(data["id"]), "text": str(data.get("text", ""))})
    elif what == "move":
        return engine.link.move(data)
    elif what == "remind":
        from . import reminders
        reminders.add(str(data["text"]), str(data.get("at") or ""), data.get("in_minutes"), data.get("repeat") or "none")
    elif what == "propose":
        engine.propose(str(data["text"]), f"A job in the cloud asks for this on your laptop: {data['text']}. Should I do it?")
    return {}


class Link:
    """What both ends have in common: the other one's lists, and moving things across."""

    def __init__(self, engine, here: str):
        self.engine, self.here, self.other = engine, here, {"laptop": "cloud", "cloud": "laptop"}[here]
        self.at, self.tasks, self.goals, self.mark = 0.0, [], [], ""  # the other one, as last heard
        engine.link = self

    def on(self) -> bool:
        return time.time() - self.at < GONE_S

    def heard(self, got: dict) -> None:
        self.at = time.time()
        if "tasks" in got:  # left out while nothing has changed
            self.tasks, self.goals, self.mark = list(got["tasks"])[-40:], list(got.get("goals") or []), str(got.get("mark", ""))

    def mine(self, had: str = "") -> dict:
        """This one's lists. `had`: the mark of what the other one already has; the same lists are not sent again."""
        out = {"tasks": [dict(t, answer=t["answer"][:4000]) for t in self.engine.public()],
               "goals": [g for g in goals.load() if g["status"] in goals.OPEN]}
        out["mark"] = hashlib.sha1(json.dumps(out, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:12]
        return {} if out["mark"] == had else out

    def state(self) -> dict:
        return {"here": self.here, "other": self.other, "other_on": self.on(), "other_tasks": self.tasks,
                "other_goals": self.goals}

    def move(self, data: dict) -> dict:
        """A job ("id") or a goal ("goal") of this Jarvis, carried on by the other one."""
        if data.get("goal"):
            g = goals.give(str(data["goal"]))
            if g is None:
                raise ValueError("no such goal")
            task = self.engine.tasks.get(g["job"])
            if task and task["state"] in ("queued", "running", "approval"):
                self._halt(task)
                g["notes"] = (g["notes"] + ["Was in the middle of this: " + " | ".join(task["_progress"])[-2500:]])[-15:]
                g["next_at"] = time.strftime("%Y-%m-%d %H:%M")
            try:
                self.send("goal", {"take": dict(g, job=0)})
            except Exception:
                goals.take(g)  # it stays here
                raise
            return {}
        task = self.engine.tasks[int(data["id"])]
        if task["text"].startswith("Goal: ") and task["_prompt"]:
            raise ValueError("move the goal itself")
        self._halt(task)
        progress = list(task["_progress"])
        if not progress and task["steps"]:
            progress = ["Steps already taken: " + "; ".join(task["steps"])]
        known = self._known(task["text"])
        try:
            self.send("task", {"text": task["text"], "progress": progress + known, "mode": task["mode"], "skill": task.get("skill", "")})
        except Exception:
            task.update(state="paused")
            self.engine.keep()
            raise
        task.update(state="stopped", question="", answer=f"Moved to {NAMES[self.other]}.", short="")
        self.engine.keep()
        return {}

    def _known(self, text: str) -> list:
        """What is remembered about the owner that matters for this job (the cloud has no copy of the memory)."""
        if self.here != "laptop":
            return []
        from . import memory, safety
        try:
            facts = memory.recall_text(text, k=5, episodes=False)
        except Exception:
            return []
        return ["Known about the user: " + safety.redact(facts)] if facts else []

    def _halt(self, task: dict) -> None:
        self.engine.stop(task["id"])
        end = time.time() + 20
        while task["_runs"] and time.time() < end:  # its last step finishes first, so it is not done twice
            time.sleep(0.1)
        if task["_runs"]:
            raise OSError("the job is still in the middle of a step; try again in a moment")


class Cloud(Link):
    """The cloud's end: keeps what is meant for the laptop until it calls."""

    def __init__(self, engine, store: Path = None):
        super().__init__(engine, "cloud")
        self.store, self._lock = store, threading.Lock()
        self._doing, self._done = threading.Lock(), {}
        try:
            self.box = json.loads(store.read_text(encoding="utf-8"))
        except (OSError, ValueError, AttributeError):
            self.box = {"n": 0, "rows": []}

    def _keep(self) -> None:
        if self.store is not None:
            temp = self.store.with_suffix(".tmp")
            temp.write_text(json.dumps(self.box, ensure_ascii=False), encoding="utf-8")
            config.put_in_place(temp, self.store)

    def send(self, what: str, data: dict) -> dict:
        with self._lock:
            if len(self.box["rows"]) >= 100:
                raise OSError("too much is already waiting for the laptop")
            self.box["n"] += 1
            self.box["rows"].append({"n": self.box["n"], "what": what, "data": data})
            self._keep()
        return {}

    def once(self, mark: str, job) -> dict:
        """The same request sent again (its answer was lost on the way) is answered, not done twice."""
        with self._doing:
            if mark and mark in self._done:
                return self._done[mark]
            out = job()
            if mark:
                self._done[mark] = out
                while len(self._done) > 200:
                    self._done.pop(next(iter(self._done)))
            return out

    def called(self, got: dict) -> dict:
        """The laptop's call: its lists in, ours and what it should do out. Held open while there is nothing new."""
        self.heard(got)
        end = time.time() + min(HOLD_S, float(got.get("wait") or 0))
        while (time.time() < end and not any(r["n"] > int(got.get("seen", 0)) for r in self.box["rows"])
               and not self.mine(str(got.get("have", "")))):
            time.sleep(0.25)
        with self._lock:
            had = len(self.box["rows"])
            self.box["rows"] = [r for r in self.box["rows"] if r["n"] > int(got.get("seen", 0))]
            if len(self.box["rows"]) != had:
                self._keep()
            return dict(self.mine(str(got.get("have", ""))), todo=list(self.box["rows"]), n=self.box["n"], has=self.mark)


class Laptop(Link):
    """The laptop's end: calls the cloud."""

    def __init__(self, engine, where: dict, store: Path = None):
        super().__init__(engine, "laptop")
        self.where, self.store = where, store
        self.error = ""
        self.ssh, self._tunnelling = None, threading.Lock()
        self.by_tunnel = 0.0  # until when the tunnel is used without trying the direct way first
        self.sent = ""  # the mark of what the cloud has of ours
        self._taking = threading.Lock()
        try:
            kept = json.loads(store.read_text(encoding="utf-8"))
        except (OSError, ValueError, AttributeError):
            kept = {}
        self.seen = int(kept.get("seen", 0))
        self.waiting = dict(kept.get("waiting") or {})  # jobs started there from here, whose result is still to come

    def _keep(self) -> None:
        if self.store is not None:
            self.store.parent.mkdir(parents=True, exist_ok=True)
            self.store.write_text(json.dumps({"seen": self.seen, "waiting": self.waiting}, ensure_ascii=False), encoding="utf-8")

    def post(self, path: str, data: dict, timeout: float = 12) -> dict:
        """Safe to send again after a dropped line: the cloud does a request with the same mark only once."""
        if time.time() >= self.by_tunnel:
            try:
                return self._send(self.where["url"].rstrip("/"), path, data, timeout, {})
            except urllib.error.HTTPError:
                raise  # the cloud answered
            except OSError:
                if not self.where.get("ssh"):
                    return self._send(self.where["url"].rstrip("/"), path, data, timeout, {})
        for last in (False, True):
            self._open_tunnel()
            try:
                out = self._send(f"http://127.0.0.1:{TUNNEL}", path, data, timeout, {"Host": "127.0.0.1:8793"})
                break
            except urllib.error.HTTPError:
                raise
            except (OSError, http.client.HTTPException):
                if last:
                    raise
                self.close()  # a tunnel that no longer leads anywhere (another network, the VPN switched)
        if time.time() >= self.by_tunnel:  # the direct way is tried again after ten minutes
            self.by_tunnel = time.time() + 600
        return out

    def _send(self, base: str, path: str, data: dict, timeout: float, more: dict) -> dict:
        req = urllib.request.Request(base + path, data=json.dumps(data).encode("utf-8"),
                                     headers={"X-Jarvis": self.where["key"], "Content-Type": "application/json", **more})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)

    def _open_tunnel(self) -> None:
        import socket

        def up() -> bool:
            try:
                socket.create_connection(("127.0.0.1", TUNNEL), 1).close()
                return True
            except OSError:
                return False

        with self._tunnelling:
            if up():
                return
            way = self.where["ssh"]
            self.ssh = subprocess.Popen(
                ["ssh", "-N", "-L", f"127.0.0.1:{TUNNEL}:127.0.0.1:8793", "-i", way["key"], "-o", "BatchMode=yes",
                 "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=20", "-o", "ServerAliveCountMax=3",
                 "-o", "ConnectTimeout=10", way["to"]],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            end = time.time() + 15
            while time.time() < end and self.ssh.poll() is None:
                if up():
                    return
                time.sleep(0.2)
            self.close()
            raise OSError("the cloud cannot be reached, directly or through the tunnel")

    def close(self) -> None:
        if self.ssh is not None and self.ssh.poll() is None:
            self.ssh.terminate()
            try:
                self.ssh.wait(3)
            except subprocess.TimeoutExpired:
                self.ssh.kill()

    def send(self, what: str, data: dict) -> dict:
        out = self.post("/api/do", {"what": what, "data": data, "once": uuid.uuid4().hex})
        if what == "task" and out.get("id"):
            with self._taking:
                self.waiting[str(out["id"])] = str(data["text"])
                self._keep()
                if not any(t["id"] == out["id"] for t in self.tasks):  # shown now; the cloud's own list follows
                    self.tasks = self.tasks + [{"id": out["id"], "text": str(data["text"]), "state": "queued", "mode": "fast",
                                                "steps": [], "count": 0, "answer": "", "short": "", "question": "", "files": [],
                                                "started": 0, "ended": 0, "side": True}]
        return out

    def call(self, wait: float = 0) -> None:
        got = self.post("/api/link", dict(self.mine(self.sent), seen=self.seen, have=self.mark, wait=wait), timeout=12 + wait)
        with self._taking:  # a held call and a quick one can come back together
            self.heard(got)
            self.sent = str(got.get("has", ""))
            if int(got.get("n", 0)) < self.seen:  # the server was set up afresh: its counting starts again
                self.seen = 0
            todo = [r for r in got.get("todo") or [] if r["n"] > self.seen]
            over = [t for t in self.tasks if str(t["id"]) in self.waiting and t["state"] not in OPEN]
            for t in over:
                self.waiting.pop(str(t["id"]))
            if todo or over:
                self.seen = max([self.seen] + [r["n"] for r in todo])  # noted first: after a crash it is skipped, never done twice
                self._keep()
        for row in todo:
            try:
                do(self.engine, row["what"], row["data"])
            except Exception as exc:
                print(f"  [cloud] could not do {row.get('what')}: {type(exc).__name__}: {str(exc)[:120]}")
        for t in over:
            if t["state"] in ("done", "error"):
                self.engine.back_from_cloud(t)

    def _loop(self, each) -> None:
        pause = 2
        while not self.engine.quit.is_set():
            try:
                each()
                if self.error:
                    print("  [cloud] reached again")
                self.error, pause = "", 2
            except Exception as exc:
                if not self.error:
                    print(f"  [cloud] not reached: {type(exc).__name__}: {str(exc)[:100]}")
                self.error = str(exc)[:100] or type(exc).__name__
                self.engine.quit.wait(pause)
                pause = min(pause * 2, 30)

    def watch(self) -> None:
        def news():  # ours, as it happens; a changed step count alone can wait a moment
            self.engine.quit.wait(1.5)
            if not self.error and self.mine(self.sent):
                self.call()
        threading.Thread(target=self._loop, args=(lambda: self.call(HOLD_S),), name="cloud-link", daemon=True).start()
        threading.Thread(target=self._loop, args=(news,), name="cloud-news", daemon=True).start()


_FILLER = re.compile(r"\b(?:uh+|um+|er+m?|hmm+|you know)\b[\s,.]*", re.I)
_THERE = re.compile(r"^\W*(?:(?:hey )?jarvis\W+)?(?:please |can you |could you )?(?:in|on|use) (?:the )?cloud\b[\s,:]*(?:to |and |please )?(?P<a>.+)$|"
                    r"^(?P<b>.+?)[\s,]+(?:in|on) (?:the )?cloud\W*$", re.I | re.S)


def asked_for_cloud(text: str) -> str:
    """The job in "in the cloud, do X" or "do X in the cloud", or ''. Said on the laptop; a question about the cloud, or
    words that point back ("do that in the cloud"), are for the model."""
    from . import tasks
    engine = tasks.ENGINE
    m = _THERE.match(_FILLER.sub("", text or ""))
    if not m or engine is None or engine.link is None or engine.link.here != "laptop":
        return ""
    job = (m["a"] or m["b"]).strip()
    if len(job.split()) < 3 or re.search(r"\b(?:that|this|it|those|these|move|transfer|shift|switch)\b", job, re.I) or re.match(
            r"(?:what|who|why|how|when|where|is|are|does|do you|can i|did)\b", job, re.I) and not m["a"]:
        return ""
    return job


def tool(a: dict) -> str:
    """The `move_task` tool: start a job on the other Jarvis, or move one there."""
    from . import tasks
    engine = tasks.ENGINE
    if engine is None or engine.link is None:
        return "ERROR: the cloud is not connected to this Jarvis yet."
    link = engine.link
    to = str(a.get("to", "")).lower()
    if to not in NAMES:
        return "ERROR[BAD_ARGS]: \"to\" is cloud or laptop."
    rows = [t for t in (engine.public() if to == link.other else link.tasks) if t["state"] in OPEN]
    plans = [g for g in (goals.load() if to == link.other else link.goals) if g["status"] in goals.OPEN]
    rows = [t for t in rows if not t["text"].startswith("Goal: ") and t["text"] != a.get("_asked")]
    # "move that to the cloud" is about what is open, whatever the model wrote as a new job
    moving = (rows or plans) and re.search(r"\b(?:move|transfer|shift|hand|switch|send (?:it|this|that))\b", str(a.get("_asked", "")), re.I)
    if str(a.get("text", "")).strip() and not moving:
        if to == link.here:
            return f"ERROR: this is {NAMES[to]}: do it yourself, or with start_background_task."
        if to == "laptop":  # a job's wish, not the owner's own words: the laptop asks them first
            link.send("propose", {"text": str(a["text"])})
            return "the laptop will ask the user for a yes, then do it" + ("" if link.on() else " (it is off now: when it is back on)")
        from . import mode
        known = link._known(str(a["text"]))
        got = link.send("task", {"text": str(a["text"]), "progress": known, "mode": mode.current(), "skill": mode.skill()})
        return (f"started in the cloud as job cloud-{got.get('id', '')}. Its result is shown and said by itself when it is ready: "
                "tell the user it is started and stop here. Do not do the work yourself, wait for it or check on it.")
    wanted = str(a.get("id", "")).strip()
    found = [("id", t["id"]) for t in rows if str(t["id"]) == wanted] + [("goal", g["id"]) for g in plans if g["id"] == wanted]
    if not wanted and len(rows) + len(plans) == 1:
        found = [("id", rows[0]["id"])] if rows else [("goal", plans[0]["id"])]
    if not found:
        listed = "\n".join([f"{t['id']}: {t['text'][:100]}" for t in rows] + [f"{g['id']}: goal: {g['goal'][:100]}" for g in plans])
        return "ERROR: say which one, by id:\n" + listed if listed else f"ERROR: nothing is open there to move to {NAMES[to]}."
    data = {found[0][0]: found[0][1]}
    if to == link.other:
        link.move(data)
    else:
        link.send("move", data)
    return (f"done: it was handed to {NAMES[to]} and goes on there"
            + ("" if to == "cloud" or link.on() else " when the laptop is on")
            + ". In the list here it now shows as stopped, which is right. Nothing more to do or check.")
