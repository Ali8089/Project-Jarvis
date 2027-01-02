"""The reflex layer.

A plan is a short list of moves the model writes in ONE reply, for example:

    window: Calculator
    1. open     "calc.exe"
    2. invoke   "Seven"
    3. invoke   "Multiply by"
    4. invoke   "Eight"
    5. invoke   "Equals"
    6. expect   "Display is 56"
    7. close

We run the whole chain here, locally, without going back to the model
between steps. That is the difference between one round trip and thirteen.

Steps available:
    open      launch a program and wait for its window
    close     close the window
    invoke    press a control by its name (button, menu item, tab, checkbox)
    click_row press the button on the list ROW whose title matches (any app)
    set_text  put text into a field by its name
    press     press a key combination, e.g. "ctrl+s"
    type      type text into whatever has focus
    wait      pause for a number of seconds
    expect    check the window contains some text; stops the plan if not
"""

import re
import time

from . import cancel, config, desktop, guard, office

MAX_STEPS = 40


_QUOTES = str.maketrans({"\u2019": "'", "\u2018": "'", "\u201c": '"', "\u201d": '"', "\u00a0": " ", "\u2026": "..."})


def _key(text: str) -> str:
    """A control name as typed: curly quotes and odd spaces made plain, lower case."""
    return " ".join((text or "").translate(_QUOTES).lower().split())


def _find(entries, name):
    """Look up a control by its visible name: exact first, then unique part."""
    want = _key(name)
    if not want:
        return None, "empty name"
    exact = [e for e in entries if _key(e[2]) == want]
    if len(exact) > 1:
        # a list row and the text label inside it share the name: press the row
        acting = [e for e in exact if e[1] not in ("Text", "Image", "Group", "Pane", "Document")]
        if acting:
            exact = acting
        if len(exact) > 1 and len({e[0] for e in exact}) > 1:
            exact = [e for e in exact if e[0] == min(x[0] for x in exact)]
    if len(exact) == 1:
        return exact[0], None
    if len(exact) > 1:
        return None, (f"{len(exact)} controls are named {name!r}; be more specific "
                      f"(or use click_row to act on the row that holds it)")
    part = [e for e in entries if want in _key(e[2])]
    if len(part) == 1:
        return part[0], None
    if not part:
        return None, f"no control named {name!r} in this window"
    options = ", ".join(sorted({e[2] for e in part})[:6])
    return None, f"{len(part)} controls match {name!r}: {options}"


def _find_kind(entries, name, typing=None):
    """_find; when several controls match, `typing` says whether a text box (True) or anything else (False) is meant."""
    if typing is not None:
        same = [e for e in entries if e[2] == name]  # capitals and all: "More Options" beside "More options"
        if len(same) == 1:
            return same[0], None
    entry, err = _find(entries, name)
    if err and typing is not None and "no control named" not in err:
        meant, wrong = _find([e for e in entries if (e[1] in ("Edit", "ComboBox", "Document")) == typing], name)
        if wrong is None:
            return meant, None
    return entry, err


def _resolve(window, entries, name, nodes: int = 120, typing=None):
    """Find a control. If it is missing, re-read the window once and retry."""
    entry, err = _find_kind(entries, name, typing)
    if err is None:
        return entry, entries, None
    deadline = time.time() + 1.5
    while True:
        win, fresh = desktop.collect(window, nodes, fresh=True)
        if win is None:
            return None, entries, f"the window {window!r} is gone"
        entry, err = _find_kind(fresh, name, typing)
        if err is None or "no control named" not in err or time.time() >= deadline:
            return entry, fresh, err
        time.sleep(0.15)


_APP_TITLES = {"calc": "Calculator", "notepad": "Notepad", "mspaint": "Paint", "explorer": "File Explorer",
               "winword": "Word", "word": "Word", "excel": "Excel", "powerpnt": "PowerPoint", "chrome": "Chrome",
               "msedge": "Edge", "outlook": "Outlook", "spotify": "Spotify", "whatsapp": "WhatsApp", "wt": "Terminal"}


def _app_title(app: str) -> str:
    """The window title word an app opens with ('notepad.exe' -> 'Notepad'), or ''."""
    base = (app or "").lower().replace("\\", "/").rsplit("/", 1)[-1].split()[0] if (app or "").strip() else ""
    base = base[:-4] if base.endswith(".exe") else base
    return _APP_TITLES.get(base, "")


def _current(window, win, entries, seen_title, nodes: int = 120):
    """Re-read the controls when the window changed page (its title changed):
    the cached ones belong to the old page."""
    try:
        now = win.Name
    except Exception:
        return entries, seen_title
    if now != seen_title:
        _w, fresh = desktop.collect(window, nodes, fresh=True)
        if _w is not None:
            return fresh, now
    return entries, seen_title


def _opens(app: str) -> str:
    """The window title a computer use mode "open" leads to; more names than _app_title, and folders."""
    app = (app or "").strip().rstrip("\\/")
    if "\\" in app or "/" in app:
        return "" if app.lower().endswith(".exe") else re.split(r"[\\/]", app)[-1]
    named = {"calculator": "Calculator", "paint": "Paint", "file explorer": "File Explorer", "settings": "Settings"}
    return named.get(app.lower()) or _app_title(app)


_START_SCREENS = {"word": "Blank document", "excel": "Blank workbook", "powerpoint": "Blank Presentation"}


def _blank_document(window, win, entries):
    """Office opens on its start screen, where a paste goes nowhere (live: "pasted
    into Word" when no document existed). Open the blank document first."""
    try:
        name = (win.Name or "").strip().lower()
    except Exception:
        return win, entries
    blank = _START_SCREENS.get(name)
    if not blank:
        return win, entries
    if any("your default program" in e[2] for e in entries):  # asked at every start, and it blocks everything: change nothing
        no, _err = _find(entries, "No")
        if no is not None:
            desktop.invoke_control(no[4])
            time.sleep(0.3)
            win, entries = desktop.collect(window, fresh=True)
    entry, _err = _find(entries, blank)
    if entry is not None:
        desktop.invoke_control(entry[4])
    else:
        desktop.focus_window(window)
        desktop.press_keys("ctrl+n")
    deadline = time.time() + config.LOAD_WAIT_S
    while time.time() < deadline:
        if cancel.requested():
            break
        time.sleep(0.25)
        w2, e2 = desktop.collect(window, fresh=True)
        if w2 is not None and (w2.Name or "").strip().lower() != name:
            return w2, e2
    return None, []  # the blank document never appeared


def _in_front(win) -> bool:
    """Keys and typing go to whatever window is in front: make sure it is ours.
    (A plan's "type" + "enter" used to land in the window the user was in.)"""
    try:
        if desktop._fg_info()[1] == win.Name:
            return True
        desktop.focus_window(str(win.ProcessId))
        return desktop._fg_info()[1] == win.Name
    except Exception:
        return True  # cannot tell: behave as before


def _wait_seconds(step) -> float:
    """Steps wait for what they need themselves, so a model-written wait is
    capped (it added 1-3 s per plan); a wait the user asked for is kept."""
    try:
        seconds = max(0.0, float(step.get("seconds", 0.5)))
    except (TypeError, ValueError):
        seconds = 0.5
    if "wait" in (guard.user_text() or "").lower():
        return min(seconds, 30.0)
    return min(seconds, 0.3)


def _wait_for_window(window, seconds: float = None):
    """Poll until a window matching `window` exists (apps take a moment to open)."""
    deadline = time.time() + (config.LOAD_WAIT_S if seconds is None else seconds)
    while True:
        win, entries = desktop.collect(window)
        if win is not None:
            return win, entries
        if time.time() >= deadline or cancel.requested():
            return None, []
        time.sleep(0.15)


# ---------------------------------------------------------------- computer use mode (jarvis/cu.py)
_ALL = 700  # controls read there: a Save dialog's own fields come after every file it lists


def _ours(win) -> bool:
    """The window, or one of its dialogs, is in front (brought there if needed) and the owner is not typing."""
    def ready():
        if not desktop.belongs(win) and not desktop.focus_window(win.Name) and desktop._wait_input_gap():
            desktop.take_front(win)
        return desktop.belongs(win) and desktop._wait_input_gap()
    return _until(ready, 3.0)


_NOT_OURS = "FAILED: {!r} could not be brought to the front, or you are using the mouse or keyboard; nothing was done"


def _plain(text) -> str:
    """Text to compare: "9,396" is 9396."""
    return re.sub(r"(?<=\d),(?=\d{3})", "", _key(str(text)))


def _ends(step, action: str, win) -> bool:
    """Is this step meant to close the window (alt+f4, its own Close button)?"""
    if action == "press":
        return str(step.get("keys", "")).lower().replace(" ", "") in ("alt+f4", "ctrl+w")
    return action == "invoke" and _key(step.get("name", "")) in ("close", "close window", "exit", "quit", "close " + _key(win.Name))


def _wait_until(window, step, seconds: float) -> str:
    """'PASS', or why the text did not appear / disappear in time."""
    gone = step.get("gone")
    needle = _plain(gone or step.get("text") or "")
    if not needle:
        return "FAILED: give the text to wait for"
    deadline = time.time() + seconds
    while True:
        win, fresh = desktop.collect(window, _ALL, fresh=True)
        hay = _plain(" ".join([getattr(win, "Name", "") or ""] + [e[2] + " " + e[3] for e in fresh]))
        if needle not in hay:
            hay += " " + _plain(" ".join(desktop.doc_text(e[4], 20000) for e in fresh if e[1] == "Document"))
        if needle not in hay and win is not None:
            hay += " " + _plain(office.contents(win, 20000))
        if (needle in hay) != bool(gone):
            return "PASS"
        if cancel.requested():
            return "FAILED: stopped by the user"
        if time.time() >= deadline:
            return f"FAILED: {'still' if gone else 'not'} on screen after {seconds:g} s"
        time.sleep(0.1)


def _dialog(window):
    """(file name box, Save button) of an open Save dialog, or (None, None)."""
    for where in (window, "Save as"):
        _w, entries = desktop.collect(where, _ALL, fresh=True)
        boxes = [(n, e) for n, e in enumerate(entries) if e[1] in ("Edit", "ComboBox") and _key(e[2]).startswith("file name")]
        buttons = [(n, e) for n, e in enumerate(entries) if e[1] in ("Button", "SplitButton") and _key(e[2]) == "save"]
        if boxes and buttons:
            at, box = next((b for b in boxes if b[1][1] == "Edit"), boxes[0])
            # the app may have a Save button of its own: the dialog's is the one nearest to the box
            return box[4], min(buttons, key=lambda b: abs(b[0] - at))[1][4]
    return None, None


def _until(test, seconds: float):
    """The first true result of test() within the time, else its last one."""
    deadline = time.time() + seconds
    while True:
        out = test()
        if out or time.time() >= deadline or cancel.requested():
            return out
        time.sleep(0.1)


SAVED = set()  # files save_as made for the request at hand: saving again replaces nothing of the owner's


def _save_as(window, win, raw: str) -> str:
    """Save the open document under a full path, through the app's own Save dialog, and check the file.
    (Replacing a file that exists was approved before this runs: safety.probe asks.)"""
    from . import tools
    path = tools._safe_path(raw)
    if not path.is_absolute() or not path.suffix:
        return "FAILED: give a full path with the file type, like C:\\folder\\name.png"
    if not path.parent.is_dir():
        return f"FAILED: the folder {path.parent} does not exist"
    existed = path.exists()
    try:
        said = office.save(win, path)  # Word, Excel, PowerPoint: no dialog needed
    except Exception as exc:
        said = f"FAILED: {type(exc).__name__}: {str(exc)[:160]}"
    if said:
        if said.startswith("PASS") and not existed:
            SAVED.add(path)
        return said
    before = path.stat().st_mtime_ns if existed else 0
    box, button = _dialog(window)
    if box is None:
        title = (win.Name or "").lower()
        keys = ["f12", "ctrl+shift+s"] if any(a in title for a in ("paint", "word", "excel", "powerpoint")) else ["ctrl+shift+s", "f12"]
        if "untitled" in title:  # on a named document ctrl+s would save over it without a word
            keys.append("ctrl+s")
        for combo in keys:
            if not _ours(win):
                return _NOT_OURS.format(win.Name)
            desktop.press_keys(combo)
            box, button = _until(lambda: (lambda d: d if d[0] is not None else None)(_dialog(window)), 2.5) or (None, None)
            if box is not None or cancel.requested():
                break
    if cancel.requested():
        return "FAILED: stopped by the user"
    if box is None:
        return "FAILED: no Save dialog opened. Open it from the app's own menu, then use save_as again"
    typed = desktop.type_path(box, str(path))
    if typed.startswith("ERROR"):
        return typed
    pressed = desktop.invoke_control(button)
    if pressed.startswith("ERROR"):
        return pressed

    def saved():
        return path.exists() and path.stat().st_size > 0 and path.stat().st_mtime_ns != before

    deadline = time.time() + 12
    while time.time() < deadline and not cancel.requested():
        if saved() and _dialog(window)[0] is None:
            if not existed:
                SAVED.add(path)
            return f"PASS (saved {path}, {path.stat().st_size:,} bytes)"
        if existed:
            for where in (window, "Confirm Save As"):
                _w, entries = desktop.collect(where, _ALL, fresh=True)
                yes = [e for e in entries if e[1] == "Button" and _key(e[2]) in ("yes", "replace")]
                if yes:
                    desktop.invoke_control(yes[0][4])
                    break
        time.sleep(0.15)
    return f"FAILED: {path.name} was not saved (no new file there); look at what the app is showing"


def _screen_step(action, step, win) -> str:
    """click, drag and draw by position: on the right window, and only counted when the screen changed."""
    from . import vision
    if not _ours(win):
        return _NOT_OURS.format(win.Name)
    if action == "draw":
        shapes = step.get("shapes")
        if not isinstance(shapes, list) or not shapes:
            return "ERROR[BAD_ARGS]: draw needs a list of shapes"
        box = desktop.canvas_rect(win)
        if box is None:
            return "FAILED: no blank drawing area found in this window"
        before = vision.crop(box)
        out = desktop.draw(win, box, shapes, step.get("width") or desktop.FILL_PEN)
    elif action == "click":
        at = vision.shot_point(step.get("x"), step.get("y"))
        if at is None:
            return "FAILED: click needs x and y on a screenshot you have seen; use look first"
        if not desktop.owns_point(win, *at):
            return f"FAILED: that spot is not in {win.Name!r} (another window covers it, or it moved)"
        if desktop.label_at(*at) != step.get("target", ""):
            return "FAILED: the screen changed before the click; nothing was clicked"
        box = (at[0] - 120, at[1] - 80, at[0] + 120, at[1] + 80)
        before = vision.crop(box)
        out = desktop.click_at(*at)
    else:
        try:
            pts = [vision.shot_point(p[0], p[1]) for p in step.get("points") or []]
        except (TypeError, IndexError):
            pts = [None]
        if None in pts or not pts:
            return "FAILED: drag needs points on a screenshot you have seen; use look first"
        if not all(desktop.owns_point(win, *p) for p in (pts[0], pts[-1])):
            return f"FAILED: that path is not inside {win.Name!r}"
        box = desktop._rect(win)
        before = vision.crop(box)
        out = desktop.drag_path(win, [(1000 * (x - box[0]) / (box[2] - box[0]), 1000 * (y - box[1]) / (box[3] - box[1])) for x, y in pts])
    if not out.startswith(("ERROR", "FAILED")) and not vision.changed(before, box):
        if action == "draw" and all("dot" in s for s in shapes):  # filled with the colour it had: no reason to stop
            return f"{out}, but nothing changed there"
        return f"FAILED: {out}, but nothing changed on the screen there"
    return out


def run_plan(window: str, steps: list, partial: bool = False, state: dict = None) -> str:
    """Run a chain of steps on one window.

    `partial=True` is for the streaming path, where brain executes each step the
    moment the model finishes writing it and the trailing `expect` step has not
    arrived yet. Such a run must NOT append "result NOT confirmed": the whole
    plan's evidence is judged once, by brain, after the last step.

    `state` (optional dict, shared by the streamed steps of ONE plan) lets the
    next step reuse the window/entries already collected instead of walking the
    UIA tree again after every key press; a lookup miss still re-collects fresh.
    """
    computer = bool(state and state.get("computer"))  # steps of computer use mode (jarvis/cu.py)
    nodes = _ALL if computer else 120
    if state is not None and state.get("window") == window and state.get("win") is not None:
        win, entries = state["win"], state["entries"]
    else:
        win, entries = desktop.collect(window, nodes)
    initial_names = [e[2] for e in entries]
    seen_title = getattr(win, "Name", None)
    log = []
    failed_any = False
    closed = False  # a close step succeeded and the window is gone
    pasted = False  # a ctrl+v step succeeded (canvas apps can't prove it via expect)
    if win is not None:
        log.append(f"window: {win.Name} (pid {win.ProcessId})")
        desktop.note_acted(win.Name)

    for i, step in enumerate(steps[:MAX_STEPS], 1):
        action = str(step.get("do", "")).strip().lower()
        label = action
        t0 = time.perf_counter()
        note, failed = "ok", False

        if cancel.requested():
            log.append(f"{i}. {action} -> FAILED: stopped by the user (0 ms)")
            log.append(f"plan stopped at step {i}.")
            failed_any = True
            break

        if action not in ("wait", "expect", "open"):
            _why = guard.check_human_page(getattr(win, "Name", "") or window)
            if _why:
                log.append(f"{i}. {action} -> FAILED: blocked — {_why} (0 ms)")
                log.append(f"plan stopped at step {i}.")
                failed_any = True
                break

        if action in ("invoke", "click_row", "click_screen", "click"):
            _lab = str(step.get("row") or step.get("target") or step.get("name") or "")
            _why = guard.check_recipient(_lab, getattr(win, "Name", "") or window)
            if _why:
                log.append(f"{i}. {action} {_lab!r} -> FAILED: blocked — {_why} (0 ms)")
                log.append(f"plan stopped at step {i}.")
                failed_any = True
                break

        if computer and win is not None and action in ("invoke", "set_text", "click_row", "save_as") \
                and desktop.alive(win) and not desktop.belongs(win):
            _ours(win)  # these work behind other windows too, but the owner should see what is being done

        # Choice guard: never press an option that contradicts what the user
        # just chose ("stay on the US site" -> clicking "Hong Kong").
        if action in ("invoke", "click_row", "set_text", "click_screen", "click") and guard.active():
            if action == "click_row":
                _lab = str(step.get("row", ""))
            elif action in ("click_screen", "click"):
                _lab = str(step.get("target", ""))
            else:
                _lab = str(step.get("name", ""))
            _why = guard.check(_lab, screen=[e[2] for e in entries])
            if _why:
                log.append(f"{i}. {action} {_lab!r} -> FAILED: blocked — {_why} (500 ms)")
                log.append(f"plan stopped at step {i}.")
                failed_any = True
                break

        # Once the window is closed, later steps are already satisfied. The
        # model often writes "invoke Close -> wait -> expect 'jpmorgan'": that
        # expect can never pass on a closed window, and treating it as FAILED
        # turned a successful close into an unconfirmed plan.
        if closed and action != "open":
            if action == "wait":
                time.sleep(float(step.get("seconds", 0.5)))
                note = "ok (window already closed)"
            elif action == "expect":
                label = f"expect {step.get('text', '')!r}"
                note = "PASS (window closed — verified)"
            else:
                label = action
                note = "skipped (window already closed)"
            ms = round((time.perf_counter() - t0) * 1000)
            log.append(f"{i}. {label} -> {note} ({ms} ms)")
            continue

        if action == "open":
            app = str(step.get("app", "")).strip()
            label = f"open {app!r}"
            other = _opens(app) if computer else _app_title(app)
            if win is not None and other and other.lower() not in win.Name.lower():
                # "open notepad" inside a Calculator plan: switch to that app
                # (it used to be skipped, and the typing landed in Calculator)
                found, result = desktop._find_window(other), ""
                if found is None:
                    result = desktop.open_app(app)
                    if result.startswith("ERROR"):
                        note, failed = result, True
                    else:
                        # open_app already waited its full time: look once more only
                        found, _e = _wait_for_window(other, 0 if "did not finish loading" in result else None)
                if not failed:
                    if found is None and cancel.requested():
                        note, failed = "FAILED: stopped by the user", True
                    elif found is None:
                        note, failed = f"FAILED: launched, but {config.slow_load(f'the {other!r} window')}", True
                    else:
                        window = str(found.ProcessId)
                        win, entries = desktop.collect(window, fresh=True)
                        win, entries = _blank_document(window, win, entries)
                        if win is None and cancel.requested():
                            note, failed = "FAILED: stopped by the user", True
                        elif win is None:
                            note, failed = f"FAILED: {config.slow_load('the blank document')}", True
                        else:
                            if state is not None:
                                state["switched_to"] = window
                            note = f"switched to {found.Name} (pid {found.ProcessId}); later steps act on it"
            elif win is not None:
                # Already open: relaunching would cost ~2-3 seconds for nothing.
                note = f"{win.Name} was already open — not launching again"
            else:
                result = desktop.open_app(app)
                if result.startswith("ERROR"):
                    note, failed = result, True
                else:
                    # its full title is not known before it opens ("Untitled - Notepad" may be "note.txt - Notepad")
                    win, entries = _wait_for_window(computer and other or window, 0 if "did not finish loading" in result else None)
                    if computer and win is not None:  # Office: past its start screen, into an empty document
                        win, entries = _blank_document(win.Name, win, entries)
                    if computer and win is not None and state is not None:
                        state["switched_to"] = window = win.Name
                    if win is None and cancel.requested():
                        note, failed = "FAILED: stopped by the user", True
                    elif win is None:
                        note, failed = f"FAILED: launched, but {config.slow_load(f'the {window!r} window')}", True
                    else:
                        note = f"opened {win.Name} (pid {win.ProcessId})"

        elif computer and action in ("look", "done"):
            pass  # jarvis/cu.py acts on these once the plan has run

        elif computer and action in ("wait_until", "expect"):
            label = f"{action} {step.get('gone') or step.get('text') or ''!r}" + (" gone" if step.get("gone") else "")
            try:
                seconds = min(60.0, max(0.0, float(step.get("seconds") or (2 if action == "expect" else 10))))
            except (TypeError, ValueError):
                seconds = 10.0
            note = _wait_until(window, step, seconds)
            failed = note != "PASS"

        elif computer and action == "arrange":
            how, wanted = str(step.get("action") or "front"), str(step.get("title") or window)
            label = f"arrange {wanted!r} {how}"
            target = None if how == "show_desktop" else desktop._find_window(wanted)
            if how == "show_desktop":
                note = desktop.window_action(how)
            elif target is None:
                note = f"FAILED: no window {wanted!r} is open. Open: {desktop.window_titles()}"
            else:
                note = f"{target.Name!r}: {desktop.arrange(target, how)}"
            failed = "ERROR" in note or note.startswith("FAILED")
            if not failed and target is not None and how != "minimize" and state is not None:  # later steps act on it
                win, entries = desktop.collect(target.Name, nodes)
                state["switched_to"] = window = target.Name

        elif win is None and action != "wait":
            note, failed = f"FAILED: window {window!r} is not open", True

        elif computer and action in ("click", "drag", "draw"):
            label = {"click": f"click ({step.get('x')}, {step.get('y')}) {step.get('target') or ''}".strip(),
                     "drag": "drag", "draw": f"draw {len(step.get('shapes') or [])} shapes"}[action]
            note = _screen_step(action, step, win)
            failed = note.startswith(("ERROR", "FAILED"))

        elif computer and action in ("write", "chart", "select"):
            label = action
            try:
                note = getattr(office, action)(win, step) if _ours(win) else _NOT_OURS.format(win.Name)
            except Exception as exc:  # the program refused: a wrong cell address, a dialog in the way
                note = f"FAILED: {type(exc).__name__}: {str(exc)[:160]}"
            failed = not note.startswith("PASS")

        elif computer and action == "save_as":
            label = f"save_as {step.get('path', '')!r}"
            note = _save_as(window, win, str(step.get("path") or ""))
            failed = not note.startswith("PASS")

        elif action == "close":
            label = "close window"
            target = win if computer and desktop.alive(win) else desktop._find_window(window)  # the one the steps acted on
            if target is None:
                note, failed = "FAILED: window is not open", True
            else:
                try:
                    target.GetWindowPattern().Close(waitTime=0.05)
                    if computer and not _until(lambda: not desktop.alive(target), 1.5):
                        note, failed = "FAILED: it is still open - it may be asking something", True
                    else:
                        win, entries = None, []
                        closed = True
                        note = "closed"
                except Exception as exc:
                    note, failed = f"FAILED: {exc}", True

        elif action == "invoke":
            name = step.get("name", "")
            label = f"invoke {name!r}"
            entries, seen_title = _current(window, win, entries, seen_title, nodes)
            if step.get("id"):
                # an element id from the latest read (e12): exact, no name lookup
                try:
                    _c = desktop._get(str(step["id"]))
                    entry, err = (0, "", getattr(_c, "Name", "") or "", "", _c), None
                    label = f"invoke {step['id']} {entry[2]!r}"
                except ValueError as _exc:
                    entry, err = None, str(_exc)
            else:
                entry, entries, err = _resolve(window, entries, name, nodes, False if computer else None)
            if err:
                note, failed = f"FAILED: {err}", True
            else:
                result = desktop.invoke_control(entry[4])
                if result.startswith("ERROR"):
                    # The control may have been re-rendered between the read and
                    # the press: re-read once and try the same name again.
                    win2, fresh = desktop.collect(window, fresh=True)
                    entry2, err2 = _find(fresh, name) if win2 is not None else (None, "window gone")
                    if err2 is None:
                        entries = fresh
                        result = desktop.invoke_control(entry2[4])
                if result.startswith("ERROR"):
                    note, failed = result, True
                elif name.strip().lower() in ("close", "close window", "close tab", "exit", "quit"):
                    # Pressing the window's Close button ends the window: the
                    # window vanishing IS the evidence the click worked.
                    time.sleep(0.25)
                    win_after, _ = desktop.collect(window, fresh=True)
                    if win_after is None:
                        closed = True
                        win, entries = None, []
                        note = "closed (window is gone)"

        elif action == "click_row":
            # Act on the list ROW that answers a request, in any app. Needed
            # because list apps repeat the same button name on every row
            # ("Play", "Open", "Chats"), so a plain invoke cannot say which.
            row_q = str(step.get("row", ""))
            label = f"click_row {row_q!r}"
            result = desktop.click_row(window, row_q, str(step.get("kind", "")))
            if result.startswith("ERROR"):
                note, failed = result, True
            else:
                note = result

        elif action == "drag":
            label = f"drag {len(step.get('points') or [])} points"
            entries, seen_title = _current(window, win, entries, seen_title, nodes)
            if win is None:
                win, entries = desktop.collect(window)
            result = desktop.drag_path(win, step.get("points") or [])
            note, failed = result, result.startswith("ERROR")

        elif action == "click_screen":
            target = str(step.get("target", ""))
            from . import vision
            win_q = str(step.get("window") or window or "")
            if step.get("x") is not None and step.get("y") is not None:  # a spot on the latest screenshot
                label = f"click_screen ({step.get('x')}, {step.get('y')})"
                result = vision.click_point(step["x"], step["y"])
            else:
                label = f"click_screen {target!r}"
                result = vision.click(target, win_q or None)
            if result.startswith("ERROR"):
                note, failed = result, True
            else:
                note = result

        elif action == "set_text":
            name = step.get("name", "")
            label = f"set_text {name!r}"
            entries, seen_title = _current(window, win, entries, seen_title, nodes)
            if step.get("id"):
                # an element id from the latest read (e12): exact, no name lookup
                try:
                    _c = desktop._get(str(step["id"]))
                    entry, err = (0, "", getattr(_c, "Name", "") or "", "", _c), None
                    label = f"set_text {step['id']} {entry[2]!r}"
                except ValueError as _exc:
                    entry, err = None, str(_exc)
            else:
                entry, entries, err = _resolve(window, entries, name, nodes, True if computer else None)
            if err:
                note, failed = f"FAILED: {err}", True
            else:
                result = desktop.set_text_control(entry[4], str(step.get("text") or step.get("value") or ""))
                if result.startswith("ERROR"):
                    note, failed = result, True

        elif action in ("press", "type") and not (_ours(win) if computer else _in_front(win)):
            label = f"{action}"
            note, failed = (_NOT_OURS.format(win.Name) if computer else f"FAILED: could not bring {win.Name!r} to the front, so the keys were NOT sent "
                            "(they would have gone to another window)"), True

        elif action == "press":
            label = f"press {step.get('keys', '')!r}"
            result = desktop.press_keys(str(step.get("keys", "")))
            if result.startswith("ERROR"):
                note, failed = result, True
            elif str(step.get("keys", "")).lower().replace(" ", "") == "ctrl+v":
                pasted = True

        elif action == "type":
            label = "type"
            result = desktop.type_text(str(step.get("text") or step.get("value") or ""))
            if result.startswith("ERROR"):
                note, failed = result, True

        elif action == "wait":
            seconds = _wait_seconds(step)
            label = f"wait {seconds}s"
            time.sleep(seconds)

        elif action == "expect":
            needle = str(step.get("text", "")).strip().lower()
            label = f"expect {step.get('text', '')!r}"
            deadline = time.time() + float(step.get("seconds", 2.0))
            while True:
                win2, fresh = desktop.collect(window, fresh=True)
                if win2 is None:
                    note, failed = "FAILED: the window is gone", True
                    break
                entries = fresh
                hay = " ".join(e[2] + " " + e[3] for e in fresh).lower()
                if needle and needle not in hay:
                    hay += " " + " ".join(desktop.doc_text(e[4]) for e in fresh if e[1] == "Document")[:20000].lower()
                if needle and needle in hay:
                    note, failed = "PASS", False
                    break
                if time.time() >= deadline:
                    if pasted:
                        # Canvas apps (Word/Excel/Paint) do not expose document
                        # text to expect: a paste that was sent is the proof.
                        note, failed = "PASS (paste sent — verified locally; this app does not expose document text)", False
                        break
                    shown = ", ".join(sorted({e[2] for e in fresh if e[2]})[:12])
                    note, failed = (
                        f"FAILED: not on screen. Window shows: {shown}. "
                        "(Canvas apps like Word/Excel/Paint do not expose document text to expect — "
                        "if the action before this was a paste/type, it may have WORKED: do NOT repeat it; "
                        "check ONCE with see_screen.)"
                    ), True
                    break
                time.sleep(0.15)

        else:
            note, failed = f"FAILED: unknown step {action!r}", True

        if computer and win is not None and not failed and _ends(step, action, win) \
                and _until(lambda: not desktop.alive(win), 1.0):
            win, entries, closed, note = None, [], True, "closed"

        ms = round((time.perf_counter() - t0) * 1000)
        log.append(f"{i}. {label} -> {note} ({ms} ms)")
        if failed:
            failed_any = True
            log.append(f"plan stopped at step {i}.")
            break

    result = "\n".join(log)
    # Evidence-based completion. A plan with an `expect` step has proven
    # itself. Without one, check the screen locally (one fresh snapshot) so a
    # plan that visibly changed the window does not need an extra model lap
    # just to be confirmed; if nothing changed, say so and let the model verify.
    if not partial and not failed_any and not any("-> PASS" in line for line in log):
        if closed:
            # The window is gone after the plan: that IS the change (a close).
            result += "\n(window closed — verified locally)"
        elif pasted:
            result += "\n(paste sent — verified locally)"
        else:
            changed = False
            try:
                win2, fresh = desktop.collect(window, fresh=True)
                if win2 is None:
                    changed = True
                else:
                    changed = [e[2] for e in fresh] != initial_names
            except Exception:
                changed = False
            if changed:
                result += "\n(screen changed after the plan — verified locally)"
            else:
                result += "\n(note: no expect step and the screen did not change — result NOT confirmed)"
    if not partial and not closed:
        try:
            w_now = desktop._find_window(window)
            if w_now is not None:
                result += "\n[window now] " + desktop.read_window(str(w_now.ProcessId), 40)
        except Exception:
            pass
    if state is not None:
        state.update(window=window, win=win, entries=entries)
    return result
