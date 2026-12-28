"""Workers for big jobs: Jarvis hands separate parts to copies of itself, watches
their steps, stops one that drifts or keeps failing, and checks what comes back.

Limits are in code, not in words: a worker has only the tools named for it and
never one that uses the screen, sends, remembers or starts more workers; it runs
in the background, where every step that needs a yes is refused. One log per
worker in tmp/workers/.
"""

import json
import re
import threading
import time
import uuid

from . import cancel as cancelling, config, desktop, web

DIR = config.ROOT / "tmp" / "workers"
ALLOWED = {"web_search", "read_pdf", "run_browser_plan", "browser_read", "read_file", "list_files", "read_result",
           "compute", "current_time", "update_plan", "write_document", "note", "check_citations", "recall"}
ALWAYS = {"read_result", "current_time", "update_plan"}
_BROWSER = {"run_browser_plan", "browser_read"}
MAX_WORKERS = 4
MAX_STEPS = 30
MAX_FAILS = 4  # failed steps in a row
CHECK_EVERY = 6  # steps between "is it still on the task?"
_browser_lock = threading.Lock()  # one worker in the shared background browser at a time

WATCH_PROMPT = """A worker was given a task. From its steps so far, is it still working on that task and doing it properly?
Reply with JSON only: {"on_track": true or false, "why": "one short sentence"}. Say false only when it clearly has
left the task, repeats itself without progress, or is inventing results."""


def _on_track(task: str, steps: list) -> str:
    """'' when the worker is fine, else why it should be stopped."""
    from . import router

    try:
        seen = "\n".join(steps[-CHECK_EVERY:])
        stream, _provider = router.open_stream(
            [{"role": "system", "content": WATCH_PROMPT}, {"role": "user", "content": f"Task: {task}\nSteps:\n{seen}"}],
            [], think=False, max_tokens=120)
        text = "".join(c.choices[0].delta.content or "" for c in stream if c.choices)
        said = json.loads(re.search(r"\{.*\}", text, re.S).group(0))
        return "" if said.get("on_track", True) else str(said.get("why") or "it left the task")
    except Exception:
        return ""  # no verdict is not a fault of the worker


def _save(job: dict) -> None:
    try:
        DIR.mkdir(parents=True, exist_ok=True)
        (DIR / f"{job['id']}.json").write_text(
            json.dumps({k: v for k, v in job.items() if not k.startswith("_")}, ensure_ascii=False, indent=1),
            encoding="utf-8")
    except OSError:
        pass


def recent(n: int = 8) -> list:
    """The latest worker logs, newest first (for the app)."""
    out = []
    for path in sorted(DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:n] if DIR.is_dir() else []:
        try:
            out.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
    return out


def _work(job: dict) -> None:
    from . import brain

    def on_event(kind, detail):
        if kind != "step":
            return
        name, args, output = detail
        job["steps"].append(f"{name} {json.dumps(args, ensure_ascii=False)[:160]} -> {output[:200]}")
        job["_fails"] = job["_fails"] + 1 if output.startswith(("ERROR", "FAILED", "BLOCKED", "DENIED")) else 0
        _save(job)

    cancelling.use(job["_stop"])
    locked = False
    try:
        if _BROWSER & set(job["tools"]):
            while not locked and not job["_stop"].is_set():
                locked = _browser_lock.acquire(timeout=0.2)
        desktop.init_thread()
        with web.use_mode("background"):
            try:
                job["result"] = brain.ask([{"role": "user", "content": job["task"]}], on_event=on_event,
                                          confirm=lambda q: False, background=True, budget=MAX_STEPS,
                                          mode="work", only=job["tools"])
            finally:
                if _BROWSER & set(job["tools"]):
                    web.close_tab()
    except Exception as exc:
        job["failure"] = job["failure"] or f"{type(exc).__name__}: {str(exc)[:200]}"
    finally:
        if locked:
            _browser_lock.release()
        cancelling.use(None)


def _stop(job: dict, why: str) -> None:
    if not job["failure"]:
        job["failure"] = why
        cancelling.request_for(job["_stop"])


def run(jobs: list) -> str:
    """Run up to MAX_WORKERS parts side by side and report back to Jarvis."""
    jobs = [j for j in jobs or [] if isinstance(j, dict) and str(j.get("task", "")).strip()]
    if not jobs:
        return "ERROR: give jobs as [{\"task\": \"...\", \"tools\": [\"web_search\", ...]}]"
    if len(jobs) > MAX_WORKERS:
        return f"ERROR: at most {MAX_WORKERS} workers at once"
    made = []
    for j in jobs:
        asked = {str(t) for t in j.get("tools") or []}
        made.append({"id": uuid.uuid4().hex[:8], "task": str(j["task"]).strip(), "started": time.strftime("%Y-%m-%d %H:%M:%S"),
                     "tools": sorted((asked & ALLOWED or {"web_search"}) | ALWAYS), "not_given": sorted(asked - ALLOWED),
                     "steps": [], "result": "", "failure": "", "_fails": 0, "_checked": 0, "_stop": threading.Event()})
    for job in made:
        _save(job)
        job["_thread"] = threading.Thread(target=_work, args=(job,), name=f"worker-{job['id']}", daemon=True)
        job["_thread"].start()
    while any(job["_thread"].is_alive() for job in made):
        for job in made:
            if cancelling.requested():
                _stop(job, "stopped by the user")
            elif job["_fails"] >= MAX_FAILS:
                _stop(job, f"{MAX_FAILS} steps failed in a row")
            elif len(job["steps"]) - job["_checked"] >= CHECK_EVERY:
                job["_checked"] = len(job["steps"])
                why = _on_track(job["task"], job["steps"])
                if why:
                    _stop(job, f"off the task: {why}")
        for job in made:
            job["_thread"].join(0.2)
    report = []
    for n, job in enumerate(made, 1):
        _save(job)
        head = f"worker {n} ({job['task'][:100]})"
        if job["failure"]:
            report.append(f"{head}: STOPPED - {job['failure']}. Finish this part yourself, and tell the user "
                          f"what happened.\n  what it had: {job['result'][:600]}")
        else:
            report.append(f"{head}: {job['result'][:3000]}")
    return ("\n\n".join(report) + "\n\nThese are the workers' claims: check them against the request (and a source "
            "or file where it matters) before you answer.")
