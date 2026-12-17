"""Runtime configuration. Every value can be overridden with an environment variable."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("PD_DATA_DIR", "./data")).resolve())
    # Input limits (documented in README + LLD/api.md)
    max_upload_bytes: int = field(default_factory=lambda: _env_int("PD_MAX_UPLOAD_MB", 25) * 1024 * 1024)
    max_pdf_pages: int = field(default_factory=lambda: _env_int("PD_MAX_PDF_PAGES", 100))
    max_image_pixels: int = field(default_factory=lambda: _env_int("PD_MAX_IMAGE_MP", 40) * 1_000_000)
    max_docs_per_client: int = field(default_factory=lambda: _env_int("PD_MAX_DOCS_PER_CLIENT", 50))
    max_files_per_batch: int = field(default_factory=lambda: _env_int("PD_MAX_FILES_PER_BATCH", 20))
    # Background processing
    worker_threads: int = field(default_factory=lambda: _env_int("PD_WORKER_THREADS", 2))
    max_attempts: int = field(default_factory=lambda: _env_int("PD_MAX_ATTEMPTS", 3))
    lease_seconds: int = field(default_factory=lambda: _env_int("PD_LEASE_SECONDS", 600))
    backoff_base_seconds: float = field(default_factory=lambda: float(os.environ.get("PD_BACKOFF_BASE_SECONDS", "2")))
    ocr_page_timeout_seconds: int = field(default_factory=lambda: _env_int("PD_OCR_PAGE_TIMEOUT", 120))
    ocr_dpi: int = field(default_factory=lambda: _env_int("PD_OCR_DPI", 150))
    # Fault injection is a demo/test feature: it lets a reviewer simulate a transient failure.
    allow_fault_injection: bool = field(default_factory=lambda: _env_bool("PD_ALLOW_FAULT_INJECTION", True))
    # Query cache
    cache_max_entries: int = field(default_factory=lambda: _env_int("PD_CACHE_MAX_ENTRIES", 512))
    cache_ttl_seconds: int = field(default_factory=lambda: _env_int("PD_CACHE_TTL_SECONDS", 900))
    # Sessions
    session_days: int = field(default_factory=lambda: _env_int("PD_SESSION_DAYS", 7))
    cookie_secure: bool = field(default_factory=lambda: _env_bool("PD_COOKIE_SECURE", False))
    # Demo seeding
    seed_demo: bool = field(default_factory=lambda: _env_bool("PD_SEED_DEMO", False))
    demo_password: str = field(default_factory=lambda: os.environ.get("PD_DEMO_PASSWORD", "demo-pass-2026"))
    show_demo_accounts: bool = field(default_factory=lambda: _env_bool("PD_SHOW_DEMO_ACCOUNTS", True))
    start_workers: bool = field(default_factory=lambda: _env_bool("PD_START_WORKERS", True))

    @property
    def db_path(self) -> Path:
        return self.data_dir / "practice_desk.db"

    @property
    def blob_dir(self) -> Path:
        return self.data_dir / "blobs"

    @property
    def render_dir(self) -> Path:
        return self.data_dir / "renders"


# Bumping a version invalidates every cached answer produced by the older code path.
EXTRACTION_VERSION = "extract-v3"
RETRIEVAL_VERSION = "retrieve-v4"

_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings


def reset_settings(**overrides) -> Settings:
    """Used by tests to point the app at a temporary data dir."""
    global _settings
    base = Settings()
    _settings = Settings(**{**base.__dict__, **overrides}) if overrides else base
    return _settings
