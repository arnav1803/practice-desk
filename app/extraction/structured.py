"""Structured extraction on top of the page layout: doc type, invoice fields, line items, parties.

Nothing here is keyed to a demo layout. Fields are located by label vocabularies (e.g. "Invoice No",
"Document no.", "Bill To", "Consignee") and table headers are mapped to roles by keyword, so a new
vendor's invoice works without code changes. Every value carries a source {page, bbox, anchor}.
Missing values are null (never 0). Arithmetic is checked and reported, never corrected.
"""
from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal, InvalidOperation

GSTIN_RE = re.compile(r"\b(\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z])\b")
AMOUNT_RE = re.compile(r"-?\(?\d{1,3}(?:,\d{2,3})+(?:\.\d+)?\)?|-?\(?\d+(?:\.\d+)?\)?")
MONTHS = "jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec"
DATE_PATTERNS = [
    (re.compile(rf"\b(\d{{1,2}})[\s\-/.]+({MONTHS})[a-z]*[\s\-/.,]+(\d{{4}})\b", re.I), "dmy_text"),
    (re.compile(rf"\b({MONTHS})[a-z]*\s+(\d{{1,2}}),?\s+(\d{{4}})\b", re.I), "mdy_text"),
    (re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b"), "iso"),
    (re.compile(r"\b(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4})\b"), "dmy_num"),
]
CURRENCY_RE = re.compile(r"\b(INR|USD|EUR|GBP|AED|SGD|AUD|CAD|JPY)\b|(₹|\$|€|£)")
SYMBOL_CCY = {"₹": "INR", "$": "USD", "€": "EUR", "£": "GBP"}

ROLE_HEADINGS = [
    ("seller", re.compile(r"\b(supplier|seller|vendor|billed\s+from|bill\s+from|sold\s+by|consignor|from)\b", re.I)),
    ("buyer", re.compile(r"\b(bill(ed)?\s+to|buyer|customer|invoice\s+to|sold\s+to|recipient)\b", re.I)),
    ("consignee", re.compile(r"\b(ship(ped)?\s+to|consignee|deliver(y|ed)?\s+to|delivery\s+address)\b", re.I)),
    ("registrant", re.compile(r"\b(registrant|taxpayer|registered\s+person)\b", re.I)),
]

COLUMN_ROLES = [
    ("description", re.compile(r"descr|\bitems?\b(?!\s*(no|code|#))|particular|goods|product|service|detail", re.I)),
    ("unit_price", re.compile(r"\brate\b|unit\s*price|\bprice\b|unit\s*cost|\bmrp\b", re.I)),
    ("quantity", re.compile(r"\bqty\b|quantit|\bunits?\b|\bnos\b", re.I)),
    ("amount", re.compile(r"amount|taxable|\btotal\b|\bvalue\b|\bnet\b|line\s*total", re.I)),
    ("sku", re.compile(r"\bsku\b|\bcode\b|item\s*(no|code|#)|part\s*no", re.I)),
    ("hsn", re.compile(r"\bhsn\b|\bsac\b", re.I)),
    ("tax_rate", re.compile(r"\bgst\b|tax\s*%|\bvat\b|tax\s*rate", re.I)),
]

TOTAL_LABELS = [
    ("page_subtotal", re.compile(r"page\s+sub\s*-?total", re.I)),
    ("subtotal", re.compile(r"sub\s*-?total|net\s+taxable\s+value|taxable\s+value|total\s+before\s+tax|net\s+amount", re.I)),
    ("tax", re.compile(r"\b(igst|cgst|sgst|utgst|gst|vat|tax)\b(?!.*\btotal\b)", re.I)),
    ("charge", re.compile(r"\b(handling|freight|shipping|carriage|delivery\s+charge|packing|round(ing)?\s*off|discount)\b", re.I)),
    ("total", re.compile(r"amount\s+due|grand\s+total|total\s+amount|invoice\s+total|balance\s+due|printed\s+total|total\s+payable|amount\s+payable|^total\b|credit\s+total", re.I)),
]


# ---------------------------------------------------------------- helpers


def parse_amount(text: str | None) -> Decimal | None:
    if text is None:
        return None
    t = text.strip().replace("₹", "").replace("INR", "").replace("Rs.", "").strip()
    m = AMOUNT_RE.search(t)
    if not m:
        return None
    raw = m.group(0)
    neg = raw.startswith("-") or (raw.startswith("(") and raw.endswith(")"))
    raw = raw.strip("-()").replace(",", "")
    try:
        val = Decimal(raw)
    except InvalidOperation:
        return None
    return -val if neg else val


def _num(v: Decimal | None) -> float | None:
    return float(v) if v is not None else None


def parse_date(text: str) -> tuple[str | None, str | None]:
    for rx, kind in DATE_PATTERNS:
        m = rx.search(text)
        if not m:
            continue
        try:
            if kind == "dmy_text":
                d = datetime.strptime(f"{m.group(1)} {m.group(2)[:3]} {m.group(3)}", "%d %b %Y")
            elif kind == "mdy_text":
                d = datetime.strptime(f"{m.group(2)} {m.group(1)[:3]} {m.group(3)}", "%d %b %Y")
            elif kind == "iso":
                d = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            else:
                d = datetime(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except ValueError:
            continue
        return d.date().isoformat(), m.group(0)
    return None, None


def _src(line: dict) -> dict:
    return {"page": line["page"], "bbox": line["bbox"], "anchor": line["text"][:200]}


def iter_lines(pages: list[dict]) -> list[dict]:
    """Flatten non-table blocks into lines (reading order), keeping section, page and bbox."""
    out = []
    for p in pages:
        for b in p["blocks"]:
            if b["type"] == "table":
                continue
            for ln in b.get("lines", []):
                if "ambiguous" in ln.get("flags", []):
                    continue
                out.append(
                    {
                        "page": p["page_no"],
                        "block_id": b["id"],
                        "block_type": b["type"],
                        "section": b.get("section", ""),
                        "text": ln["text"],
                        "bbox": ln["bbox"],
                        "handwriting": ln.get("handwriting", False),
                    }
                )
    return out


def _tables(pages: list[dict]) -> list[tuple[int, dict]]:
    return [(p["page_no"], b) for p in pages for b in p["blocks"] if b["type"] == "table"]


# ---------------------------------------------------------------- classification


INVOICE_NO_LABEL_RE = re.compile(r"(?im)\b(?:tax\s+)?(?:invoice|bill)\s*(?:no\.?|number|#)\s*[:\-]?\s*[A-Z0-9][A-Z0-9\-/]{2,}")
INVOICE_TOTAL_LABEL_RE = re.compile(r"(?im)\b(?:grand\s+total|invoice\s+total|amount\s+due|total\s+payable|balance\s+due)\b")


def classify(pages: list[dict], filename: str) -> tuple[str, str]:
    first = pages[0] if pages else {"blocks": [], "text": ""}
    title = ""
    for b in first["blocks"]:
        if b["type"] in ("heading", "lines", "paragraph") and b["text"].strip():
            title = b["text"].split("\n")[0].strip()
            break
    head = " ".join(b["text"] for b in first["blocks"][:6] if b["type"] != "table").lower()
    body = " ".join(p["text"] for p in pages[:2]).lower()
    fname = filename.lower()

    def has(words, text):
        return any(w in text for w in words)

    rules = [
        ("credit_note", ["credit note", "debit note"]),
        ("gst_registration", ["registration record", "registration certificate", "certificate of registration"]),
        ("register", ["register", "ledger", "statement of account"]),
        ("invoice", ["invoice", "bill of supply", "tax bill"]),
        ("notice", ["notice"]),
        ("agreement", ["agreement", "contract"]),
    ]
    n_rows = sum(len(t["rows"]) for _, t in _tables(pages))
    kind = None
    # The title is the strongest signal; the first blocks and the filename are fallbacks.
    for text in (title.lower(), head, fname):
        for k, words in rules:
            if has(words, text) and (k != "register" or n_rows > 20):
                kind = k
                break
        if kind:
            break
    if kind is None:
        # Structural fallback for bills titled only with the vendor's name: an invoice-number label
        # *and* a total label on page 1 (a mention of "invoice" in running text is not enough).
        first_text = first.get("text", "")
        if INVOICE_NO_LABEL_RE.search(first_text) and INVOICE_TOTAL_LABEL_RE.search(first_text):
            kind = "invoice"
    kind = kind or "other"
    return kind, title or filename


# ---------------------------------------------------------------- parties


DOC_TITLE_RX = re.compile(r"^(tax\s+)?(invoice|bill|bill\s+of\s+supply|credit\s+note|debit\s+note|receipt|estimate|quotation)\b", re.I)


def _letterhead_seller(lines: list[dict]) -> dict | None:
    """On a bill with no Seller/Supplier heading, the letterhead (page-1 lines above the first heading) names the seller."""
    name_ln, gstin_ln, gstin = None, None, None
    for ln in lines:
        if ln["page"] != 1 or ln["block_type"] == "heading":
            break
        if ln["handwriting"]:
            continue
        text = ln["text"].strip()
        m = GSTIN_RE.search(text)
        if m and gstin is None:
            gstin, gstin_ln = m.group(1), ln
            continue
        if name_ln is None and not re.match(r"^[A-Za-z /.()]{2,40}?\s*[:\-]", text) and re.search(r"[A-Za-z]{3}", text) and len(text) < 80 and not DOC_TITLE_RX.match(text):
            name_ln = ln
    if name_ln is None:
        return None
    party = {"role": "seller", "name": name_ln["text"].strip(), "gstin": gstin, "aliases": [], "sources": {"name": _src(name_ln)}, "inferred_from": "letterhead"}
    if gstin_ln is not None:
        party["sources"]["gstin"] = _src(gstin_ln)
        party["gstin_valid_format"] = True
    return party


def extract_parties(pages: list[dict], letterhead_seller: bool = False) -> list[dict]:
    parties: list[dict] = []
    lines = iter_lines(pages)
    # Group lines by the section they sit under; the nearest role heading decides the role.
    current_role = None
    current: dict | None = None

    def close():
        nonlocal current
        if current and (current.get("name") or current.get("gstin")):
            parties.append(current)
        current = None

    for ln in lines:
        text = ln["text"].strip()
        if ln["block_type"] == "heading":
            role = None
            for r, rx in ROLE_HEADINGS:
                if rx.search(text) and len(text) < 60:
                    role = r
                    break
            close()
            current_role = role
            if role:
                current = {"role": role, "name": None, "gstin": None, "aliases": [], "sources": {}}
            continue
        if ln["handwriting"]:
            continue
        m_manu = re.match(r"^(manufacturer|manufactured\s+by|maker|mfr\.?)\s*[:\-]\s*(.+)$", text, re.I)
        if m_manu:
            parties.append(
                {"role": "manufacturer", "name": m_manu.group(2).strip(), "gstin": None, "aliases": [], "sources": {"name": _src(ln)},
                 "stated_in_section": ln["section"]}
            )
            continue
        if current is None or current_role is None:
            continue
        kv = re.match(r"^([A-Za-z /.()]{2,40}?)\s*[:\-]\s*(.+)$", text)
        label = kv.group(1).strip().lower() if kv else ""
        value = kv.group(2).strip() if kv else text
        if "gstin" in label or "gst no" in label or "gst number" in label or GSTIN_RE.search(text):
            m = GSTIN_RE.search(value) or GSTIN_RE.search(text)
            current["gstin"] = m.group(1) if m else None
            current["gstin_raw"] = value
            current["gstin_valid_format"] = bool(m)
            current["sources"]["gstin"] = _src(ln)
        elif label in ("legal name", "name", "company", "company name", "registered name", "supplier", "vendor", "customer"):
            if not current["name"] or label == "legal name":
                current["name"] = value
                current["sources"]["name"] = _src(ln)
        elif label in ("trade name", "brand", "dba"):
            current["aliases"].append(value)
            current["sources"].setdefault("aliases", []).append(_src(ln))
        elif not kv and not current["name"] and re.search(r"[A-Za-z]{3}", text) and len(text) < 80:
            current["name"] = text
            current["sources"]["name"] = _src(ln)
    close()
    if letterhead_seller and not any(p["role"] == "seller" for p in parties):
        lh = _letterhead_seller(lines)
        if lh:
            parties.insert(0, lh)
    # De-duplicate repeated headers on continuation pages (keep the first occurrence's sources).
    seen = {}
    for p in parties:
        key = (p["role"], (p.get("name") or "").lower(), p.get("gstin"))
        if key not in seen:
            p["pages"] = [((p["sources"].get("name") or p["sources"].get("gstin") or {}).get("page"))]
            seen[key] = p
        else:
            pg = (p["sources"].get("name") or p["sources"].get("gstin") or {}).get("page")
            if pg not in seen[key]["pages"]:
                seen[key]["pages"].append(pg)
    return list(seen.values())


# ---------------------------------------------------------------- invoices


def _map_columns(header: list[str | None]) -> dict[str, int]:
    roles: dict[str, int] = {}
    for idx, cell in enumerate(header):
        if not cell:
            continue
        for role, rx in COLUMN_ROLES:
            if not rx.search(cell):
                continue
            if role == "amount":
                roles["amount"] = idx  # last amount-like column wins (e.g. "Taxable" < "Total")
                break
            if role not in roles:
                roles[role] = idx
                break
    return roles


def _split_qty(cell: str | None) -> tuple[Decimal | None, str | None]:
    if not cell:
        return None, None
    m = re.match(r"^\s*(-?\d[\d,]*(?:\.\d+)?)\s*([A-Za-z]{1,6})?\s*$", cell)
    if not m:
        return None, None
    try:
        return Decimal(m.group(1).replace(",", "")), (m.group(2).upper() if m.group(2) else None)
    except InvalidOperation:
        return None, None


def extract_line_items(pages: list[dict], warnings: list[dict]) -> tuple[list[dict], list[str]]:
    items: list[dict] = []
    used_tables: list[str] = []
    for page_no, t in _tables(pages):
        header = t.get("header")
        if not header:
            continue
        cols = _map_columns(header)
        if "description" not in cols or not ({"amount", "unit_price"} & cols.keys()):
            continue
        used_tables.append(t["id"])
        for ri, row in enumerate(t["rows"]):
            cells = row["cells"]
            flags = row.get("cell_flags", [[] for _ in cells])

            def cell(role):
                i = cols.get(role)
                if i is None or i >= len(cells):
                    return None, []
                return cells[i], flags[i] if i < len(flags) else []

            desc, dflags = cell("description")
            qty_raw, qflags = cell("quantity")
            price_raw, pflags = cell("unit_price")
            amt_raw, aflags = cell("amount")
            item_flags = sorted(set(dflags) | set(qflags) | set(pflags) | set(aflags))
            qty, uom = _split_qty(qty_raw) if "ambiguous" not in qflags else (None, None)
            price = parse_amount(price_raw) if "ambiguous" not in pflags else None
            amount = parse_amount(amt_raw) if "ambiguous" not in aflags else None
            if desc is None and amount is None and price is None:
                continue
            item = {
                "index": len(items) + 1,
                "description": desc,
                "quantity": _num(qty),
                "uom": uom,
                "unit_price": _num(price),
                "amount": _num(amount),
                "sku": cell("sku")[0],
                "hsn": cell("hsn")[0],
                "tax_rate": cell("tax_rate")[0],
                "raw_cells": cells,
                "flags": item_flags,
                "source": {"page": page_no, "bbox": row["bbox"], "anchor": " | ".join(c or "" for c in cells)[:200], "table_id": t["id"], "row": ri + 1},
            }
            if "ambiguous" in item_flags:
                warnings.append({"code": "ambiguous_cell", "message": f"Line {item['index']}: a cell could not be read confidently; value withheld.", "source": item["source"]})
            if qty is not None and price is not None and amount is not None:
                expected = (qty * price).quantize(Decimal("0.01"))
                if abs(expected - amount) > Decimal("0.01"):
                    warnings.append(
                        {
                            "code": "row_arithmetic_mismatch",
                            "message": f"Line {item['index']}: quantity x unit price = {expected} but the row shows {amount}.",
                            "source": item["source"],
                        }
                    )
            items.append(item)
    _format_outliers(items, warnings)
    return items, used_tables


def _shape(v: str) -> str:
    return re.sub(r"[A-Za-z]", "A", re.sub(r"\d", "9", v.strip()))


def _format_outliers(items: list[dict], warnings: list[dict]) -> None:
    """Flag (never fix) code-like cells whose shape differs from the column's dominant pattern,
    e.g. an OCR'd 'C001' in a column of 'CT-0xx' SKUs."""
    for col in ("sku", "hsn"):
        vals = [(i, i[col]) for i in items if i.get(col) and not i[col].startswith("⟦")]
        if len(vals) < 5:
            continue
        shapes: dict[str, int] = {}
        for _, v in vals:
            shapes[_shape(v)] = shapes.get(_shape(v), 0) + 1
        dominant, n = max(shapes.items(), key=lambda kv: kv[1])
        if n / len(vals) < 0.7:
            continue
        for item, v in vals:
            if _shape(v) != dominant:
                item["flags"] = sorted(set(item["flags"]) | {"format_outlier"})
                warnings.append(
                    {
                        "code": "format_outlier",
                        "message": f"Line {item['index']}: {col.upper()} '{v}' does not match the column's usual pattern; possible misread - verify against the original.",
                        "source": item["source"],
                    }
                )


def _total_candidates(pages: list[dict], skip_tables: list[str]) -> list[dict]:
    cands = []
    rows_as_lines = []
    for page_no, t in _tables(pages):
        if t["id"] in skip_tables:
            continue
        for row in t["rows"]:
            cells = [c for c in row["cells"] if c]
            if len(cells) >= 2:
                rows_as_lines.append({"page": page_no, "text": "  ".join(cells), "bbox": row["bbox"], "section": t.get("section", ""), "handwriting": False})
    for ln in iter_lines(pages) + rows_as_lines:
        if ln.get("handwriting"):
            continue
        text = ln["text"]
        for kind, rx in TOTAL_LABELS:
            m = rx.search(text)
            if not m:
                continue
            after = text[m.end():]
            amount = parse_amount(after)
            if amount is None:
                continue
            cands.append({"kind": kind, "label": text[: m.end()].strip() or m.group(0), "value": amount, "source": _src(ln)})
            break
    return cands


def extract_invoice(pages: list[dict], parties: list[dict], warnings: list[dict]) -> dict:
    lines = iter_lines(pages)
    first_lines = [ln for ln in lines if ln["page"] == pages[0]["page_no"]][:40]

    # Invoice / document number
    number = None
    label_rx = re.compile(
        r"(?:invoice|bill|document|doc|credit\s+note|debit\s+note)\s*(?:no\.?|number|#|num)\s*[:\-]?\s*([A-Z0-9][A-Z0-9\-/]{2,})", re.I
    )
    title_rx = re.compile(r"\b(?:invoice|credit\s+note|debit\s+note)\s+(?:no\.?\s*)?([A-Z]{1,8}[-/]?\d[\w\-/]*)", re.I)
    lead_rx = re.compile(r"^([A-Z]{1,8}-[A-Z0-9][\w\-/]*)\s*\|")
    for rx in (label_rx, title_rx, lead_rx):
        for ln in first_lines:
            m = rx.search(ln["text"])
            if m and any(ch.isdigit() for ch in m.group(1)):
                number = {"value": m.group(1).rstrip(".,"), "source": _src(ln)}
                break
        if number:
            break

    reference = None
    ref_rx = re.compile(r"(?:original\s+invoice|against\s+invoice|ref(?:erence)?\.?\s+invoice|invoice\s+ref(?:erence)?)\s*(?:no\.?)?\s*[:\-]\s*([A-Z0-9][A-Z0-9\-/]{2,})", re.I)
    for ln in first_lines:
        m = ref_rx.search(ln["text"])
        if m:
            reference = {"value": m.group(1).rstrip(".,"), "source": _src(ln)}
            break

    # Date: prefer a labelled date, else the first date in the header area.
    date = None
    for ln in first_lines:
        if re.search(r"\b(invoice\s+date|date\s+of\s+issue|dated?|issue\s+date)\b", ln["text"], re.I):
            iso, raw = parse_date(ln["text"])
            if iso:
                date = {"value": iso, "raw": raw, "source": _src(ln)}
                break
    if not date:
        for ln in first_lines:
            iso, raw = parse_date(ln["text"])
            if iso:
                date = {"value": iso, "raw": raw, "source": _src(ln)}
                break

    # Currency: explicit label first, else the most frequent code/symbol in the document.
    currency = None
    counts: dict[str, tuple[int, dict]] = {}
    for ln in lines:
        m = re.search(r"currency\s*[:\-]?\s*([A-Z]{3})", ln["text"], re.I)
        if m:
            currency = {"value": m.group(1).upper(), "source": _src(ln)}
            break
        for m in CURRENCY_RE.finditer(ln["text"]):
            code = m.group(1) or SYMBOL_CCY.get(m.group(2))
            if code:
                n, src = counts.get(code, (0, _src(ln)))
                counts[code] = (n + 1, src)
    if not currency and counts:
        code, (n, src) = max(counts.items(), key=lambda kv: kv[1][0])
        currency = {"value": code, "source": src, "inferred": True}

    items, used_tables = extract_line_items(pages, warnings)
    cands = _total_candidates(pages, used_tables)

    def pick(kind, last=True):
        c = [x for x in cands if x["kind"] == kind]
        return (c[-1] if last else c[0]) if c else None

    total = pick("total")
    subtotal = pick("subtotal")
    taxes = [c for c in cands if c["kind"] == "tax"]
    charges = [c for c in cands if c["kind"] == "charge"]
    page_subtotals = [c for c in cands if c["kind"] == "page_subtotal"]

    # -------- reconciliation (report, never correct)
    checks = []
    amounts = [Decimal(str(i["amount"])) for i in items if i["amount"] is not None]
    missing_amounts = [i["index"] for i in items if i["amount"] is None]
    rows_sum = sum(amounts, Decimal("0")) if amounts else None
    if missing_amounts:
        warnings.append({"code": "missing_row_amounts", "message": f"{len(missing_amounts)} line(s) have no readable amount (lines {missing_amounts[:10]}); sums below exclude them."})
    if rows_sum is not None and subtotal:
        ok = abs(rows_sum - subtotal["value"]) <= Decimal("0.01")
        checks.append({"check": "rows_sum_vs_subtotal", "rows_sum": float(rows_sum), "displayed": float(subtotal["value"]), "ok": ok, "source": subtotal["source"]})
        if not ok:
            warnings.append({"code": "subtotal_mismatch", "message": f"Line items sum to {rows_sum:,.2f} but '{subtotal['label']}' shows {subtotal['value']:,.2f} (difference {subtotal['value'] - rows_sum:,.2f}).", "source": subtotal["source"]})
    base = subtotal["value"] if subtotal else rows_sum
    if total and base is not None:
        expected = base + sum((t["value"] for t in taxes), Decimal("0")) + sum((c["value"] for c in charges), Decimal("0"))
        ok = abs(expected - total["value"]) <= Decimal("0.01")
        checks.append(
            {
                "check": "components_vs_total",
                "basis": "subtotal" if subtotal else "rows_sum",
                "expected": float(expected),
                "displayed": float(total["value"]),
                "ok": ok,
                "components": [{"label": x["label"], "value": float(x["value"])} for x in taxes + charges],
                "source": total["source"],
            }
        )
        if not ok:
            warnings.append(
                {
                    "code": "total_mismatch",
                    "message": (
                        f"{'Subtotal' if subtotal else 'Line items'} {base:,.2f}"
                        + "".join(f" + {x['label']} {x['value']:,.2f}" for x in taxes + charges)
                        + f" = {expected:,.2f}"
                        if taxes or charges
                        else f"{'Subtotal' if subtotal else 'Line items'} sum to {expected:,.2f}"
                    )
                    + f", but the displayed total ('{total['label']}') is {total['value']:,.2f} (difference {total['value'] - expected:,.2f}). Displayed value kept as printed.",
                    "source": total["source"],
                }
            )
    if not total:
        warnings.append({"code": "total_missing", "message": "No displayed total was found; nothing was inferred."})
    for ps in page_subtotals:
        page_items = [Decimal(str(i["amount"])) for i in items if i["source"]["page"] == ps["source"]["page"] and i["amount"] is not None]
        if page_items:
            s = sum(page_items, Decimal("0"))
            ok = abs(s - ps["value"]) <= Decimal("0.01")
            checks.append({"check": "page_rows_vs_page_subtotal", "page": ps["source"]["page"], "rows_sum": float(s), "displayed": float(ps["value"]), "ok": ok, "source": ps["source"]})
            if not ok:
                warnings.append({"code": "page_subtotal_mismatch", "message": f"Page {ps['source']['page']}: rows sum to {s:,.2f} but the page subtotal shows {ps['value']:,.2f}.", "source": ps["source"]})

    seller = next((p for p in parties if p["role"] == "seller"), None)
    buyer = next((p for p in parties if p["role"] == "buyer"), None)
    vendor = None
    if seller and seller.get("name"):
        vendor = {"value": seller["name"], "gstin": seller.get("gstin"), "source": seller["sources"].get("name")}
    else:
        warnings.append({"code": "vendor_missing", "message": "No seller/supplier section was identified; vendor left empty."})

    return {
        "vendor": vendor,
        "bill_to": {"value": buyer["name"], "source": buyer["sources"].get("name")} if buyer and buyer.get("name") else None,
        "invoice_number": number,
        "references_invoice": reference,
        "date": date,
        "currency": currency,
        "line_items": items,
        "subtotal": {"label": subtotal["label"], "value": float(subtotal["value"]), "source": subtotal["source"]} if subtotal else None,
        "taxes": [{"label": t["label"], "value": float(t["value"]), "source": t["source"]} for t in taxes],
        "charges": [{"label": c["label"], "value": float(c["value"]), "source": c["source"]} for c in charges],
        "total": {"label": total["label"], "value": float(total["value"]), "source": total["source"]} if total else None,
        "page_subtotals": [{"value": float(p["value"]), "source": p["source"]} for p in page_subtotals],
        "rows_sum": float(rows_sum) if rows_sum is not None else None,
        "reconciliation": checks,
    }


def extract_registration(pages: list[dict]) -> list[dict]:
    """GST registration records: who the registrant is, its GSTIN and aliases (trade names)."""
    regs = []
    current: dict = {}
    for ln in iter_lines(pages):
        if ln["handwriting"]:
            continue
        m = re.match(r"^(legal\s+name|trade\s+name|gstin[a-z ]*|registration\s+(no|number)|main\s+activity|effective\s+from)\s*[:\-]\s*(.+)$", ln["text"], re.I)
        if not m:
            continue
        label, value = m.group(1).lower(), m.group(3).strip()
        if label.startswith("legal"):
            if current.get("legal_name"):
                regs.append(current)
                current = {}
            current["legal_name"] = value
            current.setdefault("sources", {})["legal_name"] = _src(ln)
        elif label.startswith("trade"):
            current["trade_name"] = value
            current.setdefault("sources", {})["trade_name"] = _src(ln)
        elif label.startswith("gstin"):
            g = GSTIN_RE.search(value)
            current["gstin"] = g.group(1) if g else None
            current["gstin_raw"] = value
            current.setdefault("sources", {})["gstin"] = _src(ln)
        elif label.startswith("main activity"):
            current["activity"] = value
        elif label.startswith("effective"):
            current["effective_from"] = value
    if current.get("legal_name") or current.get("gstin"):
        regs.append(current)
    return regs


def extract_structured(pages: list[dict], filename: str) -> dict:
    doc_type, title = classify(pages, filename)
    warnings: list[dict] = []
    for p in pages:
        for f in p["flags"]:
            if f["kind"] in ("ambiguous", "illegible_mark", "handwritten_annotation", "empty_page"):
                warnings.append(
                    {
                        "code": f["kind"],
                        "message": f["message"] + (f" Text: \"{f['text']}\"" if f.get("text") else "") + (f" Candidate: \"{f['text_candidate']}\"" if f.get("text_candidate") else ""),
                        "source": {"page": p["page_no"], "bbox": f["bbox"], "anchor": f.get("text") or f.get("text_candidate") or ""},
                    }
                )
    for p in pages:
        for b in p["blocks"]:
            if b["type"] != "table":
                continue
            for r in b["rows"]:
                for ci, fl in enumerate(r.get("cell_flags", [])):
                    if "type_outlier" in fl:
                        col = (b.get("header") or [None] * (ci + 1))[ci] if b.get("header") and ci < len(b["header"]) else f"column {ci + 1}"
                        warnings.append(
                            {
                                "code": "suspect_cell",
                                "message": f"'{r['cells'][ci]}' in a numeric column ({col}) looks like a misread; verify against the original.",
                                "source": {"page": p["page_no"], "bbox": r["bbox"], "anchor": " | ".join(c or "" for c in r["cells"])[:200]},
                            }
                        )
    parties = extract_parties(pages, letterhead_seller=doc_type in ("invoice", "credit_note")) if doc_type in ("invoice", "credit_note", "other", "notice") else []
    result: dict = {"doc_type": doc_type, "title": title, "parties": parties, "warnings": warnings}
    if doc_type in ("invoice", "credit_note"):
        result["invoice"] = extract_invoice(pages, parties, warnings)
    if doc_type == "gst_registration":
        result["registrations"] = extract_registration(pages)
    return result
