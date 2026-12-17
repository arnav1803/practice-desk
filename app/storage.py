"""Content-addressed blob storage, partitioned by firm and client.

Path: <data>/blobs/<firm_id>/<client_id>/<sha256>. Writing is atomic (temp file + rename), so a crash
never leaves a half-written original. Identical bytes in the same workspace map to the same path, which
is what makes re-uploads idempotent. Nothing is shared across workspaces, even for identical bytes.
"""
from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path

from .config import get_settings

PDF_MAGIC = b"%PDF-"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
JPEG_MAGIC = b"\xff\xd8\xff"

SUPPORTED = {
    "application/pdf": "PDF",
    "image/png": "PNG",
    "image/jpeg": "JPEG",
}


def sniff_mime(head: bytes) -> str | None:
    """Detect the type from magic bytes. The client's filename/extension is never trusted."""
    if head.startswith(PDF_MAGIC) or PDF_MAGIC in head[:1024]:
        return "application/pdf"
    if head.startswith(PNG_MAGIC):
        return "image/png"
    if head.startswith(JPEG_MAGIC):
        return "image/jpeg"
    return None


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def blob_path(firm_id: str, client_id: str, sha256: str) -> Path:
    return get_settings().blob_dir / firm_id / client_id / sha256


def put_blob(firm_id: str, client_id: str, sha256: str, data: bytes) -> Path:
    path = blob_path(firm_id, client_id, sha256)
    if path.exists() and path.stat().st_size == len(data):
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".upload-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return path


def read_blob(firm_id: str, client_id: str, sha256: str) -> bytes:
    return blob_path(firm_id, client_id, sha256).read_bytes()


def render_cache_path(document_id: str, page_no: int, dpi: int) -> Path:
    return get_settings().render_dir / document_id / f"p{page_no}_{dpi}.png"
