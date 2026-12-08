"""Tool executor tests against the seeded local database (run seed/seed.py first)."""
import json

from app.config import settings


def run(ex, name, **kw):
    out = ex.execute(name, kw)
    return out, json.loads(out.text)


def test_search_catalog_finds_certified_metric(executor):
    out, body = run(executor, "search_catalog", query="revenue by region last year")
    names = [r["name"] for r in body["results"]]
    assert "revenue" in names
    rev = next(r for r in body["results"] if r["name"] == "revenue")
    assert rev["certified"] and "completed" in rev["certified_sql"]


def test_describe_table_hides_pii_and_samples(executor):
    out, body = run(executor, "describe_table", table="customers")
    email = next(c for c in body["columns"] if c["name"] == "email")
    assert email.get("restricted")
    assert "email" not in body.get("sample_values", {})
    assert "name" not in body.get("sample_values", {})          # high-cardinality: no samples
    assert set(body["sample_values"]["segment"]) == {"Enterprise", "SMB", "Consumer"}


def test_run_sql_returns_preview_and_stores_result(executor):
    out, body = run(executor, "run_sql", sql="SELECT order_id, order_date FROM sales.orders ORDER BY order_id",
                    purpose="list orders")
    assert not out.is_error
    assert body["row_count"] == settings.max_result_rows and body["row_count_note"]
    assert len(body["rows"]) == settings.preview_rows
    assert body["result_id"] in executor.results


def test_row_level_security_limits_rows(executor, emea_executor):
    q = "SELECT count(*) AS n, count(DISTINCT region_id) AS regions FROM sales.orders"
    _, all_rows = run(executor, "run_sql", sql=q, purpose="count")
    _, emea = run(emea_executor, "run_sql", sql=q, purpose="count")
    assert all_rows["rows"][0][1] == 4
    assert emea["rows"][0][1] == 1
    assert 0 < emea["rows"][0][0] < all_rows["rows"][0][0]


def test_role_without_regions_sees_no_sales_rows(tmp_path):
    from app.main import DEMO_USERS
    from tools.executor import ToolExecutor, UserContext
    pm = ToolExecutor(UserContext("dina", DEMO_USERS["dina"]["allowed_regions"]), audit_path=tmp_path / "a.jsonl")
    _, body = run(pm, "run_sql", sql="SELECT count(*) AS n FROM sales.orders", purpose="count")
    assert DEMO_USERS["dina"]["name"] == "Project Manager" and body["rows"][0][0] == 0


def test_guard_refusal_counts_as_failure(executor):
    out, body = run(executor, "run_sql", sql="DELETE FROM sales.orders", purpose="x")
    assert out.is_error and "REFUSED" in body["error"]
    assert executor.sql_failures == 1


def test_database_error_is_returned_to_agent(executor):
    out, body = run(executor, "run_sql", sql="SELECT no_such_column FROM sales.orders", purpose="x")
    assert out.is_error and "DATABASE ERROR" in body["error"] and "no_such_column" in body["error"]


def test_sql_failure_limit(executor):
    for _ in range(settings.max_sql_failures):
        run(executor, "run_sql", sql="SELECT nope FROM sales.orders", purpose="x")
    out, body = run(executor, "run_sql", sql="SELECT 1", purpose="x")
    assert out.is_error and "Stop querying" in body["error"]


def test_tool_call_limit(executor):
    for _ in range(settings.max_tool_calls):
        run(executor, "search_catalog", query="revenue")
    out, body = run(executor, "search_catalog", query="revenue")
    assert out.is_error and "limit" in body["error"]
    # final_answer is still allowed after the limit
    out, _ = run(executor, "final_answer", answer="Stopped early.", confidence="low")
    assert not out.is_error


def test_invalid_input_rejected(executor):
    out, body = run(executor, "run_sql", sql="SELECT 1")  # missing purpose
    assert out.is_error and "INVALID_INPUT" in body["error"]
    out, body = run(executor, "run_sql", sql="SELECT 1", purpose="x", extra="y")
    assert out.is_error


def test_chart_and_grounded_final_answer(executor):
    _, r = run(executor, "run_sql", purpose="revenue by year", sql=(
        "SELECT extract(year FROM o.order_date)::int AS year, "
        "round(sum(oi.quantity * oi.unit_price * (1 - oi.discount)), 2) AS revenue "
        "FROM sales.order_items oi JOIN sales.orders o ON o.order_id = oi.order_id "
        "WHERE o.status = 'completed' GROUP BY 1 ORDER BY 1"))
    rid, rows = r["result_id"], r["rows"]
    out, c = run(executor, "make_chart", result_id=rid, type="bar", x="year", y=["revenue"], title="Revenue by year")
    assert not out.is_error and c["chart_id"] == "c1"

    out, _ = run(executor, "make_chart", result_id=rid, type="bar", x="year", y=["missing"], title="t")
    assert out.is_error

    # A made-up number is sent back once ...
    out, body = run(executor, "final_answer", answer="x", confidence="high",
                    key_numbers=[{"label": "2025 revenue", "value": 123.0, "unit": "USD"}])
    assert out.is_error and "do not appear" in body["error"]
    # ... a grounded one is accepted, with the chart attached.
    out, _ = run(executor, "final_answer", answer="Revenue grew.", confidence="high", chart_id="c1",
                 key_numbers=[{"label": "2025 revenue", "value": rows[1][1], "unit": "USD"}])
    assert not out.is_error
    assert executor.final_answer["chart"]["chart_id"] == "c1"
    assert executor.final_answer["ungrounded_numbers"] == []


def test_percent_grounding(executor):
    run(executor, "run_sql", purpose="cancel rate",
        sql="SELECT avg((status = 'cancelled')::int) AS rate FROM sales.orders")
    rate = executor.results["r1"].rows[0][0]
    out, _ = run(executor, "final_answer", answer="x", confidence="high",
                 key_numbers=[{"label": "cancel rate", "value": round(rate * 100, 1), "unit": "%"}])
    assert not out.is_error


def test_audit_log_written(executor):
    run(executor, "run_sql", sql="SELECT 1 AS one", purpose="ping")
    lines = executor.audit_path.read_text().splitlines()
    rec = json.loads(lines[-1])
    assert rec["tool"] == "run_sql" and rec["user"] == "test-admin" and rec["rows"] == 1
