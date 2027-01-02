"""Screen vision — a screenshot the brain can actually look at.

DeepSeek Flash is multimodal: the same model that plans also sees images
(measured ~0.8 s for a small test image). So "can't you see the screen?" is
answered with a real look: grab the screen (or one window), send it as an
image_url to the primary provider, and return the description.

Extras:
  * a reused OpenAI client per provider (no fresh TLS handshake every call);
  * a 2 s per-window screenshot cache (cleared by desktop.invalidate());
  * locate(): two-stage zoom-in — coarse 0-1000 normalized point on the full
    screenshot, then a 320x320 native crop around it for a precise fix;
  * look(marks=True): Set-of-Mark overlay — numbered red boxes drawn from the
    window's UIA clickable rectangles; click_screen("box 14") then hits the
    exact UIA centre with zero coordinate drift;
  * click(): vision locate -> desktop.click_at, or a box number from the marks.
"""

import base64
import io
import re
import threading
import time

from . import config

_CLIENTS = {}  # (base, key) -> OpenAI client


def _providers():
    out = []
    if config.DEEPSEEK_API_KEY:
        out.append(("deepseek", config.BASE_URL, config.DEEPSEEK_API_KEY, config.MODEL,
                    {"extra_body": {"thinking": {"type": "disabled"}}}))
    if getattr(config, "OPENROUTER_API_KEY", ""):
        out.append(("openrouter", config.OPENROUTER_BASE_URL, config.OPENROUTER_API_KEY,
                    getattr(config, "VISION_MODEL", "qwen/qwen3-vl-30b-a3b-instruct"),
                    {"extra_body": {"reasoning": {"enabled": False}}}))
    return out


def _client(base: str, key: str):
    """One OpenAI client per provider, kept for the session."""
    c = _CLIENTS.get((base, key))
    if c is None:
        from openai import OpenAI

        c = OpenAI(api_key=key, base_url=base, timeout=25, max_retries=0)
        _CLIENTS[(base, key)] = c
    return c


def _ask(image_url: str, question: str, max_tokens: int = 350) -> str:
    """Send one image + question to the first provider that answers with text."""
    last = "no vision provider configured"
    for name, base, key, model, extra in _providers():
        t0 = time.perf_counter()
        try:
            r = _client(base, key).chat.completions.create(
                model=model,
                max_tokens=max_tokens,
                messages=[{"role": "user", "content": [
                    {"type": "text", "text": question},
                    {"type": "image_url", "image_url": {"url": image_url}},
                ]}],
                **extra,
            )
            text = (r.choices[0].message.content or "").strip()
            if text:
                print(f"  [vision] {name} {model} {time.perf_counter() - t0:.2f}s")
                return text
            last = f"{name}: empty reply"
        except Exception as exc:  # noqa: BLE001
            last = f"{name}: {str(exc)[:120]}"
    return f"ERROR: vision failed ({last})"


_SHOT_CACHE = {}   # key -> (ts, img, note, origin)
_MARKS = {}        # key -> {number: (screen_x, screen_y, label)}   (Set-of-Mark)
_SHOT_TTL = 2.0    # seconds; any desktop action clears both caches


def mark_label(n: int, window: str = None) -> str:
    """The control name behind numbered box n ('' if unknown)."""
    marks = _MARKS.get((window or "").strip().lower()) or {}
    if n not in marks:
        marks = next((m for m in _MARKS.values() if n in m), {})
    return marks[n][2] if n in marks else ""


def invalidate_cache() -> None:
    """Forget cached screenshots and marks (called by desktop.invalidate after any action)."""
    _SHOT_CACHE.clear()
    _MARKS.clear()


def _grab(window: str = None):
    """Screenshot → (PIL image, note, origin). Crops to one window when asked.

    A short per-window cache avoids re-focusing, sleeping and re-grabbing for
    repeated look-ups in the same lap; every desktop action calls
    desktop.invalidate() which clears this cache.
    """
    key = (window or "").strip().lower()
    hit = _SHOT_CACHE.get(key)
    if hit is not None and time.time() - hit[0] < _SHOT_TTL:
        return hit[1], hit[2], hit[3]
    from PIL import ImageGrab

    note = "screen"
    img = None
    origin = (0, 0)
    if window:
        try:
            from . import desktop
            w = desktop._find_window(window)
            if w is not None:
                # Bring the window to the front first: ImageGrab captures screen
                # pixels, so a window covered by another one showed the WRONG
                # window in the screenshot.
                try:
                    desktop.focus_window(w.Name)
                    time.sleep(0.2)
                    w = desktop._find_window(str(w.ProcessId)) or w
                except Exception:
                    pass
                left, top, right, bottom = desktop._rect(w)
                if right - left > 20 and bottom - top > 20:
                    img = ImageGrab.grab(bbox=(left, top, right, bottom), all_screens=True)
                    note = f"window {w.Name!r}"
                    origin = (int(left), int(top))
        except Exception:
            img = None
    if img is None:
        img = ImageGrab.grab(all_screens=False)
        origin = (0, 0)
    _SHOT_CACHE[key] = (time.time(), img, note, origin)
    return img, note, origin


# ------------------------------------------------------------ the brain's own eyes
# A screenshot goes straight into the brain's conversation (no second model call to
# describe it), and the brain clicks positions on it itself: x, y from 0 to 999.
_PENDING = threading.local()          # the image waiting to be shown after this step's results
_LAST_SHOT = {"origin": (0, 0), "size": (0, 0), "n": 0}  # screen area of the latest image shown


def remember_shot(origin, size) -> int:
    """The screen area an image the brain sees covers (for its click positions)."""
    _LAST_SHOT.update(origin=(int(origin[0]), int(origin[1])), size=(int(size[0]), int(size[1])), n=_LAST_SHOT["n"] + 1)
    return _LAST_SHOT["n"]


def screenshot_for_brain(window: str = None, marks: bool = False) -> str:
    """Take a screenshot for the brain to look at itself; it is attached right after the tool results."""
    marks_list = ""
    try:
        if marks and window:
            img, note, origin, mm = _grab_marked(window)
            if mm:
                marks_list = "\nnumbered boxes on it: " + "; ".join(
                    f"[{n}] {lab}" for n, (x, y, lab) in list(mm.items())[:25]) + " - click one with click_screen 'box N'"
        else:
            img, note, origin = _grab(window)
    except Exception as exc:  # noqa: BLE001
        return f"ERROR: screenshot failed ({str(exc)[:100]})"
    n = remember_shot(origin, img.size)
    _PENDING.image = _encode(img)
    return (f"screenshot #{n} of {note} is attached in the next message. To click a spot on it: click_screen with "
            f"x and y from 0 to 999 (0,0 = top-left, 999,999 = bottom-right of this image).{marks_list}")


def take_pending():
    """The image to show the brain now (once), or None."""
    url = getattr(_PENDING, "image", None)
    _PENDING.image = None
    return url


def shot_point(x, y):
    """A 0-999 position on the latest screenshot as a screen position, or None when there is none."""
    (left, top), (w, h) = _LAST_SHOT["origin"], _LAST_SHOT["size"]
    try:
        x, y = max(0, min(999, float(x))), max(0, min(999, float(y)))
    except (TypeError, ValueError):
        return None
    return (left + round(x * (w - 1) / 999), top + round(y * (h - 1) / 999)) if w and h else None


def crop(box):
    """The pixels of a screen rectangle now, or None."""
    from PIL import ImageGrab
    try:
        return ImageGrab.grab(bbox=tuple(int(v) for v in box), all_screens=True)
    except Exception:
        return None


def changed(before, box, wait: float = 0.6) -> bool:
    """Did this part of the screen change within `wait` seconds? True when it cannot be told."""
    from PIL import ImageChops
    end = time.time() + wait
    while before is not None:
        now = crop(box)
        if now is None or now.size != before.size or ImageChops.difference(now.convert("RGB"), before.convert("RGB")).getbbox():
            return True
        if time.time() >= end:
            return False
        time.sleep(0.05)
    return True


def click_point(x, y) -> str:
    """Click a position the brain chose on the latest screenshot (0-999 across and down)."""
    from . import desktop
    (left, top), (w, h) = _LAST_SHOT["origin"], _LAST_SHOT["size"]
    if not w or not h:
        return "ERROR: no screenshot yet - take one with see_screen, then give x and y from 0 to 999 on it"
    try:
        x, y = max(0, min(999, int(x))), max(0, min(999, int(y)))
    except (TypeError, ValueError):
        return "ERROR: x and y must be whole numbers from 0 to 999"
    px, py = left + round(x * (w - 1) / 999), top + round(y * (h - 1) / 999)
    out = desktop.click_at(px, py)
    return out if out.startswith("ERROR") else f"clicked at ({x}, {y}) on screenshot #{_LAST_SHOT['n']} - {out}"


def _encode_size(img, max_side: int = 1280):
    """JPEG data URL + the (width, height) the model actually sees."""
    from PIL import Image

    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    w, h = img.size
    if max(w, h) > max_side:
        k = max_side / float(max(w, h))
        img = img.resize((max(1, int(w * k)), max(1, int(h * k))), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=72)
    url = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    return url, img.size[0], img.size[1]


def _encode(img, max_side: int = 1280) -> str:
    return _encode_size(img, max_side)[0]


_MARK_TYPES = {"Button", "Edit", "Hyperlink", "CheckBox", "RadioButton", "TabItem", "MenuItem",
               "ListItem", "ComboBox", "SplitButton", "TreeItem"}


def _grab_marked(window: str):
    """Screenshot with numbered red boxes over the window's UIA controls.

    Returns (img, note, origin, marks). marks = {n: (screen_x, screen_y, label)}
    where (screen_x, screen_y) is the exact centre of that control's rectangle.
    """
    from PIL import ImageDraw

    img, note, origin = _grab(window)
    img = img.copy()
    marks = {}
    key = (window or "").strip().lower()
    try:
        from . import desktop
        w = desktop._find_window(window)
        ref = str(w.ProcessId) if w is not None else window
        _win, entries = desktop.collect(ref, max_nodes=200, fresh=False)
        dr = ImageDraw.Draw(img)
        W, H = img.size
        n = 0
        for depth, ctype, name, value, ctrl in entries:
            if n >= 40:
                break
            if ctype not in _MARK_TYPES:
                continue
            try:
                r = ctrl.BoundingRectangle
                l, t, rr, bb = r.left - origin[0], r.top - origin[1], r.right - origin[0], r.bottom - origin[1]
            except Exception:
                continue
            if rr - l < 6 or bb - t < 6 or rr <= 0 or bb <= 0 or l >= W or t >= H:
                continue
            n += 1
            cx, cy = (l + rr) // 2 + origin[0], (t + bb) // 2 + origin[1]
            label = f"{ctype} {(name or '')[:28]!r}"
            marks[n] = (int(cx), int(cy), label)
            try:
                dr.rectangle([max(0, l), max(0, t), min(W - 1, rr), min(H - 1, bb)], outline=(255, 0, 0), width=2)
                dr.rectangle([max(0, l), max(0, t), max(0, l) + 16, max(0, t) + 12], fill=(255, 0, 0))
                dr.text((max(0, l) + 3, max(0, t) + 1), str(n), fill=(255, 255, 255))
            except Exception:
                pass
    except Exception:
        pass
    _MARKS[key] = marks
    # keep the marked image as the cached shot so the next marks call reuses it
    _SHOT_CACHE[key] = (time.time(), img, note, origin)
    return img, note, origin, marks


def _parse_point(text: str, img):
    """Parse the model's JSON answer into a pixel (x, y) inside `img`."""
    import json as _json
    import re as _re

    if text.startswith("ERROR"):
        return None, text
    m = _re.search(r"\{[^{}]*\}", text, _re.S)
    if not m:
        return None, "no coordinates in the reply: " + text[:100]
    try:
        d = _json.loads(m.group(0))
    except Exception:
        return None, "bad JSON in the reply: " + text[:100]
    if not d.get("found", True):
        return None, "not found on screen"
    try:
        x, y = float(d["x"]), float(d["y"])
    except Exception:
        return None, "no x/y in the reply: " + text[:100]
    ow, oh = img.size
    # DeepSeek Flash reports 0-1000 normalized coordinates even when asked for
    # pixels (live: 299,976 on a 1920x1080 screen — treating them as pixels in
    # a 1280x720 image gave y=1464, off-screen). Normalized is the default;
    # a value > 1000 is treated as pixels in the image the model saw.
    if 0 <= x <= 1000 and 0 <= y <= 1000:
        px, py = x / 1000.0 * ow, y / 1000.0 * oh
    else:
        _url, ew, eh = _encode_size(img)
        px, py = x * (ow / float(ew)), y * (oh / float(eh))
    px = max(0.0, min(ow - 1.0, px))
    py = max(0.0, min(oh - 1.0, py))
    return (px, py), None


def _ask_point(img, description: str, zoom: bool = False):
    """Ask the vision model for one point inside `img` → ((px, py), reason)."""
    url, ew, eh = _encode_size(img)
    q = (
        f"Locate this on the screenshot: {description}. "
        + ("This is a ZOOMED-IN crop of the area around it; " if zoom else "")
        + f"The image is {ew}x{eh} pixels. "
        'Reply ONLY with JSON: {"found": true, "x": 500, "y": 500} where x and y are NORMALIZED '
        "coordinates from 0 to 1000 (0 = left/top edge, 1000 = right/bottom edge; the centre of the "
        "image is 500, 500). Do NOT use pixel values. If it is not visible, reply "
        '{"found": false}.'
    )
    text = _ask(url, q)
    return _parse_point(text, img)


def locate(description: str, window: str = None, refine: bool = True):
    """Find a visual target on screen with vision → (x, y, note) in screen pixels.

    Two stages when refine=True: a coarse 0-1000 normalized point on the full
    screenshot, then a 320x320 native-resolution crop around it for a precise
    fix (<2-3 px on small icons instead of ~15-25 px jitter).
    Returns (None, None, reason) when it is not found.
    """
    try:
        img, note, origin = _grab(window)
    except Exception as exc:  # noqa: BLE001
        return None, None, f"screenshot failed ({str(exc)[:80]})"
    ow, oh = img.size
    pt, why = _ask_point(img, description, zoom=False)
    if pt is None:
        return None, None, why or "not found on screen"
    px, py = pt
    if refine:
        half = 160
        x0 = max(0, int(px) - half)
        y0 = max(0, int(py) - half)
        x1 = min(ow, x0 + 320)
        y1 = min(oh, y0 + 320)
        if x1 - x0 >= 40 and y1 - y0 >= 40:
            crop = img.crop((x0, y0, x1, y1))
            fine, _why2 = _ask_point(crop, description, zoom=True)
            if fine is not None:
                px, py = x0 + fine[0], y0 + fine[1]
    px = max(0.0, min(ow - 1.0, px))
    py = max(0.0, min(oh - 1.0, py))
    return int(round(origin[0] + px)), int(round(origin[1] + py)), note


def _browser_shot(window: str = None):
    """(image, note) of the page agent-browser is on, when the look is about the
    browser; None otherwise. A desktop screenshot showed whatever window was in
    front (the Claude app) instead of the page."""
    try:
        from . import desktop, web
        if not web.connected():
            return None
        target = (window or desktop._fg_info()[1] or "").lower()
        if window and not any(w in target for w in ("chrome", "edge", "page", "tab")) and \
                web.title_url()[0].lower()[:20] not in target:
            return None
        if not window and not target.endswith("google chrome"):
            return None
        out = web._call("agent_browser_screenshot", {"format": "jpeg", "quality": 70})
        m = re.search(r"([A-Za-z]:\\[^\s\"']+\.(?:jpe?g|png))", out)
        if not m:
            return None
        from PIL import Image
        return Image.open(m.group(1)).convert("RGB"), f"the page {web.title_url()[0]!r}"
    except Exception:
        return None


def look(question: str = "", window: str = None, marks: bool = False) -> str:
    """Take a screenshot (optionally one window) and answer `question` about it.

    marks=True draws numbered red boxes over the window's UIA controls and
    returns their list, so the model can click_screen "box N" exactly.
    """
    q = (question or "").strip() or (
        "Describe what is on this screen for a voice assistant: the window/app, "
        "any dialog, popup, banner or button and its exact wording, and any text "
        "the user is likely asking about."
    )
    q += " Answer in at most 40 words of plain spoken text. No markdown, no lists, no headings."
    marks_list = ""
    try:
        page = _browser_shot(window)
        if page is not None:
            # the web page itself, even when Chrome is behind other windows
            img, note = page
            url = _encode(img)
        elif marks and window:
            img, note, _origin, mm = _grab_marked(window)
            if mm:
                q += " Numbered red boxes are drawn on the screenshot; refer to controls by their number [n]."
                items = [f"[{n}] {lab} @({x},{y})" for n, (x, y, lab) in list(mm.items())[:25]]
                marks_list = "\nboxes: " + "; ".join(items)
            url = _encode(img)
        else:
            img, note, _origin = _grab(window)
            url = _encode(img)
    except Exception as exc:  # noqa: BLE001
        return f"ERROR: screenshot failed ({str(exc)[:100]})"
    t0 = time.perf_counter()
    text = _ask(url, q)
    if text.startswith("ERROR"):
        return text
    import re as _re
    text = _re.sub(r"[#*_`]+", "", text)
    text = " ".join(text.split())
    return f"[looked at {note}, {time.perf_counter() - t0:.1f}s] {text}{marks_list}"


def click(description: str, window: str = None) -> str:
    """Click something on screen: 'box N' from a marked look, or a visual description."""
    import re as _re

    from . import desktop

    key = (window or "").strip().lower()
    m = _re.search(r"\b(?:box|mark|#)\s*(\d+)\b", description or "", _re.I)
    if m:
        n = int(m.group(1))
        marks = _MARKS.get(key) or _MARKS.get("") or {}
        if n in marks:
            cx, cy, label = marks[n]
            out = desktop.click_at(cx, cy)
            if out.startswith("ERROR"):
                return out
            return f"clicked box {n} ({label}) at ({cx}, {cy})"
    quoted = _re.findall(r"[\"'“‘]([^\"'”’]{2,60})[\"'”’]", description or "")
    if quoted:
        try:
            from . import reflex
            win = desktop._find_window(window) if window else None
            ref = str(win.ProcessId) if win is not None else (desktop._fg_info()[1] or "")
            _w, entries = desktop.collect(ref, fresh=True)
            entry, err = reflex._find(entries, quoted[0])
            if entry is not None and entry[1] not in ("Text", "Document", "Pane", "Group"):
                out = desktop.invoke_control(entry[4])
                if not out.startswith("ERROR"):
                    return f"clicked {entry[2]!r} (found by name, no screenshot needed)"
        except Exception:
            pass
    # no second model call to find it: the brain picks the spot on its own screenshot
    return ("ERROR: give x and y (0-999) on the latest screenshot (take one with see_screen), 'box N' from a marked "
            "screenshot, or a control's exact name in quotes")
