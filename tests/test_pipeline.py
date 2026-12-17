"""Upload validation, dedup, job states, retries and recovery."""
import sqlite3

from conftest import drain
from helpers import invoice_pdf


def _docs(api, cid):
    return {d["id"]: d for d in api.get(f"/api/clients/{cid}/documents").json()["documents"]}


def _units(doc_id):
    from app.config import get_settings

    con = sqlite3.connect(get_settings().db_path)
    try:
        return con.execute("SELECT count(*) FROM units WHERE document_id=?", (doc_id,)).fetchone()[0], con.execute(
            "SELECT count(*) FROM units_fts f JOIN units u ON u.id=f.rowid WHERE u.document_id=?", (doc_id,)
        ).fetchone()[0]
    finally:
        con.close()


def test_upload_returns_id_immediately_then_ready(firm_setup):
    s = firm_setup
    r = s["owner"].upload(s["c1"], "inv.pdf", invoice_pdf())
    assert r.status_code == 202
    res = r.json()["results"][0]
    assert res["accepted"] and res["status"] == "Queued" and res["document_id"].startswith("doc_")
    assert _docs(s["owner"], s["c1"])[res["document_id"]]["status"] == "Queued"
    drain()
    d = s["owner"].get(f"/api/clients/{s['c1']}/documents/{res['document_id']}").json()
    assert d["document"]["status"] == "Ready"
    assert [e["event"] for e in d["events"]][-1] == "ready"


def test_duplicate_bytes_reuse_document(firm_setup):
    s = firm_setup
    data = invoice_pdf()
    first = s["owner"].upload(s["c1"], "a.pdf", data).json()["results"][0]
    drain()
    before = _units(first["document_id"])
    second = s["owner"].upload(s["c1"], "renamed.pdf", data).json()["results"][0]
    assert second["duplicate"] is True and second["document_id"] == first["document_id"]
    drain()
    assert len(_docs(s["owner"], s["c1"])) == 1
    assert _units(first["document_id"]) == before


def test_same_bytes_in_other_client_is_separate(firm_setup):
    s = firm_setup
    data = invoice_pdf()
    a = s["owner"].upload(s["c1"], "a.pdf", data).json()["results"][0]
    b = s["owner"].upload(s["c2"], "a.pdf", data).json()["results"][0]
    assert not b["duplicate"] and a["document_id"] != b["document_id"]


def test_same_filename_different_bytes_is_new_document(firm_setup):
    s = firm_setup
    a = s["owner"].upload(s["c1"], "inv.pdf", invoice_pdf(number="A-1")).json()["results"][0]
    b = s["owner"].upload(s["c1"], "inv.pdf", invoice_pdf(number="A-2")).json()["results"][0]
    assert a["document_id"] != b["document_id"] and not b["duplicate"] and "note" in b


def test_rejects_unsupported_empty_and_oversized(firm_setup, monkeypatch):
    s = firm_setup
    r = s["owner"].c.post(
        f"/api/clients/{s['c1']}/documents",
        headers=s["owner"].h,
        files=[("files", ("notes.txt", b"hello")), ("files", ("fake.pdf", b"MZ\x90\x00 not a pdf")), ("files", ("empty.png", b"")), ("files", ("ok.pdf", invoice_pdf()))],
    )
    assert r.status_code == 202
    codes = {x["filename"]: x.get("code") for x in r.json()["results"]}
    assert codes == {"notes.txt": "unsupported_type", "fake.pdf": "unsupported_type", "empty.png": "empty", "ok.pdf": None}

    from app import config

    config.reset_settings(max_upload_bytes=1000)
    r = s["owner"].upload(s["c1"], "big.pdf", invoice_pdf(number="BIG"))
    assert r.status_code == 400 and r.json()["results"][0]["code"] == "too_large"


def test_workspace_document_limit(firm_setup):
    from app import config

    config.reset_settings(max_docs_per_client=2)
    s = firm_setup
    codes = [s["owner"].upload(s["c1"], f"{i}.pdf", invoice_pdf(number=f"N{i}")).json()["results"][0].get("code") for i in range(3)]
    assert codes == [None, None, "workspace_full"]


def test_corrupt_pdf_fails_extraction_without_blocking_others(firm_setup):
    s = firm_setup
    good = invoice_pdf()
    corrupt = b"%PDF-1.7\n" + bytes((i * 37 + 11) % 256 for i in range(6000))  # right magic bytes, garbage body
    bad_id = s["owner"].upload(s["c1"], "broken.pdf", corrupt).json()["results"][0]["document_id"]
    good_id = s["owner"].upload(s["c1"], "good.pdf", good).json()["results"][0]["document_id"]
    drain()
    docs = _docs(s["owner"], s["c1"])
    assert docs[bad_id]["status"] == "Failed" and docs[bad_id]["failed_stage"] == "extraction"
    assert docs[bad_id]["error"]
    assert docs[good_id]["status"] == "Ready"
    # Permanent failure: one attempt only.
    job = s["owner"].get(f"/api/clients/{s['c1']}/documents/{bad_id}").json()["job"]
    assert job["attempts"] == 1


def test_transient_index_failure_retries_without_duplicates(firm_setup):
    s = firm_setup
    r = s["owner"].upload(s["c1"], "inv.pdf", invoice_pdf(), fault_stage="index", fault_times="2")
    doc = r.json()["results"][0]["document_id"]
    drain()
    d = s["owner"].get(f"/api/clients/{s['c1']}/documents/{doc}").json()
    assert d["document"]["status"] == "Ready"
    events = [e["event"] for e in d["events"]]
    assert events.count("retry_scheduled") == 2
    assert events.count("extracted") == 1  # retry resumed at indexing, extraction not repeated
    units, fts = _units(doc)
    assert units > 0 and units == fts
    # Republishing (e.g. manual reindex) must replace, not append.
    from app import db
    from app.search.indexer import publish_document
    import json

    with db.connect() as conn:
        row = dict(conn.execute("SELECT * FROM documents WHERE id=?", (doc,)).fetchone())
        pages = [{"page_no": p["page_no"], **json.loads(p["layout_json"])} for p in conn.execute("SELECT * FROM pages WHERE document_id=?", (doc,))]
        structured = json.loads(conn.execute("SELECT result_json FROM extractions WHERE document_id=?", (doc,)).fetchone()[0])
        publish_document(conn, row, pages, structured)
    assert _units(doc) == (units, fts)


def test_retry_exhaustion_then_manual_retry(firm_setup):
    s = firm_setup
    r = s["owner"].upload(s["c1"], "inv.pdf", invoice_pdf(), fault_stage="index", fault_times="5")
    doc = r.json()["results"][0]["document_id"]
    drain()
    d = s["owner"].get(f"/api/clients/{s['c1']}/documents/{doc}").json()
    assert d["document"]["status"] == "Failed" and d["document"]["failed_stage"] == "indexing"
    assert d["job"]["attempts"] == 3
    assert s["owner"].get(f"/api/clients/{s['c1']}/search", params={"q": "copier paper"}).json()["hits"] == []
    assert s["owner"].post(f"/api/clients/{s['c1']}/documents/{doc}/retry").status_code == 200
    drain()
    d = s["owner"].get(f"/api/clients/{s['c1']}/documents/{doc}").json()
    assert d["document"]["status"] == "Ready"
    assert [e["event"] for e in d["events"]].count("extracted") == 1
    assert s["owner"].post(f"/api/clients/{s['c1']}/documents/{doc}/retry").status_code == 409


def test_restart_recovers_running_jobs(firm_setup):
    """A job left 'running' by a dead process is requeued at startup and completes."""
    s = firm_setup
    from app import db, worker

    doc = s["owner"].upload(s["c1"], "inv.pdf", invoice_pdf()).json()["results"][0]["document_id"]
    job = worker.claim("dead-worker")  # claimed, then the process "dies"
    assert job["document_id"] == doc
    assert _docs(s["owner"], s["c1"])[doc]["status"] == "Processing"
    assert worker.recover_on_startup() == 1
    drain()
    assert _docs(s["owner"], s["c1"])[doc]["status"] == "Ready"
    with db.connect() as conn:
        assert conn.execute("SELECT status FROM jobs WHERE document_id=?", (doc,)).fetchone()[0] == "succeeded"


def test_firm_fairness_in_claim_order(client, firm_setup):
    """With jobs from two firms queued, a firm already running work does not get the next slot."""
    s = firm_setup
    from app import worker
    from app.config import reset_settings

    reset_settings(worker_threads=2)
    b_client = s["owner_b"].post(f"/api/firms/{s['firm_b']}/clients", json={"name": "B1"}).json()["id"]
    for i in range(3):
        s["owner"].upload(s["c1"], f"a{i}.pdf", invoice_pdf(number=f"A{i}"))
    s["owner_b"].upload(b_client, "b.pdf", invoice_pdf(number="B0"))
    first = worker.claim("w1")
    second = worker.claim("w2")
    assert first["firm_id"] == s["firm_a"]
    assert second["firm_id"] == s["firm_b"]  # B jumps ahead of A's older backlog
