"""Jarvis learns lasting facts about the owner by itself, without being told "remember". LOCKED CORE FILE.

After a request, a separate model call with no tools reads only what the owner said (never pages, files or answers)
and the saved facts nearest to it. It may add a fact, or replace one that is no longer true; the old one is kept,
marked as past. Anything that looks like a secret is not saved.
"""

import json
import re
import threading

from . import memory, safety

# the owner speaks of themselves or their own people, things and wishes: otherwise no model call is spent
_ABOUT_ME = re.compile(r"\b(?:i|i'?m|i'?ve|my|mine|we|our|us|mera|meri|mere|hum|hamara|hamari|main|mujhe)\b", re.I)
_SECRET = re.compile(r"pass ?word|passcode|\bpin\b|\bcvv\b|\botp\b|api.?key|secret|token|card number|passport|\bhkid\b|"
                     r"\b(?:\d[ -]?){9,}\b", re.I)
PROMPT = """You keep the long-term memory of a personal assistant. You get one thing its owner just said and the saved facts nearest to it.
Save only what will still matter in a month: who people are to them, their work or business (customers, suppliers, prices,
products, rules), studies, places, lasting preferences and ways of working, dates that matter, ongoing projects and decisions.
Never save: a one-time request or command, a question, what they did today, a passing mood, guesses, or any password, number of a
card, account or ID. Most of the time there is nothing to save.
Reply with JSON only: {"save": ["one clear sentence, naming them 'the user'"], "replace": [{"id": 12, "text": "the fact as it is now"}]}
replace: only when what they said makes a saved fact wrong or out of date."""


def learn(said: str) -> list:
    """Save what is worth keeping from the owner's own words. Returns what was saved."""
    from . import router

    near = memory.facts_like(said)
    stream, _ = router.open_stream(
        [{"role": "system", "content": PROMPT},
         {"role": "user", "content": "Saved facts:\n" + ("\n".join(f"{i}: {t}" for i, t in near) or "none")
                                     + f"\n\nThe owner said:\n{safety.redact(said)[:3000]}"}], [], think=False, max_tokens=300)
    text = "".join(c.choices[0].delta.content or "" for c in stream if c.choices)
    got = json.loads(re.search(r"\{.*\}", text, re.S).group(0))
    kept = []
    for row in (got.get("replace") or [])[:3]:
        new = str(row.get("text", "")).strip()[:300]
        if new and not _SECRET.search(new) and any(i == row.get("id") for i, _t in near):
            memory.replace_fact(row["id"], new)
            kept.append(new)
    for new in (got.get("save") or [])[:3]:
        new = str(new).strip()[:300]
        if kept and got.get("replace"):
            break  # the change is saved already: the model tends to say it twice
        if new and not _SECRET.search(new) and not any(memory._similar_enough(new, t) for t in [t for _i, t in near] + kept):
            memory.remember_fact(new)
            kept.append(new)
    return kept


def after(said: str) -> None:
    """Off-thread, after an answer: the owner never waits for it."""
    from . import lessons
    if not lessons.ON or not 12 <= len(said or "") <= 6000 or not _ABOUT_ME.search(said):
        return

    def work():
        try:
            for fact in learn(said):
                print(f"  [memory] saved: {fact[:120]}")
        except Exception as exc:  # remembering must never cost the owner an answer
            print(f"  [memory] not saved: {type(exc).__name__}")
    threading.Thread(target=work, name="facts", daemon=True).start()
