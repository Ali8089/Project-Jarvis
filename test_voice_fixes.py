"""Voice, documents, tasks and server bugs found by review.

Mic, speaker, model, Word and voice ID are all stubbed; nothing real runs.
python test_voice_fixes.py
"""
import os
import shutil
import sys
import tempfile
import threading
import time
import types
from pathlib import Path

import numpy as np

os.environ["JARVIS_TOKEN"] = "test"  # so importing the server writes no .token

import _test_isolation  # noqa: F401  (never write the owner's real stores)
from jarvis import brain, cancel, desktop, documents, latency, safety, server, tasks, voice, voice_id

failed = []
passed = 0


def check(name, ok, detail=""):
    global passed
    if ok:
        passed += 1
    else:
        failed.append(f"{name}  {detail}")


tmp = Path(tempfile.mkdtemp(prefix="jarvis-voice-test-"))
tasks.DIR = tmp / "tasks"
documents.DOC_DIR = str(tmp / "docs")

media = []
desktop.media_key = lambda *a, **k: media.append(a)
desktop.init_thread = lambda *a, **k: None
desktop.last_acted_title = lambda: ""
safety.audit = lambda *a, **k: None
latency.write = lambda *a, **k: None
latency.last = lambda: {}
latency.line = lambda rec: ""
voice.beep = lambda *a, **k: None
voice.stop_scrolling = lambda: False
voice_id.active = lambda: False
voice_id.is_owner = lambda audio: True

LOUD = np.random.default_rng(1).integers(-9000, 9000, voice.BLOCK).astype(np.int16)
QUIET = np.zeros(voice.BLOCK, dtype=np.int16)


class Mic:
    """An endless fake microphone."""

    read_available = 0

    def __init__(self, block=QUIET):
        self.block, self.reads = block, 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n):
        self.reads += 1
        time.sleep(0.005)
        return np.resize(self.block, n).reshape(-1, 1), False


class Worker:
    def __init__(self, turns=20):
        self.turns = turns

    def is_alive(self):
        self.turns -= 1
        return self.turns >= 0


def reset():
    voice._SPEAKING = False
    voice._BARGED.clear()
    voice._SAID.clear()
    voice._LAST_SPOKE_TS = 0.0
    voice._LAST_CONF = voice._LAST_CONF_KIND = None
    cancel.EVENT.clear()
    media.clear()


real = {n: getattr(voice, n) for n in ("capture_command", "transcribe", "record_sentence", "say", "synth",
                                       "_warm", "_load_oww", "normalize", "_announce_pending", "_dg_stream", "_out")}


def restore():
    for n, f in real.items():
        setattr(voice, n, f)
    reset()


# ---------------------------------------------------------------- 1. who may interrupt
def heard_as(text, conf=None, active=False, owner=True):
    reset()
    voice_id.active, voice_id.is_owner = (lambda: active), (lambda audio: owner)

    def capture(*a, **k):
        voice._LAST_CONF, voice._LAST_CONF_KIND = conf, ("dg" if conf is not None else None)
        return text

    voice.capture_command = capture
    try:
        out = voice._listen_during_work(Mic(LOUD), Worker(6), None)
        return out, cancel.requested()
    finally:
        voice_id.active, voice_id.is_owner = (lambda: False), (lambda audio: True)
        restore()


for label, kw in (("junk", dict(text="thanks for watching")),
                  ("very low confidence", dict(text="open the other one", conf=0.1)),
                  ("not the owner", dict(text="open the other one", active=True, owner=False))):
    got = heard_as(**kw)
    check(f"{label} speech does not cancel", got == (None, False), str(got))
got = heard_as("open the other one", conf=0.9, active=True)
check("the owner's real speech does cancel", got[1] and got[0] in (("new", "open the other one"), ("more", "open the other one")), str(got))

# ---------------------------------------------------------------- 2. a bystander's yes
said = []
voice.say = lambda text, **k: said.append(text)
voice.record_sentence = lambda *a, **k: np.resize(LOUD, voice.RATE)
voice.transcribe = lambda audio: "yes"
voice_id.active, voice_id.is_owner = (lambda: True), (lambda audio: False)
voice_id.score = lambda audio: 0.1  # long enough to judge
ok = voice.voice_confirm("send it?", stream=Mic())
check("a non-owner yes is no", ok is False and "nothing changes" in said[-1], f"{ok} {said}")
voice_id.is_owner = lambda audio: True
check("the owner's yes is yes", voice.voice_confirm("send it?", stream=Mic()) is True)
# a bare "yes" too short to judge: asked again for a longer one, and a second short one is no
voice_id.score = lambda audio: None
said.clear()
check("a yes too short to verify is asked again, then refused", voice.voice_confirm("send it?", stream=Mic()) is False
      and "Say: yes, go ahead." in said, str(said))
voice_id.active = lambda: False
restore()

# ---------------------------------------------------------------- 3. one reader per mic
mic = Mic()
alive = threading.Event()
alive.set()
listener = threading.Thread(target=voice._listen_during_work,
                            args=(mic, types.SimpleNamespace(is_alive=alive.is_set), None))
voice._take_mic()
listener.start()
time.sleep(0.2)
check("the listener does not read while Jarvis speaks or confirms", mic.reads == 0, str(mic.reads))
voice._SPEAKING = False
time.sleep(0.2)
check("the listener resumes afterwards", mic.reads > 0)
alive.clear()
listener.join(2)

reset()
mic = Mic(LOUD)
in_capture = threading.Event()


def endless_capture(stream, *a, **k):
    while True:
        stream.read(voice.BLOCK)
        in_capture.set()


voice.capture_command = endless_capture
alive.set()
listener = threading.Thread(target=voice._listen_during_work,
                            args=(mic, types.SimpleNamespace(is_alive=alive.is_set), None), daemon=True)
listener.start()
in_capture.wait(2)
voice._take_mic()
n = mic.reads
time.sleep(0.2)
check("a capture under way stops reading when say() starts", in_capture.is_set() and mic.reads == n, f"{n} {mic.reads}")
alive.clear()
listener.join(2)
restore()

# ---------------------------------------------------------------- 4. barge-in (the real say)
class Speaker:
    def write(self, data):
        time.sleep(0.03)

    def abort(self):
        pass

    def start(self):
        pass


voice.synth = lambda text: (np.zeros(22050 * 3, dtype=np.int16), 22050)
voice._OUT = Speaker()
mic = Mic(LOUD)
audio = voice.say("a long answer", monitor=mic)
n = mic.reads
time.sleep(0.1)
check("say() returns the barge audio and marks it", audio is not None and voice._BARGED.is_set())
check("say() leaves no reader behind", mic.reads == n and voice._SPEAKING is False, f"{n} {mic.reads}")
check("the listener then returns without reading",
      voice._listen_during_work(mic, Worker(50), None) is None and mic.reads == n)
restore()


# ---------------------------------------------------------------- 4 + 5. through the real loop
def one_turn(after_barge):
    """A request, talked over while streaming; returns (requests to the brain, things said)."""
    reset()
    asked, spoken = [], []

    def fake_say(text, monitor=None, barge_in=True):
        spoken.append(text)
        if text.startswith("Here"):
            voice._BARGED.set()
            return np.resize(LOUD, 4800)  # a short barge: 0.3 s

    def fake_ask(history, speak=None, **kw):
        asked.append(history[-1]["content"])
        if len(asked) == 1:
            speak("Here is a long story about ships.")
        return "Done."

    wakes = iter([1.0])
    voice._warm = lambda: None
    voice._load_oww = lambda: types.SimpleNamespace(predict=lambda b: {"w": next(wakes, 0.0)}, reset=lambda: None)
    voice.say = fake_say
    voice.capture_command = lambda *a, **k: "tell me a story"
    voice.record_sentence = lambda stream, first=None, **k: np.resize(LOUD, voice.RATE)
    voice.transcribe = lambda audio: after_barge
    real_ask, brain.ask = brain.ask, fake_ask
    try:
        voice.run(stream=Mic(), once=True)
    finally:
        brain.ask = real_ask
        restore()
    return asked, spoken


asked, spoken = one_turn("tell me about the second ship")
check("barge audio is used as the next command", asked == ["tell me a story", "tell me about the second ship"], str(asked))
media_before = list(media)
asked, spoken = one_turn("stop")
check("'stop' over Jarvis stops and never touches media keys",
      asked == ["tell me a story"] and not media_before and not media and spoken[-1] == "Okay.", f"{asked} {spoken} {media}")
asked, spoken = one_turn("")
check("a barge with no words ends with 'Okay.'", len(asked) == 1 and spoken[-1] == "Okay.", f"{asked} {spoken}")

# ---------------------------------------------------------------- 6. one-word early fire
real_key, real_engine = voice.config.ASSEMBLYAI_API_KEY, getattr(voice.config, "STT_ENGINE", "local")


def live(speech_blocks, final):
    reset()
    blocks = iter([LOUD] * speech_blocks)

    class Feed:
        read_available = 0

        def read(self, n):
            return next(blocks, QUIET).reshape(-1, 1), False

    fed = [0]

    def feed(data):
        fed[0] += 1
        voice._dg_state["interim"] = "pause" if fed[0] < 6 else final

    def dg():
        voice._dg_state.update({"interim": "", "final": "", "done": False, "conf": None})
        return types.SimpleNamespace(feed=feed, finish=lambda **k: None, close=lambda: None)

    voice._dg_stream = dg
    try:
        return voice._capture_live(Feed()), fed[0]
    finally:
        restore()


long = "pause the video when the chart shows up"
got = live(20, long)
check("a one-word interim without quiet does not fire", got[0] == long, str(got))
got = live(3, "pause")
check("a one-word command followed by quiet fires early", got[0] == "pause" and got[1] <= 3 + voice.EARLY_QUIET + 1, str(got))

# ---------------------------------------------------------------- 7. echo
reset()
voice._SAID.append((time.time() - 5, "Do you want me to open it?"))
voice._LAST_SPOKE_TS = time.time() - 5
check("'open it' 5 s later is an answer, not echo", voice._is_echo("open it") is False)
voice._LAST_SPOKE_TS = time.time() - 1
check("a 6-word repeat within 2 s is echo", voice._is_echo("do you want me to open") is True)
check("a short overlap within 2 s is echo", voice._is_echo("open it") is True)

# ---------------------------------------------------------------- 8. device errors
def dead():
    raise OSError("device unavailable")


reset()
voice.synth = lambda text: (np.zeros(2205, dtype=np.int16), 22050)
voice._OUT, voice._out = None, dead
try:
    voice.say("hello", monitor=Mic())
    voice.say("hello")
    check("a dead speaker does not escape say()", True)
except OSError as exc:
    check("a dead speaker does not escape say()", False, str(exc))
restore()


class DeadMic(Mic):
    def read(self, n):
        raise OSError("stream closed")

    def start(self):  # a dead device: the stream starts but no sound ever arrives
        pass


try:
    out = voice._listen_during_work(DeadMic(), Worker(2), None)
    check("a mic error does not escape the listener", out is None)
except OSError as exc:
    check("a mic error does not escape the listener", False, str(exc))


class LastMic(Mic):
    def read(self, n):
        raise KeyboardInterrupt  # ends the test

    def start(self):
        raise KeyboardInterrupt


opened = []


def open_stream(**k):
    opened.append(DeadMic() if not opened else LastMic())
    return opened[-1]


def bad_announce(*a):
    voice._announce_pending = lambda *a: False
    raise OSError("speaker gone")


voice._warm = lambda: None
voice._load_oww = lambda: types.SimpleNamespace(predict=lambda b: {"w": 0.0}, reset=lambda: None)
voice._announce_pending = bad_announce
fake_sd, real_sd = types.SimpleNamespace(InputStream=open_stream), sys.modules.get("sounddevice")
sys.modules["sounddevice"] = fake_sd
try:
    voice.run()
except KeyboardInterrupt:
    check("a dead stream is reopened and Jarvis stays up", len(opened) == 2, str(len(opened)))
except Exception as exc:
    check("a dead stream is reopened and Jarvis stays up", False, repr(exc))
finally:
    if real_sd is None:
        del sys.modules["sounddevice"]
    else:
        sys.modules["sounddevice"] = real_sd


def broken_normalize(text):
    raise OSError("device error inside a turn")


wakes = iter([1.0])
voice._load_oww = lambda: types.SimpleNamespace(predict=lambda b: {"w": next(wakes, 0.0)}, reset=lambda: None)
voice.say = lambda *a, **k: None
voice.capture_command = lambda *a, **k: "tell me a story"
voice.normalize = broken_normalize
try:
    voice.run(stream=Mic(), once=True)
    check("an error inside a turn does not escape the loop", True)
except OSError as exc:
    check("an error inside a turn does not escape the loop", False, str(exc))
restore()

# ---------------------------------------------------------------- 9. dictation trigger
for text in ("find an article on dictation", "tell him to do what i say or leave"):
    check(f"no dictation: {text!r}", not voice._dictate_start(text))
for text in ("on dictation.", "please on dictation", "can you do what i say", "do what i say",
             "type what i say into the word document", "start dictation", "dictate now"):
    check(f"dictation: {text!r}", voice._dictate_start(text))

# ---------------------------------------------------------------- 10 + 11. documents
sys_comtypes = sys.modules.get("comtypes")
sys.modules["comtypes"] = types.SimpleNamespace(CoInitialize=lambda: None)
hang = threading.Event()
real_job, real_timeout = documents._write_word_job, documents.WORD_TIMEOUT


def hung_job(worker, app, text, title):
    hang.wait(5)
    raise RuntimeError("late")


def good_job(worker, app, text, title):
    worker.doc = types.SimpleNamespace(SaveAs2=lambda path, fmt: Path(path).write_text(text), Close=lambda *a: None)
    return "wrote"


documents._worker = None
documents.WORD_TIMEOUT = 0.5
documents._write_word_job = hung_job
out = documents.write_word("text", "Report")
first = documents._worker
check("a Word timeout is reported", out == "ERROR[WRITE_FAILED]: Word did not respond in 0.5 s (a dialog may be open)", out)
documents._write_word_job = good_job
t0 = time.time()
out = documents.write_word("one", "Report")
check("the next write gets a fresh worker", documents._worker is not first and out.startswith("wrote") and time.time() - t0 < 0.5, out)
out = documents.write_word("two", "Report")
check("a same-title Word document gets ' (2)'", out.endswith("Report (2).docx"), out)
hang.set()
documents._write_word_job, documents.WORD_TIMEOUT, documents._worker = real_job, real_timeout, None
if sys_comtypes is None:
    del sys.modules["comtypes"]
else:
    sys.modules["comtypes"] = sys_comtypes

opened_files = []
real_popen, documents.subprocess.Popen = documents.subprocess.Popen, lambda args, **k: opened_files.append(args[1])
hidden = os.environ.pop("JARVIS_DOC_HIDDEN", None)
try:
    documents.write_notepad("first", "Note")
    documents.write_notepad("second", "Note")
finally:
    documents.subprocess.Popen = real_popen
    if hidden is not None:
        os.environ["JARVIS_DOC_HIDDEN"] = hidden
names = [Path(p).name for p in opened_files]
check("a same-title note is not overwritten and Notepad opens the new one",
      names == ["Note.txt", "Note (2).txt"] and Path(opened_files[0]).read_text() == "first", str(names))

# ---------------------------------------------------------------- 12. cancelled while queued
real_ask = brain.ask
ran = []
brain.ask = lambda *a, **k: ran.append(1) or "ran"
_held = [tasks._SLOTS.get() for _ in range(tasks.AT_ONCE)]  # every place is taken
try:
    task_id = tasks.start("waits in line")
    time.sleep(0.1)
    tasks.cancel(task_id)
    for _ in range(100):
        if task_id not in tasks._EVENTS:
            break
        time.sleep(0.05)
    status = tasks.load(task_id)["status"]
    check("a queued task cancels at once and never runs",
          status == "cancelled" and not ran and tasks._SLOTS.empty(), f"{status} {ran}")
finally:
    [tasks._SLOTS.put(n) for n in _held]
    brain.ask = real_ask

# ---------------------------------------------------------------- 13. server jobs
now = {"running": 0, "most": 0}
events = []


def slow_ask(history, **kw):
    now["running"] += 1
    now["most"] = max(now["most"], now["running"])
    events.append(cancel.current())
    time.sleep(0.2)
    now["running"] -= 1
    return history[-1]["content"]


brain.ask = slow_ask
try:
    jobs = [server.start_job(t, "s1") for t in ("a", "b")]
    for _ in range(200):
        if all(j.done for j in jobs):
            break
        time.sleep(0.02)
finally:
    brain.ask = real_ask
check("two jobs on one session never overlap", now["most"] == 1 and [j.answer for j in jobs] == ["a", "b"],
      f"{now} {[j.answer for j in jobs]}")
check("each job has its own cancel event",
      len(events) == 2 and events[0] is not events[1] and cancel.EVENT not in events)

shutil.rmtree(tmp, ignore_errors=True)
for f in failed:
    print("FAIL", f)
print(f"{passed} passed, {len(failed)} failed")
sys.exit(1 if failed else 0)
