"""Rule-based natural-language → structured query plan.

This is the only "smart" piece of the chatbot. It takes a free-text
prompt and produces a ``ParsedQuery`` dict that downstream code can
turn directly into SQLAlchemy filters.

Why a rule-based parser
-----------------------
Most invoice-search prompts in this app fall into a small grammar:

    [show|list|find|how many] [<table>] [from <vendor>]
        [in <date>|on <date>|between <date> and <date>|last <unit>]
        [above|below|between] <amount>
        [posted|approved|pending|review|rejected]
        [GSTIN <gstin>] [free-text terms]

A regex + keyword pipeline handles the long tail of phrasings ("show
me", "give me a list of", "what are the…") without any external
dependency. Anything we can't classify falls through to a free-text
search across all extracted fields, so the chat is never useless.

Entity types extracted
----------------------
- vendor          (str)
- amount_min/max  (Decimal)
- date_from/to    (date)
- status          (InvoiceStatus enum value)
- gstin           (str)
- free_text       (str — anything left over)

Plus the *target table* (invoices / assets / line_items) and the
*intent kind* (search / count / aggregate / help).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Optional


# ----------------------------- Constants -------------------------------

# Intent triggers — first match wins.
_HELP_RE = re.compile(
    r"^\s*(help|what can (you|i)|how (do|can) i|examples?)\b", re.I,
)
_COUNT_RE = re.compile(r"\b(how many|count of|number of|total\s+count)\b", re.I)
_AGG_RE = re.compile(
    r"\b(top\s+\d+|highest|biggest|lowest|smallest|sum of|average|mean)\b", re.I,
)

_TARGET_KEYWORDS = {
    "search_assets": ("asset", "assets", "unit", "units", "product", "products"),
    "search_line_items": ("line item", "line items", "lineitem", "items"),
    # search_invoices is the default
}

# Status → InvoiceStatus value (matches enum in app.db.models.invoice).
_STATUS_KEYWORDS: Dict[str, str] = {
    "posted": "POSTED",
    "auto-approved": "AUTO_APPROVED",
    "auto approved": "AUTO_APPROVED",
    "approved": "APPROVED",
    "pending review": "REVIEW_REQUIRED",
    "review required": "REVIEW_REQUIRED",
    "needs review": "REVIEW_REQUIRED",
    "in review": "REVIEW_REQUIRED",
    "review": "REVIEW_REQUIRED",
    "pending": "REVIEW_REQUIRED",
    "rejected": "REJECTED",
    "failed": "FAILED",
    "processing": "PROCESSING",
    "uploaded": "UPLOADED",
}

# Money unit multipliers.
_MONEY_UNITS = {
    "k": Decimal("1000"),
    "thousand": Decimal("1000"),
    "lakh": Decimal("100000"),
    "lac": Decimal("100000"),
    "l": Decimal("100000"),
    "crore": Decimal("10000000"),
    "cr": Decimal("10000000"),
    "million": Decimal("1000000"),
    "m": Decimal("1000000"),
    "billion": Decimal("1000000000"),
    "b": Decimal("1000000000"),
    "": Decimal("1"),
}

# Number with optional unit suffix.
_NUM_UNIT = (
    r"(?P<num>\d+(?:[,\d]*)?(?:\.\d+)?)"
    r"\s*(?P<unit>k|thousand|lakh|lac|l|crore|cr|million|m|billion|b)?"
)

# Amount filters: "above 1 lakh", "below 5000", "between 1L and 5L".
_AMOUNT_ABOVE = re.compile(
    r"(?:above|over|more\s+than|greater\s+than|>=|>)\s*₹?\s*" + _NUM_UNIT,
    re.I,
)
_AMOUNT_BELOW = re.compile(
    r"(?:below|under|less\s+than|fewer\s+than|<=|<)\s*₹?\s*" + _NUM_UNIT,
    re.I,
)
_AMOUNT_BETWEEN = re.compile(
    r"between\s*₹?\s*" + _NUM_UNIT.replace("num", "n1").replace("unit", "u1")
    + r"\s*(?:and|to|-)\s*₹?\s*"
    + _NUM_UNIT.replace("num", "n2").replace("unit", "u2"),
    re.I,
)

# Vendor: noun phrase after an explicit vendor preposition. We don't
# include a bare "of" — it false-positives on "by total"/"of total"/etc.
_VENDOR_RE = re.compile(
    # Prepositional / labelled trigger that ALWAYS ends with one or more
    # whitespace characters so the vendor capture starts at the first
    # alphanumeric of the vendor name.
    r"\b(?:from\s+|by\s+vendor\s+|of\s+vendor\s+|for\s+vendor\s+|"
    r"vendor(?:\s+name)?\s*(?:is|=|:|named|called)\s+|"
    r"vendor\s*[:=]\s*)"
    r"(?P<vendor>[A-Za-z][\w&'.\-/]*(?:\s+[A-Za-z][\w&'.\-/]*){0,5}?)"
    r"(?=\s+(?:in|with|where|that|which|and|above|below|between|over|under|"
    r"posted|pending|approved|rejected|review|on|from|to|last|this|gstin|"
    r"₹|\$|for)|\s*$|[?.,])",
    re.I,
)

# Attribute-value patterns. Phrases of the shape
#     "<attribute name> <connector> <value>"
# Where connector ∈ {is, =, :, named, called, equals, like}.
# These take precedence over the dumb filler-strip free-text path so
# that prompts like "asset name is Oppo" produce a real filter instead
# of garbage like free_text="Give whose name Oppo".
_ATTR_VALUE_PATTERNS: List[tuple[str, re.Pattern]] = [
    (
        "asset_name",
        re.compile(
            r"\basset\s*(?:name)?\s*(?:is|=|:|named|called|equals|like)\s+"
            r"(?P<v>[A-Za-z0-9][\w&'.\-/]*(?:\s+[A-Za-z0-9][\w&'.\-/]*){0,4}?)"
            r"(?=\s+(?:in|with|where|and|on|from|to|posted|pending|approved|"
            r"rejected|review|above|below|between)|\s*$|[?.,])",
            re.I,
        ),
    ),
    (
        "brand",
        re.compile(
            # Connector is OPTIONAL — "brand OPPO" works without "is".
            r"\bbrand\s*(?:name)?\s*(?:is|=|:|named|called|equals|like)?\s+"
            r"(?P<v>[A-Za-z0-9][\w&'.\-/]*(?:\s+[A-Za-z0-9][\w&'.\-/]*){0,3}?)"
            r"(?=\s+(?:in|with|where|and|on|from|to|posted|pending|approved|"
            r"rejected|review|above|below|between)|\s*$|[?.,])",
            re.I,
        ),
    ),
    (
        "model",
        re.compile(
            r"\bmodel\s*(?:no\.?|number|name)?\s*(?:is|=|:|equals|like)?\s+"
            r"(?P<v>[A-Za-z0-9][\w&'.\-/]+(?:\s+[A-Za-z0-9][\w&'.\-/]+){0,2}?)"
            r"(?=\s+(?:in|with|where|and|on|from|to|posted|pending|approved|"
            r"rejected|review|above|below|between)|\s*$|[?.,])",
            re.I,
        ),
    ),
    (
        "serial",
        re.compile(
            r"\bserial\s*(?:no\.?|number)?\s*(?:is|=|:|equals|like)?\s+"
            r"(?P<v>[A-Za-z0-9][\w.\-/]+)"
            r"(?=\s+(?:in|with|where|and|on|from|to|posted|pending|approved|"
            r"rejected|review)|\s*$|[?.,])",
            re.I,
        ),
    ),
    (
        "invoice_number_label",
        re.compile(
            r"\binvoice\s*(?:no\.?|number|#)\s*(?:is|=|:|equals)\s+"
            r"(?P<v>[A-Za-z0-9][\w./\-]+)"
            r"(?=\s+(?:in|with|where|and)|\s*$|[?.,])",
            re.I,
        ),
    ),
    (
        "po_number",
        re.compile(
            r"\b(?:p\.?o\.?|purchase\s+order)\s*(?:no\.?|number|#)?\s*"
            r"(?:is|=|:|equals)\s+"
            r"(?P<v>[A-Za-z0-9][\w./\-]+)"
            r"(?=\s+(?:in|with|where|and)|\s*$|[?.,])",
            re.I,
        ),
    ),
]

# GSTIN — strict 15-char.
_GSTIN_RE = re.compile(r"\b(\d{2}[A-Z]{5}\d{4}[A-Z]\d[Z][A-Z\d])\b")

# Date keywords.
_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6,
    "jul": 7, "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9,
    "september": 9, "oct": 10, "october": 10, "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}
_MONTH_YEAR_RE = re.compile(
    r"\b(?:in\s+)?("
    + "|".join(_MONTHS.keys())
    + r")(?:\s+|\s*,\s*|-)(\d{2,4})\b",
    re.I,
)
_LAST_N_RE = re.compile(
    r"\blast\s+(\d+)\s*(day|days|week|weeks|month|months|year|years)\b", re.I,
)
_RELATIVE_RE = re.compile(
    r"\b(today|yesterday|this\s+week|this\s+month|this\s+year|"
    r"last\s+week|last\s+month|last\s+year)\b",
    re.I,
)
_EXPLICIT_DATE = re.compile(
    r"\b(\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}"
    r"|\d{4}[/.\-]\d{1,2}[/.\-]\d{1,2})\b"
)
_BETWEEN_DATE = re.compile(
    r"between\s+(.+?)\s+(?:and|to)\s+(.+?)(?=\s+(?:from|by|with|where|and|"
    r"above|below|posted|pending|review|approved|rejected)|\s*$|[?.,])",
    re.I,
)


# ----------------------------- Data class ------------------------------


@dataclass
class ParsedQuery:
    """Structured representation of a user's prompt."""
    intent: str = "search_invoices"
    """One of search_invoices / search_assets / search_line_items /
    summarize / help / unknown."""

    # Filters
    vendor: Optional[str] = None
    gstin: Optional[str] = None
    status: Optional[str] = None
    amount_min: Optional[Decimal] = None
    amount_max: Optional[Decimal] = None
    date_from: Optional[date] = None
    date_to: Optional[date] = None

    # Attribute-value extractions from "asset name is X" / "brand is X" /
    # "model is X" / "serial is X" / "invoice no is X" / "PO no is X".
    asset_name: Optional[str] = None
    brand: Optional[str] = None
    model: Optional[str] = None
    serial: Optional[str] = None
    invoice_number_filter: Optional[str] = None
    po_number: Optional[str] = None

    # Free-text search across all extracted fields. After the parser
    # runs, ``free_text_tokens`` carries the same string split on
    # whitespace so the executor can AND-search each token.
    free_text: str = ""
    free_text_tokens: List[str] = field(default_factory=list)

    # Aggregation
    aggregate: Optional[str] = None  # 'count' | 'sum_total' | 'top_vendors'
    limit: int = 50

    # Diagnostics — let the UI show what we understood.
    raw_prompt: str = ""
    confidence: float = 1.0
    warnings: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        d = {
            "intent": self.intent,
            "vendor": self.vendor,
            "gstin": self.gstin,
            "status": self.status,
            "amount_min": str(self.amount_min) if self.amount_min is not None else None,
            "amount_max": str(self.amount_max) if self.amount_max is not None else None,
            "date_from": self.date_from.isoformat() if self.date_from else None,
            "date_to": self.date_to.isoformat() if self.date_to else None,
            "asset_name": self.asset_name,
            "brand": self.brand,
            "model": self.model,
            "serial": self.serial,
            "invoice_number_filter": self.invoice_number_filter,
            "po_number": self.po_number,
            "free_text": self.free_text or None,
            "aggregate": self.aggregate,
            "limit": self.limit,
        }
        return {k: v for k, v in d.items() if v not in (None, "")}


# ----------------------------- Helpers ---------------------------------


def _to_decimal(num: str, unit: str) -> Decimal:
    raw = (num or "").replace(",", "").strip()
    if not raw:
        return Decimal("0")
    base = Decimal(raw)
    mult = _MONEY_UNITS.get((unit or "").lower(), Decimal("1"))
    return (base * mult).quantize(Decimal("0.01"))


def _parse_one_date(token: str) -> Optional[date]:
    """Parse a single date token like '12/03/2026' or 'March 2026'.
    For month-year, returns the *first* of the month."""
    token = token.strip()
    if not token:
        return None
    # ISO / dd-mm-yyyy / yyyy-mm-dd
    m = _EXPLICIT_DATE.search(token)
    if m:
        s = m.group(1)
        for sep in ("/", ".", "-"):
            if sep in s:
                parts = s.split(sep)
                break
        else:
            return None
        try:
            if len(parts[0]) == 4:
                y, mo, d = map(int, parts)
            else:
                d, mo, y = map(int, parts)
                if y < 100:
                    y += 2000 if y < 70 else 1900
            return date(y, mo, d)
        except (ValueError, TypeError):
            return None
    # "March 2026"
    m = _MONTH_YEAR_RE.search(token)
    if m:
        mo = _MONTHS[m.group(1).lower()]
        y = int(m.group(2))
        if y < 100:
            y += 2000 if y < 70 else 1900
        return date(y, mo, 1)
    return None


def _month_bounds(d: date) -> tuple[date, date]:
    if d.month == 12:
        nxt = date(d.year + 1, 1, 1)
    else:
        nxt = date(d.year, d.month + 1, 1)
    return d, nxt - timedelta(days=1)


# ----------------------------- Main parser -----------------------------


def parse(prompt: str) -> ParsedQuery:
    """Top-level entry point. Always returns a ParsedQuery — never raises."""
    raw = (prompt or "").strip()
    pq = ParsedQuery(raw_prompt=raw)
    if not raw:
        pq.intent = "help"
        return pq

    text = raw

    # --- Intent ---
    if _HELP_RE.search(text):
        pq.intent = "help"
        return pq

    if _COUNT_RE.search(text):
        pq.intent = "summarize"
        pq.aggregate = "count"
    elif _AGG_RE.search(text):
        pq.intent = "summarize"
        m = re.search(r"top\s+(\d+)", text, re.I)
        pq.aggregate = "top_vendors"
        if m:
            pq.limit = max(1, min(50, int(m.group(1))))

    # --- Target table (overrides default search_invoices) ---
    lower = text.lower()
    for intent, kws in _TARGET_KEYWORDS.items():
        if any(re.search(rf"\b{re.escape(kw)}\b", lower) for kw in kws):
            if pq.intent != "summarize":
                pq.intent = intent
            break

    # --- Attribute-value patterns ("asset name is Oppo", "brand is OPPO",
    # "model number is CPH2813", "serial is XYZ", "invoice no is INV-1",
    # "PO no is PO-99"). These run BEFORE GSTIN / vendor / amounts so a
    # phrase like "asset name is Oppo" produces ``asset_name='Oppo'``
    # instead of polluting the free-text bucket.
    for key, pat in _ATTR_VALUE_PATTERNS:
        m = pat.search(text)
        if not m:
            continue
        v = (m.group("v") or "").strip().rstrip(".,?!:;")
        if not v:
            continue
        if key == "asset_name":
            pq.asset_name = v
            pq.intent = "search_assets"
        elif key == "brand":
            pq.brand = v
            pq.intent = "search_assets"
        elif key == "model":
            pq.model = v
            pq.intent = "search_assets"
        elif key == "serial":
            pq.serial = v
            pq.intent = "search_assets"
        elif key == "invoice_number_label":
            pq.invoice_number_filter = v
        elif key == "po_number":
            pq.po_number = v
        text = text.replace(m.group(0), " ")

    # --- GSTIN ---
    m = _GSTIN_RE.search(text)
    if m:
        pq.gstin = m.group(1)
        text = text.replace(m.group(0), " ")
    # Even if the strict 15-char regex didn't match (user typo / lowercase),
    # let "GST no/number/GSTIN is X" yank the next token as a candidate.
    if pq.gstin is None:
        gm = re.search(
            r"\b(?:gstin|gst\s*(?:no\.?|number|#))\s*(?:is|=|:)?\s*"
            r"(?P<v>[A-Z0-9]{8,20})\b",
            text,
            re.I,
        )
        if gm:
            pq.gstin = gm.group("v").upper()
            text = text.replace(gm.group(0), " ")

    # --- Status ---
    # Check phrases longest-first so "pending review" beats "pending"/"review".
    for phrase in sorted(_STATUS_KEYWORDS, key=len, reverse=True):
        if re.search(rf"\b{re.escape(phrase)}\b", text, re.I):
            pq.status = _STATUS_KEYWORDS[phrase]
            text = re.sub(rf"\b{re.escape(phrase)}\b", " ", text, flags=re.I)
            break

    # --- Amounts ---
    m = _AMOUNT_BETWEEN.search(text)
    if m:
        pq.amount_min = _to_decimal(m.group("n1"), m.group("u1") or "")
        pq.amount_max = _to_decimal(m.group("n2"), m.group("u2") or "")
        text = text.replace(m.group(0), " ")
    else:
        m = _AMOUNT_ABOVE.search(text)
        if m:
            pq.amount_min = _to_decimal(m.group("num"), m.group("unit") or "")
            text = text.replace(m.group(0), " ")
        m = _AMOUNT_BELOW.search(text)
        if m:
            pq.amount_max = _to_decimal(m.group("num"), m.group("unit") or "")
            text = text.replace(m.group(0), " ")

    # --- Dates ---
    today = date.today()
    m = _BETWEEN_DATE.search(text)
    if m:
        d1 = _parse_one_date(m.group(1))
        d2 = _parse_one_date(m.group(2))
        if d1 and d2:
            pq.date_from, pq.date_to = sorted([d1, d2])
            text = text.replace(m.group(0), " ")
    if pq.date_from is None:
        m = _MONTH_YEAR_RE.search(text)
        if m:
            mo = _MONTHS[m.group(1).lower()]
            y = int(m.group(2))
            if y < 100:
                y += 2000 if y < 70 else 1900
            d_first = date(y, mo, 1)
            pq.date_from, pq.date_to = _month_bounds(d_first)
            text = text.replace(m.group(0), " ")
    if pq.date_from is None:
        m = _LAST_N_RE.search(text)
        if m:
            n = int(m.group(1))
            unit = m.group(2).lower()
            if unit.startswith("day"):
                pq.date_from = today - timedelta(days=n)
            elif unit.startswith("week"):
                pq.date_from = today - timedelta(weeks=n)
            elif unit.startswith("month"):
                pq.date_from = today - timedelta(days=30 * n)
            elif unit.startswith("year"):
                pq.date_from = date(today.year - n, today.month, today.day)
            pq.date_to = today
            text = text.replace(m.group(0), " ")
    if pq.date_from is None:
        m = _RELATIVE_RE.search(text)
        if m:
            phrase = m.group(1).lower()
            if "today" in phrase:
                pq.date_from = pq.date_to = today
            elif "yesterday" in phrase:
                pq.date_from = pq.date_to = today - timedelta(days=1)
            elif "this week" in phrase:
                pq.date_from = today - timedelta(days=today.weekday())
                pq.date_to = today
            elif "last week" in phrase:
                end = today - timedelta(days=today.weekday() + 1)
                pq.date_from = end - timedelta(days=6)
                pq.date_to = end
            elif "this month" in phrase:
                pq.date_from = today.replace(day=1)
                pq.date_to = today
            elif "last month" in phrase:
                first_this = today.replace(day=1)
                last_prev = first_this - timedelta(days=1)
                pq.date_from = last_prev.replace(day=1)
                pq.date_to = last_prev
            elif "this year" in phrase:
                pq.date_from = date(today.year, 1, 1)
                pq.date_to = today
            elif "last year" in phrase:
                pq.date_from = date(today.year - 1, 1, 1)
                pq.date_to = date(today.year - 1, 12, 31)
            text = text.replace(m.group(0), " ")

    # --- Vendor ---
    m = _VENDOR_RE.search(text)
    if m:
        v = m.group("vendor").strip()
        # "of vendor" / "from vendor" leave the literal word "vendor" in.
        v = re.sub(r"^\s*vendor\s*", "", v, flags=re.I).strip()
        if v and len(v) >= 2 and v.lower() not in {"the", "all", "any"}:
            pq.vendor = v
            text = text.replace(m.group(0), " ")

    # --- Strip filler & residual = free-text ---
    # Aggressive filler list — covers the polite / verbose / question
    # phrasings users actually type (give me / tell me / I want / whose /
    # whom / having / etc.) so that what survives in `free_text` is
    # actually the *content* the user cares about (e.g. "Oppo", "Pacetel").
    filler = re.compile(
        # actions
        r"\b(show|list|find|get|give|tell|fetch|display|see|view|need|"
        r"want|wanted|wish|would|could|please|kindly|let|make|"
        # subjects
        r"me|us|i|we|my|our|your|their|"
        # auxiliary verbs / connectors
        r"is|are|was|were|be|been|am|do|does|did|has|have|had|"
        # determiners / wh
        r"can|you|all|the|a|an|of|with|having|where|which|that|this|"
        r"these|those|any|some|whose|whom|who|what|when|how|"
        # discourse fillers
        r"there|here|in|on|at|for|to|by|from|"
        # known nouns / labels we don't want in free_text
        r"invoices?|invoice|asset|assets|item|items|line|line[- ]items?|"
        r"product|products|details?|detail|info|information|data|record|"
        r"records|page|pages|"
        # GST-related phrasings
        r"gstin|gst\s*(?:no\.?|number|#)?|tax|tax\s*number|"
        # aggregation triggers (already used to set intent earlier)
        r"how|many|count|total|number|num|nos|summary|stats?|stat|"
        r"top|highest|biggest|lowest|smallest|sum|average|mean|"
        # business nouns we don't want polluting free_text
        r"vendors?|seller|sellers|buyer|buyers|customer|customers|"
        r"name|named|called|"
        # minor noise
        r"please|just|only|some|each|every|all|"
        r"no\.?)\b",
        re.I,
    )
    residual = filler.sub(" ", text)
    residual = re.sub(r"[?.,!:;]", " ", residual)
    residual = re.sub(r"\s+", " ", residual).strip()
    pq.free_text = residual
    # Tokenize for AND-search downstream — this lets a free_text of
    # "OPPO Reno" match assets whose description contains both words
    # in any order, instead of needing the literal "OPPO Reno" substring.
    pq.free_text_tokens = [t for t in residual.split() if len(t) >= 2]

    # --- Confidence: drop if we found nothing structured AND no free text ---
    has_filter = any(
        v not in (None, "")
        for v in (
            pq.vendor, pq.gstin, pq.status,
            pq.amount_min, pq.amount_max,
            pq.date_from, pq.date_to,
            pq.asset_name, pq.brand, pq.model, pq.serial,
            pq.invoice_number_filter, pq.po_number,
        )
    )
    if not has_filter and not pq.free_text:
        pq.intent = "help"
        pq.confidence = 0.0
    elif not has_filter:
        pq.confidence = 0.5  # only free-text — best-effort
        pq.intent = pq.intent if pq.intent != "search_invoices" else "unknown"

    return pq
