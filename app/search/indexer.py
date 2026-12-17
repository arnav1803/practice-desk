"""Indexing stage: pages -> retrieval units (+ facts), swapped in atomically.

Granularity: one unit per sentence/clause line, table row, key-value line or handwritten annotation.
Each unit keeps its parent context (the clause paragraph, or the table header + row) and its section
path, so the search matches a specific line but can show enough surrounding text to explain it,
without ever sending a whole agreement as context.

Atomicity: old units for the document are deleted and new ones inserted in the same transaction that
flips the document to `ready` and bumps the workspace's index version. Readers therefore see either the
previous complete state or the new complete state, never a partially indexed document. Re-running the
stage (retry after a crash) is idempotent for the same reason.
"""
from __future__ import annotations

import json
import re
import sqlite3

from ..db import now, transaction

ABBREV = re.compile(r"\b(?:no|nos|rs|e\.g|i\.e|etc|vs|approx|dept|inc|ltd|co|mr|mrs|ms|dr|st|sr|jr|fig|cl|sec)\.$", re.I)


def split_sentences(text: str) -> list[tuple[int, int]]:
    spans = []
    start = 0
    for m in re.finditer(r"[.;!?](?=\s+[A-Z0-9\"(])", text):
        end = m.end()
        if ABBREV.search(text[start:end]):
            continue
        if end - start > 2:
            spans.append((start, end))
        start = end
        while start < len(text) and text[start].isspace():
            start += 1
    if start < len(text) and text[start:].strip():
        spans.append((start, len(text)))
    return spans


def _paragraph_units(block: dict, title: str) -> list[dict]:
    lines = block["lines"]
    text = ""
    offsets = []  # (start, end, bbox) per line in the joined text
    for ln in lines:
        t = ln["text"]
        if text.endswith("-") and t[:1].islower():
            text = text[:-1]
            s = len(text)
        else:
            if text:
                text += " "
            s = len(text)
        text += t
        offsets.append((s, len(text), ln["bbox"]))
    sentences = split_sentences(text)
    units = []
    for i, (a, b) in enumerate(sentences):
        boxes = [bb for (s, e, bb) in offsets if s < b and e > a]
        lo, hi = max(0, i - 2), min(len(sentences), i + 3)
        context = text if len(text) <= 1400 else text[sentences[lo][0] : sentences[hi - 1][1]]
        units.append({"kind": "sentence", "text": text[a:b].strip(), "context": context, "boxes": boxes})
    return units


def _table_units(block: dict) -> list[dict]:
    header = block.get("header") or []
    units = []
    head_txt = " | ".join(h or "" for h in header)
    for r in block["rows"]:
        parts = []
        for i, cell in enumerate(r["cells"]):
            if cell is None or cell.startswith("⟦"):
                continue
            h = header[i] if i < len(header) and header[i] else None
            parts.append(f"{h}: {cell}" if h else cell)
        if not parts:
            continue
        row_txt = " | ".join(c if c is not None else "" for c in r["cells"])
        units.append(
            {
                "kind": "table_row",
                "text": " | ".join(parts),
                "context": (head_txt + "\n" if head_txt else "") + row_txt,
                "boxes": [r["bbox"]],
            }
        )
    return units


def build_units(pages: list[dict], title: str) -> list[dict]:
    units: list[dict] = []
    for p in pages:
        for b in p["blocks"]:
            section = b.get("section") or ""
            heading = f"{title} > {section}" if section else title
            if b["type"] == "paragraph":
                produced = _paragraph_units(b, title)
            elif b["type"] == "table":
                produced = _table_units(b)
                heading = heading + (" > " + " | ".join(h or "" for h in b["header"]) if b.get("header") else "")
            elif b["type"] == "annotation":
                if any("ambiguous" in ln.get("flags", []) for ln in b["lines"]):
                    continue
                produced = [{"kind": "annotation", "text": "Handwritten note: " + b["text"], "context": b["text"], "boxes": [b["bbox"]], "flags": "handwritten"}]
            elif b["type"] == "heading":
                produced = [{"kind": "heading", "text": b["text"], "context": b["text"], "boxes": [b["bbox"]]}]
            else:  # "lines": key-value lines etc.
                lines = [ln for ln in b["lines"] if "ambiguous" not in ln.get("flags", [])]
                ctx = "\n".join(ln["text"] for ln in lines)
                produced = [{"kind": "line", "text": ln["text"], "context": ctx[:1400], "boxes": [ln["bbox"]]} for ln in lines]
            for u in produced:
                if not u["text"].strip():
                    continue
                boxes = u.pop("boxes")
                bbox = [min(x[0] for x in boxes), min(x[1] for x in boxes), max(x[2] for x in boxes), max(x[3] for x in boxes)] if boxes else b["bbox"]
                units.append(
                    u
                    | {
                        "page_no": p["page_no"],
                        "heading": heading,
                        "block_id": b["id"],
                        "bbox": bbox,
                        "flags": u.get("flags", ""),
                    }
                )
    for i, u in enumerate(units):
        u["ord"] = i
    return units


def build_facts(structured: dict) -> list[dict]:
    facts = []
    for p in structured.get("parties", []):
        src = p["sources"].get("name") or p["sources"].get("gstin") or {}
        facts.append(
            {
                "kind": "party",
                "role": p["role"],
                "name": p.get("name"),
                "value": p.get("gstin"),
                "page_no": src.get("page"),
                "bbox": src.get("bbox"),
                "anchor": src.get("anchor"),
                "extra": {
                    "gstin_raw": p.get("gstin_raw"),
                    "gstin_valid_format": p.get("gstin_valid_format"),
                    "gstin_source": p["sources"].get("gstin"),
                    "aliases": p.get("aliases", []),
                    "stated_in_section": p.get("stated_in_section"),
                },
            }
        )
    for r in structured.get("registrations", []):
        src = r.get("sources", {}).get("legal_name") or r.get("sources", {}).get("gstin") or {}
        facts.append(
            {
                "kind": "registration",
                "role": "gst_registrant",
                "name": r.get("legal_name"),
                "value": r.get("gstin"),
                "page_no": src.get("page"),
                "bbox": src.get("bbox"),
                "anchor": src.get("anchor"),
                "extra": {"trade_name": r.get("trade_name"), "gstin_source": r.get("sources", {}).get("gstin"), "activity": r.get("activity")},
            }
        )
    inv = structured.get("invoice")
    if inv:
        src = (inv.get("invoice_number") or {}).get("source") or {}
        facts.append(
            {
                "kind": "invoice",
                "role": structured.get("doc_type"),
                "name": (inv.get("vendor") or {}).get("value"),
                "value": (inv.get("invoice_number") or {}).get("value"),
                "page_no": src.get("page"),
                "bbox": src.get("bbox"),
                "anchor": src.get("anchor"),
                "extra": {
                    "total": inv.get("total"),
                    "currency": (inv.get("currency") or {}).get("value"),
                    "date": (inv.get("date") or {}).get("value"),
                    "descriptions": sorted({i["description"] for i in inv.get("line_items", []) if i.get("description")})[:200],
                },
            }
        )
    return facts


def publish_document(conn: sqlite3.Connection, doc: dict, pages: list[dict], structured: dict) -> int:
    """Atomically replace the document's units/facts and mark it ready. Returns the new index version."""
    title = structured.get("title") or doc["filename"]
    units = build_units(pages, title)
    facts = build_facts(structured)
    scope = "c" + doc["client_id"].split("_", 1)[-1]
    with transaction(conn):
        conn.execute("DELETE FROM units_fts WHERE rowid IN (SELECT id FROM units WHERE document_id = ?)", (doc["id"],))
        conn.execute("DELETE FROM units WHERE document_id = ?", (doc["id"],))
        conn.execute("DELETE FROM facts WHERE document_id = ?", (doc["id"],))
        for u in units:
            cur = conn.execute(
                "INSERT INTO units (document_id, client_id, firm_id, page_no, ord, kind, text, heading, context, block_id, bbox, flags)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (doc["id"], doc["client_id"], doc["firm_id"], u["page_no"], u["ord"], u["kind"], u["text"], u["heading"], u["context"], u["block_id"], json.dumps(u["bbox"]), u["flags"]),
            )
            conn.execute("INSERT INTO units_fts (rowid, text, heading, scope) VALUES (?,?,?,?)", (cur.lastrowid, u["text"], u["heading"], scope))
        for f in facts:
            conn.execute(
                "INSERT INTO facts (document_id, client_id, firm_id, kind, role, name, value, page_no, bbox, anchor, extra) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (doc["id"], doc["client_id"], doc["firm_id"], f["kind"], f["role"], f["name"], f["value"], f["page_no"], json.dumps(f["bbox"]), f["anchor"], json.dumps(f["extra"])),
            )
        ts = now()
        conn.execute(
            "UPDATE documents SET status='ready', stage=NULL, failed_stage=NULL, error=NULL, ready_at=?, updated_at=?, doc_type=?, title=? WHERE id=?",
            (ts, ts, structured.get("doc_type"), title, doc["id"]),
        )
        version = bump_index_version(conn, doc["client_id"])
    return version


def bump_index_version(conn: sqlite3.Connection, client_id: str) -> int:
    conn.execute(
        "INSERT INTO client_index_state (client_id, version, updated_at) VALUES (?, 1, ?) "
        "ON CONFLICT(client_id) DO UPDATE SET version = version + 1, updated_at = excluded.updated_at",
        (client_id, now()),
    )
    return conn.execute("SELECT version FROM client_index_state WHERE client_id=?", (client_id,)).fetchone()[0]


def remove_document_from_index(conn: sqlite3.Connection, document_id: str, client_id: str) -> None:
    conn.execute("DELETE FROM units_fts WHERE rowid IN (SELECT id FROM units WHERE document_id = ?)", (document_id,))
    conn.execute("DELETE FROM units WHERE document_id = ?", (document_id,))
    conn.execute("DELETE FROM facts WHERE document_id = ?", (document_id,))
    bump_index_version(conn, client_id)
