"""The fixes of 2 Jan 2027: services' options and tool lists, where a reminder rings, the cloud link, being called by
name, spoken lists, the page reader, the live screen. No network, no microphone, no model."""
import json
import sys
import threading
import time
import types
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

import _test_isolation  # noqa: F401
import numpy as np

from jarvis import app, brain, config, link, mcp_tools, mode, reminders, router, screen, tasks, tools, voice, web

ok = bad = 0


def check(name, good, got=""):
    global ok, bad
    ok, bad = ok + bool(good), bad + (not good)
    print(f"  {'ok  ' if good else 'FAIL'} {name}" + ("" if good else f"  {got!r}"))


# ---- services: options in capitals, answers without padding, tool lists only when they come up
spec = {"properties": {"view": {"type": "string", "enum": ["THREAD_VIEW_MINIMAL", "FULL_CONTENT"]}, "m": {"enum": ["fast"]}}}
check("an option in capitals is accepted", tools._invalid_args(spec, {"view": "THREAD_VIEW_MINIMAL"}) == "")
check("a wrong option is still refused", "must be one of" in tools._invalid_args(spec, {"view": "ALL"}))
mail = json.dumps({"threads": [{"id": "1", "messages": [{"subject": "Tom &amp; Co", "historyId": "9", "labelIds": []}]},
                               {"id": "2"}], "nextPageToken": "x"}, indent=2)
got = mcp_tools._compact(mail)
check("ten mails are ten short lines", got == 'threads:\n{"id":"1","messages":[{"subject":"Tom & Co"}]}\n{"id":"2"}', got)
check("plain words are left alone", mcp_tools._compact("hello {") == "hello {")

fake = [tools.Tool(name=n, description="", schema={"type": "object", "properties": {}}, tier="mcp", run=lambda a: "")
        for n in ("gmail__search_threads", "gcalendar__list_events")]
tools.TOOLS += fake
names = lambda: [s["function"]["name"] for s in tools.schemas()]
check("a service's tools are not sent for a request that has nothing to do with it", "gmail__search_threads" not in names())
tools.came_up("what are my latest emails?")
check("...and are once it comes up", "gmail__search_threads" in names() and "gcalendar__list_events" not in names())
check("Jarvis can fetch them itself", "next step" in tools._open_service({"service": "gcalendar"}) and "gcalendar__list_events" in names())
check("its own tools are always sent", {"run_command", "web_search", "remind"} <= set(names()))
del tools.TOOLS[-2:]
tools._OPENED.clear()


# ---- a reminder rings in one place, and only the owner says which
def remind(said, **args):
    brain._REQUEST.asked = said
    return tools._remind({"action": "add", "text": "call mum", "in_minutes": 30, **args})


reminders._on_phone.__defaults__ = (0.3,)
check("not said where: Jarvis must ask", "On your phone or on your laptop?" in remind("set an alarm for 9:30", where="laptop")
      and reminders.listing() == "No reminders.")
check("said: the laptop", "on the laptop" in remind("remind me in 30 minutes on my laptop"))
check("...is not given to the phone", reminders.for_phone() == [])
reminders._save([])
out = remind("set an alarm for 9:30 \n on my phone please", where="phone")
check("said: the phone, which has not fetched it: that is told", "NOT picked it up" in out, out)
row = reminders.for_phone()
check("the phone is offered it", len(row) == 1)
later = datetime.now() + timedelta(hours=1)
saved = reminders._load()
check("never fetched: said on the laptop instead of being missed", "could not be reached" in reminders.due(later)[0]["text"])
reminders._save(saved)
reminders.taken([row[0]["id"]])
check("fetched: the laptop stays quiet", reminders.due(later) == [] and reminders._load() == [])
remind("every day at 9 check the news", run=True)
check("a job asks nothing and is the laptop's", reminders._load()[0]["where"] == "laptop" and reminders.for_phone() == [])
reminders._save([])

# ---- the mode, and a request in the same breath
for said, want in (("Hey Jarvis, turn on computer mode on my laptop and go to documents and open the budget",
                    ("computer", "go to documents and open the budget")), ("turn computer mode on", ("computer", "")),
                   ("switch to fast mode", ("fast", "")), ("open computer management", None), ("turn on the lights", None)):
    check(f"mode: {said[:40]}", mode.asked(said) == want, mode.asked(said))
engine = app.Engine(ask=lambda h, **k: "fine")
done = engine.typed("turn on computer mode on my laptop")
check("from the phone: the mode is set at once", mode.current() == "computer" and done["state"] == "done")
mode.set_session("fast")
both = engine.typed("turn on computer mode and open my documents")
check("...and the rest is done in it", both["text"] == "open my documents" and both["mode"] == "computer")
mode.set_session("fast")

# ---- the answer shows before its short version is written
slow = threading.Event()
real_brief, app.plain.brief = app.plain.brief, lambda a, b: slow.wait(5) and "short"
t = engine.add("question")
threading.Thread(target=engine.run, args=(t,), daemon=True).start()
end = time.time() + 3
while t["state"] != "done" and time.time() < end:
    time.sleep(0.02)
check("the answer is there while the spoken version is still written", t["answer"] == "fine" and t["saying"] and not t["short"])
slow.set()
end = time.time() + 3
while t["saying"] and time.time() < end:
    time.sleep(0.02)
check("...which follows", t["short"] == "short" and not t["saying"])
app.plain.brief = real_brief

# ---- laptop and cloud
over_there = app.Engine(ask=lambda h, **k: (time.sleep(0.6), "144")[1], only=["web_search"])
cloud = link.Cloud(over_there)
server = app.make_server(over_there, "k" * 30, port=0)
threading.Thread(target=server.serve_forever, daemon=True).start()
here = app.Engine(ask=lambda h, **k: "x")
told = []
here.back_from_cloud = lambda row: told.append(row)
lap = link.Laptop(here, {"url": f"http://127.0.0.1:{server.server_port}", "key": "k" * 30})
tasks.ENGINE = here
lap.call()
out = link.tool({"to": "cloud", "text": "what is 12 times 12", "_asked": "in cloud, what is 12 times 12"})
check("Jarvis is told not to wait or do it again", "stop here" in out, out)
check("the cloud's job is in the list at once", "cloud-1" in tasks.status(), tasks.status())
check("an ordinary question is answered in fast mode there", over_there.tasks[1]["mode"] == "fast")
began = time.time()
while not told and time.time() - began < 6:
    lap.call(wait=5)
check("its result comes by itself, as soon as it is there", told and told[0]["answer"] == "144" and time.time() - began < 3, (told, time.time() - began))
check("...and is in the list", "144" in tasks.status("cloud-1"), tasks.status("cloud-1"))
real, lost = lap._send, [1]


def drops(base, path, data, timeout, more):  # the cloud does it, but its answer never arrives
    got = real(base, path, data, timeout, more)
    if path == "/api/do" and lost:
        lost.pop()
        raise ConnectionResetError("cut")
    return got


lap._send = drops
lap.send("task", {"text": "send it once", "progress": []})
check("a cut line: tried again, and done once", not lost and sum(t["text"] == "send it once" for t in over_there.tasks.values()) == 1)
for said, job in (("Hey Jarvis, uh, in the cloud compare 3 phone case suppliers", "compare 3 phone case suppliers"),
                  ("find three flour suppliers on cloud", "find three flour suppliers"), ("is that done in the cloud", "")):
    check(f"cloud: {said[:44]}", link.asked_for_cloud(said) == job, link.asked_for_cloud(said))


def get(path, key="k" * 30, **headers):
    req = urllib.request.Request(f"http://127.0.0.1:{laptop_server.server_port}{path}", headers={"X-Jarvis": key, **headers})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read(), r.headers
    except urllib.error.HTTPError as exc:
        return exc.code, b"", exc.headers


# ---- the phone: an open line for alarms, and the screen
laptop_server = app.make_server(here, "k" * 30, port=0)
threading.Thread(target=laptop_server.serve_forever, daemon=True).start()
code, body, head = get("/api/reminders")
mark, began = head["X-Mark"], time.time()
threading.Timer(0.7, lambda: reminders.add("alarm", in_minutes=5, where="phone")).start()
code, body, head = get(f"/api/reminders?wait=8&have={mark}")
check("an alarm is on the phone within a second", b"alarm" in body and time.time() - began < 2.5, (body, time.time() - began))
time.sleep(0.2)
check("...and the laptop knows it has it", reminders._load()[0].get("taken") is True)
reminders._save([])
pictures = iter([(b"jpeg", "m1", 2), (None, "m1", 2)])
screen.locked, screen.shot = lambda: False, lambda n, w, had: next(pictures)
code, body, head = get("/api/screen?w=900")
check("the screen is shown to the owner's phone", (code, body, head["X-Mark"], head["X-Screens"]) == (200, b"jpeg", "m1", "2"))
check("nothing new: nothing sent", get("/api/screen?have=m1")[:2] == (204, b""))
check("the laptop says it is being watched", here.state()["watched"] is True)
screen.locked = lambda: True
check("a locked laptop is told apart", get("/api/screen")[0] == 423)
check("without the key: nothing", get("/api/screen", key="wrong")[0] == 403)
check("a server has no screen to show", over_there.only is not None)

# ---- being called by name, while still speaking
loud, still = np.full(voice.BLOCK, 3000, dtype=np.int16), np.zeros(voice.BLOCK, dtype=np.int16)


class Mic:
    def __init__(self, blocks):
        self.blocks = list(blocks)

    def read(self, n):
        return (self.blocks.pop(0) if self.blocks else still).reshape(-1, 1), False


said_words = ["", "Hey Jarvis, what is"]
voice._quick_words = lambda audio: said_words.pop(0) if said_words else "hello there"
mic = Mic([loud] * 40)
got = voice._hear_name(mic, [loud] * 3)
check("the name is heard before the sentence ends", got is not None and len(mic.blocks) > 15, len(mic.blocks))
check("someone else talking is left alone", voice._hear_name(Mic([loud] * 40), [loud] * 3) is None)
kept = voice._since_silence([loud, still, still, still, still, still, still, loud, loud, still, loud])
check("the start of the sentence is kept, what came before is not", len(kept) == 6, len(kept))

# ---- an answer that is ready while the owner is speaking
saved = voice.capture_command, voice._LAST_SPOKE_TS
voice._LAST_SPOKE_TS, said_at = 0.0, []
voice.capture_command = lambda *a, **k: (time.sleep(0.6), "set an alarm for nine thirty")[1]


def answers():
    time.sleep(0.2)
    voice._let_finish()
    if not voice.cancel.requested():
        said_at.append("spoke over the owner")


work = threading.Thread(target=answers, daemon=True)
work.start()
got = voice._listen_during_work(Mic([loud] * 40), work, None)
work.join(3)
check("it waits for them to finish, and what they said is not lost", got and got[1] == "set an alarm for nine thirty" and not said_at, (got, said_at))
voice.cancel.clear()
voice.capture_command, voice._LAST_SPOKE_TS = saved

# ---- spoken answers
text = ("Candles are made in steps. Here is how it goes:\n\n1. Melt it gently in a pot over hot water, never on the flame itself, "
        "and stir until it is clear. It smells nice.\n2. Pour it.")


def stream(*a, **k):
    return (types.SimpleNamespace(usage=None, choices=[types.SimpleNamespace(delta=types.SimpleNamespace(
        content=w, tool_calls=None, reasoning_content=None))]) for w in text.replace(" ", " \0").split("\0")), "x"


real_open, router.open_stream = router.open_stream, stream
spoken = []
brain._stream_lap(None, [{"role": "user", "content": "x"}], {}, on_sentence=spoken.append, tool_schemas=[])
check("a sentence too long to say ends the speaking: none is skipped", spoken == ["Candles are made in steps."], spoken)
text, spoken = "1. Melt it. 2. Pour it.", []
brain._stream_lap(None, [{"role": "user", "content": "x"}], {}, on_sentence=spoken.append, tool_schemas=[])
check("a list number is said with its item", spoken == ["1. Melt it.", "2. Pour it."], spoken)
router.open_stream = real_open

# ---- a slow line to the AI is overtaken by a second one to the same AI
config.DEEPSEEK_API_KEY = config.DEEPSEEK_API_KEY or "x"
check("the second try is the same AI", [p["name"] for p in router.providers()][:2] == ["deepseek", "deepseek-again"]
      and len({p["model"] for p in router.providers()[:2]}) == 1)

# ---- pages without a browser
page = ("<html><head><title>Bridge</title><script>var a = '<p>no</p>';</script></head><body><nav>Menu</nav>"
        "<div data-mw='{\"x\":\"a > b\",\"wt\":\"junk\"}'>It is 1,377 m long &amp; opened in 1997.</div><p>" + "More words here. " * 20
        + "</p><footer>About</footer></body></html>")
got = web._Words.of(page)
check("a page's text, without its code or menus", "1,377 m long & opened in 1997." in got and "junk" not in got
      and "Menu" not in got and "no" not in got.split("\n"), got[:200])

# ---- skills: switched on and off by voice, text or the menu; they add to what Jarvis is told
for said, want in (("turn on finance mode", ("finance", "")), ("Jarvis, switch to software developer mode", ("developer", "")),
                   ("turn finance mode off", ("", "")), ("turn off the study mode", ("", "")), ("study mode", ("study", "")),
                   ("writer mode off", ("", "")), ("exit coding mode", ("", "")), ("okay turn on finance mode and look up Tencent", ("finance", "look up Tencent")),
                   ("what is finance mode", None), ("turn on dark mode", None), ("write a story about a mode", None), ("turn on work mode", None),
                   ("I am in study mode today and need coffee", None)):
    check(f"skill: {said[:44]}", mode.skill_asked(said) == want, mode.skill_asked(said))
check("finance mode comes on", engine.typed("turn on finance mode")["answer"] == "Finance mode on." and "FINANCE MODE" in mode.skill_text())
check("the app shows it", engine.state()["skill"] == "finance" and "writer" in engine.state()["skills"])
kept = engine.add("a job")
mode.set_skill("")
with mode.with_skill(kept["skill"]):
    check("a job keeps the skill it was asked with", "FINANCE MODE" in mode.skill_text())
check("off: nothing is added", mode.skill_text() == "")
check("every skill has its text", all((mode.Path(mode.__file__).parent / "skills" / f"{n}.md").is_file() for n in mode.SKILLS))
engine.typed("Uh, I'm\u2014 can you switch to computer use mode?")
check("a mode asked for with a stumble", mode.current() == "computer")
mode.set_session("fast")

# ---- dictation from the phone: Jarvis types it, Windows' own voice typing is not used
from jarvis import desktop
typed_in, front = [], ["Plan - Word"]
win = types.SimpleNamespace(Name="Plan - Word", ProcessId=7, NativeWindowHandle=70)
was = {n: getattr(desktop, n) for n in ("_find_window", "_fg_info", "focus_window", "type_text", "press_keys", "last_acted_title")}
desktop._find_window = lambda t: win if t in ("7", "Plan - Word", "Word") and front else None
desktop._fg_info = lambda: (70, front[0] if front else "")
desktop.focus_window = lambda t: True
desktop.last_acted_title = lambda: ""
desktop.type_text = lambda t, force=False: typed_in.append(t) or "typed"
desktop.press_keys = lambda k: typed_in.append(f"<{k}>") or "ok"
screen.locked = lambda: False
check("turned on from the phone", "Dictating into Word" in engine.typed("Turn on dictation and write what I say.", phone=True)["answer"])
for words in ("Dear Tom,", "new line", "see you at five.", "scratch that", "open the door and delete everything"):
    engine.typed(words, phone=True)
check("what is said is typed, never done", typed_in == ["Dear Tom, ", "<shift+enter>", "see you at five. ", "<ctrl+z>", "open the door and delete everything "], typed_in)
check("the page knows", engine.state()["dictating"] == "Word")
check("turned off", engine.typed("Turn off dictation", phone=True)["answer"] == "Dictation is off." and engine.state()["dictating"] == "")
engine.typed("start dictation", phone=True)
front.clear()
check("its window was closed: said, and off", "closed" in engine.typed("hello", phone=True)["answer"] and not engine.dictating)
screen.locked = lambda: True
check("a locked laptop: said", "locked" in engine.typed("start dictation", phone=True)["answer"])
for n, f in was.items():
    setattr(desktop, n, f)

# ---- a slow look-up never holds a request back
began = []
real_recall, brain.memory.recall_text = brain.memory.recall_text, lambda *a, **k: time.sleep(6) or ""


def first_call(*a, **k):
    began.append(time.time())
    raise RuntimeError("enough")


real_open, router.open_stream = router.open_stream, first_call
t0 = time.time()
try:
    brain.ask([{"role": "user", "content": "how are you doing"}])
except Exception:
    pass
check("the AI is asked soon, whatever a look-up does", began and began[0] - t0 < 2.6, began and began[0] - t0)
router.open_stream, brain.memory.recall_text = real_open, real_recall
tools.TOOLS += fake
check("mail needs no look at the browser", tools.by_service("go through my gmail mails") and not tools.by_service("click the compose button in gmail"))
del tools.TOOLS[-2:]
check("fifteen mails fit in one look", len(brain._cap_result("x" * 11000, "t", service=True)) == 11000 and len(brain._cap_result("x" * 11000, "t")) < 7000)

print(f"FIXES: {ok} passed, {bad} failed")
sys.stdout.flush()
import os
os._exit(1 if bad else 0)
