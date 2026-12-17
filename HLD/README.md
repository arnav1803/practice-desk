# Practice Desk: High-Level Design

This document covers the prototype in this repo and the production shape it is meant to grow into. Each section
says which parts are **built** and which are **planned**.

## 1. System diagram and trust boundaries

```mermaid
flowchart LR
  subgraph Browser
    UI["Web UI (static/)"]
  end

  subgraph Edge["Edge / API tier (stateless)"]
    API["FastAPI app<br/>auth, tenancy checks,<br/>upload, search, chat"]
    AC{{"Access check<br/>user -> firm membership -> client assignment"}}
    CACHE[("Answer cache<br/>key = firm|client|index_version|doc|question|versions")]
  end

  subgraph Data["Data tier"]
    DB[("Metadata DB<br/>firms, members, clients,<br/>documents, jobs, chat")]
    IDX[("Search index<br/>units + FTS, partitioned by client scope")]
    BLOB[("Blob store<br/>blobs/&lt;firm&gt;/&lt;client&gt;/&lt;sha256&gt;")]
  end

  subgraph Workers["Processing tier"]
    Q["Job queue<br/>firm-fair claim, leases, backoff"]
    EX["Extract stage<br/>text layer / hybrid / OCR<br/>layout, tables, fields"]
    IX["Index stage<br/>units, facts, atomic publish"]
  end

  UI -- "session cookie / bearer" --> API
  API --> AC
  AC -->|"allowed: firm F, client C"| CACHE
  AC --> DB
  API -->|"store original"| BLOB
  API -->|"enqueue"| Q
  Q --> EX --> IX
  EX -->|"read original"| BLOB
  IX -->|"publish + bump index_version"| IDX
  API -->|"query scope = C, status = Ready"| IDX

  classDef boundary stroke-dasharray: 5 5;
```

```mermaid
flowchart TB
  subgraph FirmA["Firm A tenant (Ledgerline)"]
    direction LR
    subgraph CA1["Client: Juniper Transit"]
      a1["docs, blobs, index units,<br/>facts, chat, cache entries"]
    end
    subgraph CA2["Client: Meridian Venue Works"]
      a2["docs, blobs, index units,<br/>facts, chat, cache entries"]
    end
    subgraph CA3["Client: OCR Lab"]
      a3["..."]
    end
  end
  subgraph FirmB["Firm B tenant (Northstar)"]
    subgraph CB1["Client: Cedar Fulfilment"]
      b1["docs, blobs, index units,<br/>facts, chat, cache entries"]
    end
  end
  owner["Owner/admin of A: every client of A"] --> CA1 & CA2 & CA3
  asha["Accountant (assigned Juniper, Meridian)"] --> CA1 & CA2
  cu["Client user (Juniper only)"] --> CA1
  mei["Accountant of B"] --> CB1
```

**Two boundaries, both checked on the server for every request.**

1. **Firm boundary.** Every row that holds tenant data (`documents`, `jobs`, `units`, `facts`, `chat_messages`) carries
   `firm_id`. Blobs sit under `blobs/<firm>/<client>/`. A user reaches a firm only through `memberships`. Signup with
   a firm name always creates a **new** firm. The only way into an existing firm is an invite token, bound to the
   invited email address.
2. **Client boundary.** Every API path that touches documents is `/api/clients/{client_id}/...`, and the first
   dependency resolves the caller's access to that client:
   - owners and admins can open every client of their firm;
   - accountants and client users only clients they are assigned to.

   Document ids are looked up `WHERE id=? AND client_id=? AND firm_id=?`, so a document or citation id replayed
   through another workspace returns 404. Search runs an FTS `MATCH` that includes the client's scope token, then
   also filters `u.client_id = ? AND u.firm_id = ? AND d.status = 'ready'`, so a missed filter in one layer is caught
   by the other. Cache keys include firm and client.

Switching client does not carry chat context over. Every question is answered statelessly from that workspace's
index, and history is stored per (client, user).

## 2. Assumptions for production scale

| Quantity | Assumption | Notes |
|---|---|---|
| Accountants | 3,000 across ~300 firms (1 to 200 seats per firm) | "Thousands of accountants" |
| Client workspaces | ~30,000 (about 10 active clients per accountant) | Up to 50 documents each, as the brief requires |
| Uploads | 40 documents per client per month, 4 pages on average | 1.2M documents and 4.8M pages per month |
| Scanned share | 35% of pages need OCR | ~1.7M OCR pages per month |
| Seasonality | Peak day is 3x average (GST return dates, month end); peak hour is 15% of the day | Accounting load is bursty and deadline driven |
| Queries | 40 per accountant per working day | ~120k per day, peak ~10 per second |

### Measured unit costs (prototype, laptop CPU, one process)

| Work | Measured | Source |
|---|---|---|
| Text-layer PDF page (layout, tables, fields) | 5-20 ms | 24-page agreement in 0.12 s; 7-page register in 0.14 s |
| OCR page (150 DPI, PP-OCRv5 mobile, CPU) | 2.7-5 s | PNG invoice 2.7 s; timber scan 4.9 s per page |
| OCR page, rotated photo | ~12 s | Orientation probe plus a second full read |
| Answer, cold (FTS5 + rerank + compose) | 15-35 ms | `EVALUATION.md` E13 |
| Answer, cached | < 1 ms on the server | E13 |

## 3. Capacity plan

**OCR is the only expensive step, so it drives the plan.**

- Peak OCR pages per hour: 1.7M / 30 days x 3 (peak day) x 0.15 (peak hour) ≈ **25k pages/hour ≈ 7 pages/s**.
- At about 4 CPU-seconds per page: **~28 busy cores at peak**. Run 2x headroom, so about 56 vCPU on the OCR pool at
  peak and about 8 vCPU at the average rate. This is an autoscaled pool (spot or pre-emptible is fine, because jobs
  are leased and retried).
- A GPU OCR runtime cuts per-page time by 5-10x. It pays for itself once a pool stays above roughly 30 vCPU.
- Text pages: 3.1M a month at 20 ms is under 1 CPU-hour per day. They go in a separate fast lane so a text invoice
  never queues behind a 100-page scan.
- Queries: 10/s x 35 ms ≈ 0.35 cores. Two or three small API replicas cover availability. Query cost is not the
  bottleneck; index size and tenant isolation are.

**Storage per month**

| Item | Size | Notes |
|---|---|---|
| Originals | 1.7M x 150 KB + 3.1M x 30 KB ≈ **350 GB** | Object storage, about $8/month added per month at standard tiers |
| Extraction JSON and layout | ~10 KB per page ≈ 50 GB | Compressed in the database or object store |
| Search units | about 30 per page, ~0.5 KB with context ≈ 70 GB of index | Partitioned by firm |
| Page renders | Cache only, 7-day TTL | Rebuilt on demand from the original |

**Retention.** The 50-document workspace cap bounds index size per client (about 50 x 4 x 30 = 6k units). Search
stays a small per-client scan, whatever the total corpus size.

## 4. Scaling path from the prototype

| Concern | Prototype (built) | Production (planned) |
|---|---|---|
| Metadata and jobs | SQLite in WAL mode, one file | Postgres. Row-level security on `firm_id` as a second guard behind the application check |
| Queue | `jobs` table with leases, claimed with `BEGIN IMMEDIATE` | Same table pattern on Postgres (`FOR UPDATE SKIP LOCKED`), or SQS plus a firm-fair dispatcher. Lease and attempt semantics stay the same |
| Search | SQLite FTS5 per database, client scope token inside the MATCH | Postgres FTS partitioned by firm, or OpenSearch with `routing=client_id` and a filter alias per client. Optional embedding re-ranker on the top 50 |
| Blobs | Local disk, content-addressed, atomic rename | S3 or GCS under `firm/client/sha256` prefixes, with SSE-KMS and a per-firm key so offboarding a firm is crypto-shredding |
| Workers | Threads in the API process (`PD_WORKER_THREADS`) | Separate deployments: `extract-text` (fast lane), `extract-ocr` (autoscaled on backlog age), `index` |
| Cache | In-process LRU | Redis with the same key format. Entries die with the index version, so there is no invalidation fan-out |

## 5. Backlog and query signals

Built: `GET /api/ops/metrics` returns queue depth by status and stage, the age of the oldest queued job, and cache
hits, misses, evictions and expiries. `job_events` holds a timeline per document (started, retry_scheduled,
extracted, ready, failed, manual_retry).

| Signal | Why | Alert / scale trigger |
|---|---|---|
| Oldest queued job age, per lane | The user-visible "time to Ready" | Scale OCR when it exceeds 60 s; page someone when it exceeds 10 min |
| Queue depth by stage, and per firm | Spots one tenant flooding the queue | One firm holding more than 50% of the backlog for 15 min |
| Retry rate and failure rate by stage | Separates bad files (extraction, permanent) from infrastructure trouble (indexing, transient) | Transient failure rate above 5% |
| OCR seconds per page, p95 | Model or host regression | p95 above 8 s |
| Query latency p50/p95, cache hit ratio | Search health | p95 above 300 ms |
| "Not found" rate, and share of answers with conflicts | Retrieval quality drift after a model or version change | A change of more than 2x week on week |
| 403/404 rate per user | Probing of other tenants' ids | Sudden spikes |

## 6. OCR fairness

One firm uploading 500 scanned pages must not starve everyone else.

- **Built.** The claim query orders candidates by *how many jobs that firm is already running* (fewest first), then
  by age. When other firms are waiting, a firm can hold at most `ceil(threads / 2)` running jobs. A solo firm still
  uses every worker. Covered by `tests/test_pipeline.py::test_firm_fairness_in_claim_order`.
- **Planned.**
  - Weight fairness by **pages**, not jobs: split large scans into page tasks, then merge.
  - Give each firm a token bucket sized to its plan.
  - Keep text documents in their own lane, so OCR backlog never delays born-digital uploads.
  - Pre-flight cost estimates (page count, image coverage) at upload time let the UI show an honest ETA.

## 7. Dependency failures

| Dependency fails | Behaviour |
|---|---|
| OCR engine raises or times out | `TransientError`: retried with exponential backoff, at most 3 attempts per stage. The document shows `Queued, retrying after: ...` and then `Failed (extraction)` with the reason. The user can retry manually. |
| File is corrupt, encrypted or too large | `ExtractionError`: permanent. One attempt, then `Failed (extraction)` with a readable message. Other documents are unaffected. |
| Indexing fails (database busy, disk full) | Retried at the **index** stage only; OCR is not redone. Publishing is one transaction, so a failure leaves the previous index fully intact. |
| Worker process dies mid-job | The lease expires, and the job is requeued by the next claim or by `recover_on_startup()` on restart. Stages are idempotent (delete then insert), so a replay causes no duplicates. |
| Blob store unavailable | Uploads return 5xx before any database row is written (the blob is written first, inside the insert transaction). Queries keep working, because they only read the index. |
| Cache unavailable (Redis in production) | Fail open to compute. Never serve without the version check. |
| Metadata database unavailable | Everything returns 503. Nothing is served from elsewhere, because stale tenancy data is the one thing that must never be served. |

No external LLM is on the answer path. Answers are extractive and deterministic, so there is no model outage,
prompt-injection or hallucination mode to handle. Section 8 covers the trade-off.

## 8. Storage, indexing and cost trade-offs

- **Extractive answers over generative ones.** Every sentence in an answer is a quoted unit with a page and bbox, and
  "Not found" is a real outcome of the support gate rather than a model's judgement call.
  - Cost: answers are less fluent, and paraphrased questions depend on vocabulary overlap.
  - Production option: let an LLM *rephrase only* the selected evidence, with the cited units as its only context,
    and fall back to the extractive answer on any validation failure.
- **Sentence and row units with stored context, not fixed-size chunks.** Citations point at the exact sentence or
  table row, and the surrounding paragraph is shown as context.
  - Cost: about 2x index size from duplicated context. Under the 50-document cap that is cheap.
- **On-device OCR (RapidOCR / PP-OCRv5 mobile, ONNX on CPU), not a hosted document API.**
  - For: no per-page fees (hosted OCR costs about $1.5 per 1,000 pages, roughly $2.5k/month at the assumed volume),
    and documents never leave the tenant's region.
  - Against: weaker on cursive handwriting (see `EVALUATION.md`). The pipeline is pluggable per page, so hard pages
    could be routed to a stronger model.
- **Content-addressed blobs (sha256) per client.**
  - Gives deduplication and idempotent writes for free.
  - Deliberately **not** deduplicated across clients or firms: a shared blob would let one tenant's deletion or key
    rotation affect another.
- **Index version per client, bumped in the publish transaction.**
  - Gives cache invalidation that cannot be stale: old keys just become unreachable and age out by LRU and TTL.
  - Cost: any new Ready document cools the whole client's cache, which is fine at 50 documents per workspace.
