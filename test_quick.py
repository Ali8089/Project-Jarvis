"""Instant quick commands: fire only on a whole known command, and stay fast.

Every side effect is stubbed; nothing real runs.  python test_quick.py
"""
import sys
import time

import _test_isolation  # noqa: F401  (never write the owner's real stores)
from jarvis import browser, desktop, voice

calls = []


def rec(name):
    def f(*a, **k):
        calls.append(f"{name}{a}")
        return "ok"
    return f


for n in ("media_key", "spotify_play", "press_keys", "shortcut", "window_action", "focus_window",
          "volume_key", "volume_mute", "open_app"):
    setattr(desktop, n, rec(n))
desktop._find_window = lambda *a, **k: None
for n in ("skip_ad", "youtube_play"):
    setattr(browser, n, rec(n))
desktop.wheel = lambda win=None, down=True, notches=3: (calls.append(f"press_keys('{'pagedown' if down else 'pageup'}',)"), "scrolled")[1]
voice._start_slow_scroll = rec("slow_scroll")
voice.stop_scrolling = lambda: True

failed = []
passed = 0
times = []


def run(said):
    calls.clear()
    t0 = time.perf_counter()
    out = voice.quick_answer(said)
    return out, (time.perf_counter() - t0) * 1000


def check(name, ok, detail=""):
    global passed
    if ok:
        passed += 1
    else:
        failed.append(f"{name}  {detail}")


# (a) sentences that must go to the model, untouched
for said in (
    "open chrome window and search for internships in new zealand",
    "open a new chrome window and go to linkedin",
    "close the tab with youtube in it",
    "close this window after you save the document",
    "minimize everything except chrome",
    "can you maximize the word window and type my essay title",
    "what time is my meeting tomorrow",
    "what's the time in new york",
    "play the second video in the list",
    "play some lofi on youtube while I study and then open notion",
    "next time remind me to buy milk",
    "skip the intro and tell me what the article says",
    "pause for a second and read me the first paragraph",
    "scroll down and click the apply button",
    "scroll down to the comments and read them",
    "turn the volume up on the youtube video only",
    "mute the zoom meeting",
    "go back to the previous page and copy the price",
    "show me the desktop version of this site",
    "bring chrome to the front and open gmail",
    "move this window to the other screen and maximize it",
    "open spotify and play my liked songs then lower the volume",
    "full screen the video",
    "open new tab and search weather",
    "can you open the window settings",
    "I said don't close the window",
    "focus on finishing my report in word",
    "switch to dark mode in chrome",
    "the next slide should be about revenue",
    "tell me the date of the jp morgan outlook release",
):
    out, _ = run(said)
    check(f"model: {said!r}", out is None and not calls, f"-> {out!r} {calls}")


# (b) + the three instant ones from (a): (said, spoken answer or its start, stubbed calls)
def instant(said, answer, expected):
    out, ms = run(said)
    times.append((ms, said))
    check(f"instant: {said!r}", out is not None and out.startswith(answer) and calls == expected,
          f"-> {out!r} {calls}")


key = lambda combo: [f"shortcut('{combo}', None)"]
for said, answer, expected in (
    ("back", "Went back.", key("alt+left")),
    ("refresh", "Refreshed.", key("ctrl+r")),
    ("new tab", "New tab open.", key("ctrl+t")),
    ("pause", "Paused.", ["media_key('play_pause',)"]),
    ("pause the music", "Paused.", ["media_key('play_pause',)"]),
    ("next song", "Next.", ["media_key('next',)"]),
    ("previous track", "Previous.", ["media_key('prev',)"]),
    ("volume up", "Volume up.", ["volume_key(5, True)"]),
    ("turn the volume down", "Volume down.", ["volume_key(5, False)"]),
    ("mute", "Muted.", ["volume_mute()"]),
    ("unmute", "Muted.", ["volume_mute()"]),
    ("open a new tab", "New tab open.", key("ctrl+t")),
    ("close this tab", "Closed the tab.", key("ctrl+w")),
    ("close the window", "Closed the window.", key("ctrl+shift+w")),
    ("go back", "Went back.", key("alt+left")),
    ("minimize", "Minimized.", ["window_action('minimize', None)"]),
    ("minimize chrome", "Minimized.", ["window_action('minimize', 'Chrome')"]),
    ("maximize the window", "Maximized.", ["window_action('maximize', None)"]),
    ("show desktop", "Done.", ["window_action('show_desktop',)"]),
    ("bring chrome to the front", "Chrome is in front.", ["focus_window('Chrome',)"]),
    ("switch to spotify", "Spotify is in front.", ["focus_window('Spotify',)"]),
    ("open notepad", "Opening notepad.", ["open_app('notepad.exe',)"]),
    ("open chrome", "Opening Chrome.", ["open_app('chrome.exe',)"]),
    ("what time is it", "It's ", []),
    ("what's the date today", "It's ", []),
    ("play despacito", "ok", ["youtube_play('despacito',)"]),
    ("play shape of you on spotify", "ok", ["spotify_play('shape of you',)"]),
    ("skip", "ok", ["skip_ad()"]),
    ("scroll down", "Scrolled down.", ["press_keys('pagedown',)"]),
    ("keep scrolling slowly", "Scrolling. Say stop.", ["slow_scroll()"]),
):
    instant(said, answer, expected)

# "stop" while scrolling (stop_scrolling is stubbed to report a running scroll)
instant("stop", "Stopped.", [])

# filler and politeness around a command changes nothing
instant("hey jarvis, can you please pause the music now", "Paused.", ["media_key('play_pause',)"])
# filler inside a song name is kept
instant("play just dance", "ok", ["youtube_play('just dance',)"])

# lead-ins and repeats of one command stay instant
instant("i said scroll down", "Scrolled down.", ["press_keys('pagedown',)"])
# (a repeat waits 0.12 s between pages on purpose, so it is not in the speed check)
out, _ms = run("scroll up, scroll up")
check("repeat: 'scroll up, scroll up'", out == "Scrolled up." and calls == ["press_keys('pageup',)"] * 2, f"{out!r} {calls}")
# a longer request that merely contains a command goes to the model
for said in ("keep scrolling until you find the price", "i love this song"):
    out, _ms = run(said)
    check(f"to the model: {said!r}", out is None and not calls, f"{out!r} {calls}")

# an early (partial-transcript) fire needs a whole command too
for said in ("mute the zoom", "full screen the video", "minimize everything"):
    check(f"no early fire: {said!r}", not voice._early_ok(said, allow_app=False))

# only one or two words that are a whole command may fire early
for said in ("pause", "volume up", "next song", "new tab"):
    check(f"early fire: {said!r}", voice._early_ok(said, allow_app=False))
for said in ("skip the intro", "close this window", "mute the zoom", "play despacito"):
    check(f"no early fire: {said!r}", not voice._early_ok(said, allow_app=False))
check("open <app> waits for the sentence end on the live path",
      voice._early_ok("open notepad") and not voice._early_ok("open notepad", allow_app=False))

# (c) speed
worst_ms, worst = max(times)
check("every instant command under 50 ms", worst_ms < 50, f"{worst!r} {worst_ms:.2f} ms")

for f in failed:
    print("FAIL", f)
print(f"{passed} passed, {len(failed)} failed; max instant {worst_ms:.2f} ms ({worst!r})")
sys.exit(1 if failed else 0)
