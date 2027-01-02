"""The app's server and task queue, with a stand-in brain: no model, microphone or WhatsApp.

  python test_app.py          run the checks
  python test_app.py --show   serve the interface with the stand-in brain (to look at it)
"""

import json
import sys
import threading
import time
import urllib.error
import urllib.request

import _test_isolation  # noqa: F401  (never write the owner's real stores)
from jarvis import app, cancel, safety

PASS = FAIL = 0


def check(name, ok, detail=""):
    global PASS, FAIL
    PASS, FAIL = PASS + bool(ok), FAIL + (not ok)
    if not ok:
        print(f"  FAIL {name}  {detail}")


def fake_ask(history, on_event=None, confirm=None, **_):
    text = history[-1]["content"]
    for step in ("web_search electric cars", "read_file notes.txt", "write_document report"):
        on_event("tool", step)
        for _i in range(12 if "--show" in sys.argv else 1):
            if cancel.requested():
                return "Stopped."
            time.sleep(0.1)
    if "send" in text:
        return "Sent." if confirm("Send report.pdf to your WhatsApp?") else "Not sent."
    if "break" in text:
        raise RuntimeError("boom")
    return f"Done: {text}"


engine = app.Engine(ask=fake_ask)
KEY = "test-key"
opened = []
server = app.make_server(engine, KEY, port=app.PORT if "--show" in sys.argv else 0, open_window=lambda: opened.append(1))
base = f"http://127.0.0.1:{server.server_port}"
threading.Thread(target=server.serve_forever, daemon=True).start()
threading.Thread(target=engine.work, daemon=True).start()

if "--show" in sys.argv:
    KEY_URL = f"{base}/#k={KEY}"
    print(KEY_URL, flush=True)
    time.sleep(600)
    sys.exit()


def call(path, data=None, key=KEY, headers=None):
    req = urllib.request.Request(base + path, data=None if data is None else json.dumps(data).encode(),
                                 headers={"X-Jarvis": key, **(headers or {})}, method="GET" if data is None else "POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            body = r.read()
            return r.status, json.loads(body) if "json" in r.headers["Content-Type"] else body.decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, None


def wait(state, task_id, seconds=5):
    end = time.time() + seconds
    while time.time() < end and engine.tasks[task_id]["state"] != state:
        time.sleep(0.05)
    return engine.tasks[task_id]


check("the interface is served", "J.A.R.V.I.S" in call("/")[1])
check("no key, no state", call("/api/state", key="")[0] == 403)
check("a wrong key cannot add a task", call("/api/task", {"text": "x"}, key="nope")[0] == 403 and not engine.tasks)
check("another site's name pointed at this laptop is refused", call("/", headers={"Host": "evil.example:8765"})[0] == 403)
check("an empty task is refused", call("/api/task", {"text": "  "})[0] == 400)

call("/api/task", {"text": "make a report"})
t = wait("done", 1)
check("a task runs and keeps its steps and answer", t["answer"] == "Done: make a report" and t["count"] == 3, str(t["answer"]))
check("the state holds no internal objects", call("/api/state")[1]["tasks"][0]["text"] == "make a report")

call("/api/task", {"text": "send it"})
t = wait("approval", 2)
check("an approval waits for the user", t["question"].startswith("Send report.pdf"), t["state"])
call("/api/answer", {"id": 2, "yes": "yes"})
check("only a real yes approves", wait("done", 2)["answer"] == "Not sent.")
call("/api/task", {"text": "send it"})
wait("approval", 3)
call("/api/answer", {"id": 3, "yes": True})
check("a yes approves", wait("done", 3)["answer"] == "Sent.")
call("/api/task", {"text": "send it"})
wait("approval", 4)
call("/api/stop", {"id": 4})
check("stop at a question means no", wait("stopped", 4)["answer"] == "Not sent.")

call("/api/task", {"text": "first"})
call("/api/task", {"text": "second"})
call("/api/stop", {"id": 6})
wait("done", 5)
time.sleep(0.6)
check("a queued task can be removed and never runs", engine.tasks[6]["state"] == "stopped" and not engine.tasks[6]["steps"])
call("/api/task", {"text": "break"})
check("a crash is reported on the task", wait("error", 7)["answer"].startswith("Something went wrong"))
check("...and the next task still runs", call("/api/task", {"text": "after"})[0] == 200 and wait("done", 8)["answer"])
check("only a task's own files open", engine.open_file(8, 0) is False and engine.open_file(99, 0) is False)
check("opening the window needs no key and returns nothing", call("/open", {}, key="")[1] == {} and opened == [1])

# Jarvis must not operate its own app (it could approve its own requests)
for name, args in [("run_plan", {"window": "J.A.R.V.I.S", "steps": [{"do": "invoke", "target": "Approve"}]}),
                   ("run_plan", {"window": "Notepad", "steps": [{"do": "click_screen", "window": "J.A.R.V.I.S"}]}),
                   ("cua_run_code", {"code": "await cua.window('J.A.R.V.I.S').click('Approve')"}),
                   ("run_command", {"command": f"Invoke-RestMethod http://127.0.0.1:{app.PORT}/api/answer"}),
                   ("run_browser_plan", {"steps": [{"do": "open", "url": f"http://localhost:{app.PORT}/"}]})]:
    check(f"its own app is off limits to {name}", safety.probe(name, args, "approve it in the app")[0] == "block", str(args))
check("other windows are not affected, even with Jarvis in their title",
      not any(safety._app_door("run_plan", {"window": w, "steps": []}) for w in ("Notepad", "J.A.R.V.I.S ai (Community) - Figma")))

# the phone: reached through Tailscale under the laptop's .ts.net name, only while switched on
import tempfile
from pathlib import Path
from jarvis import connections, phone

app._settings_file = lambda: Path(tempfile.gettempdir()) / "jarvis-test-app.json"
away = {"Host": "laptop.tail1234.ts.net"}
check("phone off: the .ts.net name is refused", call("/api/state", headers=away)[0] == 403)
engine.phone = True
check("phone on: a paired phone gets the state", call("/api/state", headers=away)[0] == 200)
from datetime import datetime, timedelta
from jarvis import reminders
soon = (datetime.now() + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M")
reminders.add("phone check", soon, where="phone")
reminders.add("for the laptop", soon)
reminders.add("a scheduled job", soon, run=True)
sent = call("/api/reminders", headers=away)[1]
check("a paired phone gets the reminders meant for it, not the laptop's or its jobs",
      [r["text"] for r in sent] == ["phone check"]
      and sent[0]["at"] == int(datetime.strptime(soon, "%Y-%m-%d %H:%M").timestamp() * 1000), sent)
check("an unpaired one gets no reminders", call("/api/reminders", key="nope", headers=away)[0] == 403)
check("an unpaired one does not", call("/api/state", key="nope", headers=away)[0] == 403)
check("a phone can give a task", call("/api/task", {"text": "from the phone"}, headers=away)[0] == 200)
for path in ("/api/quit", "/api/open", "/open"):
    check(f"a phone may not use {path}", call(path, {"id": 1, "n": 0}, headers=away)[0] == 403)
call("/api/settings", {"phone": False}, headers=away)
check("a phone cannot switch phone access itself", engine.phone is True)
check("the pairing code is never sent to the phone", call("/api/phone", headers=away)[0] == 403)
check("the install files are served without a key",
      all(call(p, key="", headers=away)[0] == 200 for p in ("/icon-192.png",)) and call("/manifest.webmanifest", key="")[0] == 200)
check("a forwarded request never counts as the laptop, whatever name it gives",
      call("/api/quit", {}, headers={"X-Forwarded-For": "100.64.0.2"})[0] == 403 and not engine.quit.is_set())
check("another .ts.net look-alike is refused", call("/api/state", headers={"Host": "laptop.ts.net.evil.com"})[0] == 403)
made = Path(tempfile.gettempdir()) / "jarvis-test-report.txt"
made.write_text("the report", encoding="utf-8")
next(iter(engine.tasks.values()))["files"] = [str(made)]
status, body = call("/api/file?id=1&n=0", headers=away)
check("a phone can save a finished file", status == 200 and body == "the report", (status, body))
check("only files a task made", call("/api/file?id=1&n=5", headers=away)[0] == 404 and call("/api/file?id=1&n=0", key="x")[0] == 403)
made.unlink()
engine.phone = False

import io as _io
import wave as _wave

import numpy as _np

from jarvis import voice

voice.transcribe = lambda audio: f"heard {len(audio)} samples"
voice.synth = lambda text: (_np.zeros(100, dtype=_np.int16), 22050)


def raw(path, body, key=KEY):
    req = urllib.request.Request(base + path, data=body, headers={"X-Jarvis": key}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""


clip = _io.BytesIO()
with _wave.open(clip, "wb") as w:
    w.setnchannels(1)
    w.setsampwidth(2)
    w.setframerate(16000)
    w.writeframes(bytes(200_000))
status, body = raw("/api/voice", clip.getvalue())
check("a recording from the phone is heard", status == 200 and json.loads(body)["text"] == "heard 100000 samples", (status, body[:80]))
check("a recording needs the key", raw("/api/voice", clip.getvalue(), key="x")[0] == 403)
check("something that is not a recording is refused", raw("/api/voice", b"hello")[0] == 400)
status, body = raw("/api/speak", json.dumps({"text": "hi"}).encode())
check("a reply is turned into sound", status == 200 and body[:4] == b"RIFF", status)
check("a task's number comes back to the phone", call("/api/task", {"text": "hello"})[1]["id"] > 0)

from jarvis import plain, wa_chat

check("a step is a plain sentence", plain.step("web_search {'query': 'top Bollywood films'}  [safe]")
      == "Searching the web for \u201ctop Bollywood films\u201d", plain.step("web_search {'query': 'x'}  [safe]"))
check("no step shows code", all("{" not in plain.step(f"{t} {{'code': 'rm()'}}  [careful]")
                                 for t in ("cua_run_code", "run_command", "excel__read_range", "something_new")))
check("a sentence Jarvis said stays as it is", plain.step("Still looking, one moment.") == "Still looking, one moment.")
long = "**Done.**\n- **File:** `C:\\Users\\x\\Documents\\Jarvis\\Top 3 Films.pdf`"
check("a path becomes the file's name, without markdown",
      plain.tidy(long) == "Done.\n- File: Top 3 Films.pdf", repr(plain.tidy(long)))
asked = []
wa_chat._llm = lambda prompt, max_tokens=160: asked.append(prompt) or "I made the summary; it is ready for you."
check("a short answer is said as it is", plain.brief("time?", "It is nine.") == "" and not asked)
check("a long one is told briefly", plain.brief("films", long) == "I made the summary; it is ready for you.")
wa_chat._llm = lambda prompt, max_tokens=160: ""
check("with no model, the first sentences, still without the path",
      "C:" not in plain.brief("films", long) and plain.brief("films", long))

phone.KEY_FILE = Path(tempfile.mkdtemp()) / "app.key"
first = phone.key()
check("the key stays the same between starts", len(first) >= 30 and phone.key() == first)
rows = {r["name"]: r for r in connections.status(False)}
check("every connection is listed with a plain state",
      len(rows) == 8 and all(r["state"] in ("on", "off", "problem", "restart") and r["detail"] for r in rows.values()), rows)
check("outside servers are off in tests", rows["Telegram"]["state"] != "on" and rows["Microsoft 365"]["state"] != "on")
check("the app's address for the phone and its key are off limits to Jarvis",
      safety.probe("run_command", {"command": "curl https://laptop.tail1.ts.net/api/answer"}, "")[0] == "block"
      and safety.probe("run_command", {"command": "type $HOME\\.jarvis-tokens\\app.key"}, "")[0] == "block")

server.shutdown()
print(f"APP: {PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
