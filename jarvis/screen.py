"""The laptop's screen, live, for the owner's phone (jarvis/app.py serves it: only with the app's key, over their own
private network). It only shows; what Jarvis does on the screen is asked for in the usual way."""

import ctypes
import io
import time
import zlib
from ctypes import wintypes

HOLD_S = 2.0  # a request waits this long for the picture to change


def locked() -> bool:
    """True at the sign-in screen (Windows lets no program see or use that one)."""
    user = ctypes.windll.user32
    user.OpenInputDesktop.restype = wintypes.HANDLE
    desk = user.OpenInputDesktop(0, False, 0x0100)  # DESKTOP_SWITCHDESKTOP
    if not desk:
        return True
    ok = user.SwitchDesktop(wintypes.HANDLE(desk))
    user.CloseDesktop(wintypes.HANDLE(desk))
    return not ok


def monitors() -> list:
    """(left, top, right, bottom) of each screen, the main one first."""
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)
    def one(_m, _dc, r, _p):
        found.append((r.contents.left, r.contents.top, r.contents.right, r.contents.bottom))
        return True

    ctypes.windll.user32.EnumDisplayMonitors(None, None, one, 0)
    return sorted(found, key=lambda b: (b[0], b[1]) != (0, 0))


def _picture(n: int, width: int):
    from PIL import Image, ImageDraw, ImageGrab

    boxes = monitors()
    left, top, right, bottom = boxes[n % len(boxes)]
    img = ImageGrab.grab(bbox=(left, top, right, bottom), all_screens=True)
    at = wintypes.POINT()
    if ctypes.windll.user32.GetCursorPos(ctypes.byref(at)) and left <= at.x < right and top <= at.y < bottom:
        x, y = at.x - left, at.y - top
        ImageDraw.Draw(img).polygon([(x, y), (x, y + 22), (x + 6, y + 17), (x + 15, y + 16)], fill="white", outline="black")
    if width < img.width:
        img = img.resize((width, round(img.height * width / img.width)), Image.Resampling.BILINEAR)
    return img, len(boxes)


def shot(n: int = 0, width: int = 1280, had: str = "") -> tuple:
    """(JPEG, its mark, how many screens there are), as soon as it differs from the one marked `had`; (None, had, n)
    when nothing has changed for a while."""
    width, end = max(320, min(1920, width)), time.time() + HOLD_S
    if had:
        time.sleep(0.15)  # a few pictures a second are enough to follow, and leave the laptop its speed
    while True:
        img, count = _picture(n, width)
        mark = f"{zlib.crc32(img.tobytes()):08x}"
        if mark != had:
            out = io.BytesIO()
            img.convert("RGB").save(out, "JPEG", quality=60)
            return out.getvalue(), mark, count
        if time.time() >= end:
            return None, had, count
        time.sleep(0.25)
