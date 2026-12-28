"""Jarvis's front door for your phone (and your laptop's browser).

    python server.py

It serves one page (jarvis/web/index.html) and a small JSON API:

    POST /api/ask       {"text": "...", "session": "abc"}  -> {"job": "ab12cd34"}
    GET  /api/job/<id>                                      -> {"done", "answer", "events", "pending"}
    POST /api/confirm   {"job": "ab12cd34", "allow": true}
    GET  /api/notify                                        -> [{"ts", "text"}, ...]

Auth: a token is required (?t=... in the URL or an X-Token header). On first
run one is created and saved in .token; the server prints the URL to open.

Each ask runs in its own worker thread, so the server stays responsive.
When the safety probe wants your approval, the worker pauses on an Event
until the page posts allow/deny. That is the "important calls are routed
to me" rule, made real.

Scheduled tasks (P4): a background thread reads schedule.json next to this
file, e.g. [{"at": "08:00", "prompt": "Give me my morning briefing"}] and runs
them; results arrive as notifications.
"""

import json
import os
import secrets
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import brain, cancel, config, desktop

HOST = os.environ.get("JARVIS_HOST", "0.0.0.0")
PORT = int(os.environ.get("JARVIS_PORT", "8765"))
WEB = Path(__file__).resolve().parent / "web"
TOKEN_FILE = config.ROOT / ".token"
SCHEDULE_FILE = config.ROOT / "schedule.json"


def _load_token() -> str:
    env = os.environ.get("JARVIS_TOKEN", "").strip()
    if env:
        return env
    if TOKEN_FILE.exists():
        saved = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if saved:
            return saved
    token = secrets.token_urlsafe(12)
    TOKEN_FILE.write_text(token, encoding="utf-8")
    return token


TOKEN = _load_token()

# ---------------------------------------------------------------- jobs

JOBS: dict = {}
SESSIONS: dict = {}       # session id -> conversation history
NOTIFY: list = []         # notifications waiting for the phone to pick up
_SESSION_LOCKS: dict = {}  # session id -> lock: one job at a time per history
_LOCK = threading.Lock()


class Job:
    def __init__(self, text: str, session: str):
        self.id = uuid.uuid4().hex[:8]
        self.text = text
        self.session = session
        self.events: list = []
        self.answer = None
        self.done = False
        self.pending = None          # confirmation question, if any
        self._gate = threading.Event()
        self._decision = False

    # called from the worker thread by the safety probe
    def confirm(self, prompt: str) -> bool:
        self.pending = prompt
        self._decision = False  # no answer in time is a no
        self._gate.clear()
        self._gate.wait(timeout=300)
        self.pending = None
        return self._decision

    # called from the HTTP thread when the user taps Allow / Deny
    def decide(self, allow: bool) -> None:
        self._decision = bool(allow)
        self._gate.set()

    def run(self) -> None:
        desktop.init_thread()
        brain._REQUEST.session = self.session  # approvals stay within one session
        cancel.use(threading.Event())  # its own: not the foreground request's
        with _LOCK:
            history = SESSIONS.setdefault(self.session, [])
            turn = _SESSION_LOCKS.setdefault(self.session, threading.Lock())

        def on_event(kind: str, detail: str) -> None:
            self.events.append({"kind": kind, "detail": detail})

        with turn:
            history.append({"role": "user", "content": self.text})
            try:
                self.answer = brain.ask(history, on_event=on_event, confirm=self.confirm)
            except Exception as exc:
                self.answer = f"ERROR: {exc}"
        self.done = True

    def snapshot(self) -> dict:
        return {
            "id": self.id,
            "done": self.done,
            "answer": self.answer,
            "events": self.events[-40:],
            "pending": self.pending,
        }


def start_job(text: str, session: str, notify: bool = False) -> Job:
    job = Job(text, session)
    JOBS[job.id] = job
    if notify:
        # when it finishes, push the answer to the phone as a notification
        def wait_and_push():
            while not job.done:
                time.sleep(0.5)
            with _LOCK:
                NOTIFY.append({"ts": time.time(), "text": job.answer or ""})
        threading.Thread(target=wait_and_push, daemon=True).start()
    threading.Thread(target=job.run, daemon=True).start()
    return job


# ---------------------------------------------------------------- scheduler (P4)

_fired: dict = {}


def _scheduler_loop() -> None:
    """Every 20 s, check schedule.json for tasks whose time has come."""
    while True:
        try:
            if SCHEDULE_FILE.exists():
                items = json.loads(SCHEDULE_FILE.read_text(encoding="utf-8"))
                now = time.localtime()
                hhmm = time.strftime("%H:%M", now)
                today = time.strftime("%Y-%m-%d", now)
                weekday = now.tm_wday < 5
                for i, item in enumerate(items):
                    at = str(item.get("at", "")).strip()
                    if at != hhmm:
                        continue
                    if item.get("days") == "weekdays" and not weekday:
                        continue
                    key = f"{i}:{today}:{at}"
                    if key in _fired:
                        continue
                    _fired[key] = True
                    start_job(str(item.get("prompt", "")), session="scheduler", notify=True)
        except Exception:
            pass
        time.sleep(20)


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:  # keep the console quiet
        pass

    def _send(self, code: int, body, ctype: str = "application/json") -> None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _authed(self) -> bool:
        q = parse_qs(urlparse(self.path).query)
        return q.get("t", [""])[0] == TOKEN or self.headers.get("X-Token") == TOKEN

    def _json_body(self) -> dict:
        n = int(self.headers.get("Content-Length", 0) or 0)
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return {}

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            page = WEB / "index.html"
            if not page.exists():
                self._send(404, b"missing web/index.html", "text/plain")
                return
            self._send(200, page.read_bytes(), "text/html; charset=utf-8")
            return
        if not self._authed():
            self._send(401, {"error": "bad or missing token"})
            return
        if path.startswith("/api/job/"):
            job = JOBS.get(path.rsplit("/", 1)[-1])
            if job is None:
                self._send(404, {"error": "no such job"})
            else:
                self._send(200, job.snapshot())
            return
        if path == "/api/notify":
            with _LOCK:
                items = list(NOTIFY)
                NOTIFY.clear()
            self._send(200, items)
            return
        if path == "/api/health":
            self._send(200, {"ok": True, "jobs": len(JOBS)})
            return
        self._send(404, {"error": "not found"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if not self._authed():
            self._send(401, {"error": "bad or missing token"})
            return
        body = self._json_body()
        if path == "/api/ask":
            text = str(body.get("text", "")).strip()
            if not text:
                self._send(400, {"error": "empty text"})
                return
            job = start_job(text, str(body.get("session") or "default"))
            self._send(200, {"job": job.id})
            return
        if path == "/api/confirm":
            job = JOBS.get(str(body.get("job", "")))
            if job is None:
                self._send(404, {"error": "no such job"})
                return
            job.decide(bool(body.get("allow")))
            self._send(200, {"ok": True})
            return
        self._send(404, {"error": "not found"})


def main() -> None:
    threading.Thread(target=_scheduler_loop, daemon=True).start()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Jarvis is up. Open this on your phone (same Wi-Fi):")
    print(f"  http://<this-pc-ip>:{PORT}/?t={TOKEN}")
    print(f"  http://127.0.0.1:{PORT}/?t={TOKEN}")
    print("Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")


if __name__ == "__main__":
    main()
