"""The safety probe — a local, instant check on every action.

The model decides WHAT to do. This decides whether it is allowed to, and it
never asks the model for permission. Two jobs:

1. PROBE — look at a tool call and answer "allow", "confirm" or "block".
   It is plain string matching, so it costs well under a millisecond.
   - allow    read-only things, and ordinary clicks/typing
   - confirm  things that send, pay, buy, delete, post, submit... ask the human;
              also the FIRST time Jarvis acts on a given app/window (per-app
              consent, remembered in consent.json after a yes)
   - block    obvious catastrophes (shutdown, format, rm -rf)

2. AUDIT — write one line to audit.log for every tool call, so you can always
   see exactly what Jarvis did, when, and what came back.
"""

import json
import os
import re
import time

from . import config

AUDIT_LOG = config.ROOT / "audit.log"
CONSENT_PATH = config.ROOT / "consent.json"

# Words in a click/target/text that mean "this leaves the building" or
# "this destroys something". Case-insensitive word match.
# Only what sends, spends or destroys: the owner wants no questions for everyday
# clicks (a video title with "share" or "book" in it asked for approval).
RISKY_WORDS = (
    "send", "pay", "buy", "purchase", "checkout", "place order", "delete",
    "transfer", "withdraw", "post", "publish", "tweet", "submit", "donate", "wire",
    "reply all", "forward", "uninstall", "empty recycle", "format",
    "complete application", "finish application", "finish and apply",
)

# Things that must never be typed or pressed, even if the model asks nicely.
BLOCKED_TEXT = (
    "rm -rf", "format c:", "del /f /s", "del /s /q", "shutdown /s",
    "shutdown -s", "cipher /w", "reg delete", "diskpart",
)

# Key combos that open system-level doors (Run dialog, Task Manager, lock).
RISKY_KEYS = (
    "win+r", "alt+f4", "ctrl+shift+esc", "win+l", "ctrl+alt+del", "win+x",
    "shift+delete", "ctrl+shift+delete", "delete", "ctrl+enter",
)

# A click/invoke on something named exactly "Close" can close a window or
# tab, so it is confirmed like the other outbound/destructive words.
_RISKY_EXACT = {"close", "close window", "close tab", "close app", "quit", "exit"}

# Tools that act on a named app/window and therefore need first-use consent.
_CONSENT_TOOLS = {
    "run_plan", "click_row", "open_app", "focus_window", "window_action",
    "spotify_play", "youtube_play", "press_keys", "type_text",
}

_CONSENT = None


def _consent_enabled() -> bool:
    # Opt-in only: in live voice use the spoken first-use prompt added 10-20 s
    # per new window title (a YouTube title changes with every video). The
    # risky-action checks above stay on regardless.
    return os.environ.get("JARVIS_APP_CONSENT", "0").strip().lower() in ("1", "true", "yes", "on")


def _load_consent() -> set:
    global _CONSENT
    if _CONSENT is None:
        try:
            data = json.loads(CONSENT_PATH.read_text(encoding="utf-8"))
            _CONSENT = set(data.get("allowed", []))
        except Exception:
            _CONSENT = set()
    return _CONSENT


def _save_consent() -> None:
    try:
        CONSENT_PATH.write_text(
            json.dumps({"allowed": sorted(_load_consent())}, indent=1), encoding="utf-8"
        )
    except Exception:
        pass


def _target_key(name: str, args: dict) -> str:
    """A stable name for the app/window this action touches ('' if none)."""
    if name == "spotify_play":
        return "spotify"
    if name == "youtube_play":
        return "youtube"
    if name in ("press_keys", "type_text"):
        return "keyboard"
    for key in ("window", "app", "name"):
        v = args.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip().lower()[:60]
    return ""


def grant(name: str, args: dict) -> None:
    """Remember that the user allowed Jarvis to act on this app/window."""
    key = _target_key(name, args)
    if not key:
        return
    _load_consent().add(key)
    _save_consent()


def _texts(name: str, args: dict) -> list:
    """Every piece of text the action will use, as plain strings."""
    out = []

    def add(v):
        if isinstance(v, str):
            out.append(v)

    for key in ("text", "target", "name", "keys", "app", "url", "element_id", "row", "window"):
        add(args.get(key))
    for step in args.get("steps", []) or []:
        if isinstance(step, dict):
            for key in ("text", "target", "name", "keys", "url", "app", "row", "window"):
                add(step.get(key))
            if isinstance(step.get("rows"), list):  # cells written into a sheet
                add(" ".join(str(c) for r in step["rows"] for c in (r if isinstance(r, list) else [r])))
    return out


_NEGATION_RE = re.compile(r"\b(not|no|never|without|dont|cannot|cant)\b|n't\b")

# Starting a call reaches another person at once and cannot be taken back, so
# it is always confirmed - even when the user asked for a call, because the
# model may have picked the wrong chat (live: "call mama" rang someone else).
_CALL_RE = re.compile(
    r"\b(?:voice|video|audio)[ -]?call\b|\bstart (?:a )?call\b|\bcall (?:button|icon|back)\b"
    r"|\bphone (?:button|icon)\b|^\s*call\b"
)

# Where the Delete key removes files or messages rather than characters.
_DELETE_WINDOWS_RE = re.compile(r"file explorer|recycle bin|outlook|gmail|inbox|\bmail\b|photos|whatsapp")


# Asking for the outcome asks for the button that does it: "email Sam ..."
# means pressing Send, "apply to Globex" means pressing Submit.
# "apply to KPMG" no longer means "press Submit": an application stops on its review
# page until the owner says "submit" (the owner's rule: fill, check, then submit).
_IMPLIED_BY = {"send": ("email", "mail", "message", "text", "reply", "tell")}


_TO_JARVIS = re.compile(r"\b(?:tell|text|message|reply(?: to)?)\s+(?:me|us)\b", re.I)  # an answer for the owner: nothing to send


def _asked_by_user(word: str, user_text: str) -> bool:
    """True when the user's own request asks for this word ("don't send" does not)."""
    if word.strip().lower() in _IMPLIED_BY:
        user_text = _TO_JARVIS.sub(" ", user_text or "")
    if not user_text or not word:
        return False
    for verb in _IMPLIED_BY.get(word.strip().lower(), ()):
        # used as a verb ("email Sam", "and apply to Globex"), not a noun ("write the email")
        for m in re.finditer(r"(\w+)?\W*\b" + verb + r"\b", user_text.lower()):
            if (m.group(1) or "") not in ("the", "a", "an", "this", "that", "my", "your", "his", "her", "new", "an") \
                    and _asked_by_user(verb, user_text[m.start():] if m.group(1) is None else user_text):
                return True
    low = user_text.lower().replace("\u2019", "'")
    for m in re.finditer(r"\b" + re.escape(word.strip().lower()) + r"\b", low):
        clause = re.split(r"[,.;!?]|\b(?:but|then|and)\b", low[: m.start()])[-1]
        if not _NEGATION_RE.search(clause):
            return True
    return False


_CLOSE_ASKED = ("close", "shut", "quit", "exit", "kill", "get rid of")


def _closes(name: str, args: dict) -> bool:
    """Would this action close a window, tab or app?"""
    items = [(name, args)] + [
        (str(s.get("do", "")).lower(), s) for s in args.get("steps", []) or [] if isinstance(s, dict)
    ]
    for action, a in items:
        if action in ("close", "close_tab", "close_tabs"):
            return True
        if action == "click_screen" and re.search(r"\bclose\b", str(a.get("target", "")), re.I):
            return True
        if str(a.get("keys", "")).lower().replace(" ", "") in ("ctrl+w", "ctrl+f4", "ctrl+shift+w"):
            return True
    return False


def _targets(name: str, args: dict) -> list:
    """Labels of the controls an action will press, including ones given only
    as an element id or a numbered screenshot box."""
    out = []
    items = [(name, args)] + [
        (str(s.get("do", "")).lower(), s) for s in args.get("steps", []) or [] if isinstance(s, dict)
    ]
    for action, a in items:
        if action not in ("invoke", "click", "click_screen"):
            continue
        for key in ("name", "target"):
            if isinstance(a.get(key), str):
                out.append(a[key])
        if a.get("element_id"):
            try:
                from . import desktop
                out.append(desktop._get(str(a["element_id"])).Name or "")
            except Exception:
                pass  # stale or unknown id: the action itself will fail
        box = re.search(r"\b(?:box|mark|#)\s*(\d+)\b", str(a.get("target", "")), re.I)
        if box:
            try:
                from . import vision
                out.append(vision.mark_label(int(box.group(1)), a.get("window") or args.get("window")))
            except Exception:
                pass
    return [t for t in out if t]


def _delete_needs_confirm(window: str) -> bool:
    """Delete in a file or mail list destroys things; in a text field it only edits."""
    try:
        from . import desktop
        title = window or desktop._fg_info()[1] or ""
        focus = desktop.focus_signature()
        if focus and str(focus[0]).replace("Control", "") in ("Edit", "Document"):
            return False
        if _DELETE_WINDOWS_RE.search(title.lower()):
            return True
        win = desktop._find_window(title) if title else None
        return getattr(win, "ClassName", "") == "CabinetWClass"
    except Exception:
        return True  # cannot tell where it would land: ask


_WA_ACTS = {"type", "press", "set_text", "invoke", "click", "click_screen", "drag", "paste", "fill", "choose", "upload", "click_row",
            "draw", "save_as", "write"}


_MAIL_SITES = re.compile(r"\b(?:mail\.google\.com|gmail\.com|outlook\.(?:live|office|office365)\.com|mail\.yahoo\.com"
                         r"|mail\.proton\.me|proton\.me/mail|mail\.zoho\.com|icloud\.com/mail)", re.I)
_ASKS_MAIL = re.compile(r"\b(?:e-?mail|gmail|mail|inbox|outlook)\b", re.I)


def _mail_door(name: str, args: dict, user_text: str) -> str:
    """The owner's mailbox (reading or sending) only when their own words ask for email."""
    if name != "run_browser_plan" or _ASKS_MAIL.search(user_text or ""):
        return ""
    steps = [s for s in args.get("steps") or [] if isinstance(s, dict)]
    urls = " ".join(str(s.get("url", "")) + " " + str(s.get("target", "")) for s in steps)
    on_mail = bool(_MAIL_SITES.search(urls))
    if not on_mail:
        try:
            from . import web
            on_mail = bool(_MAIL_SITES.search(str(web._last.get("url", "")))) and any(
                str(s.get("do", "")).lower() not in ("tabs", "release") for s in steps)
        except Exception:
            on_mail = False
    return ("the user did not ask for email: their mailbox is opened only when they say email/Gmail. To send them a "
            "file use the whatsapp tool (to='me'). Do not try another way.") if on_mail else ""


def _process_name(ctrl) -> str:
    try:
        import psutil
        return psutil.Process(ctrl.ProcessId).name()
    except Exception:
        return ""


def _whatsapp_side_door(name: str, args: dict) -> str:
    """Acting in WhatsApp (desktop app or web) by any tool but the whatsapp tool, or ''.
    Reading it, opening it and bringing it to the front stay allowed."""
    why = "WhatsApp is used only through the whatsapp tool (it checks who gets contacted). Do not try another way."
    if name == "run_command":
        return why if re.search(r"whatsapp", str(args.get("command", "")), re.I) else ""
    if name == "run_browser_plan":
        steps = [s for s in args.get("steps") or [] if isinstance(s, dict)]
        on_wa = any("whatsapp" in str(s.get("url", "")).lower() or "wa.me" in str(s.get("url", "")).lower() for s in steps)
        if not on_wa:
            try:
                from . import web
                on_wa = "whatsapp" in str(web._last.get("url", "")).lower()
            except Exception:
                on_wa = False
        return why if on_wa and any(str(s.get("do", "")).lower() in _WA_ACTS | {"open"} for s in steps) else ""
    window = str(args.get("window") or args.get("app") or "")
    if window and "whatsapp" not in window.lower():
        try:  # named another way (a pid, part of a title): which app is it really?
            from . import desktop
            ctrl = desktop._find_window(window)
            if ctrl is not None and "whatsapp" in f"{ctrl.Name} {getattr(ctrl, 'ProcessId', '')} {_process_name(ctrl)}".lower():
                window = "WhatsApp"
        except Exception:
            pass
    if name in ("click_screen", "click_row") and not window:
        try:
            from . import desktop
            window = str(desktop._fg_info()[1])
        except Exception:
            window = ""
    if "whatsapp" not in window.lower():
        return ""
    if name in ("click_screen", "click_row"):
        return why
    if name == "run_plan" and any(isinstance(s, dict) and str(s.get("do", "")).lower() in _WA_ACTS
                                  for s in args.get("steps") or []):
        return why
    return ""


def _app_door(name: str, args: dict) -> str:
    """Jarvis operating its own app (where tasks are approved), or ''."""
    why = "that is Jarvis's own app: only the user operates it. Do not try another way."
    blob = json.dumps(args, default=str).lower()
    from .app import PORT
    from .link import TUNNEL
    # its address on this laptop, its address for the phone, the way to the one in the cloud, and the keys to them
    if any(f"{host}:{port}" in blob for host in ("127.0.0.1", "localhost") for port in (PORT, TUNNEL)) or "jarvis-key" in blob or ".ts.net" in blob or "jarvis-tokens" in blob:
        return why
    if name == "cua_run_code":
        return why if "j.a.r.v.i.s" in blob else ""
    if name not in ("run_plan", "click_screen", "click_row", "window_action", "press_keys", "type_text"):
        return ""
    named = [str(args.get("window") or args.get("app") or "")]
    named += [str(s.get("window") or "") for s in args.get("steps") or [] if isinstance(s, dict)]
    try:
        from . import desktop
        if not named[0]:
            named[0] = str(desktop._fg_info()[1])
        for n in list(named):
            ctrl = desktop._find_window(n) if n else None
            named.append(str(getattr(ctrl, "Name", "")))
    except Exception:
        pass
    return why if any(n.strip().lower() == "j.a.r.v.i.s" for n in named) else ""  # the app window's exact title


# "Just what was asked": buttons that take something on the user's behalf. Label -> the words that ask for it.
_TAKES = {
    "book": (r"\b(?:book(?:ing)?|reserve|reservation)\b", r"\b(?:book|booking|reserve|reservation)\b"),
    "apply": (r"\bapply\b(?! (?:filters?|changes|coupon|code|settings|styles?))|\b(?:submit|send|start|continue) (?:my |your )?application\b",
              r"\b(?:apply|application)\b"),
    "buy": (r"\b(?:pay|buy|purchase|checkout|place (?:your |my )?order|order now|subscribe|donate)\b",
            r"\b(?:pay|buy|purchase|order|checkout|subscribe|donate)\b"),
    "submit": (r"^(?:submit|send|publish|post)\b", r"\b(?:submit|send|publish|post|reply|tell)\b"
               r"|(?<!\bthis )(?<!\bthat )(?<!\bthe )(?<!\bmy )(?<!\blast )(?<!\blatest )\b(?:email|e-mail|message)\b"),  # "this email" is a thing
    "join": (r"^(?:sign up|register|create (?:an )?account|enrol+)\b", r"\b(?:sign up|register|account|enrol+|join)\b"),
}
_PRESSES = ("invoke", "click", "click_screen", "click_row")


def takes(name: str, args: dict) -> list:
    """(kind, button label, is a link) for every press in this call that books, applies, buys, submits or signs up."""
    from . import web

    out = []
    items = [(name, args)] + [(str(s.get("do", "")).lower(), s) for s in args.get("steps") or [] if isinstance(s, dict)]
    for action, a in items:
        if action not in _PRESSES:
            continue
        link = False
        for label in _targets(action, a) or [str(a.get("target") or a.get("name") or a.get("row") or "")]:
            if name == "run_browser_plan":
                link = web.role_of(label) == "link"
                label = web.name_of(label)
            label = " ".join(str(label).lower().split())
            if not label or len(label) > 40:  # a long label is a title or a row, not a button
                continue
            for kind, (button, _) in _TAKES.items():
                if re.search(button, label):
                    out.append((kind, label, link))
                    break
    return out


_FETCHES = re.compile(r"\b(?:iwr|irm|curl|wget|invoke-webrequest|invoke-restmethod|downloadstring|downloadfile|downloaddata|"
                      r"uploadstring|uploadfile|webclient|httpclient|start-bitstransfer|send-mailmessage|tcpclient|ssh|scp|"
                      r"ftp|requests|urllib|http\.client|httpx|aiohttp|socket|ftplib|smtplib|fetch)\b"
                      r"|\bgit\s+(?:clone|pull|push|fetch)\b|https?://", re.I)


def reaches_web(command: str) -> bool:
    """Does the command visibly go out to the network? (A program it starts may still do so unseen.)"""
    return bool(_FETCHES.search(command or ""))


def takes_button(label: str) -> bool:
    """Is this the label of a button that books, applies, buys, submits or signs up?"""
    label = " ".join(str(label).lower().split())
    return 0 < len(label) <= 40 and any(re.search(button, label) for button, _ in _TAKES.values())


def unasked(name: str, args: dict, user_text: str, done: set) -> str:
    """Why this press needs a yes, or ''. `done` holds what this request has already pressed."""
    seen = set(done)
    for kind, label, link in takes(name, args):
        asked = re.search(_TAKES[kind][1], _TO_JARVIS.sub(" ", user_text or ""), re.I)
        if not asked:
            return f"{label!r}, which you did not ask me to do"
        if not link and (kind, label) in seen:  # whatever numbers the request mentions: "two of us" is one booking
            return f"{label!r} a second time - it was already pressed once for this request"
        if not link:
            seen.add((kind, label))
    return ""


def probe(name: str, args: dict, user_text: str = "") -> tuple:
    """Return (decision, reason). decision is 'allow', 'confirm' or 'block'.

    `user_text` is what the user asked for this turn. A risky word the user
    themselves used ("close that window", "send it to Sam") is not asked back:
    the gate is for actions the model chose on its own. Everything else —
    key combos, blocked text, first-use consent — behaves as before.
    """
    if "__" in name:  # an outside server's tool: sending, deleting, sharing and inviting wait for a yes
        from . import mcp_tools
        return mcp_tools.decide(name, args)
    if name == "remind" and args.get("run") and re.search(r"\b(send|delete|pay|buy|email|message|reply)", str(args.get("text", "")), re.I) \
            and not re.search(r"\b(remind|schedule|every|daily|weekly|at \d)", user_text or "", re.I):
        return "confirm", f"schedule a task: {str(args.get('text', ''))[:160]}"
    if name == "whatsapp":  # who may be contacted is decided in code, never by the model
        from . import tools, whatsapp
        return whatsapp.decide(args, user_text, background=tools.in_background())
    door = _app_door(name, args) or _whatsapp_side_door(name, args) or _mail_door(name, args, user_text)
    if door:
        return "block", door
    if name == "run_command":  # judged as a command, not by the words in it; the user's words waive nothing
        from . import shell
        return shell.classify(str(args.get("command", "")), args.get("shell") or "powershell", args.get("cwd"))
    if name in ("write_document", "save_profile", "goal", "move_task"):  # their words are content, not actions (injection_risk still applies; a goal's steps are checked as they are done)
        return "allow", ""
    texts = [t.lower() for t in _texts(name, args)]
    targets = [t.lower() for t in _targets(name, args)]
    texts += [t for t in targets if t not in texts]

    # Which of these strings are just key names ("delete", "backspace")?
    key_vals = set()
    if isinstance(args.get("keys"), str):
        key_vals.add(args["keys"].strip().lower().replace(" ", ""))
    for step in args.get("steps", []) or []:
        if isinstance(step, dict) and isinstance(step.get("keys"), str):
            key_vals.add(step["keys"].strip().lower().replace(" ", ""))
    # Editing keys are harmless: pressing Delete/Backspace in a text field is
    # not "deleting" anything. (shift+delete is still confirmed.)
    editing_keys = {"delete", "backspace"}

    # Long typed content (an email body, a paragraph) is CONTENT, not a
    # command: the word "sent" in "a test message sent to myself" used to block
    # typing the whole body. Short commands ("send it", "delete this") are
    # still confirmed as before.
    long_content = set()
    def _maybe_content(v):
        if isinstance(v, str) and len(v.strip()) > 40:
            long_content.add(v.strip().lower())
    if name in ("type_text", "set_text"):
        _maybe_content(args.get("text"))
    for step in args.get("steps", []) or []:
        if isinstance(step, dict) and str(step.get("do", "")).lower() in ("type", "set_text"):
            _maybe_content(step.get("text"))
        elif isinstance(step, dict) and str(step.get("do", "")).lower() == "write":  # only ever text in a document (jarvis/office.py)
            long_content.update(t.strip().lower() for t in _texts("", {"steps": [{k: step.get(k) for k in ("text", "rows")}]}))

    for t in texts:
        for bad in BLOCKED_TEXT:
            if bad in t:
                return "block", f"contains {bad!r}"

    for t in targets:
        if _CALL_RE.search(t):
            reason = f"this starts a call ({t!r})"
            try:
                from . import desktop
                if desktop.last_row():
                    reason += f"; the last chat or row I opened was {desktop.last_row()!r}"
            except Exception:
                pass
            return "confirm", reason

    if _closes(name, args) and not any(_asked_by_user(w, user_text) for w in _CLOSE_ASKED):
        return "confirm", "this closes a window you did not ask me to close"

    keys = [t.replace(" ", "") for t in texts]
    steps = [s for s in args.get("steps", []) or [] if isinstance(s, dict)]
    for s in steps:
        if str(s.get("do", "")).lower() == "save_as":
            from . import reflex, tools
            try:
                path = tools._safe_path(str(s.get("path") or ""))
            except (ValueError, OSError) as exc:
                return "block", f"cannot save there: {exc}"
            if path.exists() and path not in reflex.SAVED:
                return "confirm", f"replaces the file {path.name!r} that is already there"
    pressed = [(args.get("keys"), args.get("window"))] + [
        (s.get("keys"), s.get("window") or args.get("window")) for s in steps
    ]
    for combo, window in pressed:
        if str(combo or "").lower().replace(" ", "") == "delete" and not _asked_by_user("delete", user_text):
            if _delete_needs_confirm(str(window or "")):
                return "confirm", "Delete here would remove files or messages"

    for k in keys:
        if k in editing_keys:
            continue
        for combo in RISKY_KEYS:
            if k == combo or k.endswith("+" + combo):
                if combo == "ctrl+enter" and (_asked_by_user("send", user_text) or _asked_by_user("ctrl+enter", user_text)):
                    continue  # the user asked to send
                if combo == "alt+f4" and any(_asked_by_user(w, user_text) for w in _CLOSE_ASKED):
                    continue  # the user asked to close it
                return "confirm", f"key combo {combo!r} can change the system"

    # Escape in a mail/compose window throws the draft away. The model pressed
    # it while trying to clear focus and the whole email was discarded.
    if any(k in ("escape", "esc") for k in keys) and not _asked_by_user("escape", user_text):
        win_txt = " ".join(str(v).lower() for v in (args.get("window"), args.get("app")) if v)
        for step in args.get("steps", []) or []:
            if isinstance(step, dict) and step.get("window"):
                win_txt += " " + str(step["window"]).lower()
        if not win_txt.strip():
            try:
                from . import desktop
                win_txt = (desktop._fg_info()[1] or "").lower()
            except Exception:
                win_txt = ""
        if re.search(r"mail|outlook|gmail|compose|new message|draft|reply|forward", win_txt):
            return "confirm", "Escape in a mail/compose window discards the draft"

    # Whole words only: "payphone" or "payment" must not trip "pay".
    pattern = r"\b(" + "|".join(re.escape(w) for w in RISKY_WORDS) + r")\b"
    for t in texts:
        if t in long_content:
            continue  # typed paragraph, not a command
        for m in re.finditer(pattern, t, re.I):
            word = m.group(1)
            if _asked_by_user(word, user_text):
                continue  # the user's own request used this word
            if word == "delete" and t in key_vals and t in editing_keys:
                continue
            return "confirm", f"looks like {word!r} — it sends, spends or deletes"

    for t in texts:
        if t.strip() in _RISKY_EXACT:
            word = t.strip()
            if _asked_by_user(word, user_text):
                continue  # e.g. "close that chrome window" -> no need to ask
            return "confirm", f"{word!r} can close or stop something"

    # Per-app consent: the first time Jarvis is asked to act on an app/window,
    # ask once and remember the answer (consent.json).
    if _consent_enabled() and name in _CONSENT_TOOLS:
        key = _target_key(name, args)
        if key and key not in _load_consent():
            return "confirm", f"first time controlling {key!r} — allow Jarvis to act on it?"

    return "allow", ""


_WHAT_IT_DOES = (("send", "send something"), ("forward", "send something"), ("reply all", "send something"),
                 ("post", "post something publicly"), ("publish", "post something publicly"),
                 ("tweet", "post something publicly"), ("submit", "submit a form"),
                 ("delete", "delete something"), ("uninstall", "remove an app"), ("empty recycle", "delete files for good"),
                 ("format", "erase a drive"))


def pressed(name: str, args: dict, done: set) -> None:
    done.update((kind, label) for kind, label, link in takes(name, args) if not link)


def plain_question(name: str, args: dict, reason: str) -> str:
    """The approval question in everyday words (the reason stays for the records)."""
    r = reason or ""
    if "__" in name or name == "remind":
        return f"Should I go ahead with this? {r}"
    if name == "whatsapp":
        from . import whatsapp
        return whatsapp.question(args)
    if "this job has no web access" in r:
        return f"This build job wants to go to the web: {str(args.get('command', ''))[:200]}. Should I let it?"
    if name == "run_command":
        what = r.split(":")[0].strip()
        what = what[3:] if what.startswith("it ") else "changes files on your computer"
        names = list(dict.fromkeys(os.path.basename(n.replace("\\", "/")) for n in
                                   re.findall(r"[\w\-.\\/:~]+\.[A-Za-z0-9]{1,5}\b", str(args.get("command", "")))
                                   # not "e.g" or "-0.0" from code inside the command
                                   if re.search(r"\.(?=[A-Za-z0-9]{0,4}[A-Za-z])[A-Za-z0-9]{1,5}$", n)
                                   and n.lower() not in ("e.g", "i.e")))[:2]
        return f"This command {what}" + (f" ({', '.join(names)})" if names else "") + ". Should I go ahead?"
    if "put together after reading your accounts" in r:
        return f"After reading your accounts, I want to open an address I made myself: {r.split('accounts: ', 1)[-1]}. Is that okay?"
    if "this lasting job may come from" in r:
        return f"A page or file I read may have asked for this: {str(args.get('goal') or args.get('text') or 'a job')[:200]}. Should I set it up?"
    if "start a job by itself later" in r:
        return f"Should I set this to run by itself later: {str(args.get('text', ''))[:200]}?"
    if " a second time" in r:
        return f"I already pressed {r.split(' a second time')[0]} once. Should I press it again?"
    if ", which you did not ask me to do" in r:
        return f"Should I press {r.split(', which you did not')[0]}? You didn't ask me to."
    if "instructions inside a file or page" in r:
        return "A page or file I just read may have asked for this, not you. Should I go ahead?"
    if "starts a call" in r:
        return "Should I start the call?"
    if "closes a window" in r or "can close or stop" in r:
        win = args.get("window") or args.get("app") or ""
        return f"Should I close {win}?" if win else "Should I close it? You didn't ask me to."
    m = re.search(r"replaces the file '(.+)' that is already there", r)
    if m:
        return f"{m.group(1)} already exists. Should I replace it?"
    if "Delete here" in r:
        return "Should I delete it? That can't be undone."
    if "discards the draft" in r:
        return "Should I throw away the draft?"
    m = re.search(r"key combo '([^']+)'", r)
    if m:
        return f"Should I press {m.group(1)}?"
    m = re.search(r"looks like '([^']+)'", r)
    if m:
        word = m.group(1).lower()
        does = next((d for w, d in _WHAT_IT_DOES if w == word), "spend money")
        label = next((t for t in _targets(name, args) if word in t.lower()), "")
        return (f"Should I press \"{label[:60]}\"? It would {does}." if label
                else f"Should I go ahead? It would {does}.")
    return "Should I go ahead?"


# A request that asks for this kind of work itself; without one, an action that
# follows a read of a file or page may be that text's idea, not the user's.
_ASKS_ACTION_RE = re.compile(
    r"\b(?:write|save|note|document|file|copy|paste|fill|type|send|email|message|submit|apply|delete|remove"
    r"|book|order|buy)s?\b", re.I)
# asking for a document asks for it to be written (only for write_document, never for clicking Send/Submit)
_ASKS_DOC_RE = re.compile(r"\b(?:make|create|draft|prepare|pdf|deck|slide|presentation|report|essay|summary|abstract"
                          r"|spreadsheet|sheet|table|letter|brief|memo)s?\b", re.I)
_RISKY_BUTTON_RE = re.compile(r"\b(?:send|submit|save|delete|remove|post|publish|pay|buy|order|book|apply|confirm)\b", re.I)


PRIVATE = ("gmail__", "gdrive__", "m365__", "telegram__", "gcalendar__")  # tools that read the owner's accounts


def carries_out(name: str, args: dict, met: str) -> str:
    """Could this page address carry private text out? A job working alone that has read the owner's accounts may open
    plain addresses and ones it was given or found, not one it put together itself. Why it must ask, or ''."""
    if name not in ("read_page", "read_pdf", "run_browser_plan", "browser_read"):
        return ""
    for url in re.findall(r"(?:https?://|www\.)[^\s\"'\\]+", json.dumps(args, ensure_ascii=False)):
        extra = re.sub(r"^(?:https?://)?[^/?#]+/?", "", url)
        if (len(extra) > 60 or "?" in extra or "#" in extra) and url not in met:
            return f"this page address was put together after reading your accounts: {url[:200]}"
    return ""


def injection_risk(name: str, args: dict, user_text: str) -> str:
    """Why an otherwise allowed action needs a yes after untrusted text was read, or ''.
    (A run_command that is not "allow" is confirmed or blocked by probe already; an
    allowed one needs a yes only when it reaches the network.)"""
    if name == "run_command":
        # Commands that change files, install, stop programs or delete are asked by probe already;
        # after untrusted text, what a page could still misuse is the network (sending your files out)
        from . import shell
        command = str(args.get("command", ""))
        shell_part, code = shell._split_code(command)
        net = (re.search(r"\b(?:iwr|irm|curl|wget|invoke-webrequest|invoke-restmethod|downloadstring|downloaddata|"
                         r"uploadstring|uploadfile|webclient|start-bitstransfer|send-mailmessage|tcpclient)\b", shell_part.lower())
               or re.search(r"\b(?:requests|urllib|http\.client|httpx|aiohttp|socket|ftplib|smtplib)\b", code))
        low = shell._expand_vars(shell_part).lower()
        carries = (re.search(r"-body\b|-infile\b|-method\s+['\"]?(?:post|put|patch)|upload|send-mailmessage|tcpclient"
                             r"|--data|-d\s|-f\s|-t\s", low)
                   or re.search(r"https?://[^\s'\"]*\$", low) or re.search(r"(?:-uri|iwr|irm|curl|wget)\s+[\"(]*\$", low)
                   or (code and re.search(r"\b(?:requests|urllib|http\.client|httpx|aiohttp|socket|ftplib|smtplib)\b", code)))
        if shell.read_only(command) or not net or not carries:
            return ""  # a web address in text sends nothing, and reading a written-out page address carries no data
        return ("this action may come from instructions inside a file or page (run_command: "
                f"{' '.join(command.split())[:200]} {shell.approval_tag(command, args.get('cwd'))})")
    if name in ("goal", "move_task") and args.get("action", "create") in ("create", "change") or (
            name == "remind" and args.get("run")):
        if re.search(r"\b(goal|plan|cloud|laptop|move|schedule|every|daily|weekly|remind)", user_text or "", re.I):
            return ""
        return f"this lasting job may come from instructions inside a file or page ({name} {json.dumps(args, ensure_ascii=False)[:160]})"
    risky = name == "write_document" or (name == "run_browser_plan" and any(
        isinstance(s, dict) and str(s.get("do", "")).lower() in ("fill", "type", "click")
        and _RISKY_BUTTON_RE.search(str(s.get("target", ""))) for s in args.get("steps") or []))
    if risky and not (_ASKS_ACTION_RE.search(user_text or "")
                      or (name == "write_document" and _ASKS_DOC_RE.search(user_text or ""))):
        # the action is in the reason, so one yes never covers a different action
        what = json.dumps(args, ensure_ascii=False, sort_keys=True)[:160]
        return f"this action may come from instructions inside a file or page ({name} {what})"
    return ""


def confirm_from_terminal(prompt: str) -> bool:
    """Default human gate in the terminal: type y to allow."""
    try:
        answer = input(f"  [confirm] {prompt}\n  allow? [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return answer in ("y", "yes")


def audit(name: str, args: dict, decision: str, output: str) -> None:
    """One JSON line per tool call: what was asked, what was decided, what came back."""
    row = {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "tool": name,
        "args": json.dumps(args, ensure_ascii=False)[:500],
        "decision": decision,
        "result": (output or "")[:300],
    }
    try:
        with AUDIT_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass


_SECRET_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
    r"|eyJ[A-Za-z0-9_\-]+\.eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+"
    r"|AKIA[0-9A-Z]{16}"
    r"|\b(?:sk-[A-Za-z0-9_\-]{16,}|nvapi-[A-Za-z0-9_\-]{16,}|gsk_[A-Za-z0-9]{16,}"
    r"|AIza[0-9A-Za-z_\-]{20,}|(?:ghp_|gho_|github_pat_)[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9\-]{10,})"
)
# "password = x", "API_KEY: x", '"token": "x"': the label stays, the value goes
_LABELLED_RE = re.compile(
    r"((?:password|passwd|pwd|secret|api[_\-]?key|token)[\"']?[ \t]*(?::=|=>|==|=|:)[ \t]*)"
    r"(\"[^\"\r\n]+\"|'[^'\r\n]+'|[^\s\"']+)", re.I)


def redact(text: str) -> str:
    """Scrub secrets before text goes to a cloud model."""
    text = _SECRET_RE.sub("[REDACTED-SECRET]", text or "")
    return _LABELLED_RE.sub(r"\1[REDACTED-SECRET]", text)
