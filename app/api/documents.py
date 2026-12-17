"""Upload, status, inspection, exports and evidence images for one client workspace."""
from __future__ import annotations

import io
import json
import sqlite3
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import JSONResponse, Response
from PIL import Image, ImageDraw
from pydantic import BaseModel

from ..config import get_settings
from ..db import new_id, now, transaction
from ..extraction.model import ExtractionError
from ..extraction.pipeline import render_page_image
from ..search.indexer import remove_document_from_index
from ..storage import SUPPORTED, put_blob, read_blob, render_cache_path, sha256_bytes, sniff_mime
from ..worker import enqueue, manual_retry
from .deps import ClientAccess, get_db, require_client, require_document

router = APIRouter(prefix="/api/clients/{client_id}", tags=["documents"])

PUBLIC_STATUS = {"queued": "Queued", "processing": "Processing", "ready": "Ready", "failed": "Failed"}


def _doc_public(row: dict, warnings: int | None = None) -> dict:
    return {
        "id": row["id"],
        "filename": row["filename"],
        "status": PUBLIC_STATUS.get(row["status"], row["status"]),
        "stage": row["stage"],
        "failed_stage": row["failed_stage"],
        "error": row["error"],
        "sha256": row["sha256"],
        "size_bytes": row["size_bytes"],
        "mime": row["mime"],
        "page_count": row["page_count"],
        "doc_type": row["doc_type"],
        "title": row["title"],
        "batch_id": row["batch_id"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "ready_at": row["ready_at"],
        "warnings": warnings,
    }


async def _read_limited(f: UploadFile, limit: int) -> bytes:
    chunks, size = [], 0
    while True:
        chunk = await f.read(1024 * 1024)
        if not chunk:
            break
        size += len(chunk)
        if size > limit:
            raise ValueError("too_large")
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/documents", status_code=202)
async def upload(
    files: list[UploadFile] = File(...),
    fault_stage: str | None = Form(default=None, description="Demo only: 'extract' or 'index' to simulate a transient failure"),
    fault_times: int = Form(default=1),
    slow_seconds: float = Form(default=0),
    access: ClientAccess = Depends(require_client),
    conn: sqlite3.Connection = Depends(get_db),
):
    settings = get_settings()
    if len(files) > settings.max_files_per_batch:
        raise HTTPException(413, f"At most {settings.max_files_per_batch} files per batch")
    fault = None
    if fault_stage or slow_seconds:
        if not settings.allow_fault_injection:
            raise HTTPException(403, "Fault injection is disabled on this deployment")
        if fault_stage and fault_stage not in ("extract", "index"):
            raise HTTPException(422, "fault_stage must be 'extract' or 'index'")
        fault = {"stage": fault_stage, "times": max(1, min(fault_times, 10)), "slow_seconds": max(0.0, min(slow_seconds, 60.0))}
    batch_id = "bat_" + uuid.uuid4().hex[:16]
    results = []
    for f in files:
        name = (f.filename or "upload").replace("\\", "/").split("/")[-1][:200]
        try:
            data = await _read_limited(f, settings.max_upload_bytes)
        except ValueError:
            results.append({"filename": name, "accepted": False, "error": f"File exceeds {settings.max_upload_bytes // (1024 * 1024)} MB limit", "code": "too_large"})
            continue
        results.append(ingest_file(conn, access.firm_id, access.client_id, name, data, batch_id, fault))
    code = 202 if any(r.get("accepted") for r in results) else 400
    return JSONResponse({"batch_id": batch_id, "results": results}, status_code=code)


def ingest_file(conn: sqlite3.Connection, firm_id: str, client_id: str, name: str, data: bytes, batch_id: str | None = None, fault: dict | None = None) -> dict:
    """Validate, deduplicate, store and enqueue one file. Returns immediately (no extraction here)."""
    settings = get_settings()
    if len(data) > settings.max_upload_bytes:
        return {"filename": name, "accepted": False, "error": f"File exceeds {settings.max_upload_bytes // (1024 * 1024)} MB limit", "code": "too_large"}
    if not data:
        return {"filename": name, "accepted": False, "error": "Empty file", "code": "empty"}
    mime = sniff_mime(data[:2048])
    if mime not in SUPPORTED:
        return {"filename": name, "accepted": False, "error": "Unsupported file type. Accepted: PDF, PNG, JPEG (detected from file contents).", "code": "unsupported_type"}
    digest = sha256_bytes(data)
    with transaction(conn):
        existing = conn.execute("SELECT * FROM documents WHERE client_id=? AND sha256=?", (client_id, digest)).fetchone()
        if existing:
            return {
                "filename": name, "accepted": True, "duplicate": True, "document_id": existing["id"], "status": PUBLIC_STATUS[existing["status"]],
                "message": f"Identical bytes already uploaded as '{existing['filename']}'; no new document or search records were created.",
            }
        count = conn.execute("SELECT count(*) FROM documents WHERE client_id=?", (client_id,)).fetchone()[0]
        if count >= settings.max_docs_per_client:
            return {"filename": name, "accepted": False, "error": f"Workspace limit of {settings.max_docs_per_client} documents reached", "code": "workspace_full"}
        same_name = conn.execute("SELECT id FROM documents WHERE client_id=? AND filename=?", (client_id, name)).fetchone()
        put_blob(firm_id, client_id, digest, data)
        doc_id = new_id("doc")
        ts = now()
        conn.execute(
            "INSERT INTO documents (id, firm_id, client_id, filename, sha256, size_bytes, mime, status, stage, batch_id, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?, 'queued', 'extraction', ?, ?, ?)",
            (doc_id, firm_id, client_id, name, digest, len(data), mime, batch_id, ts, ts),
        )
        job_id = enqueue(conn, {"id": doc_id, "firm_id": firm_id, "client_id": client_id}, fault)
    res = {"filename": name, "accepted": True, "duplicate": False, "document_id": doc_id, "job_id": job_id, "status": "Queued", "sha256": digest}
    if same_name:
        res["note"] = "Same filename as an existing document but different bytes: stored as a new document."
    return res


FIXTURE_DIR = Path(__file__).resolve().parents[2] / "fixtures"


def _fixture_path(rel: str):
    p = (FIXTURE_DIR / rel).resolve()
    if FIXTURE_DIR.resolve() not in p.parents or not p.is_file():
        raise HTTPException(404, "Fixture not found")
    return p


class FixtureBody(BaseModel):
    path: str
    fault_stage: str | None = None
    fault_times: int = 1
    slow_seconds: float = 0


@router.post("/demo-upload", status_code=202)
def demo_upload(body: FixtureBody, access: ClientAccess = Depends(require_client), conn: sqlite3.Connection = Depends(get_db)):
    """Reviewer convenience: upload one of the bundled demo fixtures through the normal ingest path."""
    p = _fixture_path(body.path)
    fault = None
    if body.fault_stage or body.slow_seconds:
        if not get_settings().allow_fault_injection:
            raise HTTPException(403, "Fault injection is disabled on this deployment")
        fault = {"stage": body.fault_stage, "times": max(1, min(body.fault_times, 10)), "slow_seconds": max(0.0, min(body.slow_seconds, 60.0))}
    return {"results": [ingest_file(conn, access.firm_id, access.client_id, p.name, p.read_bytes(), "bat_" + uuid.uuid4().hex[:16], fault)]}


@router.get("/documents")
def list_documents(access: ClientAccess = Depends(require_client), conn: sqlite3.Connection = Depends(get_db)):
    rows = conn.execute("SELECT * FROM documents WHERE client_id=? AND firm_id=? ORDER BY created_at DESC", (access.client_id, access.firm_id)).fetchall()
    ext = {
        r["document_id"]: len(json.loads(r["result_json"]).get("warnings", []))
        for r in conn.execute("SELECT e.document_id, e.result_json FROM extractions e JOIN documents d ON d.id=e.document_id WHERE d.client_id=?", (access.client_id,))
    }
    version = conn.execute("SELECT version FROM client_index_state WHERE client_id=?", (access.client_id,)).fetchone()
    return {
        "client": {"id": access.client_id, "name": access.client["name"], "firm_id": access.firm_id},
        "index_version": version["version"] if version else 0,
        "limits": {"max_documents": get_settings().max_docs_per_client, "max_upload_mb": get_settings().max_upload_bytes // (1024 * 1024), "max_pdf_pages": get_settings().max_pdf_pages},
        "documents": [_doc_public(dict(r), ext.get(r["id"])) for r in rows],
    }


@router.get("/documents/{document_id}")
def document_detail(document_id: str, access: ClientAccess = Depends(require_client), conn: sqlite3.Connection = Depends(get_db)):
    doc = require_document(conn, access, document_id)
    job = conn.execute("SELECT stage, status, attempts, max_attempts, last_error, run_after FROM jobs WHERE document_id=?", (document_id,)).fetchone()
    events = conn.execute("SELECT at, event, detail FROM job_events WHERE document_id=? ORDER BY id", (document_id,)).fetchall()
    return {"document": _doc_public(doc), "job": dict(job) if job else None, "events": [dict(e) for e in events]}


@router.get("/documents/{document_id}/extraction")
def extraction(document_id: str, access: ClientAccess = Depends(require_client), conn: sqlite3.Connection = Depends(get_db)):
    doc = require_document(conn, access, document_id)
    ext = conn.execute("SELECT version, result_json FROM extractions WHERE document_id=?", (document_id,)).fetchone()
    if ext is None:
        raise HTTPException(409, f"Extraction not available (status: {PUBLIC_STATUS.get(doc['status'])})")
    pages = []
    for r in conn.execute("SELECT * FROM pages WHERE document_id=? ORDER BY page_no", (document_id,)):
        layout = json.loads(r["layout_json"])
        pages.append(
            {
                "page": r["page_no"], "method": r["method"], "rotation": r["rotation"], "width": r["width"], "height": r["height"], "unit": r["unit"],
                "transcription": r["text"], "blocks": layout["blocks"], "flags": layout["flags"],
            }
        )
    return {
        "schema": "practice-desk/extraction@1",
        "document": _doc_public(doc),
        "extraction_version": ext["version"],
        "coordinate_system": "bbox = [x0, y0, x1, y1] as fractions (0..1) of the upright page; page numbers are 1-based",
        "structured": json.loads(ext["result_json"]),
        "pages": pages,
    }


@router.get("/documents/{document_id}/export.json")
def export_document(document_id: str, access: ClientAccess = Depends(require_client), conn: sqlite3.Connection = Depends(get_db)):
    data = extraction(document_id, access, conn)
    return Response(json.dumps(data, indent=2), media_type="application/json", headers={"Content-Disposition": f'attachment; filename="{document_id}.json"'})


@router.get("/export.json")
def export_workspace(access: ClientAccess = Depends(require_client), conn: sqlite3.Connection = Depends(get_db)):
    docs = conn.execute("SELECT id FROM documents WHERE client_id=? AND status='ready' ORDER BY created_at", (access.client_id,)).fetchall()
    payload = {
        "schema": "practice-desk/workspace-export@1",
        "client": {"id": access.client_id, "name": access.client["name"]},
        "documents": [extraction(d["id"], access, conn) for d in docs],
    }
    return Response(json.dumps(payload, indent=2), media_type="application/json", headers={"Content-Disposition": f'attachment; filename="{access.client_id}.json"'})


@router.get("/documents/{document_id}/original")
def original(document_id: str, access: ClientAccess = Depends(require_client), conn: sqlite3.Connection = Depends(get_db)):
    doc = require_document(conn, access, document_id)
    data = read_blob(doc["firm_id"], doc["client_id"], doc["sha256"])
    return Response(data, media_type=doc["mime"], headers={"Content-Disposition": f'inline; filename="{doc["filename"]}"'})


def _page_image(doc: dict, conn: sqlite3.Connection, page_no: int) -> Image.Image:
    page = conn.execute("SELECT rotation FROM pages WHERE document_id=? AND page_no=?", (doc["id"], page_no)).fetchone()
    rotation = page["rotation"] if page else 0
    if page is None and doc["mime"] != "application/pdf":
        raise HTTPException(404, "Page not available")
    dpi = 110
    path = render_cache_path(doc["id"], page_no, dpi)
    if path.exists():
        return Image.open(path).convert("RGB")
    data = read_blob(doc["firm_id"], doc["client_id"], doc["sha256"])
    try:
        img = render_page_image(data, doc["mime"], page_no, rotation, dpi)
    except ExtractionError as exc:
        raise HTTPException(422, str(exc))
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, "PNG")
    return img


def _parse_boxes(hl: str | None) -> list[list[float]]:
    boxes = []
    for part in (hl or "").split(";"):
        try:
            vals = [float(v) for v in part.split(",")]
        except ValueError:
            continue
        if len(vals) == 4 and all(0 <= v <= 1 for v in vals):
            boxes.append(vals)
    return boxes[:20]


@router.get("/documents/{document_id}/pages/{page_no}/image")
def page_image(
    document_id: str, page_no: int, hl: str | None = Query(default=None, description="x0,y0,x1,y1 fractions; ';' separates boxes"),
    access: ClientAccess = Depends(require_client), conn: sqlite3.Connection = Depends(get_db),
):
    doc = require_document(conn, access, document_id)
    img = _page_image(doc, conn, page_no).convert("RGBA")
    boxes = _parse_boxes(hl)
    if boxes:
        overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        W, H = img.size
        for b in boxes:
            rect = [b[0] * W - 3, b[1] * H - 3, b[2] * W + 3, b[3] * H + 3]
            draw.rectangle(rect, fill=(255, 214, 0, 70), outline=(230, 80, 0, 255), width=3)
        img = Image.alpha_composite(img, overlay)
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "PNG")
    return Response(buf.getvalue(), media_type="image/png", headers={"Cache-Control": "private, max-age=300"})


@router.get("/documents/{document_id}/pages/{page_no}/crop")
def page_crop(document_id: str, page_no: int, bbox: str = Query(...), access: ClientAccess = Depends(require_client), conn: sqlite3.Connection = Depends(get_db)):
    doc = require_document(conn, access, document_id)
    boxes = _parse_boxes(bbox)
    if not boxes:
        raise HTTPException(422, "bbox must be x0,y0,x1,y1 fractions")
    img = _page_image(doc, conn, page_no)
    W, H = img.size
    b = boxes[0]
    pad = 0.02
    crop = img.crop((max(0, (b[0] - pad) * W), max(0, (b[1] - pad) * H), min(W, (b[2] + pad) * W), min(H, (b[3] + pad) * H)))
    buf = io.BytesIO()
    crop.save(buf, "PNG")
    return Response(buf.getvalue(), media_type="image/png")


@router.post("/documents/{document_id}/retry")
def retry(document_id: str, access: ClientAccess = Depends(require_client), conn: sqlite3.Connection = Depends(get_db)):
    require_document(conn, access, document_id)
    with transaction(conn):
        ok = manual_retry(conn, document_id)
    if not ok:
        raise HTTPException(409, "Only failed documents can be retried")
    return {"ok": True, "status": "Queued"}


@router.delete("/documents/{document_id}")
def delete_document(document_id: str, access: ClientAccess = Depends(require_client), conn: sqlite3.Connection = Depends(get_db)):
    if access.role == "client":
        raise HTTPException(403, "Client users cannot delete documents")
    doc = require_document(conn, access, document_id)
    with transaction(conn):
        remove_document_from_index(conn, document_id, access.client_id)
        conn.execute("DELETE FROM documents WHERE id=?", (doc["id"],))
    return {"ok": True}
