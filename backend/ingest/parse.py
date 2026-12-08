"""Detect a file's type and load tabular files into a DuckDB table.

Phase 1 formats: CSV/TSV, XLSX, JSON, JSONL, Parquet. Documents (PDF, DOCX, ...) arrive in phase 3.
Parsing never runs code from the file: Excel is read values-only, macro files are refused, and
openpyxl uses defusedxml (installed) against XML bombs.
"""
from __future__ import annotations

import csv
import datetime as dt
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

import duckdb

TABULAR = {".csv": "csv", ".tsv": "csv", ".xlsx": "xlsx", ".json": "json", ".jsonl": "jsonl",
           ".ndjson": "jsonl", ".parquet": "parquet"}
REFUSED = {
    ".xlsm": "Macro-enabled Excel files are not accepted. Save as .xlsx (without macros) and upload again.",
    ".xltm": "Macro-enabled Excel files are not accepted.",
    ".xls": "Old .xls files are not supported. Save as .xlsx and upload again.",
    ".exe": "Executable files are not accepted.",
}
# Text documents become searchable passages (ingest/documents.py), not tables.
DOCUMENT_KINDS = {".txt": "text", ".md": "text", ".markdown": "text", ".docx": "docx", ".pdf": "pdf"}
DOCUMENT_LATER = {".doc", ".html", ".htm", ".eml", ".log", ".zip"}


class IngestError(Exception):
    """A file we refuse or cannot read; the message is shown to the user."""


@dataclass
class LoadedTable:
    name: str
    sheet: str | None
    rows: int
    columns: int


def _looks_binary(head: bytes) -> bool:
    if head.startswith(b"PK\x03\x04"):
        return True
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):  # UTF-16 with a byte-order mark: NULs are expected
        return False
    sample = head[:4096]
    control = sum(1 for b in sample if b < 32 and b not in (9, 10, 12, 13))
    return b"\x00" in sample or control > len(sample) * 0.1


def detect_kind(filename: str, head: bytes) -> str:
    ext = Path(filename).suffix.lower()
    if ext in REFUSED:
        raise IngestError(REFUSED[ext])
    if ext in DOCUMENT_LATER:
        raise IngestError(f"{ext} files are not supported yet. Upload CSV, Excel, JSON or Parquet tables, "
                          "or documents as .docx, .txt, .md or .pdf." + (" Save .doc files as .docx." if ext == ".doc" else ""))
    if ext in DOCUMENT_KINDS:
        kind = DOCUMENT_KINDS[ext]
        if kind == "docx" and not head.startswith(b"PK\x03\x04"):
            raise IngestError("This .docx file is not a valid Word document.")
        if kind == "pdf" and not head.startswith(b"%PDF"):
            raise IngestError("This .pdf file is not a valid PDF.")
        if kind == "text" and _looks_binary(head):
            raise IngestError("This file looks binary, not text. Check the file type.")
        return kind
    kind = TABULAR.get(ext)
    if kind is None:
        raise IngestError(f"Unsupported file type '{ext or 'none'}'. Upload CSV, TSV, XLSX, JSON, JSONL or Parquet "
                          "tables, or .docx, .txt, .md or .pdf documents.")
    # The content must match the extension.
    if kind == "xlsx" and not head.startswith(b"PK\x03\x04"):
        raise IngestError("This .xlsx file is not a valid Excel workbook.")
    if kind == "parquet" and not head.startswith(b"PAR1"):
        raise IngestError("This .parquet file is not a valid Parquet file.")
    if kind in ("csv", "json", "jsonl") and _looks_binary(head):
        raise IngestError("This file looks binary, not text. Check the file type.")
    return kind


def safe_name(text: str, taken: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:48] or "table"
    if base[0].isdigit():
        base = "t_" + base
    name, n = base, 2
    while name in taken:
        name, n = f"{base}_{n}", n + 1
    return name


def to_utf8(path: Path, workdir: Path) -> Path:
    """Return a UTF-8 copy of a text file, detecting UTF-8/UTF-16 BOMs and Windows-1252/Latin-1."""
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-16") if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:  # pragma: no cover - latin-1 always decodes
        raise IngestError("Could not detect the text encoding.")
    if enc == "utf-8-sig" and not raw.startswith(b"\xef\xbb\xbf"):
        return path
    out = workdir / (path.stem + ".utf8" + path.suffix)
    out.write_text(text, encoding="utf-8")
    return out


def _load_csv(conn: duckdb.DuckDBPyConnection, path: Path, table: str, workdir: Path) -> None:
    src = to_utf8(path, workdir)
    conn.execute(f'CREATE TABLE "{table}" AS SELECT * FROM read_csv(?, auto_detect = true, sample_size = 20000)',
                 [str(src)])


def _header_row(rows: list[tuple]) -> int:
    """Index of the header row: the first of the top 10 rows that is mostly text and fairly full."""
    width = max((sum(v is not None for v in r) for r in rows[:50]), default=0)
    for i, r in enumerate(rows[:10]):
        filled = [v for v in r if v is not None and str(v).strip() != ""]
        if len(filled) >= max(1, width * 0.5) and sum(isinstance(v, str) for v in filled) >= 0.7 * len(filled):
            return i
    return -1  # no header: generate column names


def _cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, dt.datetime) and v.time() == dt.time(0):
        return v.date().isoformat()  # Excel dates arrive as midnight datetimes
    if isinstance(v, (dt.datetime, dt.date, dt.time)):
        return v.isoformat()
    return str(v)


def _xlsx_sheets(path: Path, workdir: Path) -> list[tuple[str, Path]]:
    import openpyxl  # uses defusedxml when installed

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    out = []
    try:
        for ws in wb.worksheets:
            rows = [r for r in ws.iter_rows(values_only=True) if any(v is not None and str(v).strip() != "" for v in r)]
            if not rows:
                continue
            used = [j for j in range(max(len(r) for r in rows)) if any(j < len(r) and r[j] is not None for r in rows)]
            rows = [tuple(r[j] if j < len(r) else None for j in used) for r in rows]
            h = _header_row(rows)
            if h >= 0:
                header = [str(v).strip() if v is not None and str(v).strip() else f"column_{k + 1}"
                          for k, v in enumerate(rows[h])]
                data = rows[h + 1:]
            else:
                header = [f"column_{k + 1}" for k in range(len(used))]
                data = rows
            seen: dict[str, int] = {}
            for k, name in enumerate(header):  # unique column names
                if name in seen:
                    seen[name] += 1
                    header[k] = f"{name}_{seen[name]}"
                else:
                    seen[name] = 1
            tmp = workdir / f"sheet_{len(out)}.csv"
            with open(tmp, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(header)
                for r in data:
                    w.writerow([_cell(v) for v in r])
            out.append((ws.title, tmp))
    finally:
        wb.close()
    return out


def load_file(conn: duckdb.DuckDBPyConnection, path: Path, kind: str, filename: str, taken: set[str],
              max_rows: int, max_columns: int) -> list[LoadedTable]:
    """Load one uploaded file into one or more tables (one per Excel sheet)."""
    stem = Path(filename).stem
    created: list[LoadedTable] = []
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        try:
            if kind == "csv":
                pieces = [(None, path)]
            elif kind == "xlsx":
                pieces = _xlsx_sheets(path, workdir)
                if not pieces:
                    raise IngestError("The workbook has no data.")
            else:
                pieces = [(None, path)]
            for sheet, src in pieces:
                name = safe_name(f"{stem}_{sheet}" if sheet and len(pieces) > 1 else stem, taken)
                if kind in ("csv", "xlsx"):
                    _load_csv(conn, src, name, workdir)
                elif kind == "json":
                    conn.execute(f'CREATE TABLE "{name}" AS SELECT * FROM read_json_auto(?)', [str(src)])
                elif kind == "jsonl":
                    conn.execute(f'CREATE TABLE "{name}" AS SELECT * FROM read_json_auto(?, format = \'newline_delimited\')',
                                 [str(src)])
                elif kind == "parquet":
                    conn.execute(f'CREATE TABLE "{name}" AS SELECT * FROM read_parquet(?)', [str(src)])
                taken.add(name)
                rows = conn.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
                cols = len(conn.execute(f'DESCRIBE "{name}"').fetchall())
                created.append(LoadedTable(name, sheet, rows, cols))
                if rows > max_rows or cols > max_columns:
                    raise IngestError(f"{sheet or filename} has {rows:,} rows and {cols} columns; the limit is "
                                      f"{max_rows:,} rows and {max_columns} columns.")
                if rows == 0:
                    raise IngestError(f"{sheet or filename} has no data rows.")
        except IngestError:
            for t in created:
                conn.execute(f'DROP TABLE IF EXISTS "{t.name}"')
            raise
        except (duckdb.Error, ValueError, KeyError, OSError) as e:
            for t in created:
                conn.execute(f'DROP TABLE IF EXISTS "{t.name}"')
            msg = str(e).splitlines()[0][:300]
            raise IngestError(f"Could not read {filename}: {msg}") from e
        except Exception as e:  # zipfile.BadZipFile, openpyxl errors
            for t in created:
                conn.execute(f'DROP TABLE IF EXISTS "{t.name}"')
            raise IngestError(f"Could not read {filename}: {type(e).__name__}") from e
    return created
