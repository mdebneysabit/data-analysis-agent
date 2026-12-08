"""Tool definitions (sent to the agent) and the Pydantic models that validate tool inputs.

The agent's tool inputs are validated here before anything runs; a failed validation goes back
to the agent as an error result so it can retry.
"""
from __future__ import annotations

import datetime as dt
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchCatalogInput(_Strict):
    query: str = Field(min_length=1, max_length=500)


class DescribeTableInput(_Strict):
    table: str = Field(min_length=1, max_length=100)


class RunSqlInput(_Strict):
    sql: str = Field(min_length=1, max_length=20_000)
    purpose: str = Field(min_length=1, max_length=500)


class ListFilesInput(_Strict):
    pass


class ProfileInput(_Strict):
    table: str = Field(min_length=1, max_length=100)


class QueryTableInput(_Strict):
    sql: str = Field(min_length=1, max_length=20_000)
    purpose: str = Field(min_length=1, max_length=500)


class SearchDocumentsInput(_Strict):
    query: str = Field(min_length=1, max_length=500)
    document: str | None = Field(default=None, description="Limit to one document (id or file name)")
    limit: int = Field(default=6, ge=1, le=10)


class ReadDocumentInput(_Strict):
    document: str = Field(min_length=1, max_length=200, description="Document id or file name")
    from_passage: int = Field(default=1, ge=1, description="Passage number to start at (p1 = 1)")
    count: int = Field(default=6, ge=1, le=12)


class ProjectHealthInput(_Strict):
    as_of: dt.date | None = Field(default=None, description="Judge deadlines as of this date (YYYY-MM-DD). "
                                  "Default: the latest date in the uploaded timesheets and invoices.")


class ProjectStatusInput(_Strict):
    project: str = Field(min_length=1, max_length=100, description="Project id, e.g. P-1028")
    as_of: dt.date | None = None


class MakeChartInput(_Strict):
    result_id: str
    type: Literal["bar", "line", "table"]
    x: str
    y: list[str] = Field(min_length=1, max_length=5)
    title: str = Field(min_length=1, max_length=200)


class KeyNumber(_Strict):
    label: str = Field(min_length=1, max_length=120)
    value: float
    unit: str = Field(default="", max_length=20, description="e.g. USD, %, orders")


class Citation(_Strict):
    document: str = Field(description="Document id (or file name)")
    passage: str = Field(description="Passage id, e.g. p4")
    quote: str = Field(min_length=3, max_length=400, description="Exact words copied from that passage")


class FinalAnswerInput(_Strict):
    answer: str = Field(min_length=1, max_length=8000)
    key_numbers: list[KeyNumber] = Field(default_factory=list, max_length=12)
    sql: str = Field(default="", max_length=20_000)
    tables_used: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    caveats: list[str] = Field(default_factory=list)
    chart_id: str | None = None
    confidence: Literal["high", "medium", "low"]
    follow_ups: list[str] = Field(default_factory=list, max_length=4)
    citations: list[Citation] = Field(default_factory=list, max_length=12)


INPUT_MODELS: dict[str, type[_Strict]] = {
    "search_catalog": SearchCatalogInput,
    "describe_table": DescribeTableInput,
    "run_sql": RunSqlInput,
    "list_files": ListFilesInput,
    "profile": ProfileInput,
    "query_table": QueryTableInput,
    "search_documents": SearchDocumentsInput,
    "read_document": ReadDocumentInput,
    "project_health": ProjectHealthInput,
    "project_status": ProjectStatusInput,
    "make_chart": MakeChartInput,
    "final_answer": FinalAnswerInput,
}


def _schema(model: type[BaseModel]) -> dict:
    """JSON schema with $refs inlined and Pydantic's auto titles removed."""
    raw = model.model_json_schema()
    defs = raw.pop("$defs", {})

    def walk(node):
        if isinstance(node, dict):
            if "$ref" in node:
                return walk(dict(defs[node["$ref"].split("/")[-1]]))
            return {k: walk(v) for k, v in node.items() if not (k == "title" and isinstance(v, str))}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    return walk(raw)


TOOL_DESCRIPTIONS = {
    "search_catalog": (
        "Search the business catalog for metric definitions (with certified SQL), tables, columns and "
        "glossary terms. Use it first for any business term in the question (revenue, margin, active "
        "customers, last year ...). Prefer a certified metric's SQL over writing your own definition."
    ),
    "describe_table": (
        "Describe one table: grain, columns with types and meanings, row count visible to this user, "
        "and sample values of text columns. Use before querying a table you have not described yet."
    ),
    "run_sql": (
        "Run one read-only PostgreSQL SELECT against the sales warehouse, as the current user (row-level "
        "security applies). Tables live in schema `sales`. Returns result_id, columns, up to 50 preview "
        "rows, the row count, and an error message if the query was refused or failed. Aggregate in SQL; "
        "do not pull raw rows to count them yourself. `purpose` is one short line saying what the query "
        "checks or computes; it is shown to the user."
    ),
    "list_files": (
        "List the files the user uploaded in this chat and the tables made from them (one table per CSV/JSON/"
        "Parquet file or Excel sheet), with row and column counts, column names, a data-quality score and any "
        "restricted (suspected personal data) columns. Call it first when the question is about uploaded files."
    ),
    "profile": (
        "Full profile of one uploaded table: column types, missing %, distinct counts, min/max/mean/median, "
        "outliers, frequent values, duplicate rows, suggested fixes and restricted columns. Read it before "
        "querying a table, and mention data-quality problems that affect the answer in caveats."
    ),
    "query_table": (
        "Run one read-only DuckDB SELECT over the uploaded tables in this chat (table names from list_files; "
        "quote names with spaces or capitals in double quotes). Returns result_id, columns, up to 50 preview "
        "rows and the row count. Use DuckDB functions, e.g. TRY_CAST(replace(amount, ',', '') AS DOUBLE) for "
        "numbers stored as text and strptime() for odd date formats. Restricted columns cannot be queried. "
        "Company warehouse data is queried with run_sql instead; the two cannot be joined in one query, so "
        "aggregate each side and combine the small results."
    ),
    "search_documents": (
        "Search the text documents uploaded in this chat (Word, text, Markdown, PDF: contracts, statements of work, "
        "meeting notes, reports) and return the best-matching passages, each with its document id and passage id. "
        "Use several short searches with the key words of the question. Quote only from passages you have read."
    ),
    "read_document": (
        "Read consecutive passages of one uploaded document, e.g. the passages around a search hit or a whole short "
        "document. Returns each passage's id, heading, page and text, plus the document's section headings."
    ),
    "project_health": (
        "Check every open project in the uploaded project files for signs of slipping, with fixed, explainable rules: "
        "past its planned end date; deadline within 30 days; hours logged falling or stopped; on hold; invoices "
        "unpaid past the due date; and blockers or risks mentioned in uploaded documents (with the quote). Returns "
        "each at-risk project with red/amber status and the reasons. Use it for 'which projects are at risk / late "
        "/ need attention'. Needs a project table with a project id, status and planned end date; timesheets, "
        "invoices and documents are used when present."
    ),
    "project_status": (
        "Everything known about one project for a status report: its record, red/amber/green status and warnings, "
        "hours logged by month, billing (invoiced, paid, overdue) and the passages of uploaded documents that "
        "mention it (meeting notes, SOW, change requests), with document and passage ids for citations."
    ),
    "make_chart": (
        "Make a chart from an earlier run_sql or query_table result (by result_id). x is a column name for the "
        "category/time axis, y is one or more numeric column names. Returns chart_id. Use a line for time "
        "series, a bar for comparisons across categories, a table when there is nothing to plot."
    ),
    "final_answer": (
        "Give the final answer. Call it exactly once, as your last action. Every number in key_numbers "
        "must come from a run_sql or query_table result in this conversation. Put the main query in `sql`, state how "
        "you interpreted the question in `assumptions`, and data limits or doubts in `caveats`. When the answer uses "
        "uploaded documents, add `citations`: the document id, passage id and the exact words quoted; each quote is "
        "checked against the passage. Numbers from project_health or project_status count as query results."
    ),
}


def tool_definitions() -> list[dict]:
    """Custom tool definitions for the Managed Agents agent config."""
    return [
        {"type": "custom", "name": name, "description": TOOL_DESCRIPTIONS[name], "input_schema": _schema(model)}
        for name, model in INPUT_MODELS.items()
    ]
