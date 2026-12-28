"""Voice self-test: synthesized speech through the REAL voice pipeline.

Piper speaks "Hey Jarvis. <command>" into a wav; the wav is replayed at
real-time pace as the microphone into jarvis.voice.run(): openWakeWord ->
live AssemblyAI -> brain -> tools (on the in-process virtual desktop, so the
real PC is never touched) -> TTS (muted).  Latency is measured from the end
of the spoken command to the start of Jarvis's answer audio.

Run:  python selftest_voice.py
"""
import os as _os
_os.environ.setdefault("JARVIS_WEB", "0")  # simulated desktop: never start a real browser
import contextlib
import io
import os
import re
import sys
import time
import wave

import numpy as np

from jarvis import brain, config, desktop, memory, recipes, safety, tools, voice
import test_virtual_desktop as vdt

TMP = config.ROOT / "tmp"
TMP.mkdir(exist_ok=True)

TIMING_RE = re.compile(
    r"\[timing\] heard -> answer ready: ([\d.]+)s\s+\(speech ([\d.]+)s, brain ([\d.]+)s(?:, first audio ([\d.]+)s)?"
)


class _PacedStream(voice._FileStream):
    """Replay a wav at real-time speed so timings match a real conversation."""

    def __init__(self, path):
        super().__init__(path)
        self.done_ts = None

    def read(self, n):
        block, _ = super().read(n)
        time.sleep(len(block) / voice.RATE)
        if self.done_ts is None and self.i >= len(self.audio):
            self.done_ts = time.perf_counter()  # last sample of the command delivered
        return block, False


def make_command_wav(text, path, gap_s: float = 0.9) -> float:
    """'Hey Jarvis.' + 1.2 s silence + the command. Returns audio seconds.

    `text` may be a list of phrases: they are spoken with a `gap_s` pause
    between them, like a person pausing mid-sentence ("open notepad and ...
    [0.9 s] ... type hello world"). That is the case the old endpointer cut
    in half.
    """
    wake, sr = voice.synth("Hey Jarvis.")

    def _say(t: str):
        audio, sr2 = voice.synth(t)
        if sr2 != sr:
            audio = np.interp(np.arange(0, len(audio), sr2 / sr), np.arange(len(audio)), audio).astype(np.int16)
        return audio

    if isinstance(text, (list, tuple)):
        parts = [wake, np.zeros(int(sr * 1.2), dtype=np.int16)]
        for i, chunk in enumerate(text):
            if i:
                parts.append(np.zeros(int(sr * gap_s), dtype=np.int16))
            parts.append(_say(chunk))
    else:
        parts = [wake, np.zeros(int(sr * 1.2), dtype=np.int16), _say(text)]
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(np.concatenate(parts).astype(np.int16).tobytes())
    return sum(len(p) for p in parts) / sr


def build_vd():
    vd = vdt.VirtualDesktop()
    vdt.make_calculator(vd)
    vdt.make_whatsapp(vd)
    vdt.make_spotify(vd)
    vd.add_window("YouTube - Google Chrome", [vdt.VCtrl("Search", "Edit", 10, 10, 200, 30)],
                  cls="Chrome_WidgetWin_1", pid=16120)
    vd.install()
    return vd


def run_case(name, command):
    vd = build_vd()

    said, say_log, wake_ts, text_ts = [], [], [None], [None]
    orig_say, orig_beep, orig_norm = voice.say, voice.beep, voice.normalize

    def spy_say(text, monitor=None, barge_in=True):
        say_log.append((time.perf_counter(), text))
        said.append(text)
        return orig_say(text, monitor=monitor, barge_in=barge_in)

    def spy_beep(*a, **k):
        if wake_ts[0] is None:
            wake_ts[0] = time.perf_counter()
        return orig_beep(*a, **k)

    def spy_norm(t):
        if text_ts[0] is None:
            text_ts[0] = time.perf_counter()
        return orig_norm(t)

    saved = {
        "say": voice.say, "beep": voice.beep, "normalize": voice.normalize,
        "_safe_write": voice._safe_write, "_warm": voice._warm,
        "remember_episode": memory.remember_episode, "lookup": recipes.lookup,
        "save": recipes.save, "audit": safety.audit, "ground": desktop.ground_foreground,
    }
    voice.say, voice.beep, voice.normalize = spy_say, spy_beep, spy_norm
    voice._safe_write = lambda data: True
    voice._warm = lambda: None
    memory.remember_episode = lambda *a, **k: None
    recipes.lookup = lambda *a, **k: None
    recipes.save = lambda *a, **k: None
    safety.audit = lambda *a, **k: None
    safety.CONSENT_PATH = TMP / "consent_selftest.json"
    safety.CONSENT_PATH.unlink(missing_ok=True)
    safety._CONSENT = None
    desktop.ground_foreground = lambda max_nodes=30: ""

    path = TMP / "selftest_cmd.wav"
    audio_secs = make_command_wav(command, path)

    buf = io.StringIO()
    stream = _PacedStream(str(path))
    t0 = time.perf_counter()
    try:
        with contextlib.redirect_stdout(buf):
            voice.run(stream=stream, once=True)
    except Exception as exc:
        print(f"  EXCEPTION {exc!r}")
    total = time.perf_counter() - t0
    out = buf.getvalue()
    speech_end = stream.done_ts or (t0 + audio_secs)

    voice.say, voice.beep, voice.normalize = saved["say"], saved["beep"], saved["normalize"]
    voice._safe_write = saved["_safe_write"]
    voice._warm = saved["_warm"]
    memory.remember_episode, recipes.lookup, recipes.save = saved["remember_episode"], saved["lookup"], saved["save"]
    safety.audit = saved["audit"]
    desktop.ground_foreground = saved["ground"]
    vd.restore()

    m = TIMING_RE.search(out)
    brain_s = float(m.group(3)) if m else None
    heard = re.search(r"you> (.*)", out)
    ans_calls = [(ts, t) for ts, t in say_log if t.strip().lower() not in ("yes?", "okay.", "cancelled.")]
    answer = ans_calls[-1][1] if ans_calls else ""
    # response latency = from the end of the spoken command to Jarvis's answer audio
    resp = (ans_calls[0][0] - speech_end) if ans_calls else None
    stt_lat = (text_ts[0] - speech_end) if text_ts[0] else None

    return {
        "name": name, "cmd": command, "woke": "[wake]" in out,
        "heard": heard.group(1) if heard else "",
        "stt": stt_lat, "brain": brain_s, "resp": resp, "total": total,
        "instant": "(instant, no model)" in out or "(instant, silent)" in out,
        "silent": "(instant, silent)" in out, "answer": answer, "out": out,
    }


def main():
    print("Warming models once...")
    voice._load_tts()
    voice._load_oww()
    voice._load_stt()
    print("Ready.\n")

    cases = [
        ("quick: time", "what time is it"),
        ("quick: pause", "pause the music"),
        ("quick: bring chrome", "bring chrome to the front"),
        ("quick: new tab in chrome", "open new tab in chrome"),
        ("plan: notepad", "open notepad and type hello world"),
        ("long: paused command", ["open notepad and", "type hello world"]),
        ("app: spotify", "play about you on spotify"),
        ("row: whatsapp", "click the chat with daniel bhai on whatsapp"),
    ]
    rows = []
    for name, cmd in cases:
        r = run_case(name, cmd)
        rows.append(r)
        print(f"[{name}] you> {r['heard']!r}  ->  jarvis> {r['answer'][:76]!r}")
        _ans = "silent (soft tick)" if r.get("silent") else f"{r['resp'] and round(r['resp'],2)}s"
        print(f"    wake={r['woke']} instant={r['instant']} | end-of-speech -> text {r['stt'] and round(r['stt'],2)}s | "
              f"-> answer audio {_ans} | brain {r['brain']}s | total {r['total']:.2f}s")
        if not r["instant"]:
            print("    LOG:", r["out"].replace("\n", " | ")[:700])

    print("\n" + "=" * 92)
    print(f"{'case':22} {'wake':5} {'instant':7} {'text@':>7} {'answer@':>8} {'brain':>6} {'total':>6}")
    for r in rows:
        f = lambda v: "-" if v is None else f"{v:.2f}"
        _a = "silent" if r.get("silent") else f(r['resp'])
        print(f"{r['name']:22} {str(r['woke']):5} {str(r['instant']):7} {f(r['stt']):>7} {_a:>8} "
              f"{f(r['brain']):>6} {r['total']:6.2f}")
    print("text@ = seconds from end of spoken command to transcript; answer@ = to first answer audio")
    print("=" * 92)


if __name__ == "__main__":
    main()
