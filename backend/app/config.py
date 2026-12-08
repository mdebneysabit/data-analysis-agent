"""Settings read from environment variables (and an optional .env file at the repo root)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = BACKEND_DIR.parent
VAR_DIR = BACKEND_DIR / "var"
CATALOG_DIR = BACKEND_DIR / "catalog"
AGENT_IDS_FILE = BACKEND_DIR / "agent" / "agent_ids.json"


def _load_dotenv() -> None:
    env_file = REPO_DIR / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if value.strip() and key.strip() not in os.environ:
            os.environ[key.strip()] = value.strip()


_load_dotenv()


def _int(name: str, default: int) -> int:
    value = os.environ.get(name, "").strip()
    return int(value) if value else default


@dataclass(frozen=True)
class Settings:
    database_url: str = field(default_factory=lambda: os.environ.get("DATABASE_URL", "").strip())
    readonly_database_url: str = field(default_factory=lambda: os.environ.get("READONLY_DATABASE_URL", "").strip())
    readonly_user: str = field(default_factory=lambda: os.environ.get("READONLY_USER", "analyst_ro"))
    # "managed" (Claude via Managed Agents) or "offline" (fixed demo plan, no Claude calls)
    agent_mode: str = field(default_factory=lambda: os.environ.get("AGENT_MODE", "managed").strip() or "managed")
    data_schema: str = "sales"
    model: str = "claude-opus-5-5"
    effort: str = "medium"
    max_tool_calls: int = field(default_factory=lambda: _int("MAX_TOOL_CALLS", 15))
    max_sql_failures: int = field(default_factory=lambda: _int("MAX_SQL_FAILURES", 3))
    question_timeout_s: int = field(default_factory=lambda: _int("QUESTION_TIMEOUT_S", 120))
    query_timeout_s: int = field(default_factory=lambda: _int("QUERY_TIMEOUT_S", 60))
    # Hard spend cap per chat session, in US cents (Managed Agents session budget).
    session_budget_cents: int = field(default_factory=lambda: _int("SESSION_BUDGET_CENTS", 300))
    max_result_rows: int = 1000      # rows fetched from the database per query
    preview_rows: int = 50           # rows shown to the model
    max_explain_cost: float = 5e6    # planner cost ceiling (EXPLAIN total cost units)


settings = Settings()
