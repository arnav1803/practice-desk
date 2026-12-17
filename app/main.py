"""FastAPI application: API + static UI + in-process worker pool."""
from __future__ import annotations

import logging
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .api import auth, chat, documents, firms
from .api.deps import CurrentUser, current_user
from .config import EXTRACTION_VERSION, RETRIEVAL_VERSION, get_settings
from .db import init_db
from .search.cache import get_cache
from .worker import WorkerPool, queue_metrics

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("practice_desk")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
_pool: WorkerPool | None = None


def _warm_ocr() -> None:
    try:
        from .extraction.ocr import warm_up

        warm_up()
        log.info("OCR engine warmed up")
    except Exception as exc:  # the worker retries OCR later; the API stays up
        log.warning("OCR warm-up failed: %s", exc)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _pool
    settings = get_settings()
    init_db()
    if settings.seed_demo:
        from .seed import seed_demo

        seed_demo()
    if settings.start_workers:
        threading.Thread(target=_warm_ocr, daemon=True).start()
        _pool = WorkerPool(settings.worker_threads)
        _pool.start()
    yield
    if _pool:
        _pool.stop()


app = FastAPI(title="Practice Desk API", version="1.0", lifespan=lifespan, description="Document intelligence for accounting practices. See LLD/api.md.")
app.include_router(auth.router)
app.include_router(firms.router)
app.include_router(documents.router)
app.include_router(chat.router)


@app.middleware("http")
async def no_store_api(request, call_next):
    """API responses are per-user. When the UI is served through a CDN proxy (Vercel rewrites /api/* to
    this server), nothing may be cached at the edge unless the route opted in (page images send
    "private")."""
    response = await call_next(request)
    if request.url.path.startswith("/api/") and "cache-control" not in response.headers:
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/api/health")
def health():
    return {"ok": True, "extraction_version": EXTRACTION_VERSION, "retrieval_version": RETRIEVAL_VERSION}


@app.get("/api/ops/metrics")
def metrics(user: CurrentUser = Depends(current_user)):
    """Backlog and cache signals (global counts only; no tenant data)."""
    m = queue_metrics()
    m.pop("per_firm", None)
    c = get_cache()
    return {"queue": m, "cache": c.stats | {"entries": len(c)}}


FIXTURE_DIR = Path(__file__).resolve().parent.parent / "fixtures"


@app.get("/api/demo/info")
def demo_info():
    """Demo login hints for reviewers (synthetic data only). Disabled with PD_SHOW_DEMO_ACCOUNTS=0."""
    settings = get_settings()
    if not settings.show_demo_accounts:
        return {"accounts": []}
    from .seed import FIRMS

    accounts = []
    for firm, spec in FIRMS.items():
        for email, _name, role, assigned in spec["users"]:
            access = "all clients in firm" if role in ("owner", "admin") else (", ".join(assigned) or "no clients (unassigned)")
            accounts.append({"email": email, "firm": firm, "role": role, "access": access})
    return {"password": settings.demo_password, "accounts": accounts}


@app.get("/api/demo/fixtures")
def list_fixtures(user: CurrentUser = Depends(current_user)):
    """The bundled synthetic demo files, so a reviewer can upload or download them without a local copy."""
    files = []
    for p in sorted(FIXTURE_DIR.rglob("*")):
        if p.is_file() and p.suffix.lower() in (".pdf", ".png", ".jpg", ".jpeg"):
            files.append({"path": p.relative_to(FIXTURE_DIR).as_posix(), "size_bytes": p.stat().st_size})
    return {"fixtures": files}


@app.get("/api/demo/fixtures/file")
def download_fixture(path: str, user: CurrentUser = Depends(current_user)):
    p = (FIXTURE_DIR / path).resolve()
    if FIXTURE_DIR.resolve() not in p.parents or not p.is_file():
        from fastapi import HTTPException

        raise HTTPException(404, "Fixture not found")
    return FileResponse(p, filename=p.name)


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")
