"""Heuristic line-item extractor for digital PDF invoices.

The fine-tuned LayoutLMv3 model only has token-classification heads for
scalar fields (vendor name, totals, etc.) — it does not produce per-row
line-item data. This module fills that gap by running PyMuPDF's
`page.find_tables()` over the original PDF, identifying the tables that
look like a line-item table (column headers like "Description",
"Quantity", "Amount"), and emitting structured `InvoiceItemCreate` rows.

Scope:
  - Works only for digital PDFs (we need real text + bounding boxes).
  - For scanned/image invoices, falls through to an empty list — the
    pipeline continues without line items.

The parser is intentionally conservative: if a row can't be confidently
mapped to (description, qty, unit_price, amount), it is skipped rather
than emitted with bad data.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import List, Optional

from app.core.logging import get_logger
from app.schemas.invoice import InvoiceItemCreate

log = get_logger(__name__)


# --- Header detection ---------------------------------------------------
# Keywords that mark a column. Lower-cased substrings.
_HEADER_KEYS = {
    "description": (
        "description", "item name", "particulars", "product", "service",
        "item", "details",
    ),
    "quantity": ("qty", "quantity", "qnty"),
    "unit_price": (
        "price/unit", "price / unit", "unit price", "rate", "price",
        "unit cost",
    ),
    "amount": (
        "amount", "total amount", "line total", "net amount", "total",
    ),
    "tax_rate": ("gst", "igst", "cgst", "sgst", "tax", "vat"),
}

# Words that mean "this row is the totals/summary line, stop here".
_STOP_TOKENS = re.compile(
    r"^\s*(grand\s*)?(sub\s*)?total\s*$|^\s*amount\s+in\s+words", re.I
)

# A row whose *description* matches one of these is a totals / accounting
# row that masquerades as a line item (e.g. "Total", "SGST@9% OUTPUT").
# Match if ENTIRE description matches; descriptions of real products
# rarely look like these.
_NON_ITEM_DESC = re.compile(
    r"^\s*("
    r"(grand\s*)?(sub\s*)?total"
    r"|sum|net\s+amount|balance|round[- ]?off|rounding"
    r"|tax(\s+amount)?|amount"
    r"|[csi]?gst(\s|@|\d|input|output|/|-).*"
    r")\s*$",
    re.I,
)

# Currency-like prefixes / symbols we strip before float-parsing.
_CURRENCY_RE = re.compile(
    r"[₹₨$€£¥₩₽]|usd|inr|eur|gbp|jpy|cad|aud|sgd|aed", re.I
)
# Captures a numeric token allowing 1,000,000.00 or 1.000.000,00 — keep it strict.
_NUMERIC_RE = re.compile(r"-?\d[\d,]*(?:\.\d+)?")
# Pull a percent rate out of "IGST 18%" or "(18%)".
_PERCENT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")


@dataclass
class _ColumnMap:
    """Where each canonical field lives in the table's column list."""
    description: Optional[int] = None
    quantity: Optional[int] = None
    unit_price: Optional[int] = None
    amount: Optional[int] = None
    tax_rate: Optional[int] = None

    def is_usable(self) -> bool:
        # Need at least description + (qty or amount). Without those, the row
        # can't be turned into a line item.
        return self.description is not None and (
            self.quantity is not None or self.amount is not None
        )


def _normalize(s: object) -> str:
    if s is None:
        return ""
    return str(s).strip().lower().replace("\n", " ")


def _parse_decimal(v: object) -> Optional[Decimal]:
    """Pull a number out of a cell like '₨ 33,898.31' or '67,796.61\\n(18%)'."""
    if v is None:
        return None
    text = _CURRENCY_RE.sub("", str(v))
    m = _NUMERIC_RE.search(text)
    if not m:
        return None
    raw = m.group(0)
    # Heuristic: if both '.' and ',' appear, the rightmost punctuation is the
    # decimal separator.
    if "," in raw and "." in raw:
        if raw.rfind(",") > raw.rfind("."):
            raw = raw.replace(".", "").replace(",", ".")
        else:
            raw = raw.replace(",", "")
    elif "," in raw:
        # 1,234 (thousands) vs 1,23 (decimal) — assume thousands when 3-digit groups.
        if re.match(r"^-?\d{1,3}(,\d{3})+$", raw):
            raw = raw.replace(",", "")
        else:
            raw = raw.replace(",", ".")
    try:
        return Decimal(raw)
    except (InvalidOperation, ValueError):
        return None


def _parse_percent(v: object) -> Optional[Decimal]:
    if v is None:
        return None
    m = _PERCENT_RE.search(str(v))
    if not m:
        return None
    try:
        return Decimal(m.group(1))
    except (InvalidOperation, ValueError):
        return None


def _detect_header(row: list) -> Optional[_ColumnMap]:
    """If `row` looks like a line-item header, return a column map."""
    cm = _ColumnMap()
    matched = 0
    for i, cell in enumerate(row):
        norm = _normalize(cell)
        if not norm:
            continue
        for canonical, keys in _HEADER_KEYS.items():
            if any(k in norm for k in keys):
                # Don't overwrite a column we've already mapped.
                if getattr(cm, canonical) is None:
                    setattr(cm, canonical, i)
                    matched += 1
                break
    # We require at least 2 of {description, quantity/amount, unit_price/amount}
    # to call it a header.
    if matched < 2:
        return None
    return cm if cm.is_usable() else None


def _is_stop_row(row: list) -> bool:
    """True if this row looks like a 'Total/Sub Total/...' summary row."""
    text_cells = [(_normalize(c)) for c in row if c]
    joined = " | ".join(text_cells)
    if _STOP_TOKENS.search(joined):
        # Must also be a "narrow" row — many empty cells. Avoids false-positive
        # on real items whose description happens to contain "total".
        non_empty = sum(1 for c in row if c and str(c).strip())
        return non_empty <= len(row) // 2 + 1
    return False


def _row_to_item(
    row: list, cm: _ColumnMap, line_number: int
) -> Optional[InvoiceItemCreate]:
    """Map a data row to an InvoiceItemCreate using the column map."""
    desc = (str(row[cm.description]) if cm.description is not None else "").strip()
    if not desc:
        return None
    desc = re.sub(r"\s+", " ", desc)[:1024]
    if _NON_ITEM_DESC.match(desc):
        # Totals / tax-summary rows pretending to be products.
        return None

    qty = (
        _parse_decimal(row[cm.quantity])
        if cm.quantity is not None and cm.quantity < len(row)
        else None
    ) or Decimal("1")

    unit = (
        _parse_decimal(row[cm.unit_price])
        if cm.unit_price is not None and cm.unit_price < len(row)
        else None
    )
    amount = (
        _parse_decimal(row[cm.amount])
        if cm.amount is not None and cm.amount < len(row)
        else None
    )

    # Fill missing piece from the other two when possible.
    if amount is None and unit is not None:
        amount = (unit * qty).quantize(Decimal("0.01"))
    if unit is None and amount is not None and qty:
        try:
            unit = (amount / qty).quantize(Decimal("0.0001"))
        except (InvalidOperation, ZeroDivisionError):
            unit = amount

    if amount is None and unit is None:
        # Nothing numeric to anchor on; not a real line item.
        return None

    tax_rate = (
        _parse_percent(row[cm.tax_rate])
        if cm.tax_rate is not None and cm.tax_rate < len(row)
        else None
    )

    return InvoiceItemCreate(
        line_number=line_number,
        description=desc,
        quantity=qty,
        unit_price=unit if unit is not None else Decimal("0"),
        amount=amount if amount is not None else Decimal("0"),
        tax_rate=tax_rate,
    )


# ---- Public entry point ----------------------------------------------


def _parse_via_find_tables(page) -> List[List]:
    """Strategy 1: PyMuPDF table detection. Returns extracted row lists or []."""
    try:
        tables = page.find_tables()
    except Exception as exc:
        log.warning(
            "line_item_parser_find_tables_failed",
            page=page.number,
            error=str(exc),
        )
        return []
    out: List[List] = []
    for tab in tables:
        try:
            data = tab.extract()
        except Exception:
            continue
        if data:
            out.append(data)
    return out


# --- Text-line fallback ----------------------------------------------
#
# Thermal-printer / receipt-style PDFs (e.g. Westside) often have NO
# ruling lines, so `find_tables()` returns nothing. They DO have a
# consistent header line ("Qty", "Unit Price", "Amount") and rows where
# numeric columns are space-aligned.
#
# Strategy: find the header line, then read subsequent lines, treating
# each "numeric-heavy" line as a data row and any short non-numeric line
# immediately after as the row's description.

_HEADER_LINE_RE = re.compile(
    r"\b(qty|quantity|qnty)\b.*\b(price|rate)\b.*\b(amount|total|amt)\b"
    r"|\b(item\s*code|hsn|description)\b.*\b(qty|quantity)\b.*\b(price|rate|amount)\b",
    re.I,
)
_END_LINE_RE = re.compile(
    r"^\s*(grand\s*total|sub\s*total|net\s*amount|net\s*bill|total\s+no|payment\s+summary|---{3,})\s*",
    re.I,
)


# Pattern that matches "...<text> <num> <num> <num>" at end of line.
# Numbers can be 1, 1.00, 1,234.56, etc.
_TRAILING_3NUMS_RE = re.compile(
    r"^(?P<prefix>.*?)"
    r"\s+(?P<n1>-?\d[\d,]*(?:\.\d+)?)"
    r"\s+(?P<n2>-?\d[\d,]*(?:\.\d+)?)"
    r"\s+(?P<n3>-?\d[\d,]*(?:\.\d+)?)\s*$"
)


def _parse_via_text_lines(doc) -> List[InvoiceItemCreate]:
    """Strategy 2: line-based scan for receipt-style invoices.

    Format assumed: a header line ("...Qty...Price...Amount..."), then
    rows where the last three whitespace-separated tokens are
    (qty, unit_price, line_total). Anything else on the line is the
    leading metadata (item code, HSN, etc.). The row's description is
    the very next non-empty line below — common for thermal receipts
    that wrap each item across two lines.

    Operates on the WHOLE doc (all pages concatenated) so multi-page
    receipts where the header appears only on page 0 are handled.
    """
    parts = []
    for p in doc:
        parts.append(p.get_text("text") or "")
    text = "\n".join(parts)
    lines = [ln.rstrip() for ln in text.splitlines()]

    # Find header
    header_idx: Optional[int] = None
    for i, ln in enumerate(lines):
        if _HEADER_LINE_RE.search(ln):
            header_idx = i
            break
    if header_idx is None:
        return []

    items: List[InvoiceItemCreate] = []
    line_no = 1
    i = header_idx + 1
    # Skip over secondary header lines (e.g. "Category   Item Name      UQC  Taxable Amt")
    while i < len(lines) and (
        not lines[i].strip()
        or re.fullmatch(r"-+", lines[i].strip())
        or re.search(r"\b(uqc|taxable|category|item\s*name|description)\b", lines[i], re.I)
    ):
        i += 1

    while i < len(lines):
        stripped = lines[i].strip()
        if not stripped:
            i += 1
            continue
        if _END_LINE_RE.search(stripped):
            break
        m = _TRAILING_3NUMS_RE.match(stripped)
        if not m:
            i += 1
            continue

        qty = _parse_decimal(m.group("n1")) or Decimal("1")
        unit_price = _parse_decimal(m.group("n2")) or Decimal("0")
        amount = _parse_decimal(m.group("n3")) or Decimal("0")

        # Sanity check: total should be roughly qty*unit (within 30%) — guards
        # against capturing a header repetition or summary row.
        expected = qty * unit_price
        if expected > 0:
            ratio = abs(amount - expected) / max(expected, Decimal("1"))
            # Allow large gap because tax/discount can change the line total
            # in either direction; we just want to reject crazy mismatches.
            if ratio > Decimal("5"):
                i += 1
                continue

        # Description: prefer the line immediately below (typical 2-line
        # receipt format). If that line is empty / a separator / itself a
        # data line, fall back to the prefix of the current data line.
        desc = ""
        j = i + 1
        while j < len(lines):
            cand = lines[j].strip()
            if not cand or re.fullmatch(r"-+", cand):
                j += 1
                continue
            if _TRAILING_3NUMS_RE.match(cand):
                # Next data row — current row has no paired description.
                break
            # Strip a trailing UQC + taxable amount tail.
            cand = re.sub(
                r"\s+(PC|NO|KG|MT|EA|UNIT|PCS|NOS)\s+\d[\d.,]*\s*$",
                "",
                cand,
                flags=re.I,
            )
            desc = re.sub(r"\s+", " ", cand)
            j += 1
            break

        if not desc:
            desc = re.sub(r"\s+", " ", m.group("prefix")).strip()

        if not desc or _NON_ITEM_DESC.match(desc):
            i = j
            continue

        items.append(
            InvoiceItemCreate(
                line_number=line_no,
                description=desc[:1024],
                quantity=qty if qty > 0 else Decimal("1"),
                unit_price=unit_price,
                amount=amount,
                tax_rate=None,
            )
        )
        line_no += 1
        i = j

    return items


# ---- Public entry point ----------------------------------------------


def extract_line_items(file_bytes: bytes, mime_type: str) -> List[InvoiceItemCreate]:
    """Return parsed line items, or [] if the file isn't a digital PDF.

    Two-strategy fallback chain:
      1. `page.find_tables()` — works for invoices with ruling lines.
      2. Text-line scan      — works for thermal receipts / narrow PDFs.

    Never raises — failure is treated as "no items found".
    """
    if not mime_type or "pdf" not in mime_type.lower():
        return []
    try:
        import fitz  # PyMuPDF
    except ImportError:
        log.warning("pymupdf_not_installed_skipping_line_items")
        return []

    items: List[InvoiceItemCreate] = []
    next_line = 1
    try:
        doc = fitz.open(stream=file_bytes, filetype="pdf")
    except Exception as exc:
        log.warning("line_item_parser_open_failed", error=str(exc))
        return []

    try:
        # ----- Strategy 1: ruled tables (per-page, with their own headers) -----
        picked_strategy = None
        for page in doc:
            for data in _parse_via_find_tables(page):
                header_idx: Optional[int] = None
                cmap: Optional[_ColumnMap] = None
                for ri, row in enumerate(data):
                    cm = _detect_header(row)
                    if cm:
                        header_idx, cmap = ri, cm
                        break
                if cmap is None or header_idx is None:
                    continue

                for row in data[header_idx + 1:]:
                    if _is_stop_row(row):
                        break
                    item = _row_to_item(row, cmap, next_line)
                    if item is None:
                        continue
                    items.append(item)
                    next_line += 1
                    picked_strategy = "find_tables"

        # ----- Strategy 2: text-line scan across all pages (only if tables yielded nothing) -----
        if picked_strategy is None:
            text_items = _parse_via_text_lines(doc)
            for it in text_items:
                it.line_number = next_line
                items.append(it)
                next_line += 1
    finally:
        doc.close()

    log.info(
        "line_item_parser_result",
        items_found=len(items),
        mime_type=mime_type,
    )
    return items
