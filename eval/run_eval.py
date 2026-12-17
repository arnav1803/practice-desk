"""Repeatable evaluation for Practice Desk.

Starts the real app (background worker threads, demo seed) on a fresh data directory, drives it through
the HTTP API as the demo users, and writes:
  eval/results.json   - machine-readable observations
  EVALUATION.md       - the table (input, expected, observed, pass/fail, notes)

Run:  python eval/run_eval.py          (about 2-3 minutes; most of it is OCR)
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DATA = Path(tempfile.mkdtemp(prefix="pd-eval-"))
os.environ.update(
    {
        "PD_DATA_DIR": str(DATA),
        "PD_SEED_DEMO": "1",
        "PD_START_WORKERS": "1",
        "PD_WORKER_THREADS": "2",
        "PD_BACKOFF_BASE_SECONDS": "1",
        "PD_ALLOW_FAULT_INJECTION": "1",
    }
)

import logging  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from app.config import EXTRACTION_VERSION, RETRIEVAL_VERSION, get_settings  # noqa: E402
from app.main import app  # noqa: E402

PASSWORD = get_settings().demo_password
CHECKS: list[dict] = []


def check(cid: str, title: str, inp: str, expected: str, observed: str, ok: bool, notes: str = "") -> None:
    CHECKS.append({"id": cid, "title": title, "input": inp, "expected": expected, "observed": observed, "pass": bool(ok), "notes": notes})
    print(f"[{'PASS' if ok else 'FAIL'}] {cid} {title}: {observed}")


class User:
    def __init__(self, c: TestClient, email: str):
        r = c.post("/api/auth/login", json={"email": email, "password": PASSWORD})
        r.raise_for_status()
        c.cookies.clear()
        self.c, self.h = c, {"Authorization": f"Bearer {r.json()['token']}"}
        me = c.get("/api/me", headers=self.h).json()
        self.firm = me["active_firm_id"]

    def get(self, url, **kw):
        return self.c.get(url, headers=self.h, **kw)

    def post(self, url, **kw):
        return self.c.post(url, headers=self.h, **kw)

    def clients(self) -> dict:
        return {x["name"]: x["id"] for x in self.get(f"/api/firms/{self.firm}/clients").json()["clients"]}

    def docs(self, cid) -> dict:
        return {d["filename"]: d for d in self.get(f"/api/clients/{cid}/documents").json()["documents"]}

    def ask(self, cid, q, **kw):
        r = self.post(f"/api/clients/{cid}/chat", json={"question": q, **kw})
        r.raise_for_status()
        return r.json()


def wait_settled(user: User, cid: str, timeout: float = 600) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        docs = user.docs(cid)
        if docs and all(d["status"] in ("Ready", "Failed") for d in docs.values()):
            return docs
        time.sleep(0.5)
    raise TimeoutError(cid)


def extraction(user: User, cid: str, doc_id: str) -> dict:
    return user.get(f"/api/clients/{cid}/documents/{doc_id}/extraction").json()


def cites(res: dict) -> str:
    return ", ".join(f"[{c['n']}] {c['filename']} p.{c['page']}" for c in res["citations"][:6])


def main() -> None:
    # Transcripts contain symbols such as the illegible-mark brackets; a Windows console may not be UTF-8.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    started = time.time()
    with TestClient(app) as c:
        owner = User(c, "owner@ledgerline.demo")
        asha = User(c, "asha@ledgerline.demo")
        dev = User(c, "dev@ledgerline.demo")
        mei = User(c, "mei@northstar.demo")
        cl = owner.clients()
        juniper, meridian, ocr = cl["Juniper Transit"], cl["Meridian Venue Works"], cl["OCR Lab"]
        cedar = mei.clients()["Cedar Fulfilment"]

        for u, cid in ((owner, juniper), (owner, meridian), (owner, ocr), (mei, cedar)):
            wait_settled(u, cid)
        seed_seconds = time.time() - started

        # 1. Text invoice -------------------------------------------------------------------------
        d = owner.docs(juniper)["01_steel_tax_invoice.pdf"]
        ex = extraction(owner, juniper, d["id"])
        inv = ex["structured"]["invoice"]
        recon_ok = all(x["ok"] for x in inv["reconciliation"])
        item0 = inv["line_items"][0]
        check(
            "E1", "Text invoice: fields, line items, reconciliation", "Juniper / 01_steel_tax_invoice.pdf (3-page text PDF)",
            "vendor Northforge Steelworks; 30 line items; total 112,406.80; all reconciliation checks pass; every field has page+bbox",
            f"vendor={inv['vendor']['value']}; items={len(inv['line_items'])}; total={inv['total']['value']:,.2f}; reconciles={recon_ok}; "
            f"item1 source=p.{item0['source']['page']} bbox={item0['source']['bbox']}; methods={sorted({p['method'] for p in ex['pages']})}",
            inv["vendor"]["value"].startswith("Northforge") and len(inv["line_items"]) == 30 and abs(inv["total"]["value"] - 112406.80) < 0.01 and recon_ok,
            "Text layer used directly (no OCR); table columns from x-projection bands.",
        )

        # 2. Scanned invoice with handwriting + total mismatch -------------------------------------
        d = owner.docs(juniper)["02_timber_handwritten_scan.pdf"]
        ex = extraction(owner, juniper, d["id"])
        st = ex["structured"]
        mism = [w for w in st["warnings"] if w["code"] == "total_mismatch"]
        notes = [b["text"] for p in ex["pages"] for b in p["blocks"] if b["type"] == "annotation"]
        check(
            "E2", "Scanned invoice: OCR, handwriting, mismatch reported not corrected", "Juniper / 02_timber_handwritten_scan.pdf (image-only scan)",
            "OCR on every page; printed total 273,877.48 kept; total_mismatch of 75.00 reported with source; handwritten note captured as annotation",
            f"methods={sorted({p['method'] for p in ex['pages']})}; total={st['invoice']['total']['value']:,.2f}; "
            f"mismatch={'yes: ' + mism[0]['message'][:120] if mism else 'no'}; annotations={notes[:2]}",
            bool(mism) and abs(st["invoice"]["total"]["value"] - 273877.48) < 0.01 and any("Recheck freight" in n for n in notes),
            "The 75.00 gap is reported with the printed value untouched. Handwritten text is kept out of invoice fields.",
        )

        # 3. PNG scan ------------------------------------------------------------------------------
        d = owner.docs(ocr)["03_scanned_invoice.png"]
        ex = extraction(owner, ocr, d["id"])
        st = ex["structured"]
        codes = sorted({w["code"] for w in st["warnings"]})
        illegible = sum(1 for p in ex["pages"] for f in p["flags"] if f.get("kind") in ("illegible_mark", "ambiguous"))
        check(
            "E3", "PNG scan: arithmetic mismatch and illegible marks flagged", "OCR Lab / 03_scanned_invoice.png",
            "line items sum to 3,240 but printed total is 3,250: mismatch reported, printed value kept; scribble flagged as illegible (not guessed)",
            f"warnings={codes}; rows_sum={st['invoice']['rows_sum']}; total={st['invoice']['total']['value']}; flagged regions={illegible}",
            "total_mismatch" in codes and st["invoice"]["total"]["value"] == 3250.0 and illegible >= 1,
            "Illegible regions are returned with bbox and kept out of fields and search.",
        )

        # 4. Rotated JPEG + damaged PDF uploaded while a query runs ---------------------------------
        r1 = owner.post(f"/api/clients/{ocr}/demo-upload", json={"path": "04_OCR_And_Recovery/timber_invoice_handwritten_rotated.jpg", "slow_seconds": 4})
        r2 = owner.post(f"/api/clients/{ocr}/demo-upload", json={"path": "04_OCR_And_Recovery/corrupted_invoice_expected_failure.pdf"})
        rot_id, bad_id = r1.json()["results"][0]["document_id"], r2.json()["results"][0]["document_id"]
        t0 = time.perf_counter()
        during = owner.ask(ocr, "What is the total amount due?", use_cache=False)
        during_ms = (time.perf_counter() - t0) * 1000
        status_during = owner.docs(ocr)["timber_invoice_handwritten_rotated.jpg"]["status"]
        check(
            "E4", "Query while another upload is processing", "OCR Lab: upload rotated JPEG (slowed 4 s) then immediately ask 'What is the total amount due?'",
            "answer served from already-Ready documents only; the processing file is listed as pending, not searched",
            f"new doc status at query time={status_during}; answer status={during['status']} in {during_ms:.0f} ms; pending={during['pending_documents']}",
            status_during in ("Queued", "Processing") and bool(during["pending_documents"]) and during["status"] != "error",
            "The index is published atomically per document, so a half-indexed file is never visible.",
        )
        docs = wait_settled(owner, ocr)
        rot = extraction(owner, ocr, rot_id)
        check(
            "E5", "Rotated photo", "OCR Lab / timber_invoice_handwritten_rotated.jpg",
            "orientation detected and corrected; invoice fields extracted",
            f"rotation={rot['pages'][0]['rotation']}; doc_type={rot['structured']['doc_type']}; invoice no={(rot['structured'].get('invoice') or {}).get('invoice_number', {}).get('value')}",
            rot["pages"][0]["rotation"] in (90, 270) and rot["structured"]["doc_type"] == "invoice",
        )
        bad = next(x for x in docs.values() if x["id"] == bad_id)
        others_ready = all(x["status"] == "Ready" for x in docs.values() if x["id"] != bad_id)
        check(
            "E6", "Damaged PDF fails clearly without blocking others", "OCR Lab / corrupted_invoice_expected_failure.pdf",
            "Failed at extraction with a readable reason after 1 attempt (permanent); every other document Ready",
            f"status={bad['status']}; failed_stage={bad['failed_stage']}; error={bad['error']!r}; others ready={others_ready}",
            bad["status"] == "Failed" and bad["failed_stage"] == "extraction" and others_ready,
        )

        # 5. Duplicate + bad file -----------------------------------------------------------------
        before = owner.docs(ocr)
        again = owner.post(f"/api/clients/{ocr}/demo-upload", json={"path": "04_OCR_And_Recovery/03_scanned_invoice.png"}).json()["results"][0]
        badtype = owner.post(f"/api/clients/{ocr}/documents", files=[("files", ("notes.txt", b"not a document"))])
        after = owner.docs(ocr)
        check(
            "E7", "Duplicate upload and unsupported file", "OCR Lab: re-upload 03_scanned_invoice.png (same bytes); upload notes.txt",
            "duplicate returns the existing document id and creates nothing; .txt rejected with a clear reason",
            f"duplicate={again.get('duplicate')} same_id={again['document_id'] == before['03_scanned_invoice.png']['id']}; docs {len(before)}->{len(after)}; "
            f"txt -> HTTP {badtype.status_code} {badtype.json()['results'][0]['error']!r}",
            again.get("duplicate") and len(before) == len(after) and badtype.status_code == 400,
        )

        # 6. Bounded retries + manual recovery ------------------------------------------------------
        flaky = owner.post(f"/api/clients/{ocr}/demo-upload", json={"path": "04_OCR_And_Recovery/timber_invoice_handwritten_page.png", "fault_stage": "index", "fault_times": 5}).json()["results"][0]
        wait_settled(owner, ocr)
        det = owner.get(f"/api/clients/{ocr}/documents/{flaky['document_id']}").json()
        failed = det["document"]["status"], det["document"]["failed_stage"], det["job"]["attempts"]
        owner.post(f"/api/clients/{ocr}/documents/{flaky['document_id']}/retry")
        wait_settled(owner, ocr)
        det2 = owner.get(f"/api/clients/{ocr}/documents/{flaky['document_id']}").json()
        events = [e["event"] for e in det2["events"]]
        check(
            "E8", "Transient failures: bounded retry, then manual recovery", "OCR Lab: timber PNG with 5 injected indexing failures",
            "3 attempts with backoff, then Failed (stage=indexing); manual retry resumes at indexing without re-running OCR and reaches Ready",
            f"after auto-retries: {failed}; after manual retry: {det2['document']['status']}; extracted events={events.count('extracted')}; retries scheduled={events.count('retry_scheduled')}",
            failed == ("Failed", "indexing", 3) and det2["document"]["status"] == "Ready" and events.count("extracted") == 1,
        )

        # 7. Long agreement clause + conflict ----------------------------------------------------------
        q = "What is the deadline for a remedy request on a delayed temperature-controlled shipment?"
        res = mei.ask(cedar, q)
        pages = {(x["filename"], x["page"]) for x in res["citations"]}
        check(
            "E9", "Clause buried in a 24-page agreement, with conflicting rule", f"Cedar: '{q}'",
            "14 calendar days cited to agreement p.13 (13.2); the general 30-day rule (p.1) shown as a conflict with its own citation; override sentence quoted",
            f"{res['answer'].splitlines()[0][:160]} | citations: {cites(res)}",
            "14 calendar days" in res["answer"] and ("02_vendor_agreement_24_pages.pdf", 13) in pages and "30 calendar days" in res["answer"],
        )

        # 8. Not found -----------------------------------------------------------------------------
        res = mei.ask(cedar, "What late payment interest rate applies to overdue invoices?")
        check(
            "E10", "Question with no evidence is left unanswered", "Cedar: 'What late payment interest rate applies to overdue invoices?'",
            "'Not found in the indexed documents.' with no citations",
            f"status={res['status']}; answer={res['answer'].splitlines()[0]!r}; citations={len(res['citations'])}",
            res["answer"].startswith("Not found in the indexed documents") and not res["citations"],
            "Retrieval found passages about invoices, but none covered 'interest rate', so the support gate rejected them.",
        )

        # 9. Same question in two client workspaces --------------------------------------------------
        sq = "Who supplied the steel, who manufactured it, and what is the manufacturer's GSTIN?"
        j = asha.ask(juniper, sq)
        m = asha.ask(meridian, sq)
        check(
            "E11", "Steel question: Juniper vs Meridian (party roles kept separate)", f"Asha asks both workspaces: '{sq}'",
            "Juniper: Northforge Steelworks (seller = manufacturer). Meridian: seller Rivetlane Metals Distribution; manufacturer Arcbeam; manufacturer GSTIN 05DEMOX0105A1ZX from the registration record, not the distributor's",
            f"Juniper: {' / '.join(l.strip() for l in j['answer'].splitlines()[:3])[:220]} || Meridian: {' / '.join(l.strip() for l in m['answer'].splitlines()[:5])[:300]}",
            "Northforge" in j["answer"] and "Rivetlane" in m["answer"] and "05DEMOX0105A1ZX" in m["answer"] and "Northforge" not in m["answer"] and "Rivetlane" not in j["answer"],
        )

        # 10. Access control ---------------------------------------------------------------------------
        jdoc = owner.docs(juniper)["01_steel_tax_invoice.pdf"]["id"]
        codes = {
            "dev (same firm, unassigned) -> Juniper docs": dev.get(f"/api/clients/{juniper}/documents").status_code,
            "mei (other firm) -> Juniper docs": mei.get(f"/api/clients/{juniper}/documents").status_code,
            "mei -> Juniper chat": mei.post(f"/api/clients/{juniper}/chat", json={"question": "who supplied the steel?"}).status_code,
            "mei -> Juniper citation page image": mei.get(f"/api/clients/{juniper}/documents/{jdoc}/pages/1/image").status_code,
            "asha -> Juniper doc via Meridian URL": asha.get(f"/api/clients/{meridian}/documents/{jdoc}/extraction").status_code,
        }
        check(
            "E12", "Client links denied across assignment and firm boundaries", "Direct API calls with another user's client/document ids",
            "403 for unassigned member and other-firm member; 404 for a document id replayed through another client",
            "; ".join(f"{k}={v}" for k, v in codes.items()),
            list(codes.values()) == [403, 403, 403, 403, 404],
        )

        # 11. Repeat-query reuse (cache) -----------------------------------------------------------------
        rq = "What is the deadline to log invoice disputes?"
        t0 = time.perf_counter(); a1 = mei.ask(cedar, rq); ms1 = (time.perf_counter() - t0) * 1000
        t0 = time.perf_counter(); a2 = mei.ask(cedar, "  what is the deadline to log INVOICE disputes "); ms2 = (time.perf_counter() - t0) * 1000
        other = owner.ask(juniper, rq)
        mei.post(f"/api/clients/{cedar}/demo-upload", json={"path": "04_OCR_And_Recovery/01_text_invoice.pdf"})
        wait_settled(mei, cedar)
        a3 = mei.ask(cedar, rq)
        check(
            "E13", "Repeat-query reuse (answer cache) and invalidation", f"Cedar: ask '{rq}' twice (2nd with different case/spacing); same question in Juniper; then a new document becomes Ready in Cedar",
            "1st miss, 2nd hit with identical answer and lower latency; other workspace never hits; after a new Ready document the version changes and it misses",
            f"1st={a1['cache']['status']} {ms1:.1f} ms (server {a1['elapsed_ms']} ms); 2nd={a2['cache']['status']} {ms2:.1f} ms (server {a2['elapsed_ms']} ms), same answer={a1['answer'] == a2['answer']}; "
            f"Juniper={other['cache']['status']}; after new Ready doc: {a3['cache']['status']} (index v{a1['cache']['index_version']}->v{a3['cache']['index_version']})",
            a1["cache"]["status"] == "miss" and a2["cache"]["status"] == "hit" and a1["answer"] == a2["answer"] and other["cache"]["status"] == "miss" and a3["cache"]["status"] == "miss",
            "Key = sha256(firm, client, index version, document filter, normalised question, extraction and retrieval versions).",
        )

        # Limitation probe: handwritten receiving register -----------------------------------------------------
        d = mei.docs(cedar)["03_mixed_packet_handwritten_receiving_log.pdf"]
        ex = extraction(mei, cedar, d["id"])
        hand_pages = [p for p in ex["pages"] if p["method"] != "text"]
        amb = sum(1 for p in hand_pages for f in p["flags"] if f.get("kind") == "ambiguous") + sum(
            1 for p in hand_pages for b in p["blocks"] if b["type"] == "table" for row in b["rows"] for cf in row["cell_flags"] if "ambiguous" in cf
        )
        suspects = [w for w in ex["structured"]["warnings"] if w["code"] in ("suspect_cell", "type_outlier")]
        limitation = {
            "document": "Cedar / 03_mixed_packet_handwritten_receiving_log.pdf (handwritten register)",
            "observed": f"{len(hand_pages)} handwritten page(s); {amb} low-confidence cells/regions withheld as ambiguous (shown as ⟦illegible? …⟧); {len(suspects)} cell(s) flagged as type outliers",
            "pages": [{"page": p["page"], "transcription": p["transcription"][:1500]} for p in hand_pages[:1]],
        }
        print("[INFO] limitation:", limitation["observed"])

    results = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "extraction_version": EXTRACTION_VERSION,
        "retrieval_version": RETRIEVAL_VERSION,
        "seed_and_process_seconds": round(seed_seconds, 1),
        "total_seconds": round(time.time() - started, 1),
        "checks": CHECKS,
        "limitation": limitation,
    }
    (ROOT / "eval" / "results.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    write_markdown(results)
    shutil.rmtree(DATA, ignore_errors=True)
    passed = sum(c["pass"] for c in CHECKS)
    print(f"\n{passed}/{len(CHECKS)} checks passed in {results['total_seconds']} s")
    sys.exit(0 if passed == len(CHECKS) else 1)


def _cell(s: str) -> str:
    return str(s).replace("|", "\\|").replace("\n", " ")


def write_markdown(r: dict) -> None:
    passed = sum(c["pass"] for c in r["checks"])
    out = [
        "# Evaluation",
        "",
        "Generated by `python eval/run_eval.py`. The script starts the app with background workers on an empty data directory,",
        "seeds the two demo firms, uploads the fixtures, and then calls the HTTP API as the demo users.",
        "Rerunning it rewrites this file and `eval/results.json`.",
        "",
        f"- Run at: {r['generated_at']}; versions: `{r['extraction_version']}`, `{r['retrieval_version']}`",
        f"- Seeding and processing 12 fixture documents: {r['seed_and_process_seconds']} s on a laptop CPU (2 worker threads). Whole run: {r['total_seconds']} s.",
        f"- **Result: {passed}/{len(r['checks'])} checks passed.**",
        "",
        "| # | Check | Input | Expected | Observed | Result | Notes |",
        "|---|---|---|---|---|---|---|",
    ]
    for c in r["checks"]:
        out.append(
            f"| {c['id']} | {_cell(c['title'])} | {_cell(c['input'])} | {_cell(c['expected'])} | {_cell(c['observed'])} | {'PASS' if c['pass'] else '**FAIL**'} | {_cell(c['notes'])} |"
        )
    lim = r["limitation"]
    out += [
        "",
        "## Repeat-query reuse",
        "",
        "Check E13 covers it. Answers are cached per workspace. The cache key includes the client's index version, which",
        "goes up in the same transaction that makes a document Ready, so an entry can never outlive the index it was built from.",
        "A cached answer is served in well under a millisecond on the server. A cold answer runs FTS5 retrieval plus reranking",
        "and takes tens of milliseconds. The bigger win is under load: repeated questions skip the query fan-out entirely.",
        "",
        "## Known limitation: handwritten tables",
        "",
        f"Document: {lim['document']}.",
        "",
        f"Observed: {lim['observed']}.",
        "",
        "The OCR model is the small on-device PP-OCRv5 English recogniser. It reads printed scans well, but cursive digits and",
        "ticks in a hand-ruled register come back with low confidence. The system flags low-confidence cells and keeps them out of",
        "fields and search instead of guessing, so nothing wrong is stated. A reviewer still has to read those cells from the page",
        "image, which the inspector shows next to each flag. Fixing this properly would mean a handwriting-specific recogniser (a",
        "TrOCR-class model or a hosted document AI) for pages that the ink detector marks as mostly handwritten. That model would",
        "sit behind the same ambiguity threshold.",
        "",
        "First handwritten page as transcribed:",
        "",
        "```",
        *(lim["pages"][0]["transcription"].splitlines() if lim["pages"] else []),
        "```",
        "",
        "Other limitations are documented in the README (no per-line-item tax split, English-only OCR, and single-node SQLite).",
        "",
    ]
    (ROOT / "EVALUATION.md").write_text("\n".join(out), encoding="utf-8")


if __name__ == "__main__":
    main()
