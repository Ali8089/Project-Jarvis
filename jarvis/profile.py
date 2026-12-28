"""The owner's applicant profile: the facts forms ask for, in one file they own.

Documents\\Jarvis\\profile.md - plain markdown the owner can open and edit. Jarvis
fills forms only from it (or from what the owner says), never invents a fact,
and uploads only the files listed under "## Documents".
"""

import os
import re
import shutil

from . import documents

TEMPLATE = """# My profile
(Jarvis fills forms only from this file. Edit it any time. Leave unknown lines empty - Jarvis will ask.)

## Personal
- Full name:
- Email:
- Phone:
- Address:
- Nationality:
- Right to work (countries / visa):

## Education
- (degree, subject, university, years, grade)

## Experience
- (role, company, dates, two lines on what you did)

## Skills and languages
-

## Links
- LinkedIn:
- Portfolio / GitHub:

## Preferences
- Notice period / start date:
- Salary expectation:
- Locations:

## Documents
- CV:
- Cover letter:

## Standard answers
- Why this field:
"""


def path() -> str:
    return os.path.join(documents.DOC_DIR, "profile.md")


def read() -> str:
    p = path()
    if not os.path.isfile(p):
        return ("NO PROFILE YET. Ask the user for the facts this task needs (one short question at a time, or tell them "
                f"they can fill in the file), then save_profile. The file will be {p}. Sections:\n" + TEMPLATE)
    with open(p, encoding="utf-8") as f:
        return f"{p}\n\n" + f.read()


def save(text: str) -> str:
    text = str(text or "").strip()
    if not text.startswith("#"):
        return "ERROR: give the WHOLE profile as markdown, starting with '# My profile' (read_profile first, then change it)"
    p = path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    if os.path.isfile(p):
        shutil.copyfile(p, p + ".bak")  # one step of undo
    with open(p, "w", encoding="utf-8") as f:
        f.write(text + "\n")
    return f"profile saved to {p}" + (" (previous version kept as profile.md.bak)" if os.path.isfile(p + ".bak") else "")


def documents_listed() -> list:
    """Files named under '## Documents' (the only files forms may get without being named in the request)."""
    p = path()
    if not os.path.isfile(p):
        return []
    text = open(p, encoding="utf-8").read()
    m = re.search(r"(?ms)^##\s*Documents\s*$(.*?)(?=^##\s|\Z)", text)
    out = []
    for line in (m.group(1) if m else "").splitlines():
        val = line.split(":", 1)[1].strip() if ":" in line else ""
        if val:
            out.append(os.path.abspath(os.path.expanduser(val.strip('"'))))
    return out


def upload_allowed(file_path: str, request_text: str) -> str:
    """'' when this file may be uploaded, else why not."""
    full = os.path.abspath(os.path.expanduser(file_path or ""))
    if not os.path.isfile(full):
        return f"no such file: {full}"
    if any(os.path.normcase(full) == os.path.normcase(d) for d in documents_listed()):
        return ""
    name = os.path.basename(full).lower()
    stem = os.path.splitext(name)[0]
    low = (request_text or "").lower()
    if name in low or (len(stem) > 3 and stem in low) or os.path.normcase(full).lower() in low:
        return ""
    return ("only files listed under '## Documents' in the profile, or named by the user in this request, can be "
            f"uploaded - {os.path.basename(full)!r} is neither; ask the user")
