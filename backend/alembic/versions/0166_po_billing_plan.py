"""PO billing plan for SOW / fixed-price customers (30 Nov 2026).

`po_billing_plan_items` — the invoices to raise against a purchase order
(monthly amounts or milestones), each pointing at its tax invoice once raised.
Downgrade drops the table.

Revision ID: 0166
Revises: 0165
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0166"
down_revision = "0165"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if insp.has_table("po_billing_plan_items"):
        return
    op.create_table(
        "po_billing_plan_items",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("po_id", sa.Integer, sa.ForeignKey("purchase_orders.id", ondelete="CASCADE"),
                  nullable=False, index=True),
        sa.Column("project_id", sa.Integer, sa.ForeignKey("projects.id", ondelete="SET NULL"),
                  nullable=True),
        sa.Column("s_no", sa.Integer, nullable=False, server_default="1"),
        sa.Column("description", sa.String(512), nullable=False),
        sa.Column("planned_date", sa.Date, nullable=True),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("percent", sa.Numeric(6, 2), nullable=True),
        sa.Column("notes", sa.Text, nullable=True),
        sa.Column("invoice_id", sa.Integer, sa.ForeignKey("invoices.id", ondelete="SET NULL"),
                  nullable=True, index=True),
        sa.Column("created_by", sa.Integer, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if insp.has_table("po_billing_plan_items"):
        op.drop_table("po_billing_plan_items")
