"""Firm and client boundaries are enforced server-side on every route."""
from conftest import drain, signup
from helpers import invoice_pdf


def _ready_doc(api, client_id):
    r = api.upload(client_id, "inv.pdf", invoice_pdf())
    assert r.status_code == 202, r.text
    drain()
    return r.json()["results"][0]["document_id"]


def test_unassigned_accountant_denied(firm_setup):
    s = firm_setup
    doc = _ready_doc(s["owner"], s["c1"])
    for path in ["/documents", f"/documents/{doc}", f"/documents/{doc}/extraction", f"/documents/{doc}/original", "/search?q=paper", "/export.json"]:
        assert s["idle"].get(f"/api/clients/{s['c1']}{path}").status_code == 403, path
    assert s["idle"].post(f"/api/clients/{s['c1']}/chat", json={"question": "who is the vendor?"}).status_code == 403
    assert s["idle"].upload(s["c1"], "x.pdf", invoice_pdf(number="Z1")).status_code == 403


def test_assigned_accountant_only_sees_assigned_client(firm_setup):
    s = firm_setup
    assert s["acc"].get(f"/api/clients/{s['c1']}/documents").status_code == 200
    assert s["acc"].get(f"/api/clients/{s['c2']}/documents").status_code == 403
    listed = s["acc"].get(f"/api/firms/{s['firm_a']}/clients").json()["clients"]
    assert [c["id"] for c in listed] == [s["c1"]]


def test_other_firm_denied_everywhere(firm_setup):
    s = firm_setup
    doc = _ready_doc(s["owner"], s["c1"])
    b = s["owner_b"]
    assert b.get(f"/api/clients/{s['c1']}/documents").status_code == 403
    assert b.get(f"/api/clients/{s['c1']}/documents/{doc}/export.json").status_code == 403
    assert b.get(f"/api/clients/{s['c1']}/documents/{doc}/pages/1/image").status_code == 403
    assert b.get(f"/api/firms/{s['firm_a']}/clients").status_code == 403
    assert b.post(f"/api/firms/{s['firm_a']}/clients", json={"name": "sneaky"}).status_code == 403


def test_document_from_another_client_is_404_via_own_client(firm_setup):
    """Citation/document ids can't be replayed through a workspace you *do* have access to."""
    s = firm_setup
    doc = _ready_doc(s["owner"], s["c2"])
    r = s["acc"].get(f"/api/clients/{s['c1']}/documents/{doc}/extraction")
    assert r.status_code == 404
    r = s["acc"].post(f"/api/clients/{s['c1']}/chat", json={"question": "vendor?", "document_id": doc})
    assert r.status_code == 404


def test_search_never_returns_other_client_evidence(firm_setup):
    s = firm_setup
    _ready_doc(s["owner"], s["c2"])
    r = s["owner"].get(f"/api/clients/{s['c1']}/search", params={"q": "copier paper ream"})
    assert r.status_code == 200 and r.json()["hits"] == []
    r = s["owner"].get(f"/api/clients/{s['c2']}/search", params={"q": "copier paper ream"})
    assert r.json()["hits"]


def test_signup_never_joins_existing_firm(client, firm_setup):
    s = firm_setup
    # Same firm name creates a separate tenant.
    api, data = signup(client, "copycat@x.test", "Firm A")
    assert data["firm_id"] != s["firm_a"]
    assert api.get(f"/api/clients/{s['c1']}/documents").status_code == 403
    assert api.get(f"/api/firms/{s['firm_a']}/clients").status_code == 403


def test_invite_bound_to_email(client, firm_setup):
    s = firm_setup
    inv = s["owner"].post(f"/api/firms/{s['firm_a']}/invites", json={"email": "right@a.test", "role": "accountant"}).json()
    r = client.post("/api/auth/signup", json={"email": "wrong@a.test", "password": "password123", "name": "w", "invite_token": inv["invite_token"]})
    assert r.status_code in (400, 403)
    client.cookies.clear()


def test_accountant_cannot_manage(firm_setup):
    s = firm_setup
    assert s["acc"].post(f"/api/firms/{s['firm_a']}/clients", json={"name": "new"}).status_code == 403
    assert s["acc"].post(f"/api/firms/{s['firm_a']}/invites", json={"email": "z@a.test", "role": "admin"}).status_code == 403


def test_client_user_limited_to_own_workspace(client, firm_setup):
    s = firm_setup
    inv = s["owner"].post(f"/api/firms/{s['firm_a']}/invites", json={"email": "cfo@client1.test", "role": "client", "client_id": s["c1"]}).json()
    cu, _ = signup(client, "cfo@client1.test", invite=inv["invite_token"])
    assert cu.upload(s["c1"], "inv.pdf", invoice_pdf()).status_code == 202
    drain()
    assert cu.post(f"/api/clients/{s['c1']}/chat", json={"question": "who is the vendor?"}).status_code == 200
    assert cu.get(f"/api/clients/{s['c2']}/documents").status_code == 403
    doc = cu.get(f"/api/clients/{s['c1']}/documents").json()["documents"][0]["id"]
    assert cu.delete(f"/api/clients/{s['c1']}/documents/{doc}").status_code == 403


def test_unauthenticated_rejected(client, firm_setup):
    client.cookies.clear()
    assert client.get(f"/api/clients/{firm_setup['c1']}/documents").status_code == 401


def test_chat_history_is_per_client(firm_setup):
    s = firm_setup
    _ready_doc(s["owner"], s["c1"])
    s["owner"].post(f"/api/clients/{s['c1']}/chat", json={"question": "who is the vendor?"})
    assert len(s["owner"].get(f"/api/clients/{s['c1']}/chat").json()["messages"]) == 2
    assert s["owner"].get(f"/api/clients/{s['c2']}/chat").json()["messages"] == []


def test_tenant_responses_are_never_shared_cacheable(firm_setup):
    """The UI may be served through a CDN that proxies /api/* (Vercel); no tenant response may be cacheable there."""
    s = firm_setup
    doc = _ready_doc(s["owner"], s["c1"])
    base = f"/api/clients/{s['c1']}/documents/{doc}"
    for path in [f"/api/clients/{s['c1']}/documents", base, f"{base}/extraction", f"{base}/original", f"{base}/export.json", "/api/me"]:
        r = s["owner"].get(path)
        assert r.status_code == 200, path
        assert r.headers["cache-control"] == "no-store", path
    img = s["owner"].get(f"{base}/pages/1/image")
    assert img.status_code == 200 and img.headers["cache-control"].startswith("private")
