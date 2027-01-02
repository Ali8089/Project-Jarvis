"""Lessons from finished tasks, with a score, shown again when a similar task comes.

Who judges: after a task that used tools, a separate model call sees only the
request, the steps with their results, and the answer. Clear success or failure
moves the score a little; doubt changes nothing. The owner's thumbs or comment
overrides it. Asking again or correcting counts against; silence is neutral.
"""

import json
import re
import threading
import time

from . import memory, recipes

ON = True  # tests and benchmarks switch it off
SIMILAR = 0.45  # how alike two requests must be (measured: same kind of task mostly 0.46+, unrelated 0.25 or less)
SAID = 10       # the owner's latest comments, shown with every task
STEP = 0.3  # one reviewer verdict
LONG = 6  # a job of this many steps is worth writing down how it was done
_last = {"said": "", "at": 0.0}
_CORRECTION = re.compile(r"^\W*(no\b(?!\W+(?:problem|thanks|thank you|worries|need)\b)|nope|wrong\b|that'?s (wrong|not)|not what|not that|try again|i (said|asked|meant)|"
                         r"you (didn'?t|did not)|nahi\b|galat\b)", re.I)

REVIEW_PROMPT = """You check another agent's finished task. You see only the request, its steps with their results, and its answer.
Judge from that evidence whether the request was really done. Reply with JSON only:
{"verdict": "good" | "bad" | "unsure", "lesson": "one short sentence for next time"}
good: the steps show it was done. bad: it was not done, or the answer claims more than the steps show. unsure: anything else.
The lesson says what to do or avoid on a similar task (name the tool or order that mattered), never personal details. Empty when unsure."""
HOWTO_PROMPT = """
If the verdict is good, also give "howto": the steps that worked, as a short numbered list (tool names and what to put in them,
without this task's particular values or any personal details), so the next similar job can follow it."""


def _db():
    conn = memory._conn()
    conn.execute("CREATE TABLE IF NOT EXISTS lessons (id INTEGER PRIMARY KEY, request TEXT, text TEXT, "
                 "score REAL, by TEXT, evidence TEXT, howto TEXT, vec TEXT, ts REAL)")
    return conn


def _close(a: list, b: list) -> float:
    return sum(x * y for x, y in zip(a, b)) if len(a) == len(b) else 0.0


def _matches(request: str) -> list:
    """[(similarity, id, text, score, howto)] of the lessons about requests like this one."""
    with _db() as conn:
        rows = conn.execute("SELECT id, request, text, score, vec, howto FROM lessons").fetchall()
    if not rows:
        return []
    q = memory.embed([request])[0]
    out = []
    for rid, asked, text, score, vec, howto in rows:
        vec = json.loads(vec)
        if len(vec) != len(q):  # written with another embedding model: redo it
            vec = memory.embed([asked])[0]
            with _db() as conn:
                conn.execute("UPDATE lessons SET vec=? WHERE id=?", (json.dumps(vec), rid))
        near = _close(q, vec)
        if near >= SIMILAR:
            out.append((near, rid, text, score, howto or ""))
    return sorted(out, reverse=True)


def add(request: str, text: str, score: float, by: str, evidence: str = "", howto: str = "") -> None:
    """A new lesson, or the same task's lesson updated (one per near-identical request)."""
    same = next((m for m in _matches(request) if m[0] >= 0.95), None)
    with _db() as conn:
        if same is not None and by != "owner" and conn.execute("SELECT by FROM lessons WHERE id=?", (same[1],)).fetchone()[0] == "owner":
            return  # what the owner said about a task is never replaced by the reviewer's view
        if same is None:
            conn.execute("INSERT INTO lessons (request, text, score, by, evidence, howto, vec, ts) VALUES (?,?,?,?,?,?,?,?)",
                         (request[:500], text[:300], score, by, evidence[:2000], howto[:1500],
                          json.dumps(memory.embed([request])[0]), time.time()))
        else:
            total = score if by == "owner" else max(-1.0, min(1.0, same[3] + score))
            conn.execute("UPDATE lessons SET text=?, score=?, by=?, evidence=?, howto=?, ts=? WHERE id=?",
                         (text[:300] or same[2], total, by, evidence[:2000], howto[:1500] or same[4], time.time(), same[1]))


def relevant(request: str, k: int = 2) -> str:
    """Lines for the prompt about similar past tasks, or ''."""
    if not ON or not (request or "").strip():
        return ""
    with _db() as conn:  # what the owner asked for in their own words holds for other tasks too
        said = conn.execute("SELECT evidence, request FROM lessons WHERE by='owner' AND evidence!='' ORDER BY ts DESC "
                            "LIMIT ?", (SAID,)).fetchall()
    told = "".join(f"\n- {comment[:300]} (said about: {asked[:80]})" for comment, asked in said)
    if told:
        told = "\n\n[The user's own instructions from earlier tasks - follow each wherever it applies]" + told
    found = [m for m in _matches(request) if m[3]][:k]
    if not found:
        return told
    lines = [f"- {'worked' if m[3] > 0 else 'went wrong'}: {m[2]}" for m in found]
    howto = next((m[4] for m in found if m[4] and m[3] > 0), "")  # a saved skill, only while it still scores well
    if howto:
        lines.append("How a similar job was done before:\n" + howto)
    return told + "\n\n[Lessons from similar past tasks]\n" + "\n".join(lines)


def heard(said: str) -> None:
    """A new request: did they have to repeat or correct the last one?"""
    before, at = _last["said"], _last["at"]
    _last.update(said=said or "", at=time.time())
    if not ON or not before or not said or time.time() - at > 900:
        return
    again = len(said) > 12 and _close(*memory.embed([before, said])) >= 0.93
    if again or _CORRECTION.search(said):
        recipes.forget(before)
        add(before, f"The user had to ask again or correct this: \"{said[:120]}\"", -STEP, "owner-again")


def feedback(request: str, good: bool, comment: str = "") -> None:
    """The owner's thumbs (and comment): overrides the reviewer."""
    text = comment.strip() or ("The way this was done was right." if good else "The owner was not happy with how this was done.")
    if not good:
        recipes.forget(request)  # a saved routine must not replay what the owner did not like
    add(request, text, 1.0 if good else -1.0, "owner", comment)


def _ask_reviewer(evidence: str, long: bool = False) -> str:
    from . import router

    stream, _provider = router.open_stream(
        [{"role": "system", "content": REVIEW_PROMPT + (HOWTO_PROMPT if long else "")},
         {"role": "user", "content": evidence}], [], think=False, max_tokens=500 if long else 200)
    return "".join(c.choices[0].delta.content or "" for c in stream if c.choices)


def review(rec: dict) -> None:
    """Judge one finished request (a jarvis/trace.py record)."""
    try:
        steps = "\n".join(f"- {t['name']} {t['args'][:200]} -> {t['output'][:300]}" for t in rec["tools"][-15:])
        evidence = f"Request: {rec['said'][:800]}\nSteps:\n{steps}\nAnswer: {rec['answer'][:800]}"
        got = re.search(r"\{.*\}", _ask_reviewer(evidence, len(rec["tools"]) >= LONG), re.S)
        said = json.loads(got.group(0)) if got else {}
        move = {"good": STEP, "bad": -STEP}.get(said.get("verdict"))
        if move and str(said.get("lesson", "")).strip():
            howto = said.get("howto", "") if move > 0 else ""
            howto = "\n".join(map(str, howto)) if isinstance(howto, list) else str(howto or "")
            add(rec["said"], str(said["lesson"]).strip(), move, "reviewer", evidence, howto.strip())
    except Exception as exc:  # learning must never cost the owner an answer
        print(f"  [lesson] not saved: {str(exc)[:80]}")


def after(rec: dict) -> None:
    """After an answer: review it off-thread, if it did anything."""
    if ON and rec and rec.get("tools") and not rec.get("error"):
        threading.Thread(target=review, args=(rec,), name="lesson-review", daemon=True).start()
