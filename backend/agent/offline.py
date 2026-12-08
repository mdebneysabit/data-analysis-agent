"""Offline demo runtime: no Claude calls, no cost.

Set AGENT_MODE=offline to try the chat page, the tools, the guard and row-level security
before setting up the agent. Whatever the question, it runs one fixed plan through the real
tool executor (monthly 2025 revenue for the regions the user can see) and says clearly that
the answer did not come from Claude.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any, Iterator

from ingest.documents import tokens as doc_tokens
from projects import health as project_rules
from tools.executor import ToolExecutor

PLAN = [
    ("search_catalog", {"query": "revenue by month"}),
    ("describe_table", {"table": "sales.orders"}),
    ("run_sql", {"purpose": "Monthly revenue in 2025 (certified revenue definition)", "sql": (
        "SELECT date_trunc('month', o.order_date)::date AS month,\n"
        "       round(sum(oi.quantity * oi.unit_price * (1 - oi.discount)), 2) AS revenue\n"
        "FROM sales.order_items oi\n"
        "JOIN sales.orders o ON o.order_id = oi.order_id\n"
        "WHERE o.status = 'completed' AND o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01'\n"
        "GROUP BY 1 ORDER BY 1")}),
    ("run_sql", {"purpose": "Total 2025 revenue", "sql": (
        "SELECT round(sum(oi.quantity * oi.unit_price * (1 - oi.discount)), 2) AS revenue_2025\n"
        "FROM sales.order_items oi JOIN sales.orders o ON o.order_id = oi.order_id\n"
        "WHERE o.status = 'completed' AND o.order_date >= '2025-01-01' AND o.order_date < '2026-01-01'")}),
    ("make_chart", {"result_id": "r1", "type": "line", "x": "month", "y": ["revenue"],
                    "title": "Revenue by month, 2025 (USD)"}),
]


class OfflineRuntime:
    client = None

    def create_session(self, user_id: str, title: str) -> str:
        return "offline_" + uuid.uuid4().hex[:8]

    def ask(self, session_id: str, executor: ToolExecutor, question: str) -> Iterator[dict[str, Any]]:
        question = question.split("\n\n[Files uploaded in this chat]")[0]  # added by the server for Claude
        ws, q = executor.workspace, question.lower()
        projects = ws is not None and ws.has_tables() and "projects" in project_rules.detect(ws)
        if projects and re.search(r"status (report|update)|weekly (report|update)|progress report", q):
            yield from self._ask_status(executor, question)
            return
        if projects and re.search(r"\b(risk|risks|slip|slipping|late|delay|delayed|behind|attention|red|at risk)\b", q):
            yield from self._ask_health(executor)
            return
        if ws is not None and ws.has_documents() and (not ws.has_tables() or re.search(
                r"document|sow|statement of work|contract|notes|meeting|say|says|clause|change request|blocker|"
                r"decision|scope|acceptance|payment terms|agreement|policy", q)):
            yield from self._ask_documents(executor, question)
            return
        if ws is not None and ws.has_tables():
            yield from self._ask_files(executor)
            return
        executor.reset_question_counters()
        started = time.monotonic()
        yield {"type": "narration", "text": "Offline demo mode: this runs a fixed plan with the real tools, "
                                            "not Claude, so the question is not interpreted."}
        n_before = len(executor.results)
        for i, (name, args) in enumerate(PLAN):
            if name == "make_chart":
                args = {**args, "result_id": f"r{n_before + 1}"}
            tid = f"offline_{i}"
            yield {"type": "tool_start", "id": tid, "name": name, "input": args}
            time.sleep(0.2)
            out = executor.execute(name, args)
            yield {"type": "tool_end", "id": tid, "name": name, "ok": not out.is_error, **out.ui}
        total = executor.results.get(f"r{n_before + 2}")
        value = total.rows[0][0] if total and total.rows and total.rows[0][0] is not None else 0
        chart_id = f"c{len(executor.charts)}" if executor.charts else None
        out = executor.execute("final_answer", {
            "answer": f"Revenue in 2025 for the regions you can see was ${value:,.2f}. The chart shows it by month.",
            "key_numbers": [{"label": "2025 revenue", "value": value, "unit": "USD"}],
            "sql": PLAN[2][1]["sql"], "tables_used": ["sales.orders", "sales.order_items"],
            "assumptions": ["Revenue = completed orders, net of line discounts (certified metric)."],
            "caveats": ["Offline demo: your question was not read; this plan is fixed."],
            "chart_id": chart_id, "confidence": "medium",
            "follow_ups": ["Which region grew fastest in 2025?"]})
        yield {"type": "tool_end", "id": "offline_final", "name": "final_answer", "ok": not out.is_error, **out.ui}
        yield {"type": "done", "usage": {"model_requests": 0, "token_cost_usd": 0.0}, "tool_calls": executor.tool_calls,
               "elapsed_s": round(time.monotonic() - started, 1), "stop_reason": "offline"}

    # ---- project manager and document plans --------------------------------------------------
    NOTE = ("Offline demo mode: a fixed plan picked from the words in your question and run with the real tools. "
            "Claude is not called, so the write-up is a template.")

    @staticmethod
    def _step(executor: ToolExecutor, tid: str, tool: str, args: dict):
        yield {"type": "tool_start", "id": tid, "name": tool, "input": args}
        out = executor.execute(tool, args)
        yield {"type": "tool_end", "id": tid, "name": tool, "ok": not out.is_error, **out.ui}
        return out

    def _finish(self, executor: ToolExecutor, started: float, answer: dict) -> Iterator[dict[str, Any]]:
        out = executor.execute("final_answer", answer)
        yield {"type": "tool_end", "id": "offline_final", "name": "final_answer", "ok": not out.is_error, **out.ui}
        if out.is_error:
            yield {"type": "error", "text": json.loads(out.text)["error"]}
        yield {"type": "done", "usage": {"model_requests": 0, "token_cost_usd": 0.0}, "tool_calls": executor.tool_calls,
               "elapsed_s": round(time.monotonic() - started, 1), "stop_reason": "offline"}

    @staticmethod
    def _cite(w: dict) -> dict | None:
        src = w.get("source")
        return {"document": src["doc"], "passage": src["passage"], "quote": src["quote"]} if src else None

    def _ask_health(self, executor: ToolExecutor) -> Iterator[dict[str, Any]]:
        executor.reset_question_counters()
        started = time.monotonic()
        yield {"type": "narration", "text": self.NOTE}
        out = yield from self._step(executor, "off_h", "project_health", {})
        if out.is_error:
            yield {"type": "error", "text": json.loads(out.text)["error"]}
            return
        h = json.loads(out.text)
        lines, cites = [], []
        for label, rag in (("Red: act now", "red"), ("Amber: watch", "amber")):
            group = [a for a in h["at_risk"] if a["rag"] == rag]
            if not group:
                continue
            lines.append(f"## {label} ({len(group)})")
            for a in group[: 6 if rag == "red" else 4]:
                reasons = [w["reason"] for w in a["warnings"] if not w.get("source")][:2]
                quote = next((w for w in a["warnings"] if w.get("source")), None)
                text = f"- {a['project']}" + (f" ({a['client']})" if a["client"] else "") + ": " + " ".join(reasons)
                if quote:
                    text += f" Notes: “{quote['source']['quote']}”"
                    if len(cites) < 6:
                        cites.append(self._cite(quote))
                lines.append(text)
            if len(group) > (6 if rag == "red" else 4):
                lines.append(f"- … and {len(group) - (6 if rag == 'red' else 4)} more in the working notes table.")
        answer = (f"As of {h['as_of']}, {h['red']} of {h['open_projects']} open projects are red and {h['amber']} amber.\n\n"
                  + "\n".join(lines))
        yield from self._finish(executor, started, {
            "answer": answer, "confidence": "medium", "citations": cites,
            "key_numbers": [{"label": "red projects", "value": h["red"], "unit": "projects"},
                            {"label": "amber projects", "value": h["amber"], "unit": "projects"}],
            "assumptions": [f"Deadlines judged as of {h['as_of']}: {h['as_of_note']}"],
            "caveats": ["Offline demo: rules only; Claude did not read the documents."] +
                       ([f"Not uploaded: {', '.join(h['data_missing'])}."] if h["data_missing"] else []),
            "follow_ups": [f"Write this week's status report for {h['at_risk'][0]['project']}."] if h["at_risk"] else []})

    def _ask_status(self, executor: ToolExecutor, question: str) -> Iterator[dict[str, Any]]:
        executor.reset_question_counters()
        started = time.monotonic()
        yield {"type": "narration", "text": self.NOTE}
        m = re.search(r"\b[A-Za-z]{1,5}-\d{2,6}\b", question)
        if not m:
            out = yield from self._step(executor, "off_h", "project_health", {})
            at_risk = json.loads(out.text).get("at_risk", []) if not out.is_error else []
            if not at_risk:
                yield {"type": "error", "text": "Name the project, e.g. “status report for P-1028”."}
                return
            pid = at_risk[0]["project"]
        else:
            pid = m.group(0)
        out = yield from self._step(executor, "off_s", "project_status", {"project": pid})
        if out.is_error:
            yield {"type": "error", "text": json.loads(out.text)["error"]}
            return
        st = json.loads(out.text)
        pr = st["project"]
        sentences = [(n, s.strip()) for n in st["notes"] for s in re.split(r"(?<=[.!?])\s+|\n", n["text"]) if s.strip()]
        strip = lambda s: re.sub(r"^\s*[-*•]\s*", "", s)  # noqa: E731
        actions = [(n, strip(s)) for n, s in sentences if re.search(r"(?i)\baction\b", s)][-3:]
        decisions = [(n, strip(s)) for n, s in sentences if re.search(r"(?i)\bdecision\b|\bagreed\b|\bapproved\b", s)][-3:]
        done = [(n, strip(s)) for n, s in sentences if re.search(r"(?i)\b(accepted|done|received|completed|went well)\b", s)
                and not re.search(r"(?i)\b(until|not|on hold|pending|waiting)\b", s)][-3:]
        risks = [w for w in st["warnings"] if w.get("source")][:3]
        cites = [c for c in (self._cite(w) for w in risks) if c]
        cite = lambda n, s: cites.append({"document": n["doc"], "passage": n["passage"], "quote": s[:300]})  # noqa: E731
        reasons = [w["reason"] for w in st["warnings"] if not w.get("source")] or ["No warning signs found."]
        lines = [f"## Overall: {st['rag'].capitalize()}"] + [f"- {r}" for r in reasons] + ["## Done recently"]
        for n, s in done:
            lines.append(f"- {s}"); cite(n, s)
        if st["work_by_month"]:
            lines.append("- Hours logged: " + ", ".join(f"{w['month']}: {w['hours']:g}" for w in st["work_by_month"]) + ".")
        lines.append("## Next")
        for n, s in actions:
            lines.append(f"- {s}"); cite(n, s)
        if not actions:
            lines.append("- No actions recorded in the uploaded notes.")
        lines.append("## Risks and blockers")
        lines += [f"- {w['source']['quote']}" for w in risks] or ["- None found in the uploaded documents."]
        lines.append("## Decisions")
        for n, s in decisions:
            lines.append(f"- {s}"); cite(n, s)
        if not decisions:
            lines.append("- None recorded.")
        if st["billing"]:
            b = st["billing"]
            lines += ["## Billing", f"- Invoiced {b['invoiced']:,.0f}, paid {b['paid']:,.0f}, overdue {b['overdue']:,.0f}."]
        title = f"Status report: {pr.get('project_id', pid)}" + (f", {pr['client']}" if pr.get("client") else "")
        yield from self._finish(executor, started, {
            "answer": title + f" (as of {st['as_of']})\n\n" + "\n".join(lines), "confidence": "medium",
            "citations": cites[:12],
            "assumptions": [f"As of {st['as_of']}, the latest date in the uploaded timesheets and invoices."],
            "caveats": ["Offline demo: a template filled from the files; Claude would write and prioritise this properly."],
            "follow_ups": ["Which projects are at risk of slipping, and why?"]})

    def _ask_documents(self, executor: ToolExecutor, question: str) -> Iterator[dict[str, Any]]:
        executor.reset_question_counters()
        started = time.monotonic()
        yield {"type": "narration", "text": self.NOTE}
        out = yield from self._step(executor, "off_d", "search_documents", {"query": question, "limit": 4})
        hits = json.loads(out.text).get("passages", []) if not out.is_error else []
        if not hits:
            yield from self._finish(executor, started, {
                "answer": "I couldn't find a passage about that in the uploaded documents.", "confidence": "low",
                "caveats": ["Offline demo: keyword search only."]})
            return
        lines, cites = ["The most relevant passages in your documents:"], []
        for h in hits[:3]:
            want = set(doc_tokens(question))
            sents = [x.strip() for x in re.split(r"(?<=[.!?])\s+|\n", h["text"]) if len(x.strip()) > 2]
            first = max(sents, key=lambda x: len(want & set(doc_tokens(x))))[:300] if sents else h["text"][:300]
            first = re.sub(r"^\s*[-*•]\s*", "", first)
            where = h["file"] + (f", “{h['heading']}”" if h["heading"] else "")
            lines.append(f"- {where}: “{first}”")
            cites.append({"document": h["document"], "passage": h["passage"], "quote": first})
        yield from self._finish(executor, started, {
            "answer": "\n".join(lines), "confidence": "low", "citations": cites,
            "caveats": ["Offline demo: these are the best keyword matches, quoted as they are. Claude would read them "
                        "and answer the question directly."]})

    def _ask_files(self, executor: ToolExecutor) -> Iterator[dict[str, Any]]:
        """Fixed plan over the first uploaded table: profile, count, and a breakdown if one fits."""
        executor.reset_question_counters()
        started = time.monotonic()
        yield {"type": "narration", "text": "Offline demo mode: a fixed plan over your first uploaded table, not Claude."}
        name, info = next(iter(executor.workspace.tables().items()))
        cols = info["profile"]["columns"]
        blocked = set(info["restricted_columns"]) - set(info["allowed_columns"])
        cat = next((c["name"] for c in cols if c["type"] == "VARCHAR" and c["name"] not in blocked
                    and 1 < c["distinct_approx"] <= 30), None)
        nums = [c["name"] for c in cols if c["type"].startswith(("BIGINT", "INTEGER", "DOUBLE", "DECIMAL", "FLOAT", "HUGEINT"))
                and c["name"] not in blocked and not c.get("maybe_key")]
        money = ("revenue", "sales", "amount", "total", "price", "value", "cost", "profit")
        num = next((n for m in money for n in nums if m in n.lower()), nums[0] if nums else None)
        alias = (num.lower() if num.lower().startswith("total") else f"total_{num.lower()}") if num else ""
        measure = alias.replace("_", " ").capitalize()
        steps = [("list_files", {}), ("profile", {"table": name}),
                 ("query_table", {"purpose": f"Count rows in {name}", "sql": f'SELECT count(*) AS row_count FROM "{name}"'})]
        if cat and num:
            steps.append(("query_table", {"purpose": f"{measure} by {cat}", "sql":
                          f'SELECT "{cat}", sum("{num}") AS {alias} FROM "{name}" GROUP BY 1 ORDER BY 2 DESC LIMIT 20'}))
        first_rid = len(executor.results) + 1
        for i, (tool, args) in enumerate(steps):
            tid = f"offline_f{i}"
            yield {"type": "tool_start", "id": tid, "name": tool, "input": args}
            out = executor.execute(tool, args)
            yield {"type": "tool_end", "id": tid, "name": tool, "ok": not out.is_error, **out.ui}
        chart_id = None
        if cat and num:
            out = executor.execute("make_chart", {"result_id": f"r{first_rid + 1}", "type": "bar", "x": cat,
                                                  "y": [alias], "title": f"{measure} by {cat}"})
            chart_id = None if out.is_error else json.loads(out.text)["chart_id"]
        count = executor.results[f"r{first_rid}"].rows[0][0]
        out = executor.execute("final_answer", {
            "answer": f"{info['filename']} has {count:,} rows in table {name}." +
                      (f" The chart shows {measure.lower()} by {cat}." if chart_id else ""),
            "key_numbers": [{"label": "rows", "value": count, "unit": "rows"}],
            "sql": steps[-1][1].get("sql", ""), "tables_used": [name],
            "assumptions": [], "caveats": ["Offline demo: your question was not read; this plan is fixed."]
                                          + [f"{s['column'] or 'table'}: {s['issue']}" for s in info["profile"]["suggestions"]][:3],
            "chart_id": chart_id, "confidence": "medium", "follow_ups": []})
        yield {"type": "tool_end", "id": "offline_f_final", "name": "final_answer", "ok": not out.is_error, **out.ui}
        yield {"type": "done", "usage": {"model_requests": 0, "token_cost_usd": 0.0}, "tool_calls": executor.tool_calls,
               "elapsed_s": round(time.monotonic() - started, 1), "stop_reason": "offline"}
