"""OCR path for scanned pages and photos (the resource-intensive step).

Engine: RapidOCR (PaddleOCR PP-OCRv5 English recogniser, ONNX on CPU). It runs in-process, needs no
network at inference time and no GPU. It is invoked only when a page has no usable text layer, or for
raster images embedded in an otherwise digital page. Calls are serialised by a lock (one OCR at a time
per worker process) so a big scan cannot starve the CPU for API requests.

Besides text, this module:
  * detects 90/270-degree rotation and OCRs the upright image (EXIF orientation is honoured first);
  * marks coloured-ink regions (blue/red pen) as handwriting annotations;
  * flags recognised text with low confidence as ambiguous instead of guessing;
  * finds ink marks that produced no legible text (e.g. a struck-out scribble) and flags them.
"""
from __future__ import annotations

import logging
import threading
import time

import numpy as np
from PIL import Image, ImageOps

from ..config import get_settings
from .model import Seg, TransientError

log = logging.getLogger("practice_desk.ocr")

AMBIGUOUS_BELOW = 0.60  # text is withheld from structured fields and from the search index
LOW_CONF_BELOW = 0.80  # text is kept but carries a low-confidence flag
MAX_SIDE_PX = 2600

_engine = None
_engine_lock = threading.Lock()
_run_lock = threading.Lock()
# RapidOCR persists per-call flags on the engine, so every call states them explicitly.
FULL = {"use_det": True, "use_cls": True, "use_rec": True}


class OcrUnavailable(TransientError):
    pass


def _get_engine():
    global _engine
    with _engine_lock:
        if _engine is None:
            try:
                from rapidocr import LangRec, ModelType, OCRVersion, RapidOCR

                _engine = RapidOCR(
                    params={
                        "Rec.lang_type": LangRec.EN,
                        "Rec.ocr_version": OCRVersion.PPOCRV5,
                        "Rec.model_type": ModelType.MOBILE,
                        "Global.text_score": 0.3,
                        "Global.log_level": "error",
                    }
                )
            except Exception as exc:  # model download / onnxruntime problems are retryable
                raise OcrUnavailable(f"OCR engine unavailable: {exc}") from exc
        return _engine


def warm_up() -> None:
    """Load (and on first use download) every model, so the first user upload does not pay the cost.

    RapidOCR loads the recogniser lazily, the first time a text box is found, so the warm-up image must
    contain text. A blank image only loads the detector, which left the Docker image without the
    recogniser and made the first scan try to download it at runtime as an unprivileged user."""
    from PIL import ImageDraw, ImageFont

    img = Image.new("RGB", (480, 96), "white")
    ImageDraw.Draw(img).text((16, 24), "Invoice Total 1234.50", fill="black", font=ImageFont.load_default(size=36))
    eng = _get_engine()
    with _run_lock:
        res = eng(np.asarray(img), **FULL)
    if not _result_triples(res):
        raise OcrUnavailable("OCR warm-up read no text; the recognition model did not load")


def _run(img: np.ndarray, **kwargs):
    eng = _get_engine()
    with _run_lock:
        started = time.monotonic()
        try:
            out = eng(img, **kwargs)
        except Exception as exc:
            raise TransientError(f"OCR call failed: {exc}") from exc
        elapsed = time.monotonic() - started
    if elapsed > get_settings().ocr_page_timeout_seconds:
        log.warning("OCR page exceeded budget: %.1fs", elapsed)
    return out


def _result_triples(res) -> list[tuple[np.ndarray, str, float]]:
    boxes = getattr(res, "boxes", None)
    txts = getattr(res, "txts", None)
    scores = getattr(res, "scores", None)
    if boxes is None or txts is None:
        return []
    return [(np.asarray(b), str(t), float(s)) for b, t, s in zip(boxes, txts, scores)]


def _detect_orientation(img: np.ndarray) -> int:
    """Return the clockwise rotation (0/90/270) that makes the page upright."""
    h, w = img.shape[:2]
    scale = 1000 / max(h, w)
    small = np.asarray(Image.fromarray(img).resize((max(1, int(w * scale)), max(1, int(h * scale)))))
    det = _run(small, use_det=True, use_cls=False, use_rec=False)
    boxes = getattr(det, "boxes", None)
    if boxes is None or len(boxes) < 6:
        return 0
    vertical = 0
    for b in boxes:
        b = np.asarray(b)
        bw = np.linalg.norm(b[1] - b[0])
        bh = np.linalg.norm(b[3] - b[0])
        if bh > 1.5 * bw:
            vertical += 1
    if vertical / len(boxes) < 0.5:
        return 0
    # Text lines are vertical: decide between 90 and 270 by which upright version reads better.
    best, best_score = 0, -1.0
    for rot in (90, 270):
        candidate = np.asarray(Image.fromarray(small).rotate(-rot, expand=True))
        triples = _result_triples(_run(candidate, **FULL))
        score = sum(s for _, _, s in triples if s >= 0.5)
        if score > best_score:
            best, best_score = rot, score
    return best


def _ink_mask(img: np.ndarray) -> np.ndarray:
    """Saturated, reasonably dark pixels: pen ink (blue/red/green), not black/grey print."""
    arr = img.astype(np.int16)
    mx = arr.max(axis=2)
    mn = arr.min(axis=2)
    chroma = mx - mn
    sat = chroma / np.maximum(mx, 1)
    # Pen ink is saturated but not dark; navy/black print has a low max channel (< ~90).
    return (chroma > 28) & (sat > 0.22) & (mx > 100) & (mx < 225)


def _box_is_ink(mask: np.ndarray, x0: int, y0: int, x1: int, y1: int, img: np.ndarray) -> bool:
    crop_mask = mask[y0:y1, x0:x1]
    if crop_mask.size == 0:
        return False
    crop = img[y0:y1, x0:x1].astype(np.int16)
    dark = crop.min(axis=2) < 170  # glyph pixels (printed or ink)
    glyph = dark | crop_mask
    n_glyph = int(glyph.sum())
    if n_glyph < 15:
        return False
    # White-on-dark header cells are mostly "dark" pixels; real pen strokes cover a small part of the box.
    if dark.mean() > 0.45:
        return False
    if crop_mask.sum() / n_glyph <= 0.4:
        return False
    # Coloured *print* (slate/navy captions) has uniformly low chroma; pen strokes have a saturated core.
    chroma = (crop.max(axis=2) - crop.min(axis=2))[glyph]
    return float(np.percentile(chroma, 90)) > 50


def _unread_ink_marks(mask: np.ndarray, boxes: list[tuple[int, int, int, int]], cell: int = 8) -> list[list[int]]:
    """Connected ink regions that no OCR box explains, e.g. a struck-out or illegible pen mark."""
    h, w = mask.shape
    gh, gw = h // cell, w // cell
    if gh == 0 or gw == 0:
        return []
    grid = mask[: gh * cell, : gw * cell].reshape(gh, cell, gw, cell).sum(axis=(1, 3)) >= 3
    pad = 2 * cell
    for x0, y0, x1, y1 in boxes:
        gx0, gy0 = max(0, (x0 - pad) // cell), max(0, (y0 - pad) // cell)
        gx1, gy1 = min(gw, (x1 + pad) // cell + 1), min(gh, (y1 + pad) // cell + 1)
        grid[gy0:gy1, gx0:gx1] = False
    seen = np.zeros_like(grid)
    regions = []
    for gy in range(gh):
        for gx in range(gw):
            if not grid[gy, gx] or seen[gy, gx]:
                continue
            stack = [(gy, gx)]
            seen[gy, gx] = True
            cells = []
            while stack:
                cy, cx = stack.pop()
                cells.append((cy, cx))
                for dy in (-1, 0, 1):
                    for dx in (-1, 0, 1):
                        ny, nx = cy + dy, cx + dx
                        if 0 <= ny < gh and 0 <= nx < gw and grid[ny, nx] and not seen[ny, nx]:
                            seen[ny, nx] = True
                            stack.append((ny, nx))
            ys = [c[0] for c in cells]
            xs = [c[1] for c in cells]
            bw, bh = (max(xs) - min(xs) + 1) * cell, (max(ys) - min(ys) + 1) * cell
            density = len(cells) / ((bw // cell) * (bh // cell))
            solid = density > 0.6 and len(cells) > 40  # filled bars/backgrounds, not pen marks
            # Pen marks are small; page-wide coloured bands are design elements.
            solid = solid or bw > 0.5 * w or bw * bh > 0.04 * w * h
            if len(cells) >= 6 and bw >= 40 and bh >= 12 and not solid:
                regions.append([min(xs) * cell, min(ys) * cell, (max(xs) + 1) * cell, (max(ys) + 1) * cell])
    return regions


def prepare_image(image: Image.Image) -> Image.Image:
    image = ImageOps.exif_transpose(image).convert("RGB")
    if max(image.size) > MAX_SIDE_PX:
        scale = MAX_SIDE_PX / max(image.size)
        image = image.resize((int(image.width * scale), int(image.height * scale)), Image.LANCZOS)
    return image


def ocr_image(image: Image.Image, detect_rotation: bool = True) -> tuple[list[Seg], int, list[dict], tuple[int, int]]:
    """OCR one page image.

    Returns (segments in upright pixel coordinates, applied clockwise rotation, page flags, upright size).
    """
    image = prepare_image(image)
    arr = np.asarray(image)
    rotation = _detect_orientation(arr) if detect_rotation else 0
    if rotation:
        image = image.rotate(-rotation, expand=True)
        arr = np.asarray(image)

    triples = _result_triples(_run(arr, **FULL))
    mask = _ink_mask(arr)
    segs: list[Seg] = []
    boxes_px: list[tuple[int, int, int, int]] = []
    for quad, text, score in triples:
        text = text.strip()
        xs, ys = quad[:, 0], quad[:, 1]
        x0, y0, x1, y1 = int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())
        boxes_px.append((x0, y0, x1, y1))
        if not text:
            continue
        seg = Seg(text=text, x0=x0, y0=y0, x1=x1, y1=y1, conf=round(score, 3), source="ocr")
        seg.handwriting = _box_is_ink(mask, max(0, x0), max(0, y0), x1, y1, arr)
        if score < AMBIGUOUS_BELOW:
            seg.flags.append("ambiguous")
        elif score < LOW_CONF_BELOW:
            seg.flags.append("low_confidence")
        segs.append(seg)

    page_flags = []
    for region in _unread_ink_marks(mask, boxes_px):
        page_flags.append(
            {
                "kind": "illegible_mark",
                "message": "Ink mark with no legible text (possibly struck out). Not transcribed - review the original.",
                "bbox_px": region,
            }
        )
    return segs, rotation, page_flags, (image.width, image.height)
