from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Fresh data dir, no background threads (tests drive the worker synchronously), zero backoff."""
    monkeypatch.setenv("PD_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("PD_START_WORKERS", "0")
    monkeypatch.setenv("PD_SEED_DEMO", "0")
    monkeypatch.setenv("PD_BACKOFF_BASE_SECONDS", "0")
    from app import config, db
    from app.search import cache

    config.reset_settings()
    db.reset_init_cache()
    cache.reset_cache()
    db.init_db()
    yield tmp_path
    config.reset_settings()
    db.reset_init_cache()
    cache.reset_cache()


@pytest.fixture()
def client(env):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as c:
        yield c


class Api:
    """A signed-in user (bearer token, so several users can act in one test)."""

    def __init__(self, client, token: str):
        self.c = client
        self.h = {"Authorization": f"Bearer {token}"}

    def get(self, url, **kw):
        return self.c.get(url, headers=self.h, **kw)

    def post(self, url, **kw):
        return self.c.post(url, headers=self.h, **kw)

    def delete(self, url, **kw):
        return self.c.delete(url, headers=self.h, **kw)

    def upload(self, client_id: str, name: str, data: bytes, **form):
        return self.c.post(f"/api/clients/{client_id}/documents", headers=self.h, files=[("files", (name, data))], data=form)


def signup(client, email: str, firm: str | None = "Firm", invite: str | None = None) -> tuple[Api, dict]:
    body = {"email": email, "password": "password123", "name": email.split("@")[0]}
    if invite:
        body["invite_token"] = invite
    else:
        body["firm_name"] = firm
    r = client.post("/api/auth/signup", json=body)
    assert r.status_code == 201, r.text
    data = r.json()
    client.cookies.clear()
    return Api(client, data["token"]), data


@pytest.fixture()
def firm_setup(client):
    """Firm A (owner + assigned accountant + unassigned accountant, two clients) and firm B (owner)."""
    owner, a = signup(client, "owner@a.test", "Firm A")
    firm_a = a["firm_id"]
    c1 = owner.post(f"/api/firms/{firm_a}/clients", json={"name": "Client One"}).json()["id"]
    c2 = owner.post(f"/api/firms/{firm_a}/clients", json={"name": "Client Two"}).json()["id"]
    inv = owner.post(f"/api/firms/{firm_a}/invites", json={"email": "acc@a.test", "role": "accountant", "client_id": c1}).json()
    acc, _ = signup(client, "acc@a.test", invite=inv["invite_token"])
    inv2 = owner.post(f"/api/firms/{firm_a}/invites", json={"email": "idle@a.test", "role": "accountant"}).json()
    idle, _ = signup(client, "idle@a.test", invite=inv2["invite_token"])
    owner_b, b = signup(client, "owner@b.test", "Firm B")
    return {"owner": owner, "acc": acc, "idle": idle, "owner_b": owner_b, "firm_a": firm_a, "firm_b": b["firm_id"], "c1": c1, "c2": c2}


def drain():
    from app.worker import drain as _drain

    return _drain()
