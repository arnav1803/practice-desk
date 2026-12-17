"""Embedded text-layer extraction (cheap path, no OCR).

Uses PyMuPDF word boxes for geometry and span metadata (font, colour) for style. Words on one PyMuPDF
line are merged into a segment unless the horizontal gap is large enough to be a column gutter, which
is what keeps table cells and two-column layouts apart.
"""
from __future__ import annotations

import re
from collections import defaultdict

import pymupdf

from .model import Seg

# Fonts that render as handwriting. Flagged as annotations, never silently merged into printed text.
HANDWRITING_FONT_RE = re.compile(
    r"caveat|script|hand|brush|marker|comic|kalam|dancing|pacifico|satisfy|indie|shadows|architect|"
    r"homemade|permanent|patrick|gloria|reenie|kristi|nanum.?pen|segoe.?print|bradley",
    re.I,
)


def _span_style(span: dict) -> tuple[bool, bool]:
    font = span.get("font", "") or ""
    handwriting = bool(HANDWRITING_FONT_RE.search(font))
    bold = "bold" in font.lower() or bool(span.get("flags", 0) & 16)
    return handwriting, bold


def text_layer_segments(page: pymupdf.Page) -> list[Seg]:
    words = page.get_text("words")  # x0, y0, x1, y1, word, block_no, line_no, word_no
    if not words:
        return []
    spans = []
    for block in page.get_text("dict").get("blocks", []):
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                if span.get("text", "").strip():
                    spans.append((span["bbox"], _span_style(span)))

    def style_for(x0, y0, x1, y1):
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        for (sx0, sy0, sx1, sy1), style in spans:
            if sx0 - 0.5 <= cx <= sx1 + 0.5 and sy0 - 0.5 <= cy <= sy1 + 0.5:
                return style
        return (False, False)

    by_line: dict[tuple[int, int], list] = defaultdict(list)
    for w in words:
        by_line[(w[5], w[6])].append(w)

    segs: list[Seg] = []
    for key in sorted(by_line):
        line_words = sorted(by_line[key], key=lambda w: w[0])
        heights = [w[3] - w[1] for w in line_words]
        h = sorted(heights)[len(heights) // 2]
        gap_thr = max(6.0, 0.9 * h)
        current: list = []

        def flush():
            if not current:
                return
            styles = [style_for(*cw[:4]) for cw in current]
            segs.append(
                Seg(
                    text=" ".join(cw[4] for cw in current),
                    x0=min(cw[0] for cw in current),
                    y0=min(cw[1] for cw in current),
                    x1=max(cw[2] for cw in current),
                    y1=max(cw[3] for cw in current),
                    conf=None,
                    source="text",
                    handwriting=any(s[0] for s in styles),
                    bold=sum(s[1] for s in styles) > len(styles) / 2,
                )
            )

        for w in line_words:
            if current and w[0] - current[-1][2] > gap_thr:
                flush()
                current = []
            current.append(w)
        flush()
    return segs


def image_coverage(page: pymupdf.Page) -> tuple[float, list[pymupdf.Rect]]:
    """Fraction of the page covered by raster images, plus the image rectangles."""
    area = page.rect.width * page.rect.height or 1.0
    rects: list[pymupdf.Rect] = []
    for info in page.get_images(full=True):
        try:
            for r in page.get_image_rects(info[0]):
                r = r & page.rect
                if not r.is_empty:
                    rects.append(r)
        except Exception:  # malformed image reference: ignore, the text layer still works
            continue
    covered = sum(r.width * r.height for r in rects)
    return min(1.0, covered / area), rects
