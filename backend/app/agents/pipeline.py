"""Orchestrates the 5-agent pipeline end-to-end.

This module is transport-agnostic — it's invoked from the Celery task but
could equally be called from a script or test. Each step is wrapped in
BaseAgent.execute() so failures degrade gracefully: a failed OCR pass is
logged and the pipeline continues with whatever data is available.
"""
from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from app.agents.challenger_ocr import ChallengerOCRAgent, ChallengerOCRInput
from app.agents.champ_ocr import ChampOCRAgent, ChampOCRInput
from app.agents.integration import (
    SalesforceValidationAgent,
    SalesforceValidationInput,
)
from app.agents.line_item_parser import extract_line_items
from app.agents.preprocessing import PreprocessingAgent, PreprocessingInput
from app.agents.scalar_field_parser import extract_scalar_fields
from app.agents.validation import ValidationAgent, ValidationInput, ValidationOutput
from app.core.config import settings
from app.core.logging import get_logger
from app.db.models.invoice import (
    Invoice,
    InvoiceItem,
    InvoiceStatus,
    LogLevel,
)
from app.services.invoice_service import InvoiceService
from app.services.storage_service import get_storage

log = get_logger(__name__)


@dataclass
class PipelineResult:
    invoice_id: UUID
    decision: InvoiceStatus
    confidence_score: float


def run_pipeline(invoice_id: UUID, db) -> PipelineResult:
    """Execute the complete pipeline for a single invoice."""
    svc = InvoiceService(db)
    invoice = svc.get(invoice_id)

    # --- Mark processing ---
    if invoice.status in {InvoiceStatus.UPLOADED, InvoiceStatus.FAILED,
                          InvoiceStatus.REVIEW_REQUIRED}:
        invoice = svc.transition_status(invoice.id, InvoiceStatus.PROCESSING)

    # --- Load file ---
    try:
        file_bytes = get_storage().read(_storage_key(invoice.storage_path))
    except Exception as exc:
        svc.add_log(
            invoice.id,
            agent="pipeline",
            level=LogLevel.ERROR,
            message=f"Failed to load file: {exc}",
        )
        invoice.error_message = f"Storage read failed: {exc}"
        invoice.status = InvoiceStatus.FAILED
        db.commit()
        raise

    # --- 1. Preprocessing ---
    pre = PreprocessingAgent().execute(
        PreprocessingInput(file_bytes=file_bytes, mime_type=invoice.mime_type)
    )
    svc.add_log(
        invoice.id,
        agent=pre.agent,
        level=LogLevel.INFO if pre.success else LogLevel.WARNING,
        message=("Preprocessed " + (str(pre.output.page_count) + " pages" if pre.output else "failed"))
                if pre.success else f"Preprocessing failed: {pre.error}",
        duration_ms=pre.duration_ms,
    )

    encoded_pages = pre.output.encoded_pngs if pre.success and pre.output else []

    # --- 2 & 3. Dual OCR (run sequentially in worker; parallelism is at task level) ---
    champ_res = ChampOCRAgent().execute(
        ChampOCRInput(file_bytes=file_bytes, mime_type=invoice.mime_type,
                      file_hash=invoice.file_hash)
    )
    svc.add_log(
        invoice.id,
        agent=champ_res.agent,
        level=LogLevel.INFO if champ_res.success else LogLevel.ERROR,
        message="Champ OCR ok" if champ_res.success else f"Champ OCR failed: {champ_res.error}",
        duration_ms=champ_res.duration_ms,
    )

    # The Challenger (PaddleOCR) is the slowest step in the pipeline (~60-90s
    # on CPU). When disabled, we skip it entirely and feed Champ's output as
    # the Challenger side of validation — this trivially auto-agrees, so the
    # decision falls through to Champ confidence alone.
    chall_res = None
    if settings.enable_challenger_ocr:
        chall_res = ChallengerOCRAgent().execute(
            ChallengerOCRInput(
                encoded_pngs=encoded_pages or [file_bytes],
                file_hash=invoice.file_hash,
            )
        )
        svc.add_log(
            invoice.id,
            agent=chall_res.agent,
            level=LogLevel.INFO if chall_res.success else LogLevel.ERROR,
            message="Challenger OCR ok" if chall_res.success else f"Challenger OCR failed: {chall_res.error}",
            duration_ms=chall_res.duration_ms,
        )
    else:
        svc.add_log(
            invoice.id,
            agent="challenger_ocr",
            level=LogLevel.INFO,
            message="Challenger OCR skipped (single-engine mode)",
            duration_ms=0,
        )

    # --- 4. Validation ---
    challenger_output = (
        chall_res.output
        if (chall_res is not None and chall_res.success)
        else (champ_res.output if champ_res.success else None)
    )
    val_res = ValidationAgent().execute(
        ValidationInput(
            champ=champ_res.output if champ_res.success else None,
            challenger=challenger_output,
        )
    )
    if not val_res.success or val_res.output is None:
        invoice.error_message = f"Validation failed: {val_res.error}"
        invoice.status = InvoiceStatus.FAILED
        db.commit()
        svc.add_log(
            invoice.id,
            agent=val_res.agent,
            level=LogLevel.ERROR,
            message=invoice.error_message,
            duration_ms=val_res.duration_ms,
        )
        raise RuntimeError(invoice.error_message)

    validated: ValidationOutput = val_res.output

    # --- Persist merged data + OCR artifacts ---
    merged = validated.merged
    invoice.vendor_name = merged.vendor_name
    invoice.invoice_number = merged.invoice_number
    invoice.invoice_date = merged.invoice_date
    invoice.due_date = merged.due_date
    invoice.currency = merged.currency
    invoice.subtotal = merged.subtotal
    invoice.tax_amount = merged.tax_amount
    invoice.total_amount = merged.total_amount
    invoice.purchase_order = merged.purchase_order

    # --- Surface the LayoutLMv3 "scalar" fields onto dedicated columns so
    # the View Invoices list can show them without parsing JSON per row.
    # These come from champ_ocr_raw.raw.fields, populated by the local
    # LayoutLMv3 path. `_extract_scalar` is best-effort — if the OCR
    # didn't find a field, the column stays NULL.
    _hydrate_extra_fields(invoice, champ_res.output if champ_res.success else None)

    # --- Heuristic scalar parser as a second layer: fills any field the
    # model didn't extract by reading the PDF text directly. Also fixes
    # gross model errors on total_amount (e.g. model wrote 2.00 on a
    # ₹20-lakh invoice).
    _hydrate_from_scalar_parser(invoice, file_bytes)

    invoice.confidence_score = round(validated.confidence_score, 4)
    invoice.champ_ocr_raw = (
        champ_res.output.model_dump(mode="json") if champ_res.output else None
    )
    invoice.challenger_ocr_raw = (
        chall_res.output.model_dump(mode="json")
        if (chall_res is not None and chall_res.output)
        else None
    )
    invoice.validation_report = validated.report

    # --- Items: take whatever Champ produced, OR fall back to a heuristic
    # PyMuPDF table parser. The fine-tuned model is scalar-only and almost
    # never emits items; the parser fills that gap for digital PDFs.
    items_to_persist = list(merged.items)
    if not items_to_persist:
        parsed = extract_line_items(file_bytes, invoice.mime_type)
        if parsed:
            items_to_persist = parsed
            svc.add_log(
                invoice.id,
                agent="line_item_parser",
                level=LogLevel.INFO,
                message=f"Parsed {len(parsed)} line items via PyMuPDF tables",
            )
        else:
            svc.add_log(
                invoice.id,
                agent="line_item_parser",
                level=LogLevel.INFO,
                message="No line items detected (no tables found or scanned PDF)",
            )

    # Replace items
    db.query(InvoiceItem).filter(InvoiceItem.invoice_id == invoice.id).delete()
    for item in items_to_persist:
        db.add(InvoiceItem(invoice_id=invoice.id, **item.model_dump()))

    invoice.status = validated.decision
    db.commit()

    svc.add_log(
        invoice.id,
        agent=val_res.agent,
        level=LogLevel.INFO,
        message=f"Validation decision: {validated.decision.value}",
        duration_ms=val_res.duration_ms,
        extra={"report": validated.report},
    )

    # --- 5a. Salesforce vendor validation (informational, non-blocking) ---
    sf_res = SalesforceValidationAgent().execute(
        SalesforceValidationInput(invoice=merged)
    )
    if sf_res.success and sf_res.output:
        invoice.salesforce_vendor_id = sf_res.output.vendor_id
        db.commit()
    svc.add_log(
        invoice.id,
        agent=sf_res.agent,
        level=LogLevel.INFO if sf_res.success else LogLevel.WARNING,
        message=(
            f"Salesforce: vendor_valid={sf_res.output.vendor_valid}"
            if sf_res.success and sf_res.output
            else f"Salesforce check failed: {sf_res.error}"
        ),
        duration_ms=sf_res.duration_ms,
    )

    return PipelineResult(
        invoice_id=invoice.id,
        decision=invoice.status,
        confidence_score=float(invoice.confidence_score or 0.0),
    )


def _hydrate_extra_fields(invoice, champ_output) -> None:
    """Populate vendor_address/phone/email/total_quantity/gst/igst/cgst/terms.

    The local LayoutLMv3 path stores these under
    ``InvoiceExtracted.raw["fields"]``. We don't overwrite a pre-existing
    value (so reviewer edits survive a reprocess), and we silently ignore
    any value that doesn't parse for numeric columns.
    """
    if champ_output is None:
        return
    raw = champ_output.raw if hasattr(champ_output, "raw") else champ_output.get("raw")
    if not isinstance(raw, dict):
        return
    fields = raw.get("fields") if isinstance(raw.get("fields"), dict) else None
    if not fields:
        return

    def _str(key: str):
        v = fields.get(key)
        return None if v in (None, "") else str(v).strip()

    def _num(key: str):
        v = fields.get(key)
        if v in (None, ""):
            return None
        # Strip currency symbols, commas, spaces, "Rs", "INR", etc.
        import re
        cleaned = re.sub(r"[^0-9.\-]", "", str(v))
        if not cleaned or cleaned in (".", "-"):
            return None
        try:
            from decimal import Decimal as _D
            return _D(cleaned)
        except Exception:
            return None

    if not invoice.vendor_address:
        invoice.vendor_address = _str("vendor_address")
    if not invoice.vendor_phone:
        invoice.vendor_phone = _str("vendor_phone")
    if not invoice.vendor_email:
        invoice.vendor_email = _str("vendor_email")
    if not invoice.terms_and_conditions:
        invoice.terms_and_conditions = _str("terms_and_conditions")
    if invoice.total_quantity is None:
        invoice.total_quantity = _num("total_quantity")
    if invoice.gst is None:
        invoice.gst = _num("gst")
    if invoice.igst is None:
        invoice.igst = _num("igst")
    if invoice.cgst is None:
        invoice.cgst = _num("cgst")
    if not getattr(invoice, "gst_number", None):
        invoice.gst_number = _str("vendor_tax_id")


def _hydrate_from_scalar_parser(invoice, file_bytes: bytes) -> None:
    """Fill any still-empty scalar fields using the heuristic PDF parser.

    Strategy:
      - For text fields and ``total_quantity`` / tax fields: only fill if
        the column is currently NULL (preserves the model output and any
        prior reviewer edits).
      - For ``total_amount``: also OVERRIDE the model's value if it's
        suspiciously small (< 1/50 of the parser's value). Catches cases
        where the model misclassified a digit as the total — e.g. 2.00
        on a ₹20 lakh invoice.
    """
    from decimal import Decimal as _D
    if not file_bytes:
        return
    parsed = extract_scalar_fields(file_bytes, invoice.mime_type)
    if not parsed:
        return

    # Fill-if-null mapping: parser-key -> Invoice attribute.
    fill_map = {
        "vendor_name":          "vendor_name",
        "vendor_address":       "vendor_address",
        "vendor_phone":          "vendor_phone",
        "vendor_email":          "vendor_email",
        "invoice_number":       "invoice_number",
        "invoice_date":         "invoice_date",
        "purchase_order":       "purchase_order",
        "terms_and_conditions": "terms_and_conditions",
        "total_quantity":       "total_quantity",
        "subtotal":             "subtotal",
        "gst":                  "gst",
        "igst":                 "igst",
        "cgst":                 "cgst",
        "gst_number":           "gst_number",
        "delivery_location":    "delivery_location",
        "delivery_details":     "delivery_details",
    }

    # An existing value is "obvious garbage" (and so should be overridden)
    # when it's a short fragment or a date masquerading as an invoice number.
    import re as _re
    _GARBAGE_TEXT = _re.compile(
        r"^(c/?o|for|by|to|dear|attn|m/s|address|invoice|date)\s*$"
        r"|^[\s.:,/\-]+$",
        _re.I,
    )

    def _is_garbage(field: str, value) -> bool:
        if value in (None, "", _D("0"), _D("0.00")):
            return True
        if isinstance(value, str):
            s = value.strip()
            if len(s) < 3:
                return True
            if _GARBAGE_TEXT.match(s):
                return True
            # An "invoice number" that parses as a pure date is garbage —
            # the model picked up the Invoice Date next to the Invoice No
            # label.
            if field == "invoice_number" and _re.fullmatch(
                r"\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}|\d{4}[/.\-]\d{1,2}[/.\-]\d{1,2}",
                s,
            ):
                return True
        return False

    for src_key, attr in fill_map.items():
        v = parsed.get(src_key)
        if v in (None, ""):
            continue
        cur = getattr(invoice, attr, None)
        if _is_garbage(attr, cur):
            setattr(invoice, attr, v)

    # Total amount: override model's value when the parser's is much larger.
    parser_total = parsed.get("total_amount")
    if parser_total is not None:
        cur = invoice.total_amount
        if cur is None or _D(cur) == 0 or _D(parser_total) > _D(cur) * 50:
            invoice.total_amount = parser_total

    # Currency: trust the parser's INR detection. Many uploads come in as
    # generic "USD" (the ChampOCR fallback default) which then double-
    # converts in the UI. If the parser saw rupee markers, force INR.
    parser_currency = parsed.get("currency")
    if parser_currency and (invoice.currency or "").upper() != parser_currency:
        # Only override when the document genuinely is INR — never go the
        # other way (we'd rather keep an explicit reviewer choice).
        if parser_currency == "INR":
            invoice.currency = "INR"


def _storage_key(storage_path: str) -> str:
    """Extract the relative key for the storage backend."""
    if storage_path.startswith("azure://"):
        # azure://container/key
        return storage_path.split("/", 3)[-1]
    # Local paths are stored as absolute — return a path relative to storage root.
    from app.core.config import settings
    from pathlib import Path

    root = Path(settings.local_storage_path).resolve()
    try:
        return str(Path(storage_path).resolve().relative_to(root))
    except ValueError:
        return storage_path
