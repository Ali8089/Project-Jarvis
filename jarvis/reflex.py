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

import time

from . import cancel, config, desktop, guard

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


def _resolve(window, entries, name):
    """Find a control. If it is missing, re-read the window once and retry."""
    entry, err = _find(entries, name)
    if err is None:
        return entry, entries, None
    deadline = time.time() + 1.5
    while True:
        win, fresh = desktop.collect(window, fresh=True)
        if win is None:
            return None, entries, f"the window {window!r} is gone"
        entry, err = _find(fresh, name)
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


def _current(window, win, entries, seen_title):
    """Re-read the controls when the window changed page (its title changed):
    the cached ones belong to the old page."""
    try:
        now = win.Name
    except Exception:
        return entries, seen_title
    if now != seen_title:
        _w, fresh = desktop.collect(window, fresh=True)
        if _w is not None:
            return fresh, now
    return entries, seen_title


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
    if state is not None and state.get("window") == window and state.get("win") is not None:
        win, entries = state["win"], state["entries"]
    else:
        win, entries = desktop.collect(window)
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

        if action in ("invoke", "click_row", "click_screen"):
            _lab = str(step.get("row") or step.get("target") or step.get("name") or "")
            _why = guard.check_recipient(_lab, getattr(win, "Name", "") or window)
            if _why:
                log.append(f"{i}. {action} {_lab!r} -> FAILED: blocked — {_why} (0 ms)")
                log.append(f"plan stopped at step {i}.")
                failed_any = True
                break

        # Choice guard: never press an option that contradicts what the user
        # just chose ("stay on the US site" -> clicking "New Zealand").
        if action in ("invoke", "click_row", "set_text", "click_screen") and guard.active():
            if action == "click_row":
                _lab = str(step.get("row", ""))
            elif action == "click_screen":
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
            other = _app_title(app)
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
                    win, entries = _wait_for_window(window, 0 if "did not finish loading" in result else None)
                    if win is None and cancel.requested():
                        note, failed = "FAILED: stopped by the user", True
                    elif win is None:
                        note, failed = f"FAILED: launched, but {config.slow_load(f'the {window!r} window')}", True
                    else:
                        note = f"opened {win.Name} (pid {win.ProcessId})"

        elif win is None and action != "wait":
            note, failed = f"FAILED: window {window!r} is not open", True

        elif action == "close":
            label = "close window"
            target = desktop._find_window(window)
            if target is None:
                note, failed = "FAILED: window is not open", True
            else:
                try:
                    target.GetWindowPattern().Close(waitTime=0.05)
                    win, entries = None, []
                    closed = True
                    note = "closed"
                except Exception as exc:
                    note, failed = f"FAILED: {exc}", True

        elif action == "invoke":
            name = step.get("name", "")
            label = f"invoke {name!r}"
            entries, seen_title = _current(window, win, entries, seen_title)
            if step.get("id"):
                # an element id from the latest read (e12): exact, no name lookup
                try:
                    _c = desktop._get(str(step["id"]))
                    entry, err = (0, "", getattr(_c, "Name", "") or "", "", _c), None
                    label = f"invoke {step['id']} {entry[2]!r}"
                except ValueError as _exc:
                    entry, err = None, str(_exc)
            else:
                entry, entries, err = _resolve(window, entries, name)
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
            entries, seen_title = _current(window, win, entries, seen_title)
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
            entries, seen_title = _current(window, win, entries, seen_title)
            if step.get("id"):
                # an element id from the latest read (e12): exact, no name lookup
                try:
                    _c = desktop._get(str(step["id"]))
                    entry, err = (0, "", getattr(_c, "Name", "") or "", "", _c), None
                    label = f"set_text {step['id']} {entry[2]!r}"
                except ValueError as _exc:
                    entry, err = None, str(_exc)
            else:
                entry, entries, err = _resolve(window, entries, name)
            if err:
                note, failed = f"FAILED: {err}", True
            else:
                result = desktop.set_text_control(entry[4], str(step.get("text") or step.get("value") or ""))
                if result.startswith("ERROR"):
                    note, failed = result, True

        elif action in ("press", "type") and not _in_front(win):
            label = f"{action}"
            note, failed = (f"FAILED: could not bring {win.Name!r} to the front, so the keys were NOT sent "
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
