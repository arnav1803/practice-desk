"""End-to-end on the provided fixtures (OCR included, ~1-2 min). Skip with:  pytest -m "not slow"."""
import pytest

from conftest import drain

pytestmark = pytest.mark.slow


@pytest.fixture(scope="module")
def seeded(tmp_path_factory):
    from app import config, db
    from app.search import cache

    mp = pytest.MonkeyPatch()
    mp.setenv("PD_DATA_DIR", str(tmp_path_factory.mktemp("e2e")))
    mp.setenv("PD_START_WORKERS", "0")
    mp.setenv("PD_BACKOFF_BASE_SECONDS", "0")
    config.reset_settings()
    db.reset_init_cache()
    cache.reset_cache()
    db.init_db()
    from app.seed import seed_demo

    ids = seed_demo()
    drain()
    yield ids
    mp.undo()
    config.reset_settings()
    db.reset_init_cache()


def _ask(ids, firm, client, q, doc=None):
    from app import db
    from app.search.answer import answer_question

    with db.connect() as conn:
        return answer_question(conn, ids["firms"][firm], ids["clients"][client], q, doc)


def _docs(ids, client):
    from app import db

    with db.connect() as conn:
        return {r["filename"]: dict(r) for r in conn.execute("SELECT * FROM documents WHERE client_id=?", (ids["clients"][client],))}


def _structured(doc_id):
    import json

    from app import db

    with db.connect() as conn:
        return json.loads(conn.execute("SELECT result_json FROM extractions WHERE document_id=?", (doc_id,)).fetchone()[0])


def test_all_fixtures_ready_with_expected_types(seeded):
    expected = {
        "Juniper Transit": {"01_steel_tax_invoice.pdf": "invoice", "02_timber_handwritten_scan.pdf": "invoice", "03_safety_footwear_invoice.pdf": "invoice"},
        "Meridian Venue Works": {
            "01_steel_distributor_invoice.pdf": "invoice",
            "02_credit_note_with_original_reference.pdf": "credit_note",
            "03_manufacturer_registration_scan.pdf": "gst_registration",
            "04_GST_sectionwise_invoice_register.pdf": "register",
        },
        "Cedar Fulfilment": {
            "01_cold_chain_service_notice.pdf": "notice",
            "02_vendor_agreement_24_pages.pdf": "agreement",
        },
    }
    for client, files in expected.items():
        docs = _docs(seeded, client)
        for name, kind in files.items():
            assert docs[name]["status"] == "ready", (name, docs[name]["error"])
            assert docs[name]["doc_type"] == kind, name


def test_text_invoice_reconciles(seeded):
    doc = _docs(seeded, "Juniper Transit")["01_steel_tax_invoice.pdf"]
    inv = _structured(doc["id"])["invoice"]
    assert len(inv["line_items"]) == 30
    assert inv["total"]["value"] == pytest.approx(112406.80)
    assert all(c["ok"] for c in inv["reconciliation"])


def test_scanned_invoice_mismatch_flagged_not_fixed(seeded):
    doc = _docs(seeded, "Juniper Transit")["02_timber_handwritten_scan.pdf"]
    st = _structured(doc["id"])
    inv = st["invoice"]
    assert inv["total"]["value"] == pytest.approx(273877.48)
    codes = {w["code"] for w in st["warnings"]}
    assert "total_mismatch" in codes
    from app import db

    with db.connect() as conn:
        text = " ".join(r[0] for r in conn.execute("SELECT text FROM pages WHERE document_id=?", (doc["id"],)))
    assert "[handwritten note]" in text and "Recheck freight" in text


def test_steel_question_juniper_vs_meridian(seeded):
    j = _ask(seeded, "Ledgerline Associates", "Juniper Transit", "Who supplied the steel?")
    assert "Northforge Steelworks" in j["answer"]
    m = _ask(seeded, "Ledgerline Associates", "Meridian Venue Works", "Who supplied the steel and who manufactured it? What is the manufacturer's GSTIN?")
    assert "Rivetlane Metals Distribution" in m["answer"] and "Arcbeam" in m["answer"]
    assert "05DEMOX0105A1ZX" in m["answer"]
    assert "Northforge" not in m["answer"]


def test_cedar_deadline_with_conflict(seeded):
    r = _ask(seeded, "Northstar Tax Co", "Cedar Fulfilment", "What is the deadline for a remedy request on a delayed temperature-controlled shipment?")
    assert "14 calendar days" in r["answer"]
    pages = {(c["filename"], c["page"]) for c in r["citations"]}
    assert ("02_vendor_agreement_24_pages.pdf", 13) in pages
    # The general 30-day rule is shown as a conflict with its own citation, not silently dropped.
    assert "30 calendar days" in r["answer"] and ("02_vendor_agreement_24_pages.pdf", 1) in pages


def test_cedar_unanswerable(seeded):
    r = _ask(seeded, "Northstar Tax Co", "Cedar Fulfilment", "What late payment interest rate applies?")
    assert r["answer"].startswith("Not found in the indexed documents")


def test_rotated_and_corrupt_recovery_fixtures(seeded):
    from app.extraction.model import ExtractionError
    from app.extraction.pipeline import run_extraction
    from app.api.documents import FIXTURE_DIR

    rot = run_extraction((FIXTURE_DIR / "04_OCR_And_Recovery/timber_invoice_handwritten_rotated.jpg").read_bytes(), "image/jpeg", "r.jpg")
    assert rot["pages"][0]["rotation"] in (90, 270)
    assert rot["structured"]["doc_type"] == "invoice"
    with pytest.raises(ExtractionError):
        run_extraction((FIXTURE_DIR / "04_OCR_And_Recovery/corrupted_invoice_expected_failure.pdf").read_bytes(), "application/pdf", "c.pdf")
