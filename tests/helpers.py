"""Synthetic test documents generated on the fly (layouts deliberately different from the demo fixtures)."""
from __future__ import annotations

import pymupdf


def invoice_pdf(
    number: str = "BL-7781",
    vendor: str = "Harbourline Paper Mills",
    buyer: str = "Test Client Pvt Ltd",
    rows=(("A4 copier paper ream", "10", "250.00", "2,500.00"), ("Archive boxes", "4", "180.00", "720.00"), ("Binding strips", "", "", "95.00")),
    total: str = "3,315.00",
    extra_note: str | None = None,
) -> bytes:
    """A vendor layout unlike the fixtures: 'Bill No', 'Particulars', 'Rate', 'Value' columns."""
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    y = 60
    page.insert_text((50, y), f"{vendor}", fontsize=16)
    y += 22
    page.insert_text((50, y), "GSTIN: 29ABCDE1234F1Z5", fontsize=9)
    page.insert_text((360, y), f"Bill No: {number}", fontsize=9)
    y += 14
    page.insert_text((360, y), "Dated: 14/11/2026", fontsize=9)
    y += 30
    page.insert_text((50, y), "BILLED TO", fontsize=9)
    y += 14
    page.insert_text((50, y), buyer, fontsize=9)
    y += 34
    cols = [50, 300, 380, 470]
    for x, h in zip(cols, ["Particulars", "Qty", "Rate", "Value"]):
        page.insert_text((x, y), h, fontsize=9)
    for r in rows:
        y += 18
        for x, v in zip(cols, r):
            if v:
                page.insert_text((x, y), v, fontsize=9)
    y += 30
    page.insert_text((300, y), f"Grand Total: INR {total}", fontsize=10)
    if extra_note:
        y += 30
        page.insert_text((50, y), extra_note, fontsize=9)
    data = doc.tobytes()
    doc.close()
    return data


def agreement_pdf(pages: int = 18, clause_page: int = 14) -> bytes:
    """Long agreement: the general rule is on page 1, the specific (overriding) clause is buried mid-document."""
    doc = pymupdf.open()
    for i in range(1, pages + 1):
        page = doc.new_page(width=595, height=842)
        page.insert_text((50, 60), f"Master Hosting Agreement - section {i:02d}", fontsize=11)
        if i == 1:
            heading, body = "1. General notice periods", (
                "The parties agree that a standard termination notice must be given within 60 calendar days before renewal. "
                "This applies to every hosted service unless a schedule says otherwise."
            )
        elif i == clause_page:
            heading, body = f"{i}. Schedule D: archival storage", (
                "The parties agree that for archival storage services a termination notice must be given within 9 calendar days before renewal. "
                "This schedule overrides the general notice period in Section 1."
            )
        else:
            heading, body = f"{i}. Operational section {i}", (
                "The parties agree that service reports are shared monthly with the account manager. "
                "Hosted service records are retained according to the retention policy and reviewed by operations."
            )
        page.insert_text((50, 100), heading, fontsize=11)
        y = 125
        words = body.split()
        line = ""
        for w in words:
            if len(line) + len(w) > 95:
                page.insert_text((50, y), line, fontsize=9)
                y += 13
                line = ""
            line += w + " "
        page.insert_text((50, y), line, fontsize=9)
    data = doc.tobytes()
    doc.close()
    return data
