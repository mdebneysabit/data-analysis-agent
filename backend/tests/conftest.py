import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import catalog  # noqa: E402
from tools.executor import ToolExecutor, UserContext  # noqa: E402
from tools.sql_guard import SqlGuard  # noqa: E402


@pytest.fixture
def guard():
    return SqlGuard(catalog.allowed_tables(), catalog.blocked_columns())


@pytest.fixture
def executor(tmp_path):
    return ToolExecutor(UserContext("test-admin", "*"), audit_path=tmp_path / "audit.jsonl")


@pytest.fixture
def emea_executor(tmp_path):
    return ToolExecutor(UserContext("test-emea", "2"), audit_path=tmp_path / "audit.jsonl")
