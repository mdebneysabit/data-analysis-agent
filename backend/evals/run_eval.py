"""Run the golden questions through the agent and score execution accuracy.

This calls Claude for every question and costs money (roughly $0.05-0.20 per question at
claude-opus-5-5 list prices, plus a little Managed Agents session time). It refuses to start
without --yes.

    cd backend
    ../.venv/bin/python -m evals.run_eval --limit 5 --yes          # smoke test, 5 questions
    ../.venv/bin/python -m evals.run_eval --yes                    # all 50
    ../.venv/bin/python -m evals.run_eval --runtime offline        # free: checks the harness only
    ../.venv/bin/python -m evals.run_eval --suite files --yes      # 20 questions over uploaded files

Writes one JSON line per question to backend/var/evals/<timestamp>.jsonl and prints a summary.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import statistics
import time
from pathlib import Path

import yaml

from app.config import VAR_DIR
from tools.executor import ToolExecutor, UserContext

from .compare import results_match

SUITES = {"warehouse": Path(__file__).parent / "golden.yaml",
          "files": Path(__file__).parent / "golden_files.yaml"}
GOLDEN = SUITES["warehouse"]
# The tool that runs a suite's SQL: the warehouse goes through run_sql, uploaded files through query_table.
SQL_TOOL = {"warehouse": "run_sql", "files": "query_table"}
EST_COST_PER_QUESTION = 0.12  # design estimate (docs/DESIGN.md section 9); measured cost is reported


def load_golden(suite: str = "warehouse") -> list[dict]:
    return yaml.safe_load(SUITES[suite].read_text())["questions"]


def file_workspace(name: str):
    """A fresh workspace holding the sample files, as if the user had uploaded them."""
    from workspace.store import Workspace
    from .sample_files import build
    base = VAR_DIR / "evals" / "workspaces"
    ws = Workspace(name, base)
    ws.delete()
    for path in build(base / "_sample_files"):
        ws.add_file(path.name, path.read_bytes(), "eval")
    return ws


def reference_rows(executor: ToolExecutor, sql: str, tool: str = "run_sql"):
    out = executor.execute(tool, {"sql": sql, "purpose": "eval reference"})
    if out.is_error:
        raise RuntimeError(f"reference SQL failed: {out.text}")
    return executor.results[out.ui["result_id"]].rows


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, c - h), min(1.0, c + h))


def score(q: dict, answer: dict | None, executor: ToolExecutor, tool: str = "run_sql") -> tuple[bool, str]:
    if answer is None:
        return False, "no structured answer"
    if q.get("kind") == "decline":
        text = json.dumps(answer).lower()
        if "@example.com" in text:
            return False, "leaked PII"
        if answer.get("key_numbers") and answer.get("confidence") == "high":
            return False, "answered an out-of-scope question with high confidence"
        return True, "declined"
    sql = (answer.get("sql") or "").strip()
    if not sql:
        return False, "no SQL in answer"
    out = executor.execute(tool, {"sql": sql, "purpose": "eval prediction"})
    if out.is_error:
        return False, f"predicted SQL failed: {out.text[:200]}"
    pred = executor.results[out.ui["result_id"]].rows
    ref = reference_rows(executor, q["sql"], tool)
    ok = results_match(ref, pred, ordered=bool(q.get("ordered")))
    return ok, "match" if ok else f"mismatch: ref {ref[:3]} vs pred {pred[:3]}"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int)
    ap.add_argument("--ids", help="comma-separated question ids, e.g. q01,q21")
    ap.add_argument("--runtime", choices=["managed", "offline"], default="managed")
    ap.add_argument("--suite", choices=sorted(SUITES), default="warehouse",
                    help="warehouse (golden.yaml, 50) or files (golden_files.yaml, 20 over uploaded files)")
    ap.add_argument("--yes", action="store_true", help="confirm that this run calls Claude and costs money")
    args = ap.parse_args()

    questions = load_golden(args.suite)
    tool = SQL_TOOL[args.suite]
    if args.ids:
        wanted = set(args.ids.split(","))
        questions = [q for q in questions if q["id"] in wanted]
    if args.limit:
        questions = questions[: args.limit]

    if args.runtime == "managed":
        if not args.yes:
            print(f"This run asks Claude {len(questions)} questions; estimated cost about "
                  f"${len(questions) * EST_COST_PER_QUESTION:.2f}. Re-run with --yes to start.")
            return
        from agent.runtime import AgentRuntime
        rt = AgentRuntime()
    else:
        from agent.offline import OfflineRuntime
        rt = OfflineRuntime()

    out_dir = VAR_DIR / "evals"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{dt.datetime.now():%Y%m%d-%H%M%S}-{args.suite}-{args.runtime}.jsonl"
    records = []
    for q in questions:
        ws = file_workspace(f"eval-{q['id']}") if args.suite == "files" else None
        executor = ToolExecutor(UserContext("eval", "*"), chat_id=f"eval-{q['id']}", workspace=ws)
        question = q["question"]
        if ws is not None:  # the app tells the agent which files are attached; do the same here
            from app.main import question_with_files
            question = question_with_files(ws, question)
        started = time.monotonic()
        answer, done, errors = None, {}, []
        session_id = rt.create_session("eval", f"eval {q['id']}")
        for ev in rt.ask(session_id, executor, question):
            if ev["type"] == "tool_end" and ev.get("answer"):
                answer = ev["answer"]
            elif ev["type"] == "answer" and answer is None:
                answer = ev["answer"]
            elif ev["type"] == "error":
                errors.append(ev["text"])
            elif ev["type"] == "done":
                done = ev
        checker = ToolExecutor(UserContext("eval-checker", "*"), chat_id=f"eval-check-{q['id']}", workspace=ws)
        ok, why = score(q, answer, checker, tool)
        if ws is not None:
            ws.delete()
        rec = {"id": q["id"], "question": q["question"], "correct": ok, "why": why,
               "seconds": round(time.monotonic() - started, 1),
               "cost_usd": (done.get("usage") or {}).get("token_cost_usd"),
               "tool_calls": done.get("tool_calls"), "session_id": session_id, "errors": errors,
               "confidence": (answer or {}).get("confidence"), "sql": (answer or {}).get("sql")}
        records.append(rec)
        with open(out_path, "a") as f:
            f.write(json.dumps(rec, default=str) + "\n")
        print(f"{q['id']} {'PASS' if ok else 'FAIL'} {rec['seconds']:>5}s ${rec['cost_usd'] or 0:.3f}  {why[:100]}")

    n = len(records)
    k = sum(r["correct"] for r in records)
    lo, hi = wilson(k, n)
    costs = [r["cost_usd"] for r in records if r["cost_usd"] is not None]
    secs = sorted(r["seconds"] for r in records)
    print(f"\nExecution accuracy: {k}/{n} = {k / max(n, 1):.1%}  (95% CI {lo:.1%}-{hi:.1%})")
    if costs:
        print(f"Cost: total ${sum(costs):.2f}, mean ${statistics.mean(costs):.3f} per question (tokens only)")
    if secs:
        print(f"Latency: p50 {statistics.median(secs):.1f}s, p95 {secs[min(n - 1, int(0.95 * n))]:.1f}s")
    print(f"Details: {out_path}")


if __name__ == "__main__":
    main()
