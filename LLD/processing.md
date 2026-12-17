# Processing: upload to search

## Upload-to-search sequence

```mermaid
sequenceDiagram
  autonumber
  actor U as Accountant
  participant API as API (FastAPI)
  participant DB as SQLite (documents, jobs, index)
  participant B as Blob store
  participant W as Worker thread
  participant X as Extractor (PyMuPDF / RapidOCR)

  U->>API: POST /clients/C/documents (files)
  API->>API: access check (firm, client)
  API->>API: sniff magic bytes, size limit, empty check
  API->>DB: BEGIN IMMEDIATE; SELECT documents WHERE client_id=C AND sha256=H
  alt same bytes already in C
    API-->>U: 202 {document_id: existing, duplicate: true}
  else new bytes
    API->>DB: count < 50 per workspace?
    API->>B: put blobs/F/C/H (temp file + rename)
    API->>DB: INSERT documents(status=queued) + jobs(stage=extract, status=queued); COMMIT
    API-->>U: 202 {document_id, status: Queued}
  end

  loop every 0.5 s per worker
    W->>DB: BEGIN IMMEDIATE; reclaim expired leases; pick a queued job (firm-fair); set running, lease, attempts+1
  end
  W->>B: read original
  W->>X: run_extraction(bytes) [per page: text / hybrid / ocr]
  alt ExtractionError (corrupt, encrypted, too many pages)
    W->>DB: job failed, document failed(failed_stage=extraction, error)
  else TransientError and attempts < 3
    W->>DB: job queued, run_after = now + base * 2^(attempt-1); document "Queued, retrying"
  else success
    W->>DB: TX: replace pages + extraction; job.stage=index, attempts=0, queued
  end
  W->>DB: claim index job
  W->>DB: TX: delete units/facts of doc, insert new units+FTS+facts, document ready, client_index_state.version += 1
  Note over DB: Readers see the old index or the new one, never a partial one

  U->>API: POST /clients/C/chat {question}
  API->>DB: version = client_index_state(C)
  API->>API: cache.get(sha256(F|C|version|doc|normalised q|versions))
  alt hit
    API-->>U: cached answer (cache: hit)
  else miss
    API->>DB: FTS MATCH scope:"cC" AND terms, join documents(status=ready)
    API->>API: rerank, support gate, compose with citations
    API->>DB: version unchanged? then cache.put
    API-->>U: answer + citations + pending_documents (cache: miss)
  end
```

## Job states

```mermaid
stateDiagram-v2
  [*] --> Queued: upload accepted (job stage=extract)
  Queued --> Processing: claimed (lease, attempts+1)
  Processing --> Queued: transient error and attempts < 3 (backoff)
  Processing --> Failed: ExtractionError (permanent) or attempts exhausted
  Processing --> Queued: extract OK, job stage=index (attempts reset)
  Processing --> Ready: index published atomically
  Processing --> Queued: lease expired or process restarted (recovery)
  Failed --> Queued: POST /retry (resumes at the failed stage, attempts reset, fault cleared)
  Ready --> [*]
```

| Document status | `stage` / `failed_stage` | Meaning shown to the user |
|---|---|---|
| Queued | `extraction` or `indexing` | Waiting. `error` holds "Retrying after: ..." during backoff |
| Processing | `extraction` or `indexing` | A worker holds the lease |
| Ready | none | In the client's index |
| Failed | `failed_stage = extraction` | The file itself is the problem (or OCR kept failing). Readable `error` |
| Failed | `failed_stage = indexing` | Infrastructure problem after a good extraction. Retry does not redo OCR |

## Retry rules

| Error class | Examples | Attempts | Backoff |
|---|---|---|---|
| `ExtractionError` (permanent) | Corrupt or truncated PDF with no recoverable content, encrypted PDF, more than `PD_MAX_PDF_PAGES` pages, image over `PD_MAX_IMAGE_MP` megapixels, blank document | 1 | none |
| `TransientError` | OCR page timeout or runtime error, database busy, simulated fault | `PD_MAX_ATTEMPTS` (3) **per stage** | `PD_BACKOFF_BASE_SECONDS * 2^(attempt-1)`: 2 s, 4 s |
| Unknown exception | Bugs | Treated as transient, so still bounded | as above |
| Worker death | Process killed mid-job | The lease (`PD_LEASE_SECONDS`) expires, or a restart triggers `recover_on_startup()` | immediate requeue |

**Safety of a replay.** Each stage is idempotent:

- Extract runs `DELETE pages` then inserts, and upserts the extraction.
- Index deletes the document's units, FTS rows and facts, then inserts them, in one transaction.

A retry or a duplicated claim therefore never creates duplicate search records. `tests/test_pipeline.py` checks that
unit and FTS counts are unchanged after a republish.

**Manual recovery.**

- `POST /documents/{id}/retry` works only on Failed documents.
- It resets attempts, clears fault injection, and resumes at the stage that failed. An indexing failure does not
  re-run OCR (checked by test and by eval E8).
- The event log records `manual_retry`.

## Deduplication rules

- **Key:** `(client_id, sha256(bytes))`. Identical bytes in the same workspace return the existing `document_id` and
  status, and nothing new is written (no blob, row, job or units).
- **Same filename, different bytes:** a new document. The response carries a `note` saying so.
- **Same bytes in another client or firm:** a separate document. Nothing is shared across tenant boundaries.
- **Different encodings of the same content** (PNG vs JPEG of the same page) are separate documents. The fixtures'
  README asks for exact-byte deduplication.

## Firm-fair claim (SQL)

```sql
WITH running AS (SELECT firm_id, count(*) AS n FROM jobs WHERE status='running' GROUP BY firm_id),
     waiting_firms AS (SELECT count(DISTINCT firm_id) AS n FROM jobs WHERE status='queued' AND run_after <= :now)
SELECT j.* FROM jobs j LEFT JOIN running r ON r.firm_id = j.firm_id
WHERE j.status='queued' AND j.run_after <= :now
  AND (COALESCE(r.n, 0) < :cap OR (SELECT n FROM waiting_firms) <= 1)   -- cap = ceil(threads/2)
ORDER BY COALESCE(r.n, 0) ASC, j.created_at ASC
LIMIT 1
```

This runs inside `BEGIN IMMEDIATE`, so two workers can't claim the same job.

## Answer cache

| Aspect | Rule |
|---|---|
| What is cached | The composed answer (text, citations, status) for one question in one scope |
| Key | `sha256(firm_id \| client_id \| index_version \| document_id or * \| normalised question \| EXTRACTION_VERSION \| RETRIEVAL_VERSION)`. Normalisation: lower-cased word tokens joined by single spaces, so case, spacing and punctuation do not matter |
| Limits | LRU with `PD_CACHE_MAX_ENTRIES` (512) entries and TTL `PD_CACHE_TTL_SECONDS` (900 s). Values are deep-copied in and out |
| Invalidation | Never explicit. A document becoming Ready, or being deleted, bumps `client_index_state.version` inside the publish transaction, so the old key is unreachable. A code change bumps the version constants |
| Race guard | The version is read before answering and re-read after. If it changed mid-query, the answer is returned but **not** cached (`cache.status = "bypass"`) |
| Scope | Firm and client are in the key, so nothing can cross tenants |
| Signals | `/api/ops/metrics` reports hits, misses, evictions and expiries. Every chat response carries `cache.status` |
