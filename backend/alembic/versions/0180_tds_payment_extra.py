"""Record the extra TDS typed above an invoice's TDS (17 Dec 2026).

Finance may type more TDS for an invoice than the invoice's TDS (e.g. ₹17,000
against ₹12,480 pending). The invoice takes its TDS; the extra stays on the
Received TDS entry as the customer's TDS in plus. `tds_payments.extra_amount`
keeps that extra on the invoice's TDS line so the invoice and the entry show it.
Nothing existing changes.

Revision ID: 0180
Revises: 0179
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0180"
down_revision = "0179"
branch_labels = None
depends_on = None


def upgrade() -> None:
    cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("tds_payments")}
    if "extra_amount" not in cols:
        op.add_column("tds_payments", sa.Column("extra_amount", sa.Numeric(12, 2), nullable=True))


def downgrade() -> None:
    cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("tds_payments")}
    if "extra_amount" in cols:
        op.drop_column("tds_payments", "extra_amount")
