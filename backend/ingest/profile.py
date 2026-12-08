"""Profile a workspace table: column stats, quality issues, suggested fixes and suspected PII.

Computed locally in DuckDB, with no model calls. The quality score is a simple, explainable
heuristic (100 minus penalties for missing values, duplicate rows and type problems), not a
standard.
"""
from __future__ import annotations

import re
from typing import Any

import duckdb

EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", re.I)
PHONE = re.compile(r"^\+?[\d\s().-]{7,20}$")
SSN_LIKE = re.compile(r"^\d{3}-\d{2}-\d{4}$")
IBAN = re.compile(r"^[A-Z]{2}\d{2}[A-Z0-9]{11,30}$")
PII_NAME_HINTS = {
    "email": "email address", "e_mail": "email address", "phone": "phone number", "mobile": "phone number",
    "telephone": "phone number", "ssn": "ID number", "social_security": "ID number", "passport": "ID number",
    "national_id": "ID number", "iban": "bank account", "account_number": "bank account",
    "card_number": "payment card", "credit_card": "payment card", "date_of_birth": "date of birth",
    "dob": "date of birth", "birth_date": "date of birth", "first_name": "person name",
    "last_name": "person name", "full_name": "person name", "street": "address", "address": "address",
    "postcode": "address", "zip_code": "address", "ip_address": "IP address",
}
NUMERIC_TYPES = ("TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT", "UTINYINT", "USMALLINT", "UINTEGER",
                 "UBIGINT", "FLOAT", "DOUBLE", "DECIMAL", "REAL")
MASK = "•••"


def _luhn(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
        alt = not alt
    return total % 10 == 0


def _num(v: Any) -> Any:
    try:
        f = float(v)
        return int(f) if f.is_integer() and abs(f) < 1e15 else round(f, 6)
    except (TypeError, ValueError):
        return v


def detect_pii(name: str, values: list[str]) -> str | None:
    key = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    for hint, label in PII_NAME_HINTS.items():
        if key == hint or key.endswith("_" + hint) or key.startswith(hint + "_"):
            return label
    vals = [v.strip() for v in values if v and v.strip()]
    if len(vals) < 5:
        return None
    share = lambda pred: sum(1 for v in vals if pred(v)) / len(vals)  # noqa: E731
    if share(lambda v: bool(EMAIL.match(v))) >= 0.5:
        return "email address"
    if share(lambda v: bool(SSN_LIKE.match(v))) >= 0.5:
        return "ID number"
    if share(lambda v: bool(IBAN.match(v.replace(" ", "")))) >= 0.5:
        return "bank account"
    digits = [re.sub(r"[\s-]", "", v) for v in vals]
    if sum(1 for d in digits if d.isdigit() and 13 <= len(d) <= 19 and _luhn(d)) / len(vals) >= 0.5:
        return "payment card"
    if share(lambda v: bool(PHONE.match(v)) and 7 <= sum(c.isdigit() for c in v) <= 15  # E.164 max is 15
             and any(c in v for c in "+-() ")) >= 0.6:
        return "phone number"
    return None


def profile_table(conn: duckdb.DuckDBPyConnection, table: str) -> dict[str, Any]:
    q = f'"{table}"'
    rows = conn.execute(f"SELECT count(*) FROM {q}").fetchone()[0]
    distinct_rows = conn.execute(f"SELECT count(*) FROM (SELECT DISTINCT * FROM {q})").fetchone()[0]
    summary = conn.execute(f"SUMMARIZE {q}").fetchall()
    cols_meta = [d[0] for d in conn.execute(f"SUMMARIZE {q}").description]

    columns, suggestions, pii = [], [], {}
    for rec in summary:
        r = dict(zip(cols_meta, rec))
        name, ctype = r["column_name"], r["column_type"]
        null_pct = float(r["null_percentage"] or 0)
        col: dict[str, Any] = {"name": name, "type": ctype, "null_pct": round(null_pct, 2),
                               "distinct_approx": int(r["approx_unique"] or 0)}
        numeric = ctype.upper().startswith(NUMERIC_TYPES)
        if numeric:
            col.update({"min": _num(r["min"]), "max": _num(r["max"]), "mean": _num(r["avg"]),
                        "std": _num(r["std"]), "median": _num(r["q50"])})
            if r["q25"] is not None and r["q75"] is not None:
                q1, q3 = float(r["q25"]), float(r["q75"])
                iqr = q3 - q1
                lo, hi = q1 - 1.5 * iqr, q3 + 1.5 * iqr
                n_out = conn.execute(f'SELECT count(*) FROM {q} WHERE "{name}" < ? OR "{name}" > ?', [lo, hi]).fetchone()[0]
                col["outliers"] = n_out
                if iqr > 0 and n_out and n_out / max(rows, 1) >= 0.001:
                    col["outlier_note"] = f"{n_out:,} values outside {_num(lo)} to {_num(hi)} (1.5 x IQR rule)"
        elif ctype.upper().startswith(("DATE", "TIMESTAMP")):
            col.update({"min": str(r["min"]), "max": str(r["max"])})
        sample: list[str] = []
        if ctype.upper() == "VARCHAR":
            sample = [v[0] for v in conn.execute(
                f'SELECT "{name}" FROM {q} WHERE "{name}" IS NOT NULL USING SAMPLE 200 ROWS').fetchall()]
            non_null = max(1, rows - round(rows * null_pct / 100))
            as_num = conn.execute(
                f"""SELECT count(TRY_CAST(regexp_replace("{name}", '[$€£,\\s%]', '', 'g') AS DOUBLE)) FROM {q}"""
            ).fetchone()[0]
            as_date = conn.execute(f'SELECT count(TRY_CAST("{name}" AS DATE)) FROM {q}').fetchone()[0]
            if as_num / non_null >= 0.9:
                suggestions.append({"column": name, "issue": "looks numeric but is stored as text",
                                    "fix": f"cast {name} to a number (remove currency symbols, commas, %)"})
            elif as_date / non_null >= 0.9:
                suggestions.append({"column": name, "issue": "looks like dates but is stored as text",
                                    "fix": f"cast {name} to DATE"})
            elif 0.5 <= as_date / non_null < 0.9:
                suggestions.append({"column": name, "issue": "mixed date formats or invalid dates",
                                    "fix": f"standardise the date format in {name}"})
        if col["distinct_approx"] <= 20 and rows and col["distinct_approx"] < rows:
            top = conn.execute(f'SELECT "{name}", count(*) AS n FROM {q} GROUP BY 1 ORDER BY n DESC LIMIT 10').fetchall()
            col["top_values"] = [[_num(v) if numeric else (str(v) if v is not None else None), n] for v, n in top]
        label = detect_pii(name, sample)
        if label:
            pii[name] = label
            col["pii"] = label
            for k in ("top_values", "min", "max"):
                if k in col:
                    col[k] = MASK
        if null_pct >= 20:
            suggestions.append({"column": name, "issue": f"{null_pct:.0f}% missing",
                                "fix": f"decide whether to exclude, fill or flag missing {name}"})
        key_like_name = bool(re.search(r"(^|_)(id|key|code|no|number|uuid)$", name.lower()))
        if rows >= 20 and null_pct == 0 and col["distinct_approx"] >= rows * 0.98 and (key_like_name or not columns) \
                and not label:
            col["maybe_key"] = True
        columns.append(col)

    duplicates = rows - distinct_rows
    if duplicates:
        suggestions.append({"column": None, "issue": f"{duplicates:,} duplicate rows",
                            "fix": "remove exact duplicate rows if they are not real repeats"})
    avg_null = sum(c["null_pct"] for c in columns) / max(len(columns), 1)
    score = 100 - min(30, avg_null * 0.5) - min(20, 100 * duplicates / max(rows, 1)) \
        - min(20, 5 * sum(1 for s in suggestions if s["column"] and "missing" not in s["issue"]))
    return {"table": table, "rows": rows, "columns": columns, "duplicate_rows": duplicates,
            "quality_score": round(max(0, score)), "suggestions": suggestions, "suspected_pii": pii}
