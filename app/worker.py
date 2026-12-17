"""Background processing: a durable job queue in the database, drained by worker threads.

Job lifecycle (one job per document):
    queued(extract) -> running(extract) -> queued(index) -> running(index) -> succeeded
Document status shown to users: queued -> processing (stage = extraction | indexing) -> ready | failed.

Guarantees
  * Upload returns before any work: the API only inserts the document + job rows.
  * Claiming is atomic (single UPDATE ... WHERE status='queued' guarded by BEGIN IMMEDIATE) and takes a
    lease. A crashed worker's lease expires and the job is reclaimed; on startup, running jobs whose
    lease belongs to a previous process are requeued.
  * Each stage is idempotent: extraction replaces the document's pages/extraction rows; indexing swaps
    units atomically (see search/indexer.py). A retry after a partial write therefore never duplicates.
  * Retries: transient errors are retried with exponential backoff up to PD_MAX_ATTEMPTS per stage, then
    the job is marked failed with the failing stage. Permanent errors (corrupt/unsupported input) fail
    immediately. There is no infinite retry loop; a user can request a manual retry, which resumes at
    the failed stage (a successful extraction is not redone when only indexing failed).
  * Fairness: the claim query picks the oldest runnable job from the firm with the fewest running jobs,
    and a firm may hold at most ceil(threads/2) running jobs while other firms have queued work, so a
    firm uploading 50 scans cannot starve another firm's single invoice.
"""
from __future__ import annotations

import json
import logging
import math
import threading
import time
import traceback
import uuid

from .config import EXTRACTION_VERSION, get_settings
from .db import connect, now, transaction
from .extraction.model import ExtractionError, TransientError
from .extraction.pipeline import run_extraction
from .search.indexer import publish_document
from .storage import read_blob

log = logging.getLogger("practice_desk.worker")

PROCESS_ID = uuid.uuid4().hex[:12]


class SimulatedTransientError(TransientError):
    pass


def log_event(conn, job_id: str, document_id: str, event: str, detail: str | None = None) -> None:
    conn.execute("INSERT INTO job_events (job_id, document_id, at, event, detail) VALUES (?,?,?,?,?)", (job_id, document_id, now(), event, detail))


def enqueue(conn, document: dict, fault: dict | None = None) -> str:
    job_id = "job_" + uuid.uuid4().hex[:20]
    ts = now()
    conn.execute(
        "INSERT INTO jobs (id, document_id, firm_id, client_id, stage, status, attempts, max_attempts, run_after, fault, created_at, updated_at)"
        " VALUES (?,?,?,?, 'extract', 'queued', 0, ?, ?, ?, ?, ?)",
        (job_id, document["id"], document["firm_id"], document["client_id"], get_settings().max_attempts, ts, json.dumps(fault) if fault else None, ts, ts),
    )
    log_event(conn, job_id, document["id"], "queued", "extract")
    return job_id


def recover_on_startup() -> int:
    """Requeue jobs that were running in a previous process (crash/restart)."""
    with connect() as conn, transaction(conn):
        rows = conn.execute("SELECT id, document_id FROM jobs WHERE status='running' AND (worker_id IS NULL OR worker_id NOT LIKE ?)", (PROCESS_ID + "%",)).fetchall()
        for r in rows:
            conn.execute("UPDATE jobs SET status='queued', lease_until=NULL, worker_id=NULL, run_after=?, updated_at=? WHERE id=?", (now(), now(), r["id"]))
            log_event(conn, r["id"], r["document_id"], "requeued_after_restart")
        return len(rows)


def claim(worker_id: str) -> dict | None:
    settings = get_settings()
    cap = max(1, math.ceil(settings.worker_threads / 2))
    with connect() as conn, transaction(conn):
        ts = now()
        # Expired leases are reclaimable (worker died mid-job).
        conn.execute("UPDATE jobs SET status='queued', worker_id=NULL WHERE status='running' AND lease_until < ?", (ts,))
        row = conn.execute(
            """
            WITH running AS (SELECT firm_id, count(*) AS n FROM jobs WHERE status='running' GROUP BY firm_id),
                 waiting_firms AS (SELECT count(DISTINCT firm_id) AS n FROM jobs WHERE status='queued' AND run_after <= ?)
            SELECT j.* FROM jobs j LEFT JOIN running r ON r.firm_id = j.firm_id
            WHERE j.status='queued' AND j.run_after <= ?
              AND (COALESCE(r.n, 0) < ? OR (SELECT n FROM waiting_firms) <= 1)
            ORDER BY COALESCE(r.n, 0) ASC, j.created_at ASC
            LIMIT 1
            """,
            (ts, ts, cap),
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            "UPDATE jobs SET status='running', worker_id=?, lease_until=?, attempts=attempts+1, updated_at=? WHERE id=? AND status='queued'",
            (worker_id, ts + settings.lease_seconds, ts, row["id"]),
        )
        stage_label = "extraction" if row["stage"] == "extract" else "indexing"
        conn.execute("UPDATE documents SET status='processing', stage=?, updated_at=? WHERE id=?", (stage_label, ts, row["document_id"]))
        log_event(conn, row["id"], row["document_id"], "started", f"{row['stage']} attempt {row['attempts'] + 1}")
        job = dict(row)
        job["attempts"] += 1
        return job


def _maybe_inject_fault(job: dict) -> None:
    if not job.get("fault"):
        return
    fault = json.loads(job["fault"])
    if fault.get("slow_seconds") and job["stage"] == "extract":
        time.sleep(min(float(fault["slow_seconds"]), 60))
    if fault.get("stage") == job["stage"] and job["attempts"] <= int(fault.get("times", 1)):
        raise SimulatedTransientError(f"Simulated transient {job['stage']} failure (attempt {job['attempts']} of {job['max_attempts']})")


def _run_stage(job: dict) -> None:
    with connect() as conn:
        doc = dict(conn.execute("SELECT * FROM documents WHERE id=?", (job["document_id"],)).fetchone())
    _maybe_inject_fault(job)
    if job["stage"] == "extract":
        data = read_blob(doc["firm_id"], doc["client_id"], doc["sha256"])
        result = run_extraction(data, doc["mime"], doc["filename"])
        with connect() as conn, transaction(conn):
            conn.execute("DELETE FROM pages WHERE document_id=?", (doc["id"],))
            for p in result["pages"]:
                conn.execute(
                    "INSERT INTO pages (document_id, page_no, width, height, unit, method, rotation, text, layout_json) VALUES (?,?,?,?,?,?,?,?,?)",
                    (doc["id"], p["page_no"], p["width"], p["height"], p["unit"], p["method"], p["rotation"], p["text"], json.dumps({"blocks": p["blocks"], "flags": p["flags"]})),
                )
            conn.execute(
                "INSERT INTO extractions (document_id, version, result_json, created_at) VALUES (?,?,?,?) "
                "ON CONFLICT(document_id) DO UPDATE SET version=excluded.version, result_json=excluded.result_json, created_at=excluded.created_at",
                (doc["id"], EXTRACTION_VERSION, json.dumps(result["structured"]), now()),
            )
            conn.execute(
                "UPDATE documents SET page_count=?, doc_type=?, title=?, stage='indexing', updated_at=? WHERE id=?",
                (len(result["pages"]), result["structured"]["doc_type"], result["structured"]["title"], now(), doc["id"]),
            )
            conn.execute("UPDATE jobs SET stage='index', status='queued', attempts=0, lease_until=NULL, worker_id=NULL, run_after=?, last_error=NULL, updated_at=? WHERE id=?", (now(), now(), job["id"]))
            log_event(conn, job["id"], doc["id"], "extracted", f"{len(result['pages'])} pages, {result['structured']['pipeline']['ocr_pages']} OCR")
        return
    # index stage
    with connect() as conn:
        pages = []
        for r in conn.execute("SELECT * FROM pages WHERE document_id=? ORDER BY page_no", (doc["id"],)):
            layout = json.loads(r["layout_json"])
            pages.append({"page_no": r["page_no"], "blocks": layout["blocks"], "flags": layout["flags"]})
        ext = conn.execute("SELECT result_json FROM extractions WHERE document_id=?", (doc["id"],)).fetchone()
        if not pages or ext is None:
            raise TransientError("Extraction output missing; extraction must run first")
        structured = json.loads(ext["result_json"])
        version = publish_document(conn, doc, pages, structured)
        with transaction(conn):
            conn.execute("UPDATE jobs SET status='succeeded', lease_until=NULL, updated_at=? WHERE id=?", (now(), job["id"]))
            log_event(conn, job["id"], doc["id"], "ready", f"index version {version}")


def _fail(job: dict, exc: Exception, permanent: bool) -> None:
    settings = get_settings()
    stage_label = "extraction" if job["stage"] == "extract" else "indexing"
    msg = str(exc) or type(exc).__name__
    with connect() as conn, transaction(conn):
        if not permanent and job["attempts"] < job["max_attempts"]:
            delay = settings.backoff_base_seconds * (2 ** (job["attempts"] - 1))
            conn.execute(
                "UPDATE jobs SET status='queued', run_after=?, lease_until=NULL, worker_id=NULL, last_error=?, updated_at=? WHERE id=?",
                (now() + delay, msg, now(), job["id"]),
            )
            conn.execute("UPDATE documents SET status='queued', stage=?, error=?, updated_at=? WHERE id=?", (stage_label, f"Retrying after: {msg}", now(), job["document_id"]))
            log_event(conn, job["id"], job["document_id"], "retry_scheduled", f"{stage_label}: {msg}; next attempt in {delay:.0f}s")
        else:
            conn.execute("UPDATE jobs SET status='failed', lease_until=NULL, worker_id=NULL, last_error=?, updated_at=? WHERE id=?", (msg, now(), job["id"]))
            conn.execute(
                "UPDATE documents SET status='failed', stage=NULL, failed_stage=?, error=?, updated_at=? WHERE id=?",
                (stage_label, msg, now(), job["document_id"]),
            )
            log_event(conn, job["id"], job["document_id"], "failed", f"{stage_label}: {msg}" + (" (permanent)" if permanent else f" (after {job['attempts']} attempts)"))


def process_one(worker_id: str) -> bool:
    job = claim(worker_id)
    if job is None:
        return False
    try:
        _run_stage(job)
    except ExtractionError as exc:
        _fail(job, exc, permanent=True)
    except TransientError as exc:
        _fail(job, exc, permanent=False)
    except Exception as exc:  # unknown errors are treated as transient but still bounded by max_attempts
        log.error("job %s crashed: %s", job["id"], traceback.format_exc())
        _fail(job, exc, permanent=False)
    return True


def manual_retry(conn, document_id: str) -> bool:
    """Requeue a failed job at the stage that failed. Fault injection is cleared."""
    row = conn.execute("SELECT * FROM jobs WHERE document_id=?", (document_id,)).fetchone()
    if row is None or row["status"] != "failed":
        return False
    conn.execute(
        "UPDATE jobs SET status='queued', attempts=0, run_after=?, fault=NULL, last_error=NULL, updated_at=? WHERE id=?",
        (now(), now(), row["id"]),
    )
    stage_label = "extraction" if row["stage"] == "extract" else "indexing"
    conn.execute("UPDATE documents SET status='queued', stage=?, failed_stage=NULL, error=NULL, updated_at=? WHERE id=?", (stage_label, now(), document_id))
    log_event(conn, row["id"], document_id, "manual_retry", f"resume at {stage_label}")
    return True


def drain(max_jobs: int = 1000) -> int:
    """Synchronously process until the queue has nothing runnable now (tests / CLI)."""
    n = 0
    while n < max_jobs and process_one(f"{PROCESS_ID}-sync"):
        n += 1
    return n


class WorkerPool:
    def __init__(self, threads: int):
        self.threads = threads
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        recover_on_startup()
        for i in range(self.threads):
            t = threading.Thread(target=self._loop, args=(f"{PROCESS_ID}-w{i}",), daemon=True, name=f"pd-worker-{i}")
            t.start()
            self._threads.append(t)

    def _loop(self, worker_id: str) -> None:
        while not self._stop.is_set():
            try:
                worked = process_one(worker_id)
            except Exception:  # never let a worker thread die
                log.error("worker loop error: %s", traceback.format_exc())
                worked = False
            if not worked:
                self._stop.wait(0.5)

    def stop(self) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout=5)


def queue_metrics() -> dict:
    with connect() as conn:
        rows = conn.execute("SELECT status, stage, count(*) AS n, min(created_at) AS oldest FROM jobs GROUP BY status, stage").fetchall()
        per_firm = conn.execute("SELECT firm_id, status, count(*) AS n FROM jobs WHERE status IN ('queued','running') GROUP BY firm_id, status").fetchall()
    ts = now()
    out = {"by_status": [], "oldest_queued_age_seconds": None, "per_firm": [dict(r) for r in per_firm]}
    for r in rows:
        out["by_status"].append({"status": r["status"], "stage": r["stage"], "count": r["n"]})
        if r["status"] == "queued" and r["oldest"]:
            age = ts - r["oldest"]
            out["oldest_queued_age_seconds"] = max(out["oldest_queued_age_seconds"] or 0, round(age, 1))
    return out


def main() -> None:
    """Run the job workers as their own process: `python -m app.worker`.

    The API then runs with PD_START_WORKERS=0. On a small host the worker can be started at low CPU priority
    (`nice -n 19`), so OCR never starves request handling. The job queue lives in the shared SQLite
    database, and the answer cache is keyed by the index version stored there, so the two processes need
    no other coordination."""
    import signal

    from .config import get_settings
    from .db import init_db

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    init_db()
    try:
        from .extraction.ocr import warm_up

        warm_up()
        log.info("OCR engine warmed up")
    except Exception as exc:  # jobs that need OCR retry later
        log.warning("OCR warm-up failed: %s", exc)
    pool = WorkerPool(get_settings().worker_threads)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    pool.start()
    log.info("worker process started with %d thread(s)", pool.threads)
    while not stop.wait(1.0):
        pass
    pool.stop()


if __name__ == "__main__":
    main()
