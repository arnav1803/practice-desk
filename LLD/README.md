# Practice Desk: Low-Level Design

| File | Contents |
|---|---|
| [api.md](api.md) | Every endpoint with request and response shapes, error codes, and the extraction export schema |
| [data-model.md](data-model.md) | ER diagram, tables, blob layout, what survives a restart |
| [access-control.md](access-control.md) | Roles, the per-request check flow, design choices, test coverage |
| [processing.md](processing.md) | Upload-to-search sequence diagram, job state machine, retry, deduplication, the fair-claim SQL, the answer cache |
| [extraction-and-citations.md](extraction-and-citations.md) | Routing per input type, layout and tables, field rules, index units, retrieval and answers, citation mapping |

## Module map

```text
app/
  main.py               app, lifespan (DB init, demo seed, OCR warm-up, worker pool), ops routes, static UI
  config.py             all settings (env PD_*), EXTRACTION_VERSION / RETRIEVAL_VERSION
  db.py                 schema, connections (WAL, foreign keys), BEGIN IMMEDIATE transactions
  security.py           scrypt password hashing, random tokens stored as sha256
  storage.py            magic-byte sniffing, content-addressed blobs, render cache
  worker.py             enqueue, firm-fair claim with leases, stage runner, retry and backoff, manual retry, recovery, metrics; `python -m app.worker` runs it as its own process
  seed.py               demo firms, users, assignments, fixture uploads
  api/
    deps.py             session -> user, firm role, client access, document lookup within a client
    auth.py             signup / login / logout / me / invites
    firms.py            clients, members, invites, assignments
    documents.py        upload, ingest (validate -> dedup -> store -> enqueue), status, extraction, export, page image, retry, delete
    chat.py             search, chat with cache, history
  extraction/
    model.py            Seg / PageInput, ExtractionError (permanent) vs TransientError
    pdf_text.py         text-layer words and styles, image coverage
    ocr.py              RapidOCR engine, orientation, ink and handwriting detection, illegible marks
    layout.py           rows, tables, XY-cut reading order, blocks, headings
    pipeline.py         per-page routing, run_extraction, page rendering
    structured.py       classification, parties, invoice fields, reconciliation, registrations
  search/
    text.py             tokenising, stemming, FTS query building
    indexer.py          units and facts, atomic publish, index version
    retrieve.py         scoped FTS5 and rerank, question types, support gate
    answer.py           entity answers, invoice amount answers, retrieval answers, conflicts, citations
    cache.py            versioned LRU+TTL answer cache
```
