# Extraction, retrieval and citation mapping

## 1. Routing per page (`app/extraction/pipeline.py`)

Each page is routed on its own, so a mixed packet (digital cover plus handwritten scan) gets the right treatment per
page.

| Input | Test | Method | What happens |
|---|---|---|---|
| **Clean digital PDF page** | At least 30 text-layer characters, and images cover less than 15% of the page | `text` | Words come from the PDF text layer with exact coordinates. No OCR, so no recognition errors (about 10 ms per page). Font names drive style: a handwriting font (Caveat, Script, Hand...) marks the text as handwriting, and bold fonts mark heading candidates. |
| **Digital page with embedded scans** (stamps, pasted images) | Text layer present, image coverage 15-60% | `hybrid` | Text layer as above. Each large image rectangle is rendered at 150 DPI and OCR'd. OCR words that overlap existing text are dropped, and coordinates are mapped from pixels back to points. |
| **Scanned or photographed page** (PDF without text, PNG, JPEG) | Fewer than 30 characters, or images cover 60% or more | `ocr` | Render at 150 DPI (images: EXIF transpose, downscale to 2600 px on the long side). Orientation: if at least half the detected text boxes are vertical, recognise at 90° and 270° and keep the better mean score. Then full detection, classification and recognition with RapidOCR (PP-OCRv5 English mobile, ONNX on CPU). |
| **Dense tables** | Any method | Layout | See section 2. Columns come from geometry, not from separator characters, so the same code handles ruled, unruled, text and OCR tables. |
| **Handwriting and ink** | OCR pages | Ink detector | A box is ink if its glyph pixels are coloured (90th-percentile chroma above 50, saturation above 0.22) and not dark print. Ink text becomes an `annotation` block, flagged `handwritten_annotation`, and is kept out of invoice fields. Coloured ink with no legible text (scribbles, strike-outs) becomes an `illegible_mark` flag with a bbox. Solid, page-wide or large regions are ignored (header bars, logos). |
| **Unclear text** | OCR confidence below 0.60 | `ambiguous` | Shown as `⟦illegible? 'x' conf 0.39⟧` in the transcription. **Never** used for fields or search. Below 0.80 it is flagged `low_confidence` but kept. |
| **Bad input** | Any | Fail | Corrupt or truncated PDF with nothing recoverable, encrypted PDF, more than 100 pages, more than 40 MP, or a document with no legible content: `ExtractionError`, a permanent failure with a readable reason. |

## 2. Layout (`app/extraction/layout.py`)

1. **Rows.** Segments are grouped by vertical overlap.
2. **Tables.**
   - A table is a run of rows with 3 or more cells, or a 2-cell run whose right column is numeric (summary blocks).
   - Column bands come from the x-projection of the rows with the most common cell count.
   - Wrapped description lines that fit the bands are merged into the row above.
   - A sparse row (text in the first column, a number in the last, blanks between) stays its own line item.
3. **Reading order.** Recursive XY-cut: split on vertical gutters first (columns, read left to right), otherwise on the
   widest horizontal gap. Tables are atomic items.
4. **Blocks.**
   - Each line becomes a heading, paragraph, lines, annotation or table block, with a bbox.
   - A heading is either numbered (`13.2 Operative requirement`), ALL CAPS (9 words or fewer), or bold (8 words or
     fewer).
   - A heading stack gives each block a section path, e.g. `13. Schedule C > 13.2 Operative requirement`.
5. **Table checks.** The first non-numeric row becomes the header. A non-numeric cell in a column that is at least 75%
   numeric is flagged `type_outlier`, and never rewritten (e.g. `th` in a quantity column).

## 3. Structured fields (`app/extraction/structured.py`)

**Document type.** The title decides first, then the first blocks, then the filename. Bills titled only with the
vendor's name count as invoices when page 1 has both an invoice-number label and a total label.

**Parties.**

- The nearest role heading sets the role: seller, buyer (bill-to), consignee, manufacturer, or registrant.
- `Manufacturer:` lines are recognised anywhere.
- If a bill has no seller heading, the letterhead (page-1 lines above the first heading) becomes the seller, marked
  `inferred_from: "letterhead"`.
- GSTINs are checked against the 15-character pattern, and the raw value is kept beside it.

**Invoice fields.** Number, reference invoice (credit notes), date (ISO with the raw text), currency, and line items.
Line-item columns are mapped by header keywords: description, quantity, unit price, amount, SKU, HSN, tax rate.

**Reconciliation.** Every check is reported, and printed values are never changed:

| Check | Warning code |
|---|---|
| Rows vs subtotal | `subtotal_mismatch` |
| Subtotal + taxes + charges vs total | `total_mismatch` |
| Page rows vs page subtotal | `page_subtotal_mismatch` |
| Quantity x unit price vs amount, per row | row warning |
| Missing total | `total_missing` |
| Missing vendor | `vendor_missing` |
| Code-shaped outliers in SKU and HSN columns | format outlier |

Missing values are `null`. Zero is only ever a printed zero.

## 4. Index units (`app/search/indexer.py`)

| Unit kind | Text | Context stored with it |
|---|---|---|
| `sentence` | One sentence of a paragraph | The whole paragraph, or ±2 sentences if the paragraph is over 1,400 characters |
| `row` | `Header: cell; Header: cell` | The table header and the row |
| `line` | A key-value or short line | Its block |
| `annotation` | Handwritten note text | Its block. Flagged so answers say it is handwritten |
| `heading` | Heading text | Indexed for matching, but never cited as evidence on its own |

Every unit stores `document_id`, `page_no`, `bbox` (fractions of the upright page), `heading` (title > section path)
and `block_id`. Ambiguous text is never indexed.

## 5. Retrieval and answers (`app/search/retrieve.py`, `app/search/answer.py`)

1. **Candidates.**
   - FTS5 `MATCH scope:"c<client>" AND {text heading}:(t1 OR t2 ...)`, joined to Ready documents.
   - The top 300 are taken by `bm25(1.0, 0.35, 0.0)`.
2. **Rerank.**
   - `0.30*bm25_norm + 0.95*coverage_unit + 0.65*coverage_context + 0.45*typed_value - 0.25*is_heading`.
   - Coverage is the IDF-weighted share of question terms found in the sentence or in its context.
   - `typed_value` is 1 when the unit contains the kind of value the question wants (a duration for "deadline / how
     many days", a GSTIN, an amount).
3. **Support gate.** A hit is supported only if `coverage_context >= 0.5` and `coverage_unit >= 0.2`. With no
   supported hit, the answer is exactly `Not found in the indexed documents.`.
4. **Entity questions** ("who supplied X", "manufacturer GSTIN", "bill-to") use `facts`, not free text:
   - The product phrase is matched to invoice line items.
   - The seller, manufacturer, buyer and registrant are each reported **under their own role**.
   - A manufacturer's GSTIN comes only from a registration record whose legal or trade name matches the manufacturer.
     A supplier's GSTIN is never reused for it, and the answer says so when they differ.
5. **Amount questions** ("grand total", "how much is the steel invoice for", "taxable value of RM-071", "how much
   GST") are answered from the extracted invoice fields (`total`, `subtotal`, `taxes`), not from free text. This
   stops a nearby line amount being quoted as the total.
   - **Which bills:** a printed bill number, then a named document, then line-item, supplier or title words. With
     none of these, every bill is listed.
   - **The value** is reported as printed, with its label (e.g. 'Amount due') and the region it came from. Any
     `total_mismatch` or `total_missing` warning appears beside it.
   - **Questions left to retrieval:** "tax invoice" is read as a document type, not a tax. Quantity questions and
     questions about non-invoice documents (e.g. an agreement) go through retrieval.
   - **Not found:** an unknown bill number or an unmatched product answers `Not found`.
6. **Conflicts.**
   - After the primary answer, the same rule is searched again using the primary sentence's wording.
   - Other rule-like values for it (e.g. `30 calendar days` vs `14 calendar days`) are listed as conflicting
     statements, each with its own citation.
   - Precedence sentences ("overrides", "prevails", "notwithstanding") are quoted, so the user can see which rule
     wins.

## 6. Citation mapping

```mermaid
flowchart LR
  P["Page (PDF pt or image px)<br/>rotation applied"] -->|"normalise / page W,H"| B["bbox fractions 0..1<br/>of the upright page"]
  B --> U["unit: document_id, page_no, bbox, anchor text, section"]
  U --> C["citation [n]: document_id, filename, page,<br/>bbox, anchor, section, context, role"]
  C --> O["open_url: /api/clients/C/documents/D/pages/N/image?hl=x0,y0,x1,y1"]
  O --> V["Viewer: renders page N upright at 110 DPI,<br/>draws the bbox, shows the anchor + context"]
```

- **Coordinates are fractions of the upright page.** Page sizes, units and rotation therefore never leak into the
  client. Rotated scans are rendered with the rotation the OCR stage detected, so highlights line up.
- **Page numbers are 1-based** and match the PDF viewer.
- **A citation always quotes the exact unit text (`anchor`)**, so it is checkable without trusting the bbox.
- **The viewer is an authorised document route.** The citation id is just a document id plus page; access is
  re-checked on every fetch.
- **Field-level sources use the same `{page, bbox, anchor}` shape.** The inspector's field table links straight to
  the highlighted page region.
