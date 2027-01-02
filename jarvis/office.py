"""Word, Excel and PowerPoint for computer use mode: what is in the open document, and writing into it, through the
program's own window object. Their pages show nothing to the tools that read other windows: Jarvis typed the same line
again and again because it could not see that it was there (2 Jan 2027).

Only the document of the given window is ever touched, never another one that is open."""

import ctypes
import re
import time
from ctypes import wintypes

_PANE = {"_WwG": "word", "EXCEL7": "excel"}  # the window class that hands out the object
_OUTSIDE = re.compile(r"^\s*[=+@-].*(?:\b(?:WEBSERVICE|IMAGE|RTD|CALL|REGISTER(?:\.ID)?|EXEC)\s*\(|\|.*!)", re.I | re.S)  # reach the web or start programs
_CHARTS = {"column": 51, "bar": 57, "line": 4, "pie": 5, "scatter": -4169, "area": 1}


def _class(hwnd: int) -> str:
    name = ctypes.create_unicode_buffer(64)
    ctypes.windll.user32.GetClassNameW(hwnd, name, 64)
    return name.value


def of(win):
    """("word" | "excel" | "powerpoint", its window object) for an open document, or None."""
    top = int(getattr(win, "NativeWindowHandle", 0) or 0)
    if _class(top) == "PPTFrameClass":  # hands out no object; it runs only once, so its window is found by its title
        import comtypes.client
        try:
            every = comtypes.client.GetActiveObject("PowerPoint.Application", dynamic=True).Windows
            same = [every(i) for i in range(1, every.Count + 1) if (win.Name or "").startswith(every(i).Caption + " - ")]
        except Exception:  # not ready yet, or a dialog is open
            return None
        return ("powerpoint", same[0]) if len(same) == 1 else None
    if _class(top) not in ("OpusApp", "XLMAIN"):
        return None
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def look(hwnd, _):
        if _class(hwnd) in _PANE and ctypes.windll.user32.IsWindowVisible(hwnd):
            found.append((_PANE[_class(hwnd)], hwnd))
        return not found

    ctypes.windll.user32.EnumChildWindows(top, look, 0)
    if not found:
        return None
    import comtypes.automation
    import comtypes.client.dynamic
    got = ctypes.POINTER(comtypes.automation.IDispatch)()
    try:
        ctypes.oledll.oleacc.AccessibleObjectFromWindow(found[0][1], 0xFFFFFFF0, ctypes.byref(comtypes.automation.IDispatch._iid_),
                                                        ctypes.byref(got))
        return found[0][0], comtypes.client.dynamic.Dispatch(got)
    except OSError:  # it is busy with a dialog
        return None


def _open(win):
    """Like of(), once the program takes orders: just after it starts it refuses them for a moment."""
    end = time.time() + 5
    while True:
        got = of(win)
        try:
            if got:
                {"word": lambda p: p.Document, "excel": lambda p: p.ActiveSheet, "powerpoint": lambda p: p.Presentation}[got[0]](got[1]).Name
                return got
        except Exception:
            pass
        if time.time() > end or _class(int(getattr(win, "NativeWindowHandle", 0) or 0)) not in ("OpusApp", "XLMAIN", "PPTFrameClass"):
            return None
        time.sleep(0.2)


def contents(win, limit: int = 2500) -> str:
    """What is in the document now, or ''."""
    try:
        kind, pane = of(win) or ("", None)
        if kind == "word":
            doc, out = pane.Document, []
            for i in range(1, min(doc.Paragraphs.Count, 60) + 1):
                p = doc.Paragraphs(i).Range
                text = re.sub(r"[\r\x07]", "", p.Text)
                mark = {2: "- ", 3: "1. ", 4: "1. "}.get(p.ListFormat.ListType, "")
                bold = {0: "", -1: " [bold]"}.get(p.Bold, " [partly bold]") if text else ""
                out.append(f"{mark}{text}{bold}")
            return f"[In the document, {doc.Paragraphs.Count} paragraphs:]\n" + "\n".join(out)[:limit]
        if kind == "excel":
            sheet, out = pane.ActiveSheet, []
            used = sheet.UsedRange
            rows, cols = min(used.Rows.Count, 40), min(used.Columns.Count, 14)
            for r in range(1, rows + 1):
                cells = []
                for c in range(1, cols + 1):
                    cell = used.Cells(r, c)
                    if cell.Formula != "":
                        shown = str(cell.Text) + (" [bold]" if cell.Font.Bold is True or cell.Font.Bold == -1 else "")
                        cells.append(f"{cell.Address(False, False)}={shown}" + (f" ({cell.Formula})" if str(cell.Formula).startswith("=") else ""))
                if cells:
                    out.append(" | ".join(cells))
            return (f"[On the sheet {sheet.Name!r}; selected {pane.Selection.Address(False, False) if hasattr(pane.Selection, 'Address') else '?'}; "
                    f"{sheet.ChartObjects().Count} charts:]\n" + ("\n".join(out) or "(empty)"))[:limit]
        if kind == "powerpoint":
            show, out = pane.Presentation, []
            for i in range(1, min(show.Slides.Count, 30) + 1):
                texts = [show.Slides(i).Shapes(s).TextFrame.TextRange.Text.replace("\r", " / ")
                         for s in range(1, show.Slides(i).Shapes.Count + 1) if show.Slides(i).Shapes(s).HasTextFrame]
                out.append(f"slide {i}: " + " || ".join(t for t in texts if t))
            return f"[In the presentation, {show.Slides.Count} slides:]\n" + "\n".join(out)[:limit]
    except Exception:  # a dialog is open, or the program is busy: the window itself is still shown
        pass
    return ""


def _pieces(line: str) -> tuple:
    """"- **Rent** is due" -> ("bullet", "Rent is due", [(0, 4)])."""
    kind, line = next(((k, line[m.end():]) for k, m in ((k, re.match(p, line)) for k, p in (
        ("heading 2", r"##+ "), ("heading 1", r"# "), ("bullet", r"[-*\u2022] "), ("number", r"\d+[.)] "))) if m), ("", line))
    out, bold, at = "", [], 0
    for n, part in enumerate(line.split("**")):
        if n % 2:
            bold.append((at, at + len(part)))
        out, at = out + part, at + len(part)
    return kind, out, bold


def write(win, step: dict) -> str:
    """The step "write": Word and PowerPoint get "text", Excel gets "rows" from the cell "at"."""
    got = _open(win)
    if got is None:
        return "FAILED: no open document in this window, or a dialog is in the way: look, and close it first"
    kind, pane = got
    text, rows = str(step.get("text") or ""), step.get("rows")
    if kind == "excel":
        if not isinstance(rows, list) or not rows:
            return 'FAILED: for Excel give "rows", like [["Month","Sales"],["January",100]], and the first cell in "at"'
        rows = [r if isinstance(r, list) else [r] for r in rows]
        if any(_OUTSIDE.search(str(v)) for r in rows for v in r):
            return "FAILED: formulas that reach the web or other programs are not written"
        start = pane.ActiveSheet.Range(str(step.get("at") or "A1"))
        area = start.Resize(len(rows), max(map(len, rows)))
        full = [area.Cells(r, c).Address(False, False) for r in range(1, area.Rows.Count + 1) for c in range(1, area.Columns.Count + 1)
                if area.Cells(r, c).Formula != ""]
        if full and not step.get("replace"):
            return f"FAILED: {', '.join(full[:8])} already hold something. Write elsewhere, or replace: true if that was asked for"
        for r, row in enumerate(rows, 1):
            for c, value in enumerate(row, 1):
                if value not in (None, ""):
                    area.Cells(r, c).Formula = value if isinstance(value, (int, float)) else str(value)
        wrong = [area.Cells(r, c).Address(False, False) for r, row in enumerate(rows, 1) for c in range(1, len(row) + 1)
                 if str(area.Cells(r, c).Text).startswith("#") and not str(row[c - 1]).startswith("#") and area.Cells(r, c).Text != "#" * len(area.Cells(r, c).Text)]
        for c in range(1, area.Columns.Count + 1):  # wide enough for what was written, never narrower than it was
            column = area.Columns(c).EntireColumn
            was = column.ColumnWidth
            column.AutoFit()
            if column.ColumnWidth < was:
                column.ColumnWidth = was
        return f"PASS (written to {area.Address(False, False)}" + (f"; but {', '.join(wrong)} show an error)" if wrong else ")")
    if not text.strip():
        return 'FAILED: give the "text" to write'
    lines = [_pieces(l) for l in text.replace("\r", "").split("\n")]
    if kind == "powerpoint":
        show, made = pane.Presentation, 0
        first = show.Slides(1) if show.Slides.Count == 1 else None  # the empty title slide of a new presentation
        unused = first is not None and not any(first.Shapes(s).HasTextFrame and first.Shapes(s).TextFrame.HasText
                                               for s in range(1, first.Shapes.Count + 1))
        slide = body = None
        for style, line, _ in lines:
            if style.startswith("heading") or slide is None:
                slide, body, made = show.Slides.AddSlide(show.Slides.Count + 1, show.SlideMaster.CustomLayouts(2)), [], made + 1
                slide.Shapes(1).TextFrame.TextRange.Text = line
            elif line.strip():
                body.append(line)
                slide.Shapes(2).TextFrame.TextRange.Text = "\r".join(body)
        if unused:
            first.Delete()
        return f"PASS ({made} slides added)"
    doc = pane.Document
    empty = len(doc.Content.Text) <= 1
    style_of = {"heading 1": -2, "heading 2": -3, "bullet": -49, "number": -50, "": -1}  # Word's own style numbers
    for n, (style, line, bold) in enumerate(lines):
        if n or not empty:
            doc.Content.InsertParagraphAfter()
        p = doc.Paragraphs(doc.Paragraphs.Count).Range
        p.Style = style_of[style]
        p.InsertBefore(line)
        first = doc.Paragraphs(doc.Paragraphs.Count).Range.Start
        for a, b in bold:
            doc.Range(first + a, first + b).Bold = True
    pane.Selection.EndKey(6)  # the cursor to the end, where the owner sees the last of it
    return f"PASS ({len(lines)} paragraphs added at the end)"


def select(win, step: dict) -> str:
    """The step "select": cells in Excel or a passage in Word, for the ribbon's buttons to act on."""
    kind, pane = _open(win) or ("", None)
    if kind == "excel" and step.get("range"):
        pane.ActiveSheet.Range(str(step["range"])).Select()
        return "PASS"
    if kind == "word" and step.get("text"):
        found = pane.Document.Content
        if found.Find.Execute(str(step["text"])[:250]):
            found.Select()
            return "PASS"
        return "FAILED: that text is not in the document"
    return 'FAILED: give a "range" in Excel, or a "text" that is in the Word document'


def chart(win, step: dict) -> str:
    """The step "chart": a chart of the cells "range" on the open sheet."""
    kind, pane = _open(win) or ("", None)
    if kind != "excel":
        return "FAILED: charts are made in Excel"
    which = str(step.get("kind") or "column").lower()
    if which not in _CHARTS:
        return f"FAILED: kind is one of {', '.join(_CHARTS)}"
    sheet = pane.ActiveSheet
    cells = sheet.Range(str(step.get("range") or ""))
    beside = sheet.Cells(cells.Row, sheet.UsedRange.Column + sheet.UsedRange.Columns.Count + 1)
    made = sheet.Shapes.AddChart2(-1, _CHARTS[which], beside.Left, beside.Top, 420, 260).Chart
    made.SetSourceData(cells)
    if step.get("title"):
        made.HasTitle = True
        made.ChartTitle.Text = str(step["title"])
    return f"PASS ({which} chart of {cells.Address(False, False)} added)"


def save(win, path) -> str:
    """The open document under this path. '' when this window is not Office (its Save dialog is used then)."""
    got = _open(win)
    kinds = {"word": {".docx": 16, ".pdf": 17, ".txt": 7}, "excel": {".xlsx": 51, ".csv": 62, ".pdf": 0},
             "powerpoint": {".pptx": 24, ".pdf": 32}}
    if got is None or path.suffix.lower() not in kinds[got[0]]:
        return ""
    kind, pane = got
    doc = {"word": lambda: pane.Document, "excel": lambda: pane.ActiveSheet.Parent, "powerpoint": lambda: pane.Presentation}[kind]()
    form, asks = kinds[kind][path.suffix.lower()], doc.Application.DisplayAlerts
    doc.Application.DisplayAlerts = {"powerpoint": 1}.get(kind, 0)  # replacing was approved before this runs
    try:
        if path.suffix.lower() == ".pdf" and kind == "excel":
            doc.ExportAsFixedFormat(0, str(path))
        elif kind == "word":
            doc.SaveAs2(str(path), form)
        else:
            doc.SaveAs(str(path), form)
    finally:
        doc.Application.DisplayAlerts = asks
    return f"PASS (saved {path}, {path.stat().st_size:,} bytes)" if path.exists() else f"FAILED: {path.name} was not saved"
