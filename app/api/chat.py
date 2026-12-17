"""Search and chat inside one client workspace.

Chat history is stored per (client workspace, user). Each question is answered statelessly from the
workspace's own index: no earlier turn, and nothing from another workspace, is used as context. So
switching client can never carry over the previous client's chat context.
"""
from __future__ import annotations

import json
import sqlite3
import time

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ..db import now
from ..search.answer import answer_question
from ..search.cache import AnswerCache, get_cache
from ..search.retrieve import search
from .deps import ClientAccess, CurrentUser, current_user, get_db, require_client, require_document

router = APIRouter(prefix="/api/clients/{client_id}", tags=["search"])


class ChatBody(BaseModel):
    question: str = Field(min_length=2, max_length=1000)
    document_id: str | None = None
    use_cache: bool = True


def _index_version(conn: sqlite3.Connection, client_id: str) -> int:
    row = conn.execute("SELECT version FROM client_index_state WHERE client_id=?", (client_id,)).fetchone()
    return row["version"] if row else 0


@router.get("/search")
def search_endpoint(
    q: str = Query(min_length=2, max_length=500),
    document_id: str | None = None,
    limit: int = Query(default=10, ge=1, le=50),
    access: ClientAccess = Depends(require_client),
    conn: sqlite3.Connection = Depends(get_db),
):
    if document_id:
        doc = require_document(conn, access, document_id)
        if doc["status"] != "ready":
            raise HTTPException(409, "Document is not Ready yet")
    hits = search(conn, access.firm_id, access.client_id, q, document_id=document_id, limit=limit)
    pending = conn.execute("SELECT count(*) FROM documents WHERE client_id=? AND status IN ('queued','processing')", (access.client_id,)).fetchone()[0]
    return {"query": q, "index_version": _index_version(conn, access.client_id), "pending_documents": pending, "hits": [h.public() for h in hits]}


@router.post("/chat")
def chat(body: ChatBody, access: ClientAccess = Depends(require_client), user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    if body.document_id:
        doc = require_document(conn, access, body.document_id)
        if doc["status"] != "ready":
            raise HTTPException(409, "Document is not Ready yet; only Ready documents are searchable")
    started = time.perf_counter()
    version = _index_version(conn, access.client_id)
    key = AnswerCache.key(access.firm_id, access.client_id, version, body.document_id, body.question)
    cache = get_cache()
    result = cache.get(key) if body.use_cache else None
    if result is not None:
        cache_info = {"status": "hit", "key": key[:16], "index_version": version}
    else:
        result = answer_question(conn, access.firm_id, access.client_id, body.question, body.document_id)
        # Re-check the version: if a document became Ready while we were answering, don't cache a mixed state.
        if body.use_cache and _index_version(conn, access.client_id) == version:
            cache.put(key, result)
            cache_info = {"status": "miss", "key": key[:16], "index_version": version}
        else:
            cache_info = {"status": "bypass", "key": key[:16], "index_version": version, "reason": "cache disabled" if not body.use_cache else "index changed during query"}
    result = result | {
        "question": body.question,
        "scope": {"firm_id": access.firm_id, "client_id": access.client_id, "client_name": access.client["name"], "document_id": body.document_id},
        "cache": cache_info,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
    }
    ts = now()
    conn.execute(
        "INSERT INTO chat_messages (firm_id, client_id, user_id, role, content, created_at) VALUES (?,?,?,?,?,?)",
        (access.firm_id, access.client_id, user.id, "user", json.dumps({"text": body.question, "document_id": body.document_id}), ts),
    )
    conn.execute(
        "INSERT INTO chat_messages (firm_id, client_id, user_id, role, content, created_at) VALUES (?,?,?,?,?,?)",
        (access.firm_id, access.client_id, user.id, "assistant", json.dumps(result), ts),
    )
    return result


@router.get("/chat")
def chat_history(access: ClientAccess = Depends(require_client), user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    rows = conn.execute(
        "SELECT role, content, created_at FROM chat_messages WHERE client_id=? AND firm_id=? AND user_id=? ORDER BY id DESC LIMIT 60",
        (access.client_id, access.firm_id, user.id),
    ).fetchall()
    return {"client_id": access.client_id, "messages": [{"role": r["role"], "content": json.loads(r["content"]), "at": r["created_at"]} for r in reversed(rows)]}


@router.delete("/chat")
def clear_chat(access: ClientAccess = Depends(require_client), user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    conn.execute("DELETE FROM chat_messages WHERE client_id=? AND user_id=?", (access.client_id, user.id))
    return {"ok": True}
