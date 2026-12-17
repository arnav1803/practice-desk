"""Authentication and the two tenancy boundaries (firm, client workspace).

Every client-scoped route resolves the client through `require_client`, which checks, on the server:
  1. the session user is a member of the client's firm (firm boundary), and
  2. the user is an owner/admin of that firm, or is explicitly assigned to the client (client boundary).
Unknown ids and forbidden ids produce the same 403, so ids from another tenant cannot be probed.
Document-scoped routes additionally require document.client_id == client.id, so a document id from
another workspace is rejected even if the caller can access *some* workspace.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from fastapi import Depends, HTTPException, Request

from ..db import connect, now
from ..security import token_hash

SESSION_COOKIE = "pd_session"
MANAGER_ROLES = ("owner", "admin")


@dataclass
class CurrentUser:
    id: str
    email: str
    name: str
    session_hash: str
    active_firm_id: str | None


def get_db():
    with connect() as conn:
        yield conn


def _token_from_request(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.cookies.get(SESSION_COOKIE)


def current_user(request: Request, conn: sqlite3.Connection = Depends(get_db)) -> CurrentUser:
    token = _token_from_request(request)
    if not token:
        raise HTTPException(401, "Not signed in")
    th = token_hash(token)
    row = conn.execute(
        "SELECT s.token_hash, s.active_firm_id, s.expires_at, u.id, u.email, u.name FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token_hash=?",
        (th,),
    ).fetchone()
    if row is None or row["expires_at"] < now():
        raise HTTPException(401, "Session expired")
    return CurrentUser(id=row["id"], email=row["email"], name=row["name"], session_hash=th, active_firm_id=row["active_firm_id"])


def firm_role(conn: sqlite3.Connection, user_id: str, firm_id: str) -> str | None:
    row = conn.execute("SELECT role FROM memberships WHERE firm_id=? AND user_id=?", (firm_id, user_id)).fetchone()
    return row["role"] if row else None


def require_firm(conn: sqlite3.Connection, user: CurrentUser, firm_id: str, manage: bool = False) -> str:
    role = firm_role(conn, user.id, firm_id)
    if role is None:
        raise HTTPException(403, "Access denied")
    if manage and role not in MANAGER_ROLES:
        raise HTTPException(403, "Only firm owners and admins can do this")
    return role


@dataclass
class ClientAccess:
    client: dict
    role: str  # firm role of the caller

    @property
    def firm_id(self) -> str:
        return self.client["firm_id"]

    @property
    def client_id(self) -> str:
        return self.client["id"]


def client_access(conn: sqlite3.Connection, user: CurrentUser, client_id: str) -> ClientAccess:
    row = conn.execute("SELECT * FROM clients WHERE id=?", (client_id,)).fetchone()
    if row is None:
        raise HTTPException(403, "Access denied")
    role = firm_role(conn, user.id, row["firm_id"])
    if role is None:
        raise HTTPException(403, "Access denied")
    if role not in MANAGER_ROLES:
        assigned = conn.execute("SELECT 1 FROM assignments WHERE client_id=? AND user_id=?", (client_id, user.id)).fetchone()
        if not assigned:
            raise HTTPException(403, "Access denied")
    return ClientAccess(client=dict(row), role=role)


def require_client(client_id: str, user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)) -> ClientAccess:
    return client_access(conn, user, client_id)


def require_document(conn: sqlite3.Connection, access: ClientAccess, document_id: str) -> dict:
    row = conn.execute("SELECT * FROM documents WHERE id=? AND client_id=? AND firm_id=?", (document_id, access.client_id, access.firm_id)).fetchone()
    if row is None:
        raise HTTPException(404, "Document not found in this client workspace")
    return dict(row)
