"""Program-style computer use (the cua_run_code tool), the way DeepSeek was trained.

The model writes a short TypeScript program against a `cua` object; cua_runtime.mjs
runs it in Node and sends every cua call back here. Each call becomes one of
Jarvis's own desktop steps (read_window, run_plan, focus_window, open_app,
see_screen) and goes through the safety check first: an action that needs the
owner's approval (send, pay, delete, an unasked close) is NOT done inside the
program - it comes back as NEEDS_APPROVAL, so the model does that one step through
run_plan, where the owner is asked. Step lists (run_plan) stay as the backup.
"""

import json
import os
import shutil
import subprocess
import threading

from . import config

_POPEN = subprocess.Popen  # tests replace subprocess.Popen to catch app launches

_RUNTIME = str(config.ROOT / "jarvis" / "cua_runtime.mjs")
_local = threading.local()


def available() -> bool:
    return shutil.which("node") is not None and os.path.isfile(_RUNTIME)


# ------------------------------------------------------------ cua calls -> Jarvis steps
def _request_text() -> str:
    from . import brain
    return getattr(brain._REQUEST, "text", "") or ""


def _step(window: str, step: dict) -> str:
    """One desktop step, safety-checked first."""
    from . import safety, tools
    args = {"window": window, "steps": [step]}
    decision, reason = safety.probe("run_plan", args, _request_text())
    if decision == "block":
        raise RuntimeError(f"BLOCKED: {reason}")
    if decision == "confirm":
        raise RuntimeError("NEEDS_APPROVAL: " + safety.plain_question("run_plan", args, reason)
                           + " Do this one step with run_plan so the user can approve it.")
    return tools.run("run_plan", args)


def _keys(key: str, modifiers) -> str:
    mods = [str(m).lower().replace("control", "ctrl").replace("meta", "win").replace("command", "win")
            for m in (modifiers or [])]
    return "+".join(mods + [str(key).lower()])


def _call(method: str, args: list):
    from . import desktop, tools, vision
    a = list(args) + [None] * 5
    win = str(a[0] or "")
    if method == "listApps":
        return [t.strip() for t in (desktop.window_titles(40) or "").split("; ") if t.strip()]
    if method == "getWindows":
        return [t for t in _call("listApps", []) if win.lower() in t.lower()]
    if method == "getAccessibilityTree":
        return tools.run("read_window", {"window": win})
    if method == "getScreenshot":
        return vision.screenshot_for_brain(win or None)
    if method == "launch":
        from . import safety
        decision, reason = safety.probe("open_app", {"app": win}, _request_text())
        if decision != "allow":
            raise RuntimeError(f"NEEDS_APPROVAL: {safety.plain_question('open_app', {'app': win}, reason)}")
        return tools.run("open_app", {"app": win})
    if method == "activate":
        return tools.run("focus_window", {"window": win})
    if method == "invoke":
        target = str(a[1] or "")
        return _step(win, {"do": "invoke", **({"id": target} if target[:1].lower() == "e" and target[1:].isdigit()
                                              else {"name": target})})
    if method == "setValue":
        target = str(a[1] or "")
        return _step(win, {"do": "set_text", "text": str(a[2] or ""),
                           **({"id": target} if target[:1].lower() == "e" and target[1:].isdigit() else {"name": target})})
    if method == "click":
        target = a[1]
        if isinstance(target, (list, tuple)) and len(target) == 2:  # a spot on the latest screenshot (0-999)
            return _step(win, {"do": "click_screen", "x": int(target[0]), "y": int(target[1])})
        return _call("invoke", [win, target])
    if method == "typeText":
        return _step(win, {"do": "type", "text": str(a[1] or "")})
    if method == "pressKey":
        return _step(win, {"do": "press", "keys": _keys(a[1], a[2])})
    if method == "scroll":  # the mouse wheel over the window: works whatever has keyboard focus
        ctrl = desktop._find_window(win) if win else None
        if win and ctrl is None:
            return f"ERROR[NOT_FOUND]: no window matching {win!r}. Try listApps."
        return desktop.wheel(ctrl, down=str(a[1] or "down").lower() != "up", notches=3 * max(1, min(10, int(a[2] or 1))))
    if method == "drag":  # a mouse path with the left button held: [x, y] pairs, 0-1000 across the window
        pts = [[int(p[0]), int(p[1])] for p in (a[1] or []) if isinstance(p, (list, tuple)) and len(p) == 2]
        if len(pts) < 2:
            raise RuntimeError("drag needs at least two [x, y] points (0-1000 across the window)")
        return _step(win, {"do": "drag", "points": pts})
    if method == "close":
        return _step(win, {"do": "close"})
    raise RuntimeError(f"cua.{method} is not available here")


# ------------------------------------------------------------ the Node runner
class _Runner:
    def __init__(self):
        node = shutil.which("node")
        # Node's permission lock: the program cannot run other programs, open files or use the network -
        # the cua object (every call checked by Jarvis) is its only way to act
        self.proc = _POPEN([node, "--permission", f"--allow-fs-read={_RUNTIME}", _RUNTIME], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
                                     cwd=str(config.WORK_DIR) if os.path.isdir(str(config.WORK_DIR)) else None,
                                     creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)

    def alive(self) -> bool:
        return self.proc.poll() is None

    def run(self, code: str, timeout: float = 120) -> str:
        from . import cancel
        timer = threading.Timer(timeout, self.proc.kill)  # a program that never ends must not hang Jarvis
        timer.start()
        try:
            self.proc.stdin.write(json.dumps({"program": code}) + "\n")
            self.proc.stdin.flush()
            while True:
                line = self.proc.stdout.readline()
                if not line:
                    return "ERROR: the program runner stopped (it ran too long or crashed)"
                msg = json.loads(line)
                if msg.get("done"):
                    text = msg.get("output") or ""
                    if msg.get("error"):
                        text += ("\n" if text else "") + f"ERROR: {msg['error']}"
                    return text or "(the program finished without output - use inspect(...) to report results)"
                if cancel.requested():
                    reply = {"rpc": msg["rpc"], "error": "stopped by the user"}
                else:
                    try:
                        reply = {"rpc": msg["rpc"], "result": _call(msg.get("method", ""), msg.get("args") or [])}
                    except Exception as exc:  # the program sees it as a thrown error, with the reason
                        reply = {"rpc": msg["rpc"], "error": str(exc)[:500]}
                self.proc.stdin.write(json.dumps(reply, default=str) + "\n")
                self.proc.stdin.flush()
        finally:
            timer.cancel()


def run_code(code: str) -> str:
    if not available():
        return "ERROR: cua_run_code needs Node.js - use run_plan steps instead"
    r = getattr(_local, "runner", None)
    if r is None or not r.alive():
        r = _local.runner = _Runner()
    out = r.run(str(code or ""))
    if out.startswith("ERROR: the program runner stopped"):
        _local.runner = None
    return out
