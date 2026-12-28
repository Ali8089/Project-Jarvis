"""Latency of every request, one JSON line each in tmp/latency.jsonl.

brain.ask fills in the model side (laps, time to first token, model time, tool
time); the voice loop adds speech-to-text and first-audio time. Read it with:

    .venv\\Scripts\\python.exe -m jarvis.latency          summary of the log
"""

import contextlib
import json
import statistics
import sys
import threading
import time
import types

from . import config

PATH = config.ROOT / "tmp" / "latency.jsonl"
_local = threading.local()


def start() -> None:
    _local.t0 = time.perf_counter()
    _local.laps = []
    _local.spans = []
    _local.tools = _local.steps = _local.wasted = 0


@contextlib.contextmanager
def span(kind: str):
    """The one timer: a stretch of this request spent in a "tool" (waiting on the
    computer or internet) or in "speak". The yielded object gets .s on exit."""
    out, t0 = types.SimpleNamespace(s=0.0), time.perf_counter()
    try:
        yield out
    finally:
        t1 = time.perf_counter()
        out.s = t1 - t0
        spans = getattr(_local, "spans", None)
        if spans is not None:
            spans.append((kind, t0, t1))


def step(wasted: bool) -> None:
    """One tool call's result reached the model."""
    if getattr(_local, "laps", None) is not None:
        _local.steps += 1
        _local.wasted += bool(wasted)


def lap(t_start: float, t_first: float, t_end: float, provider: str, tool_calls: int,
        usage: tuple = None) -> None:
    laps = getattr(_local, "laps", None)
    if laps is None:
        return
    prompt, hit, miss = usage or (0, 0, 0)
    laps.append({"prompt": prompt, "hit": hit, "miss": miss, "start": t_start, "end": t_end,
                 "ttft": (t_first or t_end) - t_start, "provider": provider})
    _local.tools = getattr(_local, "tools", 0) + tool_calls


def finish(text: str, answer: str) -> dict:
    """The model-side breakdown of the request that just ended."""
    t0 = getattr(_local, "t0", None)
    laps = getattr(_local, "laps", None) or []
    if t0 is None:
        return {}
    now = time.perf_counter()
    total = now - t0
    spans = getattr(_local, "spans", None) or []
    tool = sum(e - s for kind, s, e in spans if kind == "tool")
    speak = sum(e - s for kind, s, e in spans if kind == "speak")
    # steps run and sentences spoken while the model was still writing are not model time
    model = sum(max(0.0, l["end"] - l["start"] - sum(e - s for _k, s, e in spans if l["start"] <= s and e <= l["end"]))
                for l in laps)
    gap, at = 0.0, t0  # longest stretch with no model call, tool or speech running
    for s, e in sorted([(s, e) for _k, s, e in spans] + [(l["start"], l["end"]) for l in laps]):
        gap, at = max(gap, s - at), max(at, e)
    gap = max(gap, now - at)
    steps = getattr(_local, "steps", 0)
    pre = (laps[0]["start"] - t0) if laps else 0.0
    rec = {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"), "said": (text or "")[:120], "answer": (answer or "")[:120],
        "brain_s": round(total, 2), "pre_s": round(pre, 2), "laps": len(laps),
        "ttft_first_s": round(laps[0]["ttft"], 2) if laps else 0.0,
        "model_s": round(model, 2), "tool_wait_s": round(tool, 2),
        "harness_s": round(max(0.0, total - model - tool - speak), 2), "max_harness_gap_s": round(gap, 3),
        "steps": steps, "wasted_steps": getattr(_local, "wasted", 0),
        "model_s_per_step": round(model / steps, 2) if steps else None,
        "tool_calls": getattr(_local, "tools", 0), "provider": laps[-1]["provider"] if laps else "",
        "prompt_tokens": sum(l["prompt"] for l in laps), "cache_hit_tokens": sum(l["hit"] for l in laps),
        "cache_miss_tokens": sum(l["miss"] for l in laps),
    }
    _local.t0, _local.laps, _local.spans = None, None, None
    _local.last, _local.last_laps = rec, laps
    return rec


def last_laps() -> list:
    """The model calls of the request that just ended (for jarvis/trace.py)."""
    return list(getattr(_local, "last_laps", None) or [])


def last() -> dict:
    return dict(getattr(_local, "last", None) or {})


def write(rec: dict) -> None:
    try:
        PATH.parent.mkdir(exist_ok=True)
        with PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def line(rec: dict) -> str:
    if rec.get("kind") == "instant":
        return f"  [latency] instant {rec.get('work_s', 0):.2f}s (speech-to-text {rec.get('stt_s', 0):.1f}s)"
    parts = [f"brain {rec.get('brain_s', 0):.1f}s", f"pre {rec.get('pre_s', 0):.2f}s",
             f"{rec.get('laps', 0)} model laps {rec.get('model_s', 0):.1f}s (first token {rec.get('ttft_first_s', 0):.2f}s)",
             f"tools {rec.get('tool_wait_s', 0):.1f}s x{rec.get('tool_calls', 0)}",
             f"harness {rec.get('harness_s', 0):.2f}s (max gap {rec.get('max_harness_gap_s', 0):.2f}s)",
             f"steps {rec.get('steps', 0)} ({rec.get('wasted_steps', 0)} wasted)"]
    if rec.get("model_s_per_step") is not None:
        parts.append(f"model/step {rec['model_s_per_step']:.2f}s")
    hit, miss = rec.get("cache_hit_tokens", 0), rec.get("cache_miss_tokens", 0)
    if hit + miss:
        parts.append(f"cache {100 * hit / (hit + miss):.0f}%")
    if "stt_s" in rec:
        parts.insert(0, f"listening {rec['stt_s']:.1f}s (includes your speaking)")
    if rec.get("first_audio_s") is not None:
        parts.append(f"first audio {rec['first_audio_s']:.1f}s")
    return "  [latency] " + " | ".join(parts)


def summary() -> str:
    try:
        rows = [json.loads(l) for l in PATH.read_text(encoding="utf-8").splitlines() if l.strip()]
    except Exception:
        return "no latency log yet"
    out = []
    for kind in ("instant", "brain"):
        rs = [r for r in rows if (r.get("kind") or "brain") == kind]
        key = "work_s" if kind == "instant" else "brain_s"
        vals = sorted(r.get(key, 0) for r in rs)
        if vals:
            out.append(f"{kind}: {len(vals)} requests, median {vals[len(vals) // 2]:.2f}s, "
                       f"p90 {vals[int(len(vals) * 0.9)]:.2f}s, max {vals[-1]:.2f}s")
    rs = [r for r in rows if (r.get("kind") or "brain") == "brain" and r.get("laps")]
    if rs:
        out.append(f"mean model laps {statistics.mean(r['laps'] for r in rs):.1f}, "
                   f"mean first token {statistics.mean(r['ttft_first_s'] for r in rs):.2f}s")
    stt = [r["stt_s"] for r in rows if "stt_s" in r]
    if stt:
        out.append(f"speech-to-text median {sorted(stt)[len(stt) // 2]:.2f}s")
    slow = sorted(rows, key=lambda r: -(r.get("brain_s") or r.get("work_s") or 0))[:5]
    out.append("slowest: " + "; ".join(f"{r.get('brain_s', r.get('work_s'))}s {r.get('said', '')[:50]!r}" for r in slow))
    return "\n".join(out)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    print(summary())
