"""Ranked evidence retrieval inside one client workspace.

Stage 1 (recall): SQLite FTS5 BM25 over units. The MATCH expression always carries the workspace scope
token, so the full-text engine itself only considers that client's units; the SQL join additionally
checks client_id/firm_id and that the parent document is `ready` (defence in depth).

Stage 2 (precision rerank, per candidate):
  * IDF-weighted coverage of the question's content terms in the unit itself (line/clause level);
  * coverage in the unit's parent context + section heading (explains *why* the clause is relevant);
  * answer-type match: a deadline question prefers units that contain a duration, a GSTIN question
    units that contain a GSTIN, an amount question units with an amount;
  * normalised BM25.
This is what lets the specific clause in the middle of a long agreement outrank an early clause that
shares vocabulary but lacks the qualifier (e.g. "temperature-controlled") or the answer itself.
"""
from __future__ import annotations

import json
import math
import re
import sqlite3
from dataclasses import dataclass, field

from ..extraction.structured import GSTIN_RE
from .text import content_terms, fts_query, raw_content_tokens, stem

DURATION_RE = re.compile(
    r"\b(\d{1,4})\s*[- ]?\s*(calendar|business|working|clear)?\s*[- ]?\s*(day|days|hours?|weeks?|months?|years?)\b", re.I
)
DATE_RE = re.compile(r"\b\d{1,2}[ /.-](?:\d{1,2}|[A-Za-z]{3,9})[ /.-]\d{2,4}\b")
MONEY_RE = re.compile(r"(?:INR|Rs\.?|₹|\$|USD|EUR)\s?\d[\d,]*(?:\.\d+)?|\b\d{1,3}(?:,\d{2,3})+(?:\.\d{2})\b")

QTYPE_PATTERNS = {
    "deadline": re.compile(r"\b(deadline|when must|when should|how soon|how many days|within|how long|time limit|time-limit|by when|due date|cut-?off|filing interval|days?|period|window|limitation)\b", re.I),
    "gstin": re.compile(r"\b(gstin|gst\s*(no|number|id)|tax\s*id|registration\s*number)\b", re.I),
    "amount": re.compile(r"\b(total|amount|how much|price|cost|value|sum|payable|due)\b", re.I),
}


def question_type(q: str) -> str | None:
    for name in ("deadline", "gstin", "amount"):
        if QTYPE_PATTERNS[name].search(q):
            return name
    return None


def typed_values(text: str, qtype: str | None) -> list[str]:
    if qtype == "deadline":
        return [m.group(0) for m in DURATION_RE.finditer(text)]
    if qtype == "gstin":
        return GSTIN_RE.findall(text)
    if qtype == "amount":
        return MONEY_RE.findall(text)
    return []


@dataclass
class Hit:
    unit_id: int
    document_id: str
    filename: str
    title: str
    doc_type: str | None
    page_no: int
    kind: str
    text: str
    heading: str
    context: str
    block_id: str
    bbox: list[float]
    flags: str
    bm25: float
    score: float = 0.0
    cov_unit: float = 0.0
    cov_ctx: float = 0.0
    type_match: bool = False
    values: list[str] = field(default_factory=list)

    def public(self) -> dict:
        return {
            "unit_id": self.unit_id,
            "document_id": self.document_id,
            "filename": self.filename,
            "title": self.title,
            "doc_type": self.doc_type,
            "page": self.page_no,
            "kind": self.kind,
            "text": self.text,
            "section": self.heading,
            "context": self.context,
            "bbox": self.bbox,
            "score": round(self.score, 4),
            "signals": {"bm25": round(self.bm25, 3), "coverage_line": round(self.cov_unit, 3), "coverage_context": round(self.cov_ctx, 3), "answer_type_match": self.type_match},
        }


def scope_token(client_id: str) -> str:
    return "c" + client_id.split("_", 1)[-1]


def _match_expr(client_id: str, terms: list[str]) -> str:
    return f'scope : "{scope_token(client_id)}" AND {{text heading}} : ({fts_query(terms)})'


def term_idf(conn: sqlite3.Connection, client_id: str, terms: list[str]) -> dict[str, float]:
    total = conn.execute("SELECT count(*) FROM units WHERE client_id=?", (client_id,)).fetchone()[0] or 1
    out = {}
    for t in terms:
        df = conn.execute("SELECT count(*) FROM units_fts WHERE units_fts MATCH ?", (_match_expr(client_id, [t]),)).fetchone()[0]
        out[t] = math.log((total - df + 0.5) / (df + 0.5) + 1.0) if df else math.log(total + 1.0) + 1.0
    return out


def search(
    conn: sqlite3.Connection,
    firm_id: str,
    client_id: str,
    query: str,
    document_id: str | None = None,
    limit: int = 10,
    candidates: int = 300,
    qtype: str | None = "auto",
) -> list[Hit]:
    raw_terms = raw_content_tokens(query)[:20]
    if not raw_terms:
        return []
    if qtype == "auto":
        qtype = question_type(query)
    params: list = [_match_expr(client_id, raw_terms), client_id, firm_id]
    doc_filter = ""
    if document_id:
        doc_filter = " AND u.document_id = ?"
        params.append(document_id)
    rows = conn.execute(
        "SELECT u.*, d.filename, d.title AS doc_title, d.doc_type, bm25(units_fts, 1.0, 0.35, 0.0) AS bm "
        "FROM units_fts JOIN units u ON u.id = units_fts.rowid JOIN documents d ON d.id = u.document_id "
        "WHERE units_fts MATCH ? AND u.client_id = ? AND u.firm_id = ? AND d.client_id = u.client_id AND d.status = 'ready'"
        + doc_filter
        + f" ORDER BY bm LIMIT {int(candidates)}",
        params,
    ).fetchall()
    if not rows:
        return []
    idf = term_idf(conn, client_id, raw_terms)
    stems = {t: stem(t) for t in raw_terms}
    idf_total = sum(idf.values()) or 1.0
    best_bm = min(r["bm"] for r in rows)
    hits = []
    for r in rows:
        unit_terms = set(content_terms(r["text"]))
        ctx_terms = unit_terms | set(content_terms(r["context"])) | set(content_terms(r["heading"]))
        cov_u = sum(idf[t] for t in raw_terms if stems[t] in unit_terms) / idf_total
        cov_c = sum(idf[t] for t in raw_terms if stems[t] in ctx_terms) / idf_total
        values = typed_values(r["text"], qtype)
        bmn = (r["bm"] / best_bm) if best_bm < 0 else 0.0
        score = 0.30 * bmn + 0.95 * cov_u + 0.65 * cov_c + (0.45 if values else 0.0)
        if r["kind"] == "heading":
            score -= 0.25
        hits.append(
            Hit(
                unit_id=r["id"],
                document_id=r["document_id"],
                filename=r["filename"],
                title=r["doc_title"] or r["filename"],
                doc_type=r["doc_type"],
                page_no=r["page_no"],
                kind=r["kind"],
                text=r["text"],
                heading=r["heading"],
                context=r["context"],
                block_id=r["block_id"],
                bbox=json.loads(r["bbox"]),
                flags=r["flags"],
                bm25=-r["bm"],
                score=score,
                cov_unit=cov_u,
                cov_ctx=cov_c,
                type_match=bool(values),
                values=values,
            )
        )
    hits.sort(key=lambda h: (-h.score, h.document_id, h.page_no, h.unit_id))
    return hits[:limit] if limit else hits


def is_supported(hit: Hit) -> bool:
    """Evidence gate for answering at all. Below this the honest answer is 'not found'."""
    return hit.cov_ctx >= 0.5 and hit.cov_unit >= 0.2
