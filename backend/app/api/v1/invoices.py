"""Invoice upload, listing, detail endpoints."""
from datetime import date
from math import ceil
from typing import Optional
from uuid import UUID

from io import BytesIO

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.responses import StreamingResponse

from app.api.deps import CurrentUser, DBSession
from app.core.config import settings
from app.core.logging import get_logger
from app.db.models.invoice import InvoiceStatus
from app.schemas.common import Page
from app.schemas.invoice import (
    AssetsSavePayload,
    AssetsSaveResponse,
    DashboardStats,
    InvoiceDetail,
    InvoiceFilters,
    InvoiceRead,
    InvoiceUploadResponse,
    ProductDetailsView,
)
from app.services.asset_service import AssetService
from app.services.invoice_service import InvoiceService
from app.services.storage_service import get_storage
from app.utils.exceptions import (
    FileTooLargeError,
    UnsupportedFileTypeError,
)
from app.utils.hashing import sha256_of_bytes

router = APIRouter(prefix="/invoices", tags=["invoices"])
log = get_logger(__name__)


def _validate_upload(file: UploadFile, size: int) -> None:
    if size > settings.max_upload_bytes:
        raise FileTooLargeError(
            f"File exceeds max size of {settings.max_upload_size_mb} MB",
            details={"size": size, "max": settings.max_upload_bytes},
        )
    filename = (file.filename or "").lower()
    ext = filename.rsplit(".", 1)[-1] if "." in filename else ""
    if ext not in settings.allowed_extensions_list:
        raise UnsupportedFileTypeError(
            f"Extension '.{ext}' is not allowed",
            details={"allowed": settings.allowed_extensions_list},
        )


@router.post(
    "/upload",
    response_model=InvoiceUploadResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def upload_invoice(
    db: DBSession,
    user: CurrentUser,
    file: UploadFile = File(..., description="Invoice file (PDF/PNG/JPEG/TIFF)"),
) -> InvoiceUploadResponse:
    content = await file.read()
    _validate_upload(file, len(content))

    file_hash = sha256_of_bytes(content)
    storage = get_storage()
    # Use hash-based keys for idempotency & dedup-friendly storage
    key = f"invoices/{file_hash[:2]}/{file_hash}_{file.filename}"
    storage_path = storage.save(key, content)

    service = InvoiceService(db)
    invoice = service.create(
        original_filename=file.filename or "unknown",
        storage_path=storage_path,
        file_hash=file_hash,
        file_size_bytes=len(content),
        mime_type=file.content_type or "application/octet-stream",
        uploaded_by_id=user.id,
    )

    # Queue async processing — worker is decoupled so uploads never block
    from app.workers.tasks import process_invoice_task  # local to avoid cycles

    process_invoice_task.apply_async(
        args=[str(invoice.id)],
        task_id=f"invoice-{invoice.id}",
    )

    log.info(
        "invoice_uploaded",
        invoice_id=str(invoice.id),
        filename=file.filename,
        size=len(content),
    )
    return InvoiceUploadResponse(
        id=invoice.id,
        original_filename=invoice.original_filename,
        status=invoice.status,
    )


@router.get("/stats", response_model=DashboardStats)
def dashboard_stats(db: DBSession, _user: CurrentUser) -> DashboardStats:
    return InvoiceService(db).dashboard_stats()


@router.get("", response_model=Page[InvoiceRead])
def list_invoices(
    db: DBSession,
    _user: CurrentUser,
    status_filter: Optional[InvoiceStatus] = Query(None, alias="status"),
    vendor_name: Optional[str] = None,
    invoice_number: Optional[str] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    search: Optional[str] = None,
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=200),
    sort_by: str = Query("created_at"),
    sort_dir: str = Query("desc", pattern="^(asc|desc)$"),
) -> Page[InvoiceRead]:
    filters = InvoiceFilters(
        status=status_filter,
        vendor_name=vendor_name,
        invoice_number=invoice_number,
        date_from=date_from,
        date_to=date_to,
        search=search,
    )
    items, total = InvoiceService(db).list(
        filters, page=page, size=size, sort_by=sort_by, sort_dir=sort_dir
    )
    return Page[InvoiceRead](
        items=[InvoiceRead.model_validate(i) for i in items],
        total=total,
        page=page,
        size=size,
        pages=max(1, ceil(total / size)) if total else 1,
    )


@router.get("/{invoice_id}", response_model=InvoiceDetail)
def get_invoice(
    invoice_id: UUID, db: DBSession, _user: CurrentUser
) -> InvoiceDetail:
    invoice = InvoiceService(db).get_with_logs(invoice_id)
    return InvoiceDetail.model_validate(invoice)


# --- Approved-invoice exports (PDF / XLSX) ---

_DOWNLOADABLE_STATUSES = {
    InvoiceStatus.APPROVED,
    InvoiceStatus.AUTO_APPROVED,
    InvoiceStatus.POSTED,
}


def _safe_filename_stem(invoice) -> str:
    """Sanitize invoice number for use in a Content-Disposition filename."""
    raw = invoice.invoice_number or str(invoice.id)
    return "".join(c if c.isalnum() or c in ("-", "_", ".") else "_" for c in raw)


# --- Per-unit assets (Product Details page) ---


@router.get(
    "/{invoice_id}/product-details",
    response_model=ProductDetailsView,
)
def get_product_details(
    invoice_id: UUID, db: DBSession, _user: CurrentUser
) -> ProductDetailsView:
    """Return invoice context + line items + (seeded) per-unit assets.

    On first call this lazily expands every line item into `quantity` asset
    rows with prefilled values; subsequent calls return the saved rows.
    """
    invoice = AssetService(db).get_or_seed_for_invoice(invoice_id)
    return ProductDetailsView(
        invoice_id=invoice.id,
        invoice_number=invoice.invoice_number,
        vendor_name=invoice.vendor_name,
        currency=invoice.currency,
        invoice_total=invoice.total_amount,
        items=invoice.items,
        assets=invoice.assets,
    )


@router.post(
    "/{invoice_id}/assets",
    response_model=AssetsSaveResponse,
)
def save_assets(
    invoice_id: UUID,
    payload: AssetsSavePayload,
    db: DBSession,
    _user: CurrentUser,
) -> AssetsSaveResponse:
    return AssetService(db).save_assets(invoice_id, payload.assets)


# ---- Asset downloads (Excel / PDF) ----

_ASSET_FIELDS = [
    ("asset_index", "#"),
    ("asset_name", "Asset Name"),
    ("brand", "Brand"),
    ("model_number", "Model No."),
    ("serial_number", "Serial No."),
    ("description", "Description"),
    ("base_amount", "Base Amount"),
    ("gst_amount", "GST Amount"),
    ("total_amount", "Total Amount"),
    ("warranty_start_date", "Warranty Start"),
    ("warranty_end_date", "Warranty End"),
]


def _asset_rows(assets) -> list[list]:
    """Flatten ORM assets into header + value-row matrix."""
    rows = []
    for a in assets:
        rows.append([_asset_value(a, key) for key, _ in _ASSET_FIELDS])
    return rows


def _asset_value(asset, key: str):
    v = getattr(asset, key, None)
    if v is None:
        return ""
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return str(v)


def _build_xlsx(assets, *, sheet_title: str = "Assets") -> bytes:
    """Render assets as an interactive Excel table with autofilter,
    frozen header, and number-formatted amount columns."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.table import Table, TableStyleInfo

    wb = Workbook()
    ws = wb.active
    ws.title = sheet_title[:31] or "Assets"

    headers = [label for _, label in _ASSET_FIELDS]
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F4E78")
        cell.alignment = Alignment(horizontal="left", vertical="center")

    for row in _asset_rows(assets):
        ws.append(row)

    # Convert range to a real Excel Table — gives the user
    # filter / sort / banded rows for free.
    last_col_letter = get_column_letter(len(headers))
    last_row = ws.max_row
    if last_row > 1:
        table_ref = f"A1:{last_col_letter}{last_row}"
        tbl = Table(displayName="Assets", ref=table_ref)
        tbl.tableStyleInfo = TableStyleInfo(
            name="TableStyleMedium2",
            showFirstColumn=False,
            showLastColumn=False,
            showRowStripes=True,
            showColumnStripes=False,
        )
        ws.add_table(tbl)

    ws.freeze_panes = "A2"

    # Auto-size each column based on max cell width (rough heuristic).
    for col_idx, header in enumerate(headers, start=1):
        letter = get_column_letter(col_idx)
        width = max(
            len(header),
            *(len(str(ws.cell(r, col_idx).value or "")) for r in range(2, last_row + 1)),
        ) + 2
        ws.column_dimensions[letter].width = min(60, width)

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _build_pdf(assets, *, title: str) -> bytes:
    """Render assets as a landscape PDF with a styled, repeatable
    header table — printable / shareable."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import (
        SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer,
    )

    buf = BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=landscape(A4),
        leftMargin=24,
        rightMargin=24,
        topMargin=24,
        bottomMargin=24,
    )

    styles = getSampleStyleSheet()
    story = [
        Paragraph(f"<b>{title}</b>", styles["Title"]),
        Paragraph(f"{len(assets)} assets", styles["Normal"]),
        Spacer(1, 12),
    ]

    headers = [label for _, label in _ASSET_FIELDS]
    data = [headers] + _asset_rows(assets)
    table = Table(data, repeatRows=1)
    table.setStyle(
        TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F4E78")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("ALIGN", (0, 0), (-1, -1), "LEFT"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F0F4F8")]),
            ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#CBD5E1")),
            ("LEFTPADDING", (0, 0), (-1, -1), 4),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ])
    )
    story.append(table)
    doc.build(story)
    return buf.getvalue()


def _safe_stem(text: str) -> str:
    import re
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text or "assets") or "assets"


@router.get("/{invoice_id}/assets/download.xlsx")
def download_assets_xlsx(
    invoice_id: UUID,
    db: DBSession,
    _user: CurrentUser,
):
    """Download all assets of an invoice as an interactive Excel table."""
    invoice = AssetService(db).get_or_seed_for_invoice(invoice_id)
    blob = _build_xlsx(invoice.assets, sheet_title="Assets")
    fname = f"assets_{_safe_stem(invoice.invoice_number or str(invoice.id)[:8])}.xlsx"
    return StreamingResponse(
        BytesIO(blob),
        media_type=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ),
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@router.get("/{invoice_id}/assets/download.pdf")
def download_assets_pdf(
    invoice_id: UUID,
    db: DBSession,
    _user: CurrentUser,
):
    """Download all assets as a styled PDF (landscape, repeating header)."""
    invoice = AssetService(db).get_or_seed_for_invoice(invoice_id)
    title = (
        f"Invoice {invoice.invoice_number or str(invoice.id)[:8]} — "
        f"{invoice.vendor_name or 'Unknown vendor'}"
    )
    blob = _build_pdf(invoice.assets, title=title)
    fname = f"assets_{_safe_stem(invoice.invoice_number or str(invoice.id)[:8])}.pdf"
    return StreamingResponse(
        BytesIO(blob),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@router.get("/{invoice_id}/assets/{asset_id}/download.xlsx")
def download_single_asset_xlsx(
    invoice_id: UUID,
    asset_id: UUID,
    db: DBSession,
    _user: CurrentUser,
):
    """Single asset as a one-row Excel table."""
    invoice = AssetService(db).get_or_seed_for_invoice(invoice_id)
    asset = next((a for a in invoice.assets if a.id == asset_id), None)
    if asset is None:
        raise HTTPException(status_code=404, detail="Asset not found")
    blob = _build_xlsx([asset], sheet_title=f"Asset {asset.asset_index}")
    fname = (
        f"asset_{asset.asset_index}_"
        f"{_safe_stem(invoice.invoice_number or str(invoice.id)[:8])}.xlsx"
    )
    return StreamingResponse(
        BytesIO(blob),
        media_type=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ),
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@router.get("/{invoice_id}/assets/{asset_id}/download.pdf")
def download_single_asset_pdf(
    invoice_id: UUID,
    asset_id: UUID,
    db: DBSession,
    _user: CurrentUser,
):
    """Single asset as a one-row PDF table."""
    invoice = AssetService(db).get_or_seed_for_invoice(invoice_id)
    asset = next((a for a in invoice.assets if a.id == asset_id), None)
    if asset is None:
        raise HTTPException(status_code=404, detail="Asset not found")
    title = (
        f"Asset #{asset.asset_index} — Invoice "
        f"{invoice.invoice_number or str(invoice.id)[:8]}"
    )
    blob = _build_pdf([asset], title=title)
    fname = (
        f"asset_{asset.asset_index}_"
        f"{_safe_stem(invoice.invoice_number or str(invoice.id)[:8])}.pdf"
    )
    return StreamingResponse(
        BytesIO(blob),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@router.get("/{invoice_id}/download.pdf")
def download_invoice_pdf(
    invoice_id: UUID, db: DBSession, _user: CurrentUser
) -> StreamingResponse:
    invoice = InvoiceService(db).get_with_logs(invoice_id)
    if invoice.status not in _DOWNLOADABLE_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only approved or posted invoices can be downloaded.",
        )
    from app.services.export_service import build_invoice_pdf

    pdf_bytes = build_invoice_pdf(invoice)
    filename = f"invoice_{_safe_filename_stem(invoice)}.pdf"
    return StreamingResponse(
        BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/{invoice_id}/download.xlsx")
def download_invoice_xlsx(
    invoice_id: UUID, db: DBSession, _user: CurrentUser
) -> StreamingResponse:
    invoice = InvoiceService(db).get_with_logs(invoice_id)
    if invoice.status not in _DOWNLOADABLE_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only approved or posted invoices can be downloaded.",
        )
    from app.services.export_service import build_invoice_xlsx

    xlsx_bytes = build_invoice_xlsx(invoice)
    filename = f"invoice_{_safe_filename_stem(invoice)}.xlsx"
    return StreamingResponse(
        BytesIO(xlsx_bytes),
        media_type=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ),
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
