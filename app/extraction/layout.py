"""Layout reconstruction: rows -> tables -> reading order -> blocks.

Both the text-layer and the OCR path produce `Seg`s, so one layout algorithm serves clean PDFs,
dense tables and scans alike:

1. Segments are grouped into visual rows by vertical overlap.
2. Runs of rows with >= 3 aligned cells become tables (2-cell runs only when the right column is
   numeric, e.g. a tax summary). Column bands come from the x-projection of the modal rows, so header
   cells, data cells and totals keep their column relationship. Wrapped cell lines between table rows
   are attached to the row above.
3. Tables are treated as atomic items; everything else is ordered with a recursive XY-cut that prefers
   vertical gutters (so two side-by-side boxes read left box then right box), and otherwise cuts at the
   widest horizontal whitespace band.
4. Ordered lines are grouped into headings, paragraphs, key-value line groups and handwritten annotations.
"""
from __future__ import annotations

import re
import statistics
from dataclasses import dataclass, field

from .model import PageInput, Seg, norm_bbox, union_bbox

NUM_RE = re.compile(r"^[-(]?(?:INR|Rs\.?|USD|EUR|GBP|₹|\$|€|£)?\s?-?\d[\d,]*(?:\.\d+)?%?\)?(?:\s?[A-Z]{1,5})?$")
NUMBERED_HEADING_RE = re.compile(r"^(\d{1,3}(?:\.\d{1,3})+\.?|\d{1,3}\.)\s+([A-Z][^\n]{1,90})$")


def is_numeric(text: str) -> bool:
    return bool(NUM_RE.match(text.strip()))


@dataclass
class Row:
    segs: list[Seg]
    yc_sum: float = 0.0
    h_sum: float = 0.0

    @classmethod
    def start(cls, s: Seg) -> "Row":
        return cls(segs=[s], yc_sum=s.yc, h_sum=s.h)

    @property
    def yc(self) -> float:
        return self.yc_sum / len(self.segs)

    @property
    def h(self) -> float:
        return self.h_sum / len(self.segs)

    @property
    def y0(self) -> float:
        return min(s.y0 for s in self.segs)

    @property
    def y1(self) -> float:
        return max(s.y1 for s in self.segs)

    def add(self, s: Seg) -> None:
        self.segs.append(s)
        self.yc_sum += s.yc
        self.h_sum += s.h

    def sort(self) -> None:
        self.segs.sort(key=lambda s: s.x0)


def group_rows(segs: list[Seg]) -> list[Row]:
    rows: list[Row] = []
    for s in sorted(segs, key=lambda s: (s.yc, s.x0)):
        placed = False
        for r in reversed(rows[-6:]):
            band0, band1 = r.yc - r.h / 2, r.yc + r.h / 2
            overlap = min(band1, s.y1) - max(band0, s.y0)
            if overlap >= 0.5 * min(s.h, r.h):
                r.add(s)
                placed = True
                break
        if not placed:
            rows.append(Row.start(s))
    for r in rows:
        r.sort()
    rows.sort(key=lambda r: r.yc)
    return rows


@dataclass
class Table:
    rows: list[Row]
    bands: list[tuple[float, float]]
    extra: dict[int, list[Seg]] = field(default_factory=dict)  # continuation segs keyed by row index

    @property
    def segs(self) -> list[Seg]:
        out = [s for r in self.rows for s in r.segs]
        for segs in self.extra.values():
            out.extend(segs)
        return out

    @property
    def x0(self):
        return min(s.x0 for s in self.segs)

    @property
    def y0(self):
        return min(s.y0 for s in self.segs)

    @property
    def x1(self):
        return max(s.x1 for s in self.segs)

    @property
    def y1(self):
        return max(s.y1 for s in self.segs)


def _bands(rows: list[Row]) -> list[tuple[float, float]]:
    counts = [len(r.segs) for r in rows]
    mode = statistics.mode(counts)
    basis = [r for r in rows if len(r.segs) == mode] or rows
    intervals = sorted((s.x0, s.x1) for r in basis for s in r.segs)
    bands: list[list[float]] = []
    for x0, x1 in intervals:
        if bands and x0 <= bands[-1][1] + 1.0:
            bands[-1][1] = max(bands[-1][1], x1)
        else:
            bands.append([x0, x1])
    return [(a, b) for a, b in bands]


def _band_index(s: Seg, bands: list[tuple[float, float]]) -> int:
    best, best_ov = 0, -1e9
    for i, (a, b) in enumerate(bands):
        ov = min(b, s.x1) - max(a, s.x0)
        if ov <= 0:
            ov = -min(abs(s.x0 - b), abs(a - s.x1))  # distance as negative overlap
        if ov > best_ov:
            best, best_ov = i, ov
    return best


def _fits_bands(row: Row, bands: list[tuple[float, float]], tol: float) -> bool:
    used = set()
    for s in row.segs:
        hits = [i for i, (a, b) in enumerate(bands) if min(b, s.x1) - max(a, s.x0) > -tol]
        if len(hits) != 1 or hits[0] in used:
            return False
        used.add(hits[0])
    return True


def _is_sparse_row(row: Row, bands: list[tuple[float, float]], tol: float) -> bool:
    """A line item with blank middle cells: text in the first column and a number in the last column.

    Distinguishes it from a wrapped continuation line, which only adds text to the first column(s).
    """
    if len(row.segs) < 2 or len(bands) < 3 or not _fits_bands(row, bands, tol):
        return False
    first, last = row.segs[0], row.segs[-1]
    return (
        not is_numeric(first.text)
        and _band_index(first, bands) == 0
        and is_numeric(last.text)
        and _band_index(last, bands) == len(bands) - 1
    )


def detect_tables(rows: list[Row], mh: float) -> list[Table]:
    tables: list[Table] = []
    n = len(rows)
    i = 0
    while i < n:
        r = rows[i]
        k = len(r.segs)
        numeric_pair = k == 2 and is_numeric(r.segs[-1].text) and not is_numeric(r.segs[0].text)
        if k < 3 and not numeric_pair:
            i += 1
            continue
        min_cells = 3 if k >= 3 else 2
        run = [i]
        pending: list[int] = []
        j = i + 1
        while j < n:
            gap = rows[j].y0 - rows[run[-1]].y1
            if gap > 3.0 * mh:
                break
            cells = len(rows[j].segs)
            if min_cells == 3 and cells >= 3:
                run.extend(pending)
                pending = []
                run.append(j)
            elif min_cells == 2 and cells == 2 and is_numeric(rows[j].segs[-1].text):
                run.extend(pending)
                pending = []
                run.append(j)
            elif len(pending) < 2 and cells <= 2 and min_cells == 3:
                pending.append(j)  # maybe a wrapped cell line; kept only if the table continues
            else:
                break
            j += 1
        core = [rows[x] for x in run if len(rows[x].segs) >= min_cells]
        if len(core) >= 2:
            bands = _bands(core)
            if len(bands) >= min_cells:
                # A 2-cell header directly above a numeric key/value table (e.g. "Summary | Amount INR").
                if min_cells == 2 and i > 0 and len(rows[i - 1].segs) == 2 and rows[i].y0 - rows[i - 1].y1 < 2 * mh:
                    run.insert(0, i - 1)
                table_rows: list[Row] = []
                extra: dict[int, list[Seg]] = {}
                tol = 0.5 * mh
                # Trailing sparse line items (e.g. "Binding strips ... 95.00") still belong to the table.
                for x in pending:
                    if _is_sparse_row(rows[x], bands, tol):
                        run.append(x)
                    else:
                        break
                for x in sorted(run):
                    row = rows[x]
                    if len(row.segs) >= min_cells or (min_cells == 2 and x == run[0]) or _is_sparse_row(row, bands, tol):
                        table_rows.append(row)
                    elif table_rows and _fits_bands(row, bands, tol):
                        extra.setdefault(len(table_rows) - 1, []).extend(row.segs)
                    elif table_rows:
                        table_rows.append(row)
                tables.append(Table(rows=table_rows, bands=bands, extra=extra))
                i = max(run) + 1
                continue
        i += 1
    return tables


# ---------------------------------------------------------------- reading order (XY-cut)


@dataclass
class Item:
    x0: float
    y0: float
    x1: float
    y1: float
    seg: Seg | None = None
    table: Table | None = None


def _xy_cut(items: list[Item], gx: float, gy: float, depth: int = 0) -> list[list[Item]]:
    """Returns ordered groups; each group is either one table item or a list of seg items."""
    if not items:
        return []
    if len(items) == 1 or depth > 60:
        return _rows_fallback(items)

    # 1) vertical gutters -> columns, read left to right
    spans = sorted(items, key=lambda it: it.x0)
    cuts = []
    end = spans[0].x1
    for it in spans[1:]:
        if it.x0 - end >= gx:
            cuts.append((end + it.x0) / 2)
        end = max(end, it.x1)
    if cuts:
        cols: list[list[Item]] = [[] for _ in range(len(cuts) + 1)]
        for it in items:
            idx = sum(1 for c in cuts if it.x0 > c)
            cols[idx].append(it)
        cols = [c for c in cols if c]
        # Only treat it as columns if at least two columns hold more than one line, or columns are tall.
        if len(cols) > 1 and sum(1 for c in cols if len(c) > 1) >= 1:
            out = []
            for c in cols:
                out.extend(_xy_cut(c, gx, gy, depth + 1))
            return out

    # 2) widest horizontal whitespace band
    spans = sorted(items, key=lambda it: it.y0)
    best_gap, best_at = 0.0, None
    end = spans[0].y1
    for it in spans[1:]:
        gap = it.y0 - end
        if gap > best_gap:
            best_gap, best_at = gap, (end + it.y0) / 2
        end = max(end, it.y1)
    if best_at is not None and best_gap >= gy:
        top = [it for it in items if it.y0 < best_at]
        bottom = [it for it in items if it.y0 >= best_at]
        if top and bottom:
            return _xy_cut(top, gx, gy, depth + 1) + _xy_cut(bottom, gx, gy, depth + 1)
    return _rows_fallback(items)


def _rows_fallback(items: list[Item]) -> list[list[Item]]:
    out: list[list[Item]] = []
    tables = [it for it in items if it.table is not None]
    segs = [it for it in items if it.seg is not None]
    rows = group_rows([it.seg for it in segs])
    lookup = {id(it.seg): it for it in segs}
    entries: list[tuple[float, list[Item]]] = [(t.y0, [t]) for t in tables]
    entries += [(r.y0, [lookup[id(s)] for s in r.segs]) for r in rows]
    entries.sort(key=lambda e: e[0])
    for _, group in entries:
        out.append(group)
    return out


# ---------------------------------------------------------------- blocks


def _is_heading(text: str, bold: bool) -> tuple[bool, int | None]:
    t = text.strip()
    if not t or len(t) > 90:
        return False, None
    m = NUMBERED_HEADING_RE.match(t)
    words = t.split()
    if m and len(words) <= 12 and not t.endswith((".", ";", ",")) and ":" not in t[len(m.group(1)):][:3]:
        return True, m.group(1).rstrip(".").count(".") + 1
    letters = [c for c in t if c.isalpha()]
    if len(letters) >= 4 and len(words) <= 9 and sum(c.isupper() for c in letters) / len(letters) > 0.85:
        if not re.search(r"\d{3,}", t):
            return True, None
    if bold and len(words) <= 8 and not t.endswith(".") and ":" not in t and not is_numeric(t):
        return True, None
    return False, None


def _seg_display(s: Seg) -> str:
    if "ambiguous" in s.flags:
        return f"⟦illegible? '{s.text}' conf {s.conf:.2f}⟧"
    return s.text


def _join_line(segs: list[Seg]) -> str:
    parts = []
    prev = None
    for s in segs:
        if prev is not None:
            gap = s.x0 - prev.x1
            parts.append("   " if gap > 1.5 * max(prev.h, s.h) else " ")
        parts.append(_seg_display(s))
        prev = s
    return "".join(parts)


@dataclass
class HeadingState:
    """Section path that persists across pages. Numbered headings (13., 13.2) nest by depth; an
    unnumbered heading (e.g. "BILL TO") replaces the previous unnumbered sibling under the current
    numbered section instead of nesting below it."""

    stack: list[tuple[int, str, bool]] = field(default_factory=list)  # (level, text, numbered)

    def push(self, level: int | None, text: str) -> None:
        if level is None:
            self.stack = [e for e in self.stack if e[2]]
            depth = (self.stack[-1][0] + 1) if self.stack else 1
            self.stack.append((depth, text, False))
            return
        self.stack = [e for e in self.stack if e[2] and e[0] < level]
        self.stack.append((level, text, True))

    def path(self) -> str:
        return " > ".join(t for _, t, _ in self.stack)


class _PageBuilder:
    """Accumulates ordered lines into heading / paragraph / lines / annotation / table blocks."""

    def __init__(self, page: PageInput, headings: HeadingState, mh: float, nb):
        self.page = page
        self.headings = headings
        self.mh = mh
        self.nb = nb
        self.blocks: list[dict] = []
        self.flags: list[dict] = []
        self.current: dict | None = None
        self.last_y1: float | None = None
        self._bid = 0

    def next_id(self) -> str:
        self._bid += 1
        return f"p{self.page.page_no}b{self._bid}"

    def close(self) -> None:
        cur = self.current
        if cur is None:
            return
        lines = cur["lines"]
        prose = sum(len(ln["text"]) for ln in lines) / len(lines) > 55 or any(
            ln["text"].rstrip().endswith((".", ";")) and len(ln["text"]) > 40 for ln in lines
        )
        cur["type"] = "paragraph" if prose else "lines"
        if prose:
            text = ""
            for ln in lines:
                t = ln["text"]
                if text.endswith("-") and t[:1].islower():
                    text = text[:-1] + t
                else:
                    text = (text + " " + t) if text else t
            cur["text"] = text
        else:
            cur["text"] = "\n".join(ln["text"] for ln in lines)
        cur["bbox"] = union_bbox([ln["bbox"] for ln in lines])
        self.blocks.append(cur)
        self.current = None

    def table(self, t: "Table") -> None:
        self.close()
        self.last_y1 = None
        self.blocks.append(_table_block(t, self.next_id(), self.headings.path(), self.nb))

    def line(self, line_segs: list[Seg]) -> None:
        nb = self.nb
        text = _join_line(line_segs)
        bbox_raw = union_bbox([s.bbox() for s in line_segs])
        line = {
            "text": text,
            "bbox": nb(bbox_raw),
            "conf": min((s.conf for s in line_segs if s.conf is not None), default=None),
            "handwriting": all(s.handwriting for s in line_segs),
            "flags": sorted({f for s in line_segs for f in s.flags}),
        }
        for s in line_segs:
            if "ambiguous" in s.flags:
                self.flags.append(
                    {
                        "kind": "ambiguous",
                        "message": "Low-confidence reading; withheld from extracted fields and search. Review the original.",
                        "text_candidate": s.text,
                        "conf": s.conf,
                        "bbox": nb(s.bbox()),
                    }
                )
        if line["handwriting"]:
            self.close()
            self.blocks.append(
                {"id": self.next_id(), "type": "annotation", "text": text, "lines": [line], "bbox": line["bbox"], "section": self.headings.path()}
            )
            if "ambiguous" not in line["flags"]:
                self.flags.append(
                    {
                        "kind": "handwritten_annotation",
                        "message": "Handwritten/ink annotation transcribed separately from printed text. Verify before relying on it.",
                        "text": text,
                        "conf": line["conf"],
                        "bbox": line["bbox"],
                    }
                )
            return
        heading, level = _is_heading(text, all(s.bold for s in line_segs))
        if heading:
            self.close()
            self.headings.push(level, text)
            self.blocks.append(
                {"id": self.next_id(), "type": "heading", "text": text, "level": level, "lines": [line], "bbox": line["bbox"], "section": self.headings.path()}
            )
            self.last_y1 = bbox_raw[3]
            return
        gap_ok = self.last_y1 is not None and bbox_raw[1] - self.last_y1 < 0.9 * self.mh
        if self.current is None or not gap_ok:
            self.close()
            self.current = {"id": self.next_id(), "lines": [], "section": self.headings.path()}
        self.current["lines"].append(line)
        self.last_y1 = bbox_raw[3]


def build_layout(page: PageInput, headings: HeadingState) -> dict:
    """Turn segments into an ordered, inspectable page layout (all bboxes normalised to 0..1)."""
    W, H = page.width, page.height
    segs = [s for s in page.segs if s.text.strip()]
    nb = lambda b: norm_bbox(b, W, H)  # noqa: E731
    page_flags: list[dict] = []
    for f in page.flags:
        page_flags.append({k: v for k, v in f.items() if k != "bbox_px"} | {"bbox": nb(f["bbox_px"])})

    if not segs:
        page_flags.append({"kind": "empty_page", "message": "No legible text found on this page.", "bbox": [0, 0, 1, 1]})
        return {"blocks": [], "flags": page_flags, "text": ""}

    mh = statistics.median(s.h for s in segs)
    rows = group_rows(segs)
    tables = detect_tables(rows, mh)
    in_table = {id(s) for t in tables for s in t.segs}
    items = [Item(t.x0, t.y0, t.x1, t.y1, table=t) for t in tables]
    items += [Item(s.x0, s.y0, s.x1, s.y1, seg=s) for s in segs if id(s) not in in_table]
    groups = _xy_cut(items, gx=max(1.6 * mh, 0.02 * W), gy=0.9 * mh)

    b = _PageBuilder(page, headings, mh, nb)
    b.flags.extend(page_flags)
    for group in groups:
        if group[0].table is not None:
            b.table(group[0].table)
            continue
        all_segs = sorted((it.seg for it in group), key=lambda s: s.x0)
        ink = [s for s in all_segs if s.handwriting]
        printed = [s for s in all_segs if not s.handwriting]
        # A pen note written over/next to a printed line becomes its own annotation line.
        if ink and printed:
            b.line(printed)
            b.line(ink)
        else:
            b.line(all_segs)
    b.close()
    text = "\n\n".join(_block_text(x) for x in b.blocks)
    return {"blocks": b.blocks, "flags": b.flags, "text": text}


def _table_block(t: Table, block_id: str, section: str, nb) -> dict:
    ncols = len(t.bands)
    out_rows = []
    for ri, row in enumerate(t.rows):
        cells: list[list[Seg]] = [[] for _ in range(ncols)]
        for s in row.segs + t.extra.get(ri, []):
            cells[_band_index(s, t.bands)].append(s)
        cell_text = []
        cell_flags = []
        for c in cells:
            c.sort(key=lambda s: (round(s.y0 / max(s.h, 1)), s.x0))
            if not c:
                cell_text.append(None)
                cell_flags.append([])
                continue
            cell_text.append(" ".join(_seg_display(s) for s in c))
            cell_flags.append(sorted({f for s in c for f in s.flags} | ({"handwriting"} if all(s.handwriting for s in c) else set())))
        all_segs = row.segs + t.extra.get(ri, [])
        out_rows.append(
            {
                "cells": cell_text,
                "cell_flags": cell_flags,
                "bbox": nb(union_bbox([s.bbox() for s in all_segs])),
                "conf": min((s.conf for s in all_segs if s.conf is not None), default=None),
            }
        )
    header = None
    if out_rows:
        first = [c for c in out_rows[0]["cells"] if c]
        if first and sum(1 for c in first if is_numeric(c)) == 0:
            header = out_rows[0]["cells"]
            out_rows = out_rows[1:]
    # Column type consistency: a non-numeric cell in a numeric column is flagged, never rewritten.
    for ci in range(ncols):
        vals = [(r, r["cells"][ci]) for r in out_rows if r["cells"][ci] and "ambiguous" not in r["cell_flags"][ci]]
        if len(vals) < 4:
            continue
        numeric = [v for _, v in vals if is_numeric(v)]
        if len(numeric) / len(vals) >= 0.75:
            for r, v in vals:
                if not is_numeric(v):
                    r["cell_flags"][ci] = sorted(set(r["cell_flags"][ci]) | {"type_outlier"})
    return {
        "id": block_id,
        "type": "table",
        "header": header,
        "rows": out_rows,
        "n_cols": ncols,
        "columns": [nb([a, 0, b, 0])[0::2] for a, b in t.bands],
        "bbox": nb([t.x0, t.y0, t.x1, t.y1]),
        "section": section,
    }


def _block_text(b: dict) -> str:
    if b["type"] == "table":
        lines = []
        if b.get("header"):
            lines.append(" | ".join(c or "" for c in b["header"]))
            lines.append(" | ".join("---" for _ in b["header"]))
        for r in b["rows"]:
            lines.append(" | ".join(c if c is not None else "" for c in r["cells"]))
        return "\n".join(lines)
    if b["type"] == "heading":
        return f"## {b['text']}"
    if b["type"] == "annotation":
        return f"[handwritten note] {b['text']}"
    return b["text"]
