"""Admin / CEO correct an invoice's amounts by hand (24 Nov 2026).

User ask (screenshot of three UNO MINDA invoices): the amounts Karnex Orbit
showed differed from the invoices that were issued by ₹3.34 / ₹19.86 / ₹11.60,
"admin can manually add the amount and correct it".

`invoices.amount_override` (JSONB, NULL = the amounts follow the lines) keeps
the figures Admin / CEO typed — sub-total, CGST / SGST / IGST, round-off and
grand total — with the reason, who, when and the amounts before (for Undo).
See services/invoice_amounts.py.

Revision ID: 0159
Revises: 0158
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0159"
down_revision = "0158"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    json_type = postgresql.JSONB() if bind.dialect.name == "postgresql" else sa.JSON()
    op.add_column("invoices", sa.Column("amount_override", json_type, nullable=True))


def downgrade() -> None:
    op.drop_column("invoices", "amount_override")
