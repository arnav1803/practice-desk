"""Sign-up, sign-in, sessions and invites.

Self-serve sign-up always creates a *new* firm owned by the new user (a solo accountant gets a one-person
practice). The only way to join an existing firm is an invite created by that firm's owner/admin, and
the invite is bound to an email address. Sign-up can therefore never grant access to someone else's firm.
"""
from __future__ import annotations

import re
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field

from ..config import get_settings
from ..db import new_id, now, transaction
from ..security import hash_password, new_token, token_hash, verify_password
from .deps import SESSION_COOKIE, CurrentUser, current_user, firm_role, get_db

router = APIRouter(prefix="/api", tags=["auth"])

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class SignupBody(BaseModel):
    email: str
    password: str = Field(min_length=8)
    name: str = Field(min_length=1, max_length=120)
    firm_name: str | None = Field(default=None, max_length=120)
    invite_token: str | None = None


class LoginBody(BaseModel):
    email: str
    password: str


class ActiveFirmBody(BaseModel):
    firm_id: str


def create_session(conn: sqlite3.Connection, user_id: str, response: Response | None) -> str:
    token = new_token()
    settings = get_settings()
    first = conn.execute("SELECT firm_id FROM memberships WHERE user_id=? ORDER BY created_at LIMIT 1", (user_id,)).fetchone()
    conn.execute(
        "INSERT INTO sessions (token_hash, user_id, active_firm_id, created_at, expires_at) VALUES (?,?,?,?,?)",
        (token_hash(token), user_id, first["firm_id"] if first else None, now(), now() + settings.session_days * 86400),
    )
    if response is not None:
        response.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="lax", secure=settings.cookie_secure, max_age=settings.session_days * 86400)
    return token


def _accept_invite(conn: sqlite3.Connection, token: str, user_id: str, email: str) -> str:
    inv = conn.execute("SELECT * FROM invites WHERE token_hash=?", (token_hash(token),)).fetchone()
    if inv is None or inv["accepted_at"] is not None:
        raise HTTPException(400, "Invite is invalid or already used")
    if inv["email"].lower() != email.lower():
        raise HTTPException(403, "This invite was issued to a different email address")
    if firm_role(conn, user_id, inv["firm_id"]) is None:
        conn.execute("INSERT INTO memberships (firm_id, user_id, role, created_at) VALUES (?,?,?,?)", (inv["firm_id"], user_id, inv["role"], now()))
    if inv["client_id"]:
        conn.execute("INSERT OR IGNORE INTO assignments (client_id, user_id, created_at) VALUES (?,?,?)", (inv["client_id"], user_id, now()))
    conn.execute("UPDATE invites SET accepted_at=? WHERE token_hash=?", (now(), inv["token_hash"]))
    return inv["firm_id"]


@router.post("/auth/signup", status_code=201)
def signup(body: SignupBody, response: Response, conn: sqlite3.Connection = Depends(get_db)):
    email = body.email.strip().lower()
    if not EMAIL_RE.match(email):
        raise HTTPException(422, "Invalid email address")
    if not body.invite_token and not (body.firm_name and body.firm_name.strip()):
        raise HTTPException(422, "firm_name is required when signing up without an invite")
    with transaction(conn):
        if conn.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
            raise HTTPException(409, "An account with this email already exists")
        user_id = new_id("usr")
        conn.execute("INSERT INTO users (id, email, name, password_hash, created_at) VALUES (?,?,?,?,?)", (user_id, email, body.name.strip(), hash_password(body.password), now()))
        if body.invite_token:
            firm_id = _accept_invite(conn, body.invite_token, user_id, email)
        else:
            firm_id = new_id("frm")
            conn.execute("INSERT INTO firms (id, name, created_at) VALUES (?,?,?)", (firm_id, body.firm_name.strip(), now()))
            conn.execute("INSERT INTO memberships (firm_id, user_id, role, created_at) VALUES (?,?, 'owner', ?)", (firm_id, user_id, now()))
        token = create_session(conn, user_id, response)
    return {"user_id": user_id, "firm_id": firm_id, "token": token}


@router.post("/auth/login")
def login(body: LoginBody, response: Response, conn: sqlite3.Connection = Depends(get_db)):
    row = conn.execute("SELECT * FROM users WHERE email=?", (body.email.strip().lower(),)).fetchone()
    if row is None or not verify_password(body.password, row["password_hash"]):
        raise HTTPException(401, "Invalid email or password")
    with transaction(conn):
        token = create_session(conn, row["id"], response)
    return {"user_id": row["id"], "token": token}


@router.post("/auth/logout")
def logout(response: Response, user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    conn.execute("DELETE FROM sessions WHERE token_hash=?", (user.session_hash,))
    response.delete_cookie(SESSION_COOKIE)
    return {"ok": True}


@router.get("/me")
def me(user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    firms = conn.execute(
        "SELECT f.id, f.name, m.role FROM memberships m JOIN firms f ON f.id = m.firm_id WHERE m.user_id=? ORDER BY f.name", (user.id,)
    ).fetchall()
    firm_ids = [f["id"] for f in firms]
    active = user.active_firm_id if user.active_firm_id in firm_ids else (firm_ids[0] if firm_ids else None)
    return {"id": user.id, "email": user.email, "name": user.name, "firms": [dict(f) for f in firms], "active_firm_id": active}


@router.post("/me/active-firm")
def set_active_firm(body: ActiveFirmBody, user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    if firm_role(conn, user.id, body.firm_id) is None:
        raise HTTPException(403, "Access denied")
    conn.execute("UPDATE sessions SET active_firm_id=? WHERE token_hash=?", (body.firm_id, user.session_hash))
    return {"active_firm_id": body.firm_id}


@router.get("/invites/{token}")
def invite_info(token: str, conn: sqlite3.Connection = Depends(get_db)):
    inv = conn.execute(
        "SELECT i.email, i.role, i.accepted_at, f.name AS firm_name FROM invites i JOIN firms f ON f.id = i.firm_id WHERE i.token_hash=?", (token_hash(token),)
    ).fetchone()
    if inv is None:
        raise HTTPException(404, "Invite not found")
    return {"email": inv["email"], "role": inv["role"], "firm_name": inv["firm_name"], "accepted": inv["accepted_at"] is not None}


@router.post("/invites/{token}/accept")
def accept_invite(token: str, user: CurrentUser = Depends(current_user), conn: sqlite3.Connection = Depends(get_db)):
    with transaction(conn):
        firm_id = _accept_invite(conn, token, user.id, user.email)
    return {"firm_id": firm_id}
