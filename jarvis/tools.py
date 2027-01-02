"""The hands.

A tool is one small, honest job Jarvis can be asked to do. Each one has:

    name         what the model calls it
    description  plain English, read by the model to decide when to use it
    schema       which arguments it accepts and of what type
    tier         "read" = changes nothing, runs silently
                 "act"  = changes something, needs permission (later)
    run          the real Python function that does the work

The model never does anything itself. It only *asks* for a tool by name,
and this file is the only place where anything actually happens.
"""

import contextlib
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import config, desktop, reflex, browser, memory, guard, vision, web, documents, tasks, shell, canvas, mcp_tools


# Per thread: whether this request is a background task, and how to tell the
# user when a task it starts has finished.
CALLER = threading.local()

# All a background task may use: nothing that touches the user's screen or input.
BACKGROUND_TOOLS = {"run_browser_plan", "browser_read", "list_files", "read_file", "ingest_file", "read_result",
                    "current_time", "compute", "write_document", "update_plan", "recall", "background_status",
                    "run_command", "web_search"}  # searching needs no screen
_SCREEN_TOOLS = {"cua_run_code", "list_windows", "read_window", "open_app", "run_plan", "see_screen", "click_screen", "focus_window",
                 "window_action", "spotify_play", "youtube_play", "click_row", "media_key", "whatsapp"}


def in_background() -> bool:
    return getattr(CALLER, "background", False)


@contextlib.contextmanager
def caller(background: bool, notify, only: list = None):
    """only: the tools a worker was given; nothing else is offered or run."""
    before = in_background(), getattr(CALLER, "notify", None), getattr(CALLER, "only", None)
    CALLER.background, CALLER.notify = background, notify
    CALLER.only = set(only) if only is not None else None
    try:
        yield
    finally:
        CALLER.background, CALLER.notify, CALLER.only = before


def refused(name: str) -> str:
    """Why this tool is not run here, or ''."""
    only = getattr(CALLER, "only", None)
    if only is not None and name not in only:
        return f"ERROR[WORKER]: {name} is not one of this worker's tools; do the task with the ones you have"
    if not in_background() or name in BACKGROUND_TOOLS or name not in _TOOL_MAP:
        return ""
    if getattr(CALLER, "asks", False) and _TOOL_MAP[name].tier == "mcp":
        return ""  # mail and calendar: this job can wait for the owner's yes before it sends
    if name in ("remind", "goal", "move_task") and only is not None:  # a server job (no worker is given it): the owner asked by message
        return ""
    if name in _SCREEN_TOOLS:
        return (f"ERROR[BACKGROUND]: {name} uses the user's screen; in the background use the web, files and "
                "documents tools only")
    return f"ERROR[BACKGROUND]: {name} is not available inside a background task"


@dataclass
class Tool:
    name: str
    description: str
    schema: dict
    tier: str
    run: Callable[[dict], str]


_SECRET_NAME = re.compile(r"(^id_(rsa|dsa|ecdsa|ed25519)|credential|secret|password|token|\.(pem|key|pfx|p12|kdbx|ppk)$)", re.I)


def _private(p: Path) -> str:
    """Why the file tools must not touch this path, or ''."""
    if p.is_relative_to(config.ROOT) and not any(p.is_relative_to(d) for d in config.SHARED_DIRS):
        return "Jarvis's own program folder, which is private"
    try:
        parts = p.relative_to(config.WORKSPACE).parts
    except ValueError:
        parts = p.parts
    if any(x.startswith(".") or x.lower() == "appdata" for x in parts) or _SECRET_NAME.search(p.name):
        return "a hidden, settings or credentials location, which is private"
    return ""


def _safe_path(raw: str, listing: bool = False) -> Path:
    """Turn a path into a real one, but refuse anything outside the allowed
    folder. This is our first guardrail, and it lives at the lowest level:
    the tool itself checks, not the model, not the prompt."""
    raw = (raw or ".").strip()
    candidate = (config.WORKSPACE / raw).expanduser().resolve()
    try:
        candidate.relative_to(config.WORKSPACE)
    except ValueError:
        raise ValueError(
            f"'{raw}' is outside the folder I am allowed to see ({config.WORKSPACE})"
        )
    why = _private(candidate)
    # a folder on the way to a shared folder may be listed (only the shared part is shown)
    if why and not (listing and any(d.is_relative_to(candidate) for d in config.SHARED_DIRS)):
        raise ValueError(f"'{raw}' is {why}. Look in the user's other folders under {config.WORKSPACE} instead")
    return candidate


def _read_result(args: dict) -> str:
    rid = str(args.get("id", ""))
    path = config.ROOT / "tmp" / "results" / f"{rid}.txt"
    if not re.fullmatch(r"[A-Za-z0-9_-]+", rid) or not path.is_file():
        return f"ERROR: no saved result with id {rid!r}"
    offset = max(0, int(args.get("offset") or 0))
    limit = max(1, int(args.get("limit") or 6000))
    with path.open(encoding="utf-8", newline="") as f:
        return f.read()[offset:offset + limit] or "(nothing at that offset)"


def _list_files(args: dict) -> str:
    folder = _safe_path(args.get("folder", "."), listing=True)
    if not folder.exists():
        return f"ERROR: folder not found: {folder}"
    if not folder.is_dir():
        return f"ERROR: not a folder: {folder}"

    entries = sorted((p for p in folder.iterdir()
                      if not _private(p.resolve()) or any(d.is_relative_to(p.resolve()) for d in config.SHARED_DIRS)),
                     key=lambda p: (p.is_file(), p.name.lower()))
    if not entries:
        return "(empty folder)"

    lines = []
    for p in entries[:200]:
        if p.is_dir():
            lines.append(f"{p.name}/")
        else:
            lines.append(f"{p.name}  ({p.stat().st_size:,} bytes)")
    return "\n".join(lines)


def _read_file(args: dict) -> str:
    path = _safe_path(args["path"])
    if not path.exists():
        return f"ERROR: file not found: {path}"
    if path.is_dir():
        return f"ERROR: that is a folder, not a file: {path}"
    text = path.read_text(encoding="utf-8", errors="replace")
    if len(text) > 20000:
        text = text[:20000] + "\n...[cut off, file is longer]"
    return text or "(empty file)"


def _current_time(_args: dict) -> str:
    return datetime.now().strftime("%A, %d %B %Y, %H:%M")


def _update_plan(args: dict) -> str:
    items = args.get("items")
    if not isinstance(items, list) or not all(isinstance(i, dict) and i.get("text") for i in items):
        return 'ERROR[BAD_ARGS]: "items" must be a list of {"text": ..., "done": true or false}.'
    return f"plan saved: {sum(bool(i.get('done')) for i in items)}/{len(items)} done"


# runs before the model's code: no sockets, and prints in any language survive
_COMPUTE_PREAMBLE = r"""import os, sys
sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")
def _jarvis_sandbox():
    real = os.path.realpath
    work = real(os.getcwd())
    readable = (work, real(sys.prefix), real(sys.base_prefix), real(os.path.dirname(sys.executable)))
    def inside(p, roots):
        try:
            p = real(os.fsdecode(p))
        except Exception:
            return False
        return any(p == r or p.startswith(r + os.sep) for r in roots)
    blocked = ("subprocess.", "os.system", "os.exec", "os.spawn", "os.posix_spawn", "os.startfile", "os.kill",
               "socket.", "ctypes.", "winreg.", "_winapi.", "urllib.", "http.", "ftplib.", "smtplib.", "webbrowser.")
    changes = ("os.remove", "os.unlink", "os.rmdir", "os.rename", "os.replace", "os.mkdir", "os.chmod",
               "os.truncate", "shutil.rmtree", "shutil.copyfile", "shutil.copytree", "shutil.move")
    def hook(event, args):
        if event.startswith(blocked):
            raise PermissionError("not allowed in compute: " + event)
        if event == "open" and args and not isinstance(args[0], int):
            mode, flags = (args[1] if len(args) > 1 else "r"), (args[2] if len(args) > 2 else 0)
            writing = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (
                isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT))
            if not inside(args[0], (work,) if writing else readable):
                raise PermissionError("compute may only use files in its work folder")
        elif event in changes:
            for a in args[:2]:
                if isinstance(a, (str, bytes, os.PathLike)) and not inside(a, (work,)):
                    raise PermissionError("compute may only change files in its work folder")
    sys.addaudithook(hook)
_jarvis_sandbox()
del _jarvis_sandbox
"""


_REAL_POPEN = subprocess.Popen


def _compute(args: dict) -> str:
    folder = config.ROOT / "tmp" / "compute"
    folder.mkdir(parents=True, exist_ok=True)
    fd, path = tempfile.mkstemp(suffix=".py", dir=folder)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(_COMPUTE_PREAMBLE + str(args.get("code", "")))
    nowhere = "http://127.0.0.1:9"
    try:
        # _REAL_POPEN: tests replace subprocess.Popen to catch app launches
        proc = _REAL_POPEN(
            [sys.executable, "-I", path], cwd=folder, shell=False, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            # no API keys or other secrets from Jarvis's environment
            env={"SYSTEMROOT": os.environ.get("SYSTEMROOT", r"C:\Windows"), "TEMP": str(folder), "TMP": str(folder),
                 "PYTHONIOENCODING": "utf-8", "HTTP_PROXY": nowhere, "HTTPS_PROXY": nowhere})
        try:
            out, err = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            return "ERROR: timed out after 10 s"
    finally:
        os.unlink(path)
    return out[:6000] + err[-1500:] or "(no output - print the result)"


def _run_plan_tool(args: dict) -> str:
    """Validate the shape before reflex sees it — a KeyError ('window') tells
    the model nothing, and a step written as {tool, args} is a common slip."""
    window = args.get("window")
    steps = args.get("steps")
    if not window or not isinstance(window, str):
        return ("ERROR[BAD_ARGS]: run_plan needs \"window\" (e.g. \"YouTube - Google Chrome\") "
                "and \"steps\" like [{\"do\":\"press\",\"keys\":\"pagedown\"}, ...].")
    if not isinstance(steps, list) or not steps:
        return "ERROR[BAD_ARGS]: run_plan needs a non-empty \"steps\" list."
    for i, s in enumerate(steps):
        if not isinstance(s, dict) or "do" not in s:
            return (f"ERROR[BAD_ARGS]: step {i + 1} must be an object with \"do\" "
                    "(e.g. {\"do\":\"press\",\"keys\":\"pagedown\"}), not \"tool\"/\"args\".")
    return reflex.run_plan(window, steps)


def _web_guard(action: str, label: str, title: str):
    """Checked before every web step: CAPTCHA pages, chats the user did not name."""
    return guard.check_human_page(title, label) or (guard.check_recipient(label, title) if action == "click" else None)


def _whatsapp_tool(a: dict) -> str:
    """Calling the owner = Jarvis talks with them on the call (when the audio cable is set up)."""
    from . import wa_call, whatsapp
    if str(a.get("action", "")).lower() == "call" and whatsapp.is_owner(whatsapp.resolve(str(a.get("to", "")))) \
            and not a.get("video") and wa_call.cable_ready():
        if not wa_call.start_talk_with_owner():
            return "already on a call with the owner"
        return "calling the owner now; Jarvis will talk with them on the call (this request is done)"
    return whatsapp.run(a)


def _chosen_browser(args: dict):
    """Chrome only when asked for (browser="chrome"); Ego otherwise. Background tasks keep their own browser."""
    if str(args.get("browser", "")).lower() == "chrome" and not in_background():
        from . import brain
        if "chrome" in (getattr(brain._REQUEST, "text", "") or "").lower():  # Chrome only when the user said Chrome
            return web.use_mode("user")
    return contextlib.nullcontext()


def _browser_plan_tool(args: dict) -> str:
    """Web steps through agent-browser (sees the page, waits properly); the old
    keyboard way only when agent-browser is not installed or cannot start."""
    steps = args.get("steps") or []
    if not isinstance(steps, list) or not steps:
        return "ERROR[BAD_ARGS]: run_browser_plan needs a non-empty \"steps\" list."
    for s in steps:  # files go only where the owner allowed: the profile's Documents or named in the request
        if isinstance(s, dict) and str(s.get("do", "")).lower() == "upload":
            from . import brain, profile
            why = profile.upload_allowed(str(s.get("path") or s.get("file") or ""), getattr(brain._REQUEST, "text", ""))
            if why:
                return f"BLOCKED: {why}."
    if web.available():
        with _chosen_browser(args):
            out = web.run(steps, guard_fn=_web_guard)
        if in_background() or "FAILED: browser-" not in out.split("\n", 1)[0]:
            return out
    if in_background():  # the old keyboard way types into the user's own Chrome
        return "ERROR[BACKGROUND]: the background browser is not available (agent-browser is missing or turned off)"
    old = [dict(s, do="goto") if str(s.get("do", "")).lower() == "open" else s for s in steps]
    return browser.run_plan(old)


def _browser_read_tool(args: dict) -> str:
    if web.available():
        try:
            return web.page_state(120)
        except Exception as exc:
            return f"ERROR: could not read the page ({str(exc)[:120]})"
    if in_background():
        return "ERROR[BACKGROUND]: the background browser is not available (agent-browser is missing or turned off)"
    return browser.read(args.get("tab"))


def _read_aloud_tool(args: dict) -> str:
    """The page's real text, to be spoken word for word (brain sends it to the speaker)."""
    if not web.available():
        return "ERROR[NO_WEB]: reading pages aloud needs agent-browser"
    try:
        text = web.read(str(args.get("section", "") or ""))
    except Exception as exc:
        return f"ERROR: could not read the page ({str(exc)[:160]})"
    n = int(args.get("paragraphs", 0) or 0)
    def prose(p: str) -> bool:
        # real sentences, not an info box line ("Paradigm: Multi-paradigm: ...")
        letters = sum(c.isalpha() or c == " " for c in p) / max(1, len(p))
        return len(p) > 100 and ". " in p + " " and letters > 0.8 and not p.startswith(("#", "|", "!["))
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if prose(p.strip())]
    if n > 0:
        text = "\n\n".join(paras[:n])
    elif not args.get("whole") and len(text) > 2500:
        text = "\n\n".join(paras)[:2500].rsplit(". ", 1)[0] + "."  # a sensible length; "whole" reads everything
    if not text.strip():
        return "ERROR[EMPTY]: that part of the page has no text (try another section name, or none for the whole page)"
    return "READ_ALOUD:" + text


def _write_document_tool(args: dict) -> str:
    kind = str(args.get("format") or args.get("app") or "word").strip().lower()
    title = str(args.get("title", "") or "")
    text = str(args.get("text", "") or "")
    items = list(web.COLLECTED) if not text else [{"label": "", "text": text}]
    if not items:
        return "ERROR[NOTHING]: nothing collected yet - use run_browser_plan 'collect' on each page first, or pass text"
    try:
        from . import mode as _jmode
        if kind == "pdf" or (kind in ("word", "docx") and _jmode.is_work()):
            # formatted from markdown (headings, lists, tables) - PDFs always, Word documents in work mode
            from . import docbuilder
            doc_id = docbuilder.start("pdf" if kind == "pdf" else "docx", title or "Document")
            docbuilder.add(doc_id, text or documents.compose(items))
            out = docbuilder.finish(doc_id, show=not in_background())
        elif kind in ("pptx", "xlsx", "csv"):  # the title is the slide or file name, not a line of the content
            content = text or documents.compose(items)
            out = (documents.write_pptx(content, title) if kind == "pptx" else
                   documents.write_xlsx(content, title) if kind == "xlsx" else
                   documents.write_plain(content, title, "csv"))
        else:
            body = documents.compose(items, title) if not text else ((title + "\n\n") if title else "") + text
            if kind in ("word", "docx"):
                out = documents.write_word(body, title, background=in_background())
            elif kind == "notepad":
                out = documents.write_notepad(body, title, background=in_background())
            else:
                out = documents.write_plain(body, title, kind)
    except Exception as exc:
        return f"ERROR[WRITE_FAILED]: {str(exc)[:200]}"
    if str(out).startswith("ERROR"):
        return out  # nothing was written: keep what was collected
    if not text:
        web.COLLECTED.clear()
    return f"{out} ({len(items)} item(s))"


def _focus_window_tool(args: dict) -> str:
    """Distinguish 'not found' from 'found but Windows refused to raise it'."""
    name = args.get("window", "")
    if desktop._find_window(name) is None:
        if name.strip().lower() in ("chrome", "google chrome"):
            out = desktop.open_app("chrome.exe")  # the user's own browser
            return out if out.startswith(("ERROR", "FAILED")) or "NOT confirmed" in out else "Chrome was closed; opened it. Done."
        return f"ERROR[NOT_FOUND]: no window matching {name!r}. Try list_windows."
    if desktop.focus_window(name):
        return "Done."
    return ("ERROR[FOREGROUND_REFUSED]: found that window but Windows would not bring it "
            "to the front. Do NOT retry with other names — tell the user to click it once.")


def _my_tool(a):
    from . import forge

    return forge.use(str(a.get("name", "")), a.get("args"))


TOOLS = [
    Tool(name="my_tool", description="Run a tool you made and the user approved. No name: lists them.",
         schema={"type": "object", "properties": {"name": {"type": "string"}, "args": {"type": "object"}},
                 "required": []}, tier="read", run=_my_tool),
    Tool(
        name="list_files",
        description="List the files and folders inside a folder. Paths are relative to the workspace root.",
        schema={
            "type": "object",
            "properties": {
                "folder": {
                    "type": "string",
                    "description": "Folder to list, for example '.' or 'notes'",
                }
            },
            "required": [],
        },
        tier="read",
        run=_list_files,
    ),
    Tool(
        name="read_file",
        description="Read the text contents of one file inside the workspace.",
        schema={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path to the file, relative to the workspace root",
                }
            },
            "required": ["path"],
        },
        tier="read",
        run=_read_file,
    ),
    Tool(
        name="read_result",
        description="Read the omitted part of a long tool result that was saved, by its id.",
        schema={
            "type": "object",
            "properties": {"id": {"type": "string"}, "offset": {"type": "integer"}, "limit": {"type": "integer"}},
            "required": ["id"],
        },
        tier="read",
        run=_read_result,
    ),
    Tool(
        name="current_time",
        description="Get the current date and time on this computer.",
        schema={"type": "object", "properties": {}, "required": []},
        tier="read",
        run=_current_time,
    ),
    # ---- the desktop: eyes ----
    Tool(
        name="list_windows",
        description="List every open window on the desktop (process id, title, class). Start here when the user mentions something on screen.",
        schema={"type": "object", "properties": {}, "required": []},
        tier="read",
        run=lambda _a: desktop.list_windows(),
    ),
    Tool(
        name="cua_run_code",
        description=(
            "Operate desktop apps with a short TypeScript program (top-level await; report with inspect(...)). "
            "Global cua: await cua.listApps(); const app = cua.getApp('<part of window title>'); then await "
            "app.launch() / app.activate() / app.getAccessibilityTree() (controls with ids e1, e2...) / "
            "app.getScreenshot() (you see it after the result) / app.invoke(id or name) / app.setValue(id, text) / "
            "app.click(id, or [x, y] 0-999 on the latest screenshot) / app.typeText(text) / "
            "app.pressKey('s', ['ctrl']) / app.scroll('down', 3) / app.drag([[x, y], ...] 0-1000 across the window) / "
            "app.close(). Programs can only act through cua (no shell, files or network). A call that needs the "
            "user's approval throws NEEDS_APPROVAL: do that one step with run_plan. run_plan is the step-list backup."),
        schema={"type": "object", "properties": {"code": {"type": "string", "description": "the TypeScript program"}},
                "required": ["code"]},
        tier="act",
        run=lambda a: __import__("jarvis.cua", fromlist=["run_code"]).run_code(a.get("code", "")),
    ),
    Tool(
        name="read_window",
        description="Read the UI map of one window: every named control and its element id (e1, e2, ...). Pass a window title or process id from list_windows. Call it before acting, and again after acting to see what changed.",
        schema={
            "type": "object",
            "properties": {
                "window": {
                    "type": "string",
                    "description": "Part of the window title, or its process id, e.g. 'Calculator' or '13784'",
                }
            },
            "required": ["window"],
        },
        tier="read",
        run=lambda a: desktop.read_window(a["window"]),
    ),
    # ---- the desktop: hands ----
    Tool(
        name="open_app",
        description="Launch a program by its name, e.g. 'calc.exe', 'notepad.exe', 'explorer.exe', 'msedge'. For a terminal use \"wt\"; never open the Run box (win+r).",
        schema={
            "type": "object",
            "properties": {"app": {"type": "string", "description": "Program name or path"}},
            "required": ["app"],
        },
        tier="act",
        run=lambda a: desktop.open_app(a["app"]),
    ),
    Tool(
        name="run_plan",
        description=(
            "Run a whole chain of desktop moves in ONE call, without coming back to you between steps. "
            "Use this for any task with more than one step: write the full list once and the reflex layer executes it locally and verifies each step. "
            "Steps run in order and stop at the first failure. "
            "Each step has a 'do': "
            "'open' (launch an app by 'app', e.g. 'calc.exe', and wait for its window; the plan may start with this even if the window is not open yet), "
            "'close' (close the window), "
            "'invoke' (press a control by its visible name, e.g. 'Seven'), "
            "'click_row' (press the button on the list ROW whose title matches: 'row' text, optional 'kind'), "
            "'set_text' (fill a field by name), "
            "'press' (key combo like 'ctrl+s'), "
            "'type' (type text into the focused field), "
            "'click_screen' (click a visual target by description via vision, e.g. 'the X next to the Cc chip' — use it for chips/small icons you cannot name as a control), "
            "'drag' (hold the mouse button along 'points', [x, y] from 0 to 1000 across the window: drawing, sliders, selecting, moving), "
            "'wait' (seconds), "
            "'expect' (check the window shows some text; stops the plan if not)."
        ),
        schema={
            "type": "object",
            "properties": {
                "window": {"type": "string", "description": "Window title or pid, e.g. 'Calculator'"},
                "steps": {
                    "type": "array",
                    "description": "Ordered list of steps",
                    "items": {
                        "type": "object",
                        "properties": {
                            "do": {
                                "type": "string",
                                "enum": ["open", "close", "invoke", "click_row", "set_text", "press", "type", "click_screen", "drag", "wait", "expect"],
                            },
                            "target": {"type": "string", "description": "For click_screen: 'box N' or a control's name in quotes (or give x, y)"},
                            "x": {"type": "integer", "description": "For click_screen: 0-999 across the latest screenshot"},
                            "y": {"type": "integer", "description": "For click_screen: 0-999 down the latest screenshot"},
                            "points": {"type": "array", "items": {"type": "array", "items": {"type": "number"}},
                                       "description": "For drag: the mouse path with the left button held, as [x, y] pairs from 0 to 1000 across the window (0,0 top-left). E.g. a rectangle: [[300,300],[700,300],[700,700],[300,700],[300,300]]"},
                            "window": {"type": "string", "description": "Optional window for click_screen (defaults to the plan window)"},
                            "app": {"type": "string", "description": "Program to launch, for 'open', e.g. 'calc.exe'"},
                            "name": {"type": "string", "description": "Control name, for invoke and set_text"},
                            "id": {"type": "string", "description": "Or an element id from the latest read (e12), for invoke and set_text"},
                            "row": {"type": "string", "description": "Row title for click_row, e.g. 'About You'"},
                            "kind": {"type": "string", "description": "Optional row kind for click_row, e.g. 'song'"},
                            "text": {"type": "string", "description": "Text for set_text, type, or expect"},
                            "value": {"type": "string", "description": "Same as text, for set_text and type"},
                            "keys": {"type": "string", "description": "Key combo for press, e.g. 'ctrl+s'"},
                            "seconds": {"type": "number", "description": "Seconds for wait"},
                        },
                        "required": ["do"],
                    },
                },
            },
            "required": ["window", "steps"],
        },
        tier="act",
        run=_run_plan_tool,
    ),
    Tool(
        name="browser_read",
        description=(
            "Read the page open in Chrome: title, address, and every element with a ref (@e12) plus its visible text. "
            "Only needed when [page now] is missing or old - web steps already return it."
        ),
        schema={"type": "object", "properties": {"tab": {"type": "string", "description": "Optional, unused"}}, "required": []},
        tier="read",
        run=_browser_read_tool,
    ),
    Tool(
        name="run_browser_plan",
        description=(
            "Web steps in ONE call, in Ego (the agent browser with the user's logins; your own tabs) unless browser=\"chrome\". Returns [page now]: title, address, refs (@e12), text. target = a ref or the exact visible text. "
            "Steps ('do'): open (url; search = https://www.google.com/search?q=words), click, fill (replaces), type, press (keys), select (value), choose (target + value: any dropdown or picker, checked after), upload (target + path), user_tab (target: part of a tab title the user already has open in Ego - only when they ask for it), check, scroll (direction, amount px), back, wait (text), read (returns text), "
            "collect (saves page text word for word, with a label, for write_document), copy (to clipboard; paste with run_plan press ctrl+v), tabs, switch_tab / close_tab (target: part of tab title), close_tabs (all but current or target), expect (text). "
            "filter = heading/word where the wanted part starts; max_chars = how much. url (read/collect) reads that address unopened; urls (collect) fetches many at once, labels one each. "
            "Stops at the first failure. To finish in this one call, end with an 'expect' step whose text only the finished result shows and set done_answer."
        ),
        schema={
            "type": "object",
            "properties": {
                "steps": {
                    "type": "array",
                    "description": "Ordered list of steps",
                    "items": {
                        "type": "object",
                        "properties": {
                            "do": {"type": "string", "enum": ["open", "goto", "click", "fill", "type", "press", "select", "check", "uncheck",
                                                              "scroll", "back", "wait", "read", "collect", "copy", "expect",
                                                              "tabs", "switch_tab", "close_tab", "close_tabs", "choose", "upload", "user_tab"]},
                            "path": {"type": "string", "description": "for upload: the file (from the profile's Documents, or named by the user)"},
                            "url": {"type": "string", "description": "for open; also read/collect: read that page by address without opening it"},
                            "urls": {"type": "array", "items": {"type": "string"}, "description": "for collect: several page addresses fetched AT ONCE without opening them (much faster than visiting each)"},
                            "labels": {"type": "array", "items": {"type": "string"}, "description": "for collect with urls: one label per address"},
                            "target": {"type": "string", "description": "@e12 ref or exact visible text"},
                            "text": {"type": "string"},
                            "keys": {"type": "string"},
                            "value": {"type": "string"},
                            "key": {"type": "string", "description": "Same as keys, for press"},
                            "seconds": {"type": "number", "description": "for wait / expect"},
                            "direction": {"type": "string", "enum": ["up", "down"]},
                            "amount": {"type": "number"},
                            "filter": {"type": "string", "description": "for read/copy: a heading or word where the wanted part starts"},
                            "max_chars": {"type": "number", "description": "for copy/collect: how much text"},
                            "label": {"type": "string", "description": "for collect: a heading for this item, e.g. 'AI Intern - Acme Corp'"},
                        },
                        "required": ["do"],
                    },
                },
                "browser": {"type": "string", "enum": ["ego", "chrome"],
                            "description": "ego (default). chrome only when the user asks for Chrome."},
            },
            "required": ["steps"],
        },
        tier="act",
        run=_browser_plan_tool,
    ),
    Tool(
        name="write_document",
        description=(
            "Put text into a NEW document directly (exact text, no typing, no paste, nothing needs "
            "to be in front). format: word/docx, notepad (a text file opened in Notepad), pptx ('# ' lines start slides, "
            "'- ' lines are bullets), xlsx (comma/tab separated or markdown table rows), md, txt, csv. By default it writes everything gathered with run_browser_plan 'collect' (each item with its "
            "label and source), then clears it. Or pass text yourself. title: optional heading/file name."
        ),
        schema={"type": "object", "properties": {
            "format": {"type": "string", "enum": ["word", "notepad", "docx", "pdf", "pptx", "xlsx", "md", "txt", "csv"]},
            "app": {"type": "string", "enum": ["word", "notepad"], "description": "older name for format"},
            "title": {"type": "string"},
            "text": {"type": "string", "description": "only when not using collected items"}}, "required": []},
        tier="act",
        run=_write_document_tool,
    ),
    Tool(
        name="read_aloud",
        description=(
            "Read the page in Chrome OUT LOUD to the user, word for word (its real text, not a summary). Use for "
            "'read this', 'read the AI overview', 'read the first result'. section = a heading or words naming the part "
            "to read (empty = the whole page). The user can say stop at any time."
        ),
        schema={"type": "object", "properties": {
            "section": {"type": "string"},
            "paragraphs": {"type": "number", "description": "read only this many paragraphs (e.g. 1 for 'the first paragraph')"},
            "whole": {"type": "boolean", "description": "true only when the user asks for the whole page/article"}}, "required": []},
        tier="read",
        run=_read_aloud_tool,
    ),
    Tool(
        name="see_screen",
        description=(
            "Take a screenshot and see it yourself (it is attached right after the result). Use it whenever seeing "
            "helps: the user asks what is on screen, or a popup, image or layout is not in read_window. Optional "
            "window: part of a window title to see only that window. marks=true draws numbered boxes over the "
            "window's controls - then click_screen 'box N' hits that control."
        ),
        schema={
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "Optional: what you want to check (you see the image yourself)"},
                "window": {"type": "string", "description": "Optional: part of a window title to look at only that window"},
                "marks": {"type": "boolean", "description": "Draw numbered boxes over the window's UIA controls and list them"},
            },
            "required": [],
        },
        tier="read",
        run=lambda a: vision.screenshot_for_brain(a.get("window"), marks=bool(a.get("marks"))),
    ),
    Tool(
        name="click_screen",
        description=(
            "Click a spot you see on the latest screenshot (see_screen): x and y from 0 to 999 across and down that "
            "image, or target 'box N' from a marked screenshot, or target 'the \"Name\"' of a control. "
            "For things you cannot click by name (small icons, chips, canvas)."
        ),
        schema={
            "type": "object",
            "properties": {
                "x": {"type": "integer", "description": "0-999 across the latest screenshot"},
                "y": {"type": "integer", "description": "0-999 down the latest screenshot"},
                "target": {"type": "string", "description": "'box N', or a control's name in quotes (instead of x, y)"},
                "window": {"type": "string", "description": "Optional: the window it is in"},
            },
            "required": [],
        },
        tier="act",
        run=lambda a: (vision.click_point(a["x"], a["y"]) if a.get("x") is not None and a.get("y") is not None
                       else vision.click(str(a.get("target", "")), a.get("window"))),
    ),
    Tool(
        name="remember",
        description="Save a fact about the user worth keeping for later, e.g. 'Sam prefers tea over coffee'. Use when the user tells you something about themselves, their preferences, or their projects.",
        schema={
            "type": "object",
            "properties": {"text": {"type": "string", "description": "The fact to remember, one clear sentence"}},
            "required": ["text"],
        },
        tier="act",
        run=lambda a: (memory.remember_fact(a["text"]), "remembered")[1],
    ),
    Tool(
        name="recall",
        description="Search Jarvis's memory (past conversations, saved facts, ingested documents) by meaning. Use when the user asks about something from before.",
        schema={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What to look for"},
                "k": {"type": "integer", "description": "How many results (default 5)"},
            },
            "required": ["query"],
        },
        tier="read",
        run=lambda a: memory.recall_text(a["query"], k=int(a.get("k", 5)), min_score=0.0) or "nothing relevant in memory",
    ),
    Tool(
        name="ingest_file",
        description="Read a text file into memory (chunked and embedded) so it can be recalled later. Path is relative to the workspace folder.",
        schema={
            "type": "object",
            "properties": {"path": {"type": "string", "description": "File path, e.g. 'notes.txt'"}},
            "required": ["path"],
        },
        tier="read",
        run=lambda a: memory.ingest(str(_safe_path(a["path"]))),
    ),
    Tool(
        name="focus_window",
        description="Bring an EXISTING window to the front by title substring (your own Chrome, Explorer, any app). Use this instead of alt+tab.",
        schema={"type": "object", "properties": {"window": {"type": "string", "description": "Part of the window title, e.g. 'Chrome' or 'Notepad'"}}, "required": ["window"]},
        tier="act",
        run=_focus_window_tool,
    ),
    Tool(
        name="window_action",
        description="Move / maximize / minimize / snap / center a window. action: center | other_screen | maximize | minimize | snap_left | snap_right | show_desktop. center puts the window in the middle of the screen in one step (never experiment with snap/maximize to find the middle). window is optional (omit for the focused window).",
        schema={"type": "object", "properties": {"action": {"type": "string", "enum": ["center", "other_screen", "maximize", "minimize", "snap_left", "snap_right", "show_desktop"]}, "window": {"type": "string", "description": "Optional window title substring"}}, "required": ["action"]},
        tier="act",
        run=lambda a: desktop.window_action(a["action"], a.get("window")),
    ),
    Tool(
        name="spotify_play",
        description="Search Spotify and play the top result in ONE call. Use this whenever the user asks to play a song in Spotify (never youtube_play for Spotify).",
        schema={"type": "object", "properties": {"query": {"type": "string", "description": "Song / artist to play, e.g. 'About You The 1975'"}}, "required": ["query"]},
        tier="act",
        run=lambda a: desktop.spotify_play(a["query"]),
    ),
    Tool(
        name="youtube_play",
        description=(
            "Search YouTube and start playing the first result — all in ONE call. "
            "Use this for any 'play <song/video>' or 'search YouTube for ...' request. "
            "Do NOT goto youtube, read, click and wait by hand: this tool does the whole chain locally."
        ),
        schema={
            "type": "object",
            "properties": {"query": {"type": "string", "description": "What to search, e.g. 'Payphone Maroon 5'"}},
            "required": ["query"],
        },
        tier="act",
        run=lambda a: browser.youtube_play(a["query"]),
    ),
    Tool(
        name="click_row",
        description=(
            "Press the button on the list ROW whose title matches, in ANY app "
            "(Explorer file, Settings result, Spotify track). "
            "Use this whenever the thing you want is one item in a list, "
            "especially when several rows have the same button name."
        ),
        schema={
            "type": "object",
            "properties": {
                "window": {"type": "string", "description": "Window title or pid, e.g. 'File Explorer'"},
                "row": {"type": "string", "description": "Text identifying the row, e.g. 'Sam Raza' or 'About You'"},
                "kind": {"type": "string", "description": "Optional row type to prefer, e.g. 'song'"},
            },
            "required": ["window", "row"],
        },
        tier="act",
        run=lambda a: desktop.click_row(a["window"], a["row"], a.get("kind", "")),
    ),
    Tool(
        name="whatsapp",
        description=(
            "WhatsApp through the desktop app: send a message or a file, or start a voice/video call. "
            "to='me' is the owner's own number (allowed any time: 'send it to me', 'call me'). Anyone else "
            "only when the user asked for that person in their own words; the user is asked first. "
            "The only way to use WhatsApp - other desktop tools cannot press Send or Call there."
        ),
        schema={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["message", "file", "call"]},
                "to": {"type": "string", "description": "'me' for the owner, else the contact name exactly as the user said it"},
                "text": {"type": "string", "description": "message text (for a file: optional caption)"},
                "path": {"type": "string", "description": "file to send (action=file)"},
                "video": {"type": "boolean", "description": "video call instead of voice (action=call)"},
            },
            "required": ["action", "to"],
        },
        tier="act",
        run=lambda a: _whatsapp_tool(a),
    ),
    Tool(
        name="media_key",
        description=(
            "Global media key: play_pause, next, prev. Works on whatever is "
            "playing (Spotify, YouTube, any player) without opening anything. "
            "Use this for pause / resume / next song / previous song."
        ),
        schema={
            "type": "object",
            "properties": {"action": {"type": "string", "enum": ["play_pause", "next", "prev"]}},
            "required": ["action"],
        },
        tier="act",
        run=lambda a: desktop.media_key(a.get("action", "play_pause")),
    ),
    # ---- thinking aids ----
    Tool(
        name="update_plan",
        description=(
            "For any task with 3+ steps or anything unfamiliar: write your checklist first, then call again to tick "
            "items off (send the whole list each time). One concrete item per page, file, message or check."
        ),
        schema={
            "type": "object",
            "properties": {
                "goal": {"type": "string"},
                "items": {
                    "type": "array",
                    "items": {"type": "object", "properties": {"text": {"type": "string"}, "done": {"type": "boolean"}}},
                },
            },
            "required": ["goal", "items"],
        },
        tier="read",
        run=_update_plan,
    ),
    Tool(
        name="compute",
        description=(
            "Run Python for any maths, counting, sorting or data work (CSV/JSON totals, comparisons, dates). "
            "Print the result. No network, no other programs; it can only read and write files in its own work folder, "
            "so put the data in the code itself."
        ),
        schema={"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]},
        tier="read",
        run=_compute,
    ),
    Tool(
        name="run_command",
        description=(
            "Run a PowerShell (default) or cmd command on this PC and get its output: any file work, searching, data "
            "processing, system info, starting programs, automating Windows apps (COM), downloading with "
            "Invoke-WebRequest, Python scripts. Prefer it whenever no other tool fits. Destructive or outgoing "
            "commands are checked first."
        ),
        schema={"type": "object", "properties": {
            "command": {"type": "string"},
            "shell": {"type": "string", "enum": ["powershell", "cmd"], "description": "default powershell"},
            "timeout": {"type": "integer", "description": "seconds, default 60, max 600"},
            "cwd": {"type": "string", "description": "folder to run in, default the workspace"}},
            "required": ["command"]},
        tier="act",
        run=shell.run,
    ),
    # ---- background tasks ----
    Tool(
        name="start_background_task",
        description=(
            "Start a task that runs out of sight while the user keeps working: research, reading many pages, writing "
            "documents or files. Use when the user asks for it to happen in the background / while they are away, or "
            "when it will clearly take minutes. Put the user's whole request, with every detail, in goal."
        ),
        schema={"type": "object", "properties": {"goal": {"type": "string"}}, "required": ["goal"]},
        tier="act",
        run=lambda a: (f"started background task {tasks.start(a['goal'], speak=getattr(CALLER, 'notify', None))}: "
                       "I'll tell you when it's done."),
    ),
    Tool(
        name="background_status",
        description="List background tasks (or one, by id) with status, progress, last step and answer.",
        schema={"type": "object", "properties": {"id": {"type": "string"}}, "required": []},
        tier="read",
        run=lambda a: tasks.status(a.get("id")),
    ),
    Tool(
        name="cancel_background_task",
        description="Stop a running background task, by its id.",
        schema={"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
        tier="act",
        run=lambda a: tasks.cancel(a["id"]),
    ),
]


_SCHEMAS_CACHE = None


# Connected services: their long tool lists (20,000 tokens, 0.2 s on every step) are sent only when they come up.
# Jarvis's own tools are always sent: hiding those made it improvise with PowerShell (28 Dec).
GROUPS = {
    "gmail": ("the user's Gmail", r"g?mails?|e-?mails?|inbox|drafts?|unread|newsletter"),
    "gcalendar": ("their Google Calendar", r"calendars?|events?|meetings?|schedules?d?|appointments?|agenda|free (?:time|slot)|invite"),
    "gdrive": ("their Google Drive", r"(?:google )?drive|google (?:docs?|sheets?|slides?)|shared (?:files?|folders?)"),
    "m365": ("their Microsoft 365 mail and calendar", r"outlook|office 365|microsoft 365|onedrive|e-?mails?|inbox|calendar|meetings?"),
    "telegram": ("their Telegram", r"telegram"),
    "excel": ("making and editing Excel files", r"excel|spread ?sheets?|xlsx?|csv|pivot|workbooks?|sheets?|tables?|charts?"),
    "paper": ("finding research papers", r"papers?|arxiv|journals?|citations?|literature|scholarly|academic|studies|study"),
}
_OPENED: dict = {}  # service -> when it last came up (a conversation goes on about the same thing)


def _group(name: str) -> str:
    server = name.partition("__")[0] if "__" in name else ""
    return server if server in GROUPS else ""


def came_up(text: str) -> None:
    """The user's words name a service: its tools are sent from now on, for a while."""
    for server, (_, words) in GROUPS.items():
        if re.search(rf"\b(?:{words})\b", text or "", re.I):
            _OPENED[server] = time.time()


def by_service(text: str) -> bool:
    """Is this answered by a connected service (Gmail...), with nothing to look at on the screen or in the browser?"""
    return any(re.search(rf"\b(?:{words})\b", text or "", re.I) and any(_group(t.name) == server for t in TOOLS)
               for server, (_, words) in GROUPS.items() if server in ("gmail", "gcalendar", "gdrive", "m365", "telegram")) \
        and not re.search(r"\b(?:click|press|tab|page|window|screen|browser|chrome|ego|website|this|open)\b", text, re.I)


def _open_service(a: dict) -> str:
    server = str(a.get("service", "")).lower()
    if not any(_group(t.name) == server for t in TOOLS):
        return f"ERROR: {server} is not connected."
    _OPENED[server] = time.time()
    return f"its tools ({', '.join(t.name for t in TOOLS if _group(t.name) == server)}) are in your list from the next step on"


def schemas():
    """Tool schemas for the model: Jarvis's own, and those of the connected services that came up."""
    from . import mode as _jmode

    chosen = TOOLS
    if not _jmode.is_work():
        chosen = [t for t in chosen if t.name not in WORK_ONLY]
    only = getattr(CALLER, "only", None)
    if only is not None:
        chosen = [t for t in TOOLS if t.name in only]
    else:
        chosen = [t for t in chosen if not _group(t.name) or time.time() - _OPENED.get(_group(t.name), 0) < 900]
    return [
        {"type": "function", "function": {"name": t.name, "description": t.description,
                                          "parameters": _with_done(t.schema) if t.tier == "act" else t.schema}}
        for t in chosen
    ]


# The model writes its spoken answer INSIDE the call that finishes the job, so
# no extra model lap is spent narrating once the calls succeed.
DONE_FIELD = "done_answer"
_DONE_SCHEMA = {"type": "string", "description": (
    "Set ONLY if, once this reply's calls succeed, NOTHING the user asked for is left. Not after just searching, "
    "opening a page or app, or reading, when the user asked for more (\"search X and apply\" is not done after "
    "the search). Then: the short spoken answer, e.g. 'Sent it to Usman.' Otherwise leave it out.")}


def _with_done(schema: dict) -> dict:
    s = dict(schema)
    s["properties"] = dict(s.get("properties") or {}, **{DONE_FIELD: _DONE_SCHEMA})
    return s

_TIER_MAP = {t.name: t.tier for t in TOOLS}


def tier_of(name: str) -> str:
    return _TIER_MAP.get(name, "unknown")


# ---------------------------------------------------------------- work mode tools
# Offered to the model only in work mode (fast mode's prompt stays small).
def _log_error(where: str) -> None:
    """Full traceback of a tool failure, for finding bugs (the model only sees one line)."""
    import traceback
    try:
        with open(config.ROOT / "tmp" / "tool_errors.log", "a", encoding="utf-8") as f:
            f.write(f"--- {datetime.now():%Y-%m-%d %H:%M:%S} {where}\n{traceback.format_exc()}\n")
    except OSError:
        pass


def _doc(fn):
    def run(args):
        try:
            return fn(args)
        except Exception as exc:  # a bad part must come back as an error the model can fix
            _log_error(getattr(fn, "__name__", "work tool"))
            return f"ERROR: {str(exc)[:300]}"
    return run


def _doc_start(a):
    from . import docbuilder
    doc_id = docbuilder.start(str(a.get("kind", "")), str(a.get("title", "")), a.get("outline") or [],
                              str(a.get("template", "") or ""))
    return f"document {doc_id} started - add each section/slide/sheet with doc_add, then doc_finish"


def _doc_add(a):
    from . import docbuilder
    return docbuilder.add(str(a.get("doc_id", "")), a.get("content"))


def _doc_finish(a):
    from . import docbuilder
    # a background job opens its files once, at its end: an open file would lock the next save
    return docbuilder.finish(str(a.get("doc_id", "")), overwrite=bool(a.get("overwrite")), pdf=bool(a.get("pdf")),
                             show=not in_background())


def _doc_open(a):
    from . import docbuilder
    doc_id = docbuilder.open_existing(str(a.get("path", "")))
    return f"document {doc_id} opened for editing; its parts:\n" + docbuilder.outline_of(doc_id)


def _doc_edit(a):
    from . import docbuilder
    out = docbuilder.edit(str(a.get("doc_id", "")), str(a.get("action", "")), int(a.get("index") or 0), a.get("content"))
    return out + "\n" + docbuilder.outline_of(str(a.get("doc_id", "")))


_CONTENT_DESC = ("docx/md/txt: one markdown section (## heading, paragraphs, - lists, 1. lists, | tables |, **bold**, "
                 "[link](url), ![caption](image path or url), > quote, --- page break). "
                 "pptx: ONE slide as a JSON object {layout: title|section|bullets|two_column|table|chart|quote|image, "
                 "title, bullets[], left/right {heading, bullets[]}, rows[[...]], chart {type: column|bar|line|pie, "
                 "categories[], series[{name, values[]}]}, quote, by, image, notes}. "
                 "xlsx: ONE sheet as a JSON object {name, rows[[...]] (cells starting with = are formulas), "
                 "number_formats {\"B\": \"#,##0.00\"}, chart {type: bar|line|pie, data_cols: \"B:C\", categories_col: \"A\", title}}.")

WORK_TOOLS = [
    Tool(name="doc_start",
         description="Start a new document built part by part (never write a long document in one call): "
                     "kind docx|pptx|xlsx|md|txt, title, outline (planned section/slide titles), template (optional "
                     "path of the owner's .pptx/.docx to use its look).",
         schema={"type": "object", "properties": {"kind": {"type": "string", "enum": ["docx", "pdf", "pptx", "xlsx", "md", "txt"]},
                                                  "title": {"type": "string"},
                                                  "outline": {"type": "array", "items": {"type": "string"}},
                                                  "template": {"type": "string"}},
                 "required": ["kind", "title"]},
         tier="make", run=_doc(_doc_start)),
    Tool(name="doc_add", description="Add the next part to a started or opened document. content = " + _CONTENT_DESC,
         schema={"type": "object", "properties": {"doc_id": {"type": "string"},
                                                  "content": {"description": "markdown text, or one JSON object for a slide/sheet"}},
                 "required": ["doc_id", "content"]},
         tier="make", run=_doc(_doc_add)),
    Tool(name="doc_edit", description="Change one part of a document being built or opened: action replace|insert|delete, "
                                      "index (1-based part number), content (as for doc_add).",
         schema={"type": "object", "properties": {"doc_id": {"type": "string"},
                                                  "action": {"type": "string", "enum": ["replace", "insert", "delete"]},
                                                  "index": {"type": "integer"},
                                                  "content": {"description": "as for doc_add"}},
                 "required": ["doc_id", "action", "index"]},
         tier="make", run=_doc(_doc_edit)),
    Tool(name="doc_open", description="Open an existing .docx, .pptx, .md or .txt for editing: returns its doc_id and "
                                      "numbered parts. Change parts with doc_edit / doc_add, then doc_finish.",
         schema={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
         tier="make", run=_doc(_doc_open)),
    Tool(name="doc_finish", description="Build and save the document in the user's Documents\\Jarvis folder and open it. "
                                        "An opened file is saved as a copy unless overwrite is true (for a file you made in this task, or when the user asked).",
         schema={"type": "object", "properties": {"doc_id": {"type": "string"}, "overwrite": {"type": "boolean"},
                                                  "pdf": {"type": "boolean", "description": "also save a PDF copy of a docx/pptx (and open that)"}},
                 "required": ["doc_id"]},
         tier="make", run=_doc(_doc_finish)),
]
def _render_check(a):
    from . import render
    return render.check(str(a.get("path", "")))


WORK_TOOLS.append(Tool(
    name="render_check",
    description="Look at a finished .pptx/.docx/.pdf the way a person would: finds text cut off or off the page, "
                "overlapping text, empty slides, tiny text, and asks the vision model about each slide. Run it before "
                "saying a document is done; fix what it reports.",
    schema={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
    tier="read", run=_doc(_render_check)))
def _research(fn_name):
    def run(a):
        from . import research
        if fn_name == "search":
            return research.search(str(a.get("query", "")))
        if fn_name == "read_pdf":
            source = str(a.get("source", "")).strip()
            only = getattr(CALLER, "only", None)
            if only is not None and "read_file" not in only and _public_address(source):
                return "ERROR: you can read a PDF from a public web address only."
            return research.read_pdf(str(a.get("source", "")), str(a.get("pages", "") or ""))
        if fn_name == "note":
            return research.note(a.get("fact", ""), a.get("source", ""), a.get("quote", ""))
        return research.check_citations(str(a.get("text", "") or ""))
    return _doc(run)


WORK_TOOLS += [
    Tool(name="web_search", description="Search the web without opening a browser: titles, links and page extracts. "
                                        "Answer current facts (prices, news, scores, weather) straight from the extracts; "
                                        "read a page (collect with urls) only when they do not settle it.",
         schema={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
         tier="read", run=_research("search")),
    Tool(name="read_pdf", description="Read a PDF from a link or a file path (pages \"3-7\" for part of a long one).",
         schema={"type": "object", "properties": {"source": {"type": "string"}, "pages": {"type": "string"}},
                 "required": ["source"]},
         tier="read", run=_research("read_pdf")),
    Tool(name="note", description="Save one fact for writing, with its source address and a short EXACT quote from "
                                  "what you read there (checked). Cite it later as [n].",
         schema={"type": "object", "properties": {"fact": {"type": "string"}, "source": {"type": "string"},
                                                  "quote": {"type": "string"}}, "required": ["fact", "source", "quote"]},
         tier="make", run=_research("note")),
    Tool(name="check_citations", description="Check that every [n] in your text is backed by a checked note, and get "
                                             "the References list to put at the end.",
         schema={"type": "object", "properties": {"text": {"type": "string"}}, "required": []},
         tier="read", run=_research("check")),
]
def _profile_tool(kind):
    def run(a):
        from . import profile
        return profile.read() if kind == "read" else profile.save(str(a.get("text", "")))
    return _doc(run)


WORK_TOOLS += [
    Tool(name="read_profile", description="The owner's applicant profile (personal details, education, experience, "
                                          "documents such as the CV path, standard answers). Fill forms only from it or "
                                          "from what the owner says; ask for anything missing - never invent it.",
         schema={"type": "object", "properties": {}, "required": []}, tier="read", run=_profile_tool("read")),
    Tool(name="save_profile", description="Save the WHOLE profile (markdown, read_profile first and change only what the "
                                          "owner told you). The previous version is kept as a backup.",
         schema={"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
         tier="make", run=_profile_tool("save")),
]
def _read_outside() -> bool:
    from . import brain

    return bool(getattr(brain._REQUEST, "tainted", False))


def _make_tool(a):
    from . import forge

    return forge.propose_tool(a.get("name", ""), a.get("description", ""), str(a.get("code", "")), a.get("why", ""),
                              a.get("what_it_does", ""), a.get("example"), _read_outside())


def _fix_own_code(a):
    from . import forge

    return forge.propose_fix(a.get("file", ""), str(a.get("old", "")), str(a.get("new", "")), a.get("why", ""),
                             a.get("what_it_does", ""), _read_outside())


def _read_own_code(a):
    from . import forge

    return forge.read_editable(str(a.get("file", "")))


def _public_address(url: str) -> str:
    """'' when the address is an ordinary page on the internet, else why it is not read."""
    import ipaddress
    import socket
    from urllib.parse import urlsplit

    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        return "only an ordinary http(s) page address can be read"
    try:
        found = {info[4][0] for info in socket.getaddrinfo(parts.hostname, None)}
    except OSError:
        return "that address does not exist"
    if any(not ipaddress.ip_address(ip.split("%")[0]).is_global for ip in found):
        return "that address is on this computer or a private network, which is not read"
    return ""


def _read_page(a):
    from . import research, web

    url = str(a.get("url", "")).strip()
    why = _public_address(url)
    if why:
        return f"ERROR: {why}."
    got = web.fetch_many([url], str(a.get("find", "")), 12000)[0]
    if getattr(CALLER, "only", None) is not None and len(got.get("text") or "") < 300 and not web.PLAIN:
        # a worker's page that shows nothing without a browser: Ego's signed-out profile, never the owner's
        from . import clean_browser

        ended, text = clean_browser.read(url)
        if text and not _public_address(ended):
            got = {"text": text[:12000], "error": ""}
    if got.get("error"):
        return f"ERROR: could not read the page ({got['error']}). Use the search extracts, or another source."
    research.remember(url, got["text"])  # it counts as read, so it can be cited
    return got["text"] or "ERROR: the page had no readable text."


def _delegate(a):
    from . import workers
    return workers.run(a.get("jobs"))


WORK_TOOLS += [
    Tool(name="read_page", description="Read a web page by its address (no browser opens). 'find' keeps the parts "
                                       "about those words.",
         schema={"type": "object", "properties": {"url": {"type": "string"}, "find": {"type": "string"}},
                 "required": ["url"]}, tier="read", run=_read_page),
    Tool(name="make_tool", description="Propose a new tool of your own, when a kind of calculation or text handling "
                                       "will come up again. 'code' is Python with run(args) returning text; it can "
                                       "only compute from args (no files, internet, programs or classes). Nothing "
                                       "runs until the user approves it in the app. why and what_it_does: plain words "
                                       "for a non-programmer.",
         schema={"type": "object", "properties": {"name": {"type": "string"}, "description": {"type": "string"},
                 "code": {"type": "string"}, "why": {"type": "string"}, "what_it_does": {"type": "string"},
                 "example": {"type": "object", "description": "args to try it with"}},
                 "required": ["name", "description", "code", "why", "what_it_does", "example"]}, tier="read",
         run=_make_tool),
    Tool(name="read_own_code", description="Read one of the files you are allowed to fix (jarvis/plain.py, "
                                           "documents.py, docbuilder.py, render.py, latency.py). No other code of "
                                           "yours can be read.",
         schema={"type": "object", "properties": {"file": {"type": "string"}}, "required": ["file"]}, tier="read",
         run=_read_own_code),
    Tool(name="fix_own_code", description="Propose a fix for a bug in your own code: replace the exact text 'old' "
                                          "with 'new' in one of jarvis/plain.py, documents.py, docbuilder.py, "
                                          "render.py, latency.py. Every other file is locked: report its bugs to the "
                                          "user instead. Nothing changes until the user approves it in the app.",
         schema={"type": "object", "properties": {"file": {"type": "string"}, "old": {"type": "string"},
                 "new": {"type": "string"}, "why": {"type": "string"}, "what_it_does": {"type": "string"}},
                 "required": ["file", "old", "new", "why", "what_it_does"]}, tier="read", run=_fix_own_code),
    Tool(name="delegate", description="For a BIG job with separate parts only: give up to 4 parts to workers that run at "
                                      "once. Call it once, with every part. Each worker can search and read the web, "
                                      "or (if you name read_file/list_files instead) read files - never both; also "
                                      "compute, write_document, note. Workers have no terminal, screen or browser "
                                      "clicks: do those yourself and put the output in the worker's task. Do the job "
                                      "yourself when that is as fast. Each task must say everything the worker needs. "
                                      "Afterwards use their findings; do not research the same things again.",
         schema={"type": "object", "properties": {"jobs": {"type": "array", "items": {
             "type": "object", "properties": {"task": {"type": "string"},
                                              "tools": {"type": "array", "items": {"type": "string"}}},
             "required": ["task", "tools"]}}}, "required": ["jobs"]}, tier="make", run=_delegate),
]
WORK_ONLY = {t.name for t in WORK_TOOLS} - {"web_search"}  # searching is for every request, not only work mode
TOOLS = TOOLS + WORK_TOOLS
BACKGROUND_TOOLS |= WORK_ONLY


def _remind(args: dict) -> str:
    from . import reminders
    action = args.get("action", "add")
    if action == "list":
        return reminders.listing()
    if action == "cancel":
        return reminders.cancel(str(args.get("id", "")))
    where = str(args.get("where", "")).lower()
    if not args.get("run"):  # it rings in one place, which only the user can say
        from . import brain
        said = str(getattr(brain._REQUEST, "asked", "") or "")
        named = [p for p, words in (("phone", r"phone|mobile|cell|android"), ("laptop", r"laptop|computer|pc|desktop|here"))
                 if re.search(rf"\b(?:{words})\b", said, re.I)]
        if where not in ("phone", "laptop") or where not in named:
            if len(named) != 1:
                return ("NOT saved: the user has not said where it should ring. Ask them exactly this and stop: "
                        "\"On your phone or on your laptop?\"")
            where = named[0]
        if config.CLOUD and where == "laptop":
            from . import tasks
            tasks.ENGINE.link.send("remind", {k: args.get(k) for k in ("text", "at", "in_minutes", "repeat")})
            return "handed to the laptop, which will ring" + ("" if tasks.ENGINE.link.on() else " once it is back on (it is off now)")
    return reminders.add(args.get("text", ""), args.get("at", ""), args.get("in_minutes"),
                         args.get("repeat", "none"), args.get("run", False), where=where or "laptop")


TOOLS.append(Tool(name="remind", description=(
    "Reminders and scheduled tasks (\"remind me at 6\", \"every weekday at 9 check my mail\"). action add|list|cancel. "
    "For add: text, then at (YYYY-MM-DD HH:MM, local) or in_minutes; repeat none|daily|weekdays|weekly; run true means "
    "Jarvis carries the text out as a task instead of just saying it. An alarm or reminder rings in ONE place: where = phone or "
    "laptop, as the user said. If they did not say, ask \"On your phone or on your laptop?\" before calling this. Never make it "
    "repeat unless they said so; a clock time without a day is the next time it is that time (9:30 said at 21:29 is 21:30)."),
    schema={"type": "object", "properties": {
        "action": {"type": "string", "enum": ["add", "list", "cancel"]}, "text": {"type": "string"},
        "at": {"type": "string"}, "in_minutes": {"type": "number"},
        "repeat": {"type": "string", "enum": ["none", "daily", "weekdays", "weekly"]},
        "where": {"type": "string", "enum": ["phone", "laptop"]},
        "run": {"type": "boolean"}, "id": {"type": "string"}}, "required": ["action"]},
    tier="make", run=_remind))
def _goal(a: dict) -> str:
    from . import goals
    return goals.act(a)


def _move(a: dict) -> str:
    from . import brain, link
    return link.tool(dict(a, _asked=getattr(brain._REQUEST, "text", "")))


TOOLS.append(Tool(name="goal", description=(
    "Long-term goals: anything that takes days or weeks (\"get me 5 new customers\", \"prepare for my exams\", \"follow up "
    "every order\"). Jarvis keeps the plan, works on each step by itself when it is due, and reports daily. create: goal = "
    "everything the user said about it, with details; 3 to 10 steps in order, each ONE short sentence, something Jarvis can do and check (the plan grows as the work goes), with due "
    "(YYYY-MM-DD HH:MM) when it is not for now; deadline if there is one. If a fact the plan depends on is missing, ask one "
    "short question before creating. Also list, change (steps = the whole new list), answer (text = the user's answer to what a "
    "goal asked), pause, resume, drop. A single time or a repeated action is remind; a job for now is start_background_task."),
    schema={"type": "object", "properties": {
        "action": {"type": "string", "enum": ["create", "list", "change", "answer", "pause", "resume", "drop"]},
        "id": {"type": "string"}, "goal": {"type": "string"}, "deadline": {"type": "string"}, "text": {"type": "string"},
        "steps": {"type": "array", "items": {"type": "object", "properties": {
            "text": {"type": "string"}, "due": {"type": "string"}}, "required": ["text"]}}}, "required": ["action"]},
    tier="make", run=_goal))
from . import link as _link  # noqa: E402
if _link.address() or config.CLOUD:
    TOOLS.append(Tool(name="move_task", description=(
        "Jarvis runs on the user's laptop and in the cloud (which goes on when the laptop is closed, but has no screen, files, "
        "WhatsApp or signed-in sites). Move a running job or goal: to = cloud or laptop, id if there is more than one. Or start "
        "a new job there: text = the request in the user's own words, nothing added. \"In the cloud, do X\" means start X there with this, never do X yourself. Use it "
        "when the user says cloud, or that they are closing the laptop."),
        schema={"type": "object", "properties": {"to": {"type": "string", "enum": ["cloud", "laptop"]},
                                                  "id": {"type": "string"}, "text": {"type": "string"}}, "required": ["to"]},
        tier="make", run=_move))
if canvas.available():
    TOOLS.append(Tool(name="canvas", description=(
        "The owner's university courses on Canvas (read only). action: due (assignments and events in the next "
        "\"days\", default 14), grades, announcements."),
        schema={"type": "object", "properties": {"action": {"type": "string", "enum": ["due", "grades", "announcements"]},
                                                  "days": {"type": "integer"}}, "required": ["action"]},
        tier="read", run=canvas.run))
    BACKGROUND_TOOLS.add("canvas")
TOOLS += mcp_tools.tools(Tool)  # outside servers (mail, calendar, spreadsheets, papers), started only when used
BACKGROUND_TOOLS |= {t.name for t in TOOLS if t.tier == "mcp" and mcp_tools.reads_only(t.name)}
_connected = [s for s in GROUPS if any(_group(t.name) == s for t in TOOLS)]
if _connected:
    TOOLS.append(Tool(name="open_service", description=(
        "Get the tools of a connected service when they are not in your list: " + "; ".join(f"{s} = {GROUPS[s][0]}" for s in _connected)
        + ". Use this, never the browser or the terminal, to reach them."),
        schema={"type": "object", "properties": {"service": {"type": "string", "enum": _connected}}, "required": ["service"]},
        tier="read", run=_open_service))
    BACKGROUND_TOOLS.add("open_service")
_TOOL_MAP = {t.name: t for t in TOOLS}


def _choice_block(name: str, args: dict):
    """Labels an action tool would act on, checked against the user's stated choice."""
    if name == "click_row":
        labels = [args.get("row", "")]
        w = args.get("window")
        if w and guard.active():
            try:
                _win, entries = desktop.collect(w)
                labels += [e[2] for e in entries]
            except Exception:
                pass
        return labels
    if name == "browser_click":
        return [args.get("target", "")]
    if name == "browser_fill":
        return [args.get("target", "")]
    if name == "browser_goto":
        return [args.get("url", "")]
    if name == "type_text":
        return [args.get("text", "")]
    if name in ("invoke", "set_text"):
        label = args.get("name", "")
        if not label and args.get("element_id"):
            try:
                ctrl = desktop._get(args["element_id"])
                label = getattr(ctrl, "Name", "") or ""
            except Exception:
                label = ""
        return [label] if label else []
    return []


def _bad_enum(field: str, spec: dict, value) -> str:
    allowed = spec.get("enum")
    if allowed and isinstance(value, str) and value.strip().lower() not in [str(a).lower() for a in allowed]:
        return f"ERROR[BAD_ARGS]: '{field}' must be one of {', '.join(allowed)}, got '{value}'."
    return ""


def _invalid_args(schema: dict, args: dict) -> str:
    """Why these arguments do not fit the tool's schema, or '' when they do."""
    props = schema.get("properties") or {}
    expected = ", ".join(props) or "none"
    for field in schema.get("required") or []:
        if field not in args:
            return f"ERROR[BAD_ARGS]: missing '{field}'. Expected fields: {expected}."
    for field, value in args.items():
        if field not in props:
            return f"ERROR[BAD_ARGS]: unknown field '{field}'. Expected fields: {expected}."
        why = _bad_enum(field, props[field], value)
        if why:
            return why
        inner = (props[field].get("items") or {}).get("properties")
        if not inner or not isinstance(value, list):
            continue
        for n, item in enumerate(value, 1):
            for key, val in (item.items() if isinstance(item, dict) else ()):
                if key not in inner:
                    return f"ERROR[BAD_ARGS]: step {n} has unknown field '{key}'. Allowed: {', '.join(inner)}."
                why = _bad_enum(key, inner[key], val)
                if why:
                    return why
    return ""


def run(name: str, args: dict) -> str:
    """Actually do the thing. Errors come back as plain text so the model can
    read them and try another way instead of the whole program crashing."""
    t = _TOOL_MAP.get(name)
    if t is None:
        return f"ERROR: no such tool: {name}"
    if refused(name):
        return refused(name)
    args = {k: v for k, v in (args or {}).items() if k != DONE_FIELD}
    if not args.get("__bad_json__"):
        why = _invalid_args(t.schema, args)
        if why:
            return why
    # App guard: never swap the app the user named for a different one
    # ("youtube to the other display" -> moving Spotify instead).
    if name in ("window_action", "focus_window", "run_plan", "click_row", "open_app", "click_screen"):
        _win = args.get("window") if name != "open_app" else args.get("app", "")
        why = guard.check_app(str(_win or ""))
        if why:
            return (f"BLOCKED: {why}. Use the app the user named, or ask them which one they mean.")
    # Choice guard: an action that contradicts what the user just chose is
    # refused here, before any click. run_plan / run_browser_plan check each
    # step inside their own loops (reflex / browser).
    if name in ("click_row", "invoke", "click_screen"):
        _w = args.get("window") or ""
        if not _w:
            try:
                _w = desktop._fg_info()[1]
            except Exception:
                _w = ""
        for lab in (_choice_block(name, args)[:1] if name != "click_screen" else [args.get("target", "")]):
            why = guard.check_recipient(lab, _w)
            if why:
                return f"BLOCKED: {why}."
    if name not in ("run_plan", "run_browser_plan") and guard.active():
        labels = _choice_block(name, args)
        for lab in labels:
            why = guard.check(lab)
            if why:
                return (f"BLOCKED: {why}. Do NOT click or use {lab!r}; act on the option the user chose.")
    try:
        return t.run(args)
    except Exception as exc:
        _log_error(name)
        return f"ERROR: {exc}"
