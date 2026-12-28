"""Real documents, built section by section (work mode).

A model reply is capped (~3,000 words), so a long document is never written in
one call: doc_start opens a draft, doc_add appends one section / slide / sheet
at a time, doc_finish builds the file, saves it in DOC_DIR and opens it.
doc_open loads an existing .docx / .pptx / .md as editable parts; doc_edit
replaces, inserts or deletes one part. Saving an opened file writes a copy
unless overwrite is asked for.

  Word  (docx): markdown -> headings, lists, tables, bold/italic/code, links,
                images, quotes, page breaks, a title.
  Deck  (pptx): one JSON object per slide, with a layout (title, section,
                bullets, two_column, table, chart, quote, image) and notes,
                drawn in one clean theme - or the owner's template.
  Sheet (xlsx): one JSON object per sheet: rows (cells starting with "=" are
                formulas), number formats, a frozen bold header, a chart.
  md / txt:     the sections joined.
"""

import json
import os
import re
import tempfile
import threading
import urllib.request
import uuid

from . import documents

_DRAFTS: dict = {}
_FINISHED: dict = {}  # thread id -> files finished without being opened (a background job opens them at its end)
_MADE: dict = {}  # thread id -> every file finished (a job from the chat sends them to the owner)


def take_made() -> list:
    """Every file this thread finished (each once, newest version), and forget them."""
    return list(dict.fromkeys(_MADE.pop(threading.get_ident(), [])))


def unsaved() -> list:
    """Documents this thread changed and has not saved since (the brain reminds before a final answer)."""
    me = threading.get_ident()
    return [f"{d['title']} ({i})" for i, d in _DRAFTS.items() if d.get("owner") == me and d.get("dirty") and d["parts"]]


def take_finished() -> list:
    """The files this thread finished but did not open (each once, newest version), and forget them."""
    return list(dict.fromkeys(_FINISHED.pop(threading.get_ident(), [])))
KINDS = ("docx", "pdf", "pptx", "xlsx", "md", "txt")


# ------------------------------------------------------------------ drafts
def start(kind: str, title: str, outline: list = None, template: str = "") -> str:
    kind = {"word": "docx", "doc": "docx", "deck": "pptx", "slides": "pptx", "powerpoint": "pptx",
            "excel": "xlsx", "sheet": "xlsx", "spreadsheet": "xlsx", "markdown": "md", "acrobat": "pdf"}.get(kind.lower(), kind.lower())
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    if template and not os.path.isfile(template):
        raise ValueError(f"template not found: {template}")
    doc_id = uuid.uuid4().hex[:6]
    _DRAFTS[doc_id] = {"kind": kind, "title": title.strip() or "Untitled", "outline": list(outline or []),
                       "parts": [], "source": "", "template": template, "owner": threading.get_ident(), "dirty": False}
    return doc_id


def _draft(doc_id: str) -> dict:
    d = _DRAFTS.get(doc_id)
    if d is None:
        raise ValueError(f"no open document {doc_id!r} - start one with doc_start or doc_open")
    return d


def _part(kind: str, content):
    """A slide / sheet given as a JSON string becomes an object; text stays text."""
    if kind in ("pptx", "xlsx"):
        if isinstance(content, str):
            try:
                content = json.loads(content)
            except ValueError:
                if kind == "pptx":  # plain text: a bullets slide, first line is the title
                    lines = [ln.strip(" -*\t") for ln in content.splitlines() if ln.strip()]
                    content = {"layout": "bullets", "title": lines[0] if lines else "", "bullets": lines[1:]}
                else:
                    raise ValueError("a sheet must be a JSON object: {\"name\", \"rows\": [[...]]}")
        if not isinstance(content, dict):
            raise ValueError("a slide or sheet must be one JSON object")
        return content
    return str(content or "")


def add(doc_id: str, content) -> str:
    d = _draft(doc_id)
    d["parts"].append(_part(d["kind"], content))
    d["dirty"] = True
    n = len(d["parts"])
    left = [o for o in d["outline"][n:]] if d["outline"] else []
    return f"added part {n} to {d['title']!r}" + (f"; outline left: {left[:6]}" if left else "")


def edit(doc_id: str, action: str, index: int, content=None) -> str:
    d = _draft(doc_id)
    i = int(index) - 1
    if action == "delete":
        if not 0 <= i < len(d["parts"]):
            raise ValueError(f"no part {index}; there are {len(d['parts'])}")
        d["parts"].pop(i)
    elif action == "replace":
        if not 0 <= i < len(d["parts"]):
            raise ValueError(f"no part {index}; there are {len(d['parts'])}")
        d["parts"][i] = _part(d["kind"], content)
    elif action == "insert":
        d["parts"].insert(max(0, min(i, len(d["parts"]))), _part(d["kind"], content))
    else:
        raise ValueError("action must be replace, insert or delete")
    d["dirty"] = True
    return f"{action}d part {index}; {len(d['parts'])} parts now"


def outline_of(doc_id: str) -> str:
    d = _draft(doc_id)
    lines = []
    for k, p in enumerate(d["parts"], 1):
        if isinstance(p, dict) and "text" in p and "_orig" in p and not isinstance(p["_orig"], int):
            # the section's words, so it can be changed without guessing what it says
            body = p["text"].strip()
            lines.append(f"{k}. [original] " + (body if len(body) <= 900 else body[:900] + f" ... ({len(body)} chars)"))
        elif isinstance(p, dict):
            lines.append(f"{k}. [{p.get('layout') or 'sheet'}] {p.get('title') or p.get('name') or ''}"
                         + (f" - {p['text'][:80]}" if p.get("text") else ""))
        else:
            body = str(p).strip()
            lines.append(f"{k}. " + (body if len(body) <= 900 else body[:900] + f" ... ({len(body)} chars)"))
    return "\n".join(lines) or "(empty)"


def finish(doc_id: str, overwrite: bool = False, show: bool = True, pdf: bool = False) -> str:
    d = _draft(doc_id)
    if not d["parts"]:
        raise ValueError("the document has no parts yet - add sections first")
    if d.get("saved"):  # finished before and changed since: the same file is updated, no copies
        path = d["saved"]
    elif d["source"] and overwrite:
        path = d["source"]
    else:
        path = documents._path(d["title"], d["kind"])
    build = {"docx": _build_docx, "pdf": _build_pdf, "pptx": _build_pptx, "xlsx": _build_xlsx}.get(d["kind"])
    if build:
        try:
            summary = build(d, path)
        except PermissionError:
            if not d.get("saved"):
                raise
            # the earlier version is open (Word or a PDF viewer locks it): a new copy instead
            path = documents._path(d["title"], d["kind"])
            d["saved"] = None
            summary = build(d, path) + "; the earlier file was open, so this is a new copy"
        if pdf and d["kind"] in ("docx", "pptx"):  # a PDF copy too, opened instead
            from . import render
            pdf_path = os.path.splitext(path)[0] + ".pdf"
            render._office_pdf(path, pdf_path)
            summary += f"; PDF copy {pdf_path}"
            d["saved"] = path
            path = pdf_path
    else:
        text = "\n\n".join(d["parts"])
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        summary = f"{len(text)} characters"
    d["dirty"] = False
    if not d.get("saved"):
        d["saved"] = path  # stays open: doc_edit + doc_finish again update this file
    if not show:
        _FINISHED.setdefault(threading.get_ident(), []).append(path)
    _MADE.setdefault(threading.get_ident(), []).append(path)
    if show and not documents._hidden():
        try:
            os.startfile(path)  # noqa: S606 - our own new file, opened in its app
        except OSError:
            pass
    return (f"saved {path} ({summary})" + (" and opened it" if show and not documents._hidden() else "")
            + f" - still editable as {doc_id}: doc_edit then doc_finish updates this same file")


# ------------------------------------------------------------------ open existing
def open_existing(path: str) -> str:
    path = os.path.abspath(os.path.expanduser(path))
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    if not os.path.isfile(path):
        raise ValueError(f"file not found: {path}")
    title = os.path.splitext(os.path.basename(path))[0]
    doc_id = start({"markdown": "md"}.get(ext, ext), title)
    d = _DRAFTS[doc_id]
    d["source"] = path
    if ext == "docx":
        d["parts"] = _docx_to_sections(path)
    elif ext == "pptx":
        d["template"] = path  # keep its look
        d["parts"] = _pptx_to_slides(path)
    elif ext in ("md", "txt"):
        text = open(path, encoding="utf-8", errors="replace").read()
        d["parts"] = [s for s in re.split(r"(?m)^(?=#{1,2} )", text) if s.strip()] or [text]
    else:
        del _DRAFTS[doc_id]
        raise ValueError("only .docx, .pptx, .md and .txt can be opened for editing")
    return doc_id


def _md_of_table(tbl) -> list:
    rows = [[c.text.strip().replace("\n", " ") for c in r.cells] for r in tbl.rows]
    if not rows:
        return []
    return ["| " + " | ".join(rows[0]) + " |", "|" + "---|" * len(rows[0])] + ["| " + " | ".join(r) + " |" for r in rows[1:]]


def _docx_to_sections(path: str) -> list:
    """Sections split at headings. Each keeps its ORIGINAL body elements (formatting,
    images, tables), so untouched sections are saved exactly as they were; the
    markdown text is a preview for the model."""
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    doc = Document(path)
    sections, cur_md, cur_xml = [], [], []
    for el in doc.element.body.iterchildren():
        tag = el.tag.rsplit("}", 1)[-1]
        if tag == "p":
            p = Paragraph(el, doc)
            style = (p.style.name or "").lower() if p.style is not None else ""
            m = re.match(r"heading (\d)", style)
            if m and (cur_md or cur_xml):
                sections.append({"_orig": cur_xml, "text": "\n".join(cur_md).strip()})
                cur_md, cur_xml = [], []
            prefix = "#" * int(m.group(1)) + " " if m else "# " if style == "title" else \
                ("1. " if "number" in style else "- ") if "list" in style else ""
            cur_md.append(prefix + p.text)
        elif tag == "tbl":
            cur_md += _md_of_table(Table(el, doc))
        elif tag == "sectPr":
            continue
        cur_xml.append(el)
    if cur_md or cur_xml:
        sections.append({"_orig": cur_xml, "text": "\n".join(cur_md).strip()})
    return sections


def _pptx_to_slides(path: str) -> list:
    """One part per slide, pointing at the ORIGINAL slide (kept as it is unless replaced)."""
    from pptx import Presentation
    slides = []
    for k, s in enumerate(Presentation(path).slides):
        texts = [sh.text_frame.text for sh in s.shapes if sh.has_text_frame and sh.text_frame.text.strip()]
        title = s.shapes.title.text if s.shapes.title is not None and s.shapes.title.has_text_frame else (texts[0] if texts else "")
        body = [ln for t in texts if t != title for ln in t.splitlines() if ln.strip()]
        kinds = {("chart" if sh.has_chart else "table" if sh.has_table else "picture" if sh.shape_type == 13 else "")
                 for sh in s.shapes} - {""}
        slides.append({"_orig": k, "layout": "original" + (f" with {', '.join(sorted(kinds))}" if kinds else ""),
                       "title": title, "text": " / ".join(body)[:200]})
    return slides


# ------------------------------------------------------------------ images
def _image(src: str) -> str:
    """A local image path for src (a file, or an http(s) address downloaded once)."""
    src = (src or "").strip()
    if re.match(r"https?://", src, re.I):
        ext = os.path.splitext(src.split("?")[0])[1][:5] or ".png"
        dest = os.path.join(tempfile.gettempdir(), "jarvis-img-" + uuid.uuid5(uuid.NAMESPACE_URL, src).hex[:12] + ext)
        if not os.path.exists(dest):
            req = urllib.request.Request(src, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as r, open(dest, "wb") as f:
                f.write(r.read(20_000_000))
        return dest
    path = os.path.abspath(os.path.expanduser(src))
    if not os.path.isfile(path):
        raise ValueError(f"image not found: {src}")
    return path


# ------------------------------------------------------------------ Word
_INLINE = re.compile(r"(\*\*[^*]+\*\*|\*[^*\s][^*]*\*|`[^`]+`|\[[^\]]+\]\([^)\s]+\))")


def _hyperlink(par, text: str, url: str):
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    r_id = par.part.relate_to(url, RT.HYPERLINK, is_external=True)
    link = OxmlElement("w:hyperlink")
    link.set(qn("r:id"), r_id)
    run = OxmlElement("w:r")
    props = OxmlElement("w:rPr")
    for tag, val in (("w:color", "1F5FBF"), ("w:u", "single")):
        el = OxmlElement(tag)
        el.set(qn("w:val"), val)
        props.append(el)
    run.append(props)
    t = OxmlElement("w:t")
    t.text = text
    t.set(qn("xml:space"), "preserve")
    run.append(t)
    link.append(run)
    par._p.append(link)


def _runs(par, text: str):
    for piece in _INLINE.split(text):
        if not piece:
            continue
        if piece.startswith("**") and piece.endswith("**"):
            par.add_run(piece[2:-2]).bold = True
        elif piece.startswith("`") and piece.endswith("`"):
            r = par.add_run(piece[1:-1])
            r.font.name = "Consolas"
        elif piece.startswith("[") and "](" in piece:
            label, url = piece[1:-1].split("](", 1)
            _hyperlink(par, label, url)
        elif piece.startswith("*") and piece.endswith("*") and len(piece) > 2:
            par.add_run(piece[1:-1]).italic = True
        else:
            par.add_run(piece)


def _table(doc, lines: list):
    rows = [[c.strip() for c in ln.strip().strip("|").split("|")] for ln in lines
            if not re.fullmatch(r"\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?", ln.strip())]
    if not rows:
        return
    width = max(len(r) for r in rows)
    table = doc.add_table(rows=len(rows), cols=width)
    table.style = "Light Grid Accent 1"
    for i, r in enumerate(rows):
        for j in range(width):
            cell = table.cell(i, j)
            cell.text = ""
            _runs(cell.paragraphs[0], r[j] if j < len(r) else "")
            if i == 0:
                for run in cell.paragraphs[0].runs:
                    run.bold = True
    doc.add_paragraph()


def markdown_to_docx(doc, text: str) -> dict:
    """Append markdown to a python-docx Document; returns counts of what was made."""
    from docx.enum.text import WD_BREAK
    from docx.shared import Inches
    made = {"headings": 0, "paragraphs": 0, "bullets": 0, "tables": 0, "images": 0}
    lines = text.splitlines()
    i = 0
    para = []

    def flush():
        if para:
            _runs(doc.add_paragraph(), " ".join(s.strip() for s in para))
            made["paragraphs"] += 1
            para.clear()

    while i < len(lines):
        raw = lines[i]
        line = raw.strip()
        if not line:
            flush()
        elif line.startswith("|"):
            flush()
            block = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                block.append(lines[i])
                i += 1
            _table(doc, block)
            made["tables"] += 1
            continue
        elif m := re.match(r"(#{1,6})\s+(.*)", line):
            flush()
            doc.add_heading(m.group(2).strip(), level=min(len(m.group(1)), 4))
            made["headings"] += 1
        elif m := re.match(r"!\[([^\]]*)\]\(([^)\s]+)\)", line):
            flush()
            try:
                doc.add_picture(_image(m.group(2)), width=Inches(6))
                if m.group(1):
                    cap = doc.add_paragraph(m.group(1))
                    cap.style = "Caption"
                made["images"] += 1
            except Exception as exc:  # a missing image must not lose the document
                doc.add_paragraph(f"[image not added: {str(exc)[:80]}]")
        elif m := re.match(r"(\s*)([-*+]|\d+[.)])\s+(.*)", raw):
            flush()
            level = min(len(m.group(1).replace("\t", "  ")) // 2, 2)
            numbered = m.group(2)[0].isdigit()
            style = ("List Number" if numbered else "List Bullet") + (f" {level + 1}" if level else "")
            _runs(doc.add_paragraph(style=style), m.group(3))
            made["bullets"] += 1
        elif line.startswith(">"):
            flush()
            _runs(doc.add_paragraph(style="Quote"), line.lstrip("> "))
            made["paragraphs"] += 1
        elif re.fullmatch(r"-{3,}|\\pagebreak|<pagebreak>", line):
            flush()
            doc.add_paragraph().add_run().add_break(WD_BREAK.PAGE)
        else:
            para.append(line)
        i += 1
    flush()
    return made


def _build_docx(d: dict, path: str) -> str:
    import copy
    from docx import Document
    from docx.shared import Pt
    if d["source"]:  # editing: same file's styles; untouched sections copied as they were
        doc = Document(d["source"])
        body = doc.element.body
        sect = body.find("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}sectPr")
        for el in list(body.iterchildren()):
            if el is not sect:
                body.remove(el)
        kept = 0
        for part in d["parts"]:
            if isinstance(part, dict) and "_orig" in part:
                for el in part["_orig"]:
                    (sect.addprevious if sect is not None else body.append)(copy.deepcopy(el))
                kept += 1
            else:
                markdown_to_docx(doc, part if isinstance(part, str) else part.get("text", ""))
        doc.save(path)
        return f"{kept} sections kept as they were, {len(d['parts']) - kept} new or changed"
    doc = Document(d["template"]) if d["template"] and d["template"].lower().endswith(".docx") else Document()
    if not d["template"]:
        normal = doc.styles["Normal"]
        normal.font.name, normal.font.size = "Calibri", Pt(11)
    if not d["source"] and not d["parts"][0].lstrip().startswith("# "):
        doc.add_heading(d["title"], level=0)
    total = {}
    for part in d["parts"]:
        for k, v in markdown_to_docx(doc, part).items():
            total[k] = total.get(k, 0) + v
    doc.save(path)
    return ", ".join(f"{v} {k}" for k, v in total.items() if v)


def _build_pdf(d: dict, path: str) -> str:
    """A formatted Word document, exported to PDF by Word itself."""
    from . import render
    tmp = os.path.join(tempfile.gettempdir(), f"jarvis-pdf-{uuid.uuid4().hex[:8]}.docx")
    try:
        summary = _build_docx(dict(d, source="", template=d["template"] if str(d["template"]).lower().endswith(".docx") else ""), tmp)
        render._office_pdf(tmp, path)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
    import pymupdf
    with pymupdf.open(path) as pdfdoc:
        pages = len(pdfdoc)
    return f"{pages} page{'s' if pages != 1 else ''}, {summary}"


# ------------------------------------------------------------------ PowerPoint
THEME = {"bg": "FFFFFF", "ink": "1F2A37", "muted": "5B6675", "accent": "2563EB", "accent2": "0EA5A4",
         "dark": "0F172A", "font": "Segoe UI", "font_title": "Segoe UI Semibold"}


def _rgb(hexstr):
    from pptx.dml.color import RGBColor
    return RGBColor.from_string(hexstr)


def _text(frame, lines, size, color=None, bold=False, font=None, levels=True):
    from pptx.util import Pt
    frame.word_wrap = True
    frame.clear()
    first = True
    for raw in lines:
        level = 0
        line = str(raw)
        if levels:
            m = re.match(r"(\s*)[-*•]?\s*(.*)", line)
            level = min(len(m.group(1)) // 2, 2)
            line = m.group(2)
        p = frame.paragraphs[0] if first else frame.add_paragraph()
        first = False
        p.level = level
        run = p.add_run()
        run.text = line
        run.font.size = Pt(size - 2 * level)
        run.font.bold = bold
        run.font.name = font or THEME["font"]
        run.font.color.rgb = _rgb(color or THEME["ink"])
        p.space_after = Pt(6)


def _fit(lines, base=22) -> int:
    """A body font size that keeps the text on the slide."""
    chars = sum(len(str(x)) for x in lines)
    return base if chars <= 320 else base - 2 if chars <= 480 else base - 4 if chars <= 650 else base - 6


def _bullets_text(lines):
    return ["• " + str(x).lstrip("-*• ").strip() if not re.match(r"\s{2,}", str(x)) else "    – " + str(x).strip(" -*•")
            for x in lines]


def _title_bar(slide, title, W):
    from pptx.util import Inches, Pt
    box = slide.shapes.add_textbox(Inches(0.6), Inches(0.35), W - Inches(1.2), Inches(1.0))
    _text(box.text_frame, [title], 30, THEME["ink"], font=THEME["font_title"], levels=False)
    bar = slide.shapes.add_shape(1, Inches(0.6), Inches(1.3), Inches(1.2), Pt(4))
    bar.fill.solid()
    bar.fill.fore_color.rgb = _rgb(THEME["accent"])
    bar.line.fill.background()


def _chart(slide, spec, x, y, w, h):
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE, XL_LEGEND_POSITION
    kind = {"bar": XL_CHART_TYPE.BAR_CLUSTERED, "column": XL_CHART_TYPE.COLUMN_CLUSTERED,
            "line": XL_CHART_TYPE.LINE_MARKERS, "pie": XL_CHART_TYPE.PIE,
            "doughnut": XL_CHART_TYPE.DOUGHNUT}.get(str(spec.get("type", "column")).lower(), XL_CHART_TYPE.COLUMN_CLUSTERED)
    data = CategoryChartData()
    data.categories = [str(c) for c in spec.get("categories", [])]
    for s in spec.get("series", []):
        data.add_series(str(s.get("name", "")), [float(v) for v in s.get("values", [])])
    chart = slide.shapes.add_chart(kind, x, y, w, h, data).chart
    chart.has_legend = len(spec.get("series", [])) > 1 or kind in (XL_CHART_TYPE.PIE, XL_CHART_TYPE.DOUGHNUT)
    if chart.has_legend:
        chart.legend.position = XL_LEGEND_POSITION.BOTTOM
        chart.legend.include_in_layout = False


def _slide(deck, spec: dict, W, H, blank, themed: bool = True):
    from pptx.util import Inches, Pt
    layout = str(spec.get("layout", "bullets")).lower().replace("-", "_")
    title = str(spec.get("title", ""))
    slide = deck.slides.add_slide(blank)
    if themed or layout in ("title", "section"):  # an edited or templated deck keeps its own background
        bg = slide.background.fill
        bg.solid()
        bg.fore_color.rgb = _rgb(THEME["dark"] if layout in ("title", "section") else THEME["bg"])
    body_top, body_h = Inches(1.6), H - Inches(2.1)
    if layout in ("title", "section"):
        box = slide.shapes.add_textbox(Inches(0.9), H / 2 - Inches(1.3), W - Inches(1.8), Inches(1.6))
        _text(box.text_frame, [title], 40 if layout == "title" else 34, "FFFFFF", font=THEME["font_title"], levels=False)
        sub = spec.get("subtitle") or (spec.get("bullets") or [""])[0]
        if sub:
            box = slide.shapes.add_textbox(Inches(0.9), H / 2 + Inches(0.4), W - Inches(1.8), Inches(1.0))
            _text(box.text_frame, [sub], 20, "CBD5E1", levels=False)
        bar = slide.shapes.add_shape(1, Inches(0.9), H / 2 + Inches(0.25), Inches(1.6), Pt(5))
        bar.fill.solid()
        bar.fill.fore_color.rgb = _rgb(THEME["accent2"])
        bar.line.fill.background()
    else:
        _title_bar(slide, title, W)
        if layout == "two_column":
            gap = Inches(0.4)
            colw = (W - Inches(1.2) - gap) / 2
            for k, key in enumerate(("left", "right")):
                col = spec.get(key) or {}
                lines = col.get("bullets", col) if isinstance(col, dict) else col
                x = Inches(0.6) + k * (colw + gap)
                y = body_top
                if isinstance(col, dict) and col.get("heading"):
                    hb = slide.shapes.add_textbox(x, y, colw, Inches(0.6))
                    _text(hb.text_frame, [col["heading"]], 22, THEME["accent"], bold=True, levels=False)
                    y += Inches(0.6)
                tb = slide.shapes.add_textbox(x, y, colw, body_h - (y - body_top))
                _text(tb.text_frame, _bullets_text(lines or []), _fit(lines or [], 20))
        elif layout == "table":
            rows = spec.get("rows") or []
            if rows:
                width = max(len(r) for r in rows)
                shape = slide.shapes.add_table(len(rows), width, Inches(0.6), body_top, W - Inches(1.2),
                                               min(body_h, Inches(0.45) * len(rows)))
                size = 16 if len(rows) <= 6 else 13 if len(rows) <= 10 else 11
                for i, r in enumerate(rows):
                    for j in range(width):
                        cell = shape.table.cell(i, j)
                        _text(cell.text_frame, [str(r[j]) if j < len(r) else ""], size,
                              "FFFFFF" if i == 0 else THEME["ink"], bold=i == 0, levels=False)
        elif layout == "chart":
            _chart(slide, spec.get("chart") or {}, Inches(0.8), body_top, W - Inches(1.6), body_h)
        elif layout == "quote":
            box = slide.shapes.add_textbox(Inches(1.2), body_top + Inches(0.4), W - Inches(2.4), Inches(2.6))
            _text(box.text_frame, ["“" + str(spec.get("quote", "")) + "”"], 28, THEME["ink"], levels=False)
            if spec.get("by"):
                box = slide.shapes.add_textbox(Inches(1.2), body_top + Inches(3.1), W - Inches(2.4), Inches(0.6))
                _text(box.text_frame, ["— " + str(spec["by"])], 18, THEME["muted"], levels=False)
        elif layout == "image":
            lines = spec.get("bullets") or []
            imgw = (W - Inches(1.2)) * (0.55 if lines else 1.0)
            try:
                pic = slide.shapes.add_picture(_image(str(spec.get("image", ""))), Inches(0.6), body_top, width=imgw)
                if pic.height > body_h:  # keep the picture on the slide, aspect kept
                    ratio = body_h / pic.height
                    pic.height, pic.width = int(body_h), int(pic.width * ratio)
            except Exception as exc:
                tb = slide.shapes.add_textbox(Inches(0.6), body_top, imgw, Inches(1))
                _text(tb.text_frame, [f"[image not added: {str(exc)[:60]}]"], 14, THEME["muted"], levels=False)
            if lines:
                tb = slide.shapes.add_textbox(Inches(0.6) + imgw + Inches(0.3), body_top,
                                              W - imgw - Inches(1.5), body_h)
                _text(tb.text_frame, _bullets_text(lines), _fit(lines, 18))
        else:  # bullets
            lines = spec.get("bullets") or []
            tb = slide.shapes.add_textbox(Inches(0.6), body_top, W - Inches(1.2), body_h)
            _text(tb.text_frame, _bullets_text(lines), _fit(lines))
    if spec.get("notes"):
        slide.notes_slide.notes_text_frame.text = str(spec["notes"])
    return slide


def _build_pptx(d: dict, path: str) -> str:
    from pptx import Presentation
    from pptx.util import Inches
    if d["source"]:  # editing: untouched slides stay exactly as they were, in the new order
        deck = Presentation(d["source"])
        ids = deck.slides._sldIdLst
        originals = list(ids)
        blank = deck.slide_layouts[6] if len(deck.slide_layouts) > 6 else deck.slide_layouts[-1]
        order = []
        for spec in d["parts"]:
            if "_orig" in spec:
                order.append(originals[spec["_orig"]])
            else:
                _slide(deck, spec, deck.slide_width, deck.slide_height, blank, themed=False)
                order.append(ids[-1])
        for el in list(ids):
            ids.remove(el)
        for el in order:
            ids.append(el)
        for el in originals:
            if el not in order:
                deck.part.drop_rel(el.rId)
        deck.save(path)
        kept = sum(1 for p in d["parts"] if "_orig" in p)
        return f"{len(order)} slides ({kept} kept as they were, {len(order) - kept} new or changed)"
    if d["template"]:
        deck = Presentation(d["template"])
    else:
        deck = Presentation()
        deck.slide_width, deck.slide_height = Inches(13.333), Inches(7.5)
    blank = deck.slide_layouts[6] if len(deck.slide_layouts) > 6 else deck.slide_layouts[-1]
    parts = list(d["parts"])
    if not parts or str(parts[0].get("layout", "")).lower() != "title":
        parts.insert(0, {"layout": "title", "title": d["title"]})
    for spec in parts:
        _slide(deck, spec, deck.slide_width, deck.slide_height, blank, themed=not d["template"])
    deck.save(path)
    noted = sum(1 for p in parts if p.get("notes"))
    return f"{len(parts)} slides, {noted} with speaker notes"


# ------------------------------------------------------------------ Excel
def _build_xlsx(d: dict, path: str) -> str:
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, LineChart, PieChart, Reference
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    wb = Workbook()
    wb.remove(wb.active)
    made = []
    for k, spec in enumerate(d["parts"], 1):
        ws = wb.create_sheet(str(spec.get("name") or f"Sheet{k}")[:31])
        rows = spec.get("rows") or []
        for r in rows:
            ws.append([c for c in r])
        if rows:
            for cell in ws[1]:
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor="2563EB")
            ws.freeze_panes = "A2"
            for j in range(1, max(len(r) for r in rows) + 1):
                width = max(len(str(r[j - 1])) if j <= len(r) else 0 for r in rows)
                ws.column_dimensions[get_column_letter(j)].width = min(60, max(10, width + 2))
        for col, fmt in (spec.get("number_formats") or {}).items():
            for cell in ws[col][1:]:
                cell.number_format = fmt
        ch = spec.get("chart")
        if ch and rows:
            kind = str(ch.get("type", "bar")).lower()
            chart = LineChart() if kind == "line" else PieChart() if kind == "pie" else BarChart()
            chart.title = ch.get("title") or ws.title
            first, last = ch.get("data_cols", "B:B").split(":") if ":" in ch.get("data_cols", "B:B") else (ch["data_cols"],) * 2
            c1 = ws[first + "1"].column
            c2 = ws[last + "1"].column
            data = Reference(ws, min_col=c1, max_col=c2, min_row=1, max_row=len(rows))
            cats_col = ws[ch.get("categories_col", "A") + "1"].column
            cats = Reference(ws, min_col=cats_col, min_row=2, max_row=len(rows))
            chart.add_data(data, titles_from_data=True)
            chart.set_categories(cats)
            ws.add_chart(chart, get_column_letter(max(len(r) for r in rows) + 2) + "2")
        formulas = sum(1 for r in rows for c in r if isinstance(c, str) and c.startswith("="))
        made.append(f"{ws.title}: {len(rows)} rows" + (f", {formulas} formulas" if formulas else "") + (", chart" if ch else ""))
    wb.save(path)
    return "; ".join(made)
