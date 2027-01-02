"""Background mode: one tab per task, pending approvals, queued announcements.

The browser, the model and the speaker are stubbed; nothing real runs.
python test_background.py
"""
import collections
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

import _test_isolation  # noqa: F401  (never write the owner's real stores)
os.environ["JARVIS_EGO"] = "0"  # these checks cover the shared headless-Chrome path (Ego gives each task its own space)
from jarvis import brain, tasks, voice, web

failed = []
passed = 0


def check(name, ok, detail=""):
    global passed
    if ok:
        passed += 1
    else:
        failed.append(f"{name}  {detail}")


tmp = Path(tempfile.mkdtemp(prefix="jarvis-bg-test-"))
tasks.DIR = tmp / "tasks"


def wait(task_id):
    for _ in range(400):
        if task_id not in tasks._EVENTS:
            break
        time.sleep(0.05)
    time.sleep(0.1)  # the notification follows the saved state
    return tasks.load(task_id)


# ---------------------------------------------------------------- one tab per task
calls = []  # (thread, tool, tab active when the call ran)
tabs = []  # every tab made, in all the browsers
browsers = collections.defaultdict(lambda: {"tabs": [], "active": None})  # one browser per running job's slot


def fake_call(tool, args=None, timeout=None):
    args = args or {}
    here = browsers[web._state("slot")]
    if tool == "agent_browser_tab_new":
        tabs.append(f"t{len(tabs) + 1}")
        here["tabs"].append(tabs[-1])
        here["active"] = tabs[-1]
    elif tool == "agent_browser_tab_switch":
        here["active"] = args["tab"]
    calls.append((threading.current_thread().name, tool, args.get("tab", here["active"])))
    time.sleep(0.01)  # room for the other task to cut in
    if tool == "agent_browser_tab_list":
        return json.dumps({"data": {"tabs": [{"tabId": t, "active": t == here["active"]} for t in here["tabs"]]}})
    return ""


running = {"now": 0, "most": 0}
_guard = threading.Lock()


def fake_ask(history, **kw):
    with _guard:
        running["now"] += 1
        running["most"] = max(running["most"], running["now"])
    time.sleep(0.2)  # give the other task a chance to (wrongly) start
    for _ in range(2):
        web.run([{"do": "press", "keys": "a"}, {"do": "press", "keys": "b"}, {"do": "press", "keys": "c"}])
    web.read()
    with _guard:
        running["now"] -= 1
    return "Done reading."


saved = brain.ask, web._call, web.title_url, web.page_state
brain.ask, web._call = fake_ask, fake_call
web.title_url = lambda: ("", "")
web.page_state = lambda *a, **k: ""
try:
    ids = [tasks.start("one"), tasks.start("two")]
    states = [wait(i) for i in ids]
finally:
    brain.ask, web._call, web.title_url, web.page_state = saved

check("both tasks finished", [s["status"] for s in states] == ["done", "done"], str(states))
own = {}
for thread, tool, tab in calls:
    if tool == "agent_browser_tab_new":
        own[thread] = tab
check("each task opened one tab of its own",
      len(own) == 2 and len(set(own.values())) == 2 and len(tabs) == 2, f"{own} {tabs}")
steps = [(t, tab) for t, tool, tab in calls if tool in ("agent_browser_press", "agent_browser_read")]
check("every step ran on the task's own tab", len(steps) == 14 and all(own.get(t) == tab for t, tab in steps), str(steps))
check("background tasks run side by side (each has its own browser)", running["most"] == 2, str(running))
pairs = [(mine[i - 1], c) for thread in {c[0] for c in calls} for mine in [[x for x in calls if x[0] == thread]]
         for i, c in enumerate(mine) if c[1] in ("agent_browser_press", "agent_browser_read")]
check("each step is preceded by its own thread's switch or new tab",
      all(before[0] == step[0] and before[1] in ("agent_browser_tab_switch", "agent_browser_tab_list")
          for before, step in pairs), str(calls))
closed = sorted((t, tab) for t, tool, tab in calls if tool == "agent_browser_tab_close")
check("each task closed its tab at the end", closed == sorted(own.items()), f"{closed} {own}")

calls.clear()
web._call = fake_call
try:
    with web.use_mode("test"):
        web.read()
finally:
    web._call = saved[1]
check("foreground modes do not touch tabs", [c[1] for c in calls] == ["agent_browser_read"], str(calls))

# ---------------------------------------------------------------- what is waiting
for f in tasks.DIR.glob("*.json"):
    f.unlink()


def state(task_id, pending):
    tasks._save({"id": task_id, "goal": "g", "status": "needs_approval" if pending else "done", "started": task_id,
                 "finished": "", "steps": 1, "checklist": [], "last_step": "", "answer": "",
                 "pending_approvals": pending})


state("aaa", [])
check("a summary line when nothing is waiting", "nothing is waiting for approval" in tasks.status(), tasks.status())
state("bbb", ["run_browser_plan: looks like 'send'", "run_browser_plan: looks like 'delete'"])
out = tasks.status()
check("pending approvals are numbered",
      "waiting for approval: 1) run_browser_plan: looks like 'send'; 2) run_browser_plan: looks like 'delete'" in out
      and "nothing is waiting" not in out, out)

# ---------------------------------------------------------------- announcements
said, told = [], []
real_say, voice.say = voice.say, lambda text, **kw: said.append(text)
real_ask, brain.ask = brain.ask, lambda history, **kw: "All read."
tasks.VOICE_LOOP = True
try:
    wait(tasks.start("announce", speak=told.append))
    check("with a voice loop the task thread says nothing", not told and not said, f"{told} {said}")
    check("the finish message is queued", list(tasks.ANNOUNCE.queue) == ["Background task done: All read."],
          str(list(tasks.ANNOUNCE.queue)))
    voice._SPEAKING = True
    check("not spoken while Jarvis is speaking", not voice._announce_pending(0.0) and not said, str(said))
    voice._SPEAKING = False
    check("not spoken in the follow-up window", not voice._announce_pending(time.time() + 25) and not said, str(said))
    check("spoken once when idle",
          voice._announce_pending(0.0) and not voice._announce_pending(0.0) and said == ["Background task done: All read."],
          str(said))
    tasks.VOICE_LOOP = False
    wait(tasks.start("announce", speak=told.append))
    check("without a voice loop the notify callback receives it",
          told == ["Background task done: All read."] and tasks.ANNOUNCE.empty(), str(told))
finally:
    voice.say, brain.ask = real_say, real_ask
    voice._SPEAKING = False
    tasks.VOICE_LOOP = False
    shutil.rmtree(tmp, ignore_errors=True)

for f in failed:
    print("FAIL", f)
print(f"{passed} passed, {len(failed)} failed")
sys.exit(1 if failed else 0)
