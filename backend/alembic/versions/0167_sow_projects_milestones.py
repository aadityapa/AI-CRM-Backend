"""SOW projects billed by milestone (30 Nov 2026).

* ``projects.billing_model`` — "TM" (time & material, timesheets; every
  existing project) or "SOW" (milestones, no timesheets).
* ``po_billing_plan_items.po_id`` becomes NULLABLE: Sales adds a SOW
  project's milestones before Finance picks the PO at invoicing.
* ``po_billing_plan_items.project_id`` gets an index; plan rows with no
  project take the PO's only allocated project (Postgres).

Downgrade drops the column and the index; po_id stays nullable (rows with no
PO would otherwise block it).

Revision ID: 0167
Revises: 0166
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0167"
down_revision = "0166"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    cols = {c["name"] for c in insp.get_columns("projects")}
    if "billing_model" not in cols:
        op.add_column("projects", sa.Column("billing_model", sa.String(8), nullable=False,
                                            server_default="TM"))
    if insp.has_table("po_billing_plan_items"):
        with op.batch_alter_table("po_billing_plan_items") as b:
            b.alter_column("po_id", existing_type=sa.Integer, nullable=True)
        idx = {i["name"] for i in insp.get_indexes("po_billing_plan_items")}
        if "ix_po_billing_plan_items_project_id" not in idx:
            op.create_index("ix_po_billing_plan_items_project_id", "po_billing_plan_items", ["project_id"])
        if bind.dialect.name == "postgresql":
            op.execute(sa.text("""
                UPDATE po_billing_plan_items i SET project_id = a.project_id
                FROM (SELECT po_id, MIN(project_id) AS project_id FROM po_project_allocations
                      GROUP BY po_id HAVING COUNT(DISTINCT project_id) = 1) a
                WHERE i.project_id IS NULL AND i.po_id = a.po_id
            """))


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if insp.has_table("po_billing_plan_items"):
        idx = {i["name"] for i in insp.get_indexes("po_billing_plan_items")}
        if "ix_po_billing_plan_items_project_id" in idx:
            op.drop_index("ix_po_billing_plan_items_project_id", "po_billing_plan_items")
    cols = {c["name"] for c in insp.get_columns("projects")}
    if "billing_model" in cols:
        op.drop_column("projects", "billing_model")
