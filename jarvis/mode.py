"""Fast mode (default, everyday), work mode (long, careful jobs) or computer use mode (jarvis/cu.py).

The session mode is flipped by voice ("work mode" / "computer use mode" / "fast mode"); a background
task keeps the mode it was started in, whatever the session does afterwards.

A skill ("turn on finance mode") goes with any of the three: its file in jarvis/skills is added to what Jarvis is told,
until it is switched off. One at a time.
"""

import contextlib
import re
import threading
from pathlib import Path

_session = {"mode": "fast", "skill": ""}
_local = threading.local()


def set_session(mode: str) -> None:
    _session["mode"] = mode if mode in ("work", "computer") else "fast"


def current() -> str:
    return getattr(_local, "mode", None) or _session["mode"]


def is_work() -> bool:
    return current() == "work"


def is_computer() -> bool:
    return current() == "computer"


_ASKED = re.compile(r"^\W*(?:(?:hey|hi|ok|okay)\W+)?(?:jarvis\W+)?(?:(?:please|can you|could you)\W+)?(?:turn on|switch (?:on|to)|activate|enable|"
                    r"start|open|use|go (?:in)?to)\s+(?:the )?(computer(?: use)?|fast|work) mode(?: (?:on|in) (?:my|the) "
                    r"(?:laptop|computer|pc))?(?: on)?\b[\s,.]*(?:(?:and|then|to)\b[\s,]*)*(.*)$", re.I | re.S)


def asked(text: str):
    """("computer", "go to documents ...") for "turn on computer mode on my laptop and go to documents ...", or None."""
    m = _ASKED.match(re.sub(r"\bturn (?:the )?((?:computer(?: use)?|fast|work) mode) on\b", r"turn on \1", text or "", flags=re.I))
    return (m[1].split()[0].lower(), m[2].strip()) if m else None


SKILLS = {"finance": r"financ(?:e|ial)|invest(?:ing|ment)", "developer": r"(?:software )?develop(?:er|ment)|coding|programming",
          "study": r"study(?:ing)?|learning", "writer": r"writ(?:er|ing)"}
_LEAD = r"^\W*(?:(?:hey|hi|ok|okay|now|jarvis|please|can you|could you|i want you to)\W+)*"
_SKILL = r"(?:the |my )?(?P<what>" + "|".join(SKILLS.values()) + r") (?:mode|skill)"
_SKILL_ON = re.compile(_LEAD + r"(?:(?:turn on|switch (?:on|to)|activate|enable|start|use|enter|go (?:in)?to) )?" + _SKILL
                       + r"(?: on)?(?: please)?(?:\W*$|\W+(?:and|then)\b\W*(?P<rest>.+)$)", re.I | re.S)
_SKILL_OFF = re.compile(_LEAD + r"(?:(?:turn|switch) off|exit|leave|stop|end|disable|close) " + _SKILL + r"\W*$", re.I)


def skill_asked(text: str):
    """("finance", "look up Tencent") for "turn on finance mode and look up Tencent", ("", "") to switch off, or None."""
    text = re.sub(r"\b(turn|switch) ((?:the )?[\w ]{3,24}? (?:mode|skill)) (on|off)\b", r"\1 \3 \2", text or "", flags=re.I)
    text = re.sub(r"((?:mode|skill)) off\W*$", r"\1", text) if (bare := re.search(r"^\W*[\w ]{3,24} (?:mode|skill) off\W*$", text, re.I)) else text
    if _SKILL_OFF.match(text) or bare and _SKILL_ON.match(text):
        return "", ""
    m = _SKILL_ON.match(text)
    if not m:
        return None
    return next(name for name, words in SKILLS.items() if re.fullmatch(words, m["what"], re.I)), (m["rest"] or "").strip()


def set_skill(name: str) -> str:
    """Switch to this skill ("" for none); what to tell the owner."""
    before, _session["skill"] = _session["skill"], name if name in SKILLS else ""
    return f"{name.capitalize()} mode on." if name in SKILLS else f"{before.capitalize()} mode off." if before else "No skill was on."


def skill() -> str:
    held = getattr(_local, "skill", None)
    return _session["skill"] if held is None else held


def skill_text() -> str:
    """What the skill that is on adds to the instructions."""
    name = skill()
    return "\n\n" + (Path(__file__).parent / "skills" / f"{name}.md").read_text(encoding="utf-8").strip() if name in SKILLS else ""


@contextlib.contextmanager
def with_skill(name):
    """This thread works with that skill inside the block (a job keeps the one it was asked with)."""
    before = getattr(_local, "skill", None)
    _local.skill = name
    try:
        yield
    finally:
        _local.skill = before


@contextlib.contextmanager
def use(mode: str):
    """This thread runs in `mode` inside the block (background tasks)."""
    before = getattr(_local, "mode", None)
    _local.mode = mode
    try:
        yield
    finally:
        _local.mode = before
