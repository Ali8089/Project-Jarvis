"""Recipes — plans Jarvis has already worked out, saved for instant replay.

First time you ask for something: the model thinks and writes a plan (seconds).
Next time you ask the same thing: the saved plan runs with NO model call at all
(milliseconds). This is how Jarvis gets faster at your habits.

A recipe is just the plan the model wrote last time, plus the answer it gave,
stored in recipes.json next to main.py.
"""

import json
import re
import time

from . import config

PATH = config.ROOT / "recipes.json"

# Never replay for a query shorter than 3 words: the three-word "skip the ad"
# once matched a saved Hindi request and replayed its answer verbatim.
MIN_QUERY_WORDS = 3

# A recipe made only of waits proves nothing and can only waste time.
_REAL_ACTIONS = {"open", "close", "invoke", "set_text", "press", "type", "goto", "click", "fill"}
_SCROLL_KEYS = {"pagedown", "pageup", "up", "down", "home", "end"}


def _boring(steps: list) -> bool:
    """Plans that must never become recipes.

    Live session: a 13-step "scroll six pages" plan and a 13-step "scroll back
    up" plan were saved as recipes. They are slow to replay, depend on the
    exact scroll position, and pollute the recipe list. Scrolls belong to the
    instant scroll path, not to a recipe.
    """
    if len(steps or []) > 8:
        return True
    acts = [str(s.get("do", "")).lower() for s in steps or []]
    presses = [str(s.get("keys", "")).lower() for s in steps or [] if str(s.get("do", "")).lower() == "press"]
    if presses and set(acts) <= {"press", "wait", "expect"} and all(k in _SCROLL_KEYS for k in presses):
        return True
    from collections import Counter

    sigs = Counter((str(s.get("do", "")), str(s.get("keys", "")), str(s.get("text", "")), str(s.get("row", ""))) for s in steps or [])
    if any(c >= 4 for c in sigs.values()):
        return True
    return False

_DANGER_KEYS = {"delete", "shift+delete", "ctrl+delete", "ctrl+w", "ctrl+shift+w", "alt+f4", "ctrl+enter"}
_DANGER_LABEL_RE = re.compile(r"\b(delete|remove|discard|don'?t save|send|pay|buy|call)\b", re.I)
_FAILED_ANSWER_RE = re.compile(r"\b(couldn'?t|could not|can'?t|cannot|unable|failed|didn'?t work|error)\b|\?\s*$", re.I)


def _unsafe(item: dict) -> bool:
    """A replay runs with no thinking, so it must never destroy, send or call,
    and a turn that reported failure or asked a question taught us nothing."""
    for s in item.get("steps", []) or []:
        if str(s.get("keys", "")).lower().replace(" ", "") in _DANGER_KEYS:
            return True
        if any(_DANGER_LABEL_RE.search(str(s.get(k, "")).replace("\u2019", "'")) for k in ("name", "target", "row")):
            return True
    answer = str(item.get("answer", "")).replace("\u2019", "'")
    return bool(_FAILED_ANSWER_RE.search(answer))


_cache = None
_cache_mtime = 0.0


def _norm(text: str) -> str:
    """Lowercase, strip punctuation, squash spaces: 'Open Calculator!' -> 'open calculator'."""
    text = re.sub(r"[^a-z0-9\s]", " ", str(text).lower())
    return " ".join(text.split())


def load() -> list:
    """Load recipes from disk, with a mtime-based cache.

    The old code re-read and re-parsed recipes.json on every single lookup()
    call — and lookup() is called once per turn. With 43+ recipes this was
    several milliseconds of disk I/O + JSON parsing per question, for no
    reason: the file only changes when we save() a new recipe.
    """
    global _cache, _cache_mtime
    try:
        mtime = PATH.stat().st_mtime
    except OSError:
        return []
    if _cache is not None and mtime == _cache_mtime:
        return _cache
    try:
        _cache = json.loads(PATH.read_text(encoding="utf-8"))
        _cache_mtime = mtime
    except Exception:
        _cache = []
        _cache_mtime = mtime
    return _cache


def _save_all(items: list) -> None:
    global _cache
    PATH.write_text(json.dumps(items, indent=2, ensure_ascii=False), encoding="utf-8")
    _cache = items  # update cache immediately — no need to re-read from disk
    try:
        _cache_mtime_new = PATH.stat().st_mtime
    except OSError:
        _cache_mtime_new = time.time()
    global _cache_mtime
    _cache_mtime = _cache_mtime_new


def lookup(text: str):
    """The saved recipe for exactly this request (after normalisation), or None.

    No fuzzy matching: a replay runs with no thinking, so a request that is only
    similar goes to the model.
    """
    want = _norm(text)
    if len(set(want.split())) < MIN_QUERY_WORDS:
        return None  # too short to be safely identified as "the same job"
    for item in load():
        if _norm(item.get("ask", "")) == want and not _unsafe(item):
            return item
    return None


def forget(text: str) -> None:
    """Drop the saved routine for this request: it was not what the user wanted."""
    items = load()
    kept = [i for i in items if _norm(str(i.get("ask", ""))) != _norm(text)]
    if len(kept) != len(items):
        _save_all(kept)


def save(ask: str, window: str, steps: list, answer: str = "", kind: str = "desktop") -> None:
    """Remember a plan that worked. Replaces any earlier recipe for the same ask.

    kind is "desktop" (run_plan on a window) or "browser" (run_browser_plan).
    """
    # Never save a plan that does nothing: waits alone are not a recipe.
    if not any(str(s.get("do", "")).lower() in _REAL_ACTIONS for s in steps or []):
        return False
    # element ids (e12, @e3) only mean something in the snapshot they came from
    if any("id" in s or re.fullmatch(r"\s*@?e\d+\s*", str(s.get("target", ""))) for s in steps):
        return False
    if _boring(steps) or _unsafe({"steps": steps, "answer": answer}):
        return False
    items = [i for i in load() if _norm(i.get("ask", "")) != _norm(ask)]
    items.append(
        {
            "ask": ask,
            "kind": kind,
            "window": window,
            "steps": steps,
            "answer": answer,
            "saved": time.strftime("%Y-%m-%d %H:%M"),
        }
    )
    _save_all(items)
    return True


def migrate() -> int:
    """Clean up old 'browser' recipes that opened Jarvis's own Chrome window.

    Browser recipes are now replayed on the visible Chrome window through the
    desktop when Jarvis's CDP Chrome is not running. Recipes that relied on
    CDP-only DOM steps (click/fill) are dropped: they cannot be replayed
    reliably in the user's own window. Returns the number removed.
    """
    items = load()
    keep, removed = [], 0
    for it in items:
        if it.get("kind") == "browser":
            acts = {str(s.get("do", "")).lower() for s in it.get("steps", []) or []}
            if acts & {"click", "fill"}:
                removed += 1
                continue
        if _boring(it.get("steps", []) or []):
            removed += 1
            continue
        keep.append(it)
    if removed:
        _save_all(keep)
    return removed
