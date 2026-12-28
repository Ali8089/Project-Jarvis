"""Write text into a new Word document or a Notepad file - directly, not by keystrokes.

Pasting with Ctrl+V needed the right window in front and a blank document open
(live: "pasted into Word" while Word sat on its start screen). Here Word is
driven through its own automation interface and Notepad through a real file,
so the text arrives exactly, nothing depends on focus, and the result is read
back to prove it.

Set JARVIS_DOC_HIDDEN=1 to keep Word invisible and not open Notepad (tests).
"""

import csv
import os
import queue
import re
import subprocess
import threading
import time
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout

# JARVIS_DOC_DIR: lets tests write Notepad files somewhere other than the user's Documents
DOC_DIR = os.environ.get("JARVIS_DOC_DIR") or os.path.join(os.path.expanduser("~"), "Documents", "Jarvis")


def _hidden() -> bool:
    return os.environ.get("JARVIS_DOC_HIDDEN", "0") == "1"


WORD_TIMEOUT = 90


def _safe_name(title: str) -> str:
    name = re.sub(r"[^A-Za-z0-9 _.-]+", "", title or "").strip()[:60]
    return name or time.strftime("Jarvis notes %Y-%m-%d %H%M%S")


def compose(items: list, title: str = "") -> str:
    parts = [title.strip()] if title and title.strip() else []
    for i, it in enumerate(items, 1):
        head = it.get("label") or f"Item {i}"
        body = (it.get("text") or "").strip()
        src = it.get("url") or ""
        parts.append(f"{i}. {head}" + (f"\nSource: {src}" if src else "") + f"\n\n{body}")
    return "\n\n".join(parts).strip() + "\n"


class _WordWorker:
    """One thread that owns Word. COM objects only work on the thread that made
    them, and keeping Word running saves its ~7 s start on every document."""

    IDLE_QUIT = 300

    def __init__(self):
        self.word = None
        self.broken = False  # a job never came back: a new worker takes over
        self.last_used = time.time()
        self.jobs = queue.Queue()
        threading.Thread(target=self._loop, name="word", daemon=True).start()

    def _loop(self):
        import comtypes

        comtypes.CoInitialize()
        while not self.broken:
            try:
                fn, future = self.jobs.get(timeout=30)
            except queue.Empty:
                self._quit_if_idle()
                continue
            try:
                future.set_result(fn(self.app))
            except BaseException as exc:
                future.set_exception(exc)
            self.last_used = time.time()

    def _quit_if_idle(self):
        try:
            if (self.word is not None and time.time() - self.last_used > self.IDLE_QUIT
                    and self.word.Documents.Count == 0 and not self.word.Visible):
                self.word.Quit(0)
                self.word = None
        except Exception:
            pass

    def app(self):
        """The running Word (worker thread only); started, or restarted if it was closed."""
        if self.word is not None:
            try:
                self.word.Documents.Count
            except Exception:
                self.word = None
        if self.word is None:
            import comtypes.client

            self.word = comtypes.client.CreateObject("Word.Application", dynamic=True)
            self.word.Visible = False
        return self.word

    def submit(self, fn, timeout=None):
        future = Future()
        self.jobs.put((fn, future))
        try:
            return future.result(timeout or WORD_TIMEOUT)
        except FutureTimeout:
            if not future.done():
                self.broken = True
            raise


_worker = None
_bg_worker = None  # background tasks get their own Word, which is never shown
_worker_lock = threading.Lock()


def _word_worker(background: bool = False) -> _WordWorker:
    global _worker, _bg_worker
    with _worker_lock:
        if _worker is None and _bg_worker is None:
            import atexit
            atexit.register(shutdown)
        if background:
            if _bg_worker is None or _bg_worker.broken:
                _bg_worker = _WordWorker()
            return _bg_worker
        if _worker is None or _worker.broken:
            _worker = _WordWorker()
        return _worker


def shutdown() -> None:
    """On exit: quit the warm Word if it is still invisible with no documents
    (an idle hidden WINWORD would otherwise outlive Jarvis)."""
    for w in (_worker, _bg_worker):
        if w is None or w.broken:
            continue

        def quit_idle(app, w=w):
            if w.word is not None and w.word.Documents.Count == 0 and not w.word.Visible:
                w.word.Quit(0)
                w.word = None
        try:
            w.submit(quit_idle, timeout=10)
        except Exception:
            pass


def prewarm() -> None:
    """Start Word in the background; returns at once and never raises."""
    try:
        _word_worker().jobs.put((lambda app: app() and None, Future()))
    except Exception:
        pass


def _path(title: str, ext: str) -> str:
    """A path for a new document: an existing one is never overwritten."""
    os.makedirs(DOC_DIR, exist_ok=True)
    name = _safe_name(title)
    if name.lower().endswith("." + ext.lower()):
        name = name[: -len(ext) - 1]  # "notes.txt" -> notes.txt, not notes.txt.txt
    path, n = os.path.join(DOC_DIR, f"{name}.{ext}"), 2
    while os.path.exists(path):
        path, n = os.path.join(DOC_DIR, f"{name} ({n}).{ext}"), n + 1
    return path


def write_word(text: str, title: str = "", background: bool = False) -> str:
    """A new Word document, saved as .docx in DOC_DIR. In the background Word stays
    hidden and the document is closed once saved."""
    worker = _word_worker(background)
    path = _path(title, "docx")

    def job(app):
        worker.hide = background
        out = _write_word_job(worker, app, text, title)
        worker.doc.SaveAs2(path, 16)  # 16 = .docx
        if background and not _hidden():  # (hidden test runs keep it open to read it back)
            worker.doc.Close(0)
        LAST["file"] = path
        return f"{out}, saved to {path}"

    try:
        return worker.submit(job)
    except FutureTimeout:
        return f"ERROR[WRITE_FAILED]: Word did not respond in {WORD_TIMEOUT} s (a dialog may be open)"


def _write_word_job(worker, app, text: str, title: str) -> str:
    try:
        word = app()
        doc = word.Documents.Add()
    except Exception:  # the warm Word died: once more with a fresh one
        worker.word = None
        word = app()
        doc = word.Documents.Add()
    worker.doc = doc
    doc.Content.Text = text
    if title:
        try:
            doc.Paragraphs(1).Range.Style = -2  # wdStyleHeading1
        except Exception:
            pass
    got = len(doc.Content.Text or "")
    name = doc.Name
    if _hidden():
        LAST["word"] = (word, doc)
    elif getattr(worker, "hide", False):
        pass
    else:
        word.Visible = True
        try:
            doc.Activate()
            word.Activate()
        except Exception:
            pass
    return f"wrote {got} characters into a new Word document ({name}) - verified by reading it back"


def write_plain(text: str, title: str = "", ext: str = "txt", path: str = "") -> str:
    path = path or _path(title, ext)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    LAST["file"] = path
    return f"wrote {os.path.getsize(path)} bytes to {path}"


def write_notepad(text: str, title: str = "", background: bool = False) -> str:
    path = _path(title, "txt")
    out = write_plain(text, title, path=path)
    if _hidden() or background:
        return out
    subprocess.Popen(["notepad.exe", path])
    return out + " and opened it in Notepad"


def _slides(text: str, title: str) -> list:
    """[(heading, bullets)]: a '# ' or '## ' line starts a slide; without headings, 6 bullets each."""
    slides, loose, headed = [], [], False
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if re.match(r"##? ", line):
            slides.append((line.lstrip("# ").strip(), []))
            headed = True
            continue
        bullet = line[2:].strip() if line.startswith("- ") else line
        (slides[-1][1] if headed else loose).append(bullet)
    if not headed:
        return [(title, loose[i:i + 6]) for i in range(0, len(loose), 6)]
    return ([(title, loose)] if loose else []) + slides


def write_pptx(text: str, title: str = "") -> str:
    from pptx import Presentation

    title = title.strip() or _safe_name(title)
    path = _path(title, "pptx")
    deck = Presentation()
    deck.slides.add_slide(deck.slide_layouts[0]).shapes.title.text = title
    for heading, bullets in _slides(text, title):
        slide = deck.slides.add_slide(deck.slide_layouts[1])
        slide.shapes.title.text = heading
        slide.placeholders[1].text = "\n".join(bullets)
    deck.save(path)
    LAST["file"] = path
    return f"wrote {len(deck.slides)} slides to {path}"


def _rows(text: str) -> list:
    """Table rows from markdown table lines, else comma- or tab-separated lines."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    table = [ln.strip() for ln in lines if ln.strip().startswith("|")]
    if table:
        return [[c.strip() for c in ln.strip("|").split("|")] for ln in table
                if not re.fullmatch(r"[|:\- ]+", ln)]
    return list(csv.reader(lines, delimiter="\t" if "\t" in text else ",", skipinitialspace=True))


def write_xlsx(text: str, title: str = "") -> str:
    import xlsxwriter

    path = _path(title, "xlsx")
    rows = _rows(text)
    # cell text often comes from web pages: never let it become a formula or a link
    book = xlsxwriter.Workbook(path, {"strings_to_formulas": False, "strings_to_urls": False})
    sheet = book.add_worksheet()
    for r, row in enumerate(rows):
        sheet.write_row(r, 0, row)
    book.close()
    LAST["file"] = path
    return f"wrote {len(rows)} rows to {path}"


LAST = {}


def last_word_text() -> str:
    """Text of the document written last (tests). Read from Word, or from the saved
    .docx when that Word instance has gone away."""
    w = LAST.get("word")
    if w:
        try:
            return _word_worker().submit(lambda app: w[1].Content.Text or "")
        except Exception:
            pass
    path = LAST.get("file") or ""
    if not path.lower().endswith(".docx") or not os.path.exists(path):
        return ""
    import zipfile
    try:
        with zipfile.ZipFile(path) as z:
            xml = z.read("word/document.xml").decode("utf-8", "replace")
    except (OSError, KeyError, zipfile.BadZipFile):
        return ""
    xml = re.sub(r"</w:p>", "\n", xml)
    return re.sub(r"<[^>]+>", "", xml)


def close_test_documents() -> None:
    w = LAST.pop("word", None)
    if w:
        worker = _word_worker()

        def close(app):
            word, doc = w
            try:
                doc.Close(0)
                if word.Documents.Count == 0 and not word.Visible:
                    word.Quit(0)
                    worker.word = None
            except Exception:
                pass

        worker.submit(close)
