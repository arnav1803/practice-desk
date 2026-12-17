"""Evidence-backed answers. Deterministic and extractive: every sentence is either quoted from a cited
passage or assembled from extracted fields that carry their own citation. Nothing is inferred beyond
what the documents state.

Two paths:
  * Entity path - questions about who supplied / manufactured / was billed, and GSTINs. Uses the
    extracted party roles (seller, bill-to, consignee, manufacturer) and GST registration records, and
    keeps the roles separate: a seller's GSTIN is never reported as the manufacturer's.
  * Retrieval path - everything else (clauses, deadlines, amounts...). Ranked line/clause evidence,
    parent context, other documents the question names, and conflicting values with precedence text.
If evidence is insufficient the answer is "Not found in the indexed documents."
"""
from __future__ import annotations

import json
import re
import sqlite3

from .retrieve import DURATION_RE, Hit, is_supported, question_type, search, typed_values
from .text import content_terms, raw_content_tokens, stem

NOT_FOUND = "Not found in the indexed documents."

INTENT_RX = {
    "supplier": re.compile(r"\b(suppl(y|ies|ied|ier|iers)|seller|sold|vendors?|bought|purchased|billed\s+from)\b", re.I),
    "manufacturer": re.compile(r"\b(manufactur\w*|made\s+by|maker|produced|producer)\b", re.I),
    # "GST" alone (e.g. "how much GST was charged?") is a tax-amount question, not a registration lookup.
    "gstin": re.compile(r"\b(gstins?|gst\s*(no\.?|number|id|registra\w*)|registered\s+under\s+gst|tax\s+registration)\b", re.I),
    "buyer": re.compile(r"\b(bill(ed)?[- ]to|buyer|customer)\b", re.I),
}
ENTITY_VOCAB = set(
    """who whose supplied supply supplies supplier suppliers sold seller sellers vendor vendors bought purchased purchase
    manufactured manufacture manufacturer manufacturers maker made produced producer gstin gst number registration registered
    registrant belongs belong belonging listed cite citing bill bills invoice invoices separately it its them their stock items
    goods buyer customer billed shown printed name names identify identifies""".split()
)
DOC_TYPE_WORDS = {
    "agreement": ("agreement", "contract"),
    "notice": ("notice",),
    "invoice": ("invoice", "bill"),
    "credit_note": ("credit note",),
    "gst_registration": ("registration",),
    "register": ("register",),
}
PRECEDENCE_RX = re.compile(
    r"[^.]*\b(overrides?|supersedes?|takes precedence|prevails?|in place of|instead of|does not amend|do not amend|amend(s|ed|ment)?|applies to [^.]* only|does not (change|state))\b[^.]*\.",
    re.I,
)
OPERATIVE_RX = re.compile(r"\b(within|no later than|not later than|must be (received|filed|submitted|made|raised|logged)|shall (log|file|submit|notify))\b", re.I)
RULE_CUES = {"deadline": re.compile(r"\b(deadline|within|no later than|not later than|time limit|must|shall|expires?|period)\b", re.I)}


def is_rule_value(h: Hit, qtype: str | None) -> bool:
    """A duration only competes as a deadline if it is phrased as a rule, not as an event duration."""
    rx = RULE_CUES.get(qtype or "")
    return bool(rx.search(h.text)) if rx else True


CORP_SUFFIX = {"pvt", "private", "ltd", "limited", "llp", "inc", "co", "company", "the", "and", "&"}


class Citations:
    def __init__(self, client_id: str):
        self.client_id = client_id
        self.items: list[dict] = []
        self._index: dict[tuple, int] = {}

    def add(self, document_id: str, doc_meta: dict, page: int | None, bbox, anchor: str | None, section: str = "", context: str = "", role: str = "") -> int:
        key = (document_id, page, (anchor or "")[:120])
        if key in self._index:
            return self._index[key]
        n = len(self.items) + 1
        self.items.append(
            {
                "n": n,
                "document_id": document_id,
                "filename": doc_meta.get("filename"),
                "title": doc_meta.get("title"),
                "doc_type": doc_meta.get("doc_type"),
                "page": page,
                "bbox": bbox,
                "anchor": anchor,
                "section": section,
                "context": context,
                "role": role,
                "open_url": f"/api/clients/{self.client_id}/documents/{document_id}/pages/{page}/image"
                + (f"?hl={','.join(str(x) for x in bbox)}" if bbox else ""),
            }
        )
        self._index[key] = n
        return n

    def add_hit(self, hit: Hit, docs: dict, role: str = "") -> int:
        return self.add(hit.document_id, docs.get(hit.document_id, {}), hit.page_no, hit.bbox, hit.text, hit.heading, hit.context, role)


def _doc_meta(conn: sqlite3.Connection, client_id: str) -> tuple[dict, list[dict]]:
    rows = conn.execute("SELECT id, filename, title, doc_type, status FROM documents WHERE client_id=?", (client_id,)).fetchall()
    ready = {r["id"]: dict(r) for r in rows if r["status"] == "ready"}
    pending = [dict(r) for r in rows if r["status"] in ("queued", "processing")]
    return ready, pending


def _name_tokens(name: str | None) -> set[str]:
    return {t for t in raw_content_tokens(name or "") if t not in CORP_SUFFIX}


def same_entity(a: str | None, b: str | None) -> bool:
    ta, tb = _name_tokens(a), _name_tokens(b)
    if not ta or not tb:
        return False
    return len(ta & tb) / len(ta | tb) >= 0.6


# ---------------------------------------------------------------- entity path


def _segments(question: str) -> list[str]:
    parts = re.split(r"[?;]|,|\.\s|\band\b", question)
    return [p.strip() for p in parts if p and p.strip()]


def _parse_entity_question(question: str) -> dict | None:
    intents = {k for k, rx in INTENT_RX.items() if rx.search(question)}
    if not intents & {"supplier", "manufacturer", "gstin", "buyer"}:
        return None
    products: list[list[str]] = []
    gstin_targets: list[tuple[str, list[str] | None]] = []
    for seg in _segments(question):
        if re.match(r"^\s*(cite|citing|show|include)\b", seg, re.I):
            continue
        toks = [t for t in raw_content_tokens(seg) if t not in ENTITY_VOCAB and not t.isdigit()]
        if toks and toks not in products:
            products.append(toks)
        if INTENT_RX["gstin"].search(seg):
            if INTENT_RX["manufacturer"].search(seg):
                role = "manufacturer"
            elif INTENT_RX["buyer"].search(seg):
                role = "buyer"
            elif INTENT_RX["supplier"].search(seg):
                role = "seller"
            else:
                role = "manufacturer" if "manufacturer" in intents and "supplier" not in intents else "seller"
            gstin_targets.append((role, toks or None))
    return {"intents": intents, "products": products, "gstin_targets": gstin_targets}


def _load_invoices(conn: sqlite3.Connection, client_id: str, ready: dict, document_id: str | None) -> list[dict]:
    out = []
    rows = conn.execute(
        "SELECT e.document_id, e.result_json FROM extractions e JOIN documents d ON d.id = e.document_id "
        "WHERE d.client_id = ? AND d.status = 'ready' AND d.doc_type IN ('invoice','credit_note')",
        (client_id,),
    ).fetchall()
    for r in rows:
        if r["document_id"] not in ready or (document_id and r["document_id"] != document_id):
            continue
        res = json.loads(r["result_json"])
        out.append({"document_id": r["document_id"], "structured": res, "meta": ready[r["document_id"]]})
    return out


def _registrations(conn: sqlite3.Connection, client_id: str, ready: dict) -> list[dict]:
    rows = conn.execute("SELECT * FROM facts WHERE client_id=? AND kind='registration'", (client_id,)).fetchall()
    out = []
    for r in rows:
        if r["document_id"] in ready:
            d = dict(r)
            d["extra"] = json.loads(d["extra"] or "{}")
            d["bbox"] = json.loads(d["bbox"]) if d["bbox"] else None
            out.append(d)
    return out


def _product_score(inv: dict, toks: list[str]) -> tuple[float, str | None]:
    stems = [stem(t) for t in toks]
    items = (inv["structured"].get("invoice") or {}).get("line_items", [])
    need = max(1, (len(stems) + 1) // 2)
    matched = []
    for it in items:
        dterms = set(content_terms(it.get("description") or ""))
        if sum(1 for s in stems if s in dterms) >= need:
            matched.append(it)
    frac = len(matched) / len(items) if items else 0.0
    seller = next((p for p in inv["structured"].get("parties", []) if p["role"] == "seller"), None)
    name_terms = set(content_terms((seller or {}).get("name") or ""))
    bonus = 0.3 if any(s in name_terms for s in stems) else 0.0
    example = matched[0]["description"] if matched else None
    return frac + bonus, example


def _party(inv: dict, role: str) -> dict | None:
    return next((p for p in inv["structured"].get("parties", []) if p["role"] == role and p.get("name")), None)


def entity_answer(conn: sqlite3.Connection, firm_id: str, client_id: str, question: str, document_id: str | None) -> dict | None:
    parsed = _parse_entity_question(question)
    if parsed is None:
        return None
    ready, pending = _doc_meta(conn, client_id)
    invoices = _load_invoices(conn, client_id, ready, document_id)
    if not invoices:
        return None
    regs = _registrations(conn, client_id, ready)
    cites = Citations(client_id)
    intents = parsed["intents"]
    products = parsed["products"] or [[]]
    lines: list[str] = []
    claims: list[dict] = []
    found_any = False

    def cite_src(inv: dict, src: dict | None, role: str) -> str:
        if not src:
            return ""
        return f"[{cites.add(inv['document_id'], inv['meta'], src.get('page'), src.get('bbox'), src.get('anchor'), role=role)}]"

    for toks in products:
        label = " ".join(toks) if toks else "All bills"
        if toks:
            scored = [(inv, *_product_score(inv, toks)) for inv in invoices]
            scored = [s for s in scored if s[1] > 0]
            scored.sort(key=lambda s: -s[1])
        else:
            scored = [(inv, 1.0, None) for inv in invoices if inv["structured"]["doc_type"] == "invoice"]
        if not scored:
            lines.append(f"**{label.capitalize()}**: {NOT_FOUND} No ready bill in this workspace has line items or a supplier matching '{label}'.")
            claims.append({"topic": label, "status": "not_found"})
            continue
        best = scored[0][1]
        primary = [s for s in scored if s[1] >= 0.6 * best]
        secondary = [s for s in scored if s[1] < 0.6 * best]
        # Prefer invoices over credit notes as the "supplier's bill"; keep credit notes as related evidence.
        primary.sort(key=lambda s: (s[0]["structured"]["doc_type"] != "invoice", -s[1]))
        lines.append(f"**{label.capitalize()}**")
        invoice_sellers = {(_party(i, "seller") or {}).get("name") for i, _, _ in primary if i["structured"]["doc_type"] == "invoice"}
        for inv, score, example in primary:
            found_any = True
            st = inv["structured"]
            inv_no = ((st.get("invoice") or {}).get("invoice_number") or {}).get("value") or inv["meta"]["filename"]
            kind = "credit note" if st["doc_type"] == "credit_note" else "bill"
            seller = _party(inv, "seller")
            manu = _party(inv, "manufacturer")
            buyer = _party(inv, "buyer")
            if kind == "credit note" and seller and seller["name"] in invoice_sellers:
                ref = ((st.get("invoice") or {}).get("references_invoice") or {})
                c = cite_src(inv, ref.get("source") or seller["sources"].get("name"), "related_credit_note")
                lines.append(f"- Related credit note **{inv_no}** from the same supplier ({seller['name']})" + (f", referencing invoice {ref['value']}" if ref.get("value") else "") + f" {c}")
                continue
            head = f"- From {kind} **{inv_no}** ({inv['meta']['filename']})"
            if example:
                head += f", e.g. line \"{example}\""
            lines.append(head + ":")
            if "supplier" in intents or "gstin" in intents or "manufacturer" in intents:
                if seller:
                    c = cite_src(inv, seller["sources"].get("name"), "seller")
                    lines.append(f"  - Supplier (seller on the {kind}): **{seller['name']}** {c}")
                    claims.append({"topic": label, "role": "seller", "value": seller["name"], "document_id": inv["document_id"]})
                else:
                    lines.append(f"  - Supplier: the {kind} does not identify a seller section. {NOT_FOUND}")
            if "manufacturer" in intents:
                if manu:
                    c = cite_src(inv, manu["sources"].get("name"), "manufacturer")
                    lines.append(f"  - Manufacturer (as stated on the {kind}): **{manu['name']}** {c}")
                    claims.append({"topic": label, "role": "manufacturer", "value": manu["name"], "document_id": inv["document_id"]})
                else:
                    lines.append(f"  - Manufacturer: the {kind} does not name a manufacturer. {NOT_FOUND}")
            for role, targets in parsed["gstin_targets"]:
                if targets and not any(stem(t) in {stem(x) for x in toks} for t in targets):
                    continue
                lines.extend(_gstin_lines(role, inv, kind, seller, manu, buyer, regs, ready, cites, cite_src, claims, label))
            if buyer:
                c = cite_src(inv, buyer["sources"].get("name"), "bill_to")
                lines.append(f"  - Bill-to party (buyer, not a supplier): {buyer['name']} {c}")
        for inv, score, example in secondary[:3]:
            st = inv["structured"]
            inv_no = ((st.get("invoice") or {}).get("invoice_number") or {}).get("value") or inv["meta"]["filename"]
            seller = _party(inv, "seller")
            src = (seller or {}).get("sources", {}).get("name")
            lines.append(
                f"- Also mentions '{label}' in a few lines (weaker match): {inv_no} from {seller['name'] if seller else 'unknown seller'}"
                + (f", e.g. \"{example}\"" if example else "")
                + f" {cite_src(inv, src, 'seller')}"
            )
    if not found_any:
        return {
            "status": "not_found",
            "answer": "\n".join(lines) or NOT_FOUND,
            "mode": "entity",
            "citations": cites.items,
            "claims": claims,
            "pending_documents": [p["filename"] for p in pending],
        }
    return {
        "status": "answered" if all(c.get("status") != "not_found" for c in claims) else "partial",
        "answer": "\n".join(lines),
        "mode": "entity",
        "citations": cites.items,
        "claims": claims,
        "pending_documents": [p["filename"] for p in pending],
    }


# ---------------------------------------------------------------- amounts path

# "What is the grand total?", "How much is the steel invoice for?", "taxable value of RM-071", "how much IGST?"
AMOUNT_RX = re.compile(
    r"\b(grand\s+total|total|amount\s+(due|payable)|how\s+much|invoice\s+(value|amount)|payable|balance\s+due|"
    r"sub\s*-?total|taxable\s+value|net\s+amount|value\s+of\s+the\s+(bill|invoice)|bill\s+(value|amount))\b",
    re.I,
)
SUBTOTAL_RX = re.compile(r"\b(sub\s*-?total|taxable\s+value|before\s+tax|net\s+taxable|net\s+amount)\b", re.I)
# "tax invoice" names the document type, and "GST number" is a registration lookup: neither asks for a tax amount.
TAX_RX = re.compile(r"\b(gst|igst|cgst|sgst|utgst|cess|tax(es)?)\b(?!\s*(no\.?|number|id|registra\w*|invoice|bill))", re.I)
# The amount including tax, even though a tax word appears ("total including GST", "amount due after tax").
TOTAL_WITH_TAX_RX = re.compile(r"\b(grand\s+total|total\s+(amount|payable|due|value)|amount\s+(due|payable)|including|incl\.?|inclusive|after\s+tax|with\s+tax)\b", re.I)
QUANTITY_RX = re.compile(r"\b(quantit\w*|qty|units?|pieces|pcs|weight|kgs?|tonnes?|how\s+many)\b", re.I)
AMOUNT_VOCAB = set(
    """what whats how much many grand total totals amount amounts due payable invoice invoices bill bills value net
    sub subtotal taxable before tax taxes gst igst cgst sgst cess balance charged charge printed show give tell the of for
    on in is was are a an this that these those each all document documents copy""".split()
)


def _fmt_amount(value: float, currency: str | None) -> str:
    return f"{currency + ' ' if currency else ''}{value:,.2f}"


def amount_answer(conn: sqlite3.Connection, firm_id: str, client_id: str, question: str, document_id: str | None) -> dict | None:
    """Totals, subtotals and tax amounts come from the extracted invoice fields, which carry the printed value,
    its source region and the reconciliation result. The printed value is reported as printed; a mismatch is
    shown next to it, never "corrected". Returns None when the question is not about an invoice amount, so
    retrieval answers it instead (for example an amount inside an agreement)."""
    if not AMOUNT_RX.search(question) and not TAX_RX.search(question):
        return None
    if not re.search(r"\b(how\s+much|total|amount|value|payable|due|charged)\b", question, re.I) or QUANTITY_RX.search(question):
        return None
    ready, pending = _doc_meta(conn, client_id)
    invoices = _load_invoices(conn, client_id, ready, document_id)
    if not invoices:
        return None
    named = _mentioned_docs(question, ready) if not document_id else []
    if named and not any(n in {i["document_id"] for i in invoices} for n in named):
        return None  # the question points at a non-invoice document (e.g. an agreement)
    if SUBTOTAL_RX.search(question):
        want = "subtotal"
    elif TAX_RX.search(question) and not TOTAL_WITH_TAX_RX.search(question):
        want = "tax"
    else:
        want = "total"

    # Which bills: scoped document, explicitly named ones, then line-item / supplier / title matches, else all.
    # Bills can be named by their printed number ("RM-071"), which is not in the filename.
    idents = {m.group(0).lower() for m in IDENT_RX.finditer(question)}
    by_number = [i for i in invoices if (((i["structured"].get("invoice") or {}).get("invoice_number") or {}).get("value") or "").lower() in idents]
    ident_toks = {t for i in idents for t in raw_content_tokens(i)}
    toks = [t for t in raw_content_tokens(question) if t not in AMOUNT_VOCAB and t not in ident_toks and not t.isdigit()]
    chosen = by_number or ([i for i in invoices if i["document_id"] in named] if named else [])
    if idents and not chosen and not toks:
        return {
            "status": "not_found",
            "answer": f"{NOT_FOUND} No ready bill in this workspace is numbered {', '.join(sorted(m.upper() for m in idents))}.",
            "mode": "amount",
            "citations": [],
            "pending_documents": [p["filename"] for p in pending],
        }
    if not chosen and toks:
        scored = []
        for inv in invoices:
            score, _ = _product_score(inv, toks)
            title_terms = set(content_terms(re.sub(r"[_.]", " ", f"{inv['meta'].get('title') or ''} {inv['meta']['filename']}")))
            score += 0.5 * sum(1 for t in toks if stem(t) in title_terms) / len(toks)
            if score > 0:
                scored.append((score, inv))
        if scored:
            best = max(s for s, _ in scored)
            chosen = [inv for s, inv in sorted(scored, key=lambda x: -x[0]) if s >= 0.6 * best]
        else:
            return {
                "status": "not_found",
                "answer": f"{NOT_FOUND} No ready bill in this workspace matches '{' '.join(toks)}'.",
                "mode": "amount",
                "citations": [],
                "pending_documents": [p["filename"] for p in pending],
            }
    if not chosen:
        chosen = invoices
    chosen.sort(key=lambda i: (i["structured"]["doc_type"] != "invoice", i["meta"]["filename"]))

    cites = Citations(client_id)
    lines: list[str] = []
    claims: list[dict] = []
    label = {"total": "Total", "subtotal": "Subtotal (before tax)", "tax": "Tax"}[want]
    for inv in chosen:
        st = inv["structured"]
        fields = st.get("invoice") or {}
        cur = (fields.get("currency") or {}).get("value")
        inv_no = (fields.get("invoice_number") or {}).get("value") or inv["meta"]["filename"]
        kind = "Credit note" if st["doc_type"] == "credit_note" else "Bill"
        head = f"{kind} **{inv_no}** ({inv['meta']['filename']})"

        def cite(src: dict | None, role: str) -> str:
            if not src:
                return ""
            return f" [{cites.add(inv['document_id'], inv['meta'], src.get('page'), src.get('bbox'), src.get('anchor'), role=role)}]"

        if want == "tax":
            taxes = fields.get("taxes") or []
            if not taxes:
                lines.append(f"- {head}: no tax line is printed. {NOT_FOUND}")
                claims.append({"document_id": inv["document_id"], "field": "taxes", "status": "not_found"})
                continue
            parts = [f"{t.get('label') or 'Tax'} **{_fmt_amount(t['value'], cur)}**{cite(t.get('source'), 'tax')}" for t in taxes if t.get("value") is not None]
            lines.append(f"- {head}: " + "; ".join(parts))
            claims.extend({"document_id": inv["document_id"], "field": "tax", "label": t.get("label"), "value": t.get("value")} for t in taxes)
            continue
        f = fields.get(want)
        if not f or f.get("value") is None:
            lines.append(f"- {head}: no {label.lower()} is printed. {NOT_FOUND}")
            claims.append({"document_id": inv["document_id"], "field": want, "status": "not_found"})
        else:
            printed_label = f" (printed as '{f['label']}')" if f.get("label") else ""
            lines.append(f"- {head}: **{_fmt_amount(f['value'], cur)}**{printed_label}, p.{(f.get('source') or {}).get('page')}{cite(f.get('source'), want)}")
            claims.append({"document_id": inv["document_id"], "field": want, "value": f["value"], "currency": cur})
        if want == "total":
            for w in st.get("warnings", []):
                if w.get("code") in ("total_mismatch", "total_missing", "missing_row_amounts"):
                    lines.append(f"  - Check: {w['message']}")

    found = [c for c in claims if c.get("status") != "not_found"]
    title = f"**{label}**" + (" by bill" if len(chosen) > 1 else "")
    return {
        "status": "answered" if len(found) == len(claims) else ("partial" if found else "not_found"),
        "answer": "\n".join([title] + lines) if found else "\n".join(lines) or NOT_FOUND,
        "mode": "amount",
        "citations": cites.items,
        "claims": claims,
        "pending_documents": [p["filename"] for p in pending],
    }


def _gstin_lines(role, inv, kind, seller, manu, buyer, regs, ready, cites, cite_src, claims, label) -> list[str]:
    out = []
    if role == "seller":
        if seller and seller.get("gstin"):
            c = cite_src(inv, seller["sources"].get("gstin"), "seller_gstin")
            out.append(f"  - GSTIN listed for the supplier {seller['name']}: **{seller['gstin']}** {c}")
            claims.append({"topic": label, "role": "seller_gstin", "value": seller["gstin"], "document_id": inv["document_id"]})
        elif seller and seller.get("gstin_raw"):
            c = cite_src(inv, seller["sources"].get("gstin"), "seller_gstin")
            out.append(f"  - The supplier's GSTIN field reads '{seller['gstin_raw']}', which is not a valid GSTIN format {c}. Not reported as a GSTIN.")
        else:
            out.append(f"  - Supplier GSTIN: {NOT_FOUND}")
            claims.append({"topic": label, "role": "seller_gstin", "status": "not_found"})
    elif role == "buyer":
        g = (buyer or {}).get("gstin")
        if g:
            out.append(f"  - Bill-to GSTIN: **{g}** {cite_src(inv, buyer['sources'].get('gstin'), 'buyer_gstin')}")
        else:
            raw = (buyer or {}).get("gstin_raw")
            out.append(f"  - Bill-to GSTIN: {NOT_FOUND}" + (f" (field reads '{raw}', not a valid GSTIN format)" if raw else ""))
    elif role == "manufacturer":
        if not manu:
            out.append(f"  - Manufacturer GSTIN: the {kind} names no manufacturer, so no GSTIN can be attributed. {NOT_FOUND}")
            claims.append({"topic": label, "role": "manufacturer_gstin", "status": "not_found"})
            return out
        reg = next((r for r in regs if same_entity(r["name"], manu["name"]) or same_entity((r["extra"] or {}).get("trade_name"), manu["name"])), None)
        if reg and reg.get("value"):
            meta = ready.get(reg["document_id"], {})
            gsrc = (reg["extra"] or {}).get("gstin_source") or {}
            n1 = cites.add(reg["document_id"], meta, reg["page_no"], reg["bbox"], reg["anchor"], role="registrant")
            n2 = cites.add(reg["document_id"], meta, gsrc.get("page", reg["page_no"]), gsrc.get("bbox"), gsrc.get("anchor"), role="registrant_gstin")
            out.append(
                f"  - Manufacturer GSTIN: **{reg['value']}**, from the GST registration of {reg['name']}"
                + (f" (trade name {reg['extra'].get('trade_name')})" if (reg["extra"] or {}).get("trade_name") else "")
                + f" [{n1}][{n2}] - a separate document from the supplier's {kind}."
            )
            claims.append({"topic": label, "role": "manufacturer_gstin", "value": reg["value"], "document_id": reg["document_id"]})
            if seller and seller.get("gstin") and seller["gstin"] != reg["value"]:
                out.append(f"  - Note: {seller['gstin']} on the {kind} belongs to the supplier {seller['name']}, not to the manufacturer.")
        elif seller and same_entity(seller["name"], manu["name"]) and seller.get("gstin"):
            c = cite_src(inv, seller["sources"].get("gstin"), "seller_gstin")
            out.append(
                f"  - Manufacturer GSTIN: the {kind} names the same entity ({manu['name']}) as seller and manufacturer; the GSTIN printed for that seller is **{seller['gstin']}** {c}. "
                "No separate GST registration document for the manufacturer is indexed."
            )
            claims.append({"topic": label, "role": "manufacturer_gstin", "value": seller["gstin"], "basis": "same_entity_as_seller", "document_id": inv["document_id"]})
        else:
            out.append(
                f"  - Manufacturer GSTIN for {manu['name']}: {NOT_FOUND} No GST registration or other document in this workspace gives its GSTIN"
                + (f"; the bill's GSTIN {seller['gstin']} belongs to the supplier {seller['name']} and is not attributed to the manufacturer." if seller and seller.get("gstin") else ".")
            )
            claims.append({"topic": label, "role": "manufacturer_gstin", "status": "not_found"})
    return out


# ---------------------------------------------------------------- retrieval path


GENERIC_TITLE_WORDS = {"invoice", "tax", "bill", "delivery", "challan", "notice", "agreement", "document", "record", "service",
                       "register", "gst", "credit", "note", "pdf", "png", "jpg", "jpeg", "scan", "scanned", "page", "copy"}
IDENT_RX = re.compile(r"\b[A-Z]{1,8}-[A-Z0-9-]*\d[A-Z0-9-]*\b", re.I)


def _mentioned_docs(question: str, ready: dict) -> list[str]:
    """Documents the question points at: by identifier (e.g. RM-071), by >= 2 distinctive title words,
    or by a type word ("the agreement") when the workspace holds exactly one document of that type."""
    q = question.lower()
    idents = {m.group(0).lower() for m in IDENT_RX.finditer(question)}
    qterms = {t for t in content_terms(question) if t not in GENERIC_TITLE_WORDS and not t.isdigit()}
    type_counts: dict[str, int] = {}
    for meta in ready.values():
        type_counts[meta.get("doc_type") or ""] = type_counts.get(meta.get("doc_type") or "", 0) + 1
    out = []
    for doc_id, meta in ready.items():
        hay = ((meta.get("title") or "") + " " + (meta.get("filename") or "")).lower()
        words = DOC_TYPE_WORDS.get(meta.get("doc_type") or "", ())
        title_terms = {t for t in content_terms(re.sub(r"[_.]", " ", hay)) if t not in GENERIC_TITLE_WORDS and not t.isdigit()}
        if any(i in hay for i in idents) or len(qterms & title_terms) >= 2 or (any(w in q for w in words) and type_counts.get(meta.get("doc_type") or "") == 1):
            out.append(doc_id)
    return out


def retrieval_answer(conn: sqlite3.Connection, firm_id: str, client_id: str, question: str, document_id: str | None) -> dict:
    ready, pending = _doc_meta(conn, client_id)
    # Multi-part questions: the first sub-question drives retrieval; later parts (often "does document X
    # say something different?") are handled by the named-document and conflict passes below.
    parts = [p.strip() for p in re.split(r"(?<=\?)\s+", question) if p.strip()]
    focus = parts[0] if parts and len(raw_content_tokens(parts[0])) >= 2 else question
    qtype = question_type(focus) or question_type(question)
    hits = search(conn, firm_id, client_id, focus, document_id=document_id, limit=40, qtype=qtype)
    base = {"mode": "retrieval", "question_type": qtype, "pending_documents": [p["filename"] for p in pending]}
    if not hits or not is_supported(hits[0]):
        closest = [h.public() for h in hits[:2]]
        return base | {"status": "not_found", "answer": NOT_FOUND, "citations": [], "closest_insufficient": closest}

    cites = Citations(client_id)
    primary = hits[0]
    # If the question has an answer type, prefer the best supported hit that actually contains such a value.
    if qtype:
        typed = [h for h in hits[:15] if h.values and is_supported(h) and h.score >= 0.75 * primary.score]
        if typed:
            primary = typed[0]
    n_primary = cites.add_hit(primary, ready, role="answer")
    lines = []
    value = primary.values[0] if primary.values else None
    where = f"{primary.title}, p.{primary.page_no}"
    section = primary.heading.split(" > ", 1)[1] if " > " in primary.heading else ""
    if value:
        lines.append(f"**{value}** - {where}" + (f" ({section})" if section else "") + f" [{n_primary}]")
    else:
        lines.append(f"Best supporting passage - {where}" + (f" ({section})" if section else "") + f" [{n_primary}]")
    lines.append(f"> {primary.text}")

    # Supporting evidence: other strong hits, at most 2 per document, one per block.
    evidence = []
    seen_blocks = {primary.block_id}
    per_doc: dict[str, int] = {primary.document_id: 1}
    for h in hits[1:]:
        if h.score < 0.6 * primary.score or not is_supported(h) or h.kind == "heading":
            continue
        if h.block_id in seen_blocks or per_doc.get(h.document_id, 0) >= 2:
            continue
        seen_blocks.add(h.block_id)
        per_doc[h.document_id] = per_doc.get(h.document_id, 0) + 1
        evidence.append(h)
        if len(evidence) >= 4:
            break

    # Competing values of the same type (e.g. a different deadline elsewhere) and precedence language.
    conflicts: list[tuple[str, Hit, list[Hit]]] = []
    if qtype and value:
        norm = lambda v: re.sub(r"[^0-9a-z]", "", v.lower().replace("days", "day"))  # noqa: E731
        groups: dict[str, list[tuple[str, Hit]]] = {}
        # Second pass: clauses that state the *same kind of rule* as the answer (searched with the answer
        # sentence itself) but with a different value, e.g. the general deadline a schedule overrides.
        pool: dict[int, Hit] = {h.unit_id: h for h in hits}
        for h in search(conn, firm_id, client_id, primary.text, document_id=document_id, limit=15, qtype=qtype):
            if h.cov_unit >= 0.4 and (h.unit_id not in pool or pool[h.unit_id].cov_ctx < h.cov_ctx):
                pool[h.unit_id] = h
        for h in pool.values():
            if h.unit_id == primary.unit_id or not h.values or h.cov_ctx < 0.3 or not is_rule_value(h, qtype):
                continue
            for v in h.values:
                if norm(v) != norm(value):
                    groups.setdefault(norm(v), []).append((v, h))
        for _, members in list(groups.items())[:3]:
            # Show the operative clause ("... within N days") for the value, keep the others for precedence.
            members.sort(key=lambda m: (not OPERATIVE_RX.search(m[1].text), -m[1].score))
            conflicts.append((members[0][0], members[0][1], [m[1] for m in members[1:3]]))
    if conflicts:
        lines.append("")
        lines.append("**Different values elsewhere - check which applies:**")
        for v, h, _ in conflicts:
            n = cites.add_hit(h, ready, role="conflicting_value")
            lines.append(f"- {v} - {h.title}, p.{h.page_no}: \"{h.text}\" [{n}]")
        precedence = []
        for h in [primary] + [h for _, h, _ in conflicts] + [o for _, _, others in conflicts for o in others]:
            for m in PRECEDENCE_RX.finditer(h.context):
                sent = m.group(0).strip()
                if sent not in [p[0] for p in precedence]:
                    precedence.append((sent, h))
        if precedence:
            lines.append("**Why the distinction matters (precedence stated in the documents):**")
            for sent, h in precedence[:4]:
                n = cites.add(h.document_id, ready.get(h.document_id, {}), h.page_no, h.bbox, h.text, h.heading, h.context, role="precedence")
                lines.append(f"- \"{sent}\" [{n}]")

    # Documents the question names explicitly get their own line, even if they hold no answer.
    if not document_id:
        for doc_id in _mentioned_docs(question, ready):
            if doc_id == primary.document_id or any(h.document_id == doc_id for _, h, _ in conflicts):
                continue
            dh = search(conn, firm_id, client_id, focus, document_id=doc_id, limit=8, qtype=qtype)
            if not dh:
                continue
            meta = ready[doc_id]
            typed = [h for h in dh if h.values and is_rule_value(h, qtype)]
            if qtype and not typed:
                # Prefer a sentence that talks about the asked concept, e.g. "does not state the deadline".
                concept = [h for h in dh if PRECEDENCE_RX.search(h.text) or any(stem(t) in content_terms(h.text) for t in raw_content_tokens(question) if t in ("deadline", "deadlines", "limit", "period"))]
                best_h = concept[0] if concept else dh[0]
                n = cites.add_hit(best_h, ready, role="named_document")
                lines.append("")
                lines.append(f"**{meta.get('title') or meta['filename']}**: states no {qtype} value for this question. Closest passage (p.{best_h.page_no}): \"{best_h.text}\" [{n}]")
            elif typed:
                h = typed[0]
                n = cites.add_hit(h, ready, role="named_document")
                lines.append("")
                lines.append(f"**{meta.get('title') or meta['filename']}** (p.{h.page_no}): \"{h.text}\" [{n}]")

    if evidence:
        lines.append("")
        lines.append("**Supporting passages:**")
        for h in evidence:
            n = cites.add_hit(h, ready, role="supporting")
            lines.append(f"- {h.title}, p.{h.page_no}: \"{h.text}\" [{n}]")

    return base | {
        "status": "answered",
        "answer": "\n".join(lines),
        "citations": cites.items,
        "ranked_evidence": [h.public() for h in hits[:8]],
    }


def answer_question(conn: sqlite3.Connection, firm_id: str, client_id: str, question: str, document_id: str | None = None) -> dict:
    qtype = question_type(question)
    entity_intent = any(INTENT_RX[k].search(question) for k in ("supplier", "manufacturer", "gstin", "buyer"))
    if qtype != "deadline" and not entity_intent:
        amt = amount_answer(conn, firm_id, client_id, question, document_id)
        if amt is not None:
            return amt
    if qtype != "deadline":
        ent = entity_answer(conn, firm_id, client_id, question, document_id)
        if ent is not None and ent["status"] != "not_found":
            return ent
        if ent is not None and not INTENT_RX["gstin"].search(question) and not INTENT_RX["manufacturer"].search(question):
            pass  # fall through to retrieval for a plain "who supplied X" with no matching bill
        elif ent is not None:
            return ent
    return retrieval_answer(conn, firm_id, client_id, question, document_id)
