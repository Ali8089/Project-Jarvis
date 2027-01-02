"""Voice — talk to Jarvis, out loud.

The loop:

    wake word ("hey jarvis")  ->  record your sentence  ->  whisper turns it
    into text  ->  brain answers  ->  piper speaks the answer

All local and free: openWakeWord for the wake word, faster-whisper for the
ears, Piper for the mouth. Each one is a separate piece so a cloud engine can
replace any of them later without touching the rest.

Run it:

    python -m jarvis.voice              # full hands-free loop
    python -m jarvis.voice --once       # listen for one sentence, answer, exit
    python -m jarvis.voice --say "hi"   # just speak
    python -m jarvis.voice --text "what time is it"   # skip the mic, speak the answer
"""

import io
import itertools
import json
import queue
import re
import sys
import threading
import time
import wave
from collections import deque

import numpy as np

from . import brain, cancel, config, memory, router, tasks, voice_id, wa_chat
from . import mode as jmode

# ---------------------------------------------------------------- settings

VOICE_MODEL = config.ROOT / "voices" / "en_GB-alan-medium.onnx"
VOICE_MODEL_HI = config.ROOT / "voices" / "hi_IN-pratham-medium.onnx"
WHISPER_MODEL = "small.en"
WAKE_MODEL = "hey_jarvis"
WAKE_THRESHOLD = 0.5

RATE = 16000          # what the wake word and whisper expect
BLOCK = 1280          # 80 ms of audio
SPEECH_RMS = 0.02     # above this = someone is talking
SILENCE_RMS = 0.012   # below this = quiet
SILENCE_BLOCKS = 20   # ~1.6 s of quiet ends the sentence — gives you time to think mid-sentence
MAX_BLOCKS = 200      # ~16 s cap
BARGE_RMS = 0.06      # normal speaking voice interrupts (our own voice is told apart by the echo match)
FOLLOW_RMS = 0.045    # speech that starts a follow-up (above music/room noise)
WAKE_PREROLL_BLOCKS = 20  # ~1.6 s of audio before the wake word fired
FOLLOWUP_SECONDS = 25  # how long the conversation stays open after an answer (60 s caught too much side-talk)

_tts = None
_tts_hi = None
_stt = None
_oww = None

# Things Jarvis said recently, and when it stopped speaking — used to ignore
# its own echo and to keep the follow-up window from firing on music.
_SAID: deque = deque(maxlen=40)
_LAST_SPOKE_TS = 0.0
_SPEAKING = False  # say() (or a spoken yes/no) owns the mic: the work listener must not read it
_MIC = threading.Lock()  # held for one listener read, so two threads never read the mic at once
_BARGED = threading.Event()  # say() was talked over: the captured audio is the next command

# Words that mean "stop what you are doing" — they cut speech and close the
# conversation instead of being sent to the model.
_STOP_RE = re.compile(
    r"^\W*(?:jarvis[,\s]+)?(?:stop|stop it|stop talking|wait|quiet|shut up|cancel|"
    r"ruko|bas|chup|enough)(?: please)?\W*$",
    re.I,
)

# The last captured audio and STT confidence, so the caller can run speaker
# verification and a low-confidence check on the exact clip.
_LAST_AUDIO = None
_LAST_CONF = None
_LAST_CONF_KIND = None  # "dg" (AssemblyAI 0..1) or "whisper" (avg logprob)


def _low_confidence() -> bool:
    """Was the last transcript uncertain enough that it may be misheard?"""
    if _LAST_CONF is None:
        return False
    if _LAST_CONF_KIND == "dg":
        return _LAST_CONF < 0.80
    return _LAST_CONF < -1.0


def _very_low_confidence() -> bool:
    """So uncertain that it must not be acted on at all."""
    try:
        c = float(_LAST_CONF) if _LAST_CONF is not None else None
    except Exception:
        return False
    return c is not None and (
        (_LAST_CONF_KIND == "dg" and c < 0.35) or (_LAST_CONF_KIND == "whisper" and c < -1.2)
    )


def _take_mic() -> None:
    """Claim the mic for speaking or for a spoken yes/no."""
    global _SPEAKING
    _SPEAKING = True
    with _MIC:  # a listener read already under way finishes first
        pass

# Ways the wake phrase comes back from the transcriber. Longest first.
WAKE_WORDS = ("hey jarvis", "hi jarvis", "ok jarvis", "okay jarvis", "hey, jarvis", "jarvis")

# A transcript that is ONLY the wake phrase (in any spelling): "h, jarvis.",
# "hey jarvis", "jarvis." — nothing was asked, so do not send it to the model.
_WAKE_ONLY = re.compile(r"^\W*(?:hey|hi|h|ok|okay|yo)?\W*jarvis\W*$", re.I)


def strip_wake(text: str) -> str:
    """Remove the wake phrase from the start of a transcript.

    People say "Hey Jarvis, what time is it?" in one breath, and the
    transcriber hears the wake phrase too. We only want the question.
    """
    t = (text or "").strip()
    if not t:
        return ""
    if _WAKE_ONLY.match(t):
        return ""
    low = t.lower()
    for word in WAKE_WORDS:
        idx = low.find(word)
        # "hey jarvis" near the start (the wake pre-roll can carry a stray word
        # before it); a bare "jarvis" only at the very start ("stop dictation jarvis")
        if idx != -1 and idx <= (25 if " " in word else 2):
            t = t[idx + len(word):].lstrip(" ,.!?-—")
            break
    return t.strip()


def _safe_write(data) -> bool:
    """Write audio to the speaker; if the device vanished (unplugged headphones,
    Bluetooth drop), reopen it and try once more instead of crashing."""
    global _OUT
    for attempt in (1, 2):
        try:
            _out().write(data)
            return True
        except Exception as exc:
            try:
                _OUT.stop()
                _OUT.close()
            except Exception:
                pass
            _OUT = None
            if attempt == 2:
                print(f"  (speaker unavailable: {str(exc)[:60]})")
    return False


def beep(freq: int = 880, ms: int = 70) -> None:
    """A short tone that says 'I heard you' — faster than words."""
    t = np.linspace(0, ms / 1000, int(22050 * ms / 1000), endpoint=False)
    tone = (np.sin(2 * np.pi * freq * t) * 0.2 * 32767).astype(np.int16)
    _safe_write(tone)


_OUT = None


def _out():
    """One output stream, kept open for the life of the process.

    Opening an audio device costs about a second, so we do it once instead of
    on every sentence.
    """
    global _OUT
    if _OUT is None:
        import sounddevice as sd

        _OUT = sd.OutputStream(samplerate=22050, channels=1, dtype="int16")
        _OUT.start()
    return _OUT


def _rms(block: np.ndarray) -> float:
    return float(np.sqrt(np.mean((block.astype(np.float32) / 32768.0) ** 2)))


def _load_tts():
    global _tts
    if _tts is None:
        from piper import PiperVoice

        _tts = PiperVoice.load(str(VOICE_MODEL))
    return _tts


def _load_tts_hi():
    """Hindi voice for Hindi/Hinglish replies, when the model is installed."""
    global _tts_hi
    if _tts_hi is None:
        from piper import PiperVoice

        _tts_hi = PiperVoice.load(str(VOICE_MODEL_HI))
    return _tts_hi


def _is_hindi(text: str) -> bool:
    """Devanagari, or mostly Hindi words written in Latin letters."""
    if re.search(r"[\u0900-\u097f]", text or ""):
        return True
    hinglish = set(
        "hai hain tha thi nahi nahin kya kyun kyon haan aur toh bhi abhi kuch koi baat kar karo "
        "karna karenge karunga raha rahi rahe gaya gayi bolo batao theek thik accha acha aap tum "
        "mujhe aapka aapki aapko kaise kaisa kab kahan yeh woh mein ka ki ke ko se ne lekin".split()
    )
    words = re.findall(r"[a-z]+", (text or "").lower())
    hits = sum(1 for w in words if w in hinglish)
    return hits >= 2 and hits >= 0.25 * len(words)


def _load_stt():
    global _stt
    if _stt is None:
        from faster_whisper import WhisperModel

        _stt = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")
    return _stt


_stt_big = None


def _load_stt_big():
    """The slower, more accurate model — loaded only when a sentence looked garbled."""
    global _stt_big
    if WHISPER_MODEL == "small.en":
        return _load_stt()  # the primary model IS the accurate one now
    if _stt_big is None:
        from faster_whisper import WhisperModel

        _stt_big = WhisperModel("small.en", device="cpu", compute_type="int8")
    return _stt_big


def _load_oww():
    global _oww
    if _oww is None:
        from openwakeword.model import Model
        from openwakeword.utils import download_models

        download_models(model_names=[WAKE_MODEL])
        _oww = Model(wakeword_models=[WAKE_MODEL], inference_framework="onnx")
    return _oww


# ---------------------------------------------------------------- mouth

def _clean(text: str) -> str:
    for ch in ("*", "_", "`", "#"):
        text = text.replace(ch, "")
    return text.replace("→", "to").strip()


def synth(text: str) -> tuple:
    """Text -> (int16 samples, sample rate)."""
    from piper import SynthesisConfig

    buf = io.BytesIO()
    # length_scale below 1 = a slightly brisker speaking rate
    cfg = SynthesisConfig(length_scale=0.92)
    voice = None
    if VOICE_MODEL_HI.exists() and _is_hindi(text):
        try:
            voice = _load_tts_hi()
        except Exception:
            voice = None
    if voice is None:
        voice = _load_tts()
    with wave.open(buf, "wb") as wf:
        voice.synthesize_wav(_clean(text), wf, syn_config=cfg)
    buf.seek(0)
    with wave.open(buf, "rb") as wf:
        sr = wf.getframerate()
        data = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).copy()
    return data, sr


def _echo_match(mic: np.ndarray, ref: np.ndarray, pos: int) -> float:
    """How strongly a mic block matches what Jarvis is playing right now (0..1).

    Normalised cross-correlation of the mic block against the TTS reference
    near the current playback position (searching +/-0.6 s for output latency
    and room delay). Jarvis's own voice leaking back through the speakers
    correlates strongly; a person talking over it does not.
    """
    n = len(mic)
    if n == 0 or len(ref) < n:
        return 0.0
    m = mic.astype(np.float32)
    mn = float(np.linalg.norm(m))
    if mn < 1e-6:
        return 0.0
    best = 0.0
    step = 320  # 20 ms
    for lag in range(-9600, 9601, step):
        s = pos + lag
        if s < 0 or s + n > len(ref):
            continue
        seg = ref[s:s + n]
        sn = float(np.linalg.norm(seg))
        if sn < 1e-6:
            continue
        c = float(np.dot(m, seg)) / (mn * sn)
        if c > best:
            best = c
    return best


ECHO_CORR = 0.30  # above this the mic block is Jarvis's own voice, not the user


def say(text: str, monitor=None, barge_in: bool = True):
    """Speak the text.

    If `monitor` is an open input stream (the one the main loop already has),
    we listen while speaking and stop the moment the user starts talking.
    Returns the audio captured from the interruption (to be transcribed as the
    next command), or None if it finished normally.

    Barge-in is echo-aware: a block that correlates with the TTS audio being
    played (Jarvis's own voice from the speakers) is ignored. Without this the
    mic echo tripped the 0.09 RMS threshold and Jarvis interrupted ITSELF
    mid-sentence, cutting its own answer short.
    """
    global _LAST_SPOKE_TS, _SPEAKING
    _SAID.append((time.time(), text))
    data, sr = synth(text)
    if sr != 22050:  # keep the shared output stream happy
        data = np.interp(np.arange(0, len(data), sr / 22050), np.arange(len(data)), data).astype(np.int16)
    if not barge_in or monitor is None:
        _safe_write(np.ascontiguousarray(data))
        _LAST_SPOKE_TS = time.time()
        return None

    # TTS reference at the mic's rate (16 kHz), used to recognise our own echo.
    ref16 = np.interp(
        np.arange(0, len(data) * RATE / 22050, RATE / 22050),
        np.arange(len(data)),
        data.astype(np.float32),
    ) / 32768.0
    sent16 = [0]  # how many 16 kHz samples have been handed to the speaker

    stop = threading.Event()
    heard: list = []

    def watch() -> None:
        loud = 0
        try:
            while not stop.is_set():
                block, _ = monitor.read(1600)
                if stop.is_set():
                    return
                mono = block[:, 0]
                if sent16[0] == 0:
                    # nothing has been played yet: any sound here is stale
                    # mic audio, never an interruption of this sentence.
                    loud = 0
                    continue
                heard.append(mono)
                level = _rms(mono)
                if level > 0.015 and _echo_match(mono, ref16, sent16[0]) > ECHO_CORR:
                    loud = 0  # our own voice from the speakers — not an interruption
                    continue
                loud = loud + 1 if level > BARGE_RMS else 0
                if loud >= 2:  # ~0.2 s of speech = you want the floor: stop at once
                    stop.set()
                    return
        except Exception:
            return

    _take_mic()
    watcher = threading.Thread(target=watch, daemon=True)
    chunk = 2205  # 0.1 s
    interrupted = False
    try:
        # Drop audio already sitting in the input buffer: while Jarvis was
        # thinking, the mic kept capturing the user's own command (and room
        # noise). Reading that now looks like someone talking over Jarvis and cut
        # the answer off before its first word ("(interrupted)" on single-sentence
        # replies in the 24 Dec live session).
        try:
            for _ in range(3):
                avail = int(getattr(monitor, "read_available", 0) or 0)
                if avail <= 0:
                    break
                monitor.read(avail)
        except Exception:
            pass
        watcher.start()
        for i in range(0, len(data), chunk):
            if stop.is_set():
                interrupted = True
                break
            if not _safe_write(np.ascontiguousarray(data[i:i + chunk])):
                break
            sent16[0] = min(len(ref16), int((i + chunk) * RATE / 22050))
    finally:
        stop.set()
        if watcher.is_alive():
            watcher.join(timeout=1.0)  # its last read ends before anyone else reads
        _LAST_SPOKE_TS = time.time()
        if interrupted and heard:
            _BARGED.set()  # before _SPEAKING clears, so the listener never reads first
        _SPEAKING = False
    if interrupted:
        try:
            out = _out()
            out.abort()   # drop the rest of the audio immediately
            out.start()   # ...and be ready to speak again
        except Exception:
            pass
        print("  (interrupted)")
        # give back the last ~1.5 s of what the mic heard, so the words you
        # spoke over Jarvis become the next command
        return np.concatenate(heard[-15:]) if heard else None
    return None


ECHO_TAIL_S = 0.3  # after Jarvis stops speaking, the room is still sounding


def _echo_word(heard: str, began: float) -> bool:
    """One word of Jarvis's last sentence, heard the moment it ended (a real answer is a word of its own, or yes/no)."""
    words = re.findall(r"[a-z0-9']+", (heard or "").lower())
    if len(words) != 1 or not _SAID or time.time() - _LAST_SPOKE_TS - (time.perf_counter() - began) > 0.8:
        return False
    return words[0] not in ("yes", "no", "okay", "ok", "stop", "sure") and words[0] in re.findall(r"[a-z0-9']+", _SAID[-1][1].lower())[-3:]


def _is_echo(heard: str) -> bool:
    """True when the transcript is only Jarvis's own recent words."""
    words = re.findall(r"[a-z0-9']+", (heard or "").lower())
    h = set(words)
    if len(h) < 2:
        return False
    runs = {tuple(words[i:i + 4]) for i in range(len(words) - 3)}
    now = time.time()
    just_spoke = now - _LAST_SPOKE_TS < 2.0
    for ts, text in _SAID:
        if now - ts > 20:
            continue
        t = re.findall(r"[a-z0-9']+", (text or "").lower())
        # four words in a row are a quotation; a looser overlap only counts
        # while our own voice can still be in the mic
        if any(tuple(t[i:i + 4]) in runs for i in range(len(t) - 3)):
            return True
        if just_spoke and len(h & set(t)) / len(h) >= 0.7:
            return True
    return False


# ---------------------------------------------------------------- ears

def _trim(audio: np.ndarray) -> np.ndarray:
    """Cut the trailing silence so whisper has less audio to chew on."""
    blocks = len(audio) // BLOCK
    last = 0
    for i in range(blocks):
        if _rms(audio[i * BLOCK:(i + 1) * BLOCK]) > SILENCE_RMS:
            last = i
    end = min(len(audio), (last + 2) * BLOCK)
    return audio[:end] if end >= BLOCK else audio[:0]


# Classic Whisper hallucinations on silence, music or background video. Compared
# WITHOUT punctuation and case: "Thank you for watching." slipped past the old
# exact-match set (which had no trailing period) and Jarvis answered it.
_JUNK = {
    "thank you", "thanks", "thank you very much", "thank you so much",
    "thanks for watching", "thank you for watching", "thanks for watching!",
    "you", "bye", "bye bye", "see you next time", "see you in the next video",
    "please subscribe", "subscribe", "like and subscribe", "subtitles by the amara org community",
}


def _is_junk(text: str) -> bool:
    t = re.sub(r"[^a-z' ]+", " ", (text or "").lower())
    t = " ".join(t.split())
    return t in _JUNK


# Fillers people say while thinking. They add nothing and, worse, they push the
# real command further from the start of the sentence, which is where the quick
# commands and the tool router look for it.
_FILLERS = re.compile(r"\b(um+|uh+|erm+|hmm+|ah+|er+|so yeah|okay so|ok so|hey so)\b", re.I)
# These carry meaning in a sentence ("videos like this one", "tell Sara I like it", "what kind of phone"), so they go
# only between commas or as a lead-in.
_SOFT = r"(?:like|basically|actually|literally|i mean|you know|sort of|kind of|well)"
_SOFT_FILLERS = re.compile(rf",\s*{_SOFT}\s*(?=,)|^\W*(?:(?:so like|basically|actually|literally|i mean|{_SOFT},)[\s,]+)+", re.I)

# Speech-to-text spells these as two words or a near-miss far more often than
# it gets them right. Fixing them here costs nothing and stops the model from
# having to guess which app was meant.
_MISHEARD = {
    "note pad": "notepad", "note pair": "notepad", "note pen": "notepad",
    "note pat": "notepad", "no pad": "notepad", "not pad": "notepad",
    "calc": "calculator", "cal": "calculator",
    "spot ify": "spotify", "spotty": "spotify", "spot if i": "spotify",
    # NOTE: never map "you to" / "you two" -> "youtube". That rewrote ordinary
    # sentences ("i didn't ask you to maximize it" -> "i didn't ask youtube
    # maximize it"), confused the model, and made it remember a fake rule
    # about YouTube. Only real YouTube spellings are mapped.
    "you tube": "youtube", "utube": "youtube", "you tub": "youtube",
    "go long": "scroll down", "go long now": "scroll down now",
    "what's app": "whatsapp", "whats app": "whatsapp",
    "g mail": "gmail", "gee mail": "gmail",
    "chrome browser": "chrome", "google chrome": "chrome",
    "maximise": "maximize", "minimise": "minimize",
    "skep": "skip", "skipp": "skip", "paws": "pause", "pouse": "pause",
    "crome": "chrome", "chrom": "chrome", "krome": "chrome",
    "spotifiy": "spotify", "spotifi": "spotify",
    "whatsap": "whatsapp", "whatsappp": "whatsapp",
    "note bad": "notepad",
    "clawed": "claude",
}

# Devanagari means the user spoke Urdu/Hindi. Jarvis answers in that language,
# but the transcript must not be left in Devanagari: the tool router and the
# quick commands match Latin words only.
_DEVANAGARI = re.compile(r"[\u0900-\u097F]")


# "minimize cloud" is the Claude app; "cloud" anywhere else is left alone
_CLOUD_RE = re.compile(r"\b(minimi[sz]e|maximi[sz]e|bring|focus|switch to|close|open|launch) (the )?cloud(?=\s*(?:$|[.,!?]|and\b|app\b|to\b|in\b|on\b))|\b()(the )?cloud(?= app\b)", re.I)


def normalize(text: str) -> str:
    """Clean a raw transcript so the router and the model see the command.

    Pure string work, no model call, so it costs microseconds. Three jobs:

    1. drop fillers ("um so like open notepad" -> "open notepad"), which also
       moves the verb back to the front where the quick commands look for it;
    2. repair the app names speech-to-text habitually mangles ("note pad");
    3. tidy the spacing and punctuation left behind.

    It never invents words: anything it cannot map is passed through untouched.
    """
    t = (text or "").strip()
    if not t:
        return ""
    t = _CLOUD_RE.sub(lambda m: f"{m.group(1)} {m.group(2) or ''}claude" if m.group(1) else f"{m.group(4) or ''}claude", t)
    if _DEVANAGARI.search(t):
        # Leave Hindi/Urdu text alone; it is handled by the model, not here.
        return t
    t = _SOFT_FILLERS.sub(" ", _FILLERS.sub(" ", t))
    t = re.sub(r"(?:\s*,){2,}", ",", t)  # what a filler between commas leaves ("bring, uh, claude")
    # Repair mangled app names. Longest key first, and each word is replaced at
    # most once: an unguarded pass turned "you tube" into "yoyoutube" because
    # "you to" also matched inside the result.
    low = t.lower()
    for wrong in sorted(_MISHEARD, key=len, reverse=True):
        if wrong in low:
            low = re.sub(r"\b" + re.escape(wrong) + r"\b", _MISHEARD[wrong], low)
    t = low
    # "green" is how "chrome" comes back when said quickly ("bring green to the
    # front"). Only in window/launch context, so "play green day" stays intact.
    if re.search(r"\b(green|greens|grin)\b", t) and re.search(r"\b(front|window|browser|bring|open|close|focus|switch|tab)\b", t):
        t = re.sub(r"\b(green|greens|grin)\b", "chrome", t)
    # AssemblyAI hears "you do" / "you to" as "youtube" ("i said youtube do not
    # have to repeat", "when youtube are trying to paste"). In reported-speech
    # context that is always "you", never the video site.
    t = re.sub(
        r"\b(said|say|saying|asked|ask|asking|told|tell|telling|want|wanted|need|needed|"
        r"think|thought|know|knew|hope|wish|that|when|why|if|how|what|let|make|made)\s+youtube\s+"
        r"(?=(do|don'?t|did|didn'?t|are|aren'?t|were|have|has|had|can|could|will|would|should|"
        r"must|not|to|just|only|be|need|want|keep|stop|go|come|take|give|tell|show|open|close|"
        r"move|scroll|click|type|paste|copy)\b)",
        r"\1 you ", t)
    t = re.sub(r"\byoutube\s+(fucking|freaking)\b", r"you \1", t)
    # "open up the notepad" / "open the notepad" -> "open notepad"
    t = re.sub(r"\b(open|close|launch|start) (?:up )?(?:the |a |an )?", r"\1 ", t, flags=re.I)
    t = re.sub(r"\s+([,.!?])", r"\1", t)
    t = re.sub(r"\s{2,}", " ", t).strip(" ,;-")
    # A filler at the very start leaves dangling conjunctions ("so can you...",
    # "and then close chrome"). Strip them repeatedly, since they stack.
    while True:
        stripped = re.sub(r"^(?:so|and|but|then|well|okay|ok)\s+", "", t, flags=re.I)
        if stripped == t:
            break
        t = stripped
    return t.strip()


def _plausible(text: str) -> str:
    """Drop the nonsense Whisper invents when it is fed music or silence."""
    t = (text or "").strip()
    if _is_junk(t):
        return ""
    if len(re.findall(r"(f\*+|fuck|bitch|shit)", t.lower())) >= 2:
        return ""
    # Whisper loops a short phrase on music/noise. Two shapes seen in the wild:
    # a word three times running ("pause pause pause") and a cycle that
    # repeats ("vote, skip, pause, volume, pause, volume"). Real speech does
    # neither, so treat them as hallucination rather than as a command.
    words = re.findall(r"[a-z']+", t.lower())
    if len(words) >= 3:
        for i in range(len(words) - 2):
            if words[i] == words[i + 1] == words[i + 2]:
                return ""
    # Whisper loops a short phrase on noise: "q & a q & a q & a q & a".
    if len(words) >= 6:
        for cycle in (2, 3):
            unit = words[:cycle]
            reps = sum(1 for k in range(0, len(words) - cycle + 1, cycle) if words[k:k + cycle] == unit)
            if reps >= 3:
                return ""
    if len(words) >= 3:
        # The same media command word twice in one utterance is the cycle
        # signature. Deliberately narrow: "open chrome and open notepad" is a
        # real request, so only words that are never legitimately repeated
        # count here.
        for w in ("skip", "pause", "volume", "mute", "unmute", "next", "resume"):
            if words.count(w) >= 2:
                return ""
    return t


def _sync_stt(audio: np.ndarray, language: str = None) -> tuple:
    """A recorded clip to AssemblyAI in one request: (text, confidence)."""
    import requests

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(RATE)
        wf.writeframes(audio.astype(np.int16).tobytes())
    lang = (language or getattr(config, "STT_LANG", "multi")).split("-")[0].lower()
    options = {"language_codes": ["en", "ur", "hi"] if lang == "multi" else [lang]}
    r = requests.post(
        "https://sync.assemblyai.com/v1/transcribe",
        headers={"Authorization": config.ASSEMBLYAI_API_KEY, "X-AAI-Model": "universal-3-6-pro"},
        files=[("config", (None, json.dumps(options), "application/json")),
               ("audio", ("speech.wav", buf.getvalue(), "audio/wav"))],
        timeout=10,
    )
    r.raise_for_status()
    got = r.json()
    return (got.get("text") or "").strip(), got.get("confidence", 1.0)


_NAME_RE = re.compile(r"^\W*(?:(?:hey|hi|hello|ok|okay|yo|oi|so)\W+){0,2}(?:jarvis|javis|jervis|jarvas|jarvi|jarvish)\b\W*", re.I)


def _transcribe_local(audio: np.ndarray) -> str:
    """On-PC transcription only (nothing uploaded): used to hear whether Jarvis is being called."""
    trimmed = _trim(audio)
    if len(trimmed) < RATE // 4:
        return ""
    arr = trimmed.astype(np.float32) / 32768.0
    parts = list(_load_stt().transcribe(arr, beam_size=1, language="en", without_timestamps=True,
                                        initial_prompt="Jarvis.")[0])
    return " ".join(p.text.strip() for p in parts).strip()


def _quick_words(audio: np.ndarray) -> str:
    """The first words of a short clip, on this PC only. The model is given just the clip, not the 30 s of silence
    it normally pads to: 0.15 s instead of 2 s, the same words."""
    import ctranslate2
    from faster_whisper.tokenizer import Tokenizer

    model = _load_stt()
    size = RATE * (2 if len(audio) <= RATE * 2 else 3)
    clip = np.zeros(size, dtype=np.float32)
    clip[:min(size, len(audio))] = audio[:size].astype(np.float32) / 32768.0
    frames = np.ascontiguousarray(model.feature_extractor(clip)[None, :, :size // 160].astype(np.float32))
    words = Tokenizer(model.hf_tokenizer, model.model.is_multilingual, task="transcribe", language="en")
    prompt = model.get_prompt(words, words.encode(" Jarvis."), without_timestamps=True)
    out = model.model.generate(model.model.encode(ctranslate2.StorageView.from_array(frames)), [prompt], beam_size=1,
                               max_length=len(prompt) + 16)[0]
    return words.decode(out.sequences_ids[0]).strip()


def _since_silence(blocks: list) -> list:
    """The end of `blocks` from where this speech began (a pause inside a phrase is part of it), with a little before."""
    start, quiet = len(blocks), 0
    for i in range(len(blocks) - 1, -1, -1):
        if _rms(blocks[i]) > SILENCE_RMS:
            start, quiet = i, 0
        else:
            quiet += 1
            if quiet > 4:
                break
    return blocks[max(0, start - 2):]


def _hear_name(stream, blocks: list):
    """Somebody is speaking. Listen on, and as soon as it is clear that Jarvis is being called return what was said so
    far, while they are still talking. None when it is not for Jarvis. Nothing is uploaded here."""
    parts, quiet, checked = list(blocks), 0, 0
    while True:
        enough = len(parts) >= 13 and len(parts) - checked >= 6  # a look after ~1 s of it, then every ~0.5 s
        if enough or quiet >= 5:
            checked = len(parts)
            if _called_by_name(_quick_words(np.concatenate(parts))):
                return np.concatenate(parts)
            if quiet >= 5 or len(parts) >= 30:  # it is over, or it did not begin with the name
                return None
        block = stream.read(BLOCK)[0][:, 0]
        parts.append(block)
        quiet = quiet + 1 if _rms(block) < SILENCE_RMS * 1.5 else 0


def _called_by_name(text: str) -> bool:
    """'Jarvis, can you...', 'Hey Jarvis, wake up...': its name within the first words."""
    return bool(_NAME_RE.match(text or ""))


def transcribe(audio: np.ndarray) -> str:
    """int16 audio at 16 kHz -> text."""
    global _LAST_CONF, _LAST_CONF_KIND
    _LAST_CONF = None
    _LAST_CONF_KIND = None
    trimmed = _trim(audio)
    if len(trimmed) < RATE // 4:
        return ""
    if getattr(config, "STT_ENGINE", "local") == "assemblyai" and config.ASSEMBLYAI_API_KEY:
        try:
            text = _sync_stt(trimmed)[0]
            if text:
                return _plausible(text)
        except Exception as exc:
            print(f"  (assemblyai failed, using local: {str(exc)[:70]})")
    arr = trimmed.astype(np.float32) / 32768.0
    model = _load_stt()
    kwargs = dict(
        beam_size=1,
        language="en",
        without_timestamps=True,
        # Proper nouns only. This prompt used to end with "skip, pause, volume,
        # gana" and Whisper duly invented "vote, skip, pause, volume, pause,
        # volume." when it was fed music. A prompt must never contain the very
        # command words we are trying to detect.
        initial_prompt="Jarvis, Notepad, Spotify, WhatsApp, Chrome, Calculator, YouTube, Payphone, Maroon 5, One Direction, Khasara, Murtaza Qizilbash.",
    )
    parts = list(model.transcribe(arr, **kwargs)[0])
    text = _plausible(" ".join(s.text.strip() for s in parts).strip())
    # Confidence check: if the fast model was unsure, re-do it with the bigger
    # one. Most sentences never pay this cost; the garbled ones get a second look.
    worst = min((s.avg_logprob for s in parts), default=-1.0)
    _LAST_CONF = worst
    _LAST_CONF_KIND = "whisper"
    if WHISPER_MODEL != "small.en" and (not text or worst < -0.75) and len(arr) < RATE * 8:  # second look only when the primary is the fast model
        try:
            big = _load_stt_big()
            parts2 = list(big.transcribe(arr, **kwargs)[0])
            text2 = " ".join(s.text.strip() for s in parts2).strip()
            text2 = _plausible(text2)
            if text2:
                print(f"  (re-heard with the bigger model, conf {worst:.2f})")
                return text2
        except Exception:
            pass
    return text


MAX_SPEECH_BLOCKS = 400  # hard cap: ~32 s of speech per command (long multi-step requests were cut at ~13 s)
# Music never goes quiet, so a follow-up triggered by a track kept the
# recorder open for its full 13.6 s cap - 11.7 s of measured dead time before
# Jarvis even started thinking ("my turn." took 16.7 s of "speech" time).
# These bound a real utterance: no command needs more than ~8 s to say, and a
# stretch of near-constant loudness is music, not a person talking.
MAX_UTTERANCE_BLOCKS = 380   # ~30 s: long multi-step requests were cut at 12 s (music is caught by FLAT_BLOCKS)
# AssemblyAI needs roughly a second to start returning interims, so the budget
# must be comfortably longer than that or a short command gets cut off before
# it is ever heard. 4 s of audio with nothing recognised = genuinely not speech.
NO_SPEECH_BLOCKS = 50
FLAT_BLOCKS = 25             # ~2 s of unchanging loudness = background audio
# Adaptive endpointing. A pause ends the turn at once when the words so far
# read like a finished request; after "open chrome and" (or any connector) it
# keeps listening through the pause instead of acting on half a sentence.
EARLY_QUIET = 4      # 0.32 s - one word may be the start of a longer sentence
# A wrong guess costs little: when they go on speaking before Jarvis has said anything, both halves become one request.
QUIET_DONE = 4       # 0.32 s — AssemblyAI marked the segment final AND words look complete
QUIET_SHORT = 7      # 0.56 s — words look like a finished request (unfinished ones wait QUIET_LONG)
QUIET_LONG = 36      # 2.88 s — mid-sentence pause, give the speaker time to continue
QUIET_BLANK = 14     # 1.12 s — speech-level audio but no words recognised yet


def record_sentence(stream, first: np.ndarray = None, wait_blocks: int = 100, quiet_blocks: int = None) -> np.ndarray:
    """Read from an open 16 kHz stream until the speaker stops.

    Waits up to `wait_blocks` (~8 s) for speech to start, then collects until
    quiet — measured RELATIVE to how loud this sentence was, so music or fan
    noise in the room does not keep the recorder open for 16 seconds.
    Hard cap ~4.8 s.
    """
    chunks = []
    if first is not None:
        chunks.append(first)
    started = False
    quiet = 0
    peak = 0.0
    floor = None
    for i in range(MAX_BLOCKS):
        block, _ = stream.read(BLOCK)
        block = block[:, 0]
        level = _rms(block)
        if not started:
            if level < SPEECH_RMS:
                floor = level if floor is None else 0.9 * floor + 0.1 * level
                if i >= wait_blocks:
                    break
                continue
            started = True
        chunks.append(block)
        peak = max(peak, level)
        # quiet = the room's own noise floor (x3), with a loud-music guard capped
        # at 0.05 so soft trailing words are never mistaken for silence
        quiet_line = max(SILENCE_RMS, (floor or 0.0) * 3, min(peak * 0.3, 0.05))
        quiet = quiet + 1 if level < quiet_line else 0
        if quiet >= (quiet_blocks or SILENCE_BLOCKS):
            break
        if len(chunks) >= MAX_SPEECH_BLOCKS:
            break
    return np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.int16)


_UNFINISHED = {
    "and", "or", "but", "to", "the", "a", "an", "then", "with", "for", "of", "in", "on", "at",
    "my", "your", "please", "uh", "um", "hmm", "so", "about", "from", "by", "as", "if", "when",
    "what", "how", "jarvis", "hey",
    # ASR spellings of a spoken connector at a pause ("... and" -> "anne",
    # "n", "en"): a misheard "and" must not look like a finished request.
    "anne", "ann", "en", "an", "n", "nd", "ane", "uhh", "ah", "er", "erm",
}


def _looks_complete(text: str) -> bool:
    """Has the speaker finished their thought, or just paused mid-sentence?"""
    t = (text or "").strip().lower()
    if not t:
        return False
    if t[-1] in ",;:-":
        return False
    words = re.findall(r"[a-z']+", t)
    if not words:
        return False
    if words[-1] in _UNFINISHED:
        return False
    if re.search(r"\b(?:i think|i mean|i guess|because i|so that|and then|like i said|you know)$", " ".join(words)):
        return False
    if len(words) <= 2 and words[0] in {"jarvis", "hey", "um", "uh", "hmm", "so"}:
        return False
    return True


def _early_ok(text: str, allow_app: bool = True) -> bool:
    """True for quick commands that carry no argument - safe to act on a partial transcript.

    Only one or two words: anything longer may be the start of a longer
    request, so it waits for the end of the sentence."""
    low = (text or "").lower().strip(" ?.!,?")
    if len(low) < 3 or len(_core(low).split()) > 2:
        return False
    if _slow_scroll_cmd(low):
        return True
    cmd = _command(low)
    if not cmd:
        return False
    kind, m = cmd
    if kind == "open":
        return allow_app and bool(_win_app(m.group("app")))
    if not allow_app and _win_app(_core(low)):
        return False  # "minimize claude" may go on "...and open notepad": wait for the sentence
    # closing can be the start of "close the window after you save it": wait for the whole sentence
    return kind not in ("spotify", "youtube", "play", "gana", "focus", "front", "close_tab", "close_window")


def _capture_batch(stream, first: np.ndarray = None, wait_blocks: int = 100) -> str:
    """Record one sentence, transcribing while you speak.

    Quick commands (time, pause, skip, volume, maximize...) are detected from a
    partial transcript and executed immediately - before you finish the sentence.
    Longer requests wait for you to stop, then transcribe the whole thing.
    If the sentence ends mid-thought ("...and") it keeps listening for the rest.
    """
    import concurrent.futures

    global _LAST_AUDIO
    parts = []
    if first is not None:
        parts.append(first)
    started, quiet, peak, floor = False, 0, 0.0, None
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    fut = None
    early = ""
    try:
        for i in range(MAX_BLOCKS):
            try:
                block, _ = stream.read(BLOCK)
            except Exception:
                break
            block = block[:, 0]
            level = _rms(block)
            if not started:
                if level < SPEECH_RMS:
                    floor = level if floor is None else 0.9 * floor + 0.1 * level
                    if i >= wait_blocks:
                        break
                    continue
                started = True
            parts.append(block)
            peak = max(peak, level)
            quiet_line = max(SILENCE_RMS, (floor or 0.0) * 3, min(peak * 0.3, 0.05))
            quiet = quiet + 1 if level < quiet_line else 0
            if fut is not None and fut.done():
                try:
                    t = strip_wake(fut.result())
                    if quiet >= EARLY_QUIET and _early_ok(t):
                        early = t
                        break
                except Exception:
                    pass
                fut = None
            if fut is None and len(parts) >= 12 and len(parts) % 10 == 0:
                fut = pool.submit(transcribe, np.concatenate(parts))
            if quiet >= 9:
                break
            if len(parts) >= MAX_SPEECH_BLOCKS:
                break
    finally:
        pool.shutdown(wait=False)
    _LAST_AUDIO = np.concatenate(parts) if parts else np.zeros(0, dtype=np.int16)
    if early:
        print("  [early] " + early)
        return early
    audio = np.concatenate(parts) if parts else np.zeros(0, dtype=np.int16)
    if len(audio) < RATE // 2:
        return ""
    text = transcribe(audio)
    for _ in range(2):
        if _looks_complete(text) and not text.rstrip().endswith(("...", "\u2026")):
            break
        more = record_sentence(stream, wait_blocks=50, quiet_blocks=18)
        if len(more) < RATE // 4:
            break
        audio = np.concatenate([audio, more])
        text = transcribe(audio)
    return text


# One AssemblyAI socket for the whole session. Opening it costs ~0.7s, so doing
# that per utterance made the "live" path slower than the plain REST call.
_dg = None
_dg_state = {"interim": "", "final": "", "done": False}


def _dg_event(ev):
    st = _dg_state
    if ev["final"]:
        # AssemblyAI emits one final per utterance segment. A sentence with a
        # pause in it produces several, so accumulate instead of overwriting
        # (otherwise "open chrome" + "and search gmail" loses the first half).
        if ev["text"] and ev["text"] not in st["final"]:
            st["final"] = (st["final"] + " " + ev["text"]).strip()
        # The final supersedes this segment's interim. Keeping the stale
        # interim made `final + interim` end in the OLD words ("...Anne.
        # Open Notepad"), so a mid-sentence pause looked like a finished
        # request and the rest of the command was cut off.
        st["interim"] = ""
        # speech_final ends the current AssemblyAI SEGMENT (endpointing is 200 ms),
        # which happens at any mid-sentence pause. Whether the turn is over is
        # decided in _capture_live by looking at the words, not here.
        st["done"] = bool(ev.get("speech_final"))
    else:
        st["interim"] = ev["text"]
        if ev["text"]:
            st["done"] = False  # the speaker carried on after a pause
    if ev.get("confidence") is not None:
        st["conf"] = ev["confidence"]


def _dg_stream():
    """The shared socket, opened on first use and reused afterwards."""
    global _dg
    from . import live as _live

    if _dg is None:
        _dg = _live.AssemblyStream(_dg_event)
    # start() reuses a live socket and reconnects a dropped one. The old code
    # only reset() the existing socket, so after AssemblyAI closed it (every
    # CloseStream did) the session fed a dead socket and fell back to Whisper.
    _dg.start()
    _dg_state.update({"interim": "", "final": "", "done": False, "conf": None})
    return _dg


def _capture_live(stream, first=None, wait_blocks: int = 100, allow_early: bool = True,
                  quiet_short: int = None, quiet_long: int = None, quiet_done: int = None, on_words=None) -> str:
    """Stream audio to AssemblyAI's websocket while recording.

    Interim transcripts arrive while you speak; argument-free quick commands
    (time, pause, skip, volume, open/close <app>) fire the moment they appear.
    Dictation passes allow_early=False (the words ARE the text) and shorter
    pauses so each spoken phrase is typed as soon as you pause.
    """
    qs = QUIET_SHORT if quiet_short is None else quiet_short
    ql = QUIET_LONG if quiet_long is None else quiet_long
    qd = QUIET_DONE if quiet_done is None else quiet_done
    dg = _dg_stream()
    state = _dg_state
    global _LAST_AUDIO, _LAST_CONF, _LAST_CONF_KIND
    parts = []
    if first is not None:
        parts.append(first)
        dg.feed(first.astype(np.int16).tobytes())
    started, quiet, peak, floor = (first is not None), 0, 0.0, None
    early = ""
    heard_nothing = False
    dg_words = False  # AssemblyAI produced at least one word this utterance
    levels: list = []
    try:
        for i in range(MAX_BLOCKS):
            try:
                block, _ = stream.read(BLOCK)
            except Exception:
                break
            block = block[:, 0]
            level = _rms(block)
            if not started:
                if level < SPEECH_RMS:
                    floor = level if floor is None else 0.9 * floor + 0.1 * level
                    if i >= wait_blocks:
                        break
                    continue
                started = True
            parts.append(block)
            dg.feed(block.astype(np.int16).tobytes())
            peak = max(peak, level)
            quiet_line = max(SILENCE_RMS, (floor or 0.0) * 3, min(peak * 0.3, 0.05))
            quiet = quiet + 1 if level < quiet_line else 0
            if state["interim"] or state["final"]:
                dg_words = True
            inter = strip_wake(state["interim"])
            # "open notepad" arrives as an interim BEFORE "...and type hello
            # world" is spoken - firing on it acted on half the command. Only
            # argument-free quick commands (time, pause, volume...) fire early;
            # open/close <app> ends through the normal endpointer instead.
            if allow_early and inter and quiet >= EARLY_QUIET and _early_ok(inter, allow_app=False):
                early = inter
                break
            # Adaptive endpointing: decide from the WORDS, not from a fixed
            # quiet window or AssemblyAI's 200 ms segment end. "open chrome and"
            # is not a finished request, so a pause there waits up to 2.4 s
            # for the rest instead of firing a command on half a sentence.
            said = strip_wake((state["final"] + " " + state["interim"]).strip())
            if on_words is not None and said:  # computer use mode's head start: it never ends the listening
                on_words(said, state.get("conf"), parts)
            complete = _looks_complete(said)
            if complete and (quiet >= qs or (state["done"] and quiet >= qd)):
                break
            if quiet >= (ql if said else QUIET_BLANK):
                break
            if len(parts) >= MAX_UTTERANCE_BLOCKS:
                break
            # The decisive test: we are feeding audio and AssemblyAI hears no
            # words at all. A person talking produces interims within a second
            # or so; a music track produces none. Loudness cannot tell them
            # apart (music varies as much as speech), but the recogniser can.
            if not state["interim"] and not state["final"] and len(parts) >= NO_SPEECH_BLOCKS:
                heard_nothing = True
                break
            # Audio keeps coming (music, a video, a fan) but there are no words
            # in it right now: cap at ~5 s instead of the full 12 s utterance.
            if not said and len(parts) >= 62:
                heard_nothing = True
                break
            # Speech swings in loudness; a steady track does not.
            levels.append(level)
            if len(levels) >= FLAT_BLOCKS:
                recent = levels[-FLAT_BLOCKS:]
                if max(recent) - min(recent) < 0.012 and min(recent) > SPEECH_RMS:
                    break
        # Flush the final transcript BEFORE moving on. When AssemblyAI already
        # closed the last segment with speech_final and no interim is pending,
        # there is nothing to flush - skipping the Finalize round-trip saves
        # ~0.2 s on every ordinary command.
        if not (state["done"] and state["final"] and not state["interim"]):
            # If nothing has arrived yet (first utterance / cold socket), wait
            # a little longer for AssemblyAI's final instead of dropping to the
            # slow Whisper fallback after 0.5 s.
            dg.finish(grace=0.5 if (state.get("final") or state.get("interim")) else 1.3)
        _LAST_CONF = state.get("conf")
        _LAST_CONF_KIND = "dg" if _LAST_CONF is not None else None
    except Exception:
        global _dg
        if _dg is not None:
            try:
                _dg.close()
            except Exception:
                pass
            _dg = None
        raise
    _LAST_AUDIO = np.concatenate(parts) if parts else np.zeros(0, dtype=np.int16)
    if early:
        print("  [early] " + early)
        return early
    # Prefer the final transcript AssemblyAI flushed, but keep any trailing
    # interim words that never made it into a final segment.
    fin = state["final"].strip()
    inter = state["interim"].strip()
    if fin and inter and inter not in fin:
        text = strip_wake((fin + " " + inter).strip())
    else:
        text = strip_wake(fin or inter)
    if text:
        return text
    # Nothing was recognised. If we already know this was not speech (the
    # no-speech guard fired), do NOT hand the noise to Whisper: transcribing
    # two seconds of music locally costs ~7 s and returns garbage anyway.
    if heard_nothing or dg_words:
        return ""
    # Live AssemblyAI heard nothing at all. Only a SHORT clip gets a Whisper
    # second opinion; a long recording is background audio and Whisper
    # hallucinates on it ("Thank you for watching." made Jarvis reply
    # "You're welcome, Sam." after 12.9 s of "speech").
    audio = np.concatenate(parts) if parts else np.zeros(0, dtype=np.int16)
    if len(audio) > RATE * 4:
        return ""
    return transcribe(audio) if len(audio) >= RATE // 2 else ""


def capture_command(stream, first=None, wait_blocks: int = 100, allow_early: bool = True,
                    quiet_short: int = None, quiet_long: int = None, quiet_done: int = None, on_words=None) -> str:
    """Live streaming STT when AssemblyAI is configured, batch Whisper otherwise."""
    if getattr(config, "STT_ENGINE", "assemblyai") == "assemblyai" and config.ASSEMBLYAI_API_KEY:
        try:
            return _capture_live(stream, first, wait_blocks, allow_early=allow_early,
                                 quiet_short=quiet_short, quiet_long=quiet_long, quiet_done=quiet_done, on_words=on_words)
        except Exception as exc:
            print(f"  (live stt failed, using batch: {str(exc)[:60]})")
    return _capture_batch(stream, first, wait_blocks)


def _quietly(job) -> None:
    try:
        job()
    except Exception:
        pass


def _head_start():
    """What to call with the words as they come, only for a new request."""
    if not jmode.is_computer():
        begun = []

        def warm(said, conf, parts):
            """While they are still speaking: wake the memory model and the line to the AI (both go cold when unused)."""
            if not begun and len(said.split()) >= 2:
                begun.append(1)
                for job in (lambda: memory.recall_text(said, k=8, episodes=False), router.warm):
                    threading.Thread(target=_quietly, args=(job,), daemon=True).start()
        return warm
    from . import cu
    return cu.HEAD_START.listener()


# ---------------------------------------------------------------- listen while working
_CANCEL_WORDS = {"stop", "stop it", "cancel", "never mind", "nevermind", "wait"}


class _MicBusy(BaseException):
    """say() or a yes/no took the mic mid-capture. BaseException so the capture
    loops' own error handling does not swallow it."""


class _WorkMic:
    """The mic as the work listener sees it: no read while someone else owns it."""

    def __init__(self, stream):
        self.stream = stream

    @property
    def read_available(self):
        return getattr(self.stream, "read_available", 0)

    def read(self, n: int):
        with _MIC:
            if _SPEAKING or _BARGED.is_set():
                raise _MicBusy
            return self.stream.read(n)


_HEARING = threading.Event()  # the owner is saying something while Jarvis works


def _let_finish() -> None:
    """An answer that is ready while the owner is speaking waits until they have finished."""
    end = time.time() + 8  # a television must not hold it back for ever
    while _HEARING.is_set() and time.time() < end and not cancel.requested():
        time.sleep(0.03)


def _listen_during_work(s, worker, monitor):
    """Keep listening while `worker` runs the request.

    Returns None when the task ended by itself, else ("stop", text) or
    ("new", text) after asking the task to cancel.
    """
    mic = _WorkMic(s)
    loud: list = []
    started, began = time.time(), 0.0
    while worker.is_alive() and not _BARGED.is_set():
        _HEARING.clear()  # what was heard last is dealt with: an answer may be spoken
        if _SPEAKING:
            loud = []
            time.sleep(0.05)
            continue
        try:
            block, _ = mic.read(BLOCK)
            block = block[:, 0]
            if time.time() - _LAST_SPOKE_TS < ECHO_TAIL_S or _rms(block) <= FOLLOW_RMS:  # echo tail / quiet
                loud = []
                continue
            loud.append(block)
            if len(loud) < 2:
                began = time.time()
                continue
            _HEARING.set()
            text = strip_wake(capture_command(mic, first=np.concatenate(loud), wait_blocks=30))
            loud = []
            # only real speech from the owner may interrupt the task
            if not text or _is_echo(text) or not _plausible(text) or _very_low_confidence():
                continue
            if voice_id.active() and not voice_id.is_owner(_LAST_AUDIO):
                print("  (ignored: not the owner's voice)")
                continue
        except _MicBusy:
            loud = []
            continue
        except Exception as exc:
            print(f"  (mic glitch while working: {str(exc)[:60]})")
            loud = []
            time.sleep(0.5)
            continue
        words = " ".join(re.sub(r"[^a-z ]+", " ", text.lower()).split())
        if _is_quiet_request(text):
            cancel.request()
            _QUIET.set()
            return ("stop", text)
        if _STOP_RE.match(text.strip()) or words in _CANCEL_WORDS:
            cancel.request()
            stop_scrolling()
            return ("stop", text)
        if _is_filler(words):  # "like", "oh", "yeah" while it works: not a new request
            print(f"  (heard while working, kept going: {text!r})")
            continue
        cancel.request()
        # they had not finished: it began within a moment of the first half, before Jarvis said anything
        return ("more" if began - started < 1.2 and _LAST_SPOKE_TS < started else "new", text)
    _HEARING.clear()
    return None


_MIDTASK_FILLERS = {"like", "oh", "ok", "okay", "yeah", "yes", "yep", "um", "uh", "hmm", "and", "so", "right", "well", "ah",
            "mm", "huh", "wait", "hmm", "erm", "er", "sure", "cool", "nice", "great", "alright", "the", "i", "it"}


_ACTION_VERBS = {"open", "close", "bring", "switch", "go", "minimize", "minimise", "maximize", "maximise", "restore",
                 "play", "pause", "resume", "skip", "next", "mute", "unmute", "scroll", "click", "type", "press",
                 "search", "show", "launch", "start", "move", "put", "turn", "set", "save", "copy", "paste", "select",
                 "focus", "hide", "refresh", "reload", "navigate", "visit", "lock", "snap", "drag", "fill", "enter",
                 "volume", "raise", "lower", "increase", "decrease", "exit", "quit", "kill", "tab", "new"}
_POLITE_LEAD = re.compile(r"^(?:(?:hey|ok|okay|so|now|and|then|please|jarvis|bro|just|could you|can you|would you|will you|kindly)\W+)+")


def _is_action_command(text: str) -> bool:
    """'Open Chrome', 'can you bring Ego to the front', 'search cats': an everyday action, not a question."""
    t = (text or "").lower().strip()
    if "?" in t and re.match(r"^\W*(what|which|who|when|where|why|how|is|are|do|does|did)\b", t):
        return False
    if re.search(r"\b(tell me|what|how many|how much|which|who|why|explain|summari[sz]e|read (?:it|me|out))\b", t):
        return False
    words = _POLITE_LEAD.sub("", t).split()
    return bool(words) and words[0].strip(",.") in _ACTION_VERBS


def _needs_words(sentence: str) -> bool:
    """A failure, a question back, or something the user must know: always spoken."""
    t = (sentence or "").lower()
    return "?" in t or bool(re.search(
        r"\b(not|no|can't|cannot|couldn't|could not|didn't|did not|failed|error|unable|sorry|blocked|which|need|"
        r"approve|approval|confirm|instead|but|however|wasn't|isn't|won't|denied|missing|stuck|wrong)\b", t))


def _is_filler(words: str) -> bool:
    """Only filler words (at most three): talk while Jarvis works, not a request."""
    w = words.split()
    return bool(w) and len(w) <= 3 and all(x in _MIDTASK_FILLERS for x in w)


_ACK_WORDS = {"i", "see", "oh", "ok", "okay", "cool", "nice", "great", "right", "yeah", "hmm", "mm", "ah", "alright", "got",
              "it", "good", "perfect", "awesome", "wow", "interesting", "fine"}


def _is_ack(text: str, history: list) -> bool:
    """"I see, I see.", "okay cool": nothing was asked. (After a question from Jarvis it is an answer.)
    In computer use mode such words made Jarvis click around in the window in front."""
    words = re.findall(r"[a-z']+", (text or "").lower())
    last = next((str(m.get("content") or "") for m in reversed(history) if m.get("role") == "assistant"), "")
    return 0 < len(words) <= 6 and all(w in _ACK_WORDS for w in words) and "?" not in text and "?" not in last


def _sounds_unfinished(text: str) -> bool:
    return bool(text.strip()) and not _looks_complete(text)


# "be quiet" / "shut up" / "stop listening" / "just let me speak": Jarvis says nothing more and waits
# to be called by name again
_QUIET = threading.Event()
_QUIET_RE = re.compile(
    r"\b(?:shut up|be quiet|stay quiet|keep quiet|be silent|stay silent|keep silent|go silent|silent mode|quiet mode"
    r"|stop talking|stop speaking|stop listening|stop answering|stop replying|(?:do not|don'?t) (?:speak|talk|answer|reply)"
    r"|(?:just )?let me (?:speak|talk)|go to sleep|hush)\b(?!\s+(?:to|with)\s+(?!me\b))", re.I)  # "don't reply to that email" is not that


def _is_quiet_request(text: str) -> bool:
    t = (text or "").strip()
    return bool(_QUIET_RE.search(t)) and len(t.split()) <= 14


# ---------------------------------------------------------------- quiet small tasks
# "Done." / "Clicked it." / "Scrolled down." after a small action is chatter:
# a short soft tick is enough. Real answers, results, questions and errors are
# still spoken.
_ACK_VERBS = {
    "done", "okay", "ok", "alright", "clicked", "typed", "pressed", "opened", "moved",
    "scrolled", "selected", "copied", "pasted", "maximized", "maximised", "minimized",
    "minimised", "closed", "focused", "invoked", "saved", "switched", "toggled",
    "navigated", "loaded", "cleared", "filled", "paused", "skipped", "resumed",
    "next", "previous", "minimized", "unmuted", "muted",
}
_ACK_EXACT = {"done", "all done", "new tab open", "new window open", "chrome is in front", "got it", "no problem", "sure", "done it"}


def _is_trivial_ack(text: str) -> bool:
    """True for a bare acknowledgement of a small action (no need to speak it)."""
    t = (text or "").strip()
    if not t or "?" in t:
        return False
    low = re.sub(r"[^a-z0-9' ]+", " ", t.lower())
    words = low.split()
    if not words:
        return False
    if " ".join(words) in _ACK_EXACT:
        return True
    if len(words) > 5:
        return False
    if any(w in ("not", "couldn't", "cant", "can't", "error", "failed", "sorry", "unable",
                 "confirm", "want", "shall", "should", "which", "what") for w in words):
        return False
    return words[0] in _ACK_VERBS


# ---------------------------------------------------------------- dictation
# "type what I say" / "start dictation": every phrase you speak is typed into
# the chosen window until you say "stop dictation". This is Jarvis's own
# continuous typing (like Voice Access, but with our own ears).
_DICTATE_START_RE = re.compile(
    r"\b(?:start|begin|enter|turn on|enable|switch to|go into)\s+(?:the\s+)?(?:dictation|dictating|dictate|typing mode|voice typing|continuous typing)\b"
    r"|\b(?:type|write|take)\s+(?:down\s+)?(?:what|everything)\s+i\s+(?:say|speak|talk)\b"
    r"|\btype\s+as\s+i\s+speak\b"
    r"|\b(?:dictation|dictate)\s+(?:mode|on|now)\b"
    r"|\bjust\s+type\s+everything\s+i\s+say\b"
    r"|^\W*(?:(?:okay|ok|jarvis)[,\s]+)?(?:on\s+dictation|do\s+(?:down\s+)?(?:what|everything)\s+i\s+(?:say|speak|talk))(?:\s+please)?\W*$"
    r"|^\W*(?:okay[,\s]+|ok[,\s]+|jarvis[,\s]+)?dictation(?:\s+please)?\W*$",
    re.I,
)

# Stop detection is fuzzy on purpose. AssemblyAI heard "stop dictation" as
# "Top dictation", "stopped this dictation", "Tom dictation" and every one of
# them was typed into the document instead of ending dictation.
_DICTATE_STOP_VERBS = {
    "stop", "stops", "stopped", "stopping", "top", "tom", "tomm", "end", "ends", "ended",
    "done", "finish", "finished", "enough", "exit", "quit", "cut", "halt", "cease",
}
_DICTATE_STOP_FILLER = {
    "dictation", "dictating", "dictate", "typing", "type", "listening", "listen",
    "it", "now", "please", "jarvis", "bro", "this", "that", "the", "my", "a", "all",
    "voice", "mode", "here", "there", "ok", "okay", "hey", "uh", "um", "so", "and", "just",
}


def _is_dictation_stop(text: str) -> bool:
    """True when a dictated phrase is really a command to stop dictation."""
    words = re.findall(r"[a-z']+", (text or "").lower())
    if not words:
        return False
    core = [w for w in words if w not in ("hey", "ok", "okay", "jarvis", "please", "uh", "um", "so", "and", "just", "sam", "bro")]
    if not core:
        return False
    joined = " ".join(core)
    if re.search(r"\b(that'?s all|that'?s it|thats all|thats it|stop now|stop it|enough now)\b", joined):
        return True
    # "turn off dictation", "switch off dictation", "shut it off"
    if core[0] in ("turn", "turning", "switch", "switching", "shut", "shutting", "put") and len(core) >= 2 and core[1] in ("off", "down", "out"):
        rest = core[2:]
        if len(core) <= 4 and all(w in _DICTATE_STOP_FILLER or w in ("off", "down", "out") for w in rest):
            return True
    # "pause dictation" (but a dictated word "pause" alone is not a stop)
    if core[0] == "pause" and any(w in ("dictation", "dictating", "typing", "listening") for w in core[1:]):
        return True
    stop_first = _DICTATE_STOP_VERBS | {"off", "disable", "close", "kill"}
    if core[0] in stop_first:
        rest = core[1:]
        if not rest or all(w in _DICTATE_STOP_FILLER for w in rest):
            return True
    if "dictation" in core and any(w in ("stop", "top", "tom", "off", "end", "done", "finish", "exit", "quit", "close", "disable", "enough") for w in core):
        return True
    return False


def _dictate_start(text: str) -> bool:
    """Does this sentence ask to start dictation? Also checked without the
    politeness around it, for the phrases that must be the whole sentence."""
    return bool(_DICTATE_START_RE.search(text) or _DICTATE_START_RE.search(_core(text.lower())))


def _dictation_target(text: str = "") -> str:
    """Pick the window dictation should type into.

    Priority: a named app ("in the word document", "in whatsapp", "in
    chrome"), then the window Jarvis last acted on, then the window in front
    unless it is Jarvis's own console/WorkBuddy, then any open Word/Notepad.
    Returns the window title, or "" when there is nothing sensible to type in.
    """
    from . import desktop

    low = (text or "").lower()
    hints = []
    table = (
        (r"\bword\b|\bdocument\b|\bdocx?\b", ["Word", "Document", "Notepad", "LibreOffice"]),
        (r"\bexcel\b|\bspreadsheet\b", ["Excel", "Workbook"]),
        (r"\bnotepad\b|\bnote pad\b", ["Notepad"]),
        (r"\bonenote\b", ["OneNote"]),
        (r"\bpowerpoint\b|\bslides?\b", ["PowerPoint"]),
    )
    for rx, queries in table:
        if re.search(rx, low):
            hints.extend(queries)
    for q in hints:
        w = desktop._find_window(q)
        if w is not None and getattr(w, "Name", ""):
            return w.Name
    # Any app / window name the user actually said: "in whatsapp", "in chrome",
    # "into telegram". ("turn on dictation in whatsapp" was typing into Word
    # because only a fixed table of apps was checked.)
    skip = {
        "dictation", "dictate", "dictating", "start", "begin", "turn", "enable", "switch", "write",
        "type", "typing", "what", "say", "speak", "everything", "into", "document", "please",
        "jarvis", "and", "the", "on", "to", "my", "this", "that", "open", "now", "mode", "voice",
        "continuous", "just", "down", "for", "me", "it", "can", "you", "could", "would", "words",
        "text", "note", "notes", "app", "window", "here", "there", "an", "of", "with", "about",
        "messages", "message", "chat", "okay", "ok", "down",
    }
    for tok in re.findall(r"[A-Za-z][A-Za-z0-9]{2,}", text or ""):
        if tok.lower() in skip:
            continue
        w = desktop._find_window(tok)
        if w is not None and getattr(w, "Name", ""):
            return w.Name
    try:
        last = desktop.last_acted_title()
        if last:
            w = desktop._find_window(last)
            if w is not None and getattr(w, "Name", ""):
                return w.Name
    except Exception:
        pass
    try:
        _hwnd, fg_title = desktop._fg_info()
        if fg_title and not re.search(r"workbuddy|cmd\.exe|powershell|windows terminal|command prompt|jarvis|conhost", fg_title, re.I):
            return fg_title
    except Exception:
        pass
    for q in ("Word", "Notepad"):
        w = desktop._find_window(q)
        if w is not None and getattr(w, "Name", ""):
            return w.Name
    return ""


def _short_app(title: str) -> str:
    t = (title or "").strip()
    for name in ("Word", "Excel", "PowerPoint", "Notepad", "OneNote", "Chrome", "Edge"):
        if name.lower() in t.lower():
            return name
    return t.split(" - ")[0][:30] or "the open window"


def _until_front(hwnd: int) -> bool:
    from . import desktop

    end = time.time() + 1.0  # a slow laptop needs a moment to bring it forward
    while desktop._fg_info()[0] != hwnd:
        if time.time() > end:
            return False
        time.sleep(0.05)
    return True


def put_phrase(text: str, pid: str, hwnd: int, keys: str = "") -> str:
    """Type a dictated phrase (or press `keys`) in the chosen window; what went wrong, or ''."""
    from . import desktop

    # Keep the chosen window in front: if focus wandered (a notification,
    # a click, Jarvis's own speech), bring it back before pasting.
    if pid:
        try:
            if desktop._find_window(pid) is None:
                return "the window was closed"
            if hwnd and desktop._fg_info()[0] != hwnd:
                desktop.focus_window(pid)
                time.sleep(0.12)
        except Exception:
            pass
    if hwnd and not _until_front(hwnd):
        return "another window is in the way"  # never type into a window that was not chosen
    for combo in keys.split():
        desktop.press_keys(combo)
    if keys:
        return ""
    out = desktop.type_text(text, force=True)
    if out.startswith("ERROR"):
        time.sleep(0.35)
        out = desktop.type_text(text, force=True)
    return f"it could not be typed ({out[:80]})" if out.startswith("ERROR") else ""


def _dictate(stream, monitor=None, target: str = "", max_seconds: float = 900.0) -> int:
    """Type every phrase you speak into `target` (a window title) until you say stop."""
    from . import desktop

    tgt_pid, tgt_hwnd = "", 0
    if target:
        w = desktop._find_window(target)
        if w is None:
            target = ""
        else:
            target = getattr(w, "Name", target)
            tgt_pid = str(getattr(w, "ProcessId", ""))
            tgt_hwnd = int(getattr(w, "NativeWindowHandle", 0) or 0)
            try:
                desktop.focus_window(target)
            except Exception:
                pass
    try:
        beep(880, 90)
    except Exception:
        pass
    print(f"  [dictation] ON — target window: {target!r}; say 'stop dictation' when done")
    typed = 0
    deadline = time.time() + max_seconds
    try:
        _drain(stream, 3)
    except Exception:
        pass
    while time.time() < deadline:
        try:
            text = capture_command(stream, wait_blocks=25, allow_early=False,
                                   quiet_short=10, quiet_long=24, quiet_done=10)
        except Exception as exc:
            print(f"  [dictation] capture error: {str(exc)[:60]}")
            break
        text = strip_wake(text or "").strip()
        if not text:
            continue
        if _is_dictation_stop(text):
            print(f"  [dictation] stop heard: {text!r}")
            break
        if _is_echo(text):
            continue
        if voice_id.active() and not voice_id.is_owner(_LAST_AUDIO):
            print("  [dictation] skipped: not the owner's voice")
            continue
        wrong = put_phrase(text + " ", tgt_pid, tgt_hwnd)
        if wrong:
            print(f"  [dictation] stopped: {wrong}")
            say("I couldn't type that.", monitor=None)
            break
        typed += 1
        print(f"  [dictation] typed [{typed}]: {text[:90]}")
    try:
        beep(660, 90)
    except Exception:
        pass
    print(f"  [dictation] OFF — {typed} phrase(s) typed")
    return typed


def listen_once(seconds: float = 6.0) -> str:
    """Record one sentence from the default microphone and transcribe it."""
    import sounddevice as sd

    with sd.InputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=BLOCK) as stream:
        audio = record_sentence(stream)
    global _LAST_AUDIO
    _LAST_AUDIO = audio
    if len(audio) < RATE // 2:
        return ""
    return transcribe(audio)


# ---------------------------------------------------------------- the loop

def _on_event(kind: str, detail: str) -> None:
    if kind in ("tool", "recipe", "memory"):
        print(f"  [{kind}] {detail.splitlines()[0][:140]}")


_YES_RE = re.compile(r"\b(yes|yeah|yep|allow|go ahead|do it|confirm)\b")
_NO_RE = re.compile(r"\b(no|nope|nah|not|never|cancel|stop|wait|dont|don't|deny)\b|n't\b")


def _is_yes(answer: str) -> bool:
    """Approve only a clear yes; anything that also says no is a no."""
    low = (answer or "").lower().replace("\u2019", "'")
    return bool(_YES_RE.search(low)) and not _NO_RE.search(low)


def voice_confirm(prompt: str, stream=None, lead: str = "") -> bool:
    """The safety probe asks; Jarvis asks you out loud, in plain words; you answer yes or no."""
    say(lead + prompt)
    say("Yes or no?")
    if stream is not None:
        _drain(stream, 3)  # don't record our own question as your answer
        audio = record_sentence(stream)
        answer = transcribe(audio).lower() if len(audio) >= RATE // 2 else ""
    else:
        answer = listen_once().lower()
        audio = _LAST_AUDIO
    ok = _is_yes(answer)
    if ok and voice_id.active() and voice_id.score(audio) is None:
        # a bare "yes" is too short to tell whose voice it is: ask for a longer one, once
        say("Say: yes, go ahead.")
        if stream is not None:
            _drain(stream, 3)
            audio = record_sentence(stream)
            answer = transcribe(audio).lower() if len(audio) >= RATE // 2 else ""
        else:
            answer = listen_once().lower()
            audio = _LAST_AUDIO
        ok = _is_yes(answer) and voice_id.score(audio) is not None
    if ok and voice_id.active() and not voice_id.is_owner(audio):
        say("That wasn't your voice, so nothing changes.")
        return False
    say("Okay." if ok else "Cancelled.")
    return ok


def _warm() -> None:
    """Load every model at once, in parallel: one wait instead of four.

    Also pays the one-time costs (importing the model client, loading the
    embedding model, opening the speaker) before you say anything.
    """
    from concurrent.futures import ThreadPoolExecutor

    jobs = [
        _load_tts,
        _load_stt,
        _load_stt_big,
        _load_oww,
        lambda: memory.recall_text("warmup"),
        _out,
        lambda: brain._client(),
    ]

    def safe(fn) -> None:
        try:
            fn()
        except Exception:
            pass

    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        list(pool.map(safe, jobs))


class _FileStream:
    """Pretend to be a microphone: plays a wav file as if it were live audio."""

    def __init__(self, path: str):
        self.audio = _read_wav16(path)
        self.i = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    @property
    def read_available(self) -> int:
        return 0

    def read(self, n: int):
        if self.i >= len(self.audio):
            return np.zeros((n, 1), dtype=np.int16), False
        chunk = self.audio[self.i:self.i + n]
        self.i += n
        if len(chunk) < n:
            chunk = np.concatenate([chunk, np.zeros(n - len(chunk), dtype=np.int16)])
        return chunk.reshape(-1, 1), False


class _BufferedMic:
    """The live microphone, recorded without a break.

    A plain blocking stream keeps only ~0.3 s while nobody reads it, so words
    spoken in the moment between one recording ending and the next listener
    starting were lost ("...a report in" [one page] "PDF"). Here the sound card
    fills a queue on its own; reads take from it. Keeps the last few seconds.
    """

    KEEP = RATE * 3

    def __init__(self):
        import collections
        import sounddevice as sd

        self._q = collections.deque()
        self._n = 0
        self._cv = threading.Condition()
        self._sd = sd.InputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=BLOCK, callback=self._fill)

    def _fill(self, indata, frames, t, status):
        with self._cv:
            self._q.append(indata[:, 0].copy())
            self._n += frames
            while self._n - len(self._q[0]) >= self.KEEP:
                self._n -= len(self._q.popleft())
            self._cv.notify_all()

    def __enter__(self):
        self._sd.start()
        return self

    def __exit__(self, *args):
        self._sd.stop()
        self._sd.close()
        return False

    @property
    def read_available(self) -> int:
        return self._n

    def read(self, n: int):
        out, got = [], 0
        with self._cv:
            while got < n:
                if not self._q:
                    if not self._cv.wait(timeout=2.0):
                        raise RuntimeError("microphone stopped sending audio")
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


def _read_wav16(path: str) -> np.ndarray:
    """Load a wav file as int16 mono at 16 kHz."""
    with wave.open(path) as wf:
        sr = wf.getframerate()
        ch = wf.getnchannels()
        data = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32)
    if ch > 1:
        data = data.reshape(-1, ch).mean(axis=1)
    if sr != RATE:
        data = np.interp(np.arange(0, len(data), sr / RATE), np.arange(len(data)), data)
    return data.astype(np.int16)


def _drain(s, blocks: int = 2) -> None:
    """Throw away audio already sitting in the microphone buffer."""
    try:
        while getattr(s, "read_available", 0) > 0:
            s.read(s.read_available)
    except Exception:
        pass
    for _ in range(blocks):
        try:
            s.read(BLOCK)
        except Exception:
            break


# Quick commands: each pattern below describes a WHOLE command and is applied
# with fullmatch (see _command). Extra words mean the model handles it.
_TIME_RE = re.compile(
    r"(?:what(?:'s| is)? the time|what time is it|time is it|tell me the time|got the time|current time)"
    r"(?: right)?(?: today)?", re.I
)
_DATE_RE = re.compile(
    r"(?:what(?:'s| is)? (?:the date|today's date)|what day is it|what(?:'s| is) today|today's date|what day is today)"
    r"(?: today)?(?: right)?", re.I
)


_APPS = {
    "notepad": "notepad.exe", "note pad": "notepad.exe", "note app": "notepad.exe",
    "note pair": "notepad.exe", "note pen": "notepad.exe",
    "calculator": "calc.exe", "calc": "calc.exe",
    "paint": "mspaint.exe", "word": "winword.exe", "excel": "excel.exe",
    "explorer": "explorer.exe", "file explorer": "explorer.exe", "files": "explorer.exe",
    "spotify": "spotify.exe",
}
_OPEN_RE = re.compile(
    r"^(?:can you |could you |please |would you |will you )*(?:open|launch|start) "
    r"(?:the |up )?(?P<app>[a-z ]+?)(?: app| application)?(?: for me)?$",
    re.I,
)
_PLAY_RE = re.compile(
    r"^(?:can you |could you |please |would you |will you )?(?:play|put on) (?P<q>.+?) on youtube$", re.I
)
_YT_SEARCH_RE = re.compile(
    r"^(?:can you |could you |please |would you |will you )?(?:search|find) (?:on )?youtube (?:for )?(?P<q>.+)$",
    re.I,
)


_PLAY_ANY_RE = re.compile(r"^(?:can you |could you |please |would you |will you )?(?:play|put on|chalao|lagao) (?P<q>.+)$", re.I)
_GANA_RE = re.compile(r"^(?P<q>.+?)\s+(?:gana|gaana|gana play karo|play karo|gaana chalao|chalao|lagao)$", re.I)
_PLAY_GUARD = {"it", "this", "that", "again", "music", "song", "something", "anything", "next", "it again", "that one"}


_SKIP_RE = re.compile(r"(?:skip|skep|skipp)(?: (?:this|that|the|it))?(?: (?:ad|ads|intro|song|track|video))?", re.I)
_PAUSE_RE = re.compile(r"^(?:please |can you |could you |hey jarvis,? )?(?:pause|pause it|pause the song|pause the video|pause the music|pause karo|rok do|stop|stop it|stop the song|stop the music|stop the video)(?: please)?$", re.I)


_WIN_APPS = {
    "chrome": "Chrome", "notepad": "Notepad", "note pad": "Notepad", "spotify": "Spotify",
    "file explorer": "File Explorer", "explorer": "File Explorer", "calculator": "Calculator",
    "whatsapp": "WhatsApp", "edge": "Edge", "outlook": "Outlook", "visual studio code": "Visual Studio Code",
    "workbuddy": "WorkBuddy AI", "claude": "Claude",
}


def _app_named(low: str):
    """The app a sentence names ('open new tab in chrome' -> 'Chrome'), or None."""
    for key in sorted(_WIN_APPS, key=len, reverse=True):
        if re.search(r"\b" + re.escape(key) + r"\b", low):
            return _WIN_APPS[key]
    return None
_APP_ALT = "|".join(re.escape(k) for k in sorted(_WIN_APPS, key=len, reverse=True))
# the one window a window command may name
_TARGET = r"(?:it|this|(?:(?:this|the) )?(?:window|(?:%s)(?: window)?))" % _APP_ALT
# the app a browser shortcut may name ("new tab in chrome")
_IN_APP = r"(?: (?:in|on) (?:%s))?" % _APP_ALT
_MOVE_SCREEN_RE = re.compile(
    r"move (?:%s )?(?:on)?to (?:the )?(?:other|second|secondary|another|2nd|left|right) (?:screen|display|monitor)" % _TARGET, re.I)
_MAX_RE = re.compile(r"(?:maximi[sz]e|full ?screen)(?: %s)?|make %s full ?screen" % (_TARGET, _TARGET), re.I)
_MIN_RE = re.compile(r"minimi[sz]e(?: %s)?" % _TARGET, re.I)
_DESK_RE = re.compile(r"show (?:me )?(?:the )?desktop|minimi[sz]e all(?: windows)?", re.I)
_FOCUS_RE = re.compile(r"^(?:hey jarvis,? )?(?:please )?(?:bring|switch to|focus|activate|go to) (?:the |up )?(?P<app>[a-z ]+?)(?: window)?(?: to (?:the )?front)?$", re.I)
# "put chrome in front", "chrome on top"
_FRONT_RE = re.compile(
    r"(?:(?:put|get|bring|keep) )?(?:the )?(?:%s)(?: window)? (?:to the front|in front|frontmost|on top|at the front)" % _APP_ALT,
    re.I)


def _win_app(low: str):
    for key, name in _WIN_APPS.items():
        if key in low:
            return name
    return None


_SPOTIFY_RE = re.compile(r"(?:open\s+)?spotify[,]?\s+(?:and\s+)?(?:play|chalao)\s+(?P<q>.+)$|(?:play|put on)\s+(?P<q2>.+?)\s+(?:on|in)\s+spotify$", re.I)


_NEW_TAB_RE = re.compile(r"(?:(?:open )?(?:a |the )?new tab|open (?:up )?a tab)" + _IN_APP, re.I)
_NEW_WIN_RE = re.compile(
    r"(?:open )?(?:a |the )?new chrome window|(?:(?:open )?(?:a |the )?new window|open (?:a |the )?(?:chrome )?window)" + _IN_APP,
    re.I)
_CLOSE_TAB_RE = re.compile(r"close (?:this |the |a )?tab" + _IN_APP, re.I)
_CLOSE_WIN_RE = re.compile(r"close (?:this |the )?window" + _IN_APP, re.I)
_REFRESH_RE = re.compile(r"(?:refresh|reload)(?: (?:the )?(?:page|it))?" + _IN_APP, re.I)
_BACK_RE = re.compile(r"(?:go back|back|go back a page)" + _IN_APP, re.I)


_SLOW_SCROLL_RE = re.compile(
    r"\bscroll(?:ing)?\b.*\b(slow(?:ly)?|keep|continuous(?:ly)?|until i say stop|till i say stop|when i say stop)\b"
    r"|\bkeep scrolling\b", re.I)
_SCROLLER = {"stop": None}
# the WHOLE utterance must be a slow-scroll request ("keep scrolling until you
# find the price" is a longer task for the model)
_SLOW_ONLY_RE = re.compile(
    r"(?:keep )?scroll(?:ing)?(?: (?:up|down))?(?: (?:slow(?:ly)?|continuous(?:ly)?))?"
    r"(?: (?:until|till|when) i say stop)?")


def _slow_scroll_cmd(low: str) -> bool:
    if _SLOW_SCROLL_RE.search(low) and _SLOW_ONLY_RE.fullmatch(_core(low)):
        return True
    req = _scroll_request(low)
    return bool(req and req[1])


# words a plain scroll request may carry ("scroll it down slowly so I can see the report");
# any other word ("scroll down to pricing", "...and click Next") is a job for the brain
_SCROLL_WORDS = set("""scroll scrolling it this that the page document doc report pdf file window screen research
a little bit more some down up slowly slow so i can see read please bro just now okay ok jarvis hey again
gently keep going me let for to""".split())


def _scroll_request(low: str):
    """(up, slow) for a plain spoken scroll request in everyday words, else None."""
    words = re.findall(r"[a-z']+", (low or "").lower())
    if not words or len(words) > 16 or "scroll" not in words[:4] and "scrolling" not in words[:4] \
            or words.count("scroll") > 1:  # "scroll up, scroll up" is the repeat command
        return None
    if any(w not in _SCROLL_WORDS for w in words) or "to" in words and "see" not in words:
        return None
    return ("up" in words and "down" not in words), bool({"slowly", "slow", "gently", "keep"} & set(words))


def stop_scrolling() -> bool:
    ev = _SCROLLER.get("stop")
    if ev is not None and not ev.is_set():
        ev.set()
        return True
    return False


def _start_slow_scroll(up: bool, seconds: float = 60.0) -> None:
    """Scroll the window in front a little at a time, in the background, so
    Jarvis keeps listening and "stop" ends it at once."""
    import threading
    from . import desktop
    stop_scrolling()
    ev = threading.Event()
    _SCROLLER["stop"] = ev

    def run():
        end = time.time() + seconds
        while not ev.is_set() and time.time() < end:
            try:
                if desktop.wheel(None, down=not up, notches=1).startswith("ERROR"):
                    break
            except Exception:
                break
            ev.wait(0.25)
        ev.set()
    threading.Thread(target=run, daemon=True).start()


_FILLER = r"(?:please|can you|could you|would you|will you|jarvis|hey|bro|just|now|okay|ok)"
# lead-ins people put before a command ("i said scroll down", "you have to open a new window")
_LEAD_RE = re.compile(r"^(?:(?:%s|i said|i told you to|you have to|i want you to|go ahead and)\b\s*)+" % _FILLER)
_TRAIL_RE = re.compile(r"(?:(?:^|\s+)%s)+$" % _FILLER)
# a "play X" name containing one of these is a longer request, not a name
_MORE_RE = re.compile(r"\b(then|and|while|after|before|except|with)\b")

_COMMANDS = (
    ("skip", _SKIP_RE),
    ("pause", _PAUSE_RE),
    ("next", re.compile(r"(?:play )?(?:the )?next(?: (?:song|track))?")),
    ("prev", re.compile(r"(?:play )?(?:the )?previous (?:song|track)|go back a song")),
    ("spotify", _SPOTIFY_RE),
    ("scroll", re.compile(r"scroll(?:ing)? (up|down)(?: (?:a bit|a little|some more|more|the page|again))*(?: scroll(?:ing)? \1)*")),
    ("new_window", _NEW_WIN_RE),
    ("new_tab", _NEW_TAB_RE),
    ("close_window", _CLOSE_WIN_RE),
    ("close_tab", _CLOSE_TAB_RE),
    ("refresh", _REFRESH_RE),
    ("back", _BACK_RE),
    ("move_screen", _MOVE_SCREEN_RE),
    ("maximize", _MAX_RE),
    ("minimize", _MIN_RE),
    ("desktop", _DESK_RE),
    ("focus", _FOCUS_RE),
    ("front", _FRONT_RE),
    ("volume_up", re.compile(r"volume up|turn (?:it|the volume) up|increase (?:the )?volume|louder|make it louder|sound up")),
    ("volume_down", re.compile(r"volume down|turn (?:it|the volume) down|(?:decrease|lower) (?:the )?volume|quieter|sound down")),
    ("mute", re.compile(r"(?:un)?mute(?: (?:it|the volume|the sound))?")),
    ("time", _TIME_RE),
    ("date", _DATE_RE),
    ("open", _OPEN_RE),
    ("youtube", _PLAY_RE),
    ("youtube", _YT_SEARCH_RE),
    ("play", _PLAY_ANY_RE),
    ("gana", _GANA_RE),
)


def _core(low: str) -> str:
    """The utterance without punctuation and without politeness/filler at its
    edges. Fillers inside are kept: they may be part of a song name."""
    t = " ".join(re.sub(r"[,.!?;]+(?=\s|$)", " ", low).split())
    return _TRAIL_RE.sub("", _LEAD_RE.sub("", t))


def _command(low: str):
    """(kind, match) when the WHOLE utterance is one known command, else None."""
    core = _core(low)
    for kind, pattern in _COMMANDS:
        m = pattern.fullmatch(core)
        if not m:
            continue
        if kind in ("focus", "open"):
            app = m.group("app").strip()
            known = _WIN_APPS if kind == "focus" else (*_APPS, "chrome", "google chrome", "browser", "edge", "microsoft edge")
            if app not in known:
                continue
        if kind in ("spotify", "youtube", "play", "gana"):
            q = (m.group("q") or m.group("q2") if kind == "spotify" else m.group("q")).strip()
            if _MORE_RE.search(q):
                return None
            if kind in ("play", "gana") and ("spotify" in core or q in _PLAY_GUARD or q.startswith(
                    ("the ", "it ", "this ", "that ", "again", "next", "the next", "the second", "the first"))):
                continue
        return kind, m
    return None


# whole utterance only: "switch on work mode", "work mode", "back to fast mode", "work mode off"
_WORK_ON_RE = re.compile(r"(?:(?:switch|turn|go|change|move|put)\s+(?:me\s+)?(?:on\s+|in\s*to\s+|to\s+|into\s+)?"
                         r"|enter\s+|start\s+|enable\s+|activate\s+)?(?:the\s+)?work(?:ing)?\s+mode(?:\s+on)?")
_WORK_OFF_RE = re.compile(r"(?:(?:switch|turn|go|change|move)\s+(?:back\s+)?(?:on\s+|to\s+|into\s+)?|back\s+to\s+"
                          r"|enter\s+|enable\s+)?(?:the\s+)?(?:fast|normal|quick)\s+mode(?:\s+on)?"
                          r"|(?:turn|switch)\s+off\s+(?:the\s+)?work(?:ing)?\s+mode|(?:exit|leave|stop|disable|end)\s+"
                          r"(?:the\s+)?work(?:ing)?\s+mode|work(?:ing)?\s+mode\s+off")


_MODE_WORDS_RE = re.compile(r"\bwork(?:ing)?\s+mode\b")
_MODE_QUESTION_RE = re.compile(r"^(?:what|whats|what's|is|how|why|does|do|are|which|when)\b")
_IN_WORK_MODE_RE = re.compile(r"\b(?:in|with|using|on)\s+(?:the\s+)?work(?:ing)?\s+mode\b")


# "computer use mode", also as speech recognition writes it ("computer-use mode", "computer used mode")
_CU_MODE = r"computer(?:[\s-]+us(?:e|ed|er|ing|age))?\s+mode"
_CU_OFF_RE = re.compile(r"\b(?:exit|leave|stop|disable|end|quit|close|(?:turn|switch)\s+off|(?:get|go)\s+out\s+of)\s+(?:the\s+)?"
                        + _CU_MODE + r"|\b" + _CU_MODE + r"\s+off\b")
# the whole utterance is about the mode: "draw a house in computer use mode" is a task, not a switch
_CU_ON_RE = re.compile(r"(?:(?:please|now|ok|okay)\s+)*(?:(?:switch|turn|go|change|move|put|get)\s+(?:me\s+|yourself\s+)?"
                       r"(?:back\s+)?(?:on\s+|in\s*to\s+|in\s+|to\s+)?|(?:enter|start|enable|activate|use)\s+)?(?:the\s+|your\s+)?"
                       + _CU_MODE + r"(?:\s+(?:on|first|now|please))*")


def _mode_request(core: str):
    """'work' / 'computer' / 'fast' for a short command that switches the mode, in any wording
    ("switch to work mode first", "turn on work mode please"); 'work+task' for a
    request that asks for work mode inside it; None otherwise. Questions about the
    mode ("is work mode on?") switch nothing."""
    if _WORK_ON_RE.fullmatch(core):
        return "work"
    if _WORK_OFF_RE.fullmatch(core):
        return "fast"
    if _MODE_QUESTION_RE.match(core):
        return None
    if _CU_ON_RE.fullmatch(core):
        return "computer"
    if len(core.split()) <= 8 and _CU_OFF_RE.search(core) and not re.search(r"n't\b|\b(?:not|never|dont)\b", core):
        return "fast"
    words = core.split()
    if len(words) <= 8:
        if _WORK_OFF_RE.search(core):
            return "fast"
        if _MODE_WORDS_RE.search(core):
            return "work"
    elif _IN_WORK_MODE_RE.search(core):
        return "work+task"
    return None


def quick_answer(text: str):
    """Everyday commands answered on the spot — no model call, no waiting.

    Returns the sentence to speak, or None if this needs the brain.
    """
    cancel.clear()  # an earlier "stop" must not cut this command's waits short
    low = text.lower().strip(" ?.!,?")
    if _is_quiet_request(low):  # silence until called by name again (the loop closes the conversation)
        _QUIET.set()
        return "Done."
    if _slow_scroll_cmd(low):
        _start_slow_scroll(up=bool(re.search(r"\bup\b", low)))
        return "Scrolling. Say stop."
    req = _scroll_request(low)
    if req and not req[1]:
        from . import desktop
        if not desktop.wheel(None, down=not req[0], notches=5).startswith("ERROR"):
            return "Scrolled up." if req[0] else "Scrolled down."
    if re.fullmatch(r"(?:stop|stop it|stop scrolling|enough|ruko|bas)", _core(low)) and stop_scrolling():
        return "Stopped."
    skill = jmode.skill_asked(low)
    if skill and len(skill[1].split()) < 2:
        return jmode.set_skill(skill[0])
    mode = _mode_request(_core(low))
    if mode == "work":
        jmode.set_session("work")
        print("  [mode] work")
        return "Work mode on."
    if mode == "computer":
        jmode.set_session("computer")
        print("  [mode] computer use")
        return "Computer use mode on."
    if mode == "fast":
        jmode.set_session("fast")
        print("  [mode] fast")
        return "Back to fast mode."
    if mode == "work+task" and not jmode.is_work():  # "...write the report in work mode": switch, then do it
        jmode.set_session("work")
        print("  [mode] work (asked inside the request)")
    cmd = _command(low)
    if not cmd:
        return None
    kind, m = cmd
    # "not the new window", "don't close the tab", "didn't ask you for a new
    # window": a negated sentence must not fire a shortcut. "didn't" was missing
    # from this list, so "didn't ask you to move it to the second display"
    # MOVED the window and "didn't ask for a new chrome window" OPENED one.
    # Any n't contraction counts as negation, plus reports of what was asked.
    negated = bool(
        re.search(r"n't\b|\b(not|no|never|cannot|dont|didnt|doesnt|isnt|wasnt|werent|wont|cant)\b", low)
        or re.search(r"\b(i|we)\s+(did not|never)\b", low)
        or re.search(r"\b(asked|told|want|wanted|meant|said)\s+(you|u)\s+to\b", low)
        # "why do you keep opening new windows?" is a complaint, not a command
        or re.match(r"^(why|what|when|where|who|how)\b", low)
    )
    # song names may hold "don't"/"not", and time/date questions start with "what"
    if negated and kind not in ("spotify", "youtube", "play", "time", "date"):
        return None

    if kind == "time":
        from datetime import datetime

        return "It's " + datetime.now().strftime("%H:%M").lstrip("0") + "."
    if kind == "date":
        from datetime import datetime

        return "It's " + datetime.now().strftime("%A, %d %B %Y") + "."

    from . import browser, desktop

    if kind == "skip":
        out = browser.skip_ad()
        if not out.startswith("ERROR"):
            return out
        desktop.media_key("next")
        return "Skipped."
    if kind == "pause":
        desktop.media_key("play_pause")
        return "Paused."
    if kind == "next":
        desktop.media_key("next")
        return "Next."
    if kind == "prev":
        desktop.media_key("prev")
        return "Previous."
    if kind == "spotify":
        out = desktop.spotify_play((m.group("q") or m.group("q2")).strip())
        return None if out.startswith("ERROR") else out
    # scrolling: one key press, no model
    if kind == "scroll":
        # "scroll up, scroll up" = twice (at most 3 pages)
        for _i in range(min(3, len(re.findall(r"scroll(?:ing)? (?:up|down)", m.group(0))))):
            if _i:
                time.sleep(0.12)
            if desktop.wheel(None, down=m.group(1) != "up", notches=5).startswith("ERROR"):
                return None
        return "Scrolled up." if m.group(1) == "up" else "Scrolled down."

    # browser keyboard shortcuts - deterministic, no model. If the sentence
    # names an app ("in chrome"), that window is brought to the front FIRST
    # and the hotkey only counts when the screen actually changed; on failure
    # we fall through to the model instead of claiming success on the wrong app.
    keys = {
        "new_window": ("ctrl+n", "New window open.", True),
        "new_tab": ("ctrl+t", "New tab open.", True),
        "close_window": ("ctrl+shift+w", "Closed the window.", True),
        "close_tab": ("ctrl+w", "Closed the tab.", True),
        "refresh": ("ctrl+r", "Refreshed.", False),
        "back": ("alt+left", "Went back.", False),
    }
    if kind in keys:
        combo, said, expect = keys[kind]
        out = desktop.shortcut(combo, _app_named(low), expect_change=expect)
        return None if out.startswith("ERROR") else said

    # window control - Windows' own shortcuts, no model needed
    actions = {
        "move_screen": ("other_screen", "Moved to the other screen."),
        "maximize": ("maximize", "Maximized."),
        "minimize": ("minimize", "Minimized."),
    }
    if kind in actions:
        action, said = actions[kind]
        out = desktop.window_action(action, _win_app(low))
        return None if out.startswith("ERROR") else said
    if kind == "desktop":
        desktop.window_action("show_desktop")
        return "Done."
    if kind in ("focus", "front"):
        app = _WIN_APPS[m.group("app").strip()] if kind == "focus" else _win_app(low)
        return f"{app} is in front." if desktop.focus_window(app) else None

    # volume: Windows volume keys work in every app — no window hunting.
    if kind in ("volume_up", "volume_down"):
        desktop.volume_key(5, kind == "volume_up")
        return "Volume up." if kind == "volume_up" else "Volume down."
    if kind == "mute":
        desktop.volume_mute()
        return "Muted."

    if kind == "open":
        app = m.group("app").strip()
        if app in _APPS:
            if jmode.is_computer():
                from . import cu
                if cu.HEAD_START.opened(app):  # already open: it was opened while they were speaking
                    return f"Opening {app}."
            out = desktop.open_app(_APPS[app])
            return None if out.startswith(("ERROR", "FAILED")) else f"Opening {app}."
        # the user's own browser, not Jarvis's separate debugging profile
        name, exe = ("Edge", "msedge.exe") if "edge" in app else ("Chrome", "chrome.exe")
        if desktop._find_window(name) is not None:
            return f"{name} is in front." if desktop.focus_window(name) else None
        return None if desktop.open_app(exe).startswith(("ERROR", "FAILED")) else f"Opening {name}."

    out = browser.youtube_play(m.group("q").strip(), chrome="chrome" in m.string.lower())
    return None if out.startswith("ERROR") else out.replace("playing:", "Playing", 1)


def _run_chat_request(chat_history: list) -> bool:
    """A request texted from the owner's second number: run it now (Jarvis is idle)
    and answer in the chat. Nothing is spoken - the owner is away. True if one ran."""
    m = wa_chat.next_request()
    if m is None:
        return False
    print(f"  [whatsapp] you> {m.get('text', '')[:160]}")
    out = wa_chat.handle(m, chat_history, on_event=_on_event)
    print(f"  [whatsapp] {out[:160]}")
    return True


def _announce_pending(follow_until: float, monitor=None) -> bool:
    """Speak one queued background announcement, only when Jarvis is idle: the
    main loop calls this between requests. True if something was spoken."""
    if _SPEAKING or time.time() < follow_until:
        return False
    try:
        text = tasks.ANNOUNCE.get_nowait()
    except queue.Empty:
        return False
    say(text, monitor=monitor, barge_in=False)
    return True


HOLD_ON_S = 2.6
_HOLD_ON = itertools.cycle(("Let me check.", "One moment.", "Looking into it."))
STOP = threading.Event()  # the app turning voice off
EXTRA_WORK = None         # the app's queue, run when the loop is idle (it includes the WhatsApp chat)
CHAT = True               # whether the loop starts the WhatsApp chat


def run(stream=None, once: bool = False) -> None:
    """Hands-free: wait for 'hey jarvis', listen, answer out loud, repeat.

    After an answer the conversation stays open for a few seconds: just speak
    again, no wake word needed. Talk over Jarvis and it stops immediately and
    listens to what you said.

    `stream` is only for testing: pass a _FileStream to replay a wav instead
    of the microphone. `once` stops after one command.
    """
    print("Loading ears, mouth and wake word...")
    _warm()
    from . import reminders
    reminders.start()
    oww = _load_oww()
    print('Jarvis is listening. Say "Hey Jarvis".  (Ctrl+C to stop)')
    history: list = []

    def loop(s) -> None:
        from . import wa_call
        monitor = None if isinstance(s, _FileStream) else s

        def confirm(prompt: str) -> bool:
            global _SPEAKING
            _take_mic()  # the yes/no answer is not a new request
            try:
                return voice_confirm(prompt, stream=None if monitor is None else s)
            finally:
                _SPEAKING = False

        def handle(text: str, t0: float):
            """Answer one utterance out loud. Returns audio captured from a barge-in,
            the text of a new request spoken while working, or None."""
            # Clean the transcript before anything looks at it: the quick
            # commands and the tool router both match on the first words, and
            # a leading "um so like" was hiding the verb from both.
            text = normalize(text) or text
            print(f"you> {text}")
            # "stop" is stop on every path (spoken over Jarvis too), never play/pause.
            if _STOP_RE.match(text.strip()):
                from . import reminders
                reminders.hush()  # an alarm that is ringing
                if stop_scrolling():
                    print("  [scroll stopped]")
                say("Okay.", monitor=monitor)
                return None
            if _LAST_CONF is not None:
                try:
                    print(f"  [stt] confidence={float(_LAST_CONF):.2f} ({_LAST_CONF_KIND})")
                except Exception:
                    pass
            # Ignore Jarvis's own echo (the mic caught its last answer).
            if _is_echo(text):
                print("  (ignored: that was Jarvis's own voice)")
                return None
            # Speaker verification: when enrolled, only the owner's voice commands Jarvis.
            if voice_id.active() and not voice_id.is_owner(_LAST_AUDIO):
                print("  (ignored: not the owner's voice)")
                return None
            if _is_ack(text, history):
                print("  (nothing was asked)")
                return None
            # Dictation mode: "type what I say" / "start dictation". Every
            # phrase is typed into the chosen window until "stop dictation".
            if _dictate_start(text) and not _is_dictation_stop(text) and not _low_confidence():
                target = _dictation_target(text)
                if not target:
                    print("  [dictation] no target window found")
                    say("Which app should I type into? Open the document and say start dictation again.", monitor=monitor)
                    return None
                print(f"  [dictation] target: {target!r}")
                say("Dictating into " + _short_app(target) + ".", barge_in=False)
                time.sleep(0.15)
                try:
                    _drain(s, 14)  # drop our own confirmation from the mic
                except Exception:
                    pass
                _dictate(s, monitor=monitor, target=target)
                return None

            # Very low confidence ("chrome" came back with 0.00 and Jarvis
            # maximized a window): do not act on it at all - ask again.
            if _very_low_confidence() and not _early_ok(text) and len(text.split()) <= 4:
                t_stt = time.perf_counter()  # was used below before being set: this path crashed Jarvis
                quick = "Sorry, I didn't catch that — say it again?"
                t_q = time.perf_counter()
                print(f"jarvis> {quick}  (instant, low confidence)\n")
                _t_play = time.perf_counter()
                result = say(quick, monitor=monitor)
                play_s = time.perf_counter() - _t_play
                print("  [timing] heard -> answer ready: %.1fs  (speech %.1fs, brain 0.0s = work %.2fs + speak %.2fs, first audio %.2fs)"
                      % (t_q - t0, t_stt - t0, t_q - t_stt, play_s, t_q - t_stt))
                return result
            # Low-confidence transcript: do NOT regex-match it and do NOT let
            # the model treat it as certain. Hand the uncertainty to the model,
            # which can ask instead of guessing.
            skill = jmode.skill_asked(text)
            if skill and len(skill[1].split()) >= 2:  # "turn on finance mode and look up Tencent"
                print(f"  [mode] {jmode.set_skill(skill[0])}")
                text = skill[1]
            wanted = jmode.asked(text)
            if wanted and len(wanted[1].split()) >= 2:  # "turn on computer mode and open my documents"
                jmode.set_session(wanted[0])
                print(f"  [mode] {wanted[0]}")
                text = wanted[1]
            unsure = _low_confidence() and len(text.split()) >= 2 and not _early_ok(text)
            t_stt = time.perf_counter()
            quick = None if unsure else quick_answer(text)
            if quick:
                from . import desktop, safety

                safety.audit("instant", {"said": text, "window": desktop.last_acted_title()}, "allow", quick)
                from . import latency
                latency.write({"time": time.strftime("%Y-%m-%d %H:%M:%S"), "kind": "instant", "said": text[:120],
                               "answer": quick[:120], "stt_s": round(t_stt - t0, 2),
                               "work_s": round(time.perf_counter() - t_stt, 2)})
                t_q = time.perf_counter()
                if _is_trivial_ack(quick):
                    print(f"jarvis> ({quick})  (instant, silent)\n")
                    try:
                        beep(660, 45)
                    except Exception:
                        pass
                    play_s = 0.0
                    print("  [timing] heard -> answer ready: %.1fs  (speech %.1fs, brain 0.0s = work %.2fs + speak %.2fs, first audio %.2fs)"
                          % (t_q - t0, t_stt - t0, t_q - t_stt, play_s, t_q - t_stt))
                    return None
                print(f"jarvis> {quick}  (instant, no model)\n")
                _t_play = time.perf_counter()
                result = say(quick, monitor=monitor)
                play_s = time.perf_counter() - _t_play
                print("  [timing] heard -> answer ready: %.1fs  (speech %.1fs, brain 0.0s = work %.2fs + speak %.2fs, first audio %.2fs)"
                      % (t_q - t0, t_stt - t0, t_q - t_stt, play_s, t_q - t_stt))
                return result
            user_msg = {"role": "user", "content": text}
            if unsure:
                user_msg["_hint"] = (
                    "speech recognition was unsure about this transcript, so words may be misheard. "
                    "Resolve app/window names against the open windows list; if the request is still "
                    "unclear, ask one short question instead of guessing."
                )
                print("  [low-confidence transcript — letting the model resolve it]")
            history.append(user_msg)
            spoken = {"done": False, "first": None, "play": 0.0, "barge": None, "beeped": False}
            talking = threading.Lock()  # one voice at a time
            # an everyday action (open, close, switch, play, search...) that worked is not narrated
            quiet_action = not jmode.is_work() and _is_action_command(text)

            def _speak(sentence: str) -> None:
                _let_finish()
                if spoken["barge"] is not None or cancel.requested():
                    return  # the user already took the floor - don't speak the rest
                if spoken["first"] is None:
                    spoken["first"] = time.perf_counter()
                spoken["done"] = True
                if quiet_action and not _needs_words(sentence):
                    print(f"  [silent - action done] {sentence[:80]}")
                    if not spoken["beeped"]:
                        spoken["beeped"] = True
                        try:
                            beep(660, 45)
                        except Exception:
                            pass
                    return
                if _is_trivial_ack(sentence):
                    print(f"  [silent] {sentence[:80]}")
                    try:
                        beep(660, 45)
                    except Exception:
                        pass
                    return
                print(f"  [say] {sentence[:80]}")
                with talking:
                    _t_play = time.perf_counter()
                    _r = say(sentence, monitor=monitor)
                spoken["play"] += time.perf_counter() - _t_play
                if _r is not None:
                    spoken["barge"] = _r
                    cancel.request()  # stop the task, don't finish it silently

            result: dict = {}

            def _hold_on() -> None:
                """A question that takes a while: one short word, so the silence is not a puzzle."""
                if (spoken["first"] is None and worker.is_alive() and not cancel.requested() and not _SPEAKING
                        and not _HEARING.is_set() and talking.acquire(blocking=False)):
                    try:
                        print("  [say] (still working)")
                        if say(next(_HOLD_ON), monitor=monitor) is not None:
                            cancel.request()
                    finally:
                        talking.release()

            def _work() -> None:
                from . import desktop, latency

                desktop.init_thread()
                try:
                    result["answer"] = brain.ask(history, on_event=_on_event, confirm=confirm, voice=True, quick_return=True, speak=_speak,
                                                 mode=jmode.current())
                except Exception as exc:  # never let one bad turn kill the always-on loop
                    result["answer"] = f"Sorry, something went wrong: {str(exc)[:100]}"
                    print(f"  [error] {exc!r}")
                finally:
                    result["rec"] = latency.last()  # per thread: read it here

            worker = threading.Thread(target=_work, daemon=True)
            _BARGED.clear()
            worker.start()
            waiting = threading.Timer(HOLD_ON_S, _hold_on)
            waiting.daemon = True
            if not quiet_action:
                waiting.start()
            interrupt = _listen_during_work(s, worker, monitor)
            waiting.cancel()
            worker.join(timeout=30)
            if worker.is_alive():
                # a cancelled task stops after its current step; wait for that, so it
                # can never carry on alongside (or after) the next request
                print("  [waiting for the last step to finish]")
                worker.join()
            answer = result.get("answer", "Stopped.")
            try:
                from . import web as _web
                _web.release()  # Ego's control goes back to the user between requests
            except Exception:
                pass
            t_brain = time.perf_counter()
            if not interrupt:
                print(f"jarvis> {answer}\n")
            first = spoken["first"]
            extra = f", first audio {first - t_stt:.1f}s" if first else ""
            # Streaming speech blocks the model loop while Piper talks, so the
            # raw "brain" number included playback time ("hr": 0.31 s model,
            # reported as 9.2 s). Split it: work = real thinking + tools.
            work = (t_brain - t_stt) - spoken["play"]
            print("  [timing] heard -> answer ready: %.1fs  (speech %.1fs, brain %.1fs = work %.1fs + speak %.1fs%s)"
                  % (t_brain - t0, t_stt - t0, t_brain - t_stt, work, spoken["play"], extra))
            from . import latency
            _rec = result.get("rec", {})
            _rec.update(kind="brain", stt_s=round(t_stt - t0, 2), total_s=round(t_brain - t0, 2),
                        first_audio_s=round(first - t_stt, 2) if first else None)
            latency.write(_rec)
            print(latency.line(_rec))
            if interrupt:
                kind, heard_text = interrupt
                print(f"you> {heard_text}")
                if kind == "stop":
                    print("  [stopped]")
                    say("Stopped.", monitor=monitor, barge_in=False)
                    return None
                if _mode_request(_core(heard_text.lower().strip(" ?.!,"))) == "work" and not jmode.is_work():
                    # "research X..." then "switch to work mode first": the same request, redone in work mode
                    jmode.set_session("work")
                    print("  [mode] work - redoing the request in work mode")
                    say("Work mode on.", monitor=monitor, barge_in=False)
                    return text
                if kind == "more" or _sounds_unfinished(text):  # "...because I think" + "it keeps failing": one request
                    print("  [joined with the unfinished request]")
                    return text.rstrip(" ,") + " " + heard_text
                print("  [new request - previous task stopped]")
                return heard_text
            if spoken["barge"] is not None:
                # The user talked over a streamed sentence. Previously this
                # audio was thrown away, Jarvis kept speaking the remaining
                # sentences and repeated the whole answer. Hand it back so the
                # conversation loop transcribes it as the next command.
                return spoken["barge"]
            if spoken["done"]:
                return None  # already spoken sentence-by-sentence while streaming
            if _is_trivial_ack(answer) or (quiet_action and not _needs_words(answer)):
                print(f"  [silent] {answer[:80]}")
                try:
                    beep(660, 45)
                except Exception:
                    pass
                return None
            return say(answer, monitor=monitor)

        # the last ~1.6 s of audio: the wake word fires a few hundred ms AFTER
        # "Jarvis" ends, so the first words of "Hey Jarvis, minimize claude and
        # ..." were already inside the blocks it consumed ("claude and ...")
        recent = deque(maxlen=WAKE_PREROLL_BLOCKS)

        def conversation(text: str, t0: float) -> bool:
            """Handle a command and anything spoken over the answer. True = keep going."""
            global _LAST_AUDIO
            heard = handle(text, t0)
            while heard is not None:
                if isinstance(heard, str):  # a new request spoken while working
                    heard = handle(heard, time.perf_counter())
                    continue
                print("  [you interrupted — listening]")
                t1 = time.perf_counter()
                audio = record_sentence(s, first=heard)
                _LAST_AUDIO = audio
                said = transcribe(audio) if len(audio) >= RATE // 2 else ""
                said = strip_wake(said) or said.strip()
                if not said:
                    say("Okay.", barge_in=False)
                    break
                heard = handle(said, t1)
            _drain(s, 1)
            recent.clear()  # from before the answer
            try:
                oww.reset()
            except Exception:
                pass
            # keep the in-memory conversation bounded too
            try:
                if len(history) > 40:
                    history[:] = brain._trim_history(history, 3)
            except Exception:
                pass
            return not once

        def converse(text: str, t0: float) -> bool:
            try:
                return conversation(text, t0)
            except Exception as exc:  # a device error must not end the loop
                import traceback
                print(f"  [error] {exc!r}\n" + "".join(traceback.format_exc().splitlines(True)[-6:]))
                return not once

        follow_until = 0.0
        conversing = False
        loud_blocks = 0
        idle_loud = 0  # speech while the conversation is closed: is Jarvis being called by name?
        not_for_us = False  # ...it was not: wait for a pause before listening for the name again
        hush = 0
        glitches = 0  # mic reads that failed in a row
        chat_history: list = []  # the WhatsApp conversation with the owner (kept apart from the spoken one)
        if CHAT:
            wa_chat.start()
        while True:
            if STOP.is_set():
                return
            if wa_call.ON.is_set():  # talking on a WhatsApp call: this microphone would only hear the call again
                try:
                    s.read(BLOCK)
                except Exception:
                    time.sleep(0.5)
                recent.clear()
                loud_blocks, follow_until = 0, 0.0
                if isinstance(s, _FileStream) and s.i >= len(s.audio):
                    return
                continue
            try:
                announced = _announce_pending(follow_until, monitor)
            except Exception as exc:
                print(f"  [error] announcement: {exc!r}")
                announced = True
            if not announced and not _SPEAKING and time.time() >= follow_until:
                try:
                    announced = EXTRA_WORK() if EXTRA_WORK else _run_chat_request(chat_history)
                except Exception as exc:
                    print(f"  [error] whatsapp request: {exc!r}")
            if announced:
                _drain(s, 3)  # our own voice is not a wake word or a request
                try:
                    oww.reset()
                except Exception:
                    pass
                recent.clear()
                continue
            try:
                block, _ = s.read(BLOCK)
                glitches = 0
            except Exception as exc:
                glitches += 1
                if glitches >= 5 and monitor is not None:
                    raise  # the stream is dead: run() opens a new one
                print(f"  (mic glitch: {str(exc)[:60]} — retrying)")
                time.sleep(0.5)
                continue
            if isinstance(s, _FileStream) and s.i >= len(s.audio):
                return
            level = _rms(block[:, 0])
            recent.append(block[:, 0].copy())

            # ---- 1. the wake word
            if max(oww.predict(block[:, 0]).values()) >= WAKE_THRESHOLD:
                print("\n  [wake]")
                # "Hey Jarvis, <command>" in one breath: the user is still
                # talking right after the wake word. Saying "Yes?" here (and
                # draining the mic) threw the rest of the sentence away, so
                # Jarvis heard nothing and answered "Sorry, I didn't catch
                # that" 18 s later. If speech is already continuing, skip the
                # prompt and capture straight from the buffered audio.
                # Listen 240 ms past the wake word to decide. The old test looked at
                # the mic's backlog, which is ~0 with blocking reads, so it always
                # said "Yes?" and then drained the backlog - throwing away the first
                # words of "Hey Jarvis, minimize claude ..." (heard: "claude ...").
                pre = None
                try:
                    look = []
                    avail = int(getattr(s, "read_available", 0) or 0)
                    if avail >= BLOCK:
                        look.append(s.read(avail)[0][:, 0])
                    for _k in range(3):
                        look.append(s.read(BLOCK)[0][:, 0])
                    peek = np.concatenate(look)
                    n = len(peek) // BLOCK
                    if n and max(_rms(peek[k * BLOCK:(k + 1) * BLOCK]) for k in range(n)) > SPEECH_RMS:
                        pre = peek
                except Exception:
                    pre = None
                text = ""
                t0 = time.perf_counter()
                if pre is not None:
                    print("  [wake] speech continues — listening straight away")
                    # replay the pre-roll too: strip_wake removes "hey jarvis"
                    text = strip_wake(capture_command(s, first=np.concatenate(list(recent) + [pre]), on_words=_head_start()))
                else:
                    beep()
                    # A spoken "Yes?" tells you it is listening, so you know when to
                    # start talking. Then clear the echo of our own voice.
                    say("Yes?", barge_in=False)
                    _drain(s, 3)
                    try:
                        oww.reset()
                    except Exception:
                        pass
                    # The wake phrase often gets caught in the transcript too
                    # ("Hey Jarvis, what time is it?") — strip it; if only the wake
                    # phrase was heard, keep listening instead of answering "Hey!".
                    for _attempt in range(2):
                        text = strip_wake(capture_command(s, on_words=_head_start()))
                        if text:
                            break
                if not text:
                    print("  (no question heard)")
                    if once:
                        return
                    continue
                if not converse(text, t0):
                    return
                if _QUIET.is_set():
                    _QUIET.clear()
                    conversing, follow_until = False, 0.0
                    print("  (quiet - say \"Jarvis\" to wake me)")
                    continue
                conversing = True
                follow_until = time.time() + FOLLOWUP_SECONDS
                print(f"  (listening — just speak, no wake word needed for {FOLLOWUP_SECONDS}s)")
                continue

            # ---- 1b. called by name while the conversation is closed: "Jarvis, can you ...",
            # "Hey Jarvis, wake up, daddy's home". Heard on this PC only; uploaded only once it is for Jarvis.
            if not (follow_until and time.time() < follow_until):
                idle_loud = idle_loud + 1 if level > FOLLOW_RMS else 0
                hush = 0 if level > SPEECH_RMS else hush + 1
                if hush >= 4:
                    not_for_us = False
                if idle_loud >= 2 and not not_for_us and time.time() - _LAST_SPOKE_TS > 0.8:
                    idle_loud = 0
                    called = _hear_name(s, _since_silence(list(recent)))
                    recent.clear()
                    if called is None:
                        not_for_us, hush = True, 0
                        continue
                    print("\n  [called by name]")
                    t0 = time.perf_counter()
                    # now it is for Jarvis: the live transcription hears the rest as it is said
                    full = capture_command(s, first=called, on_words=_head_start())
                    text = strip_wake(_NAME_RE.sub("", full, count=1)).strip(" ,.")
                    if not text:
                        beep()
                        say("Yes?", barge_in=False)
                        _drain(s, 3)
                        text = strip_wake(capture_command(s, on_words=_head_start()))
                    if not text:
                        continue
                    if not converse(text, t0):
                        return
                    if _QUIET.is_set():
                        _QUIET.clear()
                        conversing, follow_until = False, 0.0
                        print("  (quiet - say \"Jarvis\" to wake me)")
                        continue
                    conversing = True
                    follow_until = time.time() + FOLLOWUP_SECONDS
                    continue

            # ---- 2. follow-up: the conversation is open, no wake word needed
            if level > FOLLOW_RMS:
                loud_blocks += 1
            else:
                loud_blocks = 0
            # Gate: only after a real exchange (conversing), never while Jarvis
            # is still speaking, and not in the echo tail right after it — this
            # is what used to fire on music and transcribe "headphone." / "love.".
            if (follow_until and time.time() < follow_until and conversing
                    and loud_blocks >= 2 and time.time() - _LAST_SPOKE_TS > ECHO_TAIL_S):
                loud_blocks = 0
                print("\n  [follow-up]")
                t0 = time.perf_counter()
                try:
                    oww.reset()
                except Exception:
                    pass
                # from where they began: an answer that comes at once must not lose its first words
                heard_text = capture_command(s, first=np.concatenate(_since_silence(list(recent))), wait_blocks=30,
                                             on_words=_head_start())
                recent.clear()
                text = strip_wake(heard_text)
                if text and (_is_echo(text) or _echo_word(text, t0)):
                    continue
                if not text:
                    if "jarvis" in heard_text.lower():
                        # they just called the wake word during an open conversation
                        beep()
                        say("Yes?", barge_in=False)
                        _drain(s, 3)
                        try:
                            oww.reset()
                        except Exception:
                            pass
                        continue
                    text = heard_text.strip()
                if not text:
                    continue
                if not converse(text, t0):
                    return
                if _QUIET.is_set():
                    _QUIET.clear()
                    conversing, follow_until = False, 0.0
                    print("  (quiet - say \"Jarvis\" to wake me)")
                    continue
                conversing = True
                follow_until = time.time() + FOLLOWUP_SECONDS
                continue

            # ---- 3. the open conversation timed out: back to the wake word
            if follow_until and time.time() >= follow_until:
                follow_until = 0.0
                conversing = False
                print("  (conversation closed — say \"Hey Jarvis\" again)")

    tasks.VOICE_LOOP = True  # background announcements now wait for an idle moment
    try:
        if stream is not None:
            with stream:
                loop(stream)
            return

        import sounddevice as sd

        opened = False
        while True:
            try:
                with _BufferedMic() as s:
                    opened = True
                    loop(s)
                return
            except Exception as exc:
                if not opened:
                    raise  # no microphone at startup
                print(f"  (mic lost: {str(exc)[:60]} — reopening)")
                time.sleep(1.0)
    finally:
        tasks.VOICE_LOOP = False


def _enroll_voice() -> None:
    """Record the owner's voice: say three lines, save the averaged voiceprint."""
    import sounddevice as sd

    print("Voice enrollment — read each line out loud when prompted.")
    clips = []
    with sd.InputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=BLOCK) as stream:
        for line in voice_id.LINES:
            print(f'  Say: "{line}"')
            _drain(stream, 5)
            audio = record_sentence(stream, wait_blocks=150)
            if len(audio) < RATE:
                print("  (too short — skipped)")
                continue
            clips.append(audio)
            print("  captured")
    if len(clips) < 2:
        print("Not enough audio — run --enroll-voice again.")
        return
    voice_id.enroll(clips)
    print(f"Voiceprint saved ({len(clips)} clips). Jarvis now answers only your voice.")


def main() -> None:
    args = sys.argv[1:]
    if args and args[0] == "--say":
        say(" ".join(args[1:]))
    elif args and args[0] == "--enroll-voice":
        _enroll_voice()
    elif args and args[0] == "--forget-voice":
        print("Voiceprint removed." if voice_id.forget() else "No voiceprint was enrolled.")
    elif args and args[0] == "--text":
        history = [{"role": "user", "content": " ".join(args[1:])}]
        answer = brain.ask(history, on_event=_on_event)
        print(f"jarvis> {answer}")
        say(answer)
    elif args and args[0] == "--once":
        print("Listening for one sentence...")
        text = listen_once()
        print(f"you> {text}")
        if text:
            history = [{"role": "user", "content": text}]
            answer = brain.ask(history, on_event=_on_event, confirm=voice_confirm)
            print(f"jarvis> {answer}")
            say(answer)
    elif args and args[0] == "--wav":
        run(stream=_FileStream(args[1]), once=False)
    else:
        run()


if __name__ == "__main__":
    main()
