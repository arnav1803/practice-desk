"""Per-document extraction pipeline with per-page routing.

Routing (decided per page, recorded as `method` on every page):
  * text   - the PDF page has a usable text layer and little raster content. No OCR (fast, exact boxes).
  * hybrid - text layer plus embedded raster images covering >= 15% of the page: the text layer is used
             and only the image regions are OCR'd; OCR text that duplicates the text layer is dropped.
  * ocr    - scanned PDF page (no/negligible text layer) or a PNG/JPEG upload: render at PD_OCR_DPI,
             detect rotation, OCR, then the same layout algorithm as text pages.
"""
from __future__ import annotations

import io
import logging
import time

import pymupdf
from PIL import Image, UnidentifiedImageError

from ..config import EXTRACTION_VERSION, get_settings
from . import ocr as ocr_mod
from .layout import HeadingState, build_layout
from .model import ExtractionError, PageInput, Seg
from .pdf_text import image_coverage, text_layer_segments
from .structured import extract_structured

log = logging.getLogger("practice_desk.pipeline")

MIN_TEXT_CHARS = 30


def _open_pdf(data: bytes) -> pymupdf.Document:
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as exc:
        raise ExtractionError(f"Unreadable PDF: the file is damaged or truncated ({type(exc).__name__}).") from exc
    if doc.needs_pass:
        raise ExtractionError("Encrypted PDF: password-protected files are not supported.")
    if doc.page_count == 0:
        raise ExtractionError("Unreadable PDF: no pages found.")
    if doc.page_count > get_settings().max_pdf_pages:
        raise ExtractionError(f"PDF has {doc.page_count} pages; the limit is {get_settings().max_pdf_pages}.")
    return doc


def _open_image(data: bytes) -> Image.Image:
    try:
        img = Image.open(io.BytesIO(data))
        img.verify()  # detects truncation/corruption
        img = Image.open(io.BytesIO(data))
        img.load()
    except (UnidentifiedImageError, OSError, SyntaxError) as exc:
        raise ExtractionError(f"Unreadable image: {exc}") from exc
    if img.width * img.height > get_settings().max_image_pixels:
        raise ExtractionError(
            f"Image is {img.width}x{img.height}; the limit is {get_settings().max_image_pixels // 1_000_000} megapixels."
        )
    return img


def _render(page: pymupdf.Page, dpi: int, clip=None) -> Image.Image:
    pix = page.get_pixmap(dpi=dpi, clip=clip, alpha=False)
    return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)


def _overlaps_text(seg: Seg, text_segs: list[Seg]) -> bool:
    for t in text_segs:
        ix = min(seg.x1, t.x1) - max(seg.x0, t.x0)
        iy = min(seg.y1, t.y1) - max(seg.y0, t.y0)
        if ix > 0 and iy > 0 and ix * iy > 0.3 * seg.w * seg.h:
            return True
    return False


def _pdf_page_input(page: pymupdf.Page, page_no: int, stats: dict) -> PageInput:
    settings = get_settings()
    segs = text_layer_segments(page)
    chars = sum(len(s.text) for s in segs)
    coverage, rects = image_coverage(page)
    if chars >= MIN_TEXT_CHARS and coverage < 0.6:
        method = "text"
        flags: list[dict] = []
        if coverage >= 0.15:
            method = "hybrid"
            scale = settings.ocr_dpi / 72.0
            for r in rects:
                if r.width * r.height < 0.05 * page.rect.width * page.rect.height:
                    continue
                img = _render(page, settings.ocr_dpi, clip=r)
                ocr_segs, _, ocr_flags, _ = ocr_mod.ocr_image(img, detect_rotation=False)
                stats["ocr_pages"] += 1
                for s in ocr_segs:  # px in clip -> pt on page
                    s.x0, s.x1 = r.x0 + s.x0 / scale, r.x0 + s.x1 / scale
                    s.y0, s.y1 = r.y0 + s.y0 / scale, r.y0 + s.y1 / scale
                    if not _overlaps_text(s, segs):
                        segs.append(s)
                for f in ocr_flags:
                    b = f["bbox_px"]
                    flags.append(f | {"bbox_px": [r.x0 + b[0] / scale, r.y0 + b[1] / scale, r.x0 + b[2] / scale, r.y0 + b[3] / scale]})
        return PageInput(page_no, page.rect.width, page.rect.height, "pt", method, 0, segs, flags)

    img = _render(page, settings.ocr_dpi)
    ocr_segs, rotation, flags, (w, h) = ocr_mod.ocr_image(img)
    stats["ocr_pages"] += 1
    return PageInput(page_no, w, h, "px", "ocr", rotation, ocr_segs, flags)


def run_extraction(data: bytes, mime: str, filename: str) -> dict:
    """Extract pages + structured data. Raises ExtractionError (permanent) or TransientError (retryable)."""
    started = time.monotonic()
    stats = {"ocr_pages": 0, "text_pages": 0}
    inputs: list[PageInput] = []
    repaired = False
    if mime == "application/pdf":
        doc = _open_pdf(data)
        repaired = bool(getattr(doc, "is_repaired", False))
        try:
            for i, page in enumerate(doc):
                try:
                    inp = _pdf_page_input(page, i + 1, stats)
                except ExtractionError:
                    raise
                except ocr_mod.TransientError:
                    raise
                except Exception as exc:  # a broken page object: fail the document clearly
                    raise ExtractionError(f"Page {i + 1} could not be read: {exc}") from exc
                if inp.method == "text":
                    stats["text_pages"] += 1
                inputs.append(inp)
        finally:
            doc.close()
    elif mime in ("image/png", "image/jpeg"):
        img = _open_image(data)
        segs, rotation, flags, (w, h) = ocr_mod.ocr_image(img)
        stats["ocr_pages"] += 1
        inputs.append(PageInput(1, w, h, "px", "ocr", rotation, segs, flags))
    else:
        raise ExtractionError(f"Unsupported type {mime}.")

    if not any(inp.segs or inp.flags for inp in inputs):
        # Nothing legible on any page. Publishing an empty "Ready" document would hide the problem.
        if repaired:
            raise ExtractionError("Unreadable PDF: the file is damaged or truncated and no page content could be recovered.")
        raise ExtractionError("No readable content: every page is blank or could not be read.")

    headings = HeadingState()
    pages = []
    for inp in inputs:
        layout = build_layout(inp, headings)
        pages.append(
            {
                "page_no": inp.page_no,
                "width": round(inp.width, 2),
                "height": round(inp.height, 2),
                "unit": inp.unit,
                "method": inp.method,
                "rotation": inp.rotation,
                "text": layout["text"],
                "blocks": layout["blocks"],
                "flags": layout["flags"],
            }
        )
    structured = extract_structured(pages, filename)
    structured["pipeline"] = {
        "version": EXTRACTION_VERSION,
        "seconds": round(time.monotonic() - started, 2),
        "pages": len(pages),
        "ocr_pages": stats["ocr_pages"],
        "methods": {p["page_no"]: p["method"] for p in pages},
    }
    return {"pages": pages, "structured": structured}


def render_page_image(data: bytes, mime: str, page_no: int, rotation: int, dpi: int = 110) -> Image.Image:
    """Render the original page (upright, same orientation the citations refer to)."""
    if mime == "application/pdf":
        doc = _open_pdf(data)
        try:
            if not 1 <= page_no <= doc.page_count:
                raise ExtractionError("Page out of range")
            img = _render(doc[page_no - 1], dpi)
        finally:
            doc.close()
    else:
        img = ocr_mod.prepare_image(_open_image(data))
        if max(img.size) > 1600:
            s = 1600 / max(img.size)
            img = img.resize((int(img.width * s), int(img.height * s)))
    if rotation:
        img = img.rotate(-rotation, expand=True)
    return img
