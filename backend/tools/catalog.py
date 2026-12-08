"""Metric and schema catalog: search_catalog and describe_table."""
from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from app.config import CATALOG_DIR

WORD = re.compile(r"[a-z0-9]+")


@lru_cache(maxsize=1)
def load_catalog(path: Path = CATALOG_DIR / "catalog.yaml") -> dict[str, Any]:
    return yaml.safe_load(path.read_text())


def allowed_tables() -> set[str]:
    return set(load_catalog()["tables"])


def blocked_columns() -> dict[str, set[str]]:
    return {t: set(spec.get("blocked_columns", [])) for t, spec in load_catalog()["tables"].items()
            if spec.get("blocked_columns")}


def _tokens(text: str) -> set[str]:
    words = set(WORD.findall(text.lower()))
    # crude stemming so "orders" matches "order" and "categories" matches "category"
    out = set(words)
    for w in words:
        if w.endswith("ies") and len(w) > 4:
            out.add(w[:-3] + "y")
        elif w.endswith("s") and len(w) > 3:
            out.add(w[:-1])
    return out


def search_catalog(query: str, limit: int = 8) -> dict[str, Any]:
    """Keyword search over metrics, tables, columns and glossary terms.

    MVP: weighted keyword overlap. The design's target is hybrid search plus a reranker.
    """
    cat = load_catalog()
    q = _tokens(query)
    hits: list[tuple[float, dict[str, Any]]] = []

    for name, m in cat.get("metrics", {}).items():
        names = _tokens(name.replace("_", " ")) | _tokens(" ".join(m.get("synonyms", [])))
        text = _tokens(m.get("description", ""))
        score = 3 * len(q & names) + len(q & text)
        if score:
            entry = {"kind": "metric", "name": name, "description": m["description"],
                     "certified": bool(m.get("certified"))}
            if m.get("sql"):
                entry["certified_sql"] = m["sql"].strip()
            hits.append((score + (0.5 if m.get("certified") else 0), entry))

    for table, spec in cat["tables"].items():
        tname = _tokens(table.split(".")[-1].replace("_", " "))
        score = 3 * len(q & tname) + len(q & _tokens(spec["description"]))
        matched_cols = []
        for col, desc in spec["columns"].items():
            if col in spec.get("blocked_columns", []):
                continue
            s = 2 * len(q & _tokens(col.replace("_", " "))) + len(q & _tokens(str(desc)))
            if s:
                matched_cols.append(col)
                score += s
        if score:
            hits.append((score, {"kind": "table", "name": table, "description": spec["description"],
                                 "grain": spec.get("grain"), "matching_columns": matched_cols}))

    for term, meaning in cat.get("glossary", {}).items():
        score = 2 * len(q & _tokens(term)) + 0.5 * len(q & _tokens(meaning))
        if score >= 2:
            hits.append((score, {"kind": "glossary", "name": term, "description": meaning}))

    hits.sort(key=lambda h: -h[0])
    results = [h[1] for h in hits[:limit]]
    return {
        "results": results,
        "note": "No matches; try other words, or describe_table on one of: " + ", ".join(cat["tables"])
        if not results else None,
    }


def describe_table(table: str, conn=None) -> dict[str, Any]:
    """Columns with types and descriptions; with a connection, also row count and sample values."""
    cat = load_catalog()
    key = table.lower().strip()
    if "." not in key:
        key = f"sales.{key}"
    spec = cat["tables"].get(key)
    if spec is None:
        return {"error": f"Unknown table {table}. Tables: {', '.join(cat['tables'])}"}
    blocked = set(spec.get("blocked_columns", []))
    schema, name = key.split(".")

    columns = []
    types: dict[str, str] = {}
    if conn is not None:
        rows = conn.execute(
            "SELECT column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = %s AND table_name = %s ORDER BY ordinal_position", (schema, name)).fetchall()
        types = {r[0]: r[1] for r in rows}
    for col, desc in spec["columns"].items():
        if col in blocked:
            columns.append({"name": col, "restricted": True, "description": "PII - not queryable"})
            continue
        entry = {"name": col, "type": types.get(col), "description": desc}
        columns.append(entry)

    result: dict[str, Any] = {"table": key, "description": spec["description"], "grain": spec.get("grain"),
                              "columns": columns}
    if conn is not None:
        result["row_count_visible_to_you"] = conn.execute(f'SELECT count(*) FROM {schema}."{name}"').fetchone()[0]
        samples = {}
        for col in spec["columns"]:
            if col in blocked or types.get(col) not in ("text", "character varying"):
                continue
            # Low-cardinality columns only: no samples of names or free text.
            distinct = conn.execute(f'SELECT count(DISTINCT "{col}") FROM {schema}."{name}"').fetchone()[0]
            if distinct > 30:
                continue
            vals = conn.execute(
                f'SELECT "{col}", count(*) FROM {schema}."{name}" GROUP BY 1 ORDER BY 2 DESC LIMIT 10').fetchall()
            samples[col] = [v[0] for v in vals]
        if samples:
            result["sample_values"] = samples
    return result
