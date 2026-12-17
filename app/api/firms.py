"""Firm administration: client workspaces, members, invites, assignments."""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..db import new_id, now, transaction
from ..security import new_token, token_hash
from .deps import MANAGER_ROLES, CurrentUser, current_user, get_db, require_firm

router = APIRouter(prefix="/api/firms", tags=["firms"])


class ClientBody(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class InviteBody(BaseModel):
    email: str
    role: str = Field(pattern="^(admin|accountant|client)$")
    client_id: str | None = None


class AssignBody(BaseModel):
    user_id: str


@router.get("/{firm_id}/clients")
def list_clients(firm_id: str, user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    role = require_firm(conn, user, firm_id)
    if role in MANAGER_ROLES:
        rows = conn.execute("SELECT * FROM clients WHERE firm_id=? ORDER BY name", (firm_id,)).fetchall()
    else:
        rows = conn.execute(
            "SELECT c.* FROM clients c JOIN assignments a ON a.client_id = c.id WHERE c.firm_id=? AND a.user_id=? ORDER BY c.name", (firm_id, user.id)
        ).fetchall()
    out = []
    for r in rows:
        counts = conn.execute("SELECT status, count(*) AS n FROM documents WHERE client_id=? GROUP BY status", (r["id"],)).fetchall()
        out.append(dict(r) | {"documents": {c["status"]: c["n"] for c in counts}})
    return {"role": role, "clients": out}


@router.post("/{firm_id}/clients", status_code=201)
def create_client(firm_id: str, body: ClientBody, user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    require_firm(conn, user, firm_id, manage=True)
    client_id = new_id("cli")
    try:
        with transaction(conn):
            conn.execute("INSERT INTO clients (id, firm_id, name, created_at) VALUES (?,?,?,?)", (client_id, firm_id, body.name.strip(), now()))
            conn.execute("INSERT INTO client_index_state (client_id, version, updated_at) VALUES (?, 0, ?)", (client_id, now()))
    except sqlite3.IntegrityError:
        raise HTTPException(409, "A client with this name already exists in the firm")
    return {"id": client_id, "firm_id": firm_id, "name": body.name.strip()}


@router.get("/{firm_id}/members")
def list_members(firm_id: str, user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    require_firm(conn, user, firm_id, manage=True)
    members = conn.execute(
        "SELECT u.id, u.email, u.name, m.role FROM memberships m JOIN users u ON u.id = m.user_id WHERE m.firm_id=? ORDER BY m.role, u.name", (firm_id,)
    ).fetchall()
    assignments = conn.execute(
        "SELECT a.client_id, a.user_id FROM assignments a JOIN clients c ON c.id = a.client_id WHERE c.firm_id=?", (firm_id,)
    ).fetchall()
    invites = conn.execute("SELECT email, role, client_id, created_at, accepted_at FROM invites WHERE firm_id=? ORDER BY created_at DESC", (firm_id,)).fetchall()
    by_user: dict[str, list[str]] = {}
    for a in assignments:
        by_user.setdefault(a["user_id"], []).append(a["client_id"])
    return {
        "members": [dict(m) | {"assigned_clients": by_user.get(m["id"], [])} for m in members],
        "invites": [dict(i) for i in invites],
    }


@router.post("/{firm_id}/invites", status_code=201)
def create_invite(firm_id: str, body: InviteBody, user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    require_firm(conn, user, firm_id, manage=True)
    if body.client_id and not conn.execute("SELECT 1 FROM clients WHERE id=? AND firm_id=?", (body.client_id, firm_id)).fetchone():
        raise HTTPException(404, "Client not found in this firm")
    if body.role == "client" and not body.client_id:
        raise HTTPException(422, "A client user invite must name the client workspace")
    token = new_token()
    conn.execute(
        "INSERT INTO invites (token_hash, firm_id, email, role, client_id, created_by, created_at) VALUES (?,?,?,?,?,?,?)",
        (token_hash(token), firm_id, body.email.strip().lower(), body.role, body.client_id, user.id, now()),
    )
    # In production this link is emailed; the prototype returns it so the admin can share it.
    return {"invite_token": token, "invite_url": f"/#/invite/{token}", "email": body.email.strip().lower(), "role": body.role}


@router.post("/{firm_id}/clients/{client_id}/assignments", status_code=201)
def assign(firm_id: str, client_id: str, body: AssignBody, user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    require_firm(conn, user, firm_id, manage=True)
    if not conn.execute("SELECT 1 FROM clients WHERE id=? AND firm_id=?", (client_id, firm_id)).fetchone():
        raise HTTPException(404, "Client not found in this firm")
    target_role = conn.execute("SELECT role FROM memberships WHERE firm_id=? AND user_id=?", (firm_id, body.user_id)).fetchone()
    if target_role is None:
        raise HTTPException(404, "User is not a member of this firm")
    if target_role["role"] == "client":
        other = conn.execute("SELECT 1 FROM assignments a JOIN clients c ON c.id=a.client_id WHERE a.user_id=? AND c.firm_id=? AND a.client_id<>?", (body.user_id, firm_id, client_id)).fetchone()
        if other:
            raise HTTPException(422, "A client user can only belong to their own client workspace")
    conn.execute("INSERT OR IGNORE INTO assignments (client_id, user_id, created_at) VALUES (?,?,?)", (client_id, body.user_id, now()))
    return {"ok": True}


@router.delete("/{firm_id}/clients/{client_id}/assignments/{user_id}")
def unassign(firm_id: str, client_id: str, user_id: str, user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    require_firm(conn, user, firm_id, manage=True)
    conn.execute(
        "DELETE FROM assignments WHERE client_id=? AND user_id=? AND client_id IN (SELECT id FROM clients WHERE firm_id=?)", (client_id, user_id, firm_id)
    )
    return {"ok": True}
