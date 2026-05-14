"""Chatbot orchestrator.

Takes a parsed query, runs it against the DB, formats a `ChatResponse`,
and caches the rows so a follow-up `GET /chat/download/<id>.{pdf,xlsx}`
can re-render them without re-running the query.

The cache is a tiny in-process dict with TTL (30 minutes). For a single-
worker deployment that's fine; if you scale out, swap this for Redis —
the only public surface is ``put`` / ``get``.
"""
from __future__ import annotations

import time
import uuid
from decimal import Decimal
from io import BytesIO
from threading import Lock
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.db.models.invoice import (
    Invoice,
    InvoiceAsset,
    InvoiceItem,
    InvoiceStatus,
)
from app.schemas.chat import ChatColumn, ChatResponse
from app.services.query_parser import ParsedQuery, parse


# ============================ Result Cache =============================
#
# Trivial TTL dict; thread-safe via a single Lock. Entries auto-expire
# on read so we don't need a background sweeper.

_CACHE_TTL_SECONDS = 30 * 60


class _ResultCache:
    def __init__(self, ttl: int = _CACHE_TTL_SECONDS) -> None:
        self._ttl = ttl
        self._data: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._lock = Lock()

    def put(self, value: Dict[str, Any]) -> str:
        rid = uuid.uuid4().hex
        with self._lock:
            self._data[rid] = (time.time() + self._ttl, value)
        return rid

    def get(self, rid: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            entry = self._data.get(rid)
            if not entry:
                return None
            expiry, value = entry
            if expiry < time.time():
                self._data.pop(rid, None)
                return None
            return value


cache = _ResultCache()


# ============================ Column registry =========================
#
# Each search target has a fixed column schema. Centralised here so the
# chat panel and the Excel/PDF builders agree on order + types.

INVOICE_COLUMNS: List[ChatColumn] = [
    ChatColumn(key="invoice_number", label="Invoice No.", type="text"),
    ChatColumn(key="vendor_name", label="Vendor", type="text"),
    ChatColumn(key="gst_number", label="GST Number", type="text"),
    ChatColumn(key="invoice_date", label="Invoice Date", type="date"),
    ChatColumn(key="total_amount", label="Total", type="money", align="right"),
    ChatColumn(key="igst", label="IGST", type="money", align="right"),
    ChatColumn(key="cgst", label="CGST", type="money", align="right"),
    ChatColumn(key="gst", label="SGST", type="money", align="right"),
    ChatColumn(key="status", label="Status", type="status"),
    ChatColumn(key="delivery_location", label="Delivery", type="text"),
]

ASSET_COLUMNS: List[ChatColumn] = [
    ChatColumn(key="asset_index", label="#", type="number", align="right"),
    ChatColumn(key="asset_name", label="Asset Name", type="text"),
    ChatColumn(key="brand", label="Brand", type="text"),
    ChatColumn(key="model_number", label="Model", type="text"),
    ChatColumn(key="serial_number", label="Serial", type="text"),
    ChatColumn(key="description", label="Description", type="text"),
    ChatColumn(key="base_amount", label="Base", type="money", align="right"),
    ChatColumn(key="gst_amount", label="GST", type="money", align="right"),
    ChatColumn(key="total_amount", label="Total", type="money", align="right"),
    ChatColumn(key="invoice_number", label="From Invoice", type="text"),
    ChatColumn(key="vendor_name", label="Vendor", type="text"),
]

LINE_ITEM_COLUMNS: List[ChatColumn] = [
    ChatColumn(key="line_number", label="#", type="number", align="right"),
    ChatColumn(key="description", label="Description", type="text"),
    ChatColumn(key="quantity", label="Qty", type="number", align="right"),
    ChatColumn(key="unit_price", label="Unit Price", type="money", align="right"),
    ChatColumn(key="amount", label="Amount", type="money", align="right"),
    ChatColumn(key="tax_rate", label="Tax %", type="number", align="right"),
    ChatColumn(key="invoice_number", label="From Invoice", type="text"),
    ChatColumn(key="vendor_name", label="Vendor", type="text"),
]


# =========================== Result execution =========================


def _serialize(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, Decimal):
        return str(v)
    if hasattr(v, "isoformat"):
        return v.isoformat()
    if isinstance(v, InvoiceStatus):
        return v.value
    return v


def _row_invoice(inv: Invoice) -> List[Any]:
    return [_serialize(getattr(inv, c.key, None)) for c in INVOICE_COLUMNS]


def _row_asset(asset: InvoiceAsset, inv: Invoice) -> List[Any]:
    return [
        _serialize(asset.asset_index),
        _serialize(asset.asset_name),
        _serialize(asset.brand),
        _serialize(asset.model_number),
        _serialize(asset.serial_number),
        _serialize(asset.description),
        _serialize(asset.base_amount),
        _serialize(asset.gst_amount),
        _serialize(asset.total_amount),
        _serialize(inv.invoice_number),
        _serialize(inv.vendor_name),
    ]


def _row_line_item(it: InvoiceItem, inv: Invoice) -> List[Any]:
    return [
        _serialize(it.line_number),
        _serialize(it.description),
        _serialize(it.quantity),
        _serialize(it.unit_price),
        _serialize(it.amount),
        _serialize(it.tax_rate),
        _serialize(inv.invoice_number),
        _serialize(inv.vendor_name),
    ]


def _apply_invoice_filters(query, pq: ParsedQuery):
    """Append common filters that target the Invoice row directly."""
    conds = []
    if pq.vendor:
        conds.append(Invoice.vendor_name.ilike(f"%{pq.vendor}%"))
    if pq.gstin:
        # ILIKE not exact-equality — tolerates accidental whitespace /
        # casing differences in either the prompt or the stored value.
        conds.append(Invoice.gst_number.ilike(f"%{pq.gstin}%"))
    if pq.status:
        try:
            st = InvoiceStatus(pq.status)
            conds.append(Invoice.status == st)
        except ValueError:
            pass
    if pq.amount_min is not None:
        conds.append(Invoice.total_amount >= pq.amount_min)
    if pq.amount_max is not None:
        conds.append(Invoice.total_amount <= pq.amount_max)
    if pq.date_from:
        conds.append(Invoice.invoice_date >= pq.date_from)
    if pq.date_to:
        conds.append(Invoice.invoice_date <= pq.date_to)
    if pq.invoice_number_filter:
        conds.append(Invoice.invoice_number.ilike(f"%{pq.invoice_number_filter}%"))
    if pq.po_number:
        conds.append(Invoice.purchase_order.ilike(f"%{pq.po_number}%"))

    # Asset-attribute filters (asset name / brand / model / serial)
    # require the invoice to OWN at least one matching asset.
    asset_attr_conds = []
    if pq.asset_name:
        asset_attr_conds.append(InvoiceAsset.asset_name.ilike(f"%{pq.asset_name}%"))
        # Also let the user's "asset name X" reach line-item descriptions —
        # the model often packs brand/series/colour into the description
        # rather than a clean asset_name row.
        asset_attr_conds.append(InvoiceAsset.description.ilike(f"%{pq.asset_name}%"))
    if pq.brand:
        asset_attr_conds.append(InvoiceAsset.brand.ilike(f"%{pq.brand}%"))
        asset_attr_conds.append(InvoiceAsset.description.ilike(f"%{pq.brand}%"))
    if pq.model:
        asset_attr_conds.append(InvoiceAsset.model_number.ilike(f"%{pq.model}%"))
        asset_attr_conds.append(InvoiceAsset.description.ilike(f"%{pq.model}%"))
    if pq.serial:
        asset_attr_conds.append(InvoiceAsset.serial_number.ilike(f"%{pq.serial}%"))
    if asset_attr_conds:
        sub = select(InvoiceAsset.invoice_id).where(or_(*asset_attr_conds))
        conds.append(Invoice.id.in_(sub))

    # Free-text: AND each token across all the searchable fields, so
    # "OPPO Reno" matches a row whose description contains both tokens
    # in any order. Single-token free_text falls back to a single OR.
    tokens = pq.free_text_tokens or (
        [pq.free_text] if pq.free_text else []
    )
    for tok in tokens:
        s = f"%{tok}%"
        item_match = select(InvoiceItem.invoice_id).where(
            InvoiceItem.description.ilike(s)
        )
        asset_match = select(InvoiceAsset.invoice_id).where(
            or_(
                InvoiceAsset.asset_name.ilike(s),
                InvoiceAsset.brand.ilike(s),
                InvoiceAsset.model_number.ilike(s),
                InvoiceAsset.serial_number.ilike(s),
                InvoiceAsset.description.ilike(s),
            )
        )
        conds.append(
            or_(
                Invoice.vendor_name.ilike(s),
                Invoice.vendor_address.ilike(s),
                Invoice.vendor_phone.ilike(s),
                Invoice.vendor_email.ilike(s),
                Invoice.invoice_number.ilike(s),
                Invoice.gst_number.ilike(s),
                Invoice.delivery_location.ilike(s),
                Invoice.delivery_details.ilike(s),
                Invoice.terms_and_conditions.ilike(s),
                Invoice.original_filename.ilike(s),
                Invoice.id.in_(item_match),
                Invoice.id.in_(asset_match),
            )
        )

    if conds:
        query = query.where(and_(*conds))
    return query


# ----- Per-intent runners ----------------------------------------------


def _run_search_invoices(db: Session, pq: ParsedQuery):
    q = (
        _apply_invoice_filters(select(Invoice), pq)
        .order_by(Invoice.created_at.desc())
        .limit(pq.limit)
    )
    rows: List[Invoice] = list(db.scalars(q))
    table_rows = [_row_invoice(r) for r in rows]
    summary = _summarize_invoices(rows)
    return INVOICE_COLUMNS, table_rows, summary, len(rows)


def _run_search_assets(db: Session, pq: ParsedQuery):
    q = select(InvoiceAsset, Invoice).join(Invoice, InvoiceAsset.invoice_id == Invoice.id)
    # Reuse invoice-level filters first (vendor, GSTIN, dates, etc.).
    q = _apply_invoice_filters(q, pq)

    # Asset-targeted attribute filters apply DIRECTLY to the asset row,
    # not just "invoices owning a matching asset" — this is the tighter
    # search the user expects when they say "asset name is Oppo".
    if pq.asset_name:
        q = q.where(
            or_(
                InvoiceAsset.asset_name.ilike(f"%{pq.asset_name}%"),
                InvoiceAsset.description.ilike(f"%{pq.asset_name}%"),
            )
        )
    if pq.brand:
        q = q.where(
            or_(
                InvoiceAsset.brand.ilike(f"%{pq.brand}%"),
                InvoiceAsset.description.ilike(f"%{pq.brand}%"),
            )
        )
    if pq.model:
        q = q.where(
            or_(
                InvoiceAsset.model_number.ilike(f"%{pq.model}%"),
                InvoiceAsset.description.ilike(f"%{pq.model}%"),
            )
        )
    if pq.serial:
        q = q.where(InvoiceAsset.serial_number.ilike(f"%{pq.serial}%"))

    # Free-text tokens AND-search across all asset textual columns.
    tokens = pq.free_text_tokens or ([pq.free_text] if pq.free_text else [])
    for tok in tokens:
        s = f"%{tok}%"
        q = q.where(
            or_(
                InvoiceAsset.asset_name.ilike(s),
                InvoiceAsset.brand.ilike(s),
                InvoiceAsset.model_number.ilike(s),
                InvoiceAsset.serial_number.ilike(s),
                InvoiceAsset.description.ilike(s),
            )
        )

    q = q.order_by(Invoice.created_at.desc(), InvoiceAsset.asset_index).limit(pq.limit)
    pairs = list(db.execute(q).all())
    table_rows = [_row_asset(a, inv) for (a, inv) in pairs]
    needle = (
        pq.asset_name or pq.brand or pq.model or pq.serial or pq.free_text
    )
    summary = (
        f"Found {len(pairs)} asset"
        + ("s" if len(pairs) != 1 else "")
        + (f" matching “{needle}”" if needle else "")
        + "."
    )
    return ASSET_COLUMNS, table_rows, summary, len(pairs)


def _run_search_line_items(db: Session, pq: ParsedQuery):
    q = select(InvoiceItem, Invoice).join(Invoice, InvoiceItem.invoice_id == Invoice.id)
    q = _apply_invoice_filters(q, pq)
    if pq.free_text:
        q = q.where(InvoiceItem.description.ilike(f"%{pq.free_text}%"))
    q = q.order_by(Invoice.created_at.desc(), InvoiceItem.line_number).limit(pq.limit)
    pairs = list(db.execute(q).all())
    table_rows = [_row_line_item(it, inv) for (it, inv) in pairs]
    summary = (
        f"Found {len(pairs)} line item"
        + ("s" if len(pairs) != 1 else "")
        + (f" matching “{pq.free_text}”" if pq.free_text else "")
        + "."
    )
    return LINE_ITEM_COLUMNS, table_rows, summary, len(pairs)


def _run_summarize(db: Session, pq: ParsedQuery):
    if pq.aggregate == "top_vendors":
        q = (
            select(
                Invoice.vendor_name,
                func.count(Invoice.id).label("n"),
                func.coalesce(func.sum(Invoice.total_amount), 0).label("total"),
            )
            .group_by(Invoice.vendor_name)
            .order_by(func.coalesce(func.sum(Invoice.total_amount), 0).desc())
            .limit(pq.limit)
        )
        q = _apply_invoice_filters(q, pq)
        rows = list(db.execute(q).all())
        cols = [
            ChatColumn(key="vendor", label="Vendor", type="text"),
            ChatColumn(key="count", label="Invoices", type="number", align="right"),
            ChatColumn(key="total", label="Total Spend", type="money", align="right"),
        ]
        table = [[r.vendor_name or "—", r.n, str(r.total or 0)] for r in rows]
        summary = f"Top {len(rows)} vendor"
        summary += "s by total spend." if len(rows) != 1 else " by total spend."
        return cols, table, summary, len(rows)

    # Default: count
    q = _apply_invoice_filters(select(func.count(Invoice.id)), pq)
    n = db.scalar(q) or 0
    sum_q = _apply_invoice_filters(
        select(func.coalesce(func.sum(Invoice.total_amount), 0)), pq
    )
    total = db.scalar(sum_q) or 0
    cols = [
        ChatColumn(key="metric", label="Metric", type="text"),
        ChatColumn(key="value", label="Value", type="text", align="right"),
    ]
    table = [
        ["Invoices matched", str(n)],
        ["Total amount (sum)", f"₹{Decimal(total):,.2f}"],
    ]
    summary = f"{n} invoice{'s' if n != 1 else ''} matched, totalling ₹{Decimal(total):,.2f}."
    return cols, table, summary, n


def _summarize_invoices(rows: List[Invoice]) -> str:
    if not rows:
        return "No invoices match those filters."
    total = sum((Decimal(r.total_amount) for r in rows if r.total_amount), Decimal("0"))
    vendor_set = {r.vendor_name for r in rows if r.vendor_name}
    label = next(iter(vendor_set)) if len(vendor_set) == 1 else f"{len(vendor_set)} vendors"
    return (
        f"Found {len(rows)} invoice"
        + ("s" if len(rows) != 1 else "")
        + (f" from {label}" if vendor_set else "")
        + (f", totalling ₹{total:,.2f}" if total else "")
        + "."
    )


# =========================== Public API ================================


HELP_SUMMARY = (
    "Hi! I can search invoices, line items, and assets. Try:"
)
HELP_SUGGESTIONS = [
    "Show invoices from Pacetel",
    "Invoices above 1 lakh in March 2026",
    "Pending review invoices",
    "Top 5 vendors by total",
    "Find OPPO Reno phones",
    "Line items with HSN 85171300",
    "GSTIN 07AAFCP8340L1Z2",
    "How many invoices last month",
]


def run_query(prompt: str, db: Session) -> ChatResponse:
    pq = parse(prompt)

    if pq.intent == "help":
        return ChatResponse(
            result_id="",
            intent="help",
            summary=HELP_SUMMARY,
            understood={},
            columns=[],
            rows=[],
            total_count=0,
            download_urls={},
            suggestions=HELP_SUGGESTIONS,
        )

    if pq.intent == "search_assets":
        cols, rows, summary, n = _run_search_assets(db, pq)
    elif pq.intent == "search_line_items":
        cols, rows, summary, n = _run_search_line_items(db, pq)
    elif pq.intent == "summarize":
        cols, rows, summary, n = _run_summarize(db, pq)
    else:
        cols, rows, summary, n = _run_search_invoices(db, pq)

    rid = cache.put({
        "prompt": prompt,
        "understood": pq.to_dict(),
        "columns": [c.model_dump() for c in cols],
        "rows": rows,
        "summary": summary,
    })

    return ChatResponse(
        result_id=rid,
        intent=pq.intent if pq.intent in (
            "search_invoices", "search_assets", "search_line_items", "summarize"
        ) else "unknown",
        summary=summary,
        understood=pq.to_dict(),
        columns=cols,
        rows=rows,
        total_count=n,
        download_urls={
            "pdf": f"/api/v1/chat/download/{rid}.pdf",
            "xlsx": f"/api/v1/chat/download/{rid}.xlsx",
        },
        suggestions=_followup_suggestions(pq, n),
    )


def _followup_suggestions(pq: ParsedQuery, n: int) -> List[str]:
    """Tiny heuristic — surface useful refinements based on what the
    user just asked. Empty list when we don't have a smart idea."""
    out: List[str] = []
    if n == 0:
        out.append("Show all invoices")
        return out
    if pq.intent == "search_invoices":
        if pq.vendor:
            out.append(f"Top items from {pq.vendor}")
        if not pq.status:
            out.append("…only posted invoices")
        if not pq.amount_min and not pq.amount_max:
            out.append("…above 1 lakh")
    if pq.intent == "search_assets":
        if not pq.amount_min:
            out.append("…with base above 50000")
    return out


# ===================== Generic Excel / PDF builders ====================


def build_xlsx(columns: List[Dict[str, Any]], rows: List[List[Any]],
               *, title: str = "Results") -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.table import Table, TableStyleInfo

    wb = Workbook()
    ws = wb.active
    ws.title = title[:31] or "Results"

    headers = [c["label"] for c in columns]
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F4E78")
        cell.alignment = Alignment(horizontal="left", vertical="center")

    for row in rows:
        ws.append(["" if v is None else v for v in row])

    last_col = get_column_letter(len(headers))
    last_row = ws.max_row
    if last_row > 1 and headers:
        tbl = Table(displayName="Results", ref=f"A1:{last_col}{last_row}")
        tbl.tableStyleInfo = TableStyleInfo(
            name="TableStyleMedium2",
            showFirstColumn=False,
            showLastColumn=False,
            showRowStripes=True,
        )
        ws.add_table(tbl)
    ws.freeze_panes = "A2"

    for ci, header in enumerate(headers, start=1):
        letter = get_column_letter(ci)
        width = max(
            len(header),
            *(
                len(str(ws.cell(r, ci).value or ""))
                for r in range(2, last_row + 1)
            ),
        ) + 2
        ws.column_dimensions[letter].width = min(60, width)

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_pdf(columns: List[Dict[str, Any]], rows: List[List[Any]],
              *, title: str = "Results", subtitle: str = "") -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import (
        SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer,
    )

    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=landscape(A4),
        leftMargin=24, rightMargin=24, topMargin=24, bottomMargin=24,
    )
    styles = getSampleStyleSheet()
    story = [Paragraph(f"<b>{title}</b>", styles["Title"])]
    if subtitle:
        story.append(Paragraph(subtitle, styles["Normal"]))
    story.append(Spacer(1, 12))
    headers = [c["label"] for c in columns]
    data = [headers] + [
        ["" if v is None else str(v) for v in row] for row in rows
    ]
    table = Table(data, repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F4E78")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1),
            [colors.white, colors.HexColor("#F0F4F8")]),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#CBD5E1")),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.append(table)
    doc.build(story)
    return buf.getvalue()
