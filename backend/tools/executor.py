"""Runs the agent's tool calls for one user and one chat, with limits and an audit trail.

One ToolExecutor lives for one chat (one Managed Agents session). The runtime calls
`execute(name, input)` for every `agent.custom_tool_use` event and sends the returned
text back to the agent as the tool result.
"""
from __future__ import annotations

import datetime as dt
import decimal
import json
import math
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

import duckdb
import psycopg
from pydantic import ValidationError

from app.config import VAR_DIR, settings
from app.db import reader_connect

from projects import health as project_rules

from . import catalog, doc_search
from .schemas import INPUT_MODELS, FinalAnswerInput
from .sql_guard import SqlGuard

if False:  # typing only
    from workspace.store import Workspace  # noqa: F401

_audit_lock = threading.Lock()


@dataclass
class UserContext:
    user_id: str
    allowed_regions: str  # '*' or comma-separated region ids


@dataclass
class QueryResult:
    result_id: str
    sql: str
    purpose: str
    columns: list[str]
    rows: list[list[Any]]
    truncated: bool
    elapsed_ms: int


@dataclass
class ToolOutcome:
    """What the runtime sends back to the agent, plus structured data for the UI."""
    text: str
    is_error: bool = False
    ui: dict[str, Any] = field(default_factory=dict)


def _jsonable(v: Any) -> Any:
    if isinstance(v, decimal.Decimal):
        f = float(v)
        return int(f) if f.is_integer() and abs(f) < 1e15 else f
    if isinstance(v, (dt.date, dt.datetime)):
        return v.isoformat()
    if isinstance(v, dt.timedelta):
        return str(v)
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    return v


class ToolExecutor:
    def __init__(self, user: UserContext, chat_id: str | None = None,
                 connect: Callable[[], psycopg.Connection] = reader_connect,
                 audit_path=VAR_DIR / "audit.jsonl", workspace: "Workspace | None" = None):
        self.user = user
        self.workspace = workspace
        self.chat_id = chat_id or uuid.uuid4().hex[:12]
        self.connect = connect
        self.audit_path = audit_path
        self.guard = SqlGuard(catalog.allowed_tables(), catalog.blocked_columns())
        self.results: dict[str, QueryResult] = {}
        self.charts: dict[str, dict[str, Any]] = {}
        self.final_answer: dict[str, Any] | None = None
        self.reset_question_counters()

    # ---- per-question state -------------------------------------------------------------
    def reset_question_counters(self) -> None:
        self.tool_calls = 0
        self.sql_failures = 0
        self.final_answer = None
        self._grounding_warned = False
        self._citations_warned = False

    # ---- dispatch -----------------------------------------------------------------------
    def execute(self, name: str, raw_input: Any) -> ToolOutcome:
        self.tool_calls += 1
        model = INPUT_MODELS.get(name)
        if model is None:
            return self._err(name, f"Unknown tool {name}.")
        if not isinstance(raw_input, dict):
            return self._err(name, "Tool input must be a JSON object.")
        try:
            args = model.model_validate(raw_input)
        except ValidationError as e:
            return self._err(name, "INVALID_INPUT: " + "; ".join(
                f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()))

        if name != "final_answer" and self.tool_calls > settings.max_tool_calls:
            return self._err(name, f"Tool-call limit ({settings.max_tool_calls}) reached for this question. "
                                   "Call final_answer now with what you have and say so in caveats.")
        handler = getattr(self, f"_tool_{name}")
        try:
            return handler(args)
        except Exception as e:  # tool bugs must not kill the session
            return self._err(name, f"Tool failed: {type(e).__name__}: {e}")

    # ---- tools --------------------------------------------------------------------------
    def _tool_search_catalog(self, args) -> ToolOutcome:
        out = catalog.search_catalog(args.query)
        self._audit("search_catalog", query=args.query, hits=len(out["results"]))
        return ToolOutcome(json.dumps(out, default=str), ui={"summary": f"{len(out['results'])} catalog matches"})

    def _tool_describe_table(self, args) -> ToolOutcome:
        with self.connect() as conn:
            self._scope(conn)
            out = catalog.describe_table(args.table, conn)
        self._audit("describe_table", table=args.table)
        if "error" in out:
            return self._err("describe_table", out["error"])
        return ToolOutcome(json.dumps(out, default=str), ui={"summary": f"{out['table']}: {len(out['columns'])} columns"})

    def _tool_run_sql(self, args) -> ToolOutcome:
        if self.sql_failures >= settings.max_sql_failures:
            return self._err("run_sql", f"{settings.max_sql_failures} queries have already failed for this "
                                        "question. Stop querying; call final_answer and explain what failed.")
        check = self.guard.check(args.sql)
        if not check.ok:
            self.sql_failures += 1
            self._audit("run_sql", sql=args.sql, purpose=args.purpose, refused=check.error)
            return self._err("run_sql", f"REFUSED by SQL guard: {check.error}",
                             ui={"sql": args.sql, "purpose": args.purpose})
        sql = check.sql
        started = time.monotonic()
        try:
            with self.connect() as conn:
                self._scope(conn)
                plan = conn.execute(f"EXPLAIN (FORMAT JSON) {sql}").fetchone()[0]
                cost = float(plan[0]["Plan"]["Total Cost"])
                if cost > settings.max_explain_cost:
                    self.sql_failures += 1
                    return self._err("run_sql", f"REFUSED: estimated query cost {cost:,.0f} is above the limit "
                                                f"{settings.max_explain_cost:,.0f}. Aggregate more, or filter.",
                                     ui={"sql": sql, "purpose": args.purpose})
                with conn.cursor(name=f"q_{uuid.uuid4().hex[:8]}") as cur:
                    cur.execute(sql)
                    fetched = cur.fetchmany(settings.max_result_rows + 1)
                    columns = [d.name for d in cur.description]
        except psycopg.Error as e:
            self.sql_failures += 1
            msg = (e.diag.message_primary if getattr(e, "diag", None) and e.diag.message_primary else str(e)).strip()
            hint = e.diag.message_hint if getattr(e, "diag", None) else None
            self._audit("run_sql", sql=sql, purpose=args.purpose, error=msg)
            return self._err("run_sql", f"DATABASE ERROR: {msg}" + (f" (hint: {hint})" if hint else "") +
                             f". Attempts left: {settings.max_sql_failures - self.sql_failures}.",
                             ui={"sql": sql, "purpose": args.purpose})

        elapsed = int((time.monotonic() - started) * 1000)
        truncated = len(fetched) > settings.max_result_rows
        return self._result_outcome("run_sql", sql, args.purpose, columns, fetched[: settings.max_result_rows],
                                    truncated, elapsed, empty_note=(
                                        "No rows. Check filters and dates; the user may also not have access to "
                                        "some regions (row-level security)."))

    def _result_outcome(self, tool: str, sql: str, purpose: str, columns: list[str], fetched: list,
                        truncated: bool, elapsed: int, empty_note: str) -> ToolOutcome:
        rows = [[_jsonable(v) for v in r] for r in fetched]
        rid = f"r{len(self.results) + 1}"
        self.results[rid] = QueryResult(rid, sql, purpose, columns, rows, truncated, elapsed)
        self._audit(tool, sql=sql, purpose=purpose, rows=len(rows), truncated=truncated, ms=elapsed)
        preview = rows[: settings.preview_rows]
        out: dict[str, Any] = {
            "result_id": rid, "columns": columns, "row_count": len(rows),
            "row_count_note": f"more than {settings.max_result_rows} rows; aggregate further" if truncated else None,
            "rows": preview,
        }
        if len(rows) > len(preview):
            out["preview_note"] = f"showing first {len(preview)} of {len(rows)} rows"
            out["numeric_column_stats"] = self._stats(columns, rows)
        if not rows:
            out["empty_note"] = empty_note
        return ToolOutcome(json.dumps(out, default=str), ui={
            "sql": sql, "purpose": purpose, "result_id": rid, "columns": columns,
            "rows": rows[:20], "row_count": len(rows), "elapsed_ms": elapsed})

    # ---- file tools (uploaded files in this chat's workspace) ----------------------------
    def _tool_list_files(self, args) -> ToolOutcome:
        if self.workspace is None or not self.workspace.has_files():
            return ToolOutcome(json.dumps({"files": [], "note": "No files uploaded in this chat."}),
                               ui={"summary": "no files"})
        meta = self.workspace.meta()
        files = []
        for f in meta["files"]:
            if f.get("documents"):
                for d in f["documents"]:
                    info = meta["documents"][d]
                    files.append({"file": f["filename"], "uploaded_at": f["uploaded_at"], "document": d,
                                  "kind": info["kind"], "passages": info["passages"], "pages": info["pages"],
                                  "headings": info["headings"][:25]})
                continue
            tables = []
            for t in f["tables"]:
                info = meta["tables"][t]
                blocked = sorted(set(info["restricted_columns"]) - set(info["allowed_columns"]))
                tables.append({"table": t, "sheet": info["sheet"], "rows": info["rows"], "columns": info["columns"],
                               "quality_score": info["profile"]["quality_score"],
                               "column_names": [c["name"] for c in info["profile"]["columns"]],
                               "restricted_columns": blocked})
            files.append({"file": f["filename"], "uploaded_at": f["uploaded_at"], "tables": tables})
        self._audit("list_files", files=len(files))
        docs = len(meta.get("documents", {}))
        return ToolOutcome(json.dumps({"files": files}, default=str),
                           ui={"summary": f"{len(files)} files: {len(meta['tables'])} tables, {docs} documents"})

    def _tool_profile(self, args) -> ToolOutcome:
        if self.workspace is None:
            return self._err("profile", "No files uploaded in this chat.")
        info = self.workspace.tables().get(args.table)
        if info is None:
            return self._err("profile", f"Unknown table {args.table}. Tables: {', '.join(self.workspace.tables()) or 'none'}.")
        prof = dict(info["profile"])
        blocked = set(info["restricted_columns"]) - set(info["allowed_columns"])
        prof["restricted_columns"] = sorted(blocked)
        prof["source"] = {"file": info["filename"], "sheet": info["sheet"]}
        self._audit("profile", table=args.table)
        return ToolOutcome(json.dumps(prof, default=str),
                           ui={"summary": f"{info['rows']:,} rows, quality {prof['quality_score']}/100"})

    def _tool_query_table(self, args) -> ToolOutcome:
        if self.workspace is None or not self.workspace.has_tables():
            return self._err("query_table", "No files uploaded in this chat.")
        if self.sql_failures >= settings.max_sql_failures:
            return self._err("query_table", f"{settings.max_sql_failures} queries have already failed for this "
                                            "question. Stop querying; call final_answer and explain what failed.")
        guard = SqlGuard(self.workspace.allowed_tables(), self.workspace.blocked_columns(),
                         default_schema="main", dialect="duckdb")
        check = guard.check(args.sql)
        if not check.ok:
            self.sql_failures += 1
            self._audit("query_table", sql=args.sql, purpose=args.purpose, refused=check.error)
            return self._err("query_table", f"REFUSED by SQL guard: {check.error}",
                             ui={"sql": args.sql, "purpose": args.purpose})
        started = time.monotonic()
        try:
            columns, fetched, truncated = self.workspace.query(check.sql, settings.max_result_rows,
                                                               settings.query_timeout_s)
        except duckdb.Error as e:
            self.sql_failures += 1
            msg = str(e).splitlines()[0][:400]
            if isinstance(e, duckdb.InterruptException):
                msg = f"query stopped after {settings.query_timeout_s} s"
            self._audit("query_table", sql=check.sql, purpose=args.purpose, error=msg)
            return self._err("query_table", f"DATABASE ERROR: {msg}. Attempts left: "
                                            f"{settings.max_sql_failures - self.sql_failures}.",
                             ui={"sql": check.sql, "purpose": args.purpose})
        elapsed = int((time.monotonic() - started) * 1000)
        return self._result_outcome("query_table", check.sql, args.purpose, columns, fetched, truncated, elapsed,
                                    empty_note="No rows. Check the filters and the column values (see profile).")

    # ---- documents and project tools -------------------------------------------------------
    def _no_docs(self, tool: str) -> ToolOutcome | None:
        if self.workspace is None or not self.workspace.has_documents():
            return self._err(tool, "No documents uploaded in this chat. Upload Word, text, Markdown or PDF files.")
        return None

    def _tool_search_documents(self, args) -> ToolOutcome:
        if (e := self._no_docs("search_documents")):
            return e
        doc = None
        if args.document:
            doc = doc_search.resolve(self.workspace, args.document)
            if doc is None:
                return self._err("search_documents", f"Unknown document {args.document}. "
                                                     f"Documents: {', '.join(self.workspace.documents())}.")
        hits = doc_search.search(self.workspace, args.query, doc, args.limit)
        self._audit("search_documents", query=args.query, document=doc, hits=len(hits))
        out = {"passages": hits} if hits else {"passages": [], "note": "No passage matched. Try other words."}
        return ToolOutcome(json.dumps(out, default=str, ensure_ascii=False), ui={
            "summary": f"{len(hits)} passages", "columns": ["document", "passage", "heading", "text"],
            "rows": [[h["file"], h["passage"], h["heading"], h["text"][:160] + ("…" if len(h["text"]) > 160 else "")]
                     for h in hits]})

    def _tool_read_document(self, args) -> ToolOutcome:
        if (e := self._no_docs("read_document")):
            return e
        doc = doc_search.resolve(self.workspace, args.document)
        if doc is None:
            return self._err("read_document", f"Unknown document {args.document}. "
                                              f"Documents: {', '.join(self.workspace.documents())}.")
        passages = self.workspace.passages(doc)
        part = passages[args.from_passage - 1: args.from_passage - 1 + args.count]
        info = self.workspace.documents()[doc]
        self._audit("read_document", document=doc, start=args.from_passage, count=len(part))
        return ToolOutcome(json.dumps({"document": doc, "file": info["filename"], "total_passages": len(passages),
                                       "headings": info["headings"], "passages": part}, default=str, ensure_ascii=False),
                           ui={"summary": f"{info['filename']}, passages {args.from_passage}–{args.from_passage + len(part) - 1} "
                                          f"of {len(passages)}"})

    def _remember(self, purpose: str, columns: list[str], rows: list[list[Any]]) -> str:
        """Keep a tool's figures as a result, so final_answer's grounding check accepts them."""
        rid = f"r{len(self.results) + 1}"
        self.results[rid] = QueryResult(rid, "", purpose, columns, rows, False, 0)
        return rid

    def _tool_project_health(self, args) -> ToolOutcome:
        if self.workspace is None or not self.workspace.has_tables():
            return self._err("project_health", "No project files uploaded in this chat.")
        out = project_rules.health(self.workspace, args.as_of)
        if "error" in out:
            return self._err("project_health", out["error"])
        keys = ["days_late", "days_to_deadline", "hours_last_2_months", "hours_previous_2_months", "hours_drop_pct",
                "overdue_invoices", "overdue_amount", "max_days_overdue"]
        rid = self._remember("project health", ["project", *keys],
                             [[a["project"], *[a["facts"].get(k) for k in keys]] for a in out["at_risk"]] +
                             [["counts", out["open_projects"], out["red"], out["amber"], out["green"], None, None, None, None]])
        out["result_id"] = rid
        self._audit("project_health", as_of=out["as_of"], red=out["red"], amber=out["amber"])
        return ToolOutcome(json.dumps(out, default=str, ensure_ascii=False), ui={
            "summary": f"{out['red']} red, {out['amber']} amber, {out['green']} green of {out['open_projects']} open "
                       f"projects, as of {out['as_of']}",
            "columns": ["project", "status", "planned end", "rag", "why"],
            "rows": [[a["project"], a["status"], a["planned_end"], a["rag"],
                      "; ".join(w["reason"] for w in a["warnings"][:3])] for a in out["at_risk"][:20]]})

    def _tool_project_status(self, args) -> ToolOutcome:
        if self.workspace is None or not self.workspace.has_tables():
            return self._err("project_status", "No project files uploaded in this chat.")
        out = project_rules.status(self.workspace, args.project, args.as_of)
        if "error" in out:
            return self._err("project_status", out["error"])
        figures = [[m["month"], m["hours"]] for m in out["work_by_month"]]
        if out["total_hours"] is not None:
            figures.append(["total_hours", out["total_hours"]])
        for k, v in (out["billing"] or {}).items():
            figures.append([k, v])
        for k, v in out.get("facts", {}).items():
            figures.append([k, v])
        out["result_id"] = self._remember(f"status facts {args.project}", ["fact", "value"], figures)
        self._audit("project_status", project=args.project, rag=out["rag"])
        return ToolOutcome(json.dumps(out, default=str, ensure_ascii=False), ui={
            "summary": f"{args.project}: {out['rag']}, {len(out['warnings'])} warnings, {len(out['notes'])} document passages"})

    def _tool_make_chart(self, args) -> ToolOutcome:
        res = self.results.get(args.result_id)
        if res is None:
            return self._err("make_chart", f"Unknown result_id {args.result_id}. Known: {', '.join(self.results) or 'none'}.")
        missing = [c for c in [args.x, *args.y] if c not in res.columns]
        if missing:
            return self._err("make_chart", f"Columns not in {args.result_id}: {missing}. Columns: {res.columns}.")
        xi = res.columns.index(args.x)
        yis = [res.columns.index(c) for c in args.y]
        if args.type != "table":
            for c, i in zip(args.y, yis):
                if any(r[i] is not None and not isinstance(r[i], (int, float)) for r in res.rows):
                    return self._err("make_chart", f"Column {c} is not numeric.")
        max_points = 60 if args.type == "bar" else 500
        data = [{"x": r[xi], **{c: r[i] for c, i in zip(args.y, yis)}} for r in res.rows[:max_points]]
        chart_id = f"c{len(self.charts) + 1}"
        chart = {"chart_id": chart_id, "type": args.type, "title": args.title, "x": args.x, "y": args.y, "data": data}
        self.charts[chart_id] = chart
        self._audit("make_chart", chart_id=chart_id, result_id=args.result_id)
        note = f" (first {max_points} rows only)" if len(res.rows) > max_points else ""
        return ToolOutcome(json.dumps({"chart_id": chart_id, "points": len(data), "note": note or None}),
                           ui={"chart": chart})

    def _tool_final_answer(self, args: FinalAnswerInput) -> ToolOutcome:
        if args.chart_id and args.chart_id not in self.charts:
            return self._err("final_answer", f"Unknown chart_id {args.chart_id}.")
        ungrounded = [k.label for k in args.key_numbers if not self._grounded(k.value, k.unit)]
        if ungrounded and not self._grounding_warned:
            self._grounding_warned = True
            return self._err("final_answer", "These key numbers do not appear in any run_sql or query_table result: "
                             f"{ungrounded}. Compute them with run_sql (warehouse) or query_table (uploaded files), or correct them, then call final_answer "
                             "again. (Percentages may be given as 12.5 with unit '%' for a result of 0.125.)")
        checked = [doc_search.check_quote(self.workspace, c.document, c.passage, c.quote)
                   if self.workspace is not None else {**c.model_dump(), "verified": False, "problem": "no documents"}
                   for c in args.citations]
        bad = [c for c in checked if not c["verified"]]
        if bad and not self._citations_warned:
            self._citations_warned = True
            return self._err("final_answer", "These citations could not be verified: " + "; ".join(
                f"{c['document']} {c['passage']}: {c.get('problem')}" for c in bad) +
                ". Copy the quote exactly from the passage text (search_documents or read_document), fix the passage "
                "id, or drop the citation, then call final_answer again.")
        answer = args.model_dump()
        answer["citations"] = checked
        answer["ungrounded_numbers"] = ungrounded
        if args.chart_id:
            answer["chart"] = self.charts[args.chart_id]
        self.final_answer = answer
        self._audit("final_answer", confidence=args.confidence, ungrounded=ungrounded, answer=args.answer[:500])
        return ToolOutcome(json.dumps({"status": "recorded",
                                       "instruction": "The answer is shown to the user. End your turn now."}),
                           ui={"answer": answer})

    # ---- helpers ------------------------------------------------------------------------
    def _scope(self, conn: psycopg.Connection) -> None:
        """Per-transaction settings: the user's row-level-security scope and the query limits."""
        conn.execute("SELECT set_config('app.allowed_regions', %s, true), "
                     "set_config('statement_timeout', %s, true), "
                     "set_config('search_path', 'sales', true)",
                     (self.user.allowed_regions, f"{settings.query_timeout_s}s"))

    def _grounded(self, value: float, unit: str) -> bool:
        candidates = [value]
        if unit.strip() in ("%", "percent", "pct"):
            candidates.append(value / 100)
        for res in self.results.values():
            for row in res.rows:
                for v in row:
                    if isinstance(v, bool) or not isinstance(v, (int, float)):
                        continue
                    for c in candidates:
                        tol = max(abs(v) * 0.005, 0.01 if abs(v) >= 1 else abs(v) * 0.01)
                        if abs(v - c) <= tol:
                            return True
        return False

    @staticmethod
    def _stats(columns: list[str], rows: list[list[Any]]) -> dict[str, Any]:
        stats = {}
        for i, c in enumerate(columns):
            vals = [r[i] for r in rows if isinstance(r[i], (int, float)) and not isinstance(r[i], bool)]
            if vals and len(vals) == len([r for r in rows if r[i] is not None]):
                stats[c] = {"min": min(vals), "max": max(vals), "sum": round(sum(vals), 4), "nulls": len(rows) - len(vals)}
        return stats

    def _err(self, tool: str, message: str, ui: dict[str, Any] | None = None) -> ToolOutcome:
        return ToolOutcome(json.dumps({"error": message}), is_error=True, ui={**(ui or {}), "error": message})

    def _audit(self, tool: str, **fields: Any) -> None:
        record = {"ts": dt.datetime.now(dt.timezone.utc).isoformat(), "user": self.user.user_id,
                  "chat": self.chat_id, "tool": tool, **fields}
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        with _audit_lock, open(self.audit_path, "a") as f:
            f.write(json.dumps(record, default=str) + "\n")
