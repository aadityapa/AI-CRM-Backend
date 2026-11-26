"""Joining documents + based location (26 Nov 2026).

1. `employees.based_location` — where the person is based, beside the work
   location (the customer site). Nullable, nothing backfilled.
2. `joining_document_types` — the checklist Admin keeps, SEEDED with the list
   HR asked for, in three groups (Previous employment · Education · Identity).
3. `employee_joining_documents` — per employee and document: the uploaded
   files and HR's verdict.

Revision ID: 0163
Revises: 0162
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0163"
down_revision = "0162"
branch_labels = None
depends_on = None

#: Frozen copy of the seed (services.joining_documents.DEFAULT_TYPES at 0163).
_SEED = (
    ("Previous employment", "Last Company Appointment / Appraisal Letter", None, True, 10),
    ("Previous employment", "Last Appraisal & Last 3 months' salary slips", None, True, 20),
    ("Previous employment", "Last Company Experience Letter", None, True, 30),
    ("Education", "Post Graduation Degree & Marksheets", "Only if they hold a post-graduate degree", False, 40),
    ("Education", "Graduation Degree & Marksheets", None, True, 50),
    ("Education", "10th / Secondary Certificates", None, True, 60),
    ("Education", "12th / Higher Secondary Certificates", None, True, 70),
    ("Identity Document Collection", "Aadhaar Card", None, True, 80),
    ("Identity Document Collection", "PAN Card", None, True, 90),
    ("Identity Document Collection", "Photograph", "A recent passport-size photograph", True, 100),
)


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    cols = {c["name"] for c in insp.get_columns("employees")}
    if "based_location" not in cols:
        op.add_column("employees", sa.Column("based_location", sa.String(120), nullable=True))

    if not insp.has_table("joining_document_types"):
        op.create_table(
            "joining_document_types",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("group_name", sa.String(80), nullable=False),
            sa.Column("name", sa.String(160), nullable=False),
            sa.Column("description", sa.String(400), nullable=True),
            sa.Column("required", sa.Boolean, nullable=False, server_default=sa.true()),
            sa.Column("sort_order", sa.Integer, nullable=False, server_default="0"),
            sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.true()),
            sa.Column("created_by_name", sa.String(160), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("group_name", "name", name="uq_joining_document_type"),
        )
        table = sa.table("joining_document_types",
                         sa.column("group_name", sa.String), sa.column("name", sa.String),
                         sa.column("description", sa.String), sa.column("required", sa.Boolean),
                         sa.column("sort_order", sa.Integer), sa.column("created_by_name", sa.String))
        op.bulk_insert(table, [
            {"group_name": g, "name": n, "description": d, "required": r, "sort_order": o,
             "created_by_name": "System"}
            for g, n, d, r, o in _SEED
        ])
        print(f"[0163] seeded {len(_SEED)} joining documents")

    if not insp.has_table("employee_joining_documents"):
        op.create_table(
            "employee_joining_documents",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("employee_id", sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"),
                      nullable=False, index=True),
            sa.Column("document_type_id", sa.Integer,
                      sa.ForeignKey("joining_document_types.id", ondelete="CASCADE"), nullable=False),
            sa.Column("files", sa.JSON, nullable=True),
            sa.Column("status", sa.String(24), nullable=True),
            sa.Column("note", sa.String(500), nullable=True),
            sa.Column("checked_by_name", sa.String(160), nullable=True),
            sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("employee_id", "document_type_id", name="uq_employee_joining_document"),
        )


def downgrade() -> None:
    op.drop_table("employee_joining_documents")
    op.drop_table("joining_document_types")
    op.drop_column("employees", "based_location")
