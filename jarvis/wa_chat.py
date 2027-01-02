"""Two-way texting with the owner, through the WhatsApp desktop app on this laptop.

The owner's second number ("Sam Robin Taylor", config.WHATSAPP_SELF) texts the
laptop's WhatsApp; each new message in that one chat is a request, run like a
spoken one, and the answer goes back in the same chat. Nothing in any other chat
is ever read as a request. Approvals are asked in the chat ("reply yes or no").

Reading needs no keyboard: WhatsApp is briefly restored off-screen (it does not
update while minimized), read, and minimized again - nothing shows, focus stays.
"""

import collections
import ctypes
import queue
import re
import threading
import time

from . import config

INBOX: "queue.Queue[str]" = queue.Queue()   # the owner's new requests, in order
_REPLIES: "queue.Queue[str]" = queue.Queue()  # answers to a pending yes/no question
_WAITING = threading.Event()                 # a yes/no question is out
_SENT = collections.deque(maxlen=60)         # what Jarvis sent: never read back as a request
_SEEN: "collections.OrderedDict[tuple, bool]" = collections.OrderedDict()
_STATE = {"primed": False, "last": 0.0, "running": False, "count": collections.deque(maxlen=60)}
POLL_SECONDS = 4.0
MAX_PER_HOUR = 30
ANSWER_WAIT = 600  # seconds to wait for "yes" / "no"

_TIME_RE = re.compile(r"^\d{1,2}:\d{2}(?:\s?[ap]\.?m\.?)?$", re.I)
_STATUS_RE = re.compile(r"^(?:\d{1,2}:\d{2}\s+)?(?:Delivered|Read|Sent|Pending|Played|Seen)$", re.I)
_MEDIA_WORDS = {"open", "download", "play", "save as...", "voice message", "forward media", "view"}


def _norm(text: str) -> str:
    return " ".join((text or "").lower().split())


# ------------------------------------------------------------------ reading
def _dfs(root, depth: int = 16, limit: int = 4000) -> list:
    """Descendants in reading order."""
    out, stack = [], [(root, 0)]
    while stack and len(out) < limit:
        node, d = stack.pop()
        if d:
            out.append(node)
        if d < depth:
            try:
                kids = node.GetChildren()
            except Exception:
                kids = []
            stack.extend((k, d + 1) for k in reversed(kids))
    return out


def parse_row(row, owner: str) -> dict:
    """One message row of the open chat -> who sent it and what it says."""
    named = [(c.ControlTypeName, (c.Name or "").strip()) for c in _dfs(row, depth=14, limit=200)]
    names = [n for _, n in named if n]
    outgoing = any(_STATUS_RE.match(n) for n in names) or "You:" in names
    times = [n for n in names if _TIME_RE.match(n)]
    skip = {owner, owner + ":", "You:", "Forwarded", "Edited", "Pinned"}
    texts = [n for t, n in named if t == "TextControl" and n and n not in skip and not _TIME_RE.match(n)]
    return {
        "incoming": not outgoing,
        "text": " ".join(texts).strip(),
        "time": times[-1] if times else "",
        "forwarded": "Forwarded" in names,
        "media": any(t == "ButtonControl" and n.lower() in _MEDIA_WORDS for t, n in named),
        "call": any(re.match(r"^(?:Voice|Video) call\b", n) for n in names),
    }


def chat_rows(w) -> list:
    """The message rows of the open chat (unnamed list items), oldest first."""
    from . import whatsapp
    box = whatsapp._find(w, lambda c: c.ControlTypeName == "EditControl" and (c.Name or "").startswith("Type a message"),
                         depth=80)
    if box is None:
        return []
    rows, seen = [], set()
    for c in _dfs(w, depth=40, limit=6000):
        if c.ControlTypeName != "DataItemControl" or (c.Name or ""):
            continue
        try:
            rid = tuple(c.GetRuntimeId())
        except Exception:
            rid = None
        if rid and rid in seen:
            continue  # the tree sometimes lists the same row twice: one message, one request
        if rid:
            seen.add(rid)
        rows.append(c)
    return rows


def new_messages(rows: list, owner: str) -> list:
    """Incoming messages not handled yet (each row once), oldest first. The first look
    only marks what is already there: old messages are never run as requests."""
    out, counts = [], collections.Counter()
    for row in rows:
        m = row if isinstance(row, dict) else parse_row(row, owner)
        if not m["incoming"] or m["call"] or not (m["text"] or m["media"]):
            continue
        key = (m["time"], m["text"])
        counts[key] += 1
        sig = key + (counts[key],)
        if sig in _SEEN:
            continue
        _SEEN[sig] = True
        while len(_SEEN) > 500:
            _SEEN.popitem(last=False)
        if _STATE["primed"]:
            out.append(m)
    _STATE["primed"] = True
    return out


def check_once() -> list:
    """Look at the owner's chat once; queue new requests (or the answer to a question)."""
    from . import whatsapp
    try:
        out = _check_once()
        _STATE["stale"] = 0
        return out
    except Exception as exc:
        if not whatsapp.stale_error(exc):
            raise
        _STATE["stale"] = _STATE.get("stale", 0) + 1
        whatsapp.reset_uia()  # accessibility went stale in this process: fresh client, read again next time
        if _STATE["stale"] == 3:
            print("  [whatsapp] reading the chat keeps failing - resetting the connection to WhatsApp")
        return []


def _check_once() -> list:
    from . import desktop, whatsapp
    owner = whatsapp.owner()
    if not owner or whatsapp._under_test():
        return []
    w = whatsapp.find_window()
    if w is None:
        return []
    with whatsapp.LOCK:
        if whatsapp.watch_control(w) == "user":
            return []  # the user has WhatsApp: Jarvis does not read or touch it
        if not whatsapp.park(w):
            return []
        if _norm(whatsapp.current_chat(w)) != _norm(owner):
            with whatsapp._Hidden(w):
                whatsapp.open_chat(owner)
        rows = chat_rows(w)
        found = new_messages(rows, owner)
    return route(found)


_YESNO_RE = re.compile(r"^\W*(?:yes|yeah|yep|yup|sure|ok|okay|go ahead|do it|approved?|confirm(?:ed)?|no|nope|nah|"
                       r"don'?t|do not|cancel|stop|never|not now|wait)\b", re.I)


def _answers_question(text: str) -> bool:
    """Is this message an answer to the yes/no question that is out?"""
    return bool(_YESNO_RE.match(text or "")) and len((text or "").split()) <= 12


def route(found: list) -> list:
    """New incoming messages -> the answer to a pending question, or new requests.
    Jarvis's own words are never taken as a request."""
    fresh = []
    for m in found:
        if _norm(m["text"]) in _SENT:
            continue  # Jarvis's own words, never a request
        fresh.append(m)
        if _WAITING.is_set() and _answers_question(m["text"]):
            _REPLIES.put(m["text"])
        else:
            INBOX.put(m)  # anything else while a question is out ("what's the status?") is conversation
    return fresh


# ------------------------------------------------------------------ talking back
def send(text: str) -> str:
    from . import safety, whatsapp
    text = (text or "").strip() or "Done."
    _SENT.append(_norm(text))
    out = whatsapp.run({"action": "message", "to": "me", "text": text})
    safety.audit("whatsapp", {"action": "message", "to": "me", "text": text}, "allow", out)
    return out


def ask_owner(question: str) -> bool:
    """An approval asked in the chat; only the owner's next message answers it."""
    from . import voice
    while not _REPLIES.empty():
        _REPLIES.get_nowait()
    _WAITING.set()
    try:
        out = send(f"{question} Reply yes or no.")
        if out.startswith(("ERROR", "queued")):
            return False  # the owner never saw the question: never wait for an answer to it
        try:
            answer = _REPLIES.get(timeout=ANSWER_WAIT)
        except queue.Empty:
            send("No answer, so I didn't do it.")
            return False
    finally:
        _WAITING.clear()
    return voice._is_yes(answer)


JOB = {"thread": None, "started": 0.0, "steps": 0, "last": "", "text": "",
       "recent": collections.deque(maxlen=8)}  # a work-mode job from the chat


def _llm(prompt: str, max_tokens: int = 160) -> str:
    """One short, plain model answer (no tools) for a natural chat reply; '' if none answers."""
    from openai import OpenAI
    from . import router
    for p in router.providers():
        try:
            client = OpenAI(api_key=p["key"], base_url=p["base"], timeout=15, max_retries=0)
            r = client.chat.completions.create(model=p["model"], max_tokens=max_tokens,
                                               messages=[{"role": "user", "content": prompt}], **p.get("extra", {}))
            text = (r.choices[0].message.content or "").strip()
            if text:
                return text
        except Exception:
            continue
    return ""


_VOICE = ("You are Jarvis, the owner's assistant, texting them on WhatsApp from their laptop. Write the way a "
          "capable person texts: short, warm, specific, no stock phrases, no instructions on what to text back.")


def _say(situation: str, fallback: str) -> str:
    text = _llm(f"{_VOICE}\n{situation}\nWrite only the text message, one or two short sentences.")
    return text.strip().strip('"') or fallback


def _side_talk(text: str) -> dict:
    """A message that arrives while a job runs: progress, stop, a request for afterwards, or chat."""
    import json
    mins = max(1, int((time.time() - JOB["started"]) / 60))
    steps = "; ".join(JOB["recent"]) or "just started"
    prompt = (f"{_VOICE}\nYou are in the middle of a job for them: \"{JOB['text'][:200]}\" - running {mins} min, "
              f"{JOB['steps']} steps so far. Latest steps (tool calls): {steps[:900]}\n"
              f"Their new message: \"{text[:300]}\"\n"
              "Decide what they want: \"status\" (how it is going), \"stop\" (stop the job), \"later\" (a new request "
              "to do after this job), or \"chat\" (anything else). For status, say concretely what is done and what "
              "is being done now, from the steps. For later, say you'll get to it right after. "
              'Reply ONLY with JSON: {"action": "status|stop|later|chat", "reply": "the text message"}')
    raw = _llm(prompt, max_tokens=220)
    try:
        out = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
        if out.get("action") in ("status", "stop", "later", "chat") and out.get("reply"):
            return out
    except (ValueError, TypeError):
        pass
    if _STOP_RE.match(text):
        return {"action": "stop", "reply": "Okay, stopping it."}
    if _PROGRESS_RE.search(text):
        return {"action": "status", "reply": _status()}
    return {"action": "later", "reply": "Got it - I'll do that as soon as I finish this one."}
_HELD: list = []  # requests that arrived while a job was running
_PROGRESS_RE = re.compile(r"\b(?:how'?s it going|how is it going|status|progress|are you done|done yet|how far|any update|update\?)\b", re.I)
_STOP_RE = re.compile(r"^\W*(?:stop|cancel|abort|stop it|cancel it|stop the job|cancel the job)\W*$", re.I)
FIRST_WAIT = 20  # seconds a work job may take before the chat gets "working on it"


def busy() -> bool:
    t = JOB["thread"]
    return bool(t and t.is_alive())


def _status() -> str:
    mins = max(1, int((time.time() - JOB["started"]) / 60))
    last = f" Last step: {JOB['last']}." if JOB["last"] else ""
    return f"Still working on \"{JOB['text'][:60]}\" ({mins} min, {JOB['steps']} steps so far).{last}"


def _run_job(history: list, on_event) -> None:
    """The work itself (its own thread in work mode): answer, then send every file it made."""
    from . import brain, desktop, docbuilder, web

    def events(kind, detail):
        if kind == "tool":
            JOB["steps"] += 1
            JOB["last"] = detail.splitlines()[0][:80]
            JOB["recent"].append(detail.splitlines()[0][:110])
        if on_event:
            on_event(kind, detail)

    desktop.init_thread()
    try:
        answer = brain.ask(history, on_event=events, confirm=ask_owner, voice=False)
    except Exception as exc:
        answer = f"Sorry, something went wrong: {str(exc)[:120]}"
    web.release()  # Ego's control goes back to the owner between requests
    history.append({"role": "assistant", "content": answer})
    del history[:-24]
    JOB["answer"] = send(answer)
    import os
    from . import safety, whatsapp
    for path in docbuilder.take_made():
        if os.path.normcase(os.path.abspath(path)) in whatsapp.SENT_PATHS or not os.path.isfile(path):
            continue  # already sent during the job, or replaced by a newer version
        args = {"action": "file", "to": "me", "path": path}
        out = whatsapp.run(args)
        safety.audit("whatsapp", args, "allow", out)


def handle(m: dict, history: list, on_event=None) -> str:
    """Run one request from the chat and answer it there."""
    from . import cancel, voice
    from . import mode as jmode
    now = time.time()
    recent = [t for t in _STATE["count"] if now - t < 3600]
    if len(recent) >= MAX_PER_HOUR:
        return send("That's a lot of requests this hour - I'll take more in a while.")
    _STATE["count"].append(now)
    if m.get("forwarded"):
        return send("I don't run forwarded messages. Type the request yourself.")
    text = (m.get("text") or "").strip()
    if not text:
        return send("I can only read text messages for now.")
    if busy():
        talk = _side_talk(text)
        if talk["action"] == "stop":
            cancel.request()
        elif talk["action"] == "later":
            _HELD.append(m)
        return send(talk["reply"])
    skill = jmode.skill_asked(text)
    if skill and len(skill[1].split()) < 2:
        return send(jmode.set_skill(skill[0]))
    mode = voice._mode_request(voice._core(text.lower().strip(" ?.!,")))
    if mode in ("work", "fast"):
        jmode.set_session(mode)
        if mode == "work":
            return send(_say("They just switched you to work mode (slower, careful work: research, documents, "
                             "long jobs). Acknowledge it.", "Work mode's on - send me the job."))
        return send(_say("They switched you back to fast mode (quick everyday tasks). Acknowledge it.",
                         "Back to fast mode."))
    if mode == "work+task":
        jmode.set_session("work")
    cancel.clear()
    history.append({"role": "user", "content": text})
    JOB.update(started=time.time(), steps=0, last="", text=text, answer="")
    from . import whatsapp
    whatsapp.SENT_PATHS.clear()
    if not jmode.is_work():
        _run_job(history, on_event)  # everyday requests: answered straight away
        return JOB["answer"]
    t = threading.Thread(target=_run_job, args=(history, on_event), name="chat-job", daemon=True)
    JOB["thread"] = t
    t.start()
    t.join(FIRST_WAIT)
    if t.is_alive():
        return send(_say(f"They asked: \"{text[:200]}\". You've started on it and it will take a few minutes. "
                         "Tell them you're on it and will send the result here when it's done.",
                         "On it - I'll send it here as soon as it's ready."))
    return JOB["answer"]


def next_request():
    """The next request to run: one held back during a job first, then new ones."""
    if busy():
        try:
            m = INBOX.get_nowait()  # status / stop / hold, answered at once
        except queue.Empty:
            return None
        return m
    if _HELD:
        return _HELD.pop(0)
    try:
        return INBOX.get_nowait()
    except queue.Empty:
        return None


def _watch(stop: threading.Event) -> None:
    from . import desktop
    desktop.init_thread()
    from . import whatsapp
    whatsapp.recover()  # a previous run stopped while WhatsApp was parked
    last_read = 0.0
    while not stop.is_set():
        try:
            if time.time() - last_read >= POLL_SECONDS:
                last_read = time.time()
                for m in check_once():
                    print(f"  [whatsapp {time.strftime('%H:%M:%S')}] you> {m['text'][:120]}")
            else:
                w = whatsapp.find_window()
                if w is not None:
                    with whatsapp.LOCK:
                        whatsapp.watch_control(w)  # notice the user taking WhatsApp within a second
        except Exception as exc:
            print(f"  [whatsapp] could not read the chat: {str(exc)[:120]}")
        stop.wait(1.0)
    _leave()
    _STATE["running"] = False


def _leave() -> None:
    """Jarvis is stopping: WhatsApp goes back where the user had it."""
    from . import desktop, whatsapp
    try:
        w = whatsapp.find_window()
        if w is not None and whatsapp.PARK["parked"] and not whatsapp.PARK["user"]:
            saved = whatsapp.PARK["placement"] or {}
            whatsapp.unpark(w, minimize=saved.get("showCmd") in (2, 6, 7))
    except Exception:
        pass


def start() -> threading.Event:
    """Start watching the owner's chat in the background; set the returned event to stop."""
    stop = threading.Event()
    if config.WHATSAPP_SELF and not _STATE["running"]:
        _STATE["running"] = True
        threading.Thread(target=_watch, args=(stop,), daemon=True).start()
    return stop


def main() -> None:
    """Chat-only Jarvis (no microphone): python -m jarvis.wa_chat"""
    from . import desktop
    desktop.init_thread()
    start()
    print(f"Jarvis is reading your WhatsApp chat with {config.WHATSAPP_SELF!r}. Ctrl+C to stop.")
    history: list = []
    import atexit
    atexit.register(_leave)
    from . import wa_call
    while True:
        m = None if wa_call.ON.is_set() else next_request()  # one conversation at a time
        if m is None:
            time.sleep(0.5)
            continue
        print(f"  [whatsapp {time.strftime('%H:%M:%S')}] working on: {m['text'][:120]}")
        print(f"  [whatsapp {time.strftime('%H:%M:%S')}] {handle(m, history)[:160]}")


if __name__ == "__main__":
    main()
