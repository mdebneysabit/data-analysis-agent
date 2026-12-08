"""Phase 1, tables from files: parsing, profiling, the locked-down DuckDB workspace, file tools and API."""
import datetime as dt
import json
import os
import time

import duckdb
import pytest
from openpyxl import Workbook

from evals.run_eval import load_golden
from evals.sample_files import build
from ingest.parse import IngestError, detect_kind, load_file
from ingest.profile import detect_pii
from tools.executor import ToolExecutor, UserContext
from workspace.store import Workspace, cleanup_expired


@pytest.fixture
def ws(tmp_path):
    return Workspace("test", tmp_path / "ws")


def file_executor(ws, tmp_path):
    return ToolExecutor(UserContext("test", "*"), chat_id="t", audit_path=tmp_path / "audit.jsonl", workspace=ws)


def xlsx_bytes(tmp_path, sheets):
    wb = Workbook()
    wb.remove(wb.active)
    for title, rows in sheets.items():
        sh = wb.create_sheet(title)
        for r in rows:
            sh.append(r)
    p = tmp_path / "book.xlsx"
    wb.save(p)
    return p.read_bytes()


# ---- parsing --------------------------------------------------------------------------------
def test_csv_windows_encoding_and_semicolons(ws):
    data = "region;amount\nNörth;100\nNörth;200\nSouth;5\n".encode("cp1252")
    assert ws.add_file("sales.csv", data, "u")["tables"] == ["sales"]
    assert ws.query('SELECT region, sum(amount) FROM sales GROUP BY 1 ORDER BY 2 DESC', 10, 10)[1][0] == ("Nörth", 300)


def test_utf16_tsv(ws):
    data = "a\tb\n1\tx\n2\ty\n".encode("utf-16")
    ws.add_file("t.tsv", data, "u")
    assert ws.query("SELECT sum(a) FROM t", 10, 10)[1] == [(3,)]


def test_xlsx_title_rows_and_sheets(ws, tmp_path):
    data = xlsx_bytes(tmp_path, {
        "Q1": [["Quarterly report"], [], ["store", "sales", "day"],
               ["A", 10, dt.datetime(2025, 1, 2)], ["B", 20, dt.datetime(2025, 1, 3)]],
        "Notes": [["owner", "team"], ["Sam", "ops"]],
    })
    rec = ws.add_file("report.xlsx", data, "u")
    assert rec["tables"] == ["report_q1", "report_notes"]
    cols, rows, _ = ws.query("SELECT store, sales, day FROM report_q1 ORDER BY store", 10, 10)
    assert rows == [("A", 10, dt.date(2025, 1, 2)), ("B", 20, dt.date(2025, 1, 3))]  # midnight datetimes -> dates


def test_json_jsonl_parquet(ws, tmp_path):
    ws.add_file("a.json", json.dumps([{"k": "x", "v": 1}, {"k": "y", "v": 2}]).encode(), "u")
    ws.add_file("b.jsonl", b'{"k":"x","v":3}\n{"k":"z","v":4}\n', "u")
    pq = tmp_path / "c.parquet"
    duckdb.sql(f"COPY (SELECT 'p' AS k, 5 AS v) TO '{pq}' (FORMAT parquet)")
    ws.add_file("c.parquet", pq.read_bytes(), "u")
    assert set(ws.tables()) == {"a", "b", "c"}
    total = ws.query("SELECT (SELECT sum(v) FROM a) + (SELECT sum(v) FROM b) + (SELECT sum(v) FROM c)", 10, 10)[1]
    assert total == [(15,)]


@pytest.mark.parametrize("name,data,msg", [
    ("macro.xlsm", b"PK\x03\x04", "macro"),
    ("doc.pdf", b"%PDF-1.7", "pdf"),
    ("old.doc", b"\xd0\xcf\x11\xe0", "docx"),
    ("fake.xlsx", b"a,b\n1,2\n", "not"),
    ("bin.csv", b"a,b\n\x00\x01\x02", "binary"),
    ("empty.csv", b"", "empty"),
])
def test_refused_files(ws, name, data, msg):
    with pytest.raises(IngestError, match=f"(?i){msg}"):
        ws.add_file(name, data, "u")
    assert not ws.has_tables()


def test_duplicate_upload_refused(ws):
    ws.add_file("a.csv", b"x\n1\n", "u")
    with pytest.raises(IngestError, match="same file"):
        ws.add_file("copy.csv", b"x\n1\n", "u")


def test_limits_and_partial_tables_dropped(tmp_path):
    conn = duckdb.connect(str(tmp_path / "db.duckdb"))
    p = tmp_path / "wide.csv"
    p.write_text(",".join(f"c{i}" for i in range(5)) + "\n" + ",".join("1" * 5) + "\n")
    with pytest.raises(IngestError, match="columns"):
        load_file(conn, p, "csv", "wide.csv", set(), max_rows=100, max_columns=3)
    p.write_text("x\n" + "\n".join(str(i) for i in range(50)))
    with pytest.raises(IngestError, match="rows"):
        load_file(conn, p, "csv", "long.csv", set(), max_rows=10, max_columns=10)
    assert conn.execute("SELECT count(*) FROM duckdb_tables()").fetchone()[0] == 0


def test_detect_kind_checks_magic_bytes():
    assert detect_kind("x.parquet", b"PAR1....") == "parquet"
    with pytest.raises(IngestError):
        detect_kind("x.parquet", b"a,b\n")


# ---- profiling -------------------------------------------------------------------------------
def test_pii_detection():
    assert detect_pii("email", []) == "email address"
    assert detect_pii("contact", [f"p{i}@example.com" for i in range(10)]) == "email address"
    assert detect_pii("ref", ["4111 1111 1111 1111"] * 6) == "payment card"
    assert detect_pii("ref", ["1234 5678 9012 3456"] * 6) is None  # fails the Luhn check
    assert detect_pii("city", ["Leeds", "York", "Bath", "Bristol", "Cardiff"]) is None


def test_profile_flags_and_masks(ws):
    rows = ["id,price,email,note"] + [f"{i},\"{i}.50\",u{i}@example.com,{'' if i % 2 else 'x'}" for i in range(30)]
    ws.add_file("p.csv", "\n".join(rows).encode(), "u")
    info = ws.tables()["p"]
    assert info["restricted_columns"] == ["email"]
    cols = {c["name"]: c for c in info["profile"]["columns"]}
    assert cols["email"]["pii"] == "email address"
    assert "@example.com" not in json.dumps(info["profile"])  # PII values are masked in the profile
    assert any(s["column"] == "note" and "missing" in s["issue"] for s in info["profile"]["suggestions"])


# ---- the locked-down DuckDB workspace ----------------------------------------------------------
@pytest.fixture
def loaded(ws, tmp_path):
    for p in build(tmp_path / "samples"):
        ws.add_file(p.name, p.read_bytes(), "u")
    return ws


@pytest.mark.parametrize("sql", [
    "SELECT * FROM read_csv('/etc/passwd')",
    "SELECT * FROM '/etc/passwd'",
    "SELECT read_text('/etc/passwd')",
    "ATTACH '/tmp/x.duckdb' AS x",
    "INSTALL httpfs",
    "COPY store_orders TO '/tmp/out.csv'",
    "CREATE TABLE z AS SELECT 1",
    "SET enable_external_access = true",
    "SELECT * FROM sales.orders",  # warehouse tables are not in the file workspace
])
def test_query_table_blocks_escapes(loaded, tmp_path, sql):
    out = file_executor(loaded, tmp_path).execute("query_table", {"sql": sql, "purpose": "attack"})
    assert out.is_error, out.text


def test_restricted_column_until_allowed(loaded, tmp_path):
    ex = file_executor(loaded, tmp_path)
    for sql in ("SELECT customer_email FROM store_orders", "SELECT * FROM store_orders"):
        assert ex.execute("query_table", {"sql": sql, "purpose": "pii"}).is_error
    assert loaded.allow_column("store_orders", "customer_email", "u")
    out = ex.execute("query_table", {"sql": "SELECT count(DISTINCT customer_email) FROM store_orders", "purpose": "ok"})
    assert not out.is_error, out.text
    assert loaded.tables()["store_orders"]["allowed_columns"] == ["customer_email"]


def test_engine_lockdown_even_without_guard(loaded):
    with pytest.raises(duckdb.Error):
        loaded.query("SELECT * FROM read_csv('/etc/passwd')", 10, 10)
    with pytest.raises(duckdb.Error):
        loaded.query("CREATE TABLE z AS SELECT 1", 10, 10)


def test_query_timeout(loaded):
    start = time.monotonic()
    with pytest.raises(duckdb.Error):
        loaded.query("SELECT count(*) FROM range(100000000000) a, range(1000) b", 10, 0.3)
    assert time.monotonic() - start < 5


def test_remove_file_and_cleanup(loaded, tmp_path):
    rec = next(f for f in loaded.meta()["files"] if f["filename"] == "store_returns.xlsx")
    assert loaded.remove_file(rec["file_id"])
    assert set(loaded.tables()) == {"store_orders"}
    with pytest.raises(duckdb.Error):
        loaded.query("SELECT * FROM store_returns_stores", 10, 10)
    old = time.time() - 40 * 86400
    for p in [loaded.root, *loaded.root.rglob("*")]:
        os.utime(p, (old, old))
    assert cleanup_expired(30, loaded.root.parent) == ["test"]
    assert not loaded.root.exists()


# ---- file tools through the executor ----------------------------------------------------------
def test_file_tools_end_to_end(loaded, tmp_path):
    ex = file_executor(loaded, tmp_path)
    listed = ex.execute("list_files", {})
    assert "store_returns_returns" in listed.text and not listed.is_error
    prof = ex.execute("profile", {"table": "store_orders"})
    assert "customer_email" in prof.text and "@example.com" not in prof.text
    out = ex.execute("query_table", {"sql": "SELECT region, sum(revenue) AS rev FROM store_orders GROUP BY 1",
                                     "purpose": "revenue by region"})
    assert not out.is_error and out.ui["result_id"] == "r1"
    chart = ex.execute("make_chart", {"result_id": "r1", "type": "bar", "x": "region", "y": ["rev"], "title": "Rev"})
    assert not chart.is_error, chart.text
    total = round(sum(r[1] for r in ex.results["r1"].rows), 2)
    north = next(r[1] for r in ex.results["r1"].rows if r[0] == "North")
    answer = {"answer": "North leads.", "key_numbers": [{"label": "North", "value": round(north, 2), "unit": "GBP"}],
              "sql": "SELECT region, sum(revenue) FROM store_orders GROUP BY 1", "tables_used": ["store_orders"],
              "chart_id": chart.ui.get("chart_id"), "confidence": "high"}
    assert not ex.execute("final_answer", answer).is_error
    made_up = dict(answer, key_numbers=[{"label": "Total", "value": total + 12345, "unit": "GBP"}])
    warned = ToolExecutor(UserContext("t", "*"), chat_id="t2", audit_path=tmp_path / "a2.jsonl", workspace=loaded)
    warned.execute("query_table", {"sql": "SELECT sum(revenue) FROM store_orders", "purpose": "total"})
    first = warned.execute("final_answer", made_up)
    assert first.is_error and "query_table" in first.text


def test_file_tools_without_files(tmp_path):
    ex = ToolExecutor(UserContext("t", "*"), audit_path=tmp_path / "a.jsonl")
    assert ex.execute("query_table", {"sql": "SELECT 1", "purpose": "x"}).is_error
    assert "no files" in ex.execute("list_files", {}).text.lower()


# ---- golden file questions are sound -----------------------------------------------------------
GOLDEN_FILES = load_golden("files")


def test_twenty_file_questions():
    assert len(GOLDEN_FILES) == 20 and len({q["id"] for q in GOLDEN_FILES}) == 20


@pytest.mark.parametrize("q", [q for q in GOLDEN_FILES if q.get("kind", "answer") == "answer"], ids=lambda q: q["id"])
def test_file_reference_sql_runs(loaded, tmp_path, q):
    ex = file_executor(loaded, tmp_path)
    out = ex.execute("query_table", {"sql": q["sql"], "purpose": "golden"})
    assert not out.is_error, out.text
    rows = ex.results[out.ui["result_id"]].rows
    assert rows and all(v is not None for v in rows[0])


# ---- API -------------------------------------------------------------------------------------
@pytest.fixture
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import app.main as main
    monkeypatch.setattr(main, "Workspace", lambda cid: Workspace(cid, tmp_path / "api"))
    monkeypatch.setattr(main, "VAR_DIR", tmp_path, raising=False)
    return TestClient(main.app)


def test_api_upload_list_allow_delete(client):
    alice = {"X-Demo-User": "alice"}
    cid = client.post("/api/chats", headers=alice).json()["chat_id"]
    csv = "\n".join(["id,city,email"] + [f"{i},Leeds,u{i}@example.com" for i in range(25)]).encode()
    r = client.post(f"/api/chat/{cid}/files", headers=alice,
                    files=[("files", ("people.csv", csv, "text/csv")), ("files", ("bad.pdf", b"%PDF-1.4", "application/pdf"))])
    body = r.json()
    assert r.status_code == 200
    assert [x["ok"] for x in body["results"]] == [True, False]
    f = body["files"][0]
    assert f["tables"][0]["restricted_columns"] == ["email"]

    assert client.get(f"/api/chat/{cid}/files", headers={"X-Demo-User": "bob"}).status_code == 404  # not bob's chat
    assert client.post(f"/api/chat/{cid}/files", headers={"X-Demo-User": "bob"},
                       files=[("files", ("x.csv", b"a\n1\n", "text/csv"))]).status_code == 404
    assert client.get(f"/api/chat/{cid}/files").status_code == 401

    r = client.post(f"/api/chat/{cid}/tables/people/allow-column", headers=alice, json={"column": "city"})
    assert r.status_code == 404  # only restricted columns can be allowed
    r = client.post(f"/api/chat/{cid}/tables/people/allow-column", headers=alice, json={"column": "email"})
    assert r.json()["files"][0]["tables"][0]["allowed_columns"] == ["email"]

    assert client.delete(f"/api/chat/{cid}/files/{f['file_id']}", headers=alice).json()["files"] == []


def test_csv_export_escapes_formulas():
    from app.main import _csv_safe
    assert _csv_safe("=HYPERLINK(\"x\")") == "'=HYPERLINK(\"x\")"
    assert _csv_safe("@SUM(A1)") == "'@SUM(A1)"
    assert _csv_safe("North") == "North"
    assert _csv_safe(-5) == -5


# ---- Bangladeshi sample packs ----------------------------------------------------------------
@pytest.mark.parametrize("pack,tables,locked", [
    ("retail", {"orders_2025", "division_targets_2025"}, ("orders_2025", "customer_phone")),
    ("software", {"projects_2025", "operations_2025_timesheets", "operations_2025_invoices"},
     ("projects_2025", "project_manager_email")),
])
def test_sample_packs_load(ws, tmp_path, pack, tables, locked):
    from samples.packs import PACKS, pack_files
    for p in pack_files(pack, tmp_path / "samples"):
        ws.add_file(p.name, p.read_bytes(), "u")
    assert set(ws.tables()) == tables
    assert locked[1] in ws.tables()[locked[0]]["restricted_columns"]
    assert len(PACKS[pack]["questions"]) == 5


def test_sample_pack_files_are_deterministic(tmp_path):
    from samples.packs import pack_files
    a = pack_files("retail", tmp_path / "a")[0].read_bytes()
    b = pack_files("retail", tmp_path / "b")[0].read_bytes()
    assert a == b


def test_api_sample_packs(client):
    alice = {"X-Demo-User": "alice"}
    assert {p["id"] for p in client.get("/api/samples").json()} == {"retail", "software"}
    cid = client.post("/api/chats", headers=alice).json()["chat_id"]
    assert client.post(f"/api/chat/{cid}/samples/nope", headers=alice).status_code == 404
    assert client.post(f"/api/chat/{cid}/samples/retail", headers={"X-Demo-User": "bob"}).status_code == 404
    body = client.post(f"/api/chat/{cid}/samples/retail", headers=alice).json()
    assert all(r["ok"] for r in body["results"]) and len(body["files"]) == 2
    again = client.post(f"/api/chat/{cid}/samples/retail", headers=alice).json()  # second click: duplicates refused
    assert not any(r["ok"] for r in again["results"]) and len(again["files"]) == 2


def test_chat_cap_drops_the_oldest_chat(client, monkeypatch):
    import app.main as main
    monkeypatch.setattr(main, "MAX_CHATS", 2)
    monkeypatch.setattr(main, "_chats", {})
    alice = {"X-Demo-User": "alice"}
    first = client.post("/api/chats", headers=alice).json()["chat_id"]
    client.post(f"/api/chat/{first}/files", headers=alice, files=[("files", ("a.csv", b"a\n1\n", "text/csv"))])
    root = main._chats[first].workspace.root
    assert root.exists()
    client.post("/api/chats", headers=alice)
    client.post("/api/chats", headers=alice)
    assert first not in main._chats and len(main._chats) == 2 and not root.exists()
    assert client.get(f"/api/chat/{first}/files", headers=alice).status_code == 404
