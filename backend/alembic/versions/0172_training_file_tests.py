"""Training: a test per file, files open one by one (4 Dec 2026).

* `training_assessments.file_key` (NULL = the module's final test) + `key_points`;
  the one-test-per-module unique constraint becomes one test per (module, file):
  two partial unique indexes on Postgres.
* `training_attempts.file_key`.
* `training_file_progress` — one row per file of an assigned module.

Existing progress is re-derived by the app on the next read
(`training_learning.reconcile`): a module whose files were never finished opens again
at its first file and the modules after it lock — the rule the user asked for.
Nothing is deleted. Downgrade drops the new table and columns.

Revision ID: 0172
Revises: 0171
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0172"
down_revision = "0171"
branch_labels = None
depends_on = None


def _cols(insp, table):
    return {c["name"] for c in insp.get_columns(table)}


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    pg = bind.dialect.name == "postgresql"

    cols = _cols(insp, "training_assessments")
    if "file_key" not in cols:
        op.add_column("training_assessments", sa.Column("file_key", sa.String(16), nullable=True))
    if "key_points" not in cols:
        op.add_column("training_assessments", sa.Column("key_points", sa.Text, nullable=True))
    if pg:
        for uc in insp.get_unique_constraints("training_assessments"):
            if uc.get("column_names") == ["module_id"]:
                op.drop_constraint(uc["name"], "training_assessments", type_="unique")
        op.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_training_assessment_module "
                   "ON training_assessments (module_id) WHERE file_key IS NULL")
        op.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_training_assessment_file "
                   "ON training_assessments (module_id, file_key) WHERE file_key IS NOT NULL")
        op.execute("CREATE INDEX IF NOT EXISTS ix_training_assessments_module_id "
                   "ON training_assessments (module_id)")

    if "file_key" not in _cols(insp, "training_attempts"):
        op.add_column("training_attempts", sa.Column("file_key", sa.String(16), nullable=True))

    if not insp.has_table("training_file_progress"):
        op.create_table(
            "training_file_progress",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("progress_id", sa.Integer, sa.ForeignKey("training_progress.id", ondelete="CASCADE"),
                      nullable=False, index=True),
            sa.Column("file_key", sa.String(16), nullable=False),
            sa.Column("status", sa.String(10), nullable=False, server_default="locked"),
            sa.Column("opened_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("done_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
            sa.Column("best_score", sa.Numeric(5, 2), nullable=True),
            sa.Column("last_score", sa.Numeric(5, 2), nullable=True),
            sa.Column("passed", sa.Boolean, nullable=True),
            sa.UniqueConstraint("progress_id", "file_key", name="uq_training_file_progress"),
        )


def downgrade() -> None:
    op.drop_table("training_file_progress")
    op.drop_column("training_attempts", "file_key")
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("DROP INDEX IF EXISTS uq_training_assessment_file")
        op.execute("DROP INDEX IF EXISTS uq_training_assessment_module")
        op.execute("DELETE FROM training_assessments WHERE file_key IS NOT NULL")
    op.drop_column("training_assessments", "key_points")
    op.drop_column("training_assessments", "file_key")
