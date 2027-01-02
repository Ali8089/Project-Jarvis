"""Bugs found in the full review of 30 Dec 2026 - 2 Jan 2027, one check each. Nothing real is opened, pressed or asked.

  .venv\\Scripts\\python.exe test_review.py
"""
import os
os.environ.setdefault("JARVIS_WEB", "0")
import threading
import time
import types

import numpy as np

import _test_isolation  # noqa: F401  (never write the owner's real stores)
from jarvis import app, brain, cancel, cu, desktop, lessons, reminders, router, safety, voice, voice_id, web

PASS = FAIL = 0


def check(name, ok, detail=""):
    global PASS, FAIL
    PASS, FAIL = PASS + bool(ok), FAIL + (not ok)
    print(f"  {'ok  ' if ok else 'FAIL'} {name}" + ("" if ok else f"  {detail}"))


def attempt(name, test):
    """A check whose code may not exist or may raise."""
    try:
        got = test()
        check(name, got is True, repr(got)[:200])
    except Exception as exc:
        check(name, False, repr(exc)[:200])


def chunk(text):
    return types.SimpleNamespace(usage=None, choices=[types.SimpleNamespace(delta=types.SimpleNamespace(content=text, tool_calls=None))])


# ---- hearing
for said, want in (("find videos like this one", "find videos like this one"), ("tell sara i like it", "tell sara i like it"),
                   ("calculate 15% of 200", "calculate 15% of 200"), ("what kind of phone is this", "what kind of phone is this"),
                   ("i wish you well", "i wish you well"), ("um so like open notepad", "open notepad"),
                   ("open, uh, notepad", "open, notepad")):
    got = voice.normalize(said)
    check(f"words are kept: {said!r}", got == want, got)
for said, quiet in (("don't reply to that email", False), ("let me talk to sara on whatsapp", False), ("be quiet", True),
                    ("stop talking to me", True), ("let me speak", True)):
    check(f"silence asked for ({quiet}): {said!r}", voice._is_quiet_request(said) is quiet)
attempt("'i see, i see' asks for nothing", lambda: voice._is_ack("i see, i see.", []))
attempt("'okay' after a question is an answer", lambda: not voice._is_ack("okay", [{"role": "assistant", "content": "Shall I open it?"}]))
attempt("'open it' is a request", lambda: not voice._is_ack("open it", []))

typed, heard = [], iter(["hello there", "someone else talking", "stop dictation"])
owners = iter([True, False])
saved = (voice.capture_command, voice_id.active, voice_id.is_owner, desktop.type_text, voice.beep, voice._drain, voice._is_echo)
voice.capture_command = lambda *a, **k: next(heard)
voice_id.active, voice_id.is_owner = lambda: True, lambda audio: next(owners)
desktop.type_text = lambda text, force=False: typed.append(text.strip()) or "typed"
voice.beep = voice._drain = lambda *a, **k: None
voice._is_echo = lambda text: False
voice._dictate(None)
check("dictation types only the owner's voice", typed == ["hello there"], typed)
(voice.capture_command, voice_id.active, voice_id.is_owner, desktop.type_text, voice.beep, voice._drain, voice._is_echo) = saved

# ---- speaking
spoken, real_open = [], router.open_stream
parts = ["Nvidia closed at $141.", "83, up 0.", "72%. It is ", "2026.", " Anything else?"]
router.open_stream = lambda *a, **k: (iter(chunk(p) for p in parts), "test")
brain._stream_lap(None, [{"role": "user", "content": "x"}], {}, on_sentence=spoken.append)
check("a number is spoken in one piece", spoken[:1] == ["Nvidia closed at $141.83, up 0.72%."], spoken)
check("every sentence is still spoken", " ".join(spoken) == "Nvidia closed at $141.83, up 0.72%. It is 2026. Anything else?", spoken)
router.open_stream = real_open

# ---- no internet
gate = threading.Event()
saved = (router.providers, router._client)
router.providers = lambda: [{"name": "slow", "base": "", "key": "", "model": "", "extra": {}}]
router._client = lambda p: types.SimpleNamespace(chat=types.SimpleNamespace(completions=types.SimpleNamespace(
    create=lambda **k: gate.wait(6) and iter([]))))
event = threading.Event()
cancel.use(event)
threading.Timer(0.3, event.set).start()
t0 = time.time()
try:
    list(router.open_stream([], [], think=False)[0])
except Exception:
    pass
check("'stop' works while no model answers", time.time() - t0 < 2, f"{time.time() - t0:.1f} s")
gate.set()
cancel.use(None)
router.providers, router._client = saved


def cooldown(message):
    router._health.pop("deepseek", None)
    router._fail({"name": "deepseek"}, RuntimeError(message))
    return router._health.pop("deepseek")[1] - time.time()


check("a lost connection does not shelve the best model", cooldown("Connection error.") <= 10)
check("a DeepSeek top-up is noticed without a restart", cooldown("402 insufficient balance") <= 900)
check("a real provider fault still waits", cooldown("500 server error") >= 50)

# ---- safety
SEND = {"window": "Outlook", "steps": [{"do": "invoke", "name": "Send"}]}
check("'tell me...' does not allow pressing Send", safety.unasked("run_plan", SEND, "tell me what this email says", set()) != ""
      and not safety._asked_by_user("send", "tell me what this email says"))
check("'tell usman...' still does", safety.unasked("run_plan", SEND, "tell usman i am late", set()) == ""
      and safety._asked_by_user("send", "tell usman i am late"))

# ---- several steps in one reply
ran = []
saved = brain._execute
brain._execute = lambda name, args, confirm, notify: ran.append(name) or ("ERROR[LAUNCH_FAILED]: no" if name == "open_app" else "ok")


def call(name):
    return types.SimpleNamespace(id=name, function=types.SimpleNamespace(name=name, arguments="{}"))


out = brain._execute_parallel([call("open_app"), call("click_screen"), call("recall")], None, lambda *a: None)
check("nothing is clicked blindly after a failed step", ran == ["open_app", "recall"] and "not run" in out[1][1], f"{ran} {out}")
brain._execute = saved

# ---- opening a program that does not exist
saved = (desktop._window_handles, desktop._start_menu_lnk, desktop._find_window, desktop.subprocess.Popen)
attempt("Windows' \"cannot find\" message is recognised", lambda: callable(desktop._cannot_find))
if hasattr(desktop, "_cannot_find"):
    real = desktop._cannot_find
    wins = iter([{1}, {1, 2}, {1, 2}])
    desktop._window_handles = lambda: next(wins)
    desktop._start_menu_lnk, desktop._find_window = lambda n: None, lambda q: None
    desktop.subprocess.Popen = lambda *a, **k: None
    desktop._cannot_find = lambda exe, handles: handles == {2}
    got = desktop.open_app("Nosuchapp")
    check("it is not called launched", got.startswith("ERROR[LAUNCH_FAILED]"), got)
    desktop._cannot_find = real
    check("an ordinary window is not such a message", not desktop._cannot_find("x", {desktop.ctypes.windll.user32.GetDesktopWindow()}))
(desktop._window_handles, desktop._start_menu_lnk, desktop._find_window, desktop.subprocess.Popen) = saved

# ---- typing into a field gives the clipboard back
board = ["the owner's copied text"]
auto = types.SimpleNamespace(SendKeys=lambda *a, **k: None, GetClipboardText=lambda: board[-1], SetClipboardText=board.append)
saved = (desktop.auto, desktop._wait_input_gap, desktop._with_focus, desktop._fg_info)
desktop.auto, desktop._wait_input_gap, desktop._with_focus, desktop._fg_info = auto, lambda *a: True, lambda s: s, lambda: (1, "App")
field = types.SimpleNamespace(Name="Box", ControlTypeName="EditControl", SetFocus=lambda: None, IsPassword=False)
got = desktop.set_text_control(field, "new")
check("filling a field gives the owner's clipboard back", "new" in board and board[-1] == "the owner's copied text", f"{got} {board}")
desktop.auto, desktop._wait_input_gap, desktop._with_focus, desktop._fg_info = saved

# ---- browser tabs
closed = []
saved = (web._tabs, web._call, web.page_state, web.follow_user_tab)
web._tabs = lambda: [{"id": "1", "title": "Mail", "url": "https://a.com", "cur": True}, {"id": "2", "title": "Docs", "url": "https://b.com", "cur": False}]
web._call = lambda tool, args=None, **k: closed.append(args) if tool.endswith("tab_close") else ""
web.page_state, web.follow_user_tab = lambda *a, **k: "", lambda *a, **k: None
got = web.run([{"do": "close_tabs", "target": "youtube"}])
check("'close all but youtube' closes nothing when there is no youtube tab", closed == [] and "none were closed" in got, f"{closed} {got[:200]}")
web.run([{"do": "close_tabs", "target": "docs"}])
check("the named tab is kept, the others close", closed == [{"tab": "1"}], closed)
web._tabs, web._call, web.page_state, web.follow_user_tab = saved

# ---- computer use mode: what it takes on
for said, other in (("click on inbox.", False), ("click inbox and reply to sam", True), ("check my inbox", True),
                    ("press play on spotify", True), ("how are you?", True), ("i see, i see.", True), ("open notepad", False)):
    check(f"goes to the ordinary loop ({other}): {said!r}", cu._elsewhere(said) is other)

# ---- reminders, lessons, the app
looked, delivered = [], []


def flaky():
    looked.append(1)
    if len(looked) == 1:
        raise PermissionError("locked")
    return [{"text": "call home"}] if len(looked) == 2 else []


saved = (reminders.due, reminders.EVERY_S, reminders._thread)
threading.excepthook = lambda *a: None
reminders.due, reminders.EVERY_S, reminders._thread = flaky, 0.05, None
reminders.start(delivered.append)
time.sleep(0.6)
check("one locked file does not end all reminders", delivered == [{"text": "call home"}], delivered)
reminders.due, reminders.EVERY_S = lambda: [], 3600

check("'no problem' is not a complaint", not lessons._CORRECTION.search("No problem.") and not lessons._CORRECTION.search("no, thanks"))
check("'no, i meant chrome' is", bool(lessons._CORRECTION.search("no, i meant chrome")))
check("a long pasted task is kept whole", len(app.Engine(ask=lambda *a, **k: "").add("x" * 9000)["text"]) == 9000)

engine = app.Engine(ask=lambda *a, **k: "")
engine.voice = object()  # still finishing
voice.STOP.set()
engine.set_voice(True)
check("voice off and on again quickly stays on", not voice.STOP.is_set())
voice.STOP.clear()

print(f"\nREVIEW CHECKS: {PASS} passed, {FAIL} failed")
raise SystemExit(bool(FAIL))
