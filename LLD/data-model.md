# Data model

The prototype uses SQLite in WAL mode with foreign keys on; the full DDL is in `app/db.py`. Every table holding
tenant content carries **both** `firm_id` and `client_id`, so each query can filter on both.

```mermaid
erDiagram
  users ||--o{ sessions : has
  users ||--o{ memberships : has
  firms ||--o{ memberships : grants
  firms ||--o{ clients : owns
  firms ||--o{ invites : issues
  clients ||--o{ assignments : "assigned to"
  users ||--o{ assignments : "works on"
  clients ||--o{ documents : contains
  documents ||--|| jobs : "processed by"
  documents ||--o{ job_events : logs
  documents ||--o{ pages : has
  documents ||--o| extractions : has
  documents ||--o{ units : "indexed as"
  units ||--|| units_fts : "rowid"
  documents ||--o{ facts : yields
  clients ||--|| client_index_state : versions
  clients ||--o{ chat_messages : "history per user"

  memberships { text firm_id PK; text user_id PK; text role "owner|admin|accountant|client" }
  clients { text id PK; text firm_id; text name "unique per firm" }
  documents { text id PK; text firm_id; text client_id; text sha256 "unique per client"; text status "queued|processing|ready|failed"; text stage "extraction|indexing"; text failed_stage; text error }
  jobs { text id PK; text document_id "unique"; text firm_id; text stage "extract|index"; text status "queued|running|succeeded|failed"; int attempts; int max_attempts; real run_after; real lease_until; text fault }
  units { int id PK; text document_id; text client_id; text firm_id; int page_no; text kind; text text; text heading; text context; text bbox }
  units_fts { text text; text heading; text scope "c<client hex>" }
  facts { int id PK; text document_id; text client_id; text kind "party|registration|invoice"; text role; text name; text value; int page_no; text bbox }
  client_index_state { text client_id PK; int version }
```

## Tables

| Table | Purpose | Key rules |
|---|---|---|
| `users` | Accounts | Email is unique and lower-cased. Password hashed with scrypt (n=2^14, r=8, p=1, 16-byte salt) |
| `sessions` | Login sessions | `token_hash = sha256(token)`; `expires_at` defaults to now + 7 days |
| `firms` | Tenants | Signup with `firm_name` always creates one |
| `memberships` | User x firm role | `owner, admin` manage every client; `accountant, client` need assignments |
| `clients` | Client workspaces | `UNIQUE(firm_id, name)` |
| `assignments` | Who may open which client | A client-role user may be assigned to at most one client |
| `invites` | Email-bound join links | Store `token_hash` only; single use (`accepted_at`) |
| `documents` | One uploaded file | `UNIQUE(client_id, sha256)` deduplicates exact bytes within a workspace. The same filename with different bytes is a new row |
| `jobs` | One job per document, extract then index | Lease, attempts and backoff. `fault` holds demo fault injection |
| `job_events` | Audit timeline per document | started, retry_scheduled, extracted, ready, failed, manual_retry, requeued_after_restart |
| `pages` | Per-page transcription and layout | `layout_json` = blocks (heading, paragraph, lines, table, annotation) with bboxes, plus flags |
| `extractions` | Structured result (fields, parties, warnings) | Tagged with `EXTRACTION_VERSION` |
| `units` + `units_fts` | Search units: sentence, table row, key-value line, annotation, heading | FTS5 `porter unicode61`; `scope` column = `c<client hex>` |
| `facts` | Parties, GST registrations and invoice headers, for entity questions | Rebuilt with the units in the same publish |
| `client_index_state` | Monotonic `version` per client | Bumped in the same transaction that makes a document Ready or deletes one. Part of the cache key |
| `chat_messages` | History per (client, user) | Never read back into answers (answers are stateless) |

## Blob layout

Originals are stored at:

```text
<PD_DATA_DIR>/blobs/<firm_id>/<client_id>/<sha256>
```

They are written to a temp file and then renamed with `os.replace`, so a crash never leaves a half-written blob.
Page renders are cached at:

```text
<PD_DATA_DIR>/renders/<document_id>/p<page>_<dpi>.png
```

## What survives a restart

| Survives | Does not survive |
|---|---|
| Database (users, firms, documents, jobs, index, chat) and blobs, all on disk in `PD_DATA_DIR` | The answer cache (in-process). It refills on demand, and the version check means a fresh cache is never wrong |
| Jobs that were `running` are requeued by `recover_on_startup()`; expired leases are reclaimed by any claim | The OCR model in memory (reloaded at start, about 1 s) |
