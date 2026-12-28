"""What the owner wrote for Jarvis, kept outside the project in Documents\\Jarvis:

about-me.md       read on every request
skills\\*.md       added only when a request matches the file's first line, "When: <regex>"

Both are plain files the owner can open and edit.
"""

import os
import re

from .documents import DOC_DIR

DIR = DOC_DIR


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8-sig") as f:
            return f.read().strip()
    except (OSError, UnicodeError):
        return ""


def about() -> str:
    text = _read(os.path.join(DIR, "about-me.md"))
    return "\n\n[About the user, in their own approved words]\n" + text if text else ""


def skills(request: str) -> str:
    """The skills whose "When:" line matches what the user is asking."""
    folder, out = os.path.join(DIR, "skills"), []
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        if not name.endswith(".md"):
            continue
        head, _, body = _read(os.path.join(folder, name)).partition("\n")
        if not head.lower().startswith("when:"):
            continue
        try:
            if re.search(head[5:].strip(), request or "", re.I):
                out.append(body.strip())
        except re.error:
            print(f"  [skill] {name}: its When: line is not a valid pattern")
    return "\n\n" + "\n\n".join(out) if out else ""
