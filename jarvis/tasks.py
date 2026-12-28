"""Background tasks: the same loop as a spoken request, run out of sight.

Each task runs on its own thread with its own cancel event, its own web mode (a
headless browser with a saved profile) and no desktop tools. It never asks: a
step that would need the user's yes is not done and is listed as waiting. Its
state is kept in tmp/tasks/<id>.json.
"""

import json
import os
import queue
import threading
import time
import uuid

from . import cancel as cancelling, config, desktop, web

DIR = config.ROOT / "tmp" / "tasks"
BUDGET = 150  # tool calls
_EVENTS = {}  # id -> cancel event of a running task
_LOCK = threading.Lock()
ANNOUNCE = queue.Queue()  # finish messages the voice loop speaks when it is idle
VOICE_LOOP = False  # set by the voice loop while it runs


def _save(state: dict) -> None:
    with _LOCK:
        DIR.mkdir(parents=True, exist_ok=True)
        temp = DIR / f"{state['id']}.tmp"
        temp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(temp, DIR / f"{state['id']}.json")


def _all() -> list:
    with _LOCK:
        states = []
        for path in DIR.glob("*.json"):
            try:
                states.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                pass
    return sorted(states, key=lambda s: s.get("started", ""))


def load(task_id: str) -> dict:
    return next((s for s in _all() if s.get("id") == task_id), None)


_ONE_AT_A_TIME = threading.Lock()


def start(goal: str, speak=None, mode: str = None) -> str:
    from . import mode as jmode
    task_id = uuid.uuid4().hex[:8]
    state = {"id": task_id, "goal": goal, "mode": mode or jmode.current(), "status": "running", "started": time.strftime("%Y-%m-%d %H:%M:%S"),
             "finished": "", "steps": 0, "checklist": [], "last_step": "", "answer": "", "pending_approvals": []}
    event = _EVENTS[task_id] = threading.Event()
    _save(state)
    threading.Thread(target=_run, args=(state, event, speak), name=f"task-{task_id}", daemon=True).start()
    return task_id


def _run(state: dict, event: threading.Event, speak) -> None:
    from . import brain  # brain imports the tools, which import this module

    def on_event(kind, detail):
        if kind != "step":
            return
        name, args, output = detail
        state["steps"] += 1
        state["last_step"] = f"{name}: {output[:120]}"
        if name == "update_plan" and output.startswith("plan saved"):
            state["checklist"] = args["items"]
        _save(state)

    def confirm(prompt: str) -> bool:
        state["pending_approvals"].append(prompt)
        _save(state)
        return False

    # one background task at a time: they share the background browser, and one
    # task's page reads must never be mixed with another's clicks
    locked = _ONE_AT_A_TIME.acquire(blocking=False)
    if not locked:
        state["status"] = "queued"
        _save(state)
        while not locked and not event.is_set():  # a cancel must not wait for its turn
            locked = _ONE_AT_A_TIME.acquire(timeout=0.2)
        state["status"] = "running"
        _save(state)
    cancelling.use(event)
    try:
        if not event.is_set():
            desktop.init_thread()
            with web.use_mode("background"):
                try:
                    answer = brain.ask([{"role": "user", "content": state["goal"]}], on_event=on_event,
                                       confirm=confirm, voice=False, budget=BUDGET, background=True,
                                       mode=state.get("mode"))
                finally:
                    # work results (a filled form, a page to check) stay open for the user
                    web.close_tab(keep=state.get("mode") == "work")
                    _open_finished()
        else:
            answer = "Cancelled before it started."
        if event.is_set():
            state["status"] = "cancelled"
        elif state["pending_approvals"]:
            state["status"] = "needs_approval"
            answer += "\nWaiting for your approval: " + "; ".join(state["pending_approvals"])
        else:
            state["status"] = "done"
    except Exception as exc:
        state["status"], answer = "failed", f"{type(exc).__name__}: {str(exc)[:300]}"
    finally:
        if locked:
            _ONE_AT_A_TIME.release()
    state["answer"] = answer
    state["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _save(state)
    _EVENTS.pop(state["id"], None)
    cancelling.use(None)
    word = {"failed": "failed", "cancelled": "cancelled"}.get(state["status"], "done")
    summary = f"Background task {word}: {' '.join(answer.split())[:200]}"
    print(f"  [background] {summary}")
    _tell_owner_if_away(state, answer)
    if VOICE_LOOP:
        ANNOUNCE.put(summary)  # never talk over Jarvis from this thread
    elif speak:
        try:
            speak(summary)
        except Exception as exc:
            print(f"  [background] could not announce it: {str(exc)[:120]}")


AWAY_SECONDS = 300  # no keyboard or mouse for this long = the owner is away from the laptop


def _tell_owner_if_away(state: dict, answer: str) -> None:
    """A job finished or got stuck while the owner was away: a short WhatsApp to their own number."""
    if state.get("status") not in ("done", "needs_approval", "failed"):
        return
    from . import config, whatsapp
    if not config.WHATSAPP_SELF:
        return
    try:
        if whatsapp.idle_seconds() < AWAY_SECONDS:
            return
    except Exception:
        return
    head = {"done": "Jarvis: done -", "needs_approval": "Jarvis: waiting for you -", "failed": "Jarvis: failed -"}
    text = f"{head[state['status']]} {state.get('goal', '')[:120]}\n{' '.join(answer.split())[:600]}"

    def send():
        try:
            print(f"  [whatsapp] {whatsapp.notify_owner(text)[:120]}")
        except Exception as exc:
            print(f"  [whatsapp] could not message you: {str(exc)[:120]}")
    threading.Thread(target=send, daemon=True).start()


def _open_finished() -> None:
    """Open the documents this task made (their final versions), now that it is done."""
    from . import docbuilder, documents
    for path in docbuilder.take_finished():
        if os.path.isfile(path) and not documents._hidden():
            try:
                os.startfile(path)  # noqa: S606 - the task's own new file
            except OSError:
                pass


def status(task_id: str = None) -> str:
    states = [load(task_id)] if task_id else _all()[-10:]
    if task_id and states[0] is None:
        return f"ERROR: no background task with id {task_id!r}"
    lines = []
    for s in states:
        done = sum(bool(i.get("done")) for i in s["checklist"])
        progress = f"{done}/{len(s['checklist'])} items, " if s["checklist"] else ""
        state = s["status"]
        if state == "running" and s["id"] not in _EVENTS:
            state = "stopped (Jarvis was closed while it ran)"
        line = f"{s['id']}: {state}, {progress}{s['steps']} steps, started {s['started']} - {s['goal'][:150]}"
        if s["last_step"]:
            line += f"\n  last step: {s['last_step']}"
        if s["pending_approvals"]:
            line += "\n  waiting for approval: " + "; ".join(
                f"{n}) {p}" for n, p in enumerate(s["pending_approvals"], 1))
        if s["answer"]:
            line += f"\n  answer: {s['answer'] if task_id else s['answer'][:300]}"
        lines.append(line)
    if states and not any(s["pending_approvals"] for s in states):
        lines.append("nothing is waiting for approval")
    return "\n".join(lines) or "no background tasks"


def cancel(task_id: str) -> str:
    event = _EVENTS.get(task_id)
    if event is None:
        return f"ERROR: no running background task with id {task_id!r}"
    cancelling.request_for(event)
    return f"cancelling background task {task_id}: it stops at its next step"
