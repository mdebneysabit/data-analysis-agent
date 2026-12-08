"""Execution-accuracy comparison: does the predicted result answer the question like the reference?

Rules (lenient on form, strict on content):
- Same number of rows.
- Every reference column must match a distinct predicted column; extra predicted columns
  (labels, helper values) are allowed. Column names are ignored.
- Numbers compare at 4 significant digits; a column may also match at x100 or /100, so a
  ratio given as a percentage still counts.
- Dates compare as YYYY-MM-DD (a timestamp at midnight equals the date); text ignores case.
- Row order matters only when the question is marked ordered.
"""
from __future__ import annotations

import itertools
import re
from collections import Counter
from typing import Any, Sequence

_MIDNIGHT = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:[T ]00:00:00(?:\.0+)?(?:\+00:00|Z)?)?$")
SCALES = (1, 100, 0.01)


def norm(v: Any, scale: float = 1) -> Any:
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        x = float(v) * scale
        if x == 0:
            return 0.0
        return float(f"{x:.4g}")
    s = str(v).strip()
    m = _MIDNIGHT.match(s)
    if m:
        return m.group(1)
    try:
        return norm(float(s), scale)
    except ValueError:
        return s.lower()


def _column(rows: Sequence[Sequence[Any]], i: int, scale: float = 1) -> list[Any]:
    return [norm(r[i], scale) for r in rows]


def results_match(ref_rows: Sequence[Sequence[Any]], pred_rows: Sequence[Sequence[Any]], ordered: bool = False) -> bool:
    if len(ref_rows) != len(pred_rows):
        return False
    if not ref_rows:
        return True
    k, m = len(ref_rows[0]), len(pred_rows[0])
    if m < k:
        return False

    # For each reference column: the (pred column, scale) pairs with the same multiset of values.
    candidates: list[list[tuple[int, float]]] = []
    for i in range(k):
        ref_col = Counter(map(repr, _column(ref_rows, i)))
        options = []
        for j in range(m):
            for s in SCALES:
                if Counter(map(repr, _column(pred_rows, j, s))) == ref_col:
                    options.append((j, s))
                    break
        if not options:
            return False
        candidates.append(options)

    ref_tuples = [tuple(norm(r[i]) for i in range(k)) for r in ref_rows]
    for combo in itertools.product(*candidates):
        cols = [c[0] for c in combo]
        if len(set(cols)) != len(cols):
            continue
        pred_tuples = [tuple(norm(r[j], s) for j, s in combo) for r in pred_rows]
        if ordered:
            if [repr(t) for t in pred_tuples] == [repr(t) for t in ref_tuples]:
                return True
        elif Counter(map(repr, pred_tuples)) == Counter(map(repr, ref_tuples)):
            return True
    return False
