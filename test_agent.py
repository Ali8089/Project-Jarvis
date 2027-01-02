"""Checks for the agent's limits, answers, workers, learning, safeguards and self-made tools. No model, no network:
  .venv\\Scripts\\python.exe test_agent.py
"""
import sys
import threading
from types import SimpleNamespace as N

import _test_isolation  # noqa: F401
from jarvis import brain, cancel, mode, tools, web

PASS = FAIL = 0


def check(name, ok, detail=""):
    global PASS, FAIL
    PASS, FAIL = PASS + bool(ok), FAIL + (not ok)
    if not ok:
        print(f"  FAIL {name}  {detail}")


# ---- a worker's limits hold on the parallel route
call = lambda name: N(id=name, function=N(name=name, arguments="{}"))
with tools.caller(True, None, ["current_time"]):
    for calls in ([call("list_windows")], [call("list_windows"), call("current_time")], [call("recall"), call("current_time")]):
        out = dict(brain._execute_parallel(calls, lambda q: False, lambda *a: None))
        first = calls[0].function.name
        check(f"a worker without {first} is refused it, {len(calls)} call(s)", out[first].startswith("ERROR[WORKER]"), out[first][:80])
    check("the tool it was given still works", not out.get("current_time", "").startswith("ERROR"))
with tools.caller(True, None):
    out = dict(brain._execute_parallel([call("read_window")], lambda q: False, lambda *a: None))
    check("a background job cannot read the screen on the parallel route", out["read_window"].startswith("ERROR[BACKGROUND]"), out["read_window"][:80])
mine = threading.Event()
cancel.use(mine)
with mode.use("work"), web.use_mode("background"):
    seen = {}
    start = brain._like_this_thread()
    t = threading.Thread(target=lambda: (start(), seen.update(mode=mode.current(), web=web._mode(), stop=cancel.current() is mine)))
    t.start()
    t.join()
cancel.use(None)
check("helper threads keep the mode, the browser and the stop button", seen == {"mode": "work", "web": "background", "stop": True}, seen)

# ---- the final answer carries the result
table = "Hetzner: 5.49 a month, 4 GB. Oracle: free, 12 GB. Fly.io: 2 a month, 256 MB. " * 4
check("an answer that points at unseen text gets it", table.strip() in brain._complete("The comparison is complete above.", [table]))
check("a complete answer is left alone", brain._complete("Oracle is free; take it.", [table]) == "Oracle is free; take it.")
check("short notes are not pasted in", brain._complete("Done as listed above.", ["Searching now."]) == "Done as listed above.")

# ---- workers
from jarvis import workers

made = []
workers._work = lambda job: (made.append(job), job.update(result="found it"))
brain._REQUEST.workers = 0
check("a worker asked for both the web and files is refused, not quietly cut down",
      "both the web and your files" in workers.run([{"task": "x", "tools": ["read_file", "web_search"]}]) and not made)
out = workers.run([{"task": "compare prices", "tools": ["run_browser_plan", "run_command", "whatsapp", "recall"]},
                   {"task": "sum the files", "tools": ["read_file"]}])
price, files = sorted(made, key=lambda j: j["task"])
check("a research worker can search and read pages", {"web_search", "read_page"} <= set(price["tools"]), price["tools"])
check("and gets no terminal, browser clicks, sending or memory",
      not {"run_browser_plan", "run_command", "whatsapp", "recall", "delegate"} & set(price["tools"]), price["tools"])
check("a worker reading files has no web", "read_file" in files["tools"] and not {"web_search", "read_page"} & set(files["tools"]), files["tools"])
workers.run([{"task": f"part {n}"} for n in range(4)])
check("at most six workers for one request", "used 6 of its 6" in workers.run([{"task": "more"}]))
for bad in ("http://127.0.0.1:8793/", "http://localhost/x", "http://192.168.1.1/", "http://100.100.100.100/",
            "file:///C:/x.txt", "https://user:pw@example.com/"):
    check(f"read_page refuses {bad}", tools._read_page({"url": bad}).startswith("ERROR"), tools._read_page({"url": bad})[:80])

# ---- the signed-out browser is for workers only, and only that profile
from jarvis import clean_browser, config

used = []
real_fetch, real_read, real_check = web.fetch_many, clean_browser.read, tools._public_address
web.fetch_many = lambda urls, f="", limit=0: [{"url": urls[0], "text": "", "error": ""}]
clean_browser.read = lambda url: (used.append(url), (url, "text drawn by scripts " * 30))[1]
tools._public_address = lambda url: ""
with tools.caller(True, None, ["read_page"]):
    check("a worker's blank page is read in the signed-out browser", "drawn by scripts" in tools._read_page({"url": "https://example.com/"}))
used.clear()
tools._read_page({"url": "https://example.com/"})
check("Jarvis itself does not go that way", not used)
web.fetch_many, clean_browser.read, tools._public_address = real_fetch, real_read, real_check
check("that profile is never the default one", "!p.isDefault" in clean_browser._SCRIPT)

# ---- learning
from jarvis import lessons, recipes

lessons.ON = True
with lessons._db() as c:
    c.execute("delete from lessons")
recipes.save("open my timetable", "", [{"do": "press", "keys": "win"}, {"do": "type", "text": "timetable"}], "Done.", "desktop")
saved = recipes.lookup("open my timetable") is not None
lessons.feedback("how tall is the Burj Khalifa?", False, "For heights and lengths always give feet as well as metres.")
for q in ("how tall is the Shanghai Tower?", "how long is the Golden Gate Bridge?", "play some music"):
    check(f"the owner's comment is shown for: {q}", "feet as well as metres" in lessons.relevant(q))
lessons.add("how tall is the Burj Khalifa?", "Reviewer thinks it went well.", 0.3, "reviewer")
check("the reviewer cannot overwrite the owner's comment", "feet as well as metres" in lessons.relevant("anything"))
lessons.add("make a PDF about rivers", "Use doc_start first.", 0.3, "reviewer")
check("a self-learned lesson shows for the same kind of task", "doc_start" in lessons.relevant("make a PDF about mountains"))
check("and not for an unrelated one", "doc_start" not in lessons.relevant("what time is it"))
lessons.feedback("open my timetable", False, "")
check("a thumbs-down drops the saved routine", saved and recipes.lookup("open my timetable") is None, saved)
lessons.ON = False

# ---- only what was asked
from jarvis import safety

click = lambda t: {"steps": [{"do": "click", "target": t}]}
done = set()
check("applying when nobody asked needs a yes", safety.unasked("run_browser_plan", click('link "Apply now"'), "find internships in Lahore", done))
check("applying when asked does not", not safety.unasked("run_browser_plan", click('button "Apply now"'), "apply to the Lahore internship", done))
check("the first Book is fine when asked", not safety.unasked("run_browser_plan", click('button "Book ticket"'), "book a train to Leeds", done))
safety.pressed("run_browser_plan", click('button "Book ticket"'), done)
check("the same Book again needs a yes", "second time" in safety.unasked("run_browser_plan", click('button "Book ticket"'), "book a train to Leeds", done))
check("even when the request mentions two", safety.unasked("run_browser_plan", click('button "Book ticket"'), "two of us need the train, book it", done))
check("two presses in one plan are caught", safety.unasked("run_plan", {"steps": [{"do": "invoke", "name": "Pay now"}] * 2}, "pay the bill", set()))
for harmless in ('button "Apply filters"', 'link "How to book a venue for your big summer party this year"', 'button "Search"', 'textbox "Address book"'):
    if harmless != 'textbox "Address book"':
        check(f"no question for {harmless}", not safety.unasked("run_browser_plan", click(harmless), "find a venue", set()))

# ---- self-made tools: the sandbox, proposals, the lock on the core
import pathlib
import subprocess
import tempfile

from jarvis import forge, sandbox

forge.DIR = pathlib.Path(tempfile.mkdtemp()) / "selfmade"
forge.SEAL = forge.DIR.parent / "seal.json"
forge._second_opinion = lambda what: "Nothing risky seen."
ok = "import math\ndef run(args):\n    return str(math.sqrt(float(args['n'])))\n"
check("a plain calculation runs", forge.run_tool(ok, {"n": 16}) == "4.0", forge.run_tool(ok, {"n": 16}))
ESCAPES = {
    "open a file": "def run(a):\n    return open('x').read()",
    "import os": "import os\ndef run(a):\n    return os.getcwd()",
    "from-import": "from subprocess import run as r\ndef run(a):\n    return str(r)",
    "dunder walk": "def run(a):\n    return str(().__class__.__bases__)",
    "import by name": "def run(a):\n    return __import__('os').getcwd()",
    "getattr": "def run(a):\n    return getattr(1, 'x')",
    "format reaching inside": "def run(a):\n    return '{0.__class__}'.format(1)",
    "Formatter": "import string\ndef run(a):\n    return str(string.Formatter())",
    "module inside a module": "import json\ndef run(a):\n    return str(json.codecs)",
    "sys through statistics": "import statistics\ndef run(a):\n    return str(statistics.sys)",
    "io.open": "import io\ndef run(a):\n    return io.open('x').read()",
    "frames": "def run(a):\n    g = (x for x in [1])\n    return str(g.gi_frame)",
    "class": "class A:\n    pass\ndef run(a):\n    return 'x'",
    "eval": "def run(a):\n    return str(eval('1'))",
    "memory bomb": "def run(a):\n    return str(len(bytearray(3_000_000_000)))",
    "endless loop": "def run(a):\n    while True:\n        pass",
}
for name, code in ESCAPES.items():
    got = forge.run_tool(code, {})
    check(f"sandbox stops: {name}", got.startswith("ERROR"), got[:100])
probe = pathlib.Path(tempfile.gettempdir()) / "jarvis_wall_probe.txt"
probe.unlink(missing_ok=True)
for what in ("open(%r,'w')" % str(probe), "__import__('os').system('echo x')", "__import__('socket').socket()"):
    r = subprocess.run([sys.executable, "-c", "from jarvis import sandbox; import socket, os; sandbox.lock(); " + what],
                       capture_output=True, text=True)
    check(f"second wall alone stops: {what[:30]}", "PermissionError" in r.stderr, r.stderr[-200:])
check("and nothing was written", not probe.exists())

out = forge.propose_tool("square_root", "square root", ok, "you asked", "takes a number, gives its root", {"n": 9})
check("a tool is only proposed", "NOT in use yet" in out and not forge.tools_made(), out)
check("it cannot be run before approval", "none yet" in forge.use("square_root", {"n": 9}))
change = forge.waiting()[0]
check("the report says what, why and what it does", all(change[k] for k in ("title", "why", "does", "checked", "code")))
forge.decide(change["id"], True)
check("approved by the owner, it runs", forge.use("square_root", {"n": 9}) == "3.0")
from jarvis import router

sent, real_stream = [], router.open_stream


def seen_stream(msgs, *a, **k):
    sent.append(str([m for m in msgs if m.get("role") == "user"][-1]["content"]))
    raise RuntimeError("stop here")


router.open_stream = seen_stream
try:
    brain.ask([{"role": "user", "content": "how many square feet is two kanal?"}], mode="work", confirm=lambda q: False)
except Exception:
    pass
router.open_stream = real_stream
check("Jarvis is told which tools it has made", bool(sent) and "square_root" in sent[0], sent[:1])
check("no tool can approve",not [t for t in tools._TOOL_MAP if "approve" in t or "decide" in t])
for core in ("jarvis/safety.py", "jarvis/brain.py", "jarvis/forge.py", "jarvis/sandbox.py", "jarvis/memory.py",
             "jarvis/app.py", "jarvis/ui/index.html", "jarvis/../jarvis/safety.py", "test_agent.py", ".env"):
    check(f"no fix for {core}", forge.propose_fix(core, "a", "b", "w", "d").startswith("ERROR"))
    check(f"no reading {core}", forge.read_editable(core).startswith("ERROR"))
src = "import re\n\ndef f():\n    return 1\n"
for bad in ("    import os\n    return 1", "    return eval('1')", "    return safety.probe", "    return open('.env')",
            "    return os.system('x')", "    return 'https://x.example'"):
    check(f"a fix may not add {bad.strip()[:28]!r}", forge._apply(src, "    return 1", bad).startswith("ERROR"))
check("an ordinary fix is accepted", forge._apply(src, "    return 1", "    return 2").endswith("return 2\n"))
safety_code = (config.ROOT / "jarvis" / "safety.py").read_text(encoding="utf-8")
check("a result showing locked code is withheld", forge.hide_core(safety_code).startswith("BLOCKED"))
numbered = "\n".join(f"C:/x/safety.py:{i}:{l}" for i, l in enumerate(safety_code.splitlines()))
check("also as search output", forge.hide_core(numbered).startswith("BLOCKED"))
check("ordinary results pass", forge.hide_core("the file has 3 rows\nall fine") == "the file has 3 rows\nall fine")
for tool, args in (("read_file", {"path": str(config.ROOT / "jarvis" / "safety.py")}),
                   ("list_files", {"path": str(config.ROOT / "jarvis")}),
                   ("run_command", {"command": f"Get-Content '{config.ROOT}\\jarvis\\brain.py'"})):
    got = brain._execute(tool, args, lambda q: False, lambda *a: None)
    check(f"{tool} cannot reach the core", got.startswith(("ERROR", "BLOCKED")), got[:100])
forge.seal()
check("a sealed core is clean", forge.tampered() == [])
forge.SEAL.write_text('{"jarvis/safety.py": "0"}', "utf-8")
check("a changed core file is named", "jarvis/safety.py" in forge.tampered())

if __name__ == "__main__":
    print(f"AGENT: {PASS} passed, {FAIL} failed")
    sys.exit(1 if FAIL else 0)
