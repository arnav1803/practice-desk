"""Search, answers, citations and the per-workspace answer cache."""
from conftest import drain
from helpers import agreement_pdf, invoice_pdf

NOT_FOUND = "Not found in the indexed documents."


def _chat(api, cid, q, **kw):
    r = api.post(f"/api/clients/{cid}/chat", json={"question": q, **kw})
    assert r.status_code == 200, r.text
    return r.json()


def test_buried_clause_in_long_agreement(firm_setup):
    s = firm_setup
    s["owner"].upload(s["c1"], "hosting.pdf", agreement_pdf(pages=18, clause_page=14))
    drain()
    res = _chat(s["owner"], s["c1"], "What is the termination notice period for archival storage services?")
    assert res["status"] == "answered"
    assert "9 calendar days" in res["answer"]
    pages = {c["page"] for c in res["citations"]}
    assert 14 in pages
    cite = next(c for c in res["citations"] if c["page"] == 14)
    assert cite["document_id"] and cite["bbox"] and cite["anchor"] and cite["open_url"]
    # The general 60-day rule is surfaced as a conflicting statement with its own citation.
    assert "60 calendar days" in res["answer"] and 1 in pages


def test_unanswerable_question_says_not_found(firm_setup):
    s = firm_setup
    s["owner"].upload(s["c1"], "hosting.pdf", agreement_pdf())
    drain()
    res = _chat(s["owner"], s["c1"], "What late payment interest rate applies to overdue invoices?")
    assert res["status"] == "not_found" and res["answer"].startswith(NOT_FOUND)
    assert res["citations"] == []


def test_empty_workspace_not_found(firm_setup):
    s = firm_setup
    res = _chat(s["owner"], s["c1"], "What is the termination notice period?")
    assert res["answer"].startswith(NOT_FOUND)


def test_documents_not_ready_are_not_searchable(firm_setup):
    s = firm_setup
    doc = s["owner"].upload(s["c1"], "inv.pdf", invoice_pdf()).json()["results"][0]["document_id"]
    r = s["owner"].get(f"/api/clients/{s['c1']}/search", params={"q": "copier paper"}).json()
    assert r["hits"] == [] and r["pending_documents"] == 1
    assert s["owner"].post(f"/api/clients/{s['c1']}/chat", json={"question": "vendor?", "document_id": doc}).status_code == 409
    drain()
    r = s["owner"].get(f"/api/clients/{s['c1']}/search", params={"q": "copier paper"}).json()
    assert r["hits"] and r["hits"][0]["document_id"] == doc and r["hits"][0]["page"] == 1


def test_old_documents_stay_searchable_while_new_one_processes(firm_setup):
    s = firm_setup
    s["owner"].upload(s["c1"], "hosting.pdf", agreement_pdf())
    drain()
    s["owner"].upload(s["c1"], "inv.pdf", invoice_pdf())  # queued, not processed
    res = _chat(s["owner"], s["c1"], "What is the termination notice period for archival storage services?")
    assert "9 calendar days" in res["answer"]
    assert res["pending_documents"] == ["inv.pdf"]


def test_single_document_scope(firm_setup):
    s = firm_setup
    a = s["owner"].upload(s["c1"], "a.pdf", invoice_pdf(number="AA-1", vendor="Alpha Paper Co")).json()["results"][0]["document_id"]
    s["owner"].upload(s["c1"], "b.pdf", invoice_pdf(number="BB-2", vendor="Beta Paper Co"))
    drain()
    r = s["owner"].get(f"/api/clients/{s['c1']}/search", params={"q": "copier paper", "document_id": a}).json()
    assert r["hits"] and {h["document_id"] for h in r["hits"]} == {a}


def test_cache_hit_then_invalidated_by_new_ready_document(firm_setup):
    s = firm_setup
    s["owner"].upload(s["c1"], "hosting.pdf", agreement_pdf())
    drain()
    q = "What is the termination notice period for archival storage services?"
    first = _chat(s["owner"], s["c1"], q)
    second = _chat(s["owner"], s["c1"], "  what is the TERMINATION notice period for archival storage services ")
    assert first["cache"]["status"] == "miss" and second["cache"]["status"] == "hit"
    assert second["answer"] == first["answer"]
    # Same question in another client of the same firm never hits this entry.
    other = _chat(s["owner"], s["c2"], q)
    assert other["cache"]["status"] == "miss" and other["answer"].startswith(NOT_FOUND)
    # A new Ready document bumps the index version: the old entry is unreachable.
    s["owner"].upload(s["c1"], "inv.pdf", invoice_pdf())
    pending = _chat(s["owner"], s["c1"], q)
    assert pending["cache"]["status"] == "hit"  # queued doc does not change the served index
    drain()
    third = _chat(s["owner"], s["c1"], q)
    assert third["cache"]["status"] == "miss" and third["cache"]["index_version"] > first["cache"]["index_version"]


def test_cache_key_is_scoped():
    from app.search.cache import AnswerCache

    k = AnswerCache.key
    base = k("f1", "c1", 3, None, "What is X?")
    assert base == k("f1", "c1", 3, None, "what is  x")
    assert base != k("f2", "c1", 3, None, "What is X?")
    assert base != k("f1", "c2", 3, None, "What is X?")
    assert base != k("f1", "c1", 4, None, "What is X?")
    assert base != k("f1", "c1", 3, "doc_1", "What is X?")


def test_cache_lru_and_ttl():
    from app.search.cache import AnswerCache

    c = AnswerCache(max_entries=2, ttl_seconds=1000)
    c.put("a", {"x": 1})
    c.put("b", {"x": 2})
    c.get("a")
    c.put("c", {"x": 3})
    assert c.get("b") is None and c.get("a") == {"x": 1}
    t = AnswerCache(max_entries=2, ttl_seconds=0)
    t.put("a", {"x": 1})
    assert t.get("a") is None


def test_vendor_and_bill_to_are_separated(firm_setup):
    s = firm_setup
    s["owner"].upload(s["c1"], "inv.pdf", invoice_pdf(vendor="Harbourline Paper Mills", buyer="Test Client Pvt Ltd"))
    drain()
    res = _chat(s["owner"], s["c1"], "Who supplied the archive boxes?")
    assert "Harbourline Paper Mills" in res["answer"]
    assert res["citations"]
    line = next(l for l in res["answer"].splitlines() if "Harbourline" in l)
    assert "Test Client" not in line


def test_invoice_total_questions_use_extracted_fields(firm_setup):
    """Totals come from the extracted invoice fields with their source region, never from a nearby line amount."""
    s = firm_setup
    s["owner"].upload(s["c1"], "paper.pdf", invoice_pdf())
    s["owner"].upload(s["c1"], "boxes.pdf", invoice_pdf(number="BX-2040", vendor="Crateworks Supply", rows=(("Archive boxes heavy", "10", "40.00", "400.00"),), total="400.00"))
    drain()
    for q in ["What is the grand total of the copier paper invoice?", "How much is the paper tax invoice for?", "What is the amount due on BL-7781?"]:
        res = _chat(s["owner"], s["c1"], q)
        assert res["mode"] == "amount" and res["status"] == "answered", q
        assert "3,315.00" in res["answer"] and "400.00" not in res["answer"], (q, res["answer"])
        cite = res["citations"][0]
        assert cite["page"] == 1 and cite["bbox"] and "3,315.00" in cite["anchor"], q
    both = _chat(s["owner"], s["c1"], "What is the grand total?")
    assert "3,315.00" in both["answer"] and "400.00" in both["answer"] and len(both["citations"]) == 2
    assert _chat(s["owner"], s["c1"], "What is the total of XY-999?")["status"] == "not_found"
    assert _chat(s["owner"], s["c1"], "What is the total for the copper cable invoice?")["status"] == "not_found"


def test_total_mismatch_is_shown_with_printed_total(firm_setup):
    s = firm_setup
    s["owner"].upload(s["c1"], "paper.pdf", invoice_pdf(total="3,415.00"))
    drain()
    res = _chat(s["owner"], s["c1"], "What is the total?")
    assert "3,415.00" in res["answer"]  # the printed value, not the computed 3,315.00 as the answer
    assert "Check:" in res["answer"] and "3,315.00" in res["answer"]
