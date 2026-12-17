"""Shared extraction data types."""
from __future__ import annotations

from dataclasses import dataclass, field


class ExtractionError(Exception):
    """Permanent failure: the input cannot be processed (corrupt, encrypted, unsupported). Never retried."""


class TransientError(Exception):
    """Retryable failure (dependency timeout, simulated fault, resource pressure)."""


@dataclass
class Seg:
    """A run of text on one visual line, with its box in page units (pt for PDFs, px for images)."""

    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    conf: float | None = None  # OCR confidence; None for an embedded text layer
    source: str = "text"  # text | ocr
    handwriting: bool = False  # handwriting-style font or coloured-ink OCR region
    bold: bool = False
    flags: list[str] = field(default_factory=list)

    @property
    def h(self) -> float:
        return max(1e-6, self.y1 - self.y0)

    @property
    def w(self) -> float:
        return max(1e-6, self.x1 - self.x0)

    @property
    def yc(self) -> float:
        return (self.y0 + self.y1) / 2

    @property
    def xc(self) -> float:
        return (self.x0 + self.x1) / 2

    def bbox(self) -> list[float]:
        return [self.x0, self.y0, self.x1, self.y1]


@dataclass
class PageInput:
    page_no: int  # 1-based
    width: float
    height: float
    unit: str  # pt | px
    method: str  # text | ocr | hybrid
    rotation: int
    segs: list[Seg]
    flags: list[dict] = field(default_factory=list)  # page-level review flags (e.g. unreadable ink marks)


def union_bbox(boxes: list[list[float]]) -> list[float]:
    boxes = [b for b in boxes if b]
    if not boxes:
        return [0, 0, 0, 0]
    return [min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes)]


def norm_bbox(b: list[float], width: float, height: float) -> list[float]:
    """Page-relative [x0, y0, x1, y1] in 0..1, rounded. This is the citation coordinate system."""
    return [
        round(max(0.0, min(1.0, b[0] / width)), 4),
        round(max(0.0, min(1.0, b[1] / height)), 4),
        round(max(0.0, min(1.0, b[2] / width)), 4),
        round(max(0.0, min(1.0, b[3] / height)), 4),
    ]
