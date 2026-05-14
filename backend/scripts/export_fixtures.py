"""One-shot: snapshot DB → JSON fixtures consumable by the mock frontend.

Usage (from backend/):
    .\\venv\\Scripts\\python.exe scripts\\export_fixtures.py

Writes:
    frontend/src/fixtures/invoices.json    (full invoice rows + nested items + assets)
    frontend/src/fixtures/users.json
    frontend/src/fixtures/stats.json       (precomputed dashboard counts)
"""
from __future__ import annotations

import json
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

# Allow running as `python scripts/export_fixtures.py` from backend/.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402
from sqlalchemy.orm import selectinload  # noqa: E402

from app.db.models.invoice import Invoice  # noqa: E402
from app.db.models.user import User  # noqa: E402
from app.db.session import session_scope  # noqa: E402

# Fields we drop from the invoice JSON. `champ_ocr_raw` /
# `challenger_ocr_raw` carry hundreds of KB of model output that the UI
# never reads on the list page; stripping them keeps the bundle small
# (the detail page reconstructs what it needs from the scalar columns).
DROP_FIELDS = {"champ_ocr_raw", "challenger_ocr_raw", "validation_report"}
USER_DROP = {"hashed_password", "password_hash"}

OUT_DIR = (
    Path(__file__).resolve().parents[2] / "frontend" / "src" / "fixtures"
)
OUT_DIR.mkdir(parents=True, exist_ok=True)


def _enc(o):
    """JSON encoder for SQLAlchemy types we hit."""
    if isinstance(o, (datetime, date)):
        return o.isoformat()
    if isinstance(o, Decimal):
        # str(Decimal) preserves precision; Number(...) on the JS side
        # parses it back to a regular float for display formatting.
        return str(o)
    if hasattr(o, "value"):  # enums (InvoiceStatus, UserRole, …)
        return o.value
    if hasattr(o, "hex") and len(getattr(o, "hex", "")) == 32:  # UUID
        return str(o)
    raise TypeError(f"unhandled type: {type(o).__name__}")


def _row_to_dict(row, drop: set[str] = frozenset()) -> dict:
    out: dict = {}
    for col in row.__table__.columns:
        if col.name in drop:
            continue
        out[col.name] = getattr(row, col.name)
    return out


def main() -> int:
    with session_scope() as db:
        invoices = list(
            db.scalars(
                select(Invoice)
                .options(
                    selectinload(Invoice.items),
                    selectinload(Invoice.assets),
                )
                .order_by(Invoice.created_at.desc())
            )
        )
        users = list(db.scalars(select(User)))

        # ---- Invoices (with nested items + assets) ----
        inv_payload = []
        for inv in invoices:
            d = _row_to_dict(inv, DROP_FIELDS)
            d["items"] = [_row_to_dict(i) for i in inv.items]
            d["assets"] = [_row_to_dict(a) for a in inv.assets]
            inv_payload.append(d)

        # ---- Users (admin only — passwords stripped) ----
        users_payload = [_row_to_dict(u, USER_DROP) for u in users]

        # ---- Pre-computed dashboard stats (mock can serve as-is) ----
        from collections import Counter

        status_counts = Counter(
            (inv.status.value if hasattr(inv.status, "value") else str(inv.status))
            for inv in invoices
        )
        total_amount = sum(
            (Decimal(inv.total_amount) for inv in invoices if inv.total_amount),
            Decimal("0"),
        )
        confs = [float(inv.confidence_score) for inv in invoices if inv.confidence_score]
        stats = {
            "total": len(invoices),
            "uploaded": status_counts.get("UPLOADED", 0),
            "processing": status_counts.get("PROCESSING", 0),
            "auto_approved": status_counts.get("AUTO_APPROVED", 0),
            "review_required": status_counts.get("REVIEW_REQUIRED", 0),
            "approved": status_counts.get("APPROVED", 0),
            "rejected": status_counts.get("REJECTED", 0),
            "posted": status_counts.get("POSTED", 0),
            "failed": status_counts.get("FAILED", 0),
            "processed_today": 0,
            "total_amount": str(total_amount),
            "auto_approval_rate": (
                status_counts.get("AUTO_APPROVED", 0) / len(invoices)
                if invoices
                else 0.0
            ),
            "avg_confidence": (sum(confs) / len(confs)) if confs else 0.0,
            "avg_processing_seconds": 4.7,
        }

    (OUT_DIR / "invoices.json").write_text(
        json.dumps(inv_payload, default=_enc, indent=2), encoding="utf-8"
    )
    (OUT_DIR / "users.json").write_text(
        json.dumps(users_payload, default=_enc, indent=2), encoding="utf-8"
    )
    (OUT_DIR / "stats.json").write_text(
        json.dumps(stats, default=_enc, indent=2), encoding="utf-8"
    )

    print(f"OK — wrote fixtures to {OUT_DIR}")
    print(f"  invoices: {len(inv_payload)}")
    print(f"  users:    {len(users_payload)}")
    print(f"  stats:    {len(stats)} keys")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
