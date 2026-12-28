"""Look at a finished document the way a person would (work mode's render_check).

The file is exported to PDF by its own Office app (invisible, read-only), each
page is checked by measurement - text off the page, text blocks on top of each
other, empty slides, tiny text - and, for decks and the first pages of a
document, by the vision model against a fixed checklist.
"""

import os
import tempfile
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

_VISION_Q = ("This is page {n} of a {kind}. Check ONLY its layout, not its content. Reply exactly OK if it looks "
             "clean. Otherwise list each problem in a few words, from: text cut off or running outside its box or the "
             "page, elements overlapping, text unreadable (contrast or size), empty or nearly empty page, a heading "
             "with no content under it, a stretched or squashed image. A title slide or section divider that shows only a "
             "big title and maybe a subtitle is correct - reply OK for it.")


def _office_pdf(path: str, pdf: str) -> None:
    """Export with Word or PowerPoint in a thread of its own (COM needs its own apartment)."""
    path, pdf = os.path.normpath(os.path.abspath(path)), os.path.normpath(os.path.abspath(pdf))  # Office wants backslashes
    err = []

    def work():
        import comtypes
        import comtypes.client
        comtypes.CoInitialize()
        try:
            if path.lower().endswith(".pptx"):
                app = comtypes.client.CreateObject("PowerPoint.Application", dynamic=True)
                before = app.Presentations.Count
                pres = app.Presentations.Open(path, True, False, False)  # read-only, no window
                try:
                    pres.SaveAs(pdf, 32)  # ppSaveAsPDF
                finally:
                    pres.Close()
                if before == 0 and app.Presentations.Count == 0 and not app.Visible:
                    app.Quit()
            else:
                app = comtypes.client.CreateObject("Word.Application", dynamic=True)
                doc = app.Documents.Open(path, False, True, False)  # read-only, not in recent files
                try:
                    doc.ExportAsFixedFormat(pdf, 17)  # wdExportFormatPDF
                finally:
                    doc.Close(0)
                if app.Documents.Count == 0 and not app.Visible:
                    app.Quit()
        except Exception as exc:  # noqa: BLE001
            err.append(exc)
        finally:
            comtypes.CoUninitialize()

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(90)
    if t.is_alive():
        raise RuntimeError("the Office app did not finish exporting in 90 s (a dialog may be open)")
    if err:
        raise RuntimeError(f"could not export to PDF: {str(err[0])[:150]}")


def _slide_texts(path: str) -> list:
    """Every slide's own text (shapes and table cells), to compare with what the page shows."""
    from pptx import Presentation
    out = []
    for sl in Presentation(path).slides:
        parts = []
        for sh in sl.shapes:
            if sh.has_text_frame:
                parts.append(sh.text_frame.text)
            elif getattr(sh, "has_table", False) and sh.has_table:
                parts += [c.text for r in sh.table.rows for c in r.cells]
        out.append("".join("".join(parts).split()))
    return out


def _measure(page, slide: bool, own_text: str = None) -> list:
    """Layout problems found by measuring the page."""
    W, H = page.rect.width, page.rect.height
    problems = []
    data = page.get_text("dict")
    blocks = [b for b in data.get("blocks", []) if b.get("type") == 0 and "".join(
        s["text"] for ln in b["lines"] for s in ln["spans"]).strip()]
    off = small = False
    for b in blocks:
        for ln in b["lines"]:
            for s in ln["spans"]:
                if not s["text"].strip():
                    continue
                x0, y0, x1, y1 = s["bbox"]
                if x1 > W + 2 or y1 > H + 2 or x0 < -2 or y0 < -2 or (slide and (y1 > H - 4 or x1 > W - 4)):
                    off = True
                if slide and s["size"] < 10:
                    small = True
    if own_text and len(own_text) > 40:
        shown = len("".join(page.get_text().split()))
        if shown < 0.97 * len(own_text):
            off = True  # the slide holds text the page cannot show: it is cut off
    if off:
        problems.append("text runs off the page")
    if small:
        problems.append("text too small to read (under 10 pt)")
    for i in range(len(blocks)):
        a = blocks[i]["bbox"]
        for j in range(i + 1, len(blocks)):
            b = blocks[j]["bbox"]
            w = min(a[2], b[2]) - max(a[0], b[0])
            h = min(a[3], b[3]) - max(a[1], b[1])
            if w > 0 and h > 0:
                smaller = min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1])) or 1
                if w * h / smaller > 0.25:
                    problems.append("text blocks overlap")
                    break
        else:
            continue
        break
    if slide and not blocks and not page.get_images() and len(page.get_drawings()) < 3:
        problems.append("empty slide")
    return problems


def check(path: str, use_vision: bool = True, max_vision: int = 25) -> str:
    import pymupdf
    path = os.path.abspath(os.path.expanduser(path))
    if not os.path.isfile(path):
        return f"ERROR: file not found: {path}"
    ext = os.path.splitext(path)[1].lower()
    if ext not in (".pptx", ".docx", ".pdf"):
        return "render_check looks at .pptx, .docx and .pdf files (check a spreadsheet by reading it back)"
    pdf = path if ext == ".pdf" else os.path.join(tempfile.gettempdir(), f"jarvis-render-{uuid.uuid4().hex[:8]}.pdf")
    try:
        if ext != ".pdf":
            _office_pdf(path, pdf)
        doc = pymupdf.open(pdf)
        slide = ext == ".pptx"
        kind = "slide deck" if slide else "document"
        own = _slide_texts(path) if slide else []
        found = {n: _measure(page, slide, own[n - 1] if n - 1 < len(own) else None) for n, page in enumerate(doc, 1)}
        if use_vision:
            from . import vision
            from PIL import Image
            pages = list(range(1, len(doc) + 1))[:max_vision] if slide else list(range(1, min(len(doc), 3) + 1))

            def look(n):
                pix = doc[n - 1].get_pixmap(dpi=80)
                img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                try:
                    reply = vision._ask(vision._encode(img), _VISION_Q.format(n=n, kind=kind), max_tokens=120)
                except Exception:
                    return n, ""
                reply = " ".join((reply or "").split())
                return n, "" if reply.upper().startswith("OK") else reply[:160]

            with ThreadPoolExecutor(max_workers=4) as pool:
                for n, said in pool.map(look, pages):
                    if said:
                        found[n].append("looks: " + said)
        count = len(doc)
        doc.close()
    except Exception as exc:  # noqa: BLE001
        return f"ERROR: could not render {os.path.basename(path)}: {str(exc)[:200]}"
    finally:
        if pdf != path:
            try:
                os.remove(pdf)
            except OSError:
                pass
    word = "slide" if ext == ".pptx" else "page"
    bad = {n: p for n, p in found.items() if p}
    if not bad:
        return f"render_check: {count} {word}s, no layout problems found"
    return (f"render_check: {count} {word}s, problems on {len(bad)}:\n"
            + "\n".join(f"- {word} {n}: {'; '.join(p)}" for n, p in sorted(bad.items()))
            + "\nFix them (doc_open the file, doc_edit those parts: shorter text, split a slide, another layout), "
              "then doc_finish and check again.")
