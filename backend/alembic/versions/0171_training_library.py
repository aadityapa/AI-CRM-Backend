"""Training library: OneDrive courses, modules, tests, assignments (3 Dec 2026).

Six new tables (see `models/training_library.py`). Nothing existing changes.
Downgrade drops them.

Revision ID: 0171
Revises: 0170
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0171"
down_revision = "0170"
branch_labels = None
depends_on = None

_NOW = sa.text("now()")


def _ts(name, nullable=True, default=False):
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable,
                     server_default=(sa.func.now() if default else None))


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if not insp.has_table("training_courses"):
        op.create_table(
            "training_courses",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("title", sa.String(200), nullable=False),
            sa.Column("description", sa.Text, nullable=True),
            sa.Column("source", sa.String(16), nullable=False, server_default="upload"),
            sa.Column("drive_id", sa.String(200), nullable=True),
            sa.Column("item_id", sa.String(200), nullable=True, index=True),
            sa.Column("folder_path", sa.String(500), nullable=True),
            sa.Column("active", sa.Boolean, nullable=False, server_default=sa.true()),
            _ts("last_synced_at"),
            sa.Column("created_by_name", sa.String(160), nullable=True),
            _ts("created_at", False, True), _ts("updated_at", False, True),
        )
    if not insp.has_table("training_modules"):
        op.create_table(
            "training_modules",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("course_id", sa.Integer, sa.ForeignKey("training_courses.id", ondelete="CASCADE"),
                      nullable=False, index=True),
            sa.Column("position", sa.Integer, nullable=False, server_default="1"),
            sa.Column("title", sa.String(200), nullable=False),
            sa.Column("folder_name", sa.String(255), nullable=True),
            sa.Column("item_id", sa.String(200), nullable=True, index=True),
            sa.Column("description", sa.Text, nullable=True),
            sa.Column("key_points", sa.Text, nullable=True),
            sa.Column("files", sa.JSON, nullable=True),
            sa.Column("minutes", sa.Integer, nullable=True),
            sa.Column("active", sa.Boolean, nullable=False, server_default=sa.true()),
            _ts("created_at", False, True), _ts("updated_at", False, True),
        )
    if not insp.has_table("training_assessments"):
        op.create_table(
            "training_assessments",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("module_id", sa.Integer, sa.ForeignKey("training_modules.id", ondelete="CASCADE"),
                      nullable=False, unique=True),
            sa.Column("status", sa.String(16), nullable=False, server_default="draft"),
            sa.Column("questions", sa.JSON, nullable=False),
            sa.Column("pass_mark", sa.Integer, nullable=False, server_default="60"),
            sa.Column("drafted_by", sa.String(16), nullable=False, server_default="manual"),
            sa.Column("model", sa.String(80), nullable=True),
            _ts("drafted_at"),
            sa.Column("approved_by", sa.Integer, nullable=True),
            sa.Column("approved_by_name", sa.String(160), nullable=True),
            _ts("approved_at"), _ts("updated_at", False, True),
        )
    if not insp.has_table("training_assignments"):
        op.create_table(
            "training_assignments",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("employee_id", sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"),
                      nullable=False, index=True),
            sa.Column("course_id", sa.Integer, sa.ForeignKey("training_courses.id", ondelete="CASCADE"),
                      nullable=False, index=True),
            sa.Column("title", sa.String(200), nullable=False),
            sa.Column("due_date", sa.Date, nullable=True),
            sa.Column("note", sa.Text, nullable=True),
            sa.Column("require_pass", sa.Boolean, nullable=False, server_default=sa.false()),
            sa.Column("status", sa.String(16), nullable=False, server_default="Active", index=True),
            sa.Column("assigned_by", sa.Integer, nullable=True),
            sa.Column("assigned_by_name", sa.String(160), nullable=True),
            sa.Column("assigned_as", sa.String(16), nullable=False, server_default="rmg"),
            _ts("created_at", False, True), _ts("completed_at"),
        )
    if not insp.has_table("training_progress"):
        op.create_table(
            "training_progress",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("assignment_id", sa.Integer, sa.ForeignKey("training_assignments.id", ondelete="CASCADE"),
                      nullable=False, index=True),
            sa.Column("module_id", sa.Integer, sa.ForeignKey("training_modules.id", ondelete="CASCADE"),
                      nullable=False, index=True),
            sa.Column("position", sa.Integer, nullable=False, server_default="1"),
            sa.Column("due_date", sa.Date, nullable=True),
            sa.Column("status", sa.String(10), nullable=False, server_default="locked"),
            _ts("opened_at"), _ts("done_at"),
            sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
            sa.Column("best_score", sa.Numeric(5, 2), nullable=True),
            sa.Column("last_score", sa.Numeric(5, 2), nullable=True),
            sa.Column("passed", sa.Boolean, nullable=True),
        )
    if not insp.has_table("training_attempts"):
        op.create_table(
            "training_attempts",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("progress_id", sa.Integer, sa.ForeignKey("training_progress.id", ondelete="CASCADE"),
                      nullable=False, index=True),
            sa.Column("assessment_id", sa.Integer, nullable=True),
            sa.Column("questions", sa.JSON, nullable=False),
            sa.Column("answers", sa.JSON, nullable=True),
            sa.Column("correct", sa.Integer, nullable=True),
            sa.Column("total", sa.Integer, nullable=True),
            sa.Column("score", sa.Numeric(5, 2), nullable=True),
            sa.Column("passed", sa.Boolean, nullable=True),
            _ts("started_at", False, True), _ts("submitted_at"),
        )


def downgrade() -> None:
    for t in ("training_attempts", "training_progress", "training_assignments",
              "training_assessments", "training_modules", "training_courses"):
        op.drop_table(t)
