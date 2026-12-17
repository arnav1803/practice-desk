# Practice Desk

Document intelligence for accounting practices. Firms upload client invoices, registrations, notices and agreements.
Practice Desk then:

- transcribes every page in reading order, including scans and handwriting;
- extracts invoice fields, with a page-and-region source for each value;
- reconciles totals without "fixing" them;
- answers questions with citations that open the exact highlighted region.

Each firm is a tenant and each client is a sealed workspace. Both boundaries are enforced on the server.

- **Live demo:** <https://practice-desk-three.vercel.app>. Demo logins are listed on the sign-in page (password
  `demo-pass-2026`). The UI is on Vercel and the API on an Oracle Cloud Always Free VM; see [Deploy](#deploy).
- **Repository:** <https://github.com/arnav1803/practice-desk>
- **Commit:** [`6b7aaf0d26ff539aab1a1f7706ba220931734bc5`](https://github.com/arnav1803/practice-desk/commit/6b7aaf0d26ff539aab1a1f7706ba220931734bc5) (code reviewed and deployed; later commits only touch this README)
- **Docs:** [HLD/](HLD/README.md) · [LLD/](LLD/README.md) · [API contract](LLD/api.md) · [Evaluation](EVALUATION.md)

## Quick start

```bash
python -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
PD_SEED_DEMO=1 uvicorn app.main:app --port 8000   # Windows PowerShell: $env:PD_SEED_DEMO=1; uvicorn app.main:app --port 8000
```

Open <http://localhost:8000>.

- The first start may download the PP-OCRv5 English recognition model (a few MB) and processes the 12 seeded fixture
  files in about 40 seconds.
- Requires Python 3.11 or newer. No GPU, external service or API key is needed.

With Docker:

```bash
docker build -t practice-desk .
docker run -p 7860:7860 -v pd-data:/data practice-desk
```

### Demo accounts (password `demo-pass-2026`)

| Email | Firm | Role | Can open |
|---|---|---|---|
| `owner@ledgerline.demo` | Ledgerline Associates | owner | Juniper Transit, Meridian Venue Works, OCR Lab |
| `asha@ledgerline.demo` | Ledgerline Associates | accountant | Juniper, Meridian, OCR Lab |
| `ravi@ledgerline.demo` | Ledgerline Associates | accountant | Meridian only |
| `dev@ledgerline.demo` | Ledgerline Associates | accountant | nothing (unassigned) |
| `client@junipertransit.demo` | Ledgerline Associates | client user | Juniper only (upload and chat) |
| `owner@northstar.demo` | Northstar Tax Co | owner | Cedar Fulfilment |
| `mei@northstar.demo` | Northstar Tax Co | accountant | Cedar Fulfilment |

The sign-in page lists them. You can also sign up as a solo accountant: that creates a new one-person firm, which
can never see the demo firms.

## Demo walkthrough

1. **Text vs scanned invoice.** Sign in as `owner@ledgerline.demo`, open **Juniper Transit**, then open each document
   in the inspector.
   - `01_steel_tax_invoice.pdf` (text layer): 30 line items, and the totals reconcile.
   - `02_timber_handwritten_scan.pdf` (OCR): the inspector reports a 75.00 total mismatch and keeps the printed
     total. The handwritten "Recheck freight - hold for review" is shown as an annotation, not as data.
   - Click any field's source to see the highlighted region.
2. **Clause in a long agreement, and an unanswerable question.** Sign in as `mei@northstar.demo`, open **Cedar
   Fulfilment**, then **Ask**.
   - *"What is the deadline for a remedy request on a delayed temperature-controlled shipment?"* returns **14 calendar
     days**, cited to p.13 §13.2. The conflicting general 30-day rule (p.1) is shown with its own citation, along
     with the sentence saying which rule overrides.
   - *"What late payment interest rate applies?"* returns *Not found in the indexed documents.*
3. **Upload while querying, duplicate, bad file.** Open **OCR Lab**, then expand **Reviewer tools** under the upload box.
   - Set "slow extraction by 10 s", upload `timber_invoice_handwritten_rotated.jpg`, and ask a question at once. The answer comes
     from the Ready documents and lists the pending file.
   - Upload `03_scanned_invoice.png` again: it returns the same document id, marked duplicate.
   - Upload `corrupted_invoice_expected_failure.pdf`: it fails at *extraction* with a reason, and nothing else is
     blocked.
   - Set "Simulate transient failure in indexing for 5 attempts" and upload a file. Watch the bounded retries end in
     Failed, then press **Retry**.
4. **Evaluation:** run `python eval/run_eval.py`, or read [EVALUATION.md](EVALUATION.md).
5. **Two firms, more than two clients.**
   - As `asha@ledgerline.demo`, ask *"Who supplied the steel, who manufactured it, and what is the manufacturer's
     GSTIN?"* in **Juniper** and then in **Meridian**.
     - Juniper: Northforge Steelworks, which is both seller and manufacturer.
     - Meridian: seller Rivetlane Metals Distribution; manufacturer Arcbeam; GSTIN 05DEMOX0105A1ZX, from the scanned
       registration and not from the distributor.
   - Copy a Juniper document link and open it as `dev@ledgerline.demo` (unassigned) or `mei@northstar.demo` (other
     firm): both get 403.
   - Start a slow upload in Northstar's Cedar while Ledgerline keeps querying Juniper.

## What it does

| Requirement | How |
|---|---|
| Firms and client workspaces | Signup with a firm name always creates a new firm. Owners and admins create clients, invite people (invites are bound to an email) and assign accountants. Client users get one workspace. |
| Server-side boundaries | Every document route sits under `/api/clients/{id}` and runs a membership and assignment check. Documents are fetched by `(id, client, firm)`. FTS matching is partitioned by a client scope token, and the SQL filter is applied again. Cache keys contain firm and client. See [LLD/access-control.md](LLD/access-control.md). |
| Inputs | PDF, PNG and JPEG, detected from file contents. Batches of up to 20 files and up to 50 documents per workspace. Rejections are clear (`unsupported_type`, `empty`, `too_large`, `workspace_full`). Unreadable files fail at extraction with a reason. |
| Transcription | Page by page in reading order (XY-cut), with tables kept as rows and columns. Text layer when present, OCR for scans, hybrid for pasted images. Rotation is detected. Handwriting is split out as annotations. Illegible regions are flagged with a bbox and never guessed. |
| Invoice fields | Vendor, bill-to, number, date, currency, line items (description, qty, unit price, amount, SKU, HSN) and total. Missing values are `null`. Mismatches are reported with the arithmetic shown, and printed values are kept. Every value has `{page, bbox, anchor}`. JSON export per document and per workspace. |
| Background processing | Upload returns a document id at once. Jobs move Queued → Processing (extraction / indexing) → Ready or Failed, with the stage shown. The index is published atomically, so old documents stay searchable and a partial index is never served. Deduplication by `(client, sha256)`. Bounded retries with backoff, resume at the failed stage, firm-fair workers, and recovery after a crash. |
| Search and chat | Ready documents only, in the authorised workspace. Scope is one document or all of them. Seller, bill-to, manufacturer and GST registrant are kept separate. Conflicts are shown with citations. Missing evidence gives "Not found in the indexed documents." Citations open the page with the passage highlighted. |
| Repeat-query reuse | Versioned answer cache, keyed by firm, client, index version, document filter, normalised question and code versions. LRU 512 entries with a 15-minute TTL. A new Ready document bumps the version, so cached answers are never stale. See [LLD/processing.md](LLD/processing.md#answer-cache). |

## Limits

All limits are configurable; see [`.env.example`](.env.example).

| Limit | Default | When exceeded |
|---|---|---|
| File size | 25 MB | Rejected at upload (`too_large`) |
| Files per upload batch | 20 | 413 |
| Documents per client workspace | 50 | Rejected (`workspace_full`) |
| Pages per PDF | 100 | Failed (extraction) |
| Image size | 40 megapixels | Failed (extraction) |
| File types | PDF, PNG, JPEG, by magic bytes, not by extension | Rejected (`unsupported_type`) |
| Encrypted PDFs | Not supported | Failed (extraction) |
| Attempts per stage | 3, with backoff of 2 s then 4 s | Failed. Manual retry available |
| OCR page timeout | 120 s | Counts as a transient failure |

## Persistence, retries and restarts

- **On disk, in `PD_DATA_DIR`:** the SQLite database (WAL) holding users, firms, documents, jobs, the search index and
  chat history; original files under `blobs/<firm>/<client>/<sha256>`; and cached page renders.
- **Survives a restart:**
  - Everything above.
  - Jobs that were running when the process stopped are requeued at startup, and expired leases are reclaimed.
  - Stages are idempotent (delete then insert inside a transaction), so a replay creates no duplicates.
- **Lost on restart:** the in-memory answer cache. It is rebuilt on demand, and the version check keeps it correct.
- **Permanent vs transient failures:**
  - Permanent errors (corrupt or encrypted file, limits exceeded) fail after one attempt.
  - Transient errors (OCR failure or timeout, database busy) get at most 3 attempts per stage.
  - `POST /documents/{id}/retry` resumes at the failed stage. An indexing failure does not re-run OCR.

## Tests and evaluation

```bash
pip install -r requirements-dev.txt
pytest -m "not slow"     # 38 fast tests, about 15 s
pytest                   # plus end-to-end tests on the real fixtures with OCR, about 45 s
python eval/run_eval.py  # 13 checks through the HTTP API; rewrites EVALUATION.md and eval/results.json
```

| Test file | Covers |
|---|---|
| `tests/test_access.py` | Tenant and client isolation |
| `tests/test_pipeline.py` | Upload validation, deduplication, job states, retry and exhaustion, manual retry, restart recovery, firm fairness, no duplicate units after a retry |
| `tests/test_extraction.py` | Synthetic invoices in a layout unlike the fixtures: fields, null vs zero, mismatch, missing total, OCR of a rendered scan, corrupt inputs |
| `tests/test_search.py` | Buried clause in an 18-page agreement, "Not found", Ready-only search, cache hit, scope and invalidation, role separation |
| `tests/test_fixtures_e2e.py` | The demo answers on the provided fixtures |

## Configuration

Settings are read from `PD_*` environment variables; [`.env.example`](.env.example) lists every one with its default.
The ones most likely to change:

| Variable | Purpose |
|---|---|
| `PD_DATA_DIR` | Where the database and blobs live. Mount a volume here. |
| `PD_WORKER_THREADS` | Concurrent processing jobs |
| `PD_SEED_DEMO` | Create the demo firms on first start |
| `PD_ALLOW_FAULT_INJECTION` | Allow the reviewer fault tools. Turn this off outside demos. |
| `PD_COOKIE_SECURE` | Set to 1 behind HTTPS |

## Deploy

The included `Dockerfile` serves on port 7860 and downloads the OCR models at build time. It runs on any container
host with **at least 2 GB of RAM** (the OCR runtime needs about 600 MB, so 512 MB free tiers are too small).

The live demo is split in two:

```mermaid
flowchart LR
  B[Browser] -->|"/, /static/*"| V[Vercel: static UI]
  B -->|"/api/*"| V
  V -->|"rewrite /api/* (HTTPS)"| C[Caddy :443 on Oracle Cloud VM]
  C --> A[app container: API]
  A --> D[(volume /data: SQLite, blobs, renders)]
  W[worker container: extraction + indexing, nice 19] --> D
```

- **Frontend on Vercel.** The project root is `static/`. [`static/vercel.json`](static/vercel.json) serves the UI
  and rewrites `/api/*` to the backend. The browser therefore talks to a single origin: the session cookie stays
  first-party, and page images and downloads work without CORS. API responses carry `Cache-Control: no-store` (page
  images carry `private`), so the Vercel edge never caches one user's data for another.
- **Backend on Oracle Cloud Always Free.** The demo runs on a `VM.Standard.E2.1.Micro` (AMD, 1/8 OCPU, 1 GB RAM plus
  a 4 GB swap file) with Ubuntu 24.04 Minimal, using [`deploy/oracle/`](deploy/oracle/). Docker Compose runs three
  containers:
  - **caddy** gets a Let's Encrypt certificate.
  - **app** serves the API, with `PD_START_WORKERS=0`.
  - **worker** runs `python -m app.worker` at `nice 19`.

  OCR at the lowest CPU priority keeps the API responsive on a very small machine. The two containers share the
  `pd-data` volume, which holds the SQLite database (in WAL mode), the blobs and the page renders. It survives
  restarts and redeploys.
- **Speed on the demo VM.** Text PDFs are ready in seconds. Scanned pages take about 20 s each (three scans measured
  at about 60 s in total), against 3–5 s on a laptop, because the Micro VM has 1/8 of a core with bursting. API
  requests stay at about 0.15–0.3 s through Vercel while OCR runs. The same files run unchanged on a larger VM (for example the
  free Ampere A1 shape, when Oracle has capacity): set `PD_WORKER_THREADS` to the core count.

```bash
# on the VM, from the unpacked repository
sudo bash deploy/oracle/setup-vm.sh                 # Docker, and opens 80/443 in the VM's iptables
cp deploy/oracle/env.example deploy/oracle/.env     # set PD_DOMAIN, e.g. <ip-with-dashes>.sslip.io
cd deploy/oracle && docker compose up -d --build

# on your machine: point the rewrite at the backend, then deploy the UI
#   static/vercel.json: "destination": "https://<PD_DOMAIN>/api/:path*"
cd static && vercel deploy --prod
```

The instance also needs ingress for TCP 80 and 443. The demo uses a network security group with those rules, so other
instances in the subnet are unaffected.

The backend also serves the UI itself at `https://<PD_DOMAIN>/`, which is useful for checking it without Vercel.

## Tools, libraries and services used

| Tool | Used for |
|---|---|
| [FastAPI](https://fastapi.tiangolo.com/) / Starlette / Uvicorn / Pydantic | HTTP API and validation |
| SQLite (stdlib `sqlite3`) with **FTS5** | Metadata, job queue and full-text index (BM25) |
| [PyMuPDF](https://pymupdf.readthedocs.io/) | PDF text layer with coordinates, image detection, page rendering |
| [RapidOCR](https://github.com/RapidAI/RapidOCR) with PaddleOCR **PP-OCRv5** English models on **ONNX Runtime** (CPU) | OCR text detection, orientation and recognition. Runs locally; no document leaves the server |
| Pillow, NumPy | Image handling, ink and handwriting colour analysis, highlight rendering |
| pytest, httpx | Tests |

- **No hosted AI or OCR APIs.** No LLM is called at runtime. Answers are extractive: every sentence is quoted from a
  cited unit.
- **AI assistance:** this project was built with Claude Code (Anthropic) as a coding assistant, for design, code,
  tests and documentation. The behaviour was checked by running the test suite and the evaluation, and by reading
  the outputs.
- **Fixtures** in `fixtures/` are the fictional samples supplied with the assignment.

## Known limitations

- **Handwritten tables.** The small on-device OCR model reads cursive cells poorly. Those cells are flagged and
  withheld rather than guessed (see [EVALUATION.md](EVALUATION.md)).
- **Paraphrase.** Retrieval is lexical, with stemming and IDF coverage. A question whose wording shares no terms with
  the document may get "Not found". An embedding re-ranker is the planned fix ([HLD §8](HLD/README.md)).
- **Tax.** Per-line-item tax splits (CGST/SGST per row) are not modelled. Taxes are read as invoice-level lines.
- **Language.** OCR is configured for English only.
- **Single node.** SQLite on one node and in-process workers. The production path is in [HLD §4](HLD/README.md).
- **Invites.** The invite link is shown to the admin instead of being emailed.
