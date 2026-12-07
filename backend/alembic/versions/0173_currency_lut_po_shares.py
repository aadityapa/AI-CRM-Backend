"""Dollar POs, 0 % GST (export under LUT), one PO divided between employees (4 Dec 2026).

* `purchase_orders.currency` (INR | USD, default INR).
* `invoices.currency`, `invoices.exchange_rate` (rupees per unit, typed at
  tax-invoice time; NULL for INR), `invoices.zero_rated` (GST 0 % on the PO).
* `customer_receipts.currency`.
* `po_employee_shares` — each employee's share of one PO.

Every existing row stays INR, taxed as before. Downgrade drops it all.

Revision ID: 0173
Revises: 0172
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0173"
down_revision = "0172"
branch_labels = None
depends_on = None


def _cols(insp, table):
    return {c["name"] for c in insp.get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if "currency" not in _cols(insp, "purchase_orders"):
        op.add_column("purchase_orders", sa.Column("currency", sa.String(3), nullable=False,
                                                   server_default="INR"))
    inv = _cols(insp, "invoices")
    if "currency" not in inv:
        op.add_column("invoices", sa.Column("currency", sa.String(3), nullable=False, server_default="INR"))
    if "exchange_rate" not in inv:
        op.add_column("invoices", sa.Column("exchange_rate", sa.Numeric(12, 4), nullable=True))
    if "zero_rated" not in inv:
        op.add_column("invoices", sa.Column("zero_rated", sa.Boolean(), nullable=False,
                                            server_default=sa.false()))
    if "currency" not in _cols(insp, "customer_receipts"):
        op.add_column("customer_receipts", sa.Column("currency", sa.String(3), nullable=False,
                                                     server_default="INR"))
    if "po_employee_shares" not in insp.get_table_names():
        op.create_table(
            "po_employee_shares",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("po_id", sa.Integer, sa.ForeignKey("purchase_orders.id", ondelete="CASCADE"),
                      nullable=False, index=True),
            sa.Column("employee_id", sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"),
                      nullable=False, index=True),
            sa.Column("amount", sa.Numeric(14, 2), nullable=False),
            sa.Column("consumed_amount", sa.Numeric(14, 2), nullable=False, server_default="0"),
            sa.UniqueConstraint("po_id", "employee_id", name="uq_po_employee_share"),
        )


def downgrade() -> None:
    op.drop_table("po_employee_shares")
    op.drop_column("customer_receipts", "currency")
    op.drop_column("invoices", "zero_rated")
    op.drop_column("invoices", "exchange_rate")
    op.drop_column("invoices", "currency")
    op.drop_column("purchase_orders", "currency")
