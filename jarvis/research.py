"""Research with sources (work mode): search, read PDFs, keep notes, check citations.

Every page or PDF text Jarvis reads in a task is remembered (per task, like the
rest of the web state). A note is accepted only when its quote really appears in
what was read from that source, so a cited fact always traces back to a page
that was actually opened - never to the model's memory.
"""

import io
import json
import os
import re
import urllib.parse
import urllib.request

from . import web

_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                     "Chrome/131.0 Safari/537.36", "Accept-Language": "en"}


def _reads() -> dict:
    return web._state("reads")


def _notes() -> list:
    return web._state("notes")


def reset() -> None:
    _reads().clear()
    _notes().clear()


def remember(url: str, text: str) -> None:
    web._remember_read(url, text)


def _norm(s: str) -> str:
    """Text for quote matching: the same words, whatever the formatting (link markup, footnote
    marks, dash and quote styles, emphasis, spacing)."""
    s = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", s or "")           # [text](url) -> text
    s = re.sub(r"\[(?:\d+|[a-z]|citation needed|note \d+)\]", "", s, flags=re.I)  # footnote marks
    s = re.sub(r"[\u2010-\u2015\u2212]", "-", s)                       # dashes and hyphens
    s = re.sub(r"[\u2018\u2019\u02bc]", "'", re.sub(r"[\u201c\u201d]", '"', s))
    s = re.sub(r"[*_`]+", "", s)
    return " ".join(s.lower().split())


def _closest(text: str, quote: str) -> str:
    """The sentence of the page that shares the most words with the quote (to copy exactly)."""
    words = set(re.findall(r"[a-z0-9]{3,}", quote.lower()))
    best, score = "", 0
    for sent in re.split(r"(?<=[.!?])\s+|\n+", re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)):
        sent = sent.strip()
        if 20 <= len(sent) <= 400:
            hit = len(words & set(re.findall(r"[a-z0-9]{3,}", sent.lower())))
            if hit > score:
                best, score = sent, hit
    return best if score >= max(2, len(words) // 3) else ""


# ------------------------------------------------------------------ search
def _real_url(href: str) -> str:
    """Bing's click-tracking link -> the page's own address (u=a1<base64url>)."""
    import base64
    q = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
    u = (q.get("u") or [""])[0]
    if "bing.com/ck/" in href and u.startswith("a1"):
        try:
            raw = u[2:] + "=" * (-len(u[2:]) % 4)
            return base64.urlsafe_b64decode(raw).decode("utf-8", "replace")
        except (ValueError, UnicodeError):
            pass
    return href


def _bing_in_browser(query: str) -> list:
    """A Bing search in Jarvis's browser (Ego), read from the page itself. (DuckDuckGo's
    plain page now answers automated requests with a human check, so it is not used.)"""
    with web._own_tab():
        before = next((t["id"] for t in web._tabs() if t["cur"]), None)
        web._call("agent_browser_tab_new", {})  # its own tab: the page being worked on stays as it is
        try:
            return _bing_results(query)
        finally:
            try:
                web._call("agent_browser_tab_close", {})
                if before is not None:
                    web._call("agent_browser_tab_switch", {"tab": before})
            except Exception:
                pass
            web._forget()


def _bing_results(query: str) -> list:
    web._load("the search page", "agent_browser_open", {"url": "https://www.bing.com/search?q=" + urllib.parse.quote_plus(query)})
    val = web._js("JSON.stringify([...document.querySelectorAll('li.b_algo')].slice(0,10).map(li=>{"
                  "const a=li.querySelector('h2 a');const p=li.querySelector('.b_caption p, p');"
                  "return a?{title:(a.textContent||'').trim(),url:a.href,snippet:p?(p.textContent||'').trim():''}:null})"
                  ".filter(Boolean))")
    data = json.loads(val) if isinstance(val, str) else val
    if not isinstance(data, list):
        return []
    for r in data:
        r["url"] = _real_url(r.get("url", ""))
    return [r for r in data if r.get("url", "").startswith("http")]


def _wikipedia(query: str, limit: int = 8) -> list:
    """Wikipedia's own search service: made for programs, so it never shows a robot check."""
    url = ("https://en.wikipedia.org/w/api.php?action=query&list=search&format=json&srlimit=%d&srsearch=%s"
           % (limit, urllib.parse.quote_plus(query)))
    req = urllib.request.Request(url, headers={"User-Agent": "Jarvis-assistant/1.0 (personal research tool)"})
    with urllib.request.urlopen(req, timeout=15) as r:
        hits = json.load(r).get("query", {}).get("search", [])
    clean = lambda t: re.sub(r"<[^>]+>", "", t or "").replace("&quot;", '"').replace("&amp;", "&")
    return [{"title": h["title"], "url": "https://en.wikipedia.org/wiki/" + urllib.parse.quote(h["title"].replace(" ", "_")),
             "snippet": clean(h.get("snippet"))} for h in hits]


def _relevant(results: list, query: str) -> bool:
    """Do the results mention the question at all? (A browser flagged as automated gets junk pages.)"""
    words = {w for w in re.findall(r"[a-z0-9]{4,}", query.lower())}
    if not words:
        return bool(results)
    hit = sum(1 for r in results[:6] if words & set(re.findall(r"[a-z0-9]{4,}", (r["title"] + " " + r["snippet"]).lower())))
    return hit >= min(2, len(results))


def _tavily(query: str, limit: int = 6) -> list:
    """Tavily: a search service made for AI agents - results come with extracts of each page."""
    from . import config
    if not config.TAVILY_API_KEY:
        return []
    body = json.dumps({"query": query, "max_results": limit, "search_depth": "basic"}).encode("utf-8")
    req = urllib.request.Request("https://api.tavily.com/search", data=body, method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {config.TAVILY_API_KEY}"})
    with urllib.request.urlopen(req, timeout=12) as r:
        hits = json.load(r).get("results", [])
    out = []
    for h in hits:
        if h.get("url"):
            out.append({"title": h.get("title") or "", "url": h["url"], "snippet": (h.get("content") or "").strip()})
            remember(h["url"], h.get("content") or "")  # the extract counts as read (it is the page's own text)
    return out


def _ddgs(query: str, limit: int = 8) -> list:
    """DuckDuckGo through the free ddgs library: no key (can be rate-limited under heavy use)."""
    from ddgs import DDGS
    return [{"title": h.get("title") or "", "url": h.get("href") or "", "snippet": h.get("body") or ""}
            for h in DDGS(timeout=10).text(query, max_results=limit) if h.get("href")]


def search(query: str, limit: int = 8) -> str:
    query = " ".join(str(query or "").split())
    if not query:
        return "ERROR: give a search query"
    results, why, source = [], "", "web"
    for name, fn in (("Tavily", _tavily), ("DuckDuckGo", _ddgs)):  # no browser at all
        try:
            results = fn(query)
        except Exception as exc:
            why += f"{name} failed: {str(exc)[:60]}; "
        if results:
            break
    if not results and web._mode() == "ego":  # Ego is a normal browser: the web search works there
        try:
            results = _bing_in_browser(query)
        except Exception as exc:
            why = f"browser search failed: {str(exc)[:80]}"
        if results and not _relevant(results, query):
            results, why = [], "the web search answered with unrelated pages"
    if not results:  # other browsers are served junk or robot checks: Wikipedia's search instead
        try:
            results, source = _wikipedia(query, limit), "Wikipedia"
        except Exception as exc:
            why += f"; Wikipedia search failed: {str(exc)[:80]}"
    if not results:
        return f"ERROR: no search results ({why.strip('; ') or 'none found'}) - try other words"
    lines = [f"{k}. {r['title'][:120]}\n   {r['url']}\n   {r['snippet'][:600]}" for k, r in enumerate(results[:limit], 1)]
    return (f"search results for {query!r} - answer from these extracts when they settle it; read a page for more:\n"
            + "\n".join(lines))


# ------------------------------------------------------------------ PDFs
def read_pdf(source: str, pages: str = "", limit: int = 20000) -> str:
    from pypdf import PdfReader
    source = str(source or "").strip()
    if re.match(r"https?://", source, re.I):
        req = urllib.request.Request(source, headers=_UA)
        with urllib.request.urlopen(req, timeout=30) as r:
            data = r.read(60_000_000)
        reader = PdfReader(io.BytesIO(data))
    else:
        path = os.path.abspath(os.path.expanduser(source))
        from . import tools
        from pathlib import Path
        if tools._private(Path(path)):
            return "ERROR: that file is in a private location"
        if not os.path.isfile(path):
            return f"ERROR: file not found: {source}"
        reader = PdfReader(path)
    total = len(reader.pages)
    want = range(total)
    m = re.fullmatch(r"\s*(\d+)\s*(?:-\s*(\d+))?\s*", pages or "")
    if m:
        a = int(m.group(1)) - 1
        b = int(m.group(2) or m.group(1))
        want = range(max(0, a), min(total, b))
    text = "\n\n".join(f"[page {i + 1}]\n" + (reader.pages[i].extract_text() or "") for i in want)
    remember(source, text)
    more = f"\n... ({len(text) - limit} more characters: read with pages=\"a-b\")" if len(text) > limit else ""
    return f"{source} - {total} pages\n" + text[:limit] + more


# ------------------------------------------------------------------ notes and citations
def note(fact: str, source: str, quote: str) -> str:
    source, quote, fact = str(source or "").strip(), str(quote or "").strip(), str(fact or "").strip()
    if not (source and quote and fact):
        return "ERROR: a note needs fact, source and quote"
    texts = {u: t for u, t in _reads().items()}
    text = texts.get(source)
    if text is None:  # the same page under a slightly different address
        base = lambda u: re.sub(r"^https?://(www\.)?|[#?].*$|/$", "", u.lower())
        text = next((t for u, t in texts.items() if base(u) == base(source)), None)
    if text is None:
        read = ", ".join(list(texts)[:8]) or "nothing yet"
        return f"ERROR: {source} was not read in this task (read so far: {read}) - read it first, then note"
    if _norm(quote) not in _norm(text):
        near = _closest(text, quote)
        return ("ERROR: that quote is not in the text read from that source." + (
            f" The closest sentence there is: \"{near}\" - note it with a short exact part of that sentence, "
            "or drop the fact if the page does not support it." if near else
            " The page does not say this - use only facts the page states, quoted exactly."))
    for k, n in enumerate(_notes(), 1):
        if n["source"] == source and n["quote"] == quote:
            return f"already noted as [{k}]"
    _notes().append({"fact": fact, "source": source, "quote": quote})
    return f"noted [{len(_notes())}]: {fact[:100]}"


def check_citations(text: str = "") -> str:
    """Which [n] in the text have a checked note behind them, plus the reference list."""
    notes = _notes()
    if not notes:
        return "no notes yet - read sources and save facts with note before citing"
    used = sorted({int(n) for n in re.findall(r"\[(\d{1,3})\]", text or "")})
    bad = [n for n in used if not 1 <= n <= len(notes)]
    sources = list(dict.fromkeys(n["source"] for n in notes))
    refs = "\n".join(f"{k}. {s}" for k, s in enumerate(sources, 1))
    by_note = "; ".join(f"[{k}] -> source {sources.index(n['source']) + 1}" for k, n in enumerate(notes, 1))
    head = (f"citations NOT backed by a note: {bad} - remove them or note a source first.\n" if bad
            else (f"all {len(used)} cited note numbers are backed by checked quotes.\n" if used else ""))
    return (head + f"notes: {by_note}\nReferences (paste as the last section; cite by note number or renumber "
                   f"to these source numbers):\n{refs}")
