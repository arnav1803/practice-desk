"""Structured extraction on synthetic documents whose layout differs from the demo fixtures."""
from app.extraction.pipeline import run_extraction
from app.extraction.structured import GSTIN_RE, parse_amount
from helpers import invoice_pdf


def _inv(data):
    out = run_extraction(data, "application/pdf", "x.pdf")
    return out, out["structured"]


def test_unfamiliar_invoice_layout():
    out, st = _inv(invoice_pdf())
    assert st["doc_type"] == "invoice"
    inv = st["invoice"]
    assert inv["invoice_number"]["value"] == "BL-7781"
    assert inv["total"]["value"] == 3315.0
    assert inv["currency"]["value"] == "INR"
    items = inv["line_items"]
    assert [i["description"] for i in items] == ["A4 copier paper ream", "Archive boxes", "Binding strips"]
    paper = items[0]
    assert paper["quantity"] == 10 and paper["unit_price"] == 250.0 and paper["amount"] == 2500.0
    # Missing values stay null, never zero.
    strips = items[2]
    assert strips["quantity"] is None and strips["unit_price"] is None and strips["amount"] == 95.0
    # Every field carries a source: page + bbox + anchor text.
    for f in (inv["invoice_number"], inv["total"], paper["source"]):
        src = f.get("source", f)
        assert src["page"] == 1 and len(src["bbox"]) == 4 and src["anchor"]
    assert not [w for w in st["warnings"] if w["code"] == "total_mismatch"]
    assert out["pages"][0]["method"] == "text"


def test_total_mismatch_reported_not_corrected():
    _, st = _inv(invoice_pdf(total="3,415.00"))
    inv = st["invoice"]
    assert inv["total"]["value"] == 3415.0  # printed value kept
    mism = [w for w in st["warnings"] if w["code"] == "total_mismatch"]
    assert mism and "100.00" in mism[0]["message"]


def test_missing_total_is_flagged_not_inferred():
    import pymupdf

    doc = pymupdf.open()
    p = doc.new_page()
    p.insert_text((50, 60), "INVOICE", fontsize=16)
    p.insert_text((50, 90), "Invoice No: Q-1", fontsize=9)
    for i, (d, a) in enumerate([("Widget", "10.00"), ("Gadget", "5.00")]):
        p.insert_text((50, 130 + 16 * i), d, fontsize=9)
        p.insert_text((300, 130 + 16 * i), "1", fontsize=9)
        p.insert_text((380, 130 + 16 * i), a, fontsize=9)
    _, st = _inv(doc.tobytes())
    assert st["invoice"]["total"] is None
    assert any(w["code"] == "total_missing" for w in st["warnings"])


def test_amount_and_gstin_parsing():
    assert parse_amount("1,12,406.80") == parse_amount("112,406.80")
    assert parse_amount("(250.00)") is not None
    assert parse_amount("n/a") is None
    assert GSTIN_RE.search("GSTIN: 05DEMOX0105A1ZX")
    assert not GSTIN_RE.search("GSTIN: 05DEMOX0105A1Z")


def test_scanned_image_uses_ocr_and_keeps_text():
    """Render the text invoice to an image: OCR must recover the key values."""
    import io

    import pymupdf

    pdf = pymupdf.open(stream=invoice_pdf(), filetype="pdf")
    png = pdf[0].get_pixmap(dpi=150).tobytes("png")
    out = run_extraction(png, "image/png", "scan.png")
    assert out["pages"][0]["method"] == "ocr"
    text = out["pages"][0]["text"]
    assert "BL-7781" in text and "3,315.00" in text
    assert out["structured"]["invoice"]["total"]["value"] == 3315.0
    _ = io  # keep import for clarity of intent


def test_corrupt_inputs_raise_extraction_error():
    import pytest

    from app.extraction.model import ExtractionError

    with pytest.raises(ExtractionError):
        run_extraction(b"%PDF-1.7\n garbage", "application/pdf", "bad.pdf")
    with pytest.raises(ExtractionError):
        run_extraction(b"\x89PNG\r\n\x1a\n" + b"\x00" * 40, "image/png", "bad.png")
