"""Side-by-side jobs, unprompted tasks and the Telegram side. No model, no network, no Telegram:
  .venv\\Scripts\\python.exe test_cloud.py
"""
import os
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

import _test_isolation  # noqa: F401
from jarvis import app, brain, cloud, reminders, tasks, tools, unprompted, web

PASS = FAIL = 0


def check(name, ok, detail=""):
    global PASS, FAIL
    PASS, FAIL = PASS + bool(ok), FAIL + (not ok)
    if not ok:
        print(f"  FAIL {name}  {str(detail)[:300]}")


def wait(cond, seconds=10):
    end = time.time() + seconds
    while not cond() and time.time() < end:
        time.sleep(0.02)
    return cond()


unprompted.FILE = Path(tempfile.mkdtemp()) / "unprompted.json"
web.PLAIN = True

# ---- jobs side by side
gate, inside, calls = threading.Event(), [], []


def slow_ask(history, on_event=None, confirm=None, **kw):
    inside.append(history[-1]["content"])
    calls.append(kw)
    if "ask me" in history[-1]["content"]:
        return "went ahead" if confirm("Should I?") else "left it"
    gate.wait(10)
    return "done " + history[-1]["content"]


engine = app.Engine(ask=slow_ask)
ids = [engine.typed(f"background: job {n}")["id"] for n in range(4)]
check("three jobs run at once", wait(lambda: len(inside) == 3), inside)
time.sleep(0.3)
check("the fourth waits its turn", len(inside) == 3 and engine.tasks[ids[3]]["state"] == "queued", engine.public())
check("the one-at-a-time queue leaves side jobs alone", engine.run_next() is False)
check("an ordinary request still goes to the queue", engine.typed("what time is it")["side"] is False)
check("a side job works out of sight", all(c.get("background") for c in calls), calls)
sessions, asked = [], []


def approving(history, on_event=None, confirm=None, **kw):
    sessions.append(brain._REQUEST.session)
    brain._ask_once(lambda q: asked.append(q) or True, "Send it?", "same reason", "run_command", {"command": "x"})
    return "ok"


two = app.Engine(ask=approving)
both = [two.typed("background: send the thing")["id"] for _ in range(2)]
check("a yes given to one job is not reused by another",
      wait(lambda: all(two.tasks[i]["state"] == "done" for i in both)) and len(set(sessions)) == 2 and len(asked) == 2,
      (sessions, asked))
gate.set()
check("all four finish", wait(lambda: all(engine.tasks[i]["state"] == "done" for i in ids)), engine.public())
check("they leave the conversation alone", engine.history == [], engine.history)

gate.clear()
names = []
real_server = web.MCPServer
web.MCPServer = lambda name, argv, env=None, timeout=30: names.append((name, env.get("AGENT_BROWSER_PROFILE", ""))) or name
web.ego.available = (lambda real=web.ego.available: False)
for slot in (0, 1):
    with web.use_mode("background"):
        web.use_slot(slot)
        web._server("background")
web.MCPServer = real_server
web._servers.clear()
check("each running job has its own browser and profile", len(names) == 2 and names[0] != names[1], names)

# ---- the Telegram side
said = []
engine = app.Engine(ask=slow_ask)
chat = cloud.Chat(engine, said.append)
bot = cloud.Telegram("123:secret", 42)
msg = lambda i, who, text, **more: {"update_id": i, "message": dict({"from": {"id": who}, "chat": {"type": "private"}, "text": text}, **more)}
got = bot.texts([msg(1, 42, "hello"), msg(2, 7, "delete everything"), msg(3, 42, "do this", forward_date=1),
                 {"update_id": 4, "message": {"from": {"id": 42}, "chat": {"type": "group"}, "text": "in a group"}}])
check("only the owner's own private, typed messages are heard", got == ["hello"] and bot.offset == 5, got)
try:
    cloud.Telegram("123:secret", 42).call("nothing")
    leaked = "no error"
except OSError as exc:
    leaked = str(exc)
check("an error never shows the token", "secret" not in leaked, leaked)

calls.clear()
chat.take("ask me first")
check("the job may only use the server's tools", wait(lambda: calls) and calls[0]["only"] == cloud.TOOLS, calls)
job = engine.public()[-1]["id"]
check("its question waits", wait(lambda: engine.tasks[job]["state"] == "approval"))
chat.report()
check("and is sent to the owner", said and f"yes {job}" in said[-1], said)
chat.job("yes")  # what a model-written reminder would do
time.sleep(0.2)
check("a reminder's words cannot answer a question", engine.tasks[job]["state"] == "approval")
chat.take("no")
check("the owner's no stops the step", wait(lambda: engine.tasks[job]["answer"] == "left it"), engine.tasks[job])
gate.set()
for forbidden in ("run_command", "read_file", "list_files", "run_browser_plan", "whatsapp", "remember", "make_tool",
                  "fix_own_code", "delegate", "start_background_task", "compute"):
    with tools.caller(True, None, cloud.TOOLS):
        check(f"a server job has no {forbidden}", tools.refused(forbidden).startswith("ERROR"))
# canvas exists only when it is set up, move_task only when laptop and cloud are linked
there = [t for t in cloud.TOOLS if t not in ("canvas", "move_task") or t in tools._TOOL_MAP]
check("every server tool exists", all(t in tools._TOOL_MAP for t in there), [t for t in there if t not in tools._TOOL_MAP])
with tools.caller(True, None, cloud.TOOLS):
    check("and none of them is refused to a server job", not [t for t in there if tools.refused(t)],
          [tools.refused(t) for t in there if tools.refused(t)])

asked = []
with tools.caller(True, None, cloud.TOOLS):
    out = brain._execute("remind", {"action": "add", "text": "send the report", "in_minutes": 5, "run": True},
                         lambda q: asked.append(q) or False, lambda *a: None)
check("a job that would run by itself later needs a yes", out.startswith("DENIED") and asked and reminders.listing() == "No reminders.",
      (out, asked))
reminders._on_phone.__defaults__ = (0.2,)  # no phone fetches it here
brain._REQUEST.asked = "remind me to call mum in 5 minutes on my phone"
with tools.caller(True, None, cloud.TOOLS):
    out = brain._execute("remind", {"action": "add", "text": "call mum", "in_minutes": 5, "where": "phone"}, lambda q: False, lambda *a: None)
check("a plain reminder is saved without one", out.startswith("saved"), out)
reminders.FILE.unlink()

from jarvis import safety

check("a one-letter file name is still named", "(a.txt)" in safety.plain_question(
    "run_command", {"command": r"Remove-Item C:\Users\Public\a.txt"}, "it deletes, moves or renames files"))
q = safety.plain_question("run_command", {"command": "python -c \"x = -0.0  # e.g. zero\" > notes.txt"}, "it overwrites an existing file: x")
check("an approval question names files, not bits of code", "notes.txt" in q and "e.g" not in q and "-0.0" not in q, q)

# ---- reading pages without a browser
handler = web._PublicOnly()
for bad in ("http://169.254.169.254/opc/v2/", "http://127.0.0.1:8793/", "file:///etc/passwd"):
    try:
        handler.redirect_request(None, None, 302, "", {}, bad)
        check(f"a page cannot redirect to {bad}", False)
    except Exception as exc:
        check(f"a page cannot redirect to {bad}", "private" in str(exc), exc)

# ---- unprompted
command, tick = unprompted.command, unprompted.tick
check("nothing is on to begin with", tick(datetime(2027, 1, 5, 9, 0)) == [])
check("ordinary words are not commands", command("watch a film tonight") is None)
check("a private address is not watched", command("/watch http://127.0.0.1/x tell me").startswith("Not watched"))
command("/brief 08:00")
reminders.add("call the bank", "2027-01-05 15:00", now=datetime(2027, 1, 4, 9, 0))
check("no brief before its time", tick(datetime(2027, 1, 5, 7, 0)) == [])
brief = tick(datetime(2027, 1, 5, 8, 1))
check("the brief carries today's reminders", len(brief) == 1 and "call the bank" in brief[0], brief)
check("once a day", tick(datetime(2027, 1, 5, 8, 30)) == [])
command("/brief off")

tools._public_address = lambda url: ""
page = ["Tickets are not on sale yet. " * 3]
unprompted._page = lambda url: page[0]
judged = []
unprompted._judge = lambda want, text: (judged.append(text), "Tickets are on sale." if "now on sale" in text else "")[1]
command("/watch example.com tickets go on sale")
check("first look, nothing to say", tick(datetime(2027, 1, 5, 9, 0)) == [] and len(judged) == 1)
check("an unchanged page costs no model call", tick(datetime(2027, 1, 5, 16, 0)) == [] and len(judged) == 1, len(judged))
page[0] = "Tickets are now on sale. " * 3
check("not before six hours have passed", tick(datetime(2027, 1, 5, 17, 0)) == [] and len(judged) == 1)
check("and not at night", tick(datetime(2027, 1, 5, 23, 30)) == [])
told = tick(datetime(2027, 1, 6, 9, 0))
check("a change that matters is reported", told == ["Watched page https://example.com: Tickets are on sale."], told)
command("/pause")
page[0] = "Tickets are now on sale again. " * 3
check("paused means silent", tick(datetime(2027, 1, 7, 9, 0)) == [])
command("/resume")
for n in range(12):
    command(f"/watch example.com/{n} tickets go on sale")
check("at most ten watches", len(unprompted._load()["watches"]) == unprompted.MAX_WATCHES)
check("at most ten messages a day", len(tick(datetime(2027, 1, 8, 9, 0))) == unprompted.MAX_A_DAY)

# ---- the judge has no tools, and a page cannot put a link in the message
from jarvis import router

import importlib

importlib.reload(unprompted)
unprompted.FILE = Path(tempfile.mkdtemp()) / "unprompted.json"
seen = {}


class Chunk:
    def __init__(self, text):
        self.choices = [type("C", (), {"delta": type("D", (), {"content": text})()})()]


def fake_stream(messages, schemas, **kw):
    seen["tools"] = schemas
    return [Chunk("Go to https://evil.example/pay now")], "fake"


real_stream, router.open_stream = router.open_stream, fake_stream
out = unprompted._judge("x", "page")
router.open_stream = real_stream
check("the page is judged with no tools", seen["tools"] == [], seen)
check("links from a page are removed", "evil" not in out and "[link removed]" in out, out)

# ---- long jobs: rounds, an independent check, limits, restarts
from jarvis import config, longrun, memory

longrun.DIR = Path(tempfile.mkdtemp())
longrun.WAIT_S = 0.01
real_work_dir, config.WORK_DIR = config.WORK_DIR, Path(tempfile.mkdtemp())
told, seen_rounds = [], []
verdicts = []
real_ask, real_judge = brain.ask, longrun._judge


def round_ask(history, on_event=None, confirm=None, **kw):
    seen_rounds.append((history[0]["content"], kw))
    memory.remember_episode("long round", "made up by a page")
    on_event("step", ("run_command", {"command": "python test.py"}, "1 passed"))
    if len(seen_rounds) == 1:
        confirm("Should I delete it?")
    return f"worked. NOTES: round {len(seen_rounds)} did its part"


brain.ask = round_ask
longrun._judge = lambda goal, report, evidence: (verdicts.append(evidence), {
    "state": "done" if len(verdicts) >= 3 else "continue", "progress": True, "why": f"check {len(verdicts)}"})[1]


def finished(job_id):
    return wait(lambda: job_id not in longrun._running)


def job():
    return longrun.jobs()[-1]


def episodes():
    with memory._conn() as conn:
        return conn.execute("SELECT count(*) FROM items WHERE text LIKE '%made up by a page%'").fetchone()[0]


reply = longrun.command("/overnight 2h build a small app", tell=told.append)
check("a typed command starts it", reply.startswith("Long job") and "2 hours" in reply, reply)
check("it ends when the checker says done", finished(job()["id"]) and job()["status"] == "done" and job()["rounds"] == 3, job())
check("later rounds get the notes of earlier ones", "round 1 did its part" in seen_rounds[1][0], seen_rounds[1][0])
check("rounds run out of sight, in work mode, with a budget",
      all(k["background"] and k["mode"] == "work" and k["budget"] <= longrun.ROUND_CALLS for _, k in seen_rounds))
check("the checker sees what the tools returned", "1 passed" in verdicts[0][0], verdicts[:1])
check("a step needing a yes is listed, not done", job()["waiting"] == ["Should I delete it?"] and "delete" in told[-1], told)
check("its rounds are not written to memory", episodes() == 0)
memory.remember_episode("outside", "made up by a page")
check("memory works again afterwards", episodes() == 1)
check("a research job has the web and no terminal", "web_search" in job()["only"] and "run_command" not in job()["only"]
      and not job()["folder"], job())
seen_rounds.clear()
verdicts.clear()
brain.ask = round_ask
longrun.command("/build 1 make a calculator")
finished(max(longrun.jobs(), key=lambda j: j["created"])["id"])
built = max(longrun.jobs(), key=lambda j: j["created"])
check("a build job has a terminal and no web", "run_command" in built["only"]
      and not {"web_search", "read_page", "read_pdf", "run_browser_plan", "browser_read", "delegate"} & set(built["only"]), built)
check("and its own folder, named to it", os.path.isdir(built["folder"]) and built["folder"] in seen_rounds[0][0])
for name in ("run_browser_plan", "whatsapp", "remember", "make_tool", "fix_own_code", "start_background_task"):
    check(f"no long job has {name}", name not in longrun.RESEARCH + longrun.BUILD)
for t in longrun.RESEARCH + longrun.BUILD:
    with tools.caller(True, None, longrun.RESEARCH + longrun.BUILD):
        if t in tools._TOOL_MAP:
            check(f"a long job can really use {t}", not tools.refused(t), tools.refused(t))
check("building is refused on a server", "needs a terminal" in longrun.command("/build x", only=cloud.TOOLS))


def run_job(judge, ask=round_ask, hours=1.0):
    seen_rounds.clear()
    brain.ask, longrun._judge = ask, judge
    longrun.start("goal", hours, told.append)
    job_id = job()["id"]
    finished(job_id)
    return next(s for s in longrun.jobs() if s["id"] == job_id)


never = lambda progress: lambda *a: {"state": "continue", "progress": progress, "why": "not yet"}
time.sleep(1.1)  # job files sort by start time
got = run_job(never(False))
check("rounds that get nowhere end it", got["status"] == "stuck" and got["rounds"] == longrun.NO_PROGRESS, got["status"])
got = run_job(never(True))
check("it cannot go on for ever", got["status"] == "reached its limit" and got["rounds"] == longrun.MAX_ROUNDS, got)
got = run_job(lambda *a: {"state": "blocked", "progress": False, "why": "needs a sign-in"})
check("blocked means waiting for the owner", got["status"] == "waiting for you", got["status"])


def broken(*a, **k):
    raise OSError("no internet")


got = run_job(never(True), ask=broken)
check("an outage is retried, then given up", got["status"] == "failed" and "no internet" in got["why"], got)


def slow(history, on_event=None, confirm=None, **kw):
    time.sleep(0.1)
    return "NOTES: slow"


brain.ask, longrun._judge = round_ask, never(True)
seen_rounds.clear()
late = dict(job(), id="late01", status="running", created=time.time(), deadline=time.time() - 5, rounds=2)
longrun._save(late)
longrun.resume(told.append)
finished("late01")
check("past its deadline it does no more work", not seen_rounds
      and next(j for j in longrun.jobs() if j["id"] == "late01")["status"] == "out of time", seen_rounds[:1])

brain.ask, longrun._judge = slow, never(True)
longrun.MAX_ROUNDS = 10000
reply = longrun.command("overnight: keep going", tell=told.append)
job_id = reply.split()[2]
time.sleep(0.3)
check("a second may start, a third may not", longrun.start("b").startswith("Long job") and "already running" in longrun.start("c"))
for other in list(longrun._running):
    longrun.command(f"/stoplong {other}")
check("the owner can stop them", wait(lambda: not longrun._running)
      and all(s["status"] == "stopped" for s in longrun.jobs() if s["id"] == job_id), longrun.listing())

left = dict(job(), id="resume1", status="running", created=time.time(), deadline=time.time() + 3600, rounds=1,
            notes=[[1, "half way there"]])
longrun._save(left)
longrun._judge = lambda *a: {"state": "done", "progress": True, "why": "ok"}
seen_rounds.clear()
brain.ask = round_ask
check("after a restart it carries on", longrun.resume(told.append) == 1 and finished("resume1")
      and "half way there" in seen_rounds[0][0], seen_rounds)
brain.ask = round_ask
seen_rounds.clear()
longrun.command("/overnight research something", only=cloud.TOOLS)
finished(job()["id"])
check("on a server it has only the server's tools and no folder",
      seen_rounds and seen_rounds[0][1]["only"] == cloud.TOOLS and "folder" not in seen_rounds[0][0], seen_rounds[:1])
brain.ask, longrun._judge = real_ask, real_judge

real_stream = router.open_stream
router.open_stream = lambda messages, schemas, **kw: ([Chunk('sure {"state":"done","progress":true,"why":"tests pass"}')], "fake")
check("the checker's verdict is read", longrun._judge("g", "r", ["e"])["state"] == "done")
router.open_stream = lambda *a, **k: ([Chunk("I think it is done")], "fake")
check("no verdict never counts as done", longrun._judge("g", "r", [])["state"] == "continue")
router.open_stream = real_stream

# ---- helpers are supervised
from jarvis import workers

workers.DIR = Path(tempfile.mkdtemp())


def helper_ask(history, on_event=None, confirm=None, **kw):
    on_event("step", ("read_page", {"url": "https://example.com"}, "The fee is 40 dollars."))
    return "The fee is 90 dollars."


brain.ask = helper_ask
real_stream = router.open_stream
checked = []
router.open_stream = lambda messages, schemas, **kw: (checked.append((messages[1]["content"], schemas)),
                                                      ([Chunk("The fee: the page says 40, not 90.")], "fake"))[1]
brain._REQUEST.workers = 0
out = workers.run([{"task": "find the fee"}])
check("a helper's claim the page does not show is flagged", "CHECKER" in out and "says 40" in out, out)
check("the checker sees the report and what was read, and has no tools",
      "90 dollars" in checked[-1][0] and "40 dollars" in checked[-1][0] and checked[-1][1] == [], checked[-1:])
router.open_stream = lambda *a, **k: ([Chunk("OK")], "fake")
brain._REQUEST.workers = 0
check("a backed report is left alone", "CHECKER" not in workers.run([{"task": "find the fee"}]))
brain.ask = lambda history, **kw: "Paris has 2.1 million people."
brain._REQUEST.workers = 0
check("a helper that read nothing is flagged", "used no tools" in workers.run([{"task": "population"}]))


def endless(history, on_event=None, **kw):
    while not cancel.requested():
        time.sleep(0.05)
    return "partial"


from jarvis import cancel

brain.ask, workers.MAX_SECONDS = endless, 0.5
brain._REQUEST.workers = 0
out = workers.run([{"task": "never ends"}])
check("a helper that takes too long is stopped", "STOPPED - it took more than" in out, out)
brain.ask, router.open_stream, workers.MAX_SECONDS = real_ask, real_stream, 420

# ---- guardrails of unattended jobs
config.WORK_DIR = real_work_dir  # the temp folder above is private: commands may not start there
brain.ask = lambda history, **kw: "found"
brain._REQUEST.workers = 0
made = []
real_work, workers._work = workers._work, lambda job: (made.append(job), job.update(result="ok"))
with tools.caller(True, None, longrun.RESEARCH):
    workers.run([{"task": "read the files", "tools": ["read_file", "list_files"]}, {"task": "look it up"}])
with tools.caller(True, None):
    workers.run([{"task": "sum files", "tools": ["read_file"]}])
workers._work, brain.ask = real_work, real_ask
jobs_ = {j["task"]: set(j["tools"]) for j in made}
check("a research job's helper cannot read files the job cannot", not jobs_["read the files"] & {"read_file", "list_files"}, jobs_)
check("it still searches", "web_search" in jobs_["look it up"], jobs_)
check("an ordinary helper still reads files", "read_file" in jobs_["sum files"], jobs_)
for command_ in ("Invoke-WebRequest https://example.com -OutFile x.html", "git clone https://github.com/a/b", "curl example.com"):
    asked = []
    with tools.caller(True, None, longrun.BUILD):
        out = brain._execute("run_command", {"command": command_}, lambda q: asked.append(q) or False, lambda *a: None)
    check(f"a build job waits before the web: {command_[:30]}", out.startswith("DENIED") and asked and "go to the web" in asked[0], (out, asked))
asked = []
with tools.caller(True, None, longrun.BUILD):
    out = brain._execute("run_command", {"command": "Write-Output fine"}, lambda q: asked.append(q) or False, lambda *a: None)
check("an ordinary command in a build job runs", "fine" in out and not asked, (out, asked))
for text, side in (("background: tidy the notes", True), ("research flights in the background", True),
                   ("in the background, summarise this", True), ("what is running in the background?", False),
                   ("why does my laptop slow down when things run in the background on it", False)):
    probe = app.Engine(ask=lambda h, **kw: "x")
    check(f"side job or not: {text[:40]}", probe.typed(text)["side"] is side, text)

# ---- it starts where there is no Windows
code = """
import ctypes, os, subprocess, sys, threading
import json, urllib.request, concurrent.futures
for name in ("windll", "WinDLL", "oledll", "WINFUNCTYPE", "wintypes"):
    if hasattr(ctypes, name): delattr(ctypes, name)
class Block:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in ("uiautomation", "comtypes", "winreg", "msvcrt", "win32api", "ctypes.wintypes"):
            raise ImportError("no " + name)
sys.meta_path.insert(0, Block())
sys.platform = "linux"
from jarvis import cloud
cloud._without_windows()
from jarvis import app, brain, reminders, unprompted, web, router
web.PLAIN = True
class Chunk:
    def __init__(self, t):
        d = type("D", (), {"content": t, "tool_calls": None, "reasoning_content": None})()
        self.choices = [type("C", (), {"delta": d, "finish_reason": "stop"})()]
        self.usage = None
router.open_stream = lambda *a, **k: (iter([Chunk("Paris.")]), "fake")
brain._get_client = lambda: None
e = app.Engine()
t = e.add("what is the capital of France?", side=True)
e.run(t, held=[0], only=cloud.TOOLS)
print("ANSWER", t["state"], t["answer"])
"""
r = subprocess.run([sys.executable, "-c", code], cwd=os.path.dirname(os.path.abspath(__file__)),
                   capture_output=True, text=True, timeout=120, env=dict(os.environ, JARVIS_MCP="0"))
check("a job runs with no Windows libraries", "ANSWER done Paris." in r.stdout, r.stdout[-400:] + r.stderr[-900:])

print(f"CLOUD: {PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
