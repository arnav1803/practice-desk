"""SQLite persistence.

SQLite (WAL mode) is the prototype's system of record: users, tenancy, documents, jobs, extracted pages,
search units (FTS5) and chat history all live in one file under PD_DATA_DIR. Every connection is
short-lived and per-thread, so API requests and worker threads never share a cursor.
The production mapping (Postgres + object storage + a search cluster) is described in HLD/.
"""
from __future__ import annotations

import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Iterator

from .config import get_settings

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    active_firm_id TEXT,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS firms (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at REAL NOT NULL
);

-- role: owner | admin | accountant | client
CREATE TABLE IF NOT EXISTS memberships (
    firm_id TEXT NOT NULL REFERENCES firms(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('owner','admin','accountant','client')),
    created_at REAL NOT NULL,
    PRIMARY KEY (firm_id, user_id)
);

CREATE TABLE IF NOT EXISTS clients (
    id TEXT PRIMARY KEY,
    firm_id TEXT NOT NULL REFERENCES firms(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE (firm_id, name)
);

CREATE TABLE IF NOT EXISTS assignments (
    client_id TEXT NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at REAL NOT NULL,
    PRIMARY KEY (client_id, user_id)
);

CREATE TABLE IF NOT EXISTS invites (
    token_hash TEXT PRIMARY KEY,
    firm_id TEXT NOT NULL REFERENCES firms(id) ON DELETE CASCADE,
    email TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin','accountant','client')),
    client_id TEXT REFERENCES clients(id) ON DELETE CASCADE,
    created_by TEXT NOT NULL REFERENCES users(id),
    created_at REAL NOT NULL,
    accepted_at REAL
);

-- status: queued | processing | ready | failed ; stage: extraction | indexing
CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY,
    firm_id TEXT NOT NULL REFERENCES firms(id) ON DELETE CASCADE,
    client_id TEXT NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    filename TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    mime TEXT NOT NULL,
    page_count INTEGER,
    doc_type TEXT,
    title TEXT,
    status TEXT NOT NULL,
    stage TEXT,
    failed_stage TEXT,
    error TEXT,
    uploaded_by TEXT REFERENCES users(id),
    batch_id TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    ready_at REAL,
    UNIQUE (client_id, sha256)
);
CREATE INDEX IF NOT EXISTS ix_documents_client ON documents(client_id, status);

-- One job per document; it walks extract -> index. status: queued | running | succeeded | failed
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL UNIQUE REFERENCES documents(id) ON DELETE CASCADE,
    firm_id TEXT NOT NULL,
    client_id TEXT NOT NULL,
    stage TEXT NOT NULL CHECK (stage IN ('extract','index')),
    status TEXT NOT NULL CHECK (status IN ('queued','running','succeeded','failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL,
    run_after REAL NOT NULL,
    lease_until REAL,
    worker_id TEXT,
    last_error TEXT,
    fault TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_jobs_claim ON jobs(status, run_after);

CREATE TABLE IF NOT EXISTS job_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    document_id TEXT NOT NULL,
    at REAL NOT NULL,
    event TEXT NOT NULL,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS ix_job_events_doc ON job_events(document_id, id);

CREATE TABLE IF NOT EXISTS pages (
    document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    page_no INTEGER NOT NULL,
    width REAL NOT NULL,
    height REAL NOT NULL,
    unit TEXT NOT NULL,
    method TEXT NOT NULL,
    rotation INTEGER NOT NULL DEFAULT 0,
    text TEXT NOT NULL,
    layout_json TEXT NOT NULL,
    PRIMARY KEY (document_id, page_no)
);

CREATE TABLE IF NOT EXISTS extractions (
    document_id TEXT PRIMARY KEY REFERENCES documents(id) ON DELETE CASCADE,
    version TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at REAL NOT NULL
);

-- Search units: one sentence, table row, key-value line or annotation each.
CREATE TABLE IF NOT EXISTS units (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    client_id TEXT NOT NULL,
    firm_id TEXT NOT NULL,
    page_no INTEGER NOT NULL,
    ord INTEGER NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    heading TEXT NOT NULL,
    context TEXT NOT NULL,
    block_id TEXT NOT NULL,
    bbox TEXT NOT NULL,
    flags TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_units_doc ON units(document_id, ord);
CREATE INDEX IF NOT EXISTS ix_units_client ON units(client_id);

-- scope holds 'c<client hex>' so FTS itself is partitioned per client workspace.
CREATE VIRTUAL TABLE IF NOT EXISTS units_fts USING fts5(
    text, heading, scope, tokenize = 'porter unicode61'
);

CREATE TABLE IF NOT EXISTS facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    client_id TEXT NOT NULL,
    firm_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    role TEXT,
    name TEXT,
    value TEXT,
    page_no INTEGER,
    bbox TEXT,
    anchor TEXT,
    extra TEXT
);
CREATE INDEX IF NOT EXISTS ix_facts_client ON facts(client_id, kind);

CREATE TABLE IF NOT EXISTS client_index_state (
    client_id TEXT PRIMARY KEY,
    version INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    firm_id TEXT NOT NULL,
    client_id TEXT NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('user','assistant')),
    content TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_chat_client_user ON chat_messages(client_id, user_id, id);
"""

_init_lock = threading.Lock()
_initialised_for: set[str] = set()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:20]}"


def now() -> float:
    return time.time()


def _connect() -> sqlite3.Connection:
    settings = get_settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(settings.db_path, timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db() -> None:
    settings = get_settings()
    key = str(settings.db_path)
    with _init_lock:
        if key in _initialised_for:
            return
        conn = _connect()
        try:
            conn.executescript(SCHEMA)
        finally:
            conn.close()
        _initialised_for.add(key)


def reset_init_cache() -> None:
    _initialised_for.clear()


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    init_db()
    conn = _connect()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection, immediate: bool = True) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def row_to_dict(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None
