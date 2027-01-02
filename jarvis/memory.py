"""Memory — what Jarvis remembers.

Everything is written to one SQLite file (memory.db), which stays the record:

    episode   every exchange: what you asked, what it answered
    fact      things worth keeping: "Sam prefers tea", "the wifi password is ..."
    chunk     pieces of documents, for RAG (open-book answers)

Searching goes through a vector database (LanceDB, the folder next to
memory.db), which holds an embedding of each row: numbers that represent the
*meaning* of the text, from a model that reads English, Urdu, Hindi and others.
The index is filled from memory.db and can be deleted and rebuilt at any time.

If the embedding library is not available, we fall back to a simple
word-hash vector — weaker, but the program still works.
"""

import hashlib
import json
import math
import os
import re
import contextlib
import sqlite3
import threading
import time
from pathlib import Path

from . import config

DB = config.ROOT / "memory.db"
MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"

DIM = 384
KEPT = ("fact", "past", "chunk", "note")  # everything but past conversations
MIN_SCORE = 0.25  # recalled into a request only from here up
_embedder = "unset"


def _hash_vector(text: str, dim: int = 256) -> list:
    """Fallback embedding: count hashed words. No real meaning, but stable."""
    v = [0.0] * dim
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        # hashlib, not hash(): that one changes with every program start
        v[int.from_bytes(hashlib.sha1(word.encode("utf-8")).digest()[:4], "big") % dim] += 1.0
    return v


_loading = threading.Lock()


def _get_embedder():
    """Load the local embedding model once. Returns None if unavailable."""
    global _embedder
    if _embedder != "unset":
        return _embedder
    with _loading:  # a request during the start-up warm-up waits for it instead of loading a second copy
        if _embedder == "unset":
            try:
                from fastembed import TextEmbedding

                _embedder = TextEmbedding(model_name=MODEL)
            except Exception:
                _embedder = None
    return _embedder


def _unit(v) -> list:
    n = math.sqrt(sum(float(x) * float(x) for x in v)) or 1.0
    return [float(x) / n for x in v]


def embed(texts: list) -> list:
    """Vectors of length 1, so a dot product is their likeness (not every model returns them so)."""
    model = None if LITE else _get_embedder()
    if model is not None:
        try:
            return [_unit(v) for v in model.embed(texts)]
        except Exception:
            pass
    return [_unit(_hash_vector(t)) for t in texts]


def _conn():
    conn = sqlite3.connect(DB)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS items ("
        "id INTEGER PRIMARY KEY, kind TEXT, source TEXT, text TEXT, vec TEXT, ts REAL)"
    )
    return conn


def _add(kind: str, text: str, source: str = "") -> None:
    text = (text or "").strip()
    if not text:
        return
    vec = embed([text])[0]
    with _conn() as conn:
        conn.execute(
            "INSERT INTO items (kind, source, text, vec, ts) VALUES (?,?,?,?,?)",
            (kind, source, text, json.dumps(vec), time.time()),
        )
    if kind == "fact":
        _invalidate_cache()  # a new fact must show up immediately


_quiet = threading.local()


@contextlib.contextmanager
def no_episodes():
    """This thread's exchanges are not remembered (a long job's rounds are Jarvis talking to itself)."""
    before, _quiet.on = getattr(_quiet, "on", False), True
    try:
        yield
    finally:
        _quiet.on = before


def remember_episode(user_text: str, answer: str) -> None:
    if getattr(_quiet, "on", False):
        return
    # Dedup: skip if the most recent episode is nearly identical.
    combined = f"You: {user_text}\nJarvis: {answer}"
    with _conn() as conn:
        row = conn.execute(
            "SELECT text FROM items WHERE kind='episode' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    if row and _similar_enough(row[0], combined):
        return
    _add("episode", combined)


def remember_fact(text: str) -> None:
    # Dedup: skip if this exact fact already exists.
    with _conn() as conn:
        row = conn.execute(
            "SELECT 1 FROM items WHERE kind='fact' AND text=? LIMIT 1", (text,)
        ).fetchone()
    if row:
        return
    _add("fact", text)
    _invalidate_cache()


def chunk_text(text: str, size: int = 700) -> list:
    """Cut a document into paragraph-sized pieces (~size characters each)."""
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    chunks, cur = [], ""
    for p in paras:
        if cur and len(cur) + len(p) > size:
            chunks.append(cur)
            cur = p
        else:
            cur = (cur + "\n\n" + p).strip()
    if cur:
        chunks.append(cur)
    return chunks


def ingest(path: str) -> str:
    """Read a text file, cut it into chunks, store each with its embedding."""
    p = Path(path)
    if not p.exists():
        return f"ERROR: no such file: {path}"
    raw = p.read_text(encoding="utf-8", errors="replace")
    pieces = chunk_text(raw)
    for piece in pieces:
        _add("chunk", piece, source=p.name)
    return f"ingested {p.name}: {len(pieces)} chunks"


# ---------------------------------------------------------------- vector index
facts_version = 0  # goes up when a fact is saved (brain rebuilds its system prompt)
_lock = threading.Lock()
_index = None  # (path of the index, LanceDB table or None, ids it holds)


def _invalidate_cache():
    global _facts_cache, facts_version
    facts_version += 1
    # facts_text() has its own cache; without this a fact saved by the `remember`
    # tool stayed invisible until the process restarted.
    _facts_cache = None


def _vector(v: list) -> list:
    """Fixed length (the hash fallback is shorter than the model's); embed() already made it unit size."""
    return (list(v) + [0.0] * DIM)[:DIM]


def _table():
    """The index, brought up to date with memory.db: new rows embedded, deleted ones dropped."""
    global _index
    import lancedb

    path = str(Path(DB).with_suffix(".lance"))
    if _index is None or _index[0] != path:
        db = lancedb.connect(path)
        table = db.open_table("items") if "items" in db.table_names() else None
        if table is not None:
            table.optimize()  # each new row added a small file: merge them once per start
        held = {r["id"] for r in table.search().select(["id"]).limit(10 ** 9).to_list()} if table is not None else set()
        _index = (path, table, held)
    _path, table, held = _index
    with _conn() as conn:
        now = {r[0] for r in conn.execute("SELECT id FROM items")}
        missing = sorted(now - held)
        rows = []
        for i in range(0, len(missing), 500):
            part = missing[i:i + 500]
            rows += conn.execute("SELECT id, kind, source, text FROM items WHERE id IN (%s)" % ",".join("?" * len(part)),
                                 part).fetchall()
    gone = held - now
    if gone and table is not None:
        table.delete("id IN (%s)" % ",".join(str(int(i)) for i in gone))
        held -= gone
    if rows:
        vectors = embed([r[3] for r in rows])
        data = [{"id": r[0], "kind": r[1], "source": r[2] or "", "text": r[3], "vector": _vector(v)}
                for r, v in zip(rows, vectors)]
        if table is None:
            table = lancedb.connect(path).create_table("items", data=data, mode="overwrite")
        else:
            table.add(data)
        held.update(r[0] for r in rows)
    _index = (path, table, held)
    return table


def facts_like(query: str, k: int = 8) -> list:
    """[(id, text)] of the saved facts nearest to the query."""
    with _conn() as conn:
        ids = dict((t, i) for i, t in conn.execute("SELECT id, text FROM items WHERE kind='fact'"))
    return [(ids[t], t) for _s, _k, _src, t in search(query, k, kinds=("fact",)) if t in ids]


def replace_fact(fact_id: int, text: str) -> None:
    """A fact that is no longer true: the new one takes its place, the old one is kept as past."""
    with _conn() as conn:
        row = conn.execute("SELECT text FROM items WHERE id=? AND kind='fact'", (fact_id,)).fetchone()
    remember_fact(text)
    if row and row[0] != text:
        _add("past", row[0])
        with _conn() as conn:  # last: SQLite gives a deleted last row's number to the next one, which the index would miss
            conn.execute("DELETE FROM items WHERE id=?", (fact_id,))
        _invalidate_cache()


LITE = os.environ.get("JARVIS_LITE", "") == "1"  # a small server: no embedding model and no vector database


def _search_lite(q: str, k: int, kinds) -> list:
    qv = _unit(_hash_vector(q))
    with _conn() as conn:
        rows = conn.execute("SELECT kind, source, text FROM items ORDER BY id DESC LIMIT 2000").fetchall()
    hits = [(sum(a * b for a, b in zip(qv, _unit(_hash_vector(t)))), kind, src or "", t)
            for kind, src, t in rows if not kinds or kind in kinds]
    return sorted(hits, key=lambda h: -h[0])[:k]


def search(query: str, k: int = 5, min_score: float = 0.0, kinds: tuple = ()) -> list:
    """The k most similar items to the query (of these kinds, or all). Returns [(score, kind, source, text)]."""
    q = (query or "").strip()
    if not q:
        return []
    if LITE:
        return [h for h in _search_lite(q, k, kinds) if h[0] >= min_score]
    qv = _vector(embed([q])[0])
    with _lock:
        table = _table()
        if table is None:
            return []
        look = table.search(qv).distance_type("cosine")
        if kinds:  # chosen before the nearest are taken: hundreds of conversations must not crowd out a fact
            look = look.where("kind IN (%s)" % ",".join(f"'{kind}'" for kind in kinds), prefilter=True)
        found = look.limit(k).to_list()
    hits = [(1.0 - float(r["_distance"]), r["kind"], r["source"], r["text"]) for r in found]
    return [h for h in hits if h[0] >= min_score]


def recall_text(query: str, k: int = 4, min_score: float = MIN_SCORE, episodes: bool = True) -> str:
    """Plain-text memories for the prompt. Empty string if nothing is relevant.

    On this model a right memory typically scores about 0.36 and a wrong one 0.13.
    """
    hits = search(query, k=k, min_score=min_score, kinds=() if episodes else KEPT)
    if not hits:
        return ""
    lines = []
    for score, kind, source, text in hits:
        text = text.replace("\n", " ")[:400]
        lines.append(f"- ({'no longer true' if kind == 'past' else kind}{' ' + source if source else ''}) {text}")
    return "\n".join(lines)


# ---------------------------------------------------------------- facts cache

_facts_cache = None
_facts_ts = 0.0


def facts_text(limit: int = 40, chars: int = 4000) -> str:
    """The newest facts about the user — the standing profile, always in view. Older ones are
    found by meaning when a request needs them (recall_text).

    Cached: facts rarely change, so we avoid a DB query on every turn.
    The cache is invalidated when a new fact is added (via _invalidate_cache).
    """
    global _facts_cache
    if _facts_cache is not None:
        return _facts_cache
    with _conn() as conn:
        rows = conn.execute(
            "SELECT text FROM items WHERE kind='fact' ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    lines = []
    for (text,) in rows:
        chars -= len(text) + 3
        if chars < 0:
            break
        lines.append("- " + text)
    _facts_cache = "\n".join(reversed(lines))
    return _facts_cache


def stats() -> str:
    with _conn() as conn:
        rows = conn.execute("SELECT kind, COUNT(*) FROM items GROUP BY kind").fetchall()
    if not rows:
        return "memory is empty"
    return ", ".join(f"{kind}: {n}" for kind, n in rows)


def _similar_enough(a: str, b: str) -> bool:
    """Quick text similarity check for episode dedup — token overlap >= 0.9."""
    a_words = set(re.findall(r"[a-z0-9]+", a.lower()))
    b_words = set(re.findall(r"[a-z0-9]+", b.lower()))
    if not a_words or not b_words:
        return False
    overlap = len(a_words & b_words) / len(a_words | b_words)
    return overlap >= 0.9
