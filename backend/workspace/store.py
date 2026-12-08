"""A workspace: one chat's uploaded files, the DuckDB tables made from them, and their profiles.

Layout (backend/var/workspaces/<workspace id>/):
    originals/<file id>__<name>   uploaded bytes, never modified
    tables.duckdb                 one table per file or Excel sheet
    docs/<doc id>.json            a text document's passages (Word, text, Markdown, PDF)
    meta.json                     files, tables, documents, profiles, restricted and allowed columns

Writes (upload, delete, allow a column) take an exclusive lock; queries open the database
read-only, with file access, extensions and configuration changes switched off.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import duckdb

from app.config import VAR_DIR
from ingest.documents import read_document
from ingest.parse import IngestError, detect_kind, load_file, safe_name
from ingest.profile import profile_table

WORKSPACES_DIR = VAR_DIR / "workspaces"
# Smaller limits for a public demo server: set MAX_FILE_MB / MAX_WORKSPACE_MB in its environment.
MAX_FILE_BYTES = int(os.environ.get("MAX_FILE_MB") or 200) * 1024 * 1024
MAX_WORKSPACE_BYTES = int(os.environ.get("MAX_WORKSPACE_MB") or 2048) * 1024 * 1024
MAX_ROWS = 5_000_000
MAX_COLUMNS = 200
_ID = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


class _RWLock:
    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._readers = 0
        self._writer = False

    def read(self):
        lock = self

        class _Ctx:
            def __enter__(self):
                with lock._cond:
                    while lock._writer:
                        lock._cond.wait()
                    lock._readers += 1

            def __exit__(self, *a):
                with lock._cond:
                    lock._readers -= 1
                    lock._cond.notify_all()
        return _Ctx()

    def write(self):
        lock = self

        class _Ctx:
            def __enter__(self):
                with lock._cond:
                    while lock._writer or lock._readers:
                        lock._cond.wait()
                    lock._writer = True

            def __exit__(self, *a):
                with lock._cond:
                    lock._writer = False
                    lock._cond.notify_all()
        return _Ctx()


_locks: dict[str, _RWLock] = {}
_locks_guard = threading.Lock()


def _lock_for(workspace_id: str) -> _RWLock:
    with _locks_guard:
        return _locks.setdefault(workspace_id, _RWLock())


class Workspace:
    def __init__(self, workspace_id: str, base: Path = WORKSPACES_DIR):
        if not _ID.match(workspace_id):
            raise ValueError("invalid workspace id")
        self.id = workspace_id
        self.root = base / workspace_id
        self.db_path = self.root / "tables.duckdb"
        self.meta_path = self.root / "meta.json"
        self.lock = _lock_for(f"{base}:{workspace_id}")

    # ---- metadata -------------------------------------------------------------------------
    def meta(self) -> dict[str, Any]:
        if self.meta_path.exists():
            return json.loads(self.meta_path.read_text())
        return {"files": [], "tables": {}, "documents": {}}

    def _save(self, meta: dict[str, Any]) -> None:
        tmp = self.meta_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(meta, indent=1, default=str))
        tmp.replace(self.meta_path)

    def has_tables(self) -> bool:
        return bool(self.meta()["tables"])

    def has_documents(self) -> bool:
        return bool(self.meta().get("documents"))

    def has_files(self) -> bool:
        return bool(self.meta()["files"])

    def documents(self) -> dict[str, Any]:
        return self.meta().get("documents", {})

    def passages(self, doc_id: str) -> list[dict]:
        if doc_id not in self.documents():
            return []
        return json.loads((self.root / "docs" / f"{doc_id}.json").read_text())

    def tables(self) -> dict[str, Any]:
        return self.meta()["tables"]

    def blocked_columns(self) -> dict[str, set[str]]:
        """Suspected-PII columns the user has not allowed, keyed as the guard expects (main.<table>)."""
        out = {}
        for name, t in self.tables().items():
            blocked = set(t.get("restricted_columns", [])) - set(t.get("allowed_columns", []))
            if blocked:
                out[f"main.{name}"] = blocked
        return out

    def allowed_tables(self) -> set[str]:
        return {f"main.{name}" for name in self.tables()}

    # ---- writes ---------------------------------------------------------------------------
    def add_file(self, filename: str, data: bytes, user_id: str) -> dict[str, Any]:
        filename = Path(filename or "upload").name[:200]
        if len(data) > MAX_FILE_BYTES:
            raise IngestError(f"{filename} is larger than the {MAX_FILE_BYTES // 2**20} MB limit.")
        if not data:
            raise IngestError(f"{filename} is empty.")
        kind = detect_kind(filename, data[:4096])
        with self.lock.write():
            self.root.mkdir(parents=True, exist_ok=True)
            (self.root / "originals").mkdir(exist_ok=True)
            meta = self.meta()
            used = sum(f["size"] for f in meta["files"])
            if used + len(data) > MAX_WORKSPACE_BYTES:
                raise IngestError("This chat's file storage is full (2 GB). Remove a file first.")
            sha = hashlib.sha256(data).hexdigest()
            dup = next((f for f in meta["files"] if f["sha256"] == sha), None)
            if dup:
                raise IngestError(f"{filename} is the same file as {dup['filename']}, already uploaded.")
            file_id = uuid.uuid4().hex[:10]
            original = self.root / "originals" / f"{file_id}__{re.sub(r'[^A-Za-z0-9._-]', '_', filename)}"
            original.write_bytes(data)
            original.chmod(0o440)
            if kind in ("text", "docx", "pdf"):
                return self._add_document(meta, file_id, filename, kind, data, sha, original, user_id)
            conn = duckdb.connect(str(self.db_path))
            try:
                loaded = load_file(conn, original, kind, filename, set(meta["tables"]), MAX_ROWS, MAX_COLUMNS)
                profiles = {t.name: profile_table(conn, t.name) for t in loaded}
            except IngestError:
                original.unlink(missing_ok=True)
                raise
            finally:
                conn.close()
            record = {"file_id": file_id, "filename": filename, "kind": kind, "size": len(data), "sha256": sha,
                      "uploaded_by": user_id, "uploaded_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                      "tables": [t.name for t in loaded], "original": original.name}
            meta["files"].append(record)
            for t in loaded:
                p = profiles[t.name]
                meta["tables"][t.name] = {"file_id": file_id, "filename": filename, "sheet": t.sheet,
                                          "rows": t.rows, "columns": t.columns, "profile": p,
                                          "restricted_columns": sorted(p["suspected_pii"]), "allowed_columns": []}
            self._save(meta)
            return record

    def _add_document(self, meta, file_id, filename, kind, data, sha, original, user_id) -> dict[str, Any]:
        try:
            passages = read_document(original, kind)
        except IngestError:
            original.unlink(missing_ok=True)
            raise
        docs = meta.setdefault("documents", {})
        doc_id = safe_name(Path(filename).stem, set(docs))
        (self.root / "docs").mkdir(exist_ok=True)
        (self.root / "docs" / f"{doc_id}.json").write_text(json.dumps(passages, ensure_ascii=False))
        headings = list(dict.fromkeys(p["heading"] for p in passages if p["heading"]))
        docs[doc_id] = {"file_id": file_id, "filename": filename, "kind": kind, "passages": len(passages),
                        "chars": sum(len(p["text"]) for p in passages),
                        "pages": max((p["page"] or 0) for p in passages) or None, "headings": headings[:40]}
        record = {"file_id": file_id, "filename": filename, "kind": kind, "size": len(data), "sha256": sha,
                  "uploaded_by": user_id, "uploaded_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                  "tables": [], "documents": [doc_id], "original": original.name}
        meta["files"].append(record)
        self._save(meta)
        return record

    def remove_file(self, file_id: str) -> bool:
        with self.lock.write():
            meta = self.meta()
            rec = next((f for f in meta["files"] if f["file_id"] == file_id), None)
            if rec is None:
                return False
            conn = duckdb.connect(str(self.db_path))
            try:
                for t in rec["tables"]:
                    conn.execute(f'DROP TABLE IF EXISTS "{t}"')
                    meta["tables"].pop(t, None)
            finally:
                conn.close()
            for d in rec.get("documents", []):
                meta.get("documents", {}).pop(d, None)
                (self.root / "docs" / f"{d}.json").unlink(missing_ok=True)
            (self.root / "originals" / rec["original"]).unlink(missing_ok=True)
            meta["files"] = [f for f in meta["files"] if f["file_id"] != file_id]
            self._save(meta)
            return True

    def allow_column(self, table: str, column: str, user_id: str) -> bool:
        with self.lock.write():
            meta = self.meta()
            t = meta["tables"].get(table)
            if t is None or column not in t.get("restricted_columns", []):
                return False
            if column not in t["allowed_columns"]:
                t["allowed_columns"].append(column)
                t.setdefault("allow_log", []).append(
                    {"column": column, "by": user_id, "at": dt.datetime.now(dt.timezone.utc).isoformat()})
            self._save(meta)
            return True

    def delete(self) -> None:
        with self.lock.write():
            shutil.rmtree(self.root, ignore_errors=True)

    # ---- reads ----------------------------------------------------------------------------
    def query(self, sql: str, max_rows: int, timeout_s: float) -> tuple[list[str], list[tuple], bool]:
        """Run guarded SQL read-only. Returns (columns, rows, truncated)."""
        with self.lock.read():
            conn = duckdb.connect(str(self.db_path), read_only=True, config={
                "enable_external_access": False, "autoload_known_extensions": False,
                "autoinstall_known_extensions": False, "lock_configuration": True,
                "memory_limit": "2GB", "threads": 2})
            timer = threading.Timer(timeout_s, conn.interrupt)
            timer.start()
            try:
                cur = conn.execute(sql)
                columns = [d[0] for d in cur.description]
                rows = cur.fetchmany(max_rows + 1)
            finally:
                timer.cancel()
                conn.close()
        return columns, rows[:max_rows], len(rows) > max_rows


def cleanup_expired(max_age_days: int = 30, base: Path = WORKSPACES_DIR) -> list[str]:
    """Delete workspaces untouched for max_age_days (run daily from a scheduler)."""
    removed = []
    if not base.exists():
        return removed
    cutoff = time.time() - max_age_days * 86400
    for d in base.iterdir():
        if d.is_dir() and max((p.stat().st_mtime for p in d.rglob("*")), default=d.stat().st_mtime) < cutoff:
            Workspace(d.name, base).delete()
            removed.append(d.name)
    return removed
