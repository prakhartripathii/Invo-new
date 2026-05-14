"""Promote OCR fields (address/phone/email/total_qty/gst/igst/cgst/terms) to columns.

Previously these lived inside `invoices.champ_ocr_raw["raw"]["fields"]`. The
list endpoint couldn't surface them without parsing JSON per row, so the
View Invoices page rendered "—" everywhere. This migration adds dedicated
columns; the upgrade backfills from the existing JSONB so historical rows
are immediately populated too.

Revision ID: 0003
Revises: 0002
Create Date: 2026-05-05
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: Union[str, None] = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("invoices", sa.Column("vendor_address", sa.Text()))
    op.add_column("invoices", sa.Column("vendor_phone", sa.String(64)))
    op.add_column("invoices", sa.Column("vendor_email", sa.String(255)))
    op.add_column("invoices", sa.Column("total_quantity", sa.Numeric(14, 4)))
    op.add_column("invoices", sa.Column("gst", sa.Numeric(14, 2)))
    op.add_column("invoices", sa.Column("igst", sa.Numeric(14, 2)))
    op.add_column("invoices", sa.Column("cgst", sa.Numeric(14, 2)))
    op.add_column("invoices", sa.Column("terms_and_conditions", sa.Text()))

    # Backfill from the existing OCR JSON. The local LayoutLMv3 path stores
    # extracted fields under raw.fields.<key>; OCR.space stores nothing
    # interesting under that path — those rows simply stay NULL.
    #
    # `nullif(...,'')` keeps blanks as NULL rather than empty string.
    # Numeric coerces use a regex strip + ::numeric cast that tolerates
    # commas / spaces / currency symbols ("Rs. 1,234.50" -> 1234.50).
    op.execute(
        """
        UPDATE invoices SET
            vendor_address       = NULLIF(champ_ocr_raw->'raw'->'fields'->>'vendor_address', ''),
            vendor_phone         = NULLIF(champ_ocr_raw->'raw'->'fields'->>'vendor_phone', ''),
            vendor_email         = NULLIF(champ_ocr_raw->'raw'->'fields'->>'vendor_email', ''),
            terms_and_conditions = NULLIF(champ_ocr_raw->'raw'->'fields'->>'terms_and_conditions', ''),
            total_quantity = CASE
                WHEN regexp_replace(coalesce(champ_ocr_raw->'raw'->'fields'->>'total_quantity',''), '[^0-9.\\-]', '', 'g') ~ '^-?[0-9]+(\\.[0-9]+)?$'
                THEN regexp_replace(champ_ocr_raw->'raw'->'fields'->>'total_quantity', '[^0-9.\\-]', '', 'g')::numeric
                ELSE NULL
            END,
            gst = CASE
                WHEN regexp_replace(coalesce(champ_ocr_raw->'raw'->'fields'->>'gst',''), '[^0-9.\\-]', '', 'g') ~ '^-?[0-9]+(\\.[0-9]+)?$'
                THEN regexp_replace(champ_ocr_raw->'raw'->'fields'->>'gst', '[^0-9.\\-]', '', 'g')::numeric
                ELSE NULL
            END,
            igst = CASE
                WHEN regexp_replace(coalesce(champ_ocr_raw->'raw'->'fields'->>'igst',''), '[^0-9.\\-]', '', 'g') ~ '^-?[0-9]+(\\.[0-9]+)?$'
                THEN regexp_replace(champ_ocr_raw->'raw'->'fields'->>'igst', '[^0-9.\\-]', '', 'g')::numeric
                ELSE NULL
            END,
            cgst = CASE
                WHEN regexp_replace(coalesce(champ_ocr_raw->'raw'->'fields'->>'cgst',''), '[^0-9.\\-]', '', 'g') ~ '^-?[0-9]+(\\.[0-9]+)?$'
                THEN regexp_replace(champ_ocr_raw->'raw'->'fields'->>'cgst', '[^0-9.\\-]', '', 'g')::numeric
                ELSE NULL
            END
        WHERE champ_ocr_raw IS NOT NULL;
        """
    )


def downgrade() -> None:
    for col in (
        "vendor_address", "vendor_phone", "vendor_email",
        "total_quantity", "gst", "igst", "cgst",
        "terms_and_conditions",
    ):
        op.drop_column("invoices", col)
