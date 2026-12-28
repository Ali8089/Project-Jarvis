"""Talking with the owner on a WhatsApp call - through Windows' own audio, not the
laptop's speakers or microphone.

  your voice  -> WhatsApp plays it -> a loopback copy of that sound (digital) -> speech recognition
  Jarvis      -> speech synthesis  -> "CABLE Input" (VB-Audio virtual cable) -> WhatsApp's microphone
                                       (the owner sets it to "CABLE Output" in WhatsApp; Jarvis never
                                       opens that page: it wakes the phone's camera)

Jarvis's voice never reaches the loopback (WhatsApp does not play your own microphone
back), so there is no echo. The talk loop is the voice loop's, minus the wake word:
listen, think, answer; talking over Jarvis stops it at once.
"""

import collections
import re
import threading
import time

import numpy as np

RATE = 16000   # what speech recognition takes
BLOCK = 1280   # 80 ms, the voice loop's block
CABLE_PLAYBACK = "CABLE Input"   # Jarvis speaks into this playback device
BARGE_LEVEL = 0.06               # call sound this loud for 2 blocks while Jarvis speaks = you're talking
_BYE_RE = re.compile(r"^\W*(?:ok(?:ay)?\W+)?(?:bye|goodbye|bye bye|that'?s all|hang up|end the call|talk later)\b", re.I)
# the owner just picking up: not a request
_HELLO_RE = re.compile(r"^(?:\W*(?:hello|hallo|hi|hey|yes|yeah|haan|ji|hmm|jarvis)\b)+\W*$", re.I)
END_QUIET = 8      # 0.64 s of quiet after a finished-sounding sentence
LONG_QUIET = 36    # 2.9 s: stopped mid-sentence ("send it to ..."), wait for the rest
BLANK_QUIET = 10   # 0.8 s: sound, but no words yet
ON = threading.Event()  # a call conversation is running: the laptop microphone and chat requests wait


def _pa():
    import pyaudiowpatch
    return pyaudiowpatch


def to_16k_mono(data: np.ndarray, rate: int, channels: int) -> np.ndarray:
    """float32 interleaved audio at any rate -> float32 mono at 16 kHz."""
    x = data.reshape(-1, channels).mean(axis=1) if channels > 1 else data
    if rate == RATE or not len(x):
        return x.astype(np.float32)
    if rate % RATE == 0:  # 48 kHz -> 16 kHz: average each group of 3 (a light low-pass, enough for speech)
        k = rate // RATE
        n = len(x) // k * k
        return x[:n].reshape(-1, k).mean(axis=1).astype(np.float32)
    t = np.arange(0, len(x), rate / RATE)
    return np.interp(t, np.arange(len(x)), x).astype(np.float32)


class Gain:
    """Call sound comes in at whatever volume Windows plays it: bring speech to a steady level."""

    def __init__(self, target: float = 0.25, most: float = 8.0):
        self.target, self.most, self.g = target, most, 1.0

    def __call__(self, x: np.ndarray) -> np.ndarray:
        peak = float(np.max(np.abs(x))) if len(x) else 0.0
        if peak > 0.02:  # only speech-loud sound moves the gain (raising it on hiss clipped the next words)
            want = min(self.most, self.target / peak)
            self.g += (want - self.g) * (0.5 if want < self.g else 0.05)  # fast down, slow up
        return np.clip(x * self.g, -1.0, 1.0)


class LoopbackMic:
    """The call's sound as a microphone stream for the voice code: read(n) -> (int16 (n,1), False).
    Keeps the last few seconds; `level` is the latest block's loudness (read without consuming)."""

    KEEP = RATE * 3

    def __init__(self):
        self._q = collections.deque()
        self._n = 0
        self._cv = threading.Condition()
        self._gain = Gain()
        self._carry = np.zeros(0, dtype=np.float32)
        self._level = 0.0
        self._last_feed = 0.0
        self._stream = None
        self._p = None

    def feed(self, data: np.ndarray, rate: int, channels: int) -> None:
        self._last_feed = time.time()
        x = self._gain(to_16k_mono(data, rate, channels))
        x = np.concatenate([self._carry, x])
        whole = len(x) // BLOCK * BLOCK
        self._carry = x[whole:]
        with self._cv:
            for i in range(0, whole, BLOCK):
                blk = (x[i:i + BLOCK] * 32767).astype(np.int16)
                self._level = float(np.sqrt(np.mean((blk.astype(np.float32) / 32768) ** 2)))
                self._q.append(blk)
                self._n += BLOCK
            while self._n > self.KEEP and self._q:
                self._n -= len(self._q.popleft())
            self._cv.notify_all()

    def __enter__(self):
        pa = _pa()
        self._p = pa.PyAudio()
        dev = self._p.get_default_wasapi_loopback()  # a digital copy of what the default speakers play
        rate, ch = int(dev["defaultSampleRate"]), int(dev["maxInputChannels"])

        def cb(in_data, frames, t, status):
            self.feed(np.frombuffer(in_data, dtype=np.float32), rate, ch)
            return (None, pa.paContinue)

        self._stream = self._p.open(format=pa.paFloat32, channels=ch, rate=rate, input=True,
                                    input_device_index=dev["index"], frames_per_buffer=1024, stream_callback=cb)
        return self

    def __exit__(self, *exc):
        try:
            self._stream.stop_stream()
            self._stream.close()
        finally:
            self._p.terminate()
        return False

    @property
    def level(self) -> float:
        # Windows sends nothing while nothing plays: an old loud block must not read as "still talking"
        return self._level if time.time() - self._last_feed < 0.3 else 0.0

    def flush(self) -> None:
        """Forget what was heard so far."""
        with self._cv:
            self._q.clear()
            self._n = 0
            self._carry = np.zeros(0, dtype=np.float32)

    @property
    def read_available(self) -> int:
        return self._n

    def read(self, n: int):
        out, got = [], 0
        with self._cv:
            while got < n:
                if not self._q:
                    self._cv.wait(timeout=0.05)
                    if self._q:
                        continue
                    # Windows sends nothing while nothing plays: that is silence - but only once the sound
                    # has really stopped. (Padding every short wait chopped speech into pieces: a 5-second
                    # sentence arrived as 17 seconds of fragments and was misheard.)
                    if time.time() - self._last_feed > 0.3:
                        out.append(np.zeros(n - got, dtype=np.int16))
                        got = n
                        break
                    continue
                head = self._q[0]
                take = min(n - got, len(head))
                out.append(head[:take])
                got += take
                self._n -= take
                if take == len(head):
                    self._q.popleft()
                else:
                    self._q[0] = head[take:]
        return np.concatenate(out).reshape(-1, 1), False


def _cable_device():
    """The VB-Audio cable's playback side (what WhatsApp hears as its microphone)."""
    pa = _pa()
    p = pa.PyAudio()
    try:
        wasapi = p.get_host_api_info_by_type(pa.paWASAPI)["index"]
        for i in range(p.get_device_count()):
            d = p.get_device_info_by_index(i)
            if d["hostApi"] == wasapi and d["name"].startswith(CABLE_PLAYBACK) and d["maxOutputChannels"] \
                    and not d.get("isLoopbackDevice"):
                return dict(d)
    finally:
        p.terminate()
    return None


def cable_ready() -> bool:
    return _cable_device() is not None


def play_to_cable(audio: np.ndarray, sr: int, stop: threading.Event, write=None) -> bool:
    """Speak int16 audio into the cable. Returns False if `stop` cut it short."""
    x = audio.astype(np.float32) / 32768.0
    if write is None:
        pa = _pa()
        dev = _cable_device()
        if dev is None:
            raise RuntimeError("the VB-Audio cable is not installed")
        rate, ch = int(dev["defaultSampleRate"]), min(2, int(dev["maxOutputChannels"]))
        p = pa.PyAudio()
        s = p.open(format=pa.paFloat32, channels=ch, rate=rate, output=True, output_device_index=dev["index"])
        write = s.write
    else:
        p = s = None
        rate, ch = sr, 1
    try:
        if rate != sr:
            x = np.interp(np.arange(0, len(x), sr / rate), np.arange(len(x)), x).astype(np.float32)
        frames = np.repeat(x[:, None], ch, axis=1) if ch > 1 else x[:, None]
        step = 1024
        for i in range(0, len(frames), step):
            if stop.is_set():
                return False
            write(frames[i:i + step].astype(np.float32).tobytes())
        return True
    finally:
        if s is not None:
            s.stop_stream()
            s.close()
            p.terminate()


def recognise(audio: np.ndarray):
    """Call speech -> text with AssemblyAI; None when it is not set up or fails (the caller then
    uses Jarvis's usual engine)."""
    from . import config, voice
    if not config.ASSEMBLYAI_API_KEY:
        return None
    try:
        text, confidence = voice._sync_stt(voice._trim(audio), language="en")
        return text if confidence >= 0.45 else ""
    except Exception:
        return None


class Ears:
    """One sentence from the call, recognised while it is being spoken (the call's own live
    connection, never the laptop microphone's)."""

    def __init__(self, stream=None):
        self.state = {"final": "", "interim": "", "conf": None}
        if stream is None:
            from . import live
            stream = live.AssemblyStream(self.event, language="en", words=["Jarvis", "WhatsApp", "bye"])
        self.dg = stream
        self.unclear = False

    def event(self, ev: dict) -> None:
        st = self.state
        if ev["final"]:
            st["final"] = (st["final"] + " " + ev["text"]).strip()
            st["interim"] = ""
        else:
            st["interim"] = ev["text"]
        if ev.get("confidence") is not None:
            st["conf"] = ev["confidence"]

    def said(self) -> str:
        return (self.state["final"] + " " + self.state["interim"]).strip()

    def hear(self, mic, wait_blocks: int = 150) -> str:
        from . import config, voice
        self.unclear = False
        self.state.update(final="", interim="", conf=None)
        live = bool(config.ASSEMBLYAI_API_KEY)

        def send(block) -> None:
            nonlocal live
            if live:
                try:
                    self.dg.feed(block.tobytes())
                except Exception:
                    live = False

        if live:
            try:
                self.dg.start()
            except Exception:
                live = False
        before = collections.deque(maxlen=3)  # the first syllable is quieter than the line that starts a sentence
        parts, quiet, loud, peak, floor, waited = [], 0, 0, 0.0, None, 0
        flushed = 0  # how much had been sent when the final words were last asked for

        def flush() -> None:
            nonlocal flushed
            if live and len(parts) > flushed:
                flushed = len(parts)
                try:
                    self.dg.finish(grace=0.8)
                except Exception:
                    pass
        while len(parts) < 375:  # 30 s
            block = mic.read(BLOCK)[0][:, 0]
            level = voice._rms(block)
            if not parts:
                if level < voice.SPEECH_RMS:
                    floor = level if floor is None else 0.9 * floor + 0.1 * level
                    before.append(block)
                    waited += 1
                    if waited > wait_blocks:
                        return ""
                    continue
                for b in before:
                    send(b)
                    parts.append(b)
            parts.append(block)
            send(block)
            peak = max(peak, level)
            loud += level >= voice.SPEECH_RMS
            quiet_line = max(voice.SILENCE_RMS, (floor or 0.0) * 3, min(peak * 0.3, 0.05))
            quiet = quiet + 1 if level < quiet_line else 0
            # the live words lag behind the sound: at a pause, get all of them before deciding
            # "send the report to" from "send the report"
            if quiet == END_QUIET:
                flush()
            said = self.said()
            if said:
                if quiet >= (END_QUIET if voice._looks_complete(said) else LONG_QUIET):
                    break
            elif quiet >= (BLANK_QUIET if live else END_QUIET) or (live and len(parts) >= 100):
                break
        if quiet < END_QUIET:
            flush()
        text = self.said()
        if text and self.state["conf"] is not None and self.state["conf"] < 0.45:
            text = ""  # not sure enough: ask again rather than guess
        elif not text:
            audio = np.concatenate(parts)
            text = recognise(audio)
            text = text if text is not None else voice.transcribe(audio)
        self.unclear = not text and loud >= 6  # half a second of real sound and no words
        return text

    def close(self) -> None:
        self.dg.close()


class Call:
    """One conversation on a live call."""

    def __init__(self, mic, active, synth=None, listen=None, think=None, play=None, ears=None):
        from . import voice
        self.ears = ears
        self.mic = mic
        self.active = active                       # () -> bool: is the call still on?
        self.synth = synth or voice.synth          # text -> (int16, sr)
        self.listen = listen or self._listen
        self.think = think                         # (history, speak, confirm) -> answer
        self.play = play or play_to_cable
        self.history: list = []
        self.barged = threading.Event()
        self.unclear = False

    def _listen(self) -> str:
        if self.ears is None:
            self.ears = Ears()
        text = self.ears.hear(self.mic)
        self.unclear = self.ears.unclear
        return text

    def speak(self, text: str, interruptible: bool = True) -> bool:
        """Say one sentence into the call; stop the moment the caller talks. False if interrupted."""
        text = (text or "").strip()
        if not text or self.barged.is_set():
            return False
        audio, sr = self.synth(text)
        stop = threading.Event()
        loud = [0]

        def watch():
            time.sleep(0.25)  # the first moment of Jarvis's own voice can bleed through the line
            while not stop.is_set():
                loud[0] = loud[0] + 1 if self.mic.level >= BARGE_LEVEL else 0
                if loud[0] >= 2:
                    self.barged.set()
                    stop.set()
                    return
                time.sleep(0.08)

        if interruptible:
            threading.Thread(target=watch, daemon=True).start()
        try:
            done = self.play(audio, sr, stop)
        finally:
            stop.set()
        if not done:
            from . import cancel
            cancel.request()  # the caller took the floor: the current answer stops
        return done

    def confirm(self, question: str) -> bool:
        from . import voice
        self.barged.clear()
        # the question is always heard in full, and only what is said after it can answer it
        if not self.speak(f"{question} Yes or no?", interruptible=False):
            return False
        if self.mic is not None and hasattr(self.mic, "flush"):
            self.mic.flush()
        return voice._is_yes(self.listen() or "")

    def run(self, greeting: str = "Hi, it's Jarvis. What can I do for you?", first: str = "") -> str:
        """Talk until the call ends or the caller says bye. Returns why it ended."""
        from . import brain, cancel
        think = self.think or (lambda h, speak, confirm: brain.ask(h, voice=True, speak=speak, confirm=confirm))
        if not first:
            self.speak(greeting)
        while self.active():
            self.barged.clear()
            self.unclear = False
            text, first = (first or self.listen() or "").strip(), ""
            if not text:
                if self.unclear:
                    self.speak("Sorry, I didn't catch that. Could you say it again?")
                continue
            print(f"  [call] you> {text}")
            if _BYE_RE.match(text):
                self.speak("Okay, talk soon. Bye!")
                return "bye"
            cancel.clear()
            self.history.append({"role": "user", "content": text})
            spoken: list = []

            def say(sentence: str) -> None:
                if not self.barged.is_set():
                    spoken.append(sentence)
                    self.speak(sentence)

            try:
                answer = think(self.history, say, self.confirm)
            except Exception as exc:
                answer = f"Sorry, something went wrong: {str(exc)[:80]}"
            if not spoken and answer and not self.barged.is_set():
                self.speak(answer)  # nothing was streamed: say the whole answer
            self.history.append({"role": "assistant", "content": answer or ""})
            del self.history[:-24]
            print(f"  [call] jarvis> {(answer or '')[:160]}")
        return "ended"


# ------------------------------------------------------------------ the call itself
def call_windows() -> list:
    """WhatsApp's own windows other than its main one (the call window: "Voice call")."""
    import psutil
    import uiautomation as auto
    from . import whatsapp
    main = whatsapp.find_window()
    out = []
    for t in auto.GetRootControl().GetChildren():
        try:
            if (main is None or t.NativeWindowHandle != main.NativeWindowHandle) \
                    and psutil.Process(t.ProcessId).name().lower().startswith("whatsapp"):
                out.append(t)
        except Exception:
            continue
    return out


def call_active() -> bool:
    return bool(call_windows())


def hide_call_windows() -> None:
    import ctypes
    for t in call_windows():
        ctypes.windll.user32.ShowWindow(t.NativeWindowHandle, 7)  # SW_SHOWMINNOACTIVE: out of sight, call goes on


def hang_up() -> bool:
    """End the call with WhatsApp's own control; True when the call window is gone."""
    import ctypes
    from . import whatsapp
    import uiautomation as auto

    def gone(wait: float) -> bool:
        for _ in range(int(wait / 0.25)):
            if not call_active():
                return True
            time.sleep(0.25)
        return not call_active()

    tries = [
        lambda t: whatsapp._find(t, lambda c: c.ControlTypeName == "ButtonControl"
                                 and re.search(r"\b(?:end call|hang up|leave)\b", c.Name or "", re.I) is not None, depth=40),
        lambda t: whatsapp._find(t, lambda c: c.ControlTypeName == "ButtonControl" and (c.Name or "") == "Close", depth=6),
    ]
    for find in tries:
        for t in call_windows():
            btn = find(t)
            if btn is not None:
                try:
                    btn.GetPattern(auto.PatternId.InvokePattern).Invoke()
                except Exception:
                    whatsapp._click(btn)
        if gone(2.0):
            return True
    for t in call_windows():
        ctypes.windll.user32.PostMessageW(t.NativeWindowHandle, 0x0010, 0, 0)  # WM_CLOSE
    return gone(3.0)


def wait_for_answer(call: Call, seconds: float = 45) -> str:
    """The owner picked up once they say something ("hello"). Sound alone proves nothing: the
    ringing tone is in the call sound too, and WhatsApp shows "In call" while still ringing."""
    end = time.time() + seconds
    while time.time() < end and call.active():
        text = (call.listen() or "").strip()
        if text:
            return text
    return ""


def talk_with_owner() -> str:
    """Call the owner and talk. WhatsApp's microphone must be "CABLE Output" (the owner's setting)."""
    from . import safety, voice, whatsapp
    if not cable_ready():
        return "ERROR: the VB-Audio cable is not installed, so Jarvis cannot talk on calls"
    args = {"action": "call", "to": "me"}
    out = whatsapp.run(args)
    safety.audit("whatsapp", args, "allow", out)
    if not out.startswith("calling"):
        return out
    ears = Ears()
    try:
        for _ in range(32):  # the call window can take a few seconds to appear
            if call_active():
                break
            time.sleep(0.25)
        hide_call_windows()
        with LoopbackMic() as mic:
            call = Call(mic, active=call_active, ears=ears)
            voice.synth("Hi.")  # load the voice while it rings, so the greeting comes at once
            first = wait_for_answer(call)
            if not first:
                return "no answer"
            return call.run(first="" if _HELLO_RE.match(first) else first)
    finally:
        ears.close()
        if not hang_up():
            print("  [call] could not end the call - please hang up in WhatsApp")


def start_talk_with_owner(report=print) -> bool:
    """In the background, so the voice loop / chat stays free. False if a call is already on."""
    if ON.is_set():
        return False
    ON.set()

    def go():
        from . import cancel, desktop
        try:
            desktop.init_thread()
            cancel.use(threading.Event())  # talking over Jarvis stops this call's answer, nothing else
            report(f"  [call] {talk_with_owner()}")
        except Exception as exc:
            report(f"  [call] stopped: {str(exc)[:120]}")
        finally:
            ON.clear()
    threading.Thread(target=go, name="wa-call", daemon=True).start()
    return True
