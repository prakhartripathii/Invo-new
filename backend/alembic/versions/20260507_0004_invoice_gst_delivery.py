"""Add gst_number / delivery_location / delivery_details to invoices.

Revision ID: 0004
Revises: 0003
Create Date: 2026-05-07
"""
from typing import Union

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: Union[str, None] = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("invoices", sa.Column("gst_number", sa.String(32)))
    op.add_column("invoices", sa.Column("delivery_location", sa.String(512)))
    op.add_column("invoices", sa.Column("delivery_details", sa.Text()))

    # Backfill GST number from the LayoutLMv3 model output, which already
    # has a vendor_tax_id head — it's just been sitting in champ_ocr_raw.
    op.execute(
        """
        UPDATE invoices SET
            gst_number = NULLIF(champ_ocr_raw->'raw'->'fields'->>'vendor_tax_id', '')
        WHERE champ_ocr_raw IS NOT NULL
          AND gst_number IS NULL;
        """
    )


def downgrade() -> None:
    for col in ("gst_number", "delivery_location", "delivery_details"):
        op.drop_column("invoices", col)
