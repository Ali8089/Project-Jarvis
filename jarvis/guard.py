"""Choice guard — refuse an action that contradicts what the user just chose.

Live failure: the user said "the task bar says take me to New Zealand website
or stay on US website. stay on US website." and the model called
click_row 'New Zealand'. The model is not the right place to enforce that; this
is a hard check in front of every action.

Rules (deliberately conservative — when unsure, allow):
  1. An explicitly rejected option ("not New Zealand", "don't click Cancel")
     may never be clicked/typed/navigated to.
  2. When the user states a preference ("stay on the US site", "keep it on
     the UK version", "click New Zealand"), a competing option that the user
     mentioned (or that sits on screen next to the preferred one) is blocked.
"""

import re
import threading

_local = threading.local()  # one request per thread: server jobs run side by side

_ALIASES = {
    "us": {"us", "usa", "unitedstates", "unitedstatesofamerica", "america", "u.s.", "u.s"},
    "uk": {"uk", "unitedkingdom", "britain", "greatbritain"},
    "newzealand": {"newzealand", "nz"},
    "uae": {"uae", "unitedarabemirates"},
}

_NOUN = r"(?:site|website|web\s*site|version|page|edition|option|one|tab|window|account|store|region|country)"

_DESIRE_RES = [
    # "stay on us website", "keep me on the UK version", "remain on the US site"
    re.compile(r"\b(?:stay|keep(?:\s+me)?|remain|stick)\s+(?:on|with|in|to)\s+(?:the\s+)?(.+?)(?:\s+" + _NOUN + r")?(?=[.,!?]|$|\s+(?:and|or|but|please)\b)"),
    # "i want the US site", "i said the UK version" (only with an option noun,
    # so "i said scroll up" is not mistaken for a choice)
    re.compile(r"\bi\s+(?:want|said|meant|mean|prefer)\s+(?:the\s+)?(.+?)\s+" + _NOUN + r"\b"),
    # "use the UK site" (with a noun: "use whatsapp to message the user" is not a choice)
    re.compile(r"\b(?:use|prefer)\s+(?:the\s+)?(.+?)\s+" + _NOUN + r"\b"),
]

# "click New Zealand", "select Daniel in WhatsApp": names a target, but says nothing
# against other controls unless the named one is on screen next to them.
_CLICK_RES = [
    re.compile(r"\b(?:click|select|choose|pick)\s+(?:on\s+)?(?:the\s+)?(.+?)(?:\s+" + _NOUN + r")?(?=[.,!?]|$|\s+(?:and|or|but|please|to|in|on|by)\b)"),
]

# words that say what kind of thing is meant, not which one
_KIND = {"chat", "file", "folder", "button", "link", "row", "item", "message", "conversation",
         "contact", "result", "song", "video", "site", "website", "page", "tab", "window", "with", "named", "called"}

_REJECT_RES = [
    # "not New Zealand", "don't click New Zealand", "do not go to the NZ site", "never use Cancel"
    re.compile(r"\b(?:not|never|don'?t|do\s+not|dont)\s+(?:the\s+)?(?:click\s+|open\s+|go\s+to\s+|use\s+|want\s+|on\s+)?(.+?)(?:\s+" + _NOUN + r")?(?=[.,!?]|$|\s+(?:and|or|but)\b)"),
]

# Any "<x> website / site / version" phrase in the text is an option on offer.
_OPTION_RE = re.compile(r"\b(?:to|on|with|the)\s+(?:the\s+)?([a-z0-9][a-z0-9 .&'+-]{0,24}?)\s+" + _NOUN + r"\b")

_STOP = {"the", "a", "an", "this", "that", "it", "them", "there", "here", "me", "my", "your", "our",
         "please", "now", "again", "okay", "ok", "no", "yes", "on", "to", "in", "of", "for", "and", "or",
         "is", "are", "was", "were", "be", "do", "does", "did", "can", "could", "would", "should", "will",
         "just", "only", "same", "other", "another", "current", "open", "opened", "new", "old"}

# Action labels that are never "a competing choice" even when the user's words
# happen to contain them ("open the US site" -> "Open").
_GENERIC = {"close", "ok", "okay", "cancel", "back", "next", "done", "yes", "no", "accept", "agree",
            "continue", "search", "play", "pause", "sign in", "log in", "submit", "send", "save",
            "minimize", "maximize", "restore", "select a role", "stay", "close window"}


def set_user_text(text: str) -> None:
    _local.text = text or ""


def user_text() -> str:
    return getattr(_local, "text", "")


def active(text: str = None) -> bool:
    """True when the current request states a choice or a rejection at all."""
    raw = user_text() if text is None else text
    if not raw:
        return False
    low = raw.lower()
    return any(_options_in(low, r) for r in (_DESIRE_RES, _CLICK_RES, _REJECT_RES))


def _tokens(text: str) -> list:
    """Lowercase word tokens; 'U.S.' -> 'us', 'New-Zealand' -> 'new zealand'."""
    t = (text or "").lower().replace("u.s.", "us").replace("u.s", "us")
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return [w for w in t.split() if w]


def _compact(tokens) -> str:
    return "".join(tokens)


def _forms(tokens) -> set:
    """Token-join forms of an option, with known aliases (us == united states)."""
    out = {_compact(tokens)}
    if len(tokens) == 1:
        for canon, group in _ALIASES.items():
            if tokens[0] in group:
                out.add(canon)
                out |= {_compact(_tokens(g)) for g in group}
    # drop leading/trailing stop words ("the us" -> "us")
    core = [w for w in tokens if w not in _STOP]
    if core:
        out.add(_compact(core))
    return {f for f in out if f}


def _matches(label: str, option: str) -> bool:
    lt, ot = _tokens(label), _tokens(option)
    if not lt or not ot:
        return False
    if _compact(lt) == _compact(ot):
        return True
    # contiguous token containment either way ("stay on us site" contains "us")
    lc, oc = " " + " ".join(lt) + " ", " " + " ".join(ot) + " "
    if oc.strip() and (oc in lc or lc in oc):
        return True
    return bool(_forms(lt) & _forms(ot))


def _options_in(text: str, patterns) -> list:
    out = []
    for rx in patterns:
        for m in rx.finditer(text):
            raw = (m.group(1) or "").strip(" .,!?;:")
            toks = [w for w in _tokens(raw) if w not in _STOP]
            if not toks or len(toks) > 5:
                continue
            phrase = " ".join(toks)
            if phrase not in out:
                out.append(phrase)
    return out


def _screen_options(text: str) -> list:
    """Every '<x> site/website/version' phrase mentioned anywhere in the text."""
    out = []
    for m in _OPTION_RE.finditer((text or "").lower()):
        toks = [w for w in _tokens(m.group(1)) if w not in _STOP]
        if not toks or len(toks) > 4:
            continue
        phrase = " ".join(toks)
        if phrase not in out:
            out.append(phrase)
    return out


def check(label: str, text: str = None, screen: list = None) -> str:
    """Return a reason string if acting on `label` contradicts the user, else None.

    `text` defaults to the turn's user message. `screen` is an optional list of
    control labels currently visible in the window.
    """
    raw = user_text() if text is None else text
    lab = (label or "").strip()
    if not raw or not lab:
        return None
    low = raw.lower()
    lab_low = lab.lower().strip()
    lab_toks = _tokens(lab)
    if not lab_toks:
        return None
    text_compact = _compact(_tokens(raw))

    # 1) explicitly rejected options — this outranks the generic-label skip
    #    ("not Cancel" must block Cancel even though Cancel is a generic button).
    for rej in _options_in(low, _REJECT_RES):
        if _matches(lab, rej):
            return f"the user said NOT {rej!r}"

    if lab_low in _GENERIC:
        return None

    prefs = _options_in(low, _DESIRE_RES)  # a real "this one, not that one"
    wants = prefs + _options_in(low, _CLICK_RES)
    if not wants:
        return None
    if any(_matches(lab, w) for w in wants):
        return None  # it is exactly what the user chose

    # 2a) the label is an alternative the user mentioned ("... new zealand website or stay on us")
    for opt in _screen_options(low):
        if any(_matches(opt, w) for w in wants):
            continue  # this option IS the chosen one
        if _matches(lab, opt):
            return f"the user chose {wants[0]!r}; {lab!r} is the other option they mentioned"

    # the label carries the name the user said ("chat with daniel" -> "Daniel Bhai")
    named = {w for want in wants for w in _tokens(want)} - _STOP - _KIND
    if named & set(lab_toks):
        return None

    # 2b) the label merely repeats a word from the user's sentence and is not the choice
    if prefs and len(lab_toks) <= 3 and _compact(lab_toks) in text_compact:
        return f"the user chose {wants[0]!r}, not {lab!r}"

    # 2c) the screen itself shows the preferred option next to this one: this is the competing choice
    if screen:
        names = [str(n) for n in screen if n]
        if any(_matches(n, w) for w in wants for n in names) or any(named & set(_tokens(n)) for n in names):
            # a short, choice-like label that is not the preference
            if len(lab_toks) <= 4:
                return f"the user chose {wants[0]!r}; {lab!r} is a different option on screen"

    # 2d) the user stated a choice and this is a short, specific label that is
    #     not it ("stay on the US site" -> clicking "New Zealand"). Generic UI
    #     words were already let through above.
    if prefs and len(lab_toks) <= 3:
        return f"the user chose {wants[0]!r}, not {lab!r}"
    return None


# ---------------------------------------------------------------- app substitution
# "youtube too switch to the other display." -> Jarvis moved SPOTIFY instead.
# A named app must never be silently swapped for a different one.
_APPS = {
    "youtube": ("youtube",),
    "spotify": ("spotify",),
    "chrome": ("chrome",), "claude": ("claude",),
    "edge": ("microsoft edge", "msedge"),
    "notepad": ("notepad",),
    "calculator": ("calculator",),
    "whatsapp": ("whatsapp",),
    "explorer": ("file explorer", "explorer", "file manager"),
    "task manager": ("task manager",),
}


def _apps_in(text: str) -> set:
    low = (text or "").lower()
    return {app for app, forms in _APPS.items() if any(f in low for f in forms)}


def check_app(window_arg: str, text: str = None) -> str:
    """Return a reason if acting on `window_arg` swaps the app the user named."""
    raw = user_text() if text is None else text
    if not raw or not window_arg:
        return None
    # "bring chrome to the front... close that": "that" is a different target
    if re.search(r"\b(close|minimi[sz]e|maximi[sz]e|move) (that|this|it)\b", raw.lower()):
        return None
    named = _apps_in(raw)
    if not named:
        return None
    targets = _apps_in(str(window_arg))
    if not targets or targets & named:
        return None
    # a SWAP is acting on another app of the same kind as the one named (Spotify ->
    # YouTube, Chrome -> Edge), or on the user's own work apps nobody asked about.
    # A different kind of app the request needs (a calculator, Notepad) is fine.
    swapped = {t for t in targets if t in _PROTECTED or any(_APP_KIND.get(t) and _APP_KIND.get(t) == _APP_KIND.get(n) for n in named)}
    if swapped:
        return (f"the user named {'/'.join(sorted(named))}; acting on {'/'.join(sorted(swapped))} instead would "
                "swap apps")
    return None


_APP_KIND = {"youtube": "media", "spotify": "media", "chrome": "browser", "edge": "browser"}
_PROTECTED = {"claude", "task manager"}  # never touched unless the user names them


# ---------------------------------------------------------------- recipient
# Live: "call mama" rang Hasham; benchmark: "send hasham hi" (no Hasham chat)
# sent "hi" to Daniel Bhai. In a messaging app, a chat the user did not name is
# never opened for them.
_MESSAGING = re.compile(r"whatsapp|telegram|messenger|signal|teams|discord|slack|instagram|skype|viber", re.I)
_UI_WORDS = {"chat", "chats", "group", "groups", "new", "archived", "search", "settings", "status", "calls",
             "communities", "channels", "starred", "unread", "contacts", "contact", "conversation", "list",
             "the", "in", "on", "with", "a", "an", "of", "to", "row", "item", "button", "box", "icon", "message",
             "messages", "type", "send", "voice", "video", "call", "menu", "back", "close", "attach", "emoji"}
_POINTING = re.compile(r"\b(him|her|them|this|that|current|same|reply)\b", re.I)
# the word after one of these is who the user means ("tell Mummy ...", "send it to the user")
# a bare "to" counts only after send/write/reply/forward ("I want to come" names no one)
_ADDRESSED = re.compile(r"\b(?:tell|message|text|call|ask)\s+(?=([^\W\d_]+))"
                        r"|\b(?:send|write|reply|forward|say)\b[^.!?]*?\bto\s+(?=([^\W\d_]+))", re.I)
_NOT_A_NAME = {"the", "a", "an", "him", "her", "them", "me", "us", "my", "our", "your", "this", "that",
               "it", "everyone", "all"}


def _names_person(text: str) -> bool:
    return any(len(w) >= 3 and w.lower() not in _NOT_A_NAME for m in _ADDRESSED.findall(text) for w in m if w)


def check_recipient(label: str, window: str, text: str = None) -> str:
    """Reason to refuse opening the chat `label` in a messaging app, or None."""
    raw = user_text() if text is None else text
    if not raw or not label or not _MESSAGING.search(str(window or "")):
        return None
    want = set(_tokens(raw))
    toks = [t for t in _tokens(label) if t not in _UI_WORDS]
    if not toks or want & set(toks):
        return None
    if _POINTING.search(raw) and not _names_person(raw):
        return None  # "send him ..." about the chat already open
    return (f"the user did not ask for {label!r}. Do NOT open or message anyone they did not name; "
            "if their contact is not in the list, tell them")


# ---------------------------------------------------------------- human checks
# "Let's confirm you are human" / CAPTCHA pages exist to keep automation out.
# Jarvis never clicks through them: the user completes them.
_HUMAN_CHECK = re.compile(
    r"(?:confirm|verify|prove|show)(?: that)? you(?:'re| are) (?:a |not a )?(?:human|robot|person)|"
    r"are you (?:a )?(?:human|robot)|captcha|recaptcha|hcaptcha|turnstile|i'?m not a robot|not a robot|"
    r"human verification|verify (?:you are|you're|that you are) human|robot check|bot check|bot protection|"
    r"security check|press (?:and|&) hold|select all (?:the )?(?:images|squares|pictures)|"
    r"checking (?:your browser|if the site connection is secure)|unusual traffic|just a moment|attention required",
    re.I)


def check_human_page(*titles) -> str:
    """Reason to stop if any of these window titles is a human-verification page, else None."""
    for t in titles:
        if t and _HUMAN_CHECK.search(str(t)):
            return ("this is a human-verification check (a CAPTCHA). Jarvis does not solve these: tell the user "
                    "to complete it themselves, then continue")
    return None
