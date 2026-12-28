"""What happened in each request: kept in tmp/traces/ and, with LANGSMITH_API_KEY
in .env, also sent to LangSmith so mistakes can be studied there.

Uploads go through the langsmith package, in a thread after the answer: timed on
2026-12-28 it delivered in 0.4 s against 1.0 s for a plain HTTP post. Secret values from .env, e-mail addresses and
phone numbers are masked first; everything else (the request, tool results, the answer) is kept.
"""

import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone

from . import config, safety

DIR = config.ROOT / "tmp" / "traces"
KEY = os.environ.get("LANGSMITH_API_KEY", "").strip()
URL = os.environ.get("LANGSMITH_ENDPOINT", "https://api.smith.langchain.com").strip().rstrip("/")
PROJECT = os.environ.get("LANGSMITH_PROJECT", "jarvis").strip()
MAX_CHARS = 6000  # per field
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")
_PHONE = re.compile(r"\+\d{1,3}[ -]?\d{4}[ -]?\d{4}")
_local = threading.local()
_warned = False
_client = None


def _clean(value) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    for name, secret in os.environ.items():
        if len(secret) >= 6 and (re.search(r"KEY|TOKEN|SECRET|PASSWORD", name, re.I) or name == "WHATSAPP_SELF"):
            text = text.replace(secret, "***")
    return _PHONE.sub("+***", _EMAIL.sub("***@***", safety.redact(text)))[:MAX_CHARS]


def start(said: str, mode: str) -> None:
    _local.run = {"id": str(uuid.uuid4()), "start": time.time(), "perf": time.perf_counter(),
                  "said": said, "mode": mode, "tools": []}


def tool(name: str, args: dict, output: str) -> None:
    """One tool result, as it reaches the model."""
    run = getattr(_local, "run", None)
    if run is not None:
        run["tools"].append({"name": name, "args": _clean(args), "output": _clean(output), "at": time.time()})


def end(answer: str, timing: dict, laps: list, error: str = "") -> None:
    run = getattr(_local, "run", None)
    if run is None:
        return None
    _local.run = None
    try:
        offset = run["start"] - run.pop("perf")  # perf_counter -> clock time
        rec = dict(run, said=_clean(run["said"]), answer=_clean(answer or ""), end=time.time(),
                   error=_clean(error) if error else "", timing={k: v for k, v in timing.items() if k not in ("said", "answer")},
                   laps=[{"model": l["provider"], "start": l["start"] + offset, "end": l["end"] + offset,
                          "first_token_s": round(l["ttft"], 2), "prompt_tokens": l["prompt"]} for l in laps])
        DIR.mkdir(parents=True, exist_ok=True)
        with (DIR / (time.strftime("%Y-%m-%d") + ".jsonl")).open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        if KEY:  # not a daemon: a one-shot run waits for its upload (10 s at most)
            threading.Thread(target=_send, args=(_runs(rec),), name="trace-upload").start()
        return rec
    except Exception as exc:  # tracing must never cost the owner an answer
        print(f"  [trace] not saved: {str(exc)[:100]}")


def _stamp(t: float) -> datetime:
    return datetime.fromtimestamp(t, timezone.utc)


def _runs(rec: dict) -> list:
    """The request as a LangSmith run, with a child run per model call and tool call."""
    def make(rid, parent, name, kind, begin, finish, inputs, outputs, **extra):
        order = _stamp(begin).strftime("%Y%m%dT%H%M%S%fZ") + rid
        run = {"id": rid, "trace_id": rec["id"], "name": name, "run_type": kind, "session_name": PROJECT,
               "dotted_order": parent["dotted_order"] + "." + order if parent else order,
               "start_time": _stamp(begin).isoformat(), "end_time": _stamp(finish).isoformat(),
               "inputs": inputs, "outputs": outputs, **extra}
        if parent:
            run["parent_run_id"] = parent["id"]
        return run

    root = make(rec["id"], None, rec["said"][:80] or "request", "chain", rec["start"], rec["end"],
                {"said": rec["said"]}, {"answer": rec["answer"]},
                extra={"metadata": dict(rec["timing"], mode=rec["mode"])})
    if rec["error"]:
        root["error"] = rec["error"]
    runs = [root]
    for lap in rec["laps"]:
        runs.append(make(str(uuid.uuid4()), root, lap["model"] or "model", "llm", lap["start"], lap["end"], {}, {},
                         extra={"metadata": {"first_token_s": lap["first_token_s"], "prompt_tokens": lap["prompt_tokens"]}}))
    before = rec["start"]
    for t in rec["tools"]:
        # a tool began when the previous thing ended: the last model call or tool before it
        begin = max([before] + [lap["end"] for lap in rec["laps"] if lap["end"] <= t["at"]])
        run = make(str(uuid.uuid4()), root, t["name"], "tool", begin, t["at"], {"args": t["args"]}, {"result": t["output"]})
        if t["output"].startswith(("ERROR", "BLOCKED", "FAILED", "DENIED")):
            run["error"] = t["output"][:500]
        runs.append(run)
        before = t["at"]
    return runs


def _failed(exc) -> None:
    global _warned
    if not _warned:  # once: a bad key or no network must not fill the console
        _warned = True
        print(f"  [trace] LangSmith did not take it (kept in tmp/traces): {str(exc)[:100]}")


def _send(runs: list) -> None:
    global _client
    try:
        if _client is None:  # imported here: it takes a second and only this thread waits
            from langsmith import Client
            logging.getLogger("langsmith").setLevel(logging.ERROR)
            from urllib3.util import Retry
            _client = Client(api_url=URL, api_key=KEY, timeout_ms=10000, retry_config=Retry(total=0), tracing_error_callback=_failed)
        for run in runs:
            run = dict(run)
            _client.create_run(project_name=run.pop("session_name"), **run)
        _client.flush(timeout=10)  # without a limit it waits for ever when offline
    except Exception as exc:
        _failed(exc)
