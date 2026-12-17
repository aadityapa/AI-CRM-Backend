"""Clear "Settle in full" adjustments that no longer close their invoice (17 Dec 2026).

A settlement (0154) is the small balance left on a partly paid invoice. When the
cash / TDS it went with was later unmapped or reversed, the adjustment stayed and
kept taking that amount off the invoice (KRSW26-27-5-VTK: ₹1,79,360 invoice, no
money in, settled ₹3,040 "bank charges" → open balance ₹1,76,320, so the TDS pop-up
worked out the cash from the wrong figure). From now `tax.drop_stale_settlement`
clears such an adjustment whenever the balance is refreshed; this migration clears
the ones already in the database and puts the balance / status right.

Revision ID: 0179
Revises: 0178
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0179"
down_revision = "0178"
branch_labels = None
depends_on = None

_STALE = """
    FROM invoices
    WHERE coalesce(settled_adjustment, 0) > 0
      AND grand_total - coalesce(paid_amount, 0) - coalesce(tds_deducted, 0)
          - coalesce(settled_adjustment, 0) > 0.005
"""


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    rows = bind.execute(sa.text(
        "SELECT id, invoice_number, grand_total, paid_amount, tds_deducted, settled_adjustment " + _STALE
    )).fetchall()
    for r in rows:
        print(f"[0179] {r.invoice_number or r.id}: settlement {r.settled_adjustment} cleared "
              f"(total {r.grand_total}, cash {r.paid_amount}, TDS {r.tds_deducted})")
    if not rows:
        print("[0179] no stale settlements")
        return
    ids = [r.id for r in rows]
    bind.execute(sa.text(
        """
        UPDATE invoices SET
            settled_adjustment = 0, settled_reason = NULL, settled_by = NULL, settled_at = NULL,
            balance_amount = GREATEST(grand_total - coalesce(paid_amount, 0) - coalesce(tds_deducted, 0), 0),
            payment_status = (CASE
                WHEN grand_total - coalesce(paid_amount, 0) - coalesce(tds_deducted, 0) <= 0 THEN 'Paid'
                WHEN coalesce(paid_amount, 0) > 0 OR coalesce(tds_deducted, 0) > 0 THEN 'Partially_Paid'
                ELSE 'Unpaid' END)::invoice_payment_status
        WHERE id IN :ids
        """
    ).bindparams(sa.bindparam("ids", expanding=True)), {"ids": ids})


def downgrade() -> None:
    """The cleared settlements are not restored (they no longer applied)."""
