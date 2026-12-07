"""A project bills in one currency (5 Dec 2026).

* `projects.currency` (INR | USD, default INR). The team's rates are in it, and
  invoices on the project draw POs of the same currency.

Every existing project stays INR. A project whose POs are all in another currency
(already allocated before this change) takes that currency, so the VinFast
project created yesterday on a dollar PO reads USD at once.

Revision ID: 0174
Revises: 0173
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0174"
down_revision = "0173"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if "currency" not in {c["name"] for c in insp.get_columns("projects")}:
        op.add_column("projects", sa.Column("currency", sa.String(3), nullable=False,
                                            server_default="INR"))
    if bind.dialect.name != "postgresql":
        return
    rows = bind.execute(sa.text(
        """
        SELECT a.project_id, MIN(po.currency) AS cur, COUNT(DISTINCT po.currency) AS n
          FROM po_project_allocations a
          JOIN purchase_orders po ON po.id = a.po_id
         GROUP BY a.project_id
        """
    )).all()
    for pid, cur, n in rows:
        if n == 1 and cur and cur != "INR":
            bind.execute(sa.text("UPDATE projects SET currency = :c WHERE id = :p"), {"c": cur, "p": pid})
            print(f"[0174] project {pid} → {cur} (its POs are in {cur})")


def downgrade() -> None:
    op.drop_column("projects", "currency")
