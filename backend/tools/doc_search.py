"""Search and read uploaded documents: BM25 ranking over passages, and citation checks."""
from __future__ import annotations

import math
from collections import Counter
from typing import Any

from ingest.documents import normalise, tokens


def resolve(ws, ref: str) -> str | None:
    """A document id from its id or its file name (case-insensitive)."""
    docs = ws.documents()
    if ref in docs:
        return ref
    low = ref.strip().lower()
    return next((d for d, info in docs.items() if info["filename"].lower() == low or d.lower() == low), None)


def search(ws, query: str, document: str | None = None, limit: int = 6) -> list[dict[str, Any]]:
    doc_ids = [document] if document else list(ws.documents())
    corpus = [(d, p) for d in doc_ids for p in ws.passages(d)]
    if not corpus:
        return []
    q = tokens(query)
    docs_tokens = [Counter(tokens((p["heading"] or "") + " " + p["text"])) for _, p in corpus]
    n = len(corpus)
    avg = sum(sum(c.values()) for c in docs_tokens) / n
    df = Counter(t for c in docs_tokens for t in set(c))
    k1, b = 1.4, 0.75
    scored = []
    for (d, p), tf in zip(corpus, docs_tokens):
        length = sum(tf.values()) or 1
        score = 0.0
        for t in set(q):
            if t in tf:
                idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
                score += idf * tf[t] * (k1 + 1) / (tf[t] + k1 * (1 - b + b * length / avg))
        if score > 0:
            scored.append((score, d, p))
    scored.sort(key=lambda x: -x[0])
    files = ws.documents()
    return [{"document": d, "file": files[d]["filename"], "passage": p["id"], "heading": p["heading"],
             "page": p["page"], "score": round(s, 2), "text": p["text"][:900]} for s, d, p in scored[:limit]]


def check_quote(ws, document: str, passage: str, quote: str) -> dict[str, Any]:
    """Is the quote really in that passage? Returns the citation with verified, file and heading filled in."""
    doc = resolve(ws, document)
    out = {"document": document, "passage": passage, "quote": quote, "verified": False}
    if doc is None:
        return {**out, "problem": f"unknown document {document}"}
    psg = next((p for p in ws.passages(doc) if p["id"] == passage), None)
    if psg is None:
        return {**out, "document": doc, "problem": f"{doc} has no passage {passage}"}
    q = normalise(quote).strip(" .\"'…")
    ok = bool(q) and q in normalise(psg["text"])
    return {**out, "document": doc, "file": ws.documents()[doc]["filename"], "heading": psg["heading"],
            "page": psg["page"], "verified": ok, **({} if ok else {"problem": "quote not found in that passage"})}
