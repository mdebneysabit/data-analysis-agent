"""FastAPI backend: the chat API (server-sent events) and the chat page.

    cd backend && ../.venv/bin/uvicorn app.main:app --port 8000

MVP stand-ins, to be replaced in Phase 2 (docs/DESIGN.md):
- Demo users picked in the page (X-Demo-User header) instead of SSO/OIDC.
- Chats kept in memory instead of PostgreSQL + Redis, so they are lost on restart.
"""
from __future__ import annotations

import csv
import io
import json
import os
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Header, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from ingest.parse import IngestError
from samples.packs import PACKS, pack_files, pack_questions
from tools.executor import ToolExecutor, UserContext
from workspace.store import MAX_FILE_BYTES, Workspace

from .config import AGENT_IDS_FILE, VAR_DIR, settings
from .db import reader_connect

STATIC = Path(__file__).parent / "static"

# Demo identities. allowed_regions drives row-level security in the database.
DEMO_USERS = {
    # The ids stay short and stable (tests, saved browser settings); only the designation shown in the page changes.
    "alice": {"name": "Chief Sales Officer", "allowed_regions": "*"},
    "bob": {"name": "Business Analyst", "allowed_regions": "2"},
    "chen": {"name": "Regional Manager", "allowed_regions": "3,4"},
    # Works from the project files and documents uploaded in a chat; no access to the sales warehouse.
    "dina": {"name": "Project Manager", "allowed_regions": ""},
}

app = FastAPI(title="Data Analysis Agent (MVP)")


@dataclass
class Chat:
    chat_id: str
    user_id: str
    executor: ToolExecutor
    workspace: Workspace
    session_id: str | None = None
    busy: threading.Lock = field(default_factory=threading.Lock)
    request_ids: set[str] = field(default_factory=set)


_chats: dict[str, Chat] = {}
# Chats live in memory. On a public demo server, cap them: the oldest chat (and its uploaded files) goes first.
MAX_CHATS = int(os.environ.get("MAX_CHATS") or 0)  # 0 = no limit
_chats_lock = threading.Lock()
_runtime = None


def runtime():
    """Created on first use so the page and health check work before the agent is set up."""
    global _runtime
    if _runtime is None:
        if settings.agent_mode == "offline":
            from agent.offline import OfflineRuntime
            _runtime = OfflineRuntime()
        else:
            from agent.runtime import AgentRuntime
            _runtime = AgentRuntime()
    return _runtime


def current_user(x_demo_user: str | None) -> str:
    user = (x_demo_user or "").strip().lower()
    if user not in DEMO_USERS:
        raise HTTPException(401, "Unknown user. Pick a demo user.")
    return user


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    chat_id: str | None = None
    request_id: str | None = Field(default=None, max_length=64)


class Feedback(BaseModel):
    chat_id: str
    rating: int = Field(ge=-1, le=1)
    comment: str = Field(default="", max_length=2000)
    question: str = Field(default="", max_length=2000)


@app.get("/")
def index():
    # no-cache: browsers re-check the page on each visit, so an updated UI shows up without a hard refresh
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/share.png")
def share_image():
    """The picture LinkedIn and chat apps show when someone shares the link."""
    return FileResponse(STATIC / "share.png", media_type="image/png")


@app.get("/api/health")
def health():
    db_ok, error = True, None
    try:
        with reader_connect() as conn:
            conn.execute("SELECT 1 FROM sales.regions LIMIT 1")
    except Exception as e:  # report, don't crash
        db_ok, error = False, str(e).splitlines()[0]
    return {"database": db_ok, "database_error": error, "agent_mode": settings.agent_mode,
            "agent_configured": AGENT_IDS_FILE.exists() or settings.agent_mode == "offline",
            "model": settings.model, "limits": {
                "max_tool_calls": settings.max_tool_calls, "max_sql_failures": settings.max_sql_failures,
                "question_timeout_s": settings.question_timeout_s, "session_budget_usd": settings.session_budget_cents / 100}}


@app.get("/api/users")
def users():
    return [{"id": k, **v} for k, v in DEMO_USERS.items()]


def _sse(obj: dict[str, Any]) -> str:
    return f"data: {json.dumps(obj, default=str)}\n\n"


def _new_chat(user: str) -> Chat:
    cid = uuid.uuid4().hex[:12]
    ctx = UserContext(user_id=user, allowed_regions=DEMO_USERS[user]["allowed_regions"])
    ws = Workspace(cid)
    chat = Chat(cid, user, ToolExecutor(ctx, chat_id=cid, workspace=ws), ws)
    while MAX_CHATS and len(_chats) >= MAX_CHATS:
        oldest = _chats.pop(next(iter(_chats)))
        oldest.workspace.delete()
    _chats[cid] = chat
    return chat


def _own_chat(chat_id: str, user: str) -> Chat:
    chat = _chats.get(chat_id)
    if chat is None or chat.user_id != user:
        raise HTTPException(404, "No such chat.")
    return chat


@app.post("/api/chats")
def create_chat(x_demo_user: str | None = Header(default=None)):
    user = current_user(x_demo_user)
    with _chats_lock:
        chat = _new_chat(user)
    return {"chat_id": chat.chat_id}


def _files_view(ws: Workspace) -> list[dict[str, Any]]:
    meta = ws.meta()
    out = []
    for f in meta["files"]:
        tables = []
        for t in f["tables"]:
            info = meta["tables"][t]
            p = info["profile"]
            tables.append({"table": t, "sheet": info["sheet"], "rows": info["rows"], "columns": info["columns"],
                           "quality_score": p["quality_score"], "duplicate_rows": p["duplicate_rows"],
                           "suggestions": p["suggestions"], "column_profiles": p["columns"],
                           "restricted_columns": info["restricted_columns"], "allowed_columns": info["allowed_columns"]})
        documents = []
        for d in f.get("documents", []):
            info = meta.get("documents", {}).get(d)
            if info:
                documents.append({"document": d, "passages": info["passages"], "chars": info["chars"],
                                  "pages": info.get("pages"), "headings": info.get("headings", [])[:12]})
        out.append({"file_id": f["file_id"], "filename": f["filename"], "kind": f["kind"], "size": f["size"],
                    "uploaded_at": f["uploaded_at"], "tables": tables, "documents": documents})
    return out


@app.post("/api/chat/{chat_id}/files")
async def upload_files(chat_id: str, files: list[UploadFile] = File(...), x_demo_user: str | None = Header(default=None)):
    user = current_user(x_demo_user)
    chat = _own_chat(chat_id, user)
    if len(files) > 20:
        raise HTTPException(400, "Upload at most 20 files at a time.")
    results = []
    for uf in files:
        data = await uf.read(MAX_FILE_BYTES + 1)
        try:
            rec = await run_in_threadpool(chat.workspace.add_file, uf.filename or "upload", data, user)
            results.append({"filename": rec["filename"], "ok": True, "tables": rec["tables"],
                            "documents": rec.get("documents", [])})
        except IngestError as e:
            results.append({"filename": uf.filename, "ok": False, "error": str(e)})
        _audit_upload(chat, user, uf.filename, results[-1])
    return {"results": results, "files": _files_view(chat.workspace)}


@app.get("/api/samples")
def samples():
    return [{"id": k, "title": p["title"], "blurb": p["blurb"], "questions": pack_questions(k)} for k, p in PACKS.items()]


@app.post("/api/chat/{chat_id}/samples/{pack_id}")
def load_sample(chat_id: str, pack_id: str, x_demo_user: str | None = Header(default=None)):
    """Load an industry sample pack into this chat, as if the user had uploaded its files."""
    user = current_user(x_demo_user)
    chat = _own_chat(chat_id, user)
    if pack_id not in PACKS:
        raise HTTPException(404, "No such sample pack.")
    results = []
    for path in pack_files(pack_id):
        try:
            rec = chat.workspace.add_file(path.name, path.read_bytes(), user)
            results.append({"filename": rec["filename"], "ok": True, "tables": rec["tables"],
                            "documents": rec.get("documents", [])})
        except IngestError as e:
            results.append({"filename": path.name, "ok": False, "error": str(e)})
        _audit_upload(chat, user, f"sample:{pack_id}/{path.name}", results[-1])
    return {"results": results, "files": _files_view(chat.workspace)}


@app.get("/api/chat/{chat_id}/files")
def list_files(chat_id: str, x_demo_user: str | None = Header(default=None)):
    chat = _own_chat(chat_id, current_user(x_demo_user))
    return {"files": _files_view(chat.workspace)}


@app.delete("/api/chat/{chat_id}/files/{file_id}")
def delete_file(chat_id: str, file_id: str, x_demo_user: str | None = Header(default=None)):
    user = current_user(x_demo_user)
    chat = _own_chat(chat_id, user)
    if not chat.workspace.remove_file(file_id):
        raise HTTPException(404, "No such file.")
    _audit_upload(chat, user, file_id, {"deleted": True})
    return {"files": _files_view(chat.workspace)}


class AllowColumn(BaseModel):
    column: str = Field(min_length=1, max_length=200)


@app.post("/api/chat/{chat_id}/tables/{table}/allow-column")
def allow_column(chat_id: str, table: str, body: AllowColumn, x_demo_user: str | None = Header(default=None)):
    user = current_user(x_demo_user)
    chat = _own_chat(chat_id, user)
    if not chat.workspace.allow_column(table, body.column, user):
        raise HTTPException(404, "No such restricted column.")
    _audit_upload(chat, user, f"{table}.{body.column}", {"allowed_pii_column": True})
    return {"files": _files_view(chat.workspace)}


def _audit_upload(chat: Chat, user: str, name: str | None, outcome: dict[str, Any]) -> None:
    VAR_DIR.mkdir(parents=True, exist_ok=True)
    with open(VAR_DIR / "audit.jsonl", "a") as f:
        f.write(json.dumps({"user": user, "chat": chat.chat_id, "tool": "files", "name": name, **outcome},
                           default=str) + "\n")


def question_with_files(workspace: Workspace, question: str) -> str:
    """Tell the agent which files exist, so it does not need a tool call to find out."""
    tables, docs = workspace.tables(), workspace.documents()
    if not tables and not docs:
        return question
    lines = [f"- {t['filename']}{' / ' + t['sheet'] if t['sheet'] else ''} -> table {name} "
             f"({t['rows']:,} rows, {t['columns']} columns)" for name, t in tables.items()]
    lines += [f"- {d['filename']} -> document {name} ({d['passages']} passages"
              + (f", {d['pages']} pages" if d.get("pages") else "") + ")" for name, d in docs.items()]
    return question + "\n\n[Files uploaded in this chat]\n" + "\n".join(lines)


@app.post("/api/chat")
def ask(req: AskRequest, x_demo_user: str | None = Header(default=None)):
    user = current_user(x_demo_user)
    with _chats_lock:
        chat = _chats.get(req.chat_id or "")
        if chat is None:
            chat = _new_chat(user)
        elif chat.user_id != user:
            raise HTTPException(403, "This chat belongs to another user.")
    if req.request_id and req.request_id in chat.request_ids:
        raise HTTPException(409, "This request was already received.")
    if not chat.busy.acquire(blocking=False):
        raise HTTPException(409, "A question is already running in this chat.")
    if req.request_id:
        chat.request_ids.add(req.request_id)

    def stream():
        try:
            yield _sse({"type": "chat", "chat_id": chat.chat_id})
            try:
                rt = runtime()
                if chat.session_id is None:
                    chat.session_id = rt.create_session(user, req.question)
                    yield _sse({"type": "session", "session_id": chat.session_id})
            except Exception as e:
                yield _sse({"type": "error", "text": f"Agent unavailable: {e}"})
                yield _sse({"type": "done"})
                return
            for event in rt.ask(chat.session_id, chat.executor, question_with_files(chat.workspace, req.question)):
                yield _sse(event)
        finally:
            chat.busy.release()

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/chat/{chat_id}/stop")
def stop(chat_id: str, x_demo_user: str | None = Header(default=None)):
    user = current_user(x_demo_user)
    chat = _chats.get(chat_id)
    if chat is None or chat.user_id != user:
        raise HTTPException(404, "No such chat.")
    if chat.session_id and runtime().client is not None:
        runtime().client.beta.sessions.events.send(session_id=chat.session_id, events=[{"type": "user.interrupt"}])
    return {"stopping": True}


@app.get("/api/chat/{chat_id}/results/{result_id}.csv")
def result_csv(chat_id: str, result_id: str, user: str | None = None, x_demo_user: str | None = Header(default=None)):
    uid = current_user(x_demo_user or user)
    chat = _chats.get(chat_id)
    if chat is None or chat.user_id != uid or result_id not in chat.executor.results:
        raise HTTPException(404, "No such result.")
    res = chat.executor.results[result_id]
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([_csv_safe(c) for c in res.columns])
    writer.writerows([[_csv_safe(v) for v in row] for row in res.rows])
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{result_id}.csv"'})


def _csv_safe(v: Any) -> Any:
    """Stop spreadsheet formula injection: text starting with = + - @ (or tab/CR) is prefixed with '."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


@app.post("/api/feedback")
def feedback(fb: Feedback, x_demo_user: str | None = Header(default=None)):
    user = current_user(x_demo_user)
    VAR_DIR.mkdir(parents=True, exist_ok=True)
    with open(VAR_DIR / "feedback.jsonl", "a") as f:
        f.write(json.dumps({"user": user, **fb.model_dump()}) + "\n")
    return {"ok": True}
