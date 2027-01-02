"""Speaker verification: Jarvis answers only the owner's voice.

When enrolled, every utterance is compared with the owner's voiceprint and
other voices (the TV, other people, Jarvis's own echo) are ignored.  Without
an enrolment file everyone is let through, so the feature is off until you
run:

    python -m jarvis.voice --enroll-voice

Model: WeSpeaker ResNet34 trained on VoxCeleb (CC BY 4.0), run with
onnxruntime.  Input is 80-band Kaldi-style log-mel filterbanks computed here
with numpy.  Threshold is JARVIS_VOICE_ID (default 0.3; owner scores ~0.36-0.54
live, other voices ~0.1).
"""

from __future__ import annotations

import os
from functools import lru_cache

import numpy as np

from . import config

DIR = config.ROOT / "voices"
MODEL = DIR / "voxceleb_resnet34_LM.onnx"
PRINT = DIR / "owner.npy"
THRESHOLD = float(os.environ.get("JARVIS_VOICE_ID", "0.3"))
MIN_SECONDS = 0.8  # shorter clips ("yes", "stop") can't be judged: let them through
SR = 16000

LINES = [
    "Jarvis, what's the weather like today?",
    "Jarvis, open my email and read the latest message.",
    "Jarvis, set a timer for ten minutes and remind me to stretch.",
]


@lru_cache(maxsize=1)
def _mel_bank() -> np.ndarray:
    """Kaldi's 80 triangular mel filters over 256 FFT bins (20 Hz to 8 kHz)."""

    def mel(f):
        return 1127.0 * np.log(1.0 + np.asarray(f) / 700.0)

    edges = np.linspace(mel(20.0), mel(SR / 2), 82)
    bins = mel(np.arange(256) * SR / 512)
    lo, mid, hi = edges[:-2, None], edges[1:-1, None], edges[2:, None]
    up = (bins - lo) / (mid - lo)
    down = (hi - bins) / (hi - mid)
    return np.maximum(0.0, np.minimum(up, down))  # (80, 256)


def fbank(audio: np.ndarray) -> np.ndarray:
    """(frames, 80) log-mel features, mean-normalized, like Kaldi/WeSpeaker."""
    x = np.asarray(audio, dtype=np.float64) * 32768.0
    if x.ndim > 1:
        x = x[:, 0]
    n = 1 + (len(x) - 400) // 160
    if n <= 0:
        return np.zeros((0, 80), dtype=np.float32)
    frames = x[np.arange(400)[None, :] + 160 * np.arange(n)[:, None]]
    frames -= frames.mean(axis=1, keepdims=True)
    frames[:, 1:] -= 0.97 * frames[:, :-1].copy()
    frames[:, 0] *= 0.03
    window = (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(400) / 399)) ** 0.85
    power = np.abs(np.fft.rfft(frames * window, 512)) ** 2
    feats = np.log(np.maximum(power[:, :256] @ _mel_bank().T, 1.19e-7))
    return (feats - feats.mean(axis=0)).astype(np.float32)


@lru_cache(maxsize=1)
def _session():
    import onnxruntime as ort

    return ort.InferenceSession(str(MODEL), providers=["CPUExecutionProvider"])


def embed(audio: np.ndarray) -> np.ndarray:
    """Unit-length 256-number voiceprint of one clip (16 kHz int16 or float audio)."""
    feats = fbank(audio)
    out = _session().run(None, {"feats": feats[None]})[0][0]
    return out / (np.linalg.norm(out) or 1.0)


def enroll(clips: list) -> None:
    """Save the owner's voiceprint: the average of a few clips of them talking."""
    mean = np.mean([embed(c) for c in clips], axis=0)
    DIR.mkdir(parents=True, exist_ok=True)
    np.save(PRINT, mean / (np.linalg.norm(mean) or 1.0))
    _owner.cache_clear()


def forget() -> bool:
    """Delete the voiceprint (everyone is heard again). True if there was one."""
    had = PRINT.exists()
    PRINT.unlink(missing_ok=True)
    _owner.cache_clear()
    return had


@lru_cache(maxsize=1)
def _owner():
    try:
        return np.load(PRINT) if PRINT.exists() else None
    except Exception:
        return None


def active() -> bool:
    """True only when the model is present AND an owner voiceprint is enrolled."""
    return MODEL.exists() and _owner() is not None


def _speech_seconds(audio: np.ndarray) -> float:
    """Seconds of actual voice (20 ms frames above 15% of the loudest frame)."""
    a = np.asarray(audio)
    if a.ndim > 1:
        a = a[:, 0]
    frames = a[: len(a) // 320 * 320].reshape(-1, 320).astype(np.float64)
    if not len(frames):
        return 0.0
    rms = np.sqrt((frames ** 2).mean(axis=1))
    return float((rms > 0.15 * rms.max()).sum() * 0.02) if rms.max() > 0 else 0.0


def score(audio: np.ndarray):
    """Similarity to the owner (about -1..1), or None when it can't be judged."""
    if not active() or audio is None or _speech_seconds(audio) < MIN_SECONDS:
        return None
    try:
        return float(embed(audio) @ _owner())
    except Exception:
        return None


def is_owner(audio) -> bool:
    """True unless voice ID is on and this clearly isn't the owner speaking."""
    s = score(audio)
    if s is not None:
        print(f"  [voice-id] score {s:.2f} (threshold {THRESHOLD:.2f})")
    return s is None or s >= THRESHOLD
