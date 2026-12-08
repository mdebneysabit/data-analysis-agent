"""Database connections.

Two connection kinds:
- admin: owns the schema; used only by the seed script and the eval harness.
- reader: the read-only role every agent query runs as. Row-level security applies to it.

If DATABASE_URL is empty, an embedded PostgreSQL 16 (pgserver) is started with its data in
EMBEDDED_PGDATA (default ~/.cache/data-analysis-agent/pg). That path must not contain spaces:
pgserver passes it unquoted to pg_ctl.
"""
from __future__ import annotations

import os
import threading
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import psycopg

from .config import settings

_lock = threading.Lock()
_embedded_uri: str | None = None


def _embedded_server_uri() -> str:
    global _embedded_uri
    with _lock:
        if _embedded_uri is None:
            import pgserver  # local dev only

            pgdata = Path(os.environ.get("EMBEDDED_PGDATA") or Path.home() / ".cache" / "data-analysis-agent" / "pg")
            if " " in str(pgdata):
                raise RuntimeError(f"EMBEDDED_PGDATA must not contain spaces: {pgdata}")
            pgdata.parent.mkdir(parents=True, exist_ok=True)
            server = pgserver.get_server(str(pgdata), cleanup_mode=None)
            _embedded_uri = server.get_uri()
        return _embedded_uri


def admin_url() -> str:
    return settings.database_url or _embedded_server_uri()


def reader_url() -> str:
    """Same server, but logged in as the read-only role (or READONLY_DATABASE_URL if set)."""
    if settings.readonly_database_url:
        return settings.readonly_database_url
    parts = urlsplit(admin_url())
    host = parts.netloc.split("@")[-1]
    netloc = f"{settings.readonly_user}@{host}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def admin_connect() -> psycopg.Connection:
    return psycopg.connect(admin_url(), autocommit=True)


def reader_connect() -> psycopg.Connection:
    return psycopg.connect(reader_url())
