"""Training plans + training AI interviews + candidate merges (25 Nov 2026).

* `training_plans`, `training_interviews` — approach → train → re-interview, for
  bench / deployed employees and for candidates from Interview readiness.
* `employee_tasks.training_plan_id` / `skill` — training tasks are ordinary tasks.
* `candidates.details_confirmed_at` / `_by` — the Talent Pool freshness list.
* `candidate_merges` — the duplicate-merge audit trail.

Revision ID: 0160
Revises: 0159
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0160"
down_revision = "0159"
branch_labels = None
depends_on = None


def _ts(name: str, nullable: bool = False):
    if nullable:
        return sa.Column(name, sa.DateTime(timezone=True), nullable=True)
    return sa.Column(name, sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


def upgrade() -> None:
    op.create_table(
        "training_plans",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("employee_id", sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"), nullable=True),
        sa.Column("candidate_id", sa.Integer, sa.ForeignKey("candidates.id", ondelete="CASCADE"), nullable=True),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("skills", sa.JSON, nullable=False),
        sa.Column("target_date", sa.Date, nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="Active"),
        sa.Column("requirement_id", sa.Integer, sa.ForeignKey("requirements.id", ondelete="SET NULL"), nullable=True),
        sa.Column("trainer_user_id", sa.Integer, nullable=True),
        sa.Column("trainer_name", sa.String(160), nullable=True),
        sa.Column("source", sa.String(20), nullable=False, server_default="manual"),
        sa.Column("notes", sa.Text, nullable=True),
        sa.Column("baseline_score", sa.Numeric(5, 2), nullable=True),
        sa.Column("baseline_label", sa.String(200), nullable=True),
        sa.Column("outcome_note", sa.Text, nullable=True),
        _ts("closed_at", True),
        sa.Column("closed_by_name", sa.String(160), nullable=True),
        sa.Column("created_by", sa.Integer, nullable=True),
        sa.Column("created_by_name", sa.String(160), nullable=True),
        _ts("created_at"), _ts("updated_at"),
    )
    op.create_index("ix_training_plans_employee_id", "training_plans", ["employee_id"])
    op.create_index("ix_training_plans_candidate_id", "training_plans", ["candidate_id"])
    op.create_index("ix_training_plans_status", "training_plans", ["status"])
    op.create_index("ix_training_plans_trainer_user_id", "training_plans", ["trainer_user_id"])

    op.create_table(
        "training_interviews",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("plan_id", sa.Integer, sa.ForeignKey("training_plans.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False, server_default="re_interview"),
        sa.Column("invite_token", sa.String(128), nullable=True),
        sa.Column("schedule_id", sa.String(64), nullable=True),
        sa.Column("template_job_id", sa.String(128), nullable=True),
        sa.Column("template_title", sa.String(255), nullable=True),
        sa.Column("skills", sa.JSON, nullable=True),
        sa.Column("email", sa.String(255), nullable=True),
        sa.Column("scheduled_at", sa.String(32), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="Scheduled"),
        sa.Column("interview_record_id", sa.String(128), nullable=True),
        sa.Column("overall_score", sa.Numeric(5, 2), nullable=True),
        sa.Column("technical_score", sa.Numeric(5, 2), nullable=True),
        sa.Column("communication_score", sa.Numeric(5, 2), nullable=True),
        sa.Column("recommendation", sa.String(80), nullable=True),
        sa.Column("created_by", sa.Integer, nullable=True),
        sa.Column("created_by_name", sa.String(160), nullable=True),
        _ts("created_at"), _ts("completed_at", True),
    )
    op.create_index("ix_training_interviews_plan_id", "training_interviews", ["plan_id"])
    op.create_index("ix_training_interviews_invite_token", "training_interviews", ["invite_token"])
    op.create_index("ix_training_interviews_status", "training_interviews", ["status"])

    op.add_column("employee_tasks", sa.Column(
        "training_plan_id", sa.Integer, sa.ForeignKey("training_plans.id", ondelete="SET NULL"), nullable=True))
    op.add_column("employee_tasks", sa.Column("skill", sa.String(120), nullable=True))
    op.create_index("ix_employee_tasks_training_plan_id", "employee_tasks", ["training_plan_id"])

    op.add_column("candidates", sa.Column("details_confirmed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("candidates", sa.Column("details_confirmed_by", sa.Integer, nullable=True))

    op.create_table(
        "candidate_merges",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("kept_candidate_id", sa.Integer, nullable=False),
        sa.Column("dropped_candidate_id", sa.Integer, nullable=False),
        sa.Column("dropped_snapshot", sa.JSON, nullable=True),
        sa.Column("moved", sa.JSON, nullable=True),
        sa.Column("reason", sa.String(500), nullable=True),
        sa.Column("merged_by", sa.Integer, nullable=True),
        sa.Column("merged_by_name", sa.String(160), nullable=True),
        _ts("created_at"),
    )
    op.create_index("ix_candidate_merges_kept_candidate_id", "candidate_merges", ["kept_candidate_id"])


def downgrade() -> None:
    op.drop_table("candidate_merges")
    op.drop_column("candidates", "details_confirmed_by")
    op.drop_column("candidates", "details_confirmed_at")
    op.drop_index("ix_employee_tasks_training_plan_id", table_name="employee_tasks")
    op.drop_column("employee_tasks", "skill")
    op.drop_column("employee_tasks", "training_plan_id")
    op.drop_table("training_interviews")
    op.drop_table("training_plans")
