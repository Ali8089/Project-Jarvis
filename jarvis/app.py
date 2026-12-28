"""Jarvis as an app: a local server for the interface (jarvis/ui), opened in its own window.

  python -m jarvis.app            start Jarvis (voice and WhatsApp chat as set in the app) and open the window;
                                  if it is already running, just open the window

Typed tasks, voice and the WhatsApp chat share one queue: one request at a time. The server
listens on this laptop only, and every call needs the app's key. With "Phone" on, the owner's phone reaches it
through Tailscale (see jarvis/phone.py).
"""

import collections
import io
import json
import mimetypes
import os
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import config, phone, plain

PORT = 8793  # its own: 8765 is a common local port, and the safety door blocks whatever uses this one
TITLE = "J.A.R.V.I.S"  # the window's title: safety.py keeps Jarvis from operating its own app
APPROVAL_WAIT = 600
UI = Path(__file__).parent / "ui"


def _settings_file() -> Path:
    return config.ROOT / "tmp" / "app.json"


class Engine:
    """The tasks typed into the app, run one at a time."""

    def __init__(self, ask=None):
        self.ask = ask  # brain.ask (tests pass their own)
        self.tasks = collections.OrderedDict()
        self.history: list = []
        self.chat_history: list = []
        self.lock = threading.Lock()  # one request at a time, whoever is running the queue
        self.voice = None  # the voice loop's thread, when it is on
        self.chat = None   # the chat watcher's stop event, when it is on
        self.quit = threading.Event()
        self._n = 0
        self.url = ""  # the app window's address, to bring it up when a reminder is due
        self.phone = False  # the owner's phone may reach the app
        self.ready = True   # False while the models are still loading

    # -------------------------------------------------------------- tasks
    def add(self, text: str) -> dict:
        from . import mode
        self._n += 1
        task = {"id": self._n, "text": text[:2000], "state": "queued", "mode": mode.current(), "steps": [],
                "count": 0, "answer": "", "short": "", "question": "", "files": [], "started": 0, "ended": 0,
                "_cancel": threading.Event(), "_reply": threading.Event(), "_yes": False}
        self.tasks[task["id"]] = task
        while len(self.tasks) > 40 and next(iter(self.tasks.values()))["state"] not in ("queued", "running", "approval"):
            self.tasks.popitem(last=False)
        return task

    def reminder(self, row: dict) -> None:
        """A due reminder is shown (and said, with voice on); a scheduled task joins the queue."""
        if row["run"]:
            self.add(row["text"])
        else:
            from . import tasks
            task = self.add("Reminder: " + row["text"])
            task.update(state="done", answer="Reminder: " + row["text"], ended=time.time())
            if self.voice is not None:
                tasks.ANNOUNCE.put("Reminder: " + row["text"])
        window(self.url) if self.url else None

    def stop(self, task_id: int) -> None:
        task = self.tasks.get(task_id)
        if not task or task["state"] not in ("queued", "running", "approval"):
            return
        task["_cancel"].set()
        task["_yes"] = False
        task["_reply"].set()  # a pending question counts as "no"
        if task["state"] == "queued":
            task.update(state="stopped", ended=time.time())

    def answer(self, task_id: int, yes: bool) -> None:
        task = self.tasks.get(task_id)
        if task and task["state"] == "approval":
            task["_yes"] = bool(yes)
            task["_reply"].set()

    def open_file(self, task_id: int, n: int) -> bool:
        """Only a file that task made, by its number: never a path from the page."""
        files = self.tasks.get(task_id, {}).get("files", [])
        if not 0 <= n < len(files) or not os.path.isfile(files[n]):
            return False
        os.startfile(files[n])
        return True

    def feedback(self, task_id: int, good: bool, comment: str = "") -> None:
        """The owner's thumbs on a finished task: it becomes (or overrides) that task's lesson."""
        from . import lessons

        task = self.tasks.get(task_id)
        if task and task["state"] not in ("queued", "running", "approval"):
            lessons.feedback(task["text"], good, comment)
            task["rated"] = "up" if good else "down"

    def public(self) -> list:
        return [{**{k: v for k, v in t.items() if not k.startswith("_")},
                 "files": [os.path.basename(f) for f in t["files"]]} for t in list(self.tasks.values())]

    def run_next(self) -> bool:
        """Run one waiting request (chat first, then the app's). True if something ran."""
        if not self.lock.acquire(blocking=False):
            return False
        try:
            if self.chat is not None:
                from . import wa_chat
                m = wa_chat.next_request()
                if m is not None:
                    print(f"  [whatsapp] you> {m.get('text', '')[:160]}")
                    print(f"  [whatsapp] {wa_chat.handle(m, self.chat_history)[:160]}")
                    return True
                if wa_chat.busy():  # a long job from the chat is still running
                    return False
            task = next((t for t in list(self.tasks.values()) if t["state"] == "queued"), None)
            if task is None:
                return False
            self.run(task)
            return True
        finally:
            self.lock.release()

    def run(self, task: dict) -> None:
        from . import brain, cancel, docbuilder, web

        def on_event(kind, detail):
            if kind in ("tool", "background") and str(detail).strip():
                task["count"] += 1
                line = plain.step(detail)
                if line and line != (task["steps"] or [""])[-1]:
                    task["steps"] = (task["steps"] + [line])[-8:]

        def confirm(question: str) -> bool:
            if task["_cancel"].is_set():
                return False
            task["_reply"].clear()
            task.update(state="approval", question=str(question)[:600])
            answered = task["_reply"].wait(APPROVAL_WAIT)
            task.update(state="running", question="")
            return answered and task["_yes"]

        task.update(state="running", started=time.time())
        cancel.use(task["_cancel"])
        docbuilder.take_made()
        self.history.append({"role": "user", "content": task["text"]})
        state = "done"
        try:
            answer = (self.ask or brain.ask)(self.history, on_event=on_event, confirm=confirm, voice=False, mode=task["mode"])
        except Exception as exc:
            answer, state = f"Something went wrong: {str(exc)[:200]}", "error"
        finally:
            cancel.use(None)
            web.release()  # Ego's control goes back to the owner between requests
        self.history.append({"role": "assistant", "content": answer or ""})
        del self.history[:-24]
        task["files"] = [f for f in docbuilder.take_made() if os.path.isfile(f)]
        short = ""
        if state == "done" and answer and not task["_cancel"].is_set():
            short = plain.brief(task["text"], answer)  # what is shown first and said aloud
        task.update(state="stopped" if task["_cancel"].is_set() else state, answer=answer or "", short=short,
                    ended=time.time())

    # -------------------------------------------------------------- voice and chat
    def settings(self) -> dict:
        try:
            saved = json.loads(_settings_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = {}
        return {"voice": bool(saved.get("voice", True)), "chat": bool(saved.get("chat", True)),
                "phone": bool(saved.get("phone", False))}

    def set_voice(self, on: bool) -> None:
        from . import voice
        if on and self.voice is None:
            voice.STOP.clear()
            voice.EXTRA_WORK = self.run_next

            def listen():
                from . import desktop
                desktop.init_thread()
                try:
                    voice.run()
                except Exception as exc:
                    print(f"  [app] voice stopped: {exc!r}")
                finally:
                    self.voice = None
            self.voice = threading.Thread(target=listen, name="voice", daemon=True)
            self.voice.start()
        elif not on and self.voice is not None:
            voice.STOP.set()

    def set_chat(self, on: bool) -> None:
        from . import voice, wa_chat
        voice.CHAT = on
        if on and self.chat is None and config.WHATSAPP_SELF:
            self.chat = wa_chat.start()
        elif not on and self.chat is not None:
            self.chat.set()
            self.chat = None

    def apply(self, changes: dict) -> None:
        from . import mode
        if changes.get("mode") in ("fast", "work"):
            mode.set_session(changes["mode"])
        saved = self.settings()
        if "phone" in changes:
            saved["phone"] = self.phone = bool(changes["phone"])
        for key, turn in (("chat", self.set_chat), ("voice", self.set_voice)):
            if key in changes:
                saved[key] = bool(changes[key])
                turn(saved[key])
        _settings_file().parent.mkdir(exist_ok=True)
        _settings_file().write_text(json.dumps(saved), encoding="utf-8")

    def work(self) -> None:
        """Runs the queue while the voice loop is off (when it is on, it runs the queue itself)."""
        from . import desktop
        desktop.init_thread()
        awake = False
        while not self.quit.is_set():
            if awake != self.phone:  # this thread lives as long as the app, so the request to stay awake holds
                awake = self.phone
                phone.keep_awake(awake)
            ran = False
            if self.voice is None:
                try:
                    ran = self.run_next()
                except Exception as exc:
                    print(f"  [app] {exc!r}")
            if not ran:
                time.sleep(0.4)

    def state(self) -> dict:
        from . import connections, mode, workers
        return {"workers": workers.recent(), "mode": mode.current(), "voice": self.voice is not None, "chat": self.chat is not None,
                "tasks": self.public(), "ready": self.ready, "connections": connections.status(self.chat is not None)}


def heard(body: bytes) -> str:
    """The words in a recording from the phone (16 kHz mono WAV), heard the way the laptop's microphone is."""
    import numpy as np
    from . import voice

    with wave.open(io.BytesIO(body)) as clip:
        if (clip.getframerate(), clip.getnchannels(), clip.getsampwidth()) != (16000, 1, 2):
            raise ValueError("not a 16 kHz mono recording")
        audio = np.frombuffer(clip.readframes(clip.getnframes()), dtype=np.int16)
    text = voice.transcribe(audio)
    return "" if voice._is_junk(text) else text  # noise is not a request


def spoken(text: str) -> bytes:
    """The text in Jarvis's own voice, as WAV, for the phone to play."""
    from . import voice

    samples, rate = voice.synth(plain.tidy(text)[:700])
    out = io.BytesIO()
    with wave.open(out, "wb") as clip:
        clip.setnchannels(1)
        clip.setsampwidth(2)
        clip.setframerate(rate)
        clip.writeframes(samples.tobytes())
    return out.getvalue()


def make_server(engine: Engine, key: str, port: int = PORT, open_window=None) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, code: int, body=b"", kind: str = "application/json") -> None:
            if not isinstance(body, bytes):
                body = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(body)

        def here(self) -> bool:
            """A request made on this laptop (one Tailscale passed on from another device says where from)."""
            if self.headers.get("X-Forwarded-For"):
                return False
            host = self.headers.get("Host", "")
            return host in (f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}")

        def local(self) -> bool:
            # another site's page must not reach this by pointing its own name at 127.0.0.1; the phone comes
            # through Tailscale, under the laptop's own .ts.net name, and only while "Phone" is on
            return self.here() or (engine.phone and self.headers.get("Host", "").split(":")[0].endswith(".ts.net"))

        def keyed(self) -> bool:
            return secrets.compare_digest(self.headers.get("X-Jarvis", ""), key)

        def do_GET(self):
            path = self.path.split("?")[0]
            if not self.local():
                return self.send(403)
            if path == "/":
                return self.send(200, (UI / "index.html").read_bytes(), "text/html; charset=utf-8")
            if path in ("/font-regular.ttf", "/font-bold.ttf") and (UI / path[1:]).is_file():
                return self.send(200, (UI / path[1:]).read_bytes(), "font/ttf")
            if path in ("/manifest.webmanifest", "/icon-192.png", "/icon-512.png"):  # no data in these
                kind = {"/manifest.webmanifest": "application/manifest+json", "/sw.js": "text/javascript"}.get(path, "image/png")
                return self.send(200, (UI / path[1:]).read_bytes(), kind)
            if not self.keyed():
                return self.send(403) if path.startswith("/api/") else self.send(404)
            if path == "/api/state":
                return self.send(200, engine.state())
            if path == "/api/phone":
                if not self.here():  # the pairing code is shown on the laptop only
                    return self.send(403)
                found = phone.look(self.server.server_port) if engine.phone else {"state": "off", "url": ""}
                link = f"{found['url']}/#k={key}" if found["url"] else ""
                return self.send(200, dict(found, on=engine.phone, link=link, qr=phone.qr_svg(link) if link else ""))
            if path == "/api/file":  # a finished file, for the phone to save
                try:
                    q = dict(urllib.parse.parse_qsl(self.path.partition("?")[2]))
                    name = engine.tasks[int(q["id"])]["files"][int(q["n"])]
                    return self.send(200, Path(name).read_bytes(), mimetypes.guess_type(name)[0] or "application/octet-stream")
                except (KeyError, ValueError, IndexError, OSError):
                    return self.send(404)
            return self.send(404)

        def do_POST(self):
            # read the body even when refusing: closing on unread data drops the reply on Windows
            most = 1_500_000 if self.path == "/api/voice" and self.keyed() else 20000  # half a minute of speech
            body = self.rfile.read(min(int(self.headers.get("Content-Length") or 0), most))
            if not self.local():
                return self.send(403)
            if not self.here() and self.path in ("/open", "/api/quit", "/api/open"):
                return self.send(403)  # these act on the laptop's own screen, or turn Jarvis off
            if self.path == "/open":  # opens the window on this laptop; nothing is returned
                if open_window:
                    open_window()
                return self.send(200, {})
            if not self.keyed():
                return self.send(403)
            try:
                if self.path == "/api/voice":
                    try:
                        return self.send(200, {"text": heard(body)})
                    except Exception as exc:
                        print(f"  [app] could not hear the phone: {exc!r}")
                        return self.send(400)
                data = json.loads(body or b"{}")
                if self.path == "/api/speak":
                    try:
                        return self.send(200, spoken(str(data.get("text", ""))), "audio/wav")
                    except Exception as exc:
                        print(f"  [app] could not speak for the phone: {exc!r}")
                        return self.send(500)
                if self.path == "/api/task":
                    text = str(data.get("text", "")).strip()
                    if not text:
                        return self.send(400)
                    return self.send(200, {"id": engine.add(text)["id"]})
                elif self.path == "/api/stop":
                    engine.stop(int(data["id"]))
                elif self.path == "/api/answer":
                    engine.answer(int(data["id"]), data.get("yes") is True)
                elif self.path == "/api/feedback":
                    engine.feedback(int(data["id"]), data.get("good") is True, str(data.get("comment", ""))[:300])
                elif self.path == "/api/open":
                    engine.open_file(int(data["id"]), int(data["n"]))
                elif self.path == "/api/settings":
                    if not self.here():
                        data.pop("phone", None)
                    engine.apply(data)
                elif self.path == "/api/quit":
                    engine.quit.set()
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
                else:
                    return self.send(404)
            except (ValueError, KeyError, TypeError):
                return self.send(400)
            return self.send(200, {})

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def warm(phone_on: bool = False) -> None:
    """Load what the first request would otherwise wait for (the memory model took 17 s on this laptop)."""
    from . import brain, memory
    steps = [lambda: memory.recall_text("warm up"), brain._client]
    if phone_on:
        steps.append(lambda: spoken("Ready."))  # the voice the phone plays (the first use took 6 s)
    for step in steps:
        try:
            step()
        except Exception as exc:
            print(f"  [app] warm-up: {exc!r}")


def window(url: str) -> None:
    """The interface in its own window (Edge's app mode, with its own profile: nothing of the user's browser)."""
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
        exe = Path(base or "") / "Microsoft" / "Edge" / "Application" / "msedge.exe"
        if exe.is_file():
            subprocess.Popen([str(exe), f"--app={url}", f"--user-data-dir={config.ROOT / 'tmp' / 'app_window'}",
                              "--window-size=1280,820", "--no-first-run", "--no-default-browser-check"])
            return
    import webbrowser
    webbrowser.open(url)


def no_console_windows() -> None:
    """Started from the icon there is no console, and each console program Jarvis runs (PowerShell,
    node) would flash its own black window."""
    start = subprocess.Popen.__init__

    def quiet(self, *args, **kwargs):
        flags = kwargs.get("creationflags", 0)
        if not flags & subprocess.CREATE_NEW_CONSOLE:
            kwargs["creationflags"] = flags | subprocess.CREATE_NO_WINDOW
        start(self, *args, **kwargs)
    subprocess.Popen.__init__ = quiet


def main() -> None:
    try:  # already running: just show its window
        urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{PORT}/open", method="POST"), timeout=3)
        return
    except OSError:
        pass
    if sys.stdout is None or not sys.stdout.isatty():  # started from the icon: no console to print to
        (config.ROOT / "tmp").mkdir(exist_ok=True)
        sys.stdout = sys.stderr = open(config.ROOT / "tmp" / "app.log", "a", encoding="utf-8", buffering=1)
        no_console_windows()
    from . import desktop
    desktop.init_thread()
    key = phone.key()
    url = f"http://127.0.0.1:{PORT}/#k={key}"
    engine = Engine()
    engine.url = url
    server = make_server(engine, key, open_window=lambda: window(url))
    threading.Thread(target=engine.work, name="app-tasks", daemon=True).start()
    from . import reminders
    reminders.start(engine.reminder)
    saved = engine.settings()
    engine.phone = saved["phone"]
    engine.ready = False
    threading.Thread(target=lambda: (warm(engine.phone), setattr(engine, "ready", True)), name="warm-up", daemon=True).start()
    engine.set_chat(saved["chat"])
    engine.set_voice(saved["voice"])
    window(url)
    print(f"  [app] Jarvis is running ({time.strftime('%Y-%m-%d %H:%M')})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        engine.quit.set()
        engine.set_voice(False)
        if engine.chat is not None:
            from . import wa_chat
            engine.set_chat(False)
            time.sleep(1.5)
            wa_chat._leave()  # WhatsApp goes back where the user had it


if __name__ == "__main__":
    main()
