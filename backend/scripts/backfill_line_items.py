"""One-shot script: re-extract line items for invoices that have none.

Run after deploying the line_item_parser. Idempotent — touches only
invoices whose `items` collection is empty.

Usage:
    .\\venv\\Scripts\\python.exe scripts\\backfill_line_items.py
    .\\venv\\Scripts\\python.exe scripts\\backfill_line_items.py --all   # re-extract even if items exist
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Allow running as `python scripts/backfill_line_items.py` from the backend dir
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import select  # noqa: E402
from sqlalchemy.orm import selectinload  # noqa: E402

from app.agents.line_item_parser import extract_line_items  # noqa: E402
from app.db.models.invoice import Invoice, InvoiceItem  # noqa: E402
from app.db.session import session_scope  # noqa: E402
from app.services.storage_service import get_storage  # noqa: E402


def _storage_key(storage_path: str) -> str:
    """Map an absolute on-disk path back to a key the storage backend can read."""
    if storage_path.startswith("azure://"):
        return storage_path.split("/", 3)[-1]
    from app.core.config import settings

    root = Path(settings.local_storage_path).resolve()
    try:
        return str(Path(storage_path).resolve().relative_to(root))
    except ValueError:
        return storage_path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--all",
        action="store_true",
        help="Re-extract even for invoices that already have items",
    )
    args = parser.parse_args()

    storage = get_storage()
    touched = 0
    skipped = 0
    failed = 0

    with session_scope() as db:
        rows = list(
            db.scalars(
                select(Invoice).options(selectinload(Invoice.items))
            )
        )
        print(f"Inspecting {len(rows)} invoices…")

        for inv in rows:
            if inv.items and not args.all:
                skipped += 1
                continue
            try:
                file_bytes = storage.read(_storage_key(inv.storage_path))
            except Exception as exc:
                print(f"[skip] {inv.id} could not read file: {exc}")
                failed += 1
                continue

            items = extract_line_items(file_bytes, inv.mime_type)
            if not items:
                skipped += 1
                continue

            db.query(InvoiceItem).filter(
                InvoiceItem.invoice_id == inv.id
            ).delete(synchronize_session=False)
            for it in items:
                db.add(InvoiceItem(invoice_id=inv.id, **it.model_dump()))
            print(
                f"[ok ] {inv.id} {inv.invoice_number or '?':>20} -> "
                f"{len(items)} items"
            )
            touched += 1

    print(f"\nDone. updated={touched} skipped={skipped} failed={failed}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
