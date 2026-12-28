"""Desktop self-test — runs inside the isolated child session.

Exercises the REAL Windows UI Automation path (not the virtual desktop):
launch Notepad, snapshot timing, type + expect, Calculator 7x8 plan, close.
Writes a report to tmp/selftest_desktop.txt.
"""
import time
import traceback

from jarvis import desktop, reflex


def main():
    def timed(label, fn):
        t = time.perf_counter()
        try:
            out = fn()
        except Exception as exc:
            out = f"EXCEPTION {exc!r}"
        dt = time.perf_counter() - t
        line = f"[{label}] {dt:.2f}s -> {str(out)[:160].replace(chr(10), ' | ')}"
        print(line, flush=True)
        return out, dt

    print("desktop selftest start", flush=True)
    timed("open notepad", lambda: desktop.open_app("notepad.exe"))
    time.sleep(0.8)
    w = desktop._find_window("Notepad")
    print("notepad window:", bool(w), getattr(w, "Name", None), flush=True)

    if w is not None:
        desktop.invalidate()
        t = time.perf_counter()
        e = desktop.collect_ctrl(w, 300, fresh=True)
        t_fresh = time.perf_counter() - t
        t = time.perf_counter()
        e2 = desktop.collect_ctrl(w, 300)
        t_cached = time.perf_counter() - t
        print(f"snapshot fresh {t_fresh:.3f}s ({len(e)} entries), cached {t_cached:.4f}s", flush=True)
        plan = [{"do": "type", "text": "hello jarvis"}, {"do": "expect", "text": "hello jarvis"}]
        timed("run_plan notepad type+expect", lambda: reflex.run_plan("Notepad", plan))

    timed("open calc", lambda: desktop.open_app("calc.exe"))
    time.sleep(1.2)
    cw = desktop._find_window("Calculator")
    print("calc window:", bool(cw), getattr(cw, "Name", None), flush=True)
    if cw is not None:
        names = [e[2] for e in desktop.collect_ctrl(cw, 80, fresh=True) if e[2]]
        print("calc controls sample:", names[:12], flush=True)
        plan = [
            {"do": "invoke", "name": "Seven"},
            {"do": "invoke", "name": "Multiply by"},
            {"do": "invoke", "name": "Eight"},
            {"do": "invoke", "name": "Equals"},
            {"do": "expect", "text": "Display is 56"},
        ]
        timed("run_plan calc 7x8", lambda: reflex.run_plan("Calculator", plan))

    timed("close notepad", lambda: reflex.run_plan("Notepad", [{"do": "close"}]))
    timed("close calc", lambda: reflex.run_plan("Calculator", [{"do": "close"}]))
    print("desktop selftest DONE", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
