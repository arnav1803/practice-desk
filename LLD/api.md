# API contract

Base path: `/api`. All bodies are JSON unless marked multipart. Interactive OpenAPI is served at `/docs`.

**Authentication.** Send the session token either as the `pd_session` cookie (set by login and signup) or as
`Authorization: Bearer <token>`. Tokens are random 256-bit values; the server stores only their sha256.

**Errors.** `{"detail": "..."}` with these status codes:

| Code | Meaning |
|---|---|
| 401 | Not signed in |
| 403 | Signed in, but no access to this firm or client (unknown ids return 403 as well, so ids can't be probed) |
| 404 | Document not in *this* client workspace |
| 409 | Wrong state (e.g. asking about a document that is not Ready) |
| 413 | Batch too large |
| 422 | Validation error |

Status strings are always one of `Queued | Processing | Ready | Failed`.

## Auth and membership

| Method and path | Body | Response | Notes |
|---|---|---|---|
| `POST /auth/signup` | `{email, password (>=8), name, firm_name}` **or** `{email, password, name, invite_token}` | 201 `{user_id, firm_id, token}` | With `firm_name`: always creates a **new** firm, with the caller as owner. With an invite: the email must match the invite's email, otherwise 403 |
| `POST /auth/login` | `{email, password}` | `{user_id, token}` | |
| `POST /auth/logout` | none | `{ok}` | Deletes the session |
| `GET /me` | none | `{id, email, name, firms: [{id, name, role}], active_firm_id}` | |
| `POST /me/active-firm` | `{firm_id}` | `{active_firm_id}` | Caller must be a member |
| `GET /invites/{token}` | none | `{email, role, firm_name, accepted}` | |
| `POST /invites/{token}/accept` | none | `{firm_id}` | For an existing user; their email must match |

## Firm administration (`/firms/{firm_id}`)

| Method and path | Who | Body | Response |
|---|---|---|---|
| `GET /clients` | any member | none | `{role, clients: [{id, firm_id, name, created_at, documents: {status: count}}]}`. Accountants and client users see only their assigned clients |
| `POST /clients` | owner, admin | `{name}` | 201 `{id, firm_id, name}` |
| `GET /members` | owner, admin | none | `{members: [{id, email, name, role, assigned_clients: [client_id]}], invites: [{email, role, client_id, created_at, accepted_at}]}` |
| `POST /invites` | owner, admin | `{email, role: admin\|accountant\|client, client_id?}` | 201 `{invite_token, invite_url, email, role}` (the prototype returns the link; production would email it) |
| `POST /clients/{client_id}/assignments` | owner, admin | `{user_id}` | 201 `{ok}`. A client-role user can be assigned to only one client |
| `DELETE /clients/{client_id}/assignments/{user_id}` | owner, admin | none | `{ok}` |

## Documents (`/clients/{client_id}`)

Every route first runs the access check (see `access-control.md`).

### `POST /documents` (multipart)

Fields:

- `files` (repeatable)
- optional demo fields `fault_stage` (`extract|index`), `fault_times`, `slow_seconds`

Response: **202** if at least one file was accepted, else 400. It returns immediately; no extraction happens in the
request.

```json
{"batch_id": "bat_...", "results": [
  {"filename": "a.pdf", "accepted": true, "duplicate": false, "document_id": "doc_...", "job_id": "job_...", "status": "Queued", "sha256": "..."},
  {"filename": "a.pdf", "accepted": true, "duplicate": true, "document_id": "doc_<existing>", "status": "Ready", "message": "Identical bytes already uploaded as ..."},
  {"filename": "inv.pdf", "accepted": true, "duplicate": false, "document_id": "doc_...", "note": "Same filename as an existing document but different bytes: stored as a new document."},
  {"filename": "notes.txt", "accepted": false, "code": "unsupported_type", "error": "Unsupported file type. Accepted: PDF, PNG, JPEG (detected from file contents)."}
]}
```

Rejection codes: `unsupported_type`, `empty`, `too_large`, `workspace_full`. Problems found only once processing
starts (corrupt, encrypted, too many pages, too many megapixels) make the document `Failed` with
`failed_stage: "extraction"` and a readable `error`.

### Other document routes

| Method and path | Response |
|---|---|
| `POST /demo-upload` `{path, fault_stage?, fault_times?, slow_seconds?}` | Same as upload, using a bundled fixture (reviewer convenience) |
| `GET /documents` | `{client, index_version, limits, documents: [Document]}` |
| `GET /documents/{id}` | `{document: Document, job: {stage, status, attempts, max_attempts, last_error, run_after}, events: [{at, event, detail}]}` |
| `GET /documents/{id}/extraction` | `practice-desk/extraction@1` (below). 409 until extraction has run |
| `GET /documents/{id}/export.json` | The same, as a download |
| `GET /export.json` | Every extracted document in the workspace |
| `GET /documents/{id}/original` | The uploaded bytes |
| `GET /documents/{id}/pages/{n}/image?hl=x0,y0,x1,y1;...` | PNG of the upright page with the highlighted boxes (bbox fractions) |
| `GET /documents/{id}/pages/{n}/crop?bbox=x0,y0,x1,y1` | PNG crop of a region |
| `POST /documents/{id}/retry` | `{ok, status: "Queued"}`. Only for `Failed` documents (else 409). Resumes at the failed stage |
| `DELETE /documents/{id}` | `{ok}`. Not allowed for client users. Removes units and facts and bumps the index version |

`Document` fields: `id`, `filename`, `status`, `stage`, `failed_stage`, `error`, `sha256`, `size_bytes`, `mime`,
`page_count`, `doc_type`, `title`, `batch_id`, `created_at`, `updated_at`, `ready_at`, `warnings`.

### Extraction export (`practice-desk/extraction@1`)

```json
{
  "schema": "practice-desk/extraction@1",
  "document": {"id": "...", "filename": "...", "status": "Ready"},
  "extraction_version": "extract-v3",
  "coordinate_system": "bbox = [x0, y0, x1, y1] as fractions (0..1) of the upright page; page numbers are 1-based",
  "structured": {
    "doc_type": "invoice", "title": "...",
    "parties": [{"role": "seller|buyer|consignee|manufacturer|registrant", "name": "...", "gstin": "...",
                 "gstin_valid_format": true, "aliases": [], "sources": {"name": {"page": 1, "bbox": [], "anchor": "..."}}}],
    "invoice": {
      "vendor": {"value": "...", "gstin": "...", "source": {}},
      "bill_to": {"value": "...", "source": {}},
      "invoice_number": {"value": "NST-441", "source": {"page": 1, "bbox": [0.62, 0.11, 0.81, 0.12], "anchor": "Invoice No: NST-441"}},
      "date": {"value": "2026-03-14", "raw": "14 Mar 2026", "source": {}},
      "currency": {"value": "INR", "source": {}},
      "line_items": [{"description": "...", "quantity": 12, "unit_price": 450.0, "amount": 5400.0, "sku": null, "hsn": "7214",
                      "source": {"page": 1, "bbox": [], "anchor": "<row text>"}, "flags": []}],
      "subtotal": {"label": "Subtotal", "value": 95260.0, "source": {}},
      "taxes": [{"label": "IGST 18%", "value": 17146.8, "source": {}}],
      "charges": [], "total": {"label": "Amount due", "value": 112406.8, "source": {}},
      "page_subtotals": [], "rows_sum": 95260.0,
      "reconciliation": [{"check": "rows_vs_subtotal", "ok": true}, {"check": "components_vs_total", "ok": true}]
    },
    "registrations": [],
    "warnings": [{"code": "total_mismatch", "message": "...", "source": {}}],
    "pipeline": {"version": "extract-v3", "seconds": 0.03, "pages": 2, "ocr_pages": 0, "methods": {"1": "text", "2": "text"}}
  },
  "pages": [{"page": 1, "method": "text|hybrid|ocr", "rotation": 0, "width": 595, "height": 842, "unit": "pt|px",
             "transcription": "reading-order text; tables as | rows", "blocks": [], "flags": []}]
}
```

A value that is missing is `null`, never `0`. A field the extractor could not read confidently is left `null`, and a
`warnings[]` entry points at the region.

## Search and chat (`/clients/{client_id}`)

### `GET /search?q=&document_id=&limit=`

Response:

```text
{query, index_version, pending_documents, hits: [Hit]}
```

`Hit` fields:

```text
{unit_id, document_id, filename, title, doc_type, page, kind, text, section, context, bbox, score,
 signals: {bm25, coverage_line, coverage_context, answer_type_match}}
```

Searches Ready documents only.

### `POST /chat` with `{question, document_id?, use_cache?: true}`

Response:

```json
{
  "status": "answered|partial|not_found",
  "mode": "entity|amount|retrieval",
  "answer": "markdown with [n] citation markers",
  "citations": [{"n": 1, "document_id": "...", "filename": "...", "title": "...", "doc_type": "...", "page": 13,
                 "bbox": [0.08, 0.41, 0.92, 0.45], "anchor": "exact quoted text", "section": "13. Schedule C > 13.2 Operative requirement",
                 "context": "surrounding paragraph", "role": "answer|conflict|precedence|supporting|seller|manufacturer|gstin|...",
                 "open_url": "/api/clients/<cid>/documents/<did>/pages/13/image?hl=0.08,0.41,0.92,0.45"}],
  "pending_documents": ["file still processing.pdf"],
  "scope": {"firm_id": "...", "client_id": "...", "client_name": "...", "document_id": null},
  "cache": {"status": "hit|miss|bypass", "key": "<16 hex>", "index_version": 4},
  "elapsed_ms": 0.2
}
```

When there is no evidence, `answer` begins with exactly `Not found in the indexed documents.` and `citations` is
empty. Scoping to a document that is not Ready returns 409.

### Chat history

| Method and path | Response |
|---|---|
| `GET /chat` | `{client_id, messages: [{role, content, at}]}`. Per (client, user) |
| `DELETE /chat` | `{ok}` |

## Operations

| Method and path | Response |
|---|---|
| `GET /health` | `{ok, extraction_version, retrieval_version}` |
| `GET /ops/metrics` (signed in) | `{queue: {by_status: [{status, stage, count}], oldest_queued_age_seconds}, cache: {hits, misses, evictions, expired, entries}}`. Global counts only, no tenant data |
| `GET /demo/info`, `GET /demo/fixtures`, `GET /demo/fixtures/file?path=` | Demo account list and fixture browser (disable with `PD_SHOW_DEMO_ACCOUNTS=0`) |
