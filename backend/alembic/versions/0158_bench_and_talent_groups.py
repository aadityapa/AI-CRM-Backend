"""Bench groups + Talent Pool groups (24 Nov 2026).

User asks (screenshots of Bench & Deployed and the Talent Pool):
1. "a delete button for an employee who is not useful, or management — remove
   them from here and add them into another group, so we know which department
   or group they are from";
2. "create a skill or a group so we can identify that this candidate is good for
   this position, with all required details for RMG, and apply directly from
   here".

* `bench_groups` / `bench_group_members` — RMG / GM file a person under a group;
  a group that does not count as bench takes its members off the Bench tab
  (nobody is deleted). Four groups are SEEDED (keys management · internal ·
  not_deployable · trainees); skipped when a group of that name exists.
* `talent_groups` / `talent_group_members` — named shortlists in the Talent Pool
  with the skills they are about and, optionally, the position they are for.

Revision ID: 0158
Revises: 0157
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0158"
down_revision = "0157"
branch_labels = None
depends_on = None

#: key, name, description, color, counts_as_bench, sort order — frozen copy.
SEEDED = (
    ("management", "Management & leadership",
     "Directors, CXOs and managers — not part of the billable bench.", "purple", False, 10),
    ("internal", "Internal staff",
     "HR, Finance, Admin, TA and other internal roles — not deployed at customers.", "sky", False, 20),
    ("not_deployable", "Not deployable now",
     "On long leave, serving notice or otherwise not available to deploy.", "rose", False, 30),
    ("trainees", "Trainees / upskilling",
     "Still on the bench, but learning before the first deployment.", "amber", True, 40),
)


def _now():
    return sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


def upgrade() -> None:
    op.create_table(
        "bench_groups",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("key", sa.String(40), nullable=True, unique=True),
        sa.Column("name", sa.String(80), nullable=False, unique=True),
        sa.Column("description", sa.String(300), nullable=True),
        sa.Column("color", sa.String(20), nullable=False, server_default="slate"),
        sa.Column("counts_as_bench", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("sort_order", sa.Integer, nullable=False, server_default="0"),
        sa.Column("created_by", sa.Integer, nullable=True),
        sa.Column("created_by_name", sa.String(160), nullable=True),
        _now(),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_table(
        "bench_group_members",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("employee_id", sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"),
                  nullable=False, unique=True),
        sa.Column("group_id", sa.Integer, sa.ForeignKey("bench_groups.id", ondelete="CASCADE"), nullable=False),
        sa.Column("note", sa.String(500), nullable=True),
        sa.Column("set_by", sa.Integer, nullable=True),
        sa.Column("set_by_name", sa.String(160), nullable=True),
        sa.Column("set_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_bench_group_members_group_id", "bench_group_members", ["group_id"])

    op.create_table(
        "talent_groups",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("description", sa.Text, nullable=True),
        sa.Column("color", sa.String(20), nullable=False, server_default="teal"),
        sa.Column("requirement_id", sa.Integer, sa.ForeignKey("requirements.id", ondelete="SET NULL"),
                  nullable=True),
        sa.Column("skills", sa.JSON, nullable=True),
        sa.Column("created_by", sa.Integer, nullable=True),
        sa.Column("created_by_name", sa.String(160), nullable=True),
        _now(),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_talent_groups_requirement_id", "talent_groups", ["requirement_id"])
    op.create_table(
        "talent_group_members",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("group_id", sa.Integer, sa.ForeignKey("talent_groups.id", ondelete="CASCADE"), nullable=False),
        sa.Column("candidate_id", sa.Integer, sa.ForeignKey("candidates.id", ondelete="CASCADE"), nullable=False),
        sa.Column("note", sa.String(500), nullable=True),
        sa.Column("added_by", sa.Integer, nullable=True),
        sa.Column("added_by_name", sa.String(160), nullable=True),
        sa.Column("added_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("group_id", "candidate_id", name="uq_talent_group_member"),
    )
    op.create_index("ix_talent_group_members_group_id", "talent_group_members", ["group_id"])
    op.create_index("ix_talent_group_members_candidate_id", "talent_group_members", ["candidate_id"])

    bind = op.get_bind()
    for key, name, desc, color, counts, order in SEEDED:
        exists = bind.execute(sa.text("SELECT id FROM bench_groups WHERE lower(name) = lower(:n) OR key = :k"),
                              {"n": name, "k": key}).scalar()
        if exists is None:
            bind.execute(sa.text(
                "INSERT INTO bench_groups (key, name, description, color, counts_as_bench, sort_order, "
                "created_by_name, created_at, updated_at) VALUES (:k, :n, :d, :c, :b, :o, 'System', "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"),
                {"k": key, "n": name, "d": desc, "c": color, "b": counts, "o": order})


def downgrade() -> None:
    op.drop_table("talent_group_members")
    op.drop_table("talent_groups")
    op.drop_table("bench_group_members")
    op.drop_table("bench_groups")
