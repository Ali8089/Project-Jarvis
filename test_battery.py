"""Independent test battery for Jarvis.

Runs complex, multi-step tasks through brain.ask and scores them on:
  * correct tool selection (did it pick the right tool?)
  * verification  (did an expect step PASS?)
  * loops         (did it repeat the same call?)
  * latency       (time to first tool call, and total)

No microphone: this exercises the reasoning + tool layer only, which is where
the "mishears / picks wrong tools / takes too long" complaints live.

Run:  python test_battery.py [--live]
  --live   actually execute tools against the real desktop (default: dry-run,
           tools are intercepted so nothing on the PC changes)
"""
import os as _os
_os.environ.setdefault("JARVIS_WEB", "0")  # simulated desktop: never start a real browser
import json
import sys
import time

from jarvis import brain, desktop, memory, recipes, reflex, safety, tools
from jarvis import latency as _latency
_latency.write = lambda *a, **k: None  # test runs stay out of the live timing log

LIVE = "--live" in sys.argv

# What each task must do. `expect_tools` = tools that MUST be called.
# `forbid` = tools that would mean it misunderstood the request.
TASKS = [
    {
        "ask": "what time is it",
        "expect_tools": ["current_time"],
        "forbid": ["list_windows", "read_window", "run_plan"],
    },
    {
        "ask": "open notepad and type hello world",
        "expect_tools": ["run_plan"],
        "forbid": ["youtube_play", "spotify_play", "browser_tabs"],
    },
    {
        "ask": "play about you on spotify",
        "expect_tools": ["spotify_play"],
        "forbid": ["youtube_play", "browser_goto", "run_browser_plan"],
    },
    {
        "ask": "play night changes on youtube",
        "expect_tools": ["youtube_play"],
        "forbid": ["spotify_play", "browser_click"],
    },
    {
        "ask": "close chrome and open notepad",
        "expect_tools": ["run_plan"],
        "forbid": ["youtube_play", "spotify_play"],
    },
    {
        "ask": "remember that my wifi password is hunter2",
        "expect_tools": ["remember"],
        "forbid": ["list_windows", "run_plan", "youtube_play"],
    },
    {
        "ask": "maximize the chrome window",
        "expect_tools": ["window_action"],
        "forbid": ["youtube_play", "spotify_play", "browser_goto"],
    },
    {
        "ask": "skip the ad",
        "expect_tools": ["skip_ad"],
        "forbid": ["spotify_play", "run_plan"],
    },
]


class Recorder:
    """Collects events, and fakes tool results in dry-run mode."""

    def __init__(self):
        self.tools_called = []
        self.events = []
        self.outputs = []
        self.t_first_tool = None
        self.t0 = None

    def on_event(self, kind, detail):
        self.events.append((kind, detail))
        if kind == "tool":
            name = detail.split(" ")[0]
            self.tools_called.append(name)
            if self.t_first_tool is None:
                self.t_first_tool = time.perf_counter()


def fake_run(name, args):
    """Dry-run tool results: plausible, and PASS for expect steps."""
    if name == "current_time":
        return "Monday, 21 December 2026, 22:55"
    if name == "run_plan":
        steps = args.get("steps", [])
        out = [f"window: {args.get('window', '?')}"]
        for i, s in enumerate(steps, 1):
            do = s.get("do")
            if do == "expect":
                out.append(f"{i}. expect {s.get('text', '')!r} -> PASS (120 ms)")
            elif do == "open":
                out.append(f"{i}. open {s.get('app', '')!r} -> opened (400 ms)")
            elif do == "close":
                out.append(f"{i}. close window -> closed (90 ms)")
            elif do == "type":
                out.append(f"{i}. type -> ok (60 ms)")
            else:
                out.append(f"{i}. {do} -> ok (80 ms)")
        return "\n".join(out)
    if name == "run_browser_plan":
        out = []
        for i, s in enumerate(args.get("steps", []), 1):
            if s.get("do") == "expect":
                out.append(f"{i}. expect {s.get('text', '')!r} -> PASS (200 ms)")
            else:
                out.append(f"{i}. {s.get('do')} -> ok (300 ms)")
        return "\n".join(out) or "(no steps)"
    if name == "spotify_play":
        return f"Playing {args.get('query', '')} on Spotify."
    if name == "youtube_play":
        return f"playing: {args.get('query', '')}"
    if name == "skip_ad":
        return "Skipped the ad."
    if name == "play_pause":
        return "Done."
    if name == "remember":
        return "remembered"
    if name == "recall":
        return "nothing relevant in memory"
    if name == "window_action":
        return f"{args.get('action')}: done"
    if name == "focus_window":
        return "Done."
    if name == "list_windows":
        return "16096  Chrome  (Chrome_WidgetWin_1)\n20228  Notepad  (Notepad)"
    if name == "read_window":
        return f"{args.get('window')}  (pid 1)\n  e1  Button  'OK'"
    if name == "open_app":
        return f"launched {args.get('app')}"
    return "ok"


def run_task(task):
    rec = Recorder()
    history = [{"role": "user", "content": task["ask"]}]

    # A dry run must not teach Jarvis anything, and must not touch the desktop.
    # Both entry points have to be stubbed: brain streams run_plan steps by
    # calling reflex.run_plan DIRECTLY, so faking tools.run alone still opened
    # real Notepad windows, pressed real keys and played real music.
    saved = []
    original_save = recipes.save
    original_run = tools.run
    original_reflex = reflex.run_plan
    original_audit = safety.audit
    original_grant = safety.grant
    original_ground = desktop.ground_foreground
    original_memory = (memory.remember_episode, memory.recall_text, recipes.lookup)

    def recording_fake(name, args):
        out = fake_run(name, args)
        rec.outputs.append((name, out))
        return out

    def fake_reflex(window, steps, partial=False):
        out = fake_run("run_plan", {"window": window, "steps": steps})
        rec.outputs.append(("run_plan", out))
        return out

    if not LIVE:
        memory.remember_episode = lambda *a, **k: None  # made-up facts stay out of memory.db
        memory.recall_text = lambda *a, **k: ""
        recipes.lookup = lambda *a, **k: None
        tools.run = recording_fake
        reflex.run_plan = fake_reflex
        recipes.save = lambda *a, **k: saved.append(a)
        safety.audit = lambda *a, **k: None  # keep audit.log clean too
        safety.grant = lambda *a, **k: None  # do not persist consent from a dry run
        desktop.ground_foreground = lambda max_nodes=30: ""  # no real screen read in a dry run
    try:
        t0 = time.perf_counter()
        rec.t0 = t0
        answer = brain.ask(history, on_event=rec.on_event, confirm=lambda p: True)
        total = time.perf_counter() - t0
    finally:
        tools.run = original_run
        reflex.run_plan = original_reflex
        recipes.save = original_save
        safety.audit = original_audit
        safety.grant = original_grant
        desktop.ground_foreground = original_ground
        memory.remember_episode, memory.recall_text, recipes.lookup = original_memory

    # A recipe replay calls _execute without emitting a "tool" event, so read
    # the tool names from the recorded outputs as well.
    called = rec.tools_called or [n for n, _ in rec.outputs]
    replayed = any(k == "recipe" for k, _ in rec.events)
    missing = [t for t in task["expect_tools"] if t not in called]
    forbidden = [t for t in task["forbid"] if t in called]
    first = (rec.t_first_tool - t0) if rec.t_first_tool else None

    # did an action tool actually prove it worked?
    verified = any(
        brain._confirmed(n, o) for n, o in rec.outputs if n in brain._ACTION_TOOLS
    )
    # did it waste time looking around?
    reads = sum(1 for n, o in rec.outputs if tools.tier_of(n) == "read")

    ok = not missing and not forbidden
    return {
        "ask": task["ask"],
        "ok": ok,
        "called": called,
        "missing": missing,
        "forbidden": forbidden,
        "answer": answer,
        "first_tool_s": first,
        "total_s": total,
        "verified": verified,
        "reads": reads,
        "replayed": replayed,
    }


def main():
    print("=" * 78)
    print(f"JARVIS TEST BATTERY  ({'LIVE - real desktop' if LIVE else 'DRY RUN - tools faked'})")
    print("=" * 78)
    results = []
    for i, task in enumerate(TASKS, 1):
        print(f"\n[{i}/{len(TASKS)}] {task['ask']}")
        try:
            r = run_task(task)
        except Exception as exc:
            print(f"   EXCEPTION: {exc!r}")
            results.append({"ask": task["ask"], "ok": False, "error": repr(exc)})
            continue
        results.append(r)
        print(f"   tools   : {r['called']}")
        if r["missing"]:
            print(f"   MISSING : {r['missing']}")
        if r["forbidden"]:
            print(f"   WRONG   : {r['forbidden']}")
        print(f"   answer  : {r['answer'][:100]}")
        ft = f"{r['first_tool_s']:.2f}s" if r["first_tool_s"] else "n/a"
        print(f"   timing  : first tool {ft} | total {r['total_s']:.2f}s | "
              f"calls {len(r['called'])} | reads {r['reads']} | verified={r['verified']}"
              f"{' | RECIPE REPLAY' if r['replayed'] else ''}")
        print(f"   -> {'PASS' if r['ok'] else 'FAIL'}")

    good = [r for r in results if r.get("ok")]
    print("\n" + "=" * 78)
    print(f"ACCURACY: {len(good)}/{len(results)} correct tool selection")
    fts = [r["first_tool_s"] for r in results if r.get("first_tool_s")]
    tots = [r["total_s"] for r in results if r.get("total_s")]
    if fts:
        print(f"first tool: median {sorted(fts)[len(fts)//2]:.2f}s  max {max(fts):.2f}s")
    if tots:
        print(f"total     : median {sorted(tots)[len(tots)//2]:.2f}s  max {max(tots):.2f}s")
    print("=" * 78)
    return 0 if len(good) == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
