"""Heuristic scalar-field extractor for digital PDF invoices.

Companion to ``line_item_parser`` but for the scalar fields that live on
the ``Invoice`` row itself: vendor name / address / phone / email,
invoice number / date, PO number, terms, total quantity, GST / IGST /
CGST, total amount.

Why this exists
---------------
The fine-tuned LayoutLMv3 model has token-classification heads for
these fields, but its accuracy varies wildly across vendors — invoices
with layouts it wasn't trained on (Pace Tel, etc.) produce mostly
empty fields or garbage values (e.g. total_amount=2.00 on a ₹20 lakh
invoice).

This parser runs *after* the model in the pipeline. For each scalar
field, if the model produced a non-null value we keep it; otherwise we
fall back to label-anchored regex extraction over the PDF text.

Approach
--------
1. ``page.get_text("text")`` → ordered list of lines.
2. For each field, walk the lines looking for any of its label
   patterns. When a label is found, the value comes from:
     a) the same line, after the colon (``Invoice No : IDW2825``), or
     b) the next non-empty line (``Invoice Date\\n12/03/2026``).
3. The candidate value is validated against a field-specific regex
   (date, decimal, email, etc.) before being accepted.
4. If a field has no reliable label (e.g. vendor name), fall back to
   structural heuristics — e.g. the first line containing a corporate
   suffix (Pvt. Ltd. / LLP / Inc.).

Never raises — failure is silently ``None``.
"""
from __future__ import annotations

import re
from datetime import date as _date, datetime
from decimal import Decimal, InvalidOperation
from typing import Dict, List, Optional, Tuple

from app.core.logging import get_logger

log = get_logger(__name__)


# --- Regex toolkit -----------------------------------------------------

# Currency-aware decimal number. Tolerates 1,23,456.78 and 1,234,567.89.
_NUMERIC_TOKEN = re.compile(r"-?\d{1,3}(?:[,\s]?\d{2,3})*(?:\.\d+)?")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# Phone: optional + and country code, allows spaces / dashes / parens. We
# require >= 8 digits total so it doesn't match invoice numbers.
_PHONE_RE = re.compile(
    r"(?:\+?\d{1,3}[\s-]?)?\(?\d{2,4}\)?[\s.-]?\d{3,4}[\s.-]?\d{3,4}"
)
_GSTIN_RE = re.compile(r"\b\d{2}[A-Z]{5}\d{4}[A-Z]\d[Z][A-Z\d]\b")
_DATE_RE = re.compile(
    r"\b(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{2,4})\b"
    r"|\b(\d{4})[/.\-](\d{1,2})[/.\-](\d{1,2})\b"
    r"|\b(\d{1,2})[\s-]([A-Za-z]{3,9})[\s-](\d{2,4})\b"
)

# Label keys → list of regex label-prefix patterns (case-insensitive,
# matched as substring). Order = priority.
_LABELS = {
    "invoice_number": [
        r"invoice\s*(no|number|#)\.?", r"bill\s*(no|number)", r"inv\.?\s*no",
        r"document\s*no",
    ],
    "invoice_date": [
        r"invoice\s*date", r"bill\s*date", r"inv\.?\s*date",
        r"date\s*of\s*invoice", r"^\s*date\b",
    ],
    "due_date": [r"due\s*date", r"payment\s*due"],
    "purchase_order": [
        r"customer\s*po\s*no", r"customer\s*p\.?o\.?",
        r"purchase\s*order(\s*no|\s*#)?", r"^\s*po\.?\s*no", r"^\s*p\.?o\.?\s*number",
    ],
    "terms_and_conditions": [
        r"payment\s*terms", r"terms\s*&?\s*conditions",
        r"^\s*terms\b", r"net\s*days",
    ],
    "total_amount": [
        r"grand\s*total", r"invoice\s*total", r"net\s*bill\s*amount",
        r"net\s*amount\s*payable", r"^\s*total\s*amount", r"amount\s*due",
        r"^\s*total\s*\(₹\)", r"^\s*total\s*\(rs\)", r"^\s*total\s*$",
    ],
    "subtotal": [r"sub\s*total", r"taxable\s*(value|amount)", r"sub-?total"],
    "total_quantity": [
        r"total\s*qty", r"total\s*quantity", r"total\s*items",
    ],
    "gst": [r"^\s*gst\s+amount", r"^\s*gst\s*[:\s]", r"sgst\s*amount", r"^\s*sgst\b"],
    "igst": [r"^\s*igst\s+amount", r"^\s*igst\s*[:\s]"],
    "cgst": [r"^\s*cgst\s+amount", r"^\s*cgst\s*[:\s]"],
    "delivery_location": [
        r"place\s*of\s*supply", r"place\s*of\s*delivery",
        r"ship\s*to\s*location", r"^\s*destination\b",
        r"delivery\s*location",
    ],
    "delivery_details": [
        r"shipping\s*address", r"ship\s*to\s*address",
        r"delivery\s*address", r"deliver\s*to",
        r"consignee\s*address",
    ],
}

# Compiled labels: dict[name] -> list[Pattern]
_COMPILED_LABELS: Dict[str, List[re.Pattern]] = {
    name: [re.compile(p, re.I) for p in pats] for name, pats in _LABELS.items()
}

# A flat union of every label pattern (for "is this line *just* a label?" checks).
# A line that matches any of these AND has no numeric/value content after the
# match is treated as a sibling label and skipped when picking the value of
# the field above it.
_ANY_LABEL_RE = re.compile(
    "|".join(
        f"(?:{p})"
        for pats in _LABELS.values()
        for p in pats
    )
    + r"|^\s*e[\s.-]?way\s*bill"
    + r"|^\s*place\s*of\s*supply"
    + r"|^\s*vehicle\s*no"
    + r"|^\s*transporter"
    + r"|^\s*shipping\s*address"
    + r"|^\s*billing\s*address"
    + r"|^\s*state\s*code"
    + r"|^\s*hsn"
    + r"|^\s*sac"
    + r"|^\s*pan\s*no"
    + r"|^\s*gstin"
    + r"|^\s*item\s*description",
    re.I,
)


def _is_label_only_line(line: str) -> bool:
    """True if the line looks like a column-header / field-label by itself
    (no value content beyond the label words and trailing punctuation)."""
    s = (line or "").strip()
    if not s:
        return False
    if not _ANY_LABEL_RE.search(s):
        return False
    # If the line also contains a number / email / decimal, it likely *has* a
    # value — don't treat it as label-only.
    if re.search(r"\d", s) or _EMAIL_RE.search(s):
        # …unless the only digits are in something like "PO No" / "E-Way Bill No"
        # / "GSTIN No" — i.e. the digits are part of the label itself.
        no_digits = re.sub(r"\d+", "", s)
        if re.fullmatch(r"\s*(?:[A-Za-z\s&./()\-]+|[:\-–—])+\s*", no_digits or " "):
            # Strip the label match and see if anything number-like remains.
            stripped = _ANY_LABEL_RE.sub("", s)
            if not re.search(r"\d", stripped):
                return True
        return False
    return True

# A "non-value" string we should reject when picking the next line.
_NON_VALUE_RE = re.compile(
    r"^\s*[:\-—–]?\s*$|^\s*\(?₹\)?\s*$|^\s*rs\.?\s*$", re.I
)
# Corporate suffixes — anchor for vendor-name fallback.
_CORP_SUFFIX_RE = re.compile(
    r"\b(pvt\.?\s*ltd|private\s*limited|p\.?\s*ltd|limited|"
    r"llp|inc\.?|incorporated|corp\.?|corporation|"
    r"co\.?\s*ltd|co\b|company|gmbh|s\.?a\.?|s\.?r\.?l\.?|"
    r"unit\s+of\b|enterprises?|industries|systems?\s*pvt|trent\s+ltd)\b",
    re.I,
)


def _parse_decimal(token: str) -> Optional[Decimal]:
    """Decimal parsing tolerating Indian (1,23,456.78) + Western formats."""
    if token is None:
        return None
    s = str(token).strip()
    # Strip currency words / symbols.
    s = re.sub(r"[₹₨$€£¥]|rs\.?|inr|usd|eur|gbp", "", s, flags=re.I).strip()
    if not s:
        return None
    # If there are both '.' and ',', the rightmost is the decimal sep.
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s and re.match(r"^-?\d{1,3}(,\d{2,3})+(\.\d+)?$", s):
        # 1,23,456.78 (Indian) or 1,234,567.89 (Western) — both treat , as thousands.
        s = s.replace(",", "")
    try:
        return Decimal(s)
    except (InvalidOperation, ValueError):
        return None


def _parse_date(token: str) -> Optional[_date]:
    if not token:
        return None
    s = str(token).strip()
    m = _DATE_RE.search(s)
    if not m:
        return None
    g = m.groups()
    months = {
        "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
        "jul": 7, "aug": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
    }
    try:
        if g[0]:                            # dd/mm/yy(yy)
            d, mo, y = int(g[0]), int(g[1]), int(g[2])
        elif g[3]:                          # yyyy-mm-dd
            y, mo, d = int(g[3]), int(g[4]), int(g[5])
        else:                               # 12 Mar 2026
            d = int(g[6])
            mo = months.get(g[7][:3].lower())
            y = int(g[8])
            if mo is None:
                return None
        if y < 100:
            y += 2000 if y < 70 else 1900
        # Heuristic: dd/mm vs mm/dd ambiguous when both <=12. Default to
        # day-first (Indian/EU); swap if month would be invalid.
        if mo > 12 and d <= 12:
            d, mo = mo, d
        return _date(y, mo, d)
    except Exception:
        return None


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def _value_after_label(line: str, label_pat: re.Pattern) -> str:
    """Return whatever follows the label match on the same line."""
    m = label_pat.search(line)
    if not m:
        return ""
    rest = line[m.end():]
    # Drop a leading colon / dash if present.
    return re.sub(r"^\s*[:\-]\s*", "", rest).strip()


def _next_non_empty(
    lines: List[str],
    idx: int,
    max_lookahead: int = 8,
    skip_label_lines: bool = True,
) -> Optional[Tuple[int, str]]:
    """Return (idx, stripped_line) of the next *value-looking* line.

    Skips:
      - empty / punctuation-only lines (``:``, ``—``, ``₹``)
      - sibling label lines (``E-Way Bill No`` after ``Invoice No``) when
        ``skip_label_lines=True``
    """
    for j in range(idx + 1, min(idx + 1 + max_lookahead, len(lines))):
        s = lines[j].strip()
        if not s:
            continue
        if _NON_VALUE_RE.match(s):
            continue
        if skip_label_lines and _is_label_only_line(s):
            continue
        return j, s
    return None


def _find_label_value(
    lines: List[str],
    label_pats: List[re.Pattern],
    *,
    validator,
    multi_line: bool = False,
    reverse: bool = False,
) -> Optional[str]:
    """Search ``lines`` for any label pattern; return a valid value.

    `validator(s)` decides whether a candidate string is a usable value.
    If `multi_line`, accumulate up to 3 trailing lines until the validator
    accepts the joined string (used for addresses).
    If `reverse`, walk lines bottom-up — useful for totals/taxes which
    almost always live in a summary at the foot of the invoice (a "first
    match wins" search would pick up an early per-line-item value of 0.00
    instead).
    """
    rng = range(len(lines) - 1, -1, -1) if reverse else range(len(lines))
    for i in rng:
        raw = lines[i]
        for pat in label_pats:
            if not pat.search(raw):
                continue
            same = _value_after_label(raw, pat)
            if same and validator(same):
                return same
            nxt = _next_non_empty(lines, i)
            if nxt is None:
                continue
            j, cand = nxt
            if validator(cand):
                return cand
            if multi_line:
                acc = cand
                for k in range(j + 1, min(j + 4, len(lines))):
                    extra = lines[k].strip()
                    if not extra:
                        break
                    acc = f"{acc}, {extra}"
                    if validator(acc):
                        return acc
    return None


# ---- Per-field validators --------------------------------------------


def _v_invoice_number(s: str) -> bool:
    s = s.strip().lstrip(".:#- ")
    if len(s) < 3 or len(s) > 64:
        return False
    # Reject pure dates, pure money.
    if _parse_date(s):
        return False
    if re.fullmatch(r"[\d.,\s₹$]+", s):
        return False
    # Reject when it's clearly a multi-word capitalized phrase with no
    # digits / slashes / dashes (probably a sibling label like
    # "E-Way Bill No" or "Customer Po Date").
    if re.fullmatch(r"[A-Za-z][A-Za-z\s]+", s) and len(s.split()) >= 2:
        return False
    return bool(re.search(r"[A-Za-z0-9]", s))


def _v_po_number(s: str) -> bool:
    """Stricter than _v_invoice_number: PO numbers in our corpus always
    contain a digit and usually a slash or dash. Reject "City Name" style
    junk that label-anchored search picks up in multi-column layouts."""
    s = s.strip().lstrip(".:#- ")
    if not _v_invoice_number(s):
        return False
    if not re.search(r"\d", s):
        return False
    return True


def _v_date(s: str) -> bool:
    return _parse_date(s) is not None


_TERMS_HINT = re.compile(
    r"\b(\d+\s*days?|net\s*\d+|cod\b|advance\b|prepaid\b|on\s*delivery|"
    r"days\s*from|immediate|on\s*receipt|[0-9]+%)",
    re.I,
)


def _v_terms(s: str) -> bool:
    s = s.strip()
    if not (1 < len(s) <= 200):
        return False
    # Strict: must match a recognisable terms phrase. Otherwise we end up
    # accepting "of Delivery" / "Place of Supply" etc. when the label and
    # value are on different visual columns.
    return bool(_TERMS_HINT.search(s))


def _v_decimal(s: str) -> bool:
    return _parse_decimal(s) is not None


def _v_qty(s: str) -> bool:
    n = _parse_decimal(s)
    return n is not None and 0 <= n <= 1_000_000


def _v_money(s: str) -> bool:
    n = _parse_decimal(s)
    return n is not None and 0 <= n <= Decimal("9999999999")


def _v_short_text(s: str) -> bool:
    """Single-line plausible text value (place names, codes)."""
    s = s.strip()
    return 1 < len(s) <= 200 and bool(re.search(r"[A-Za-z]", s))


def _v_long_text(s: str) -> bool:
    """Multi-line address-like blob."""
    s = s.strip()
    return 3 < len(s) <= 1000 and bool(re.search(r"[A-Za-z]", s))


# A token shaped like *money*: must contain a comma OR a decimal point.
# This is the key filter that distinguishes "1,234.56" / "1234.56" amounts
# from item codes (600000232001) / HSN codes (84186920) / PO numbers
# (R396/5001880665) — which are pure integers when stripped.
_MONEY_TOKEN = re.compile(
    r"-?(?:\d{1,3}(?:,\d{2,3})+(?:\.\d+)?"   # 1,23,456.78 or 1,234,567
    r"|\d+\.\d+)"                            # 12345.67
)


def _collect_money_near_labels(
    lines: List[str], label_pats: List[re.Pattern], window: int = 3
) -> List[Decimal]:
    """Return every money-shaped number that appears within ``window``
    lines of any label match.

    "Money-shaped" means the source token had a comma or decimal point —
    guards against item codes / HSN codes / bare integers being misread.
    Pure percentage lines (``18%``) are skipped.
    """
    out: List[Decimal] = []
    for i, raw in enumerate(lines):
        for pat in label_pats:
            if not pat.search(raw):
                continue
            lo = max(0, i - window)
            hi = min(len(lines), i + window + 1)
            for k in range(lo, hi):
                ln = lines[k]
                if re.fullmatch(r"\s*\d+(?:\.\d+)?\s*%\s*", ln):
                    continue
                for tok in _MONEY_TOKEN.findall(ln):
                    n = _parse_decimal(tok)
                    if n is None or n <= 0:
                        continue
                    out.append(n)
    return out


def _largest_amount_for_labels(
    lines: List[str], label_pats: List[re.Pattern], window: int = 3
) -> Optional[Decimal]:
    """Pick the LARGEST money-shaped value across every label match.

    Why "largest" and not "first": invoices routinely repeat the word
    Total in different roles (line-item total, tax total, grand total).
    Any single anchor — first occurrence, last occurrence, next non-empty
    line — picks the wrong one for *some* layouts. The grand total is
    always the biggest, so this rule is robust across our corpus
    (Vizlogic, Pacetel, Westside, Amazon, TRESOR).
    """
    candidates = _collect_money_near_labels(lines, label_pats, window=window)
    return max(candidates) if candidates else None


def _extract_tax_summary_block(lines: List[str]) -> Dict[str, Decimal]:
    """Detect a tax-summary block: 2-4 stacked CGST/SGST/IGST/GST-Amount
    labels followed by the same number of value lines, in order.

    Returns a dict keyed by ``cgst``/``sgst``/``igst``/``gst`` with the
    parsed Decimal. ``sgst`` is mapped onto ``gst`` (the column we have).
    Robust to leading whitespace / trailing currency markers.
    """
    label_re = re.compile(
        r"^\s*(c?gst|sgst|igst|s?gst|gst|sgst/utgst|sgst\s*/\s*utgst)"
        r"\s*(amount|amt)?\s*[₹\s]*$",
        re.I,
    )

    def _value_decimal(line: str) -> Optional[Decimal]:
        s = line.strip()
        # Accept leading "₹"/spacing + a money-shaped token (must have ./,).
        m = re.fullmatch(r"\s*₹?\s*(-?\d[\d,]*(?:\.\d+)?)\s*", s)
        if not m:
            return None
        return _parse_decimal(m.group(1))

    out: Dict[str, Decimal] = {}
    i = 0
    while i < len(lines):
        # Skip until a label match.
        if not label_re.match(lines[i] or ""):
            i += 1
            continue

        # Collect consecutive labels.
        labels: List[str] = []
        while i < len(lines):
            m = label_re.match(lines[i] or "")
            if not m:
                break
            tok = (m.group(1) or "").lower().replace(" ", "").replace("/", "")
            # Normalize: SGST → gst (we don't have a separate sgst column).
            if tok in ("sgst", "sgstutgst"):
                labels.append("gst")
            elif tok in ("cgst",):
                labels.append("cgst")
            elif tok in ("igst",):
                labels.append("igst")
            elif tok in ("gst",):
                labels.append("gst")
            else:
                labels.append(tok)
            i += 1

        if len(labels) < 2:
            continue

        # Collect a matching run of value lines.
        values: List[Decimal] = []
        while i < len(lines) and len(values) < len(labels):
            ln = lines[i]
            if not ln.strip():
                i += 1
                continue
            v = _value_decimal(ln)
            if v is None:
                break
            values.append(v)
            i += 1

        # Pair by index — only assign when we have a 1:1 match.
        if len(values) == len(labels):
            for label, val in zip(labels, values):
                # Don't overwrite if we already saw a more confident value
                # earlier in the doc.
                out.setdefault(label, val)
    return out


# ---- Vendor name + address (no clean label, structural heuristic) ----


def _heuristic_vendor_and_address(
    lines: List[str],
) -> Tuple[Optional[str], Optional[str]]:
    """Pick the first plausible vendor name from the document head.

    Strategy: scan the first ~25 lines, prefer a line that
    (a) contains a corporate suffix or
    (b) is the first non-trivial all-caps line.
    Address = up to the next 4 lines until we hit a phone / email /
    GSTIN / a label-looking line.
    """
    head = [ln.strip() for ln in lines[:30]]
    vendor_idx = None
    for i, ln in enumerate(head):
        if not ln or len(ln) < 3 or ln.lower().startswith(
            (
                "tax invoice", "invoice", "original for", "bill",
                "credit note", "page ",
                # "For :" / "For:" introduces a signature block at the foot
                # of the invoice — same legal entity as the header but with
                # extra punctuation that makes a poor vendor name.
                "for :", "for:", "authorized", "authorised",
            )
        ):
            continue
        if _CORP_SUFFIX_RE.search(ln):
            vendor_idx = i
            break
    if vendor_idx is None:
        # Fallback: first line of >=4 chars with at least one letter and no
        # colon (colons usually mean it's a label).
        for i, ln in enumerate(head):
            if (
                len(ln) >= 4
                and ":" not in ln
                and re.search(r"[A-Za-z]", ln)
                and not ln.lower().startswith(
                    ("tax invoice", "invoice", "original", "bill", "credit", "page")
                )
            ):
                vendor_idx = i
                break
    if vendor_idx is None:
        return None, None

    vendor = _norm(head[vendor_idx])
    addr_parts: List[str] = []
    for j in range(vendor_idx + 1, min(vendor_idx + 6, len(head))):
        cand = head[j].strip()
        if not cand:
            if addr_parts:
                break
            continue
        low = cand.lower()
        # Stop at email/phone/GSTIN/label lines.
        if (
            _EMAIL_RE.search(cand)
            or _GSTIN_RE.search(cand)
            or low.startswith(("gstin", "pan ", "phone", "tel", "fax", "email"))
            or low.startswith(("invoice", "bill", "tax ", "shipping", "billing"))
            or ":" in cand
        ):
            break
        addr_parts.append(cand)
    address = ", ".join(addr_parts) if addr_parts else None
    return vendor, address


# ---- Public entry point ----------------------------------------------


def extract_scalar_fields(
    file_bytes: bytes, mime_type: str
) -> Dict[str, object]:
    """Best-effort dict of scalar fields parsed from a digital PDF.

    Keys (any subset may be present):
        vendor_name, vendor_address, vendor_phone, vendor_email,
        invoice_number, invoice_date, due_date, purchase_order,
        terms_and_conditions, total_amount, subtotal,
        total_quantity, gst, igst, cgst.

    Always safe to call — bad input / scans / empty PDFs return ``{}``.
    """
    if not mime_type or "pdf" not in mime_type.lower():
        return {}
    try:
        import fitz  # PyMuPDF
    except ImportError:
        return {}

    try:
        doc = fitz.open(stream=file_bytes, filetype="pdf")
    except Exception as exc:
        log.warning("scalar_parser_open_failed", error=str(exc))
        return {}

    try:
        text_parts = [p.get_text("text") or "" for p in doc]
    finally:
        doc.close()
    full = "\n".join(text_parts)
    lines = [ln for ln in full.splitlines() if ln is not None]

    out: Dict[str, object] = {}

    # 1) Email / phone / GSTIN — content-anchored, no label needed.
    em = _EMAIL_RE.search(full)
    if em:
        out["vendor_email"] = em.group(0)

    # Phones: prefer one near a "Phone"/"Tel"/"Mob" label; fall back to
    # the first plausible phone in the document.
    phone_lines = [
        ln for ln in lines
        if re.search(r"\b(phone|tel|mobile|mob|contact)\b", ln, re.I)
    ]
    phone = None
    for ln in phone_lines + lines:
        m = _PHONE_RE.search(ln)
        if not m:
            continue
        cand = re.sub(r"\s+", " ", m.group(0)).strip()
        digits = re.sub(r"\D", "", cand)
        if 8 <= len(digits) <= 15:
            phone = cand
            break
    if phone:
        out["vendor_phone"] = phone

    # 2) Label-anchored fields.
    # ---- GSTIN: stamped wherever it appears in the document head (it's a
    # 15-character string with a strict format, so we don't need a label).
    gstin_match = _GSTIN_RE.search(full)
    if gstin_match:
        out["gst_number"] = gstin_match.group(0)

    # ---- Non-amount fields use linear label-anchored next-line search.
    text_specs = [
        ("invoice_number",       _COMPILED_LABELS["invoice_number"],       _v_invoice_number),
        ("invoice_date_str",     _COMPILED_LABELS["invoice_date"],         _v_date),
        ("due_date_str",         _COMPILED_LABELS["due_date"],             _v_date),
        ("purchase_order",       _COMPILED_LABELS["purchase_order"],       _v_po_number),
        ("terms_and_conditions", _COMPILED_LABELS["terms_and_conditions"], _v_terms),
        ("delivery_location",    _COMPILED_LABELS["delivery_location"],    _v_short_text),
        ("delivery_details",     _COMPILED_LABELS["delivery_details"],     _v_long_text),
    ]
    for key, pats, validator in text_specs:
        v = _find_label_value(lines, pats, validator=validator)
        if v is None:
            continue
        if key.endswith("_str"):
            base = key[:-4]
            d = _parse_date(v)
            if d is not None:
                out[base] = d
        else:
            out[key] = _norm(v)

    # ---- total_amount first ("largest money-shaped value near any
    # 'Total' / 'Grand Total' / 'Net Bill' label").
    total = _largest_amount_for_labels(lines, _COMPILED_LABELS["total_amount"])
    if total is not None:
        out["total_amount"] = total

    # ---- Tax-summary block: consecutive label lines (CGST/SGST/IGST/GST
    # Amount …) followed by consecutive value lines. Pair them by index.
    # This handles the Pacetel layout where 3 labels stack above 3 values.
    block_taxes = _extract_tax_summary_block(lines)
    for k in ("gst", "igst", "cgst"):
        if k in block_taxes:
            out[k] = block_taxes[k]

    # ---- Fallback for taxes / subtotal: "largest money-shaped near label",
    # excluding the total. window=4 because tax-summary blocks often stack
    # 3 labels above 3 values.
    def _pick_tax(key: str) -> Optional[Decimal]:
        cands = _collect_money_near_labels(
            lines, _COMPILED_LABELS[key], window=4,
        )
        if total is not None:
            cands = [c for c in cands if c != total and c <= total / 2]
        return max(cands) if cands else None

    for key in ("subtotal", "gst", "igst", "cgst"):
        if out.get(key) is not None:
            continue
        n = _pick_tax(key)
        if n is not None:
            out[key] = n

    # total_quantity uses a small-integer validator — "largest near label"
    # would also work but a simple anchored search is enough.
    qty = _find_label_value(
        lines, _COMPILED_LABELS["total_quantity"], validator=_v_qty,
    )
    if qty is not None:
        n = _parse_decimal(qty)
        if n is not None:
            out["total_quantity"] = n

    # 3) Strip stray punctuation from invoice_number ("/" / ":" prefixes).
    if isinstance(out.get("invoice_number"), str):
        out["invoice_number"] = out["invoice_number"].lstrip(".:#- ").strip()

    # 3b) Currency detection — defaults to INR when the document contains
    # ₹/Rs/INR markers, a GSTIN, or any of the GST tax fields. This is
    # *critical* for correct UI display: if currency is wrong, formatMoney
    # multiplies by the FX rate and shows totals 80× too large.
    indian_signal = bool(
        _GSTIN_RE.search(full)
        or re.search(r"₹|\brs\.?\b|\binr\b", full, re.I)
        or any(k in out for k in ("gst", "igst", "cgst"))
    )
    if indian_signal:
        out["currency"] = "INR"

    # 4) Vendor name + address (structural).
    vendor, address = _heuristic_vendor_and_address(lines)
    if vendor:
        out.setdefault("vendor_name", vendor)
    if address:
        out.setdefault("vendor_address", address)

    log.info(
        "scalar_parser_result",
        keys=sorted(out.keys()),
        mime_type=mime_type,
    )
    return out
