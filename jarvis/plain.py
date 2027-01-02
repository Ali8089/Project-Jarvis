"""What the app shows and says, in a person's words: steps as plain sentences, answers without markup or
file paths, and a long result told in a sentence or two."""

import ast
import os
import re
from urllib.parse import urlparse

_PATH = re.compile(r"[A-Za-z]:\\(?:[^\\\n`*\"<>|]+\\)*([^\\\n`*\"<>|]+?\.[A-Za-z0-9]{2,5})\b")


def tidy(text: str) -> str:
    """The text without markdown marks; a full file path becomes the file's name."""
    text = _PATH.sub(r"\1", str(text or ""))
    text = re.sub(r"\[([^\]]+)\]\((?:https?://)[^)]+\)", r"\1", text)  # a link keeps its words
    text = re.sub(r"https?://(?:www\.)?([^/\s)]+)\S*", r"\1", text)
    text = re.sub(r"^\s*\|?[\s:|-]{5,}\|?\s*$\n?", "", text, flags=re.M)  # a table's ruler line
    return re.sub(r"\*\*|__|`|^\s*#{1,6}\s*", "", text, flags=re.M).strip()


def brief(request: str, answer: str) -> str:
    """What Jarvis would say about a finished task, or '' when the answer is already short enough to say."""
    answer = str(answer or "").strip()
    if len(answer) <= 220 and "\n" not in answer and not _PATH.search(answer):
        return ""
    from . import safety, wa_chat

    said = wa_chat._llm(
        "You are Jarvis, telling your owner out loud how their request went, as a capable person would: at most "
        "two short sentences with what you did and the main finding or problem. If a file was made, say it is "
        "ready for them; never read out a file name, path or link. No markdown, lists or symbols. Use only what "
        "the result says, in the language of the request.\n"
        f"Request: {safety.redact(str(request))[:600]}\nResult: {safety.redact(answer)[:6000]}")
    if said:
        return tidy(said).strip('"')
    first = re.split(r"(?<=[.!?])\s+", tidy(answer).replace("\n", " "))  # no model: the first two sentences
    return " ".join(first[:2])[:300]


def _short(value, most: int = 70) -> str:
    text = " ".join(tidy(str(value or "")).split())  # a path becomes its name before anything is cut
    return text if len(text) <= most else text[:most - 1].rstrip() + "\u2026"


def _named(args: dict, *keys) -> str:
    return next((str(args[k]) for k in keys if args.get(k)), "")


_STEPS = {
    "web_search": lambda a: f"Searching the web for \u201c{_short(a.get('query'))}\u201d",
    "read_pdf": lambda a: "Reading a PDF",
    "my_tool": lambda a: "Using one of my own tools",
    "make_tool": lambda a: "Suggesting a new tool for you to approve",
    "fix_own_code": lambda a: "Suggesting a fix for you to approve",
    "read_own_code": lambda a: "Looking at my own code",
    "read_page": lambda a: "Reading " + (urlparse(str(a.get("url", ""))).netloc.replace("www.", "") or "a web page"),
    "list_files": lambda a: "Looking through your files",
    "read_file": lambda a: "Reading " + (os.path.basename(_named(a, "path")) or "a file"),
    "ingest_file": lambda a: "Reading " + (os.path.basename(_named(a, "path")) or "a file"),
    "write_document": lambda a: "Writing " + (f"\u201c{_short(a.get('title'))}\u201d" if a.get("title") else "the document"),
    "doc_start": lambda a: "Starting the document",
    "doc_add": lambda a: "Writing the next part of the document",
    "doc_edit": lambda a: "Improving the document",
    "doc_open": lambda a: "Opening the document",
    "doc_finish": lambda a: "Saving the document",
    "render_check": lambda a: "Checking how the pages look",
    "note": lambda a: "Noting a finding",
    "check_citations": lambda a: "Checking the sources",
    "compute": lambda a: "Working out the numbers",
    "run_command": lambda a: "Running something on your laptop",
    "cua_run_code": lambda a: "Using an app on your laptop",
    "run_plan": lambda a: "Using " + (_short(_named(a, "window", "app"), 40) or "an app on your laptop"),
    "click_screen": lambda a: "Clicking on the screen",
    "click_row": lambda a: "Picking an item on the screen",
    "see_screen": lambda a: "Looking at the screen",
    "read_window": lambda a: "Reading what is on the screen",
    "list_windows": lambda a: "Checking which apps are open",
    "open_app": lambda a: "Opening " + (_short(_named(a, "name", "app"), 40) or "an app"),
    "focus_window": lambda a: "Switching windows",
    "window_action": lambda a: "Arranging a window",
    "browser_read": lambda a: "Reading a web page",
    "run_browser_plan": lambda a: "Working on " + _site(a),
    "youtube_play": lambda a: "Playing it on YouTube",
    "spotify_play": lambda a: "Playing it on Spotify",
    "media_key": lambda a: "Controlling the music",
    "whatsapp": lambda a: "Using WhatsApp",
    "remember": lambda a: "Saving that to memory",
    "recall": lambda a: "Checking what I remember",
    "read_profile": lambda a: "Checking your details",
    "save_profile": lambda a: "Updating your details",
    "remind": lambda a: "Setting a reminder",
    "delegate": lambda a: "Getting a helper to work on part of it",
    "update_plan": lambda a: "Planning the next steps",
    "current_time": lambda a: "Checking the time",
    "read_aloud": lambda a: "Reading it out",
}
_SERVERS = {"paper": "Looking through research papers", "excel": "Working on the spreadsheet",
            "markitdown": "Reading a file", "gmail": "Checking Gmail", "gdrive": "Looking in Google Drive",
            "gcalendar": "Checking your calendar", "m365": "Using Microsoft 365", "telegram": "Using Telegram"}


def _site(args: dict) -> str:
    for step in args.get("steps") or []:
        url = step.get("url") if isinstance(step, dict) else ""
        if url:
            return urlparse(str(url)).netloc.replace("www.", "") or "a website"
    return "a website"


def step(detail: str) -> str:
    """One of the brain's step reports ("name {args}  [tier]"), or a sentence it said, as a plain line."""
    line = str(detail or "").strip()
    found = re.match(r"^([a-z0-9_]+) (\{.*\})\s+\[\w+\]$", line, re.S)
    if not found:
        return tidy(line.splitlines()[0] if line else "")[:140]
    name = found.group(1)
    try:
        args = ast.literal_eval(found.group(2))
    except (ValueError, SyntaxError):
        args = {}
    if "__" in name:
        return _SERVERS.get(name.split("__")[0], "Using a connected service")
    try:
        return tidy(_STEPS[name](args))  # a full path named in a step becomes the file's name
    except (KeyError, AttributeError, TypeError):
        return "Working on it"
