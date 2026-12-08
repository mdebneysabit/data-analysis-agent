"""Documents, citations, and the project-manager features (health, status report), on the software sample pack."""
import json
import zipfile
from io import BytesIO

import pytest

from agent.offline import OfflineRuntime
from ingest.documents import read_document, stem
from ingest.parse import IngestError
from projects import health as rules
from tools import doc_search
from tools.executor import ToolExecutor, UserContext
from workspace.store import Workspace


def _docx(paragraphs: list[tuple[str, str]]) -> bytes:
    body = "".join(
        f'<w:p><w:pPr><w:pStyle w:val="{style}"/></w:pPr><w:r><w:t>{text}</w:t></w:r></w:p>' if style
        else f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>" for style, text in paragraphs)
    doc = ('<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="http://schemas.openxmlformats.org/'
           f'wordprocessingml/2006/main"><w:body>{body}</w:body></w:document>')
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", doc)
    return buf.getvalue()


def _pdf(pages: list[list[str]]) -> bytes:
    """A minimal valid PDF: one Helvetica text line per string, one page per list."""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", None, "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for lines in pages:
        text = "BT /F1 11 Tf 14 TL 50 780 Td " + " ".join(
            "(" + l.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") + ") Tj T*" for l in lines) + " ET"
        objs.append(f"<< /Length {len(text)} >>\nstream\n{text}\nendstream")
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents {len(objs)} 0 R "
                    "/Resources << /Font << /F1 3 0 R >> >> >>")
        kids.append(f"{len(objs)} 0 R")
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"
    out, offsets = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{o}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += "".join(f"{o:010d} 00000 n \n" for o in offsets).encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


@pytest.fixture
def ws(tmp_path):
    return Workspace("test", tmp_path / "ws")


@pytest.fixture(scope="module")
def software(tmp_path_factory):
    from samples.packs import pack_files
    base = tmp_path_factory.mktemp("pack")
    w = Workspace("sw", base / "ws")
    for p in pack_files("software", base / "samples"):
        w.add_file(p.name, p.read_bytes(), "u")
    featured = json.loads((base / "samples" / "software" / "featured.json").read_text())
    return w, featured


def _ex(ws, tmp_path):
    return ToolExecutor(UserContext("u", "*"), audit_path=tmp_path / "audit.jsonl", workspace=ws)


# ---- reading documents -----------------------------------------------------------------------
def test_markdown_passages_keep_headings(ws):
    md = "# Kickoff\n\nWe agreed the scope.\n\n## Risks\n\n- Vendor is late.\n- Budget is tight.\n".encode()
    ws.add_file("notes.md", md, "u")
    assert not ws.has_tables() and ws.has_documents() and ws.has_files()
    ps = ws.passages("notes")
    assert ps[0]["heading"] == "Kickoff" and "scope" in ps[0]["text"]
    assert any(p["heading"] == "Risks" and "Vendor is late" in p["text"] for p in ps)
    assert [p["id"] for p in ps] == [f"p{i}" for i in range(1, len(ps) + 1)]


def test_docx_headings_and_text(ws):
    data = _docx([("Heading1", "Payment terms"), ("", "Invoices are due in 30 days."),
                  ("Heading1", "Acceptance"), ("", "The client has 10 working days to accept.")])
    ws.add_file("contract.docx", data, "u")
    ps = ws.passages("contract")
    assert {p["heading"] for p in ps} == {"Payment terms", "Acceptance"}
    assert any("10 working days" in p["text"] for p in ps)


def test_pdf_pages_and_citations(ws):
    pytest.importorskip("pypdf")
    data = _pdf([["Vendor contract", "Payment is due within 45 days of invoice."],
                 ["Termination", "Either party may end the contract with 60 days notice."]])
    ws.add_file("vendor_contract.pdf", data, "u")
    assert ws.documents()["vendor_contract"]["pages"] == 2
    hit = doc_search.search(ws, "termination notice")[0]
    assert hit["page"] == 2
    assert doc_search.check_quote(ws, hit["document"], hit["passage"], "end the contract with 60 days notice")["verified"]


def test_long_pdf_page_is_split(ws):
    pytest.importorskip("pypdf")
    ws.add_file("long.pdf", _pdf([[f"Line {i}: the supplier delivers the goods to the warehouse on time." for i in range(45)]]), "u")
    ps = ws.passages("long")
    assert len(ps) > 1 and all(len(p["text"]) <= 900 and p["page"] == 1 for p in ps)


@pytest.mark.parametrize("name,data,msg", [
    ("scan.pdf", None, "scan"), ("broken.pdf", b"%PDF-1.4\ngarbage", "could not read"),
])
def test_bad_pdfs_are_refused(ws, name, data, msg):
    pytest.importorskip("pypdf")
    with pytest.raises(IngestError, match=f"(?i){msg}"):
        ws.add_file(name, data or _pdf([[]]), "u")
    assert not ws.has_files()


def test_long_text_is_split_into_passages(tmp_path):
    p = tmp_path / "long.txt"
    p.write_text("\n\n".join(f"Paragraph {i} " + "word " * 60 for i in range(40)))
    ps = read_document(p, "text")
    assert len(ps) > 5 and all(len(x["text"]) <= 900 for x in ps)


def test_bad_documents_are_refused(ws):
    with pytest.raises(IngestError):
        ws.add_file("empty.txt", b"   \n\n  ", "u")
    with pytest.raises(IngestError):
        ws.add_file("broken.docx", b"PK\x03\x04not really a zip", "u")
    assert not ws.has_files()


def test_removing_a_document(ws):
    rec = ws.add_file("notes.txt", b"Hello there. The vendor is late.", "u")
    assert ws.has_documents()
    assert ws.remove_file(rec["file_id"])
    assert not ws.has_documents() and ws.passages("notes") == []


# ---- search and citations --------------------------------------------------------------------
def test_stemming():
    assert stem("blockers") == stem("blocked") == stem("blocker") == "block"
    assert stem("meetings") == stem("meeting") and stem("acceptance") == stem("accepted")
    assert stem("decisions") == "decision" and stem("class") == "class" and stem("bus") == "bus"


def test_search_ranks_the_right_passage(software):
    w, f = software
    hits = doc_search.search(w, "payment terms", limit=3)
    assert hits[0]["heading"] == "5. Payment terms" and hits[0]["file"].endswith(".docx")
    hits = doc_search.search(w, "CR-014 approved", limit=3)
    assert any("CR-014" in h["text"] for h in hits)
    assert doc_search.search(w, "zebra giraffe") == []


def test_citation_check(software):
    w, _ = software
    hit = doc_search.search(w, "payment terms", limit=1)[0]
    quote = hit["text"].split(".")[0]
    ok = doc_search.check_quote(w, hit["document"], hit["passage"], "  " + quote.upper() + " ")
    assert ok["verified"] and ok["file"].endswith(".docx")
    bad = doc_search.check_quote(w, hit["document"], hit["passage"], "100% paid up front on signing")
    assert not bad["verified"] and "not found" in bad["problem"]
    assert not doc_search.check_quote(w, hit["document"], "p999", quote)["verified"]
    assert not doc_search.check_quote(w, "nope", "p1", quote)["verified"]
    # a file name works as well as the id
    assert doc_search.check_quote(w, hit["file"], hit["passage"], quote)["verified"]


def test_final_answer_bounces_a_made_up_quote_once(software, tmp_path):
    w, _ = software
    ex = _ex(w, tmp_path)
    hit = doc_search.search(w, "payment terms", limit=1)[0]
    fake = {"answer": "Payment is all up front.", "confidence": "high",
            "citations": [{"document": hit["document"], "passage": hit["passage"], "quote": "all up front on signing"}]}
    out = ex.execute("final_answer", fake)
    assert out.is_error and "could not be verified" in json.loads(out.text)["error"]
    out = ex.execute("final_answer", fake)  # second try is accepted, but flagged
    assert not out.is_error and out.ui["answer"]["citations"][0]["verified"] is False


# ---- project health and status ---------------------------------------------------------------
def test_detects_project_tables(software):
    w, _ = software
    found = rules.detect(w)
    assert set(found) == {"projects", "timesheets", "invoices"}


def test_health_flags_the_late_and_the_soon_project(software):
    w, f = software
    h = rules.health(w)
    assert h["as_of"] == "2025-12-31" and h["open_projects"] == h["red"] + h["amber"] + h["green"]
    by = {a["project"]: a for a in h["at_risk"]}
    late, soon = by[f["late"]], by[f["soon"]]
    assert late["rag"] == "red" and soon["rag"] == "red"
    kinds = lambda a: {w["rule"] for w in a["warnings"]}  # noqa: E731
    assert {"past_deadline", "work_falling"} <= kinds(late)
    assert "deadline_soon" in kinds(soon)
    # warnings from documents quote a passage that really exists
    for a in (late, soon):
        for warn in a["warnings"]:
            if warn.get("source"):
                s = warn["source"]
                assert doc_search.check_quote(w, s["doc"], s["passage"], s["quote"])["verified"]
    # red projects come first
    rags = [a["rag"] for a in h["at_risk"]]
    assert rags == sorted(rags, key=lambda r: {"red": 0, "amber": 1}[r])


def test_status_of_one_project(software):
    w, f = software
    st = rules.status(w, f["late"].lower())  # case does not matter
    assert st["rag"] == "red" and st["project"]["project_id"] == f["late"]
    assert "project_manager_email" not in st["project"]  # locked column never read
    assert st["work_by_month"] and st["notes"] and st["billing"]["overdue"] > 0
    assert "not found" in rules.status(w, "P-0000")["error"]


def test_health_needs_a_projects_table(ws):
    ws.add_file("t.csv", b"a,b\n1,2\n", "u")
    assert "No project list" in rules.health(ws)["error"]


def test_project_tools_register_their_figures(software, tmp_path):
    w, f = software
    ex = _ex(w, tmp_path)
    out = ex.execute("project_health", {})
    h = json.loads(out.text)
    assert not out.is_error and out.ui["rows"] and "red" in out.ui["summary"]
    # numbers from the health check are grounded, so a final answer may quote them
    ans = ex.execute("final_answer", {"answer": f"{h['red']} projects are red.", "confidence": "high",
                                      "key_numbers": [{"label": "red", "value": h["red"], "unit": "projects"}]})
    assert ans.ui["answer"]["ungrounded_numbers"] == []
    assert ex.execute("project_status", {"project": "P-0000"}).is_error


def test_document_tools(software, tmp_path):
    w, _ = software
    ex = _ex(w, tmp_path)
    out = json.loads(ex.execute("search_documents", {"query": "acceptance", "limit": 3}).text)
    doc = out["passages"][0]["document"]
    part = json.loads(ex.execute("read_document", {"document": doc, "from_passage": 1, "count": 2}).text)
    assert len(part["passages"]) == 2 and part["passages"][0]["id"] == "p1"
    assert ex.execute("read_document", {"document": "nope"}).is_error
    listing = json.loads(ex.execute("list_files", {}).text)
    assert sum(1 for f in listing["files"] if f.get("document")) == 3


def test_document_tools_without_documents(ws, tmp_path):
    ws.add_file("t.csv", b"a,b\n1,2\n", "u")
    assert _ex(ws, tmp_path).execute("search_documents", {"query": "risk"}).is_error


# ---- offline plans ---------------------------------------------------------------------------
def _run(w, tmp_path, question):
    evs = list(OfflineRuntime().ask("s", _ex(w, tmp_path), question))
    assert not [e for e in evs if e["type"] == "error"], evs
    return next(e["answer"] for e in evs if e.get("answer")), [e["name"] for e in evs if e["type"] == "tool_start"]


def test_offline_risk_question(software, tmp_path):
    w, f = software
    ans, tools = _run(w, tmp_path, "Which projects are at risk of slipping, and why?")
    assert tools == ["project_health"] and f["late"] in ans["answer"] and "## Red" in ans["answer"]
    assert all(c["verified"] for c in ans["citations"]) and ans["ungrounded_numbers"] == []


def test_offline_status_report(software, tmp_path):
    w, f = software
    ans, tools = _run(w, tmp_path, f"Write this week's status report for {f['late']}.")
    assert tools == ["project_status"]
    for h in ("## Overall: Red", "## Done recently", "## Next", "## Risks and blockers", "## Decisions"):
        assert h in ans["answer"]
    assert ans["citations"] and all(c["verified"] for c in ans["citations"])
    # no project named: the report covers the one most at risk
    ans, tools = _run(w, tmp_path, "Write a status report for the project most at risk.")
    assert tools == ["project_health", "project_status"] and "## Overall" in ans["answer"]


def test_offline_document_question(software, tmp_path):
    w, _ = software
    ans, tools = _run(w, tmp_path, "What does the statement of work say about payment terms?")
    assert tools == ["search_documents"] and "30%" in ans["answer"]
    assert all(c["verified"] for c in ans["citations"])


def test_offline_ignores_the_file_list_the_server_adds(software, tmp_path):
    from app.main import question_with_files
    w, _ = software
    q = question_with_files(w, "What does the statement of work say about payment terms?")
    ans, tools = _run(w, tmp_path, q)
    assert tools == ["search_documents"] and "30%" in ans["answer"]


def test_offline_documents_only(ws, tmp_path):
    ws.add_file("notes.md", b"# Weekly\n\nThe vendor is late with the API. Decision: move go-live to March.", "u")
    ans, tools = _run(ws, tmp_path, "When is go-live?")
    assert tools == ["search_documents"] and "March" in ans["answer"]


# ---- API -------------------------------------------------------------------------------------
@pytest.fixture
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import app.main as main
    monkeypatch.setattr(main, "Workspace", lambda cid: Workspace(cid, tmp_path / "api"))
    monkeypatch.setattr(main, "VAR_DIR", tmp_path, raising=False)
    return TestClient(main.app)


def test_api_documents(client):
    alice = {"X-Demo-User": "alice"}
    cid = client.post("/api/chats", headers=alice).json()["chat_id"]
    body = client.post(f"/api/chat/{cid}/files", headers=alice,
                       files=[("files", ("notes.md", b"# Risks\n\nThe vendor is late.", "text/markdown"))]).json()
    assert body["results"][0]["ok"] and body["results"][0]["documents"] == ["notes"]
    f = body["files"][0]
    assert f["tables"] == [] and f["documents"][0]["headings"] == ["Risks"]


def test_api_software_pack_has_documents(client):
    alice = {"X-Demo-User": "alice"}
    cid = client.post("/api/chats", headers=alice).json()["chat_id"]
    body = client.post(f"/api/chat/{cid}/samples/software", headers=alice).json()
    assert all(r["ok"] for r in body["results"]) and len(body["files"]) == 5
    assert sum(len(f["documents"]) for f in body["files"]) == 3


def test_question_lists_documents(software):
    from app.main import question_with_files
    w, _ = software
    text = question_with_files(w, "q")
    assert "-> document" in text and "-> table projects_2025" in text
