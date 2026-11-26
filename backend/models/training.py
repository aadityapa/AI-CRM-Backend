"""Training plans, training AI interviews and candidate merges (25 Nov 2026).

User ask: "Interview readiness — approach → train → re-interview", and "if RMG
wants to take a bench employee's AI interview based on his training plan they can
take it from there". Plus the Talent Pool duplicate merge.

* `training_plans`       — who is trained (a bench / deployed employee, or a
                           candidate from Interview readiness), on which skills
                           (current → target level), by when, who trains them,
                           the score before training and the outcome.
* `training_interviews`  — an AI interview scheduled FROM a plan (practice or
                           the re-interview), on the plan's skills, to the
                           person's email. The score is read back from the
                           interview report (`auth_db.interview_record_scores`).
* `candidate_merges`     — one row per duplicate merged into another record
                           (what the dropped record held), for the audit trail.

Training TASKS are ordinary `employee_tasks` rows with `training_plan_id` + `skill`
(the employee already sees them in My Workspace). User ids carry no FK; names are
snapshotted.
"""
from __future__ import annotations

import sqlalchemy as sa

from models.base import Base


class TrainingPlan(Base):
    __tablename__ = "training_plans"

    id = sa.Column(sa.Integer, primary_key=True)
    employee_id = sa.Column(sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"), nullable=True, index=True)
    candidate_id = sa.Column(sa.Integer, sa.ForeignKey("candidates.id", ondelete="CASCADE"), nullable=True, index=True)
    title = sa.Column(sa.String(200), nullable=False)
    #: [{"name", "current": 1-5|null, "target": 1-5}]
    skills = sa.Column(sa.JSON, nullable=False)
    target_date = sa.Column(sa.Date, nullable=True)
    #: Active · Interview_due · Passed · Not_yet · Closed
    status = sa.Column(sa.String(20), nullable=False, server_default="Active", index=True)
    requirement_id = sa.Column(sa.Integer, sa.ForeignKey("requirements.id", ondelete="SET NULL"), nullable=True)
    trainer_user_id = sa.Column(sa.Integer, nullable=True, index=True)
    trainer_name = sa.Column(sa.String(160), nullable=True)
    #: readiness · bench · skill_gap · manual
    source = sa.Column(sa.String(20), nullable=False, server_default="manual")
    notes = sa.Column(sa.Text, nullable=True)
    baseline_score = sa.Column(sa.Numeric(5, 2), nullable=True)
    baseline_label = sa.Column(sa.String(200), nullable=True)
    outcome_note = sa.Column(sa.Text, nullable=True)
    closed_at = sa.Column(sa.DateTime(timezone=True), nullable=True)
    closed_by_name = sa.Column(sa.String(160), nullable=True)
    created_by = sa.Column(sa.Integer, nullable=True)
    created_by_name = sa.Column(sa.String(160), nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
    updated_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


class TrainingInterview(Base):
    __tablename__ = "training_interviews"

    id = sa.Column(sa.Integer, primary_key=True)
    plan_id = sa.Column(sa.Integer, sa.ForeignKey("training_plans.id", ondelete="CASCADE"), nullable=False, index=True)
    #: practice · re_interview
    kind = sa.Column(sa.String(16), nullable=False, server_default="re_interview")
    invite_token = sa.Column(sa.String(128), nullable=True, index=True)
    schedule_id = sa.Column(sa.String(64), nullable=True)
    template_job_id = sa.Column(sa.String(128), nullable=True)
    template_title = sa.Column(sa.String(255), nullable=True)
    skills = sa.Column(sa.JSON, nullable=True)
    email = sa.Column(sa.String(255), nullable=True)
    scheduled_at = sa.Column(sa.String(32), nullable=True)            # IST wall clock as typed
    #: Scheduled · Completed · Not_attempted · Cancelled
    status = sa.Column(sa.String(16), nullable=False, server_default="Scheduled", index=True)
    interview_record_id = sa.Column(sa.String(128), nullable=True)
    overall_score = sa.Column(sa.Numeric(5, 2), nullable=True)
    technical_score = sa.Column(sa.Numeric(5, 2), nullable=True)
    communication_score = sa.Column(sa.Numeric(5, 2), nullable=True)
    recommendation = sa.Column(sa.String(80), nullable=True)
    created_by = sa.Column(sa.Integer, nullable=True)
    created_by_name = sa.Column(sa.String(160), nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
    completed_at = sa.Column(sa.DateTime(timezone=True), nullable=True)


class CandidateMerge(Base):
    __tablename__ = "candidate_merges"

    id = sa.Column(sa.Integer, primary_key=True)
    kept_candidate_id = sa.Column(sa.Integer, nullable=False, index=True)
    dropped_candidate_id = sa.Column(sa.Integer, nullable=False)
    dropped_snapshot = sa.Column(sa.JSON, nullable=True)
    moved = sa.Column(sa.JSON, nullable=True)                         # table -> rows moved
    reason = sa.Column(sa.String(500), nullable=True)
    merged_by = sa.Column(sa.Integer, nullable=True)
    merged_by_name = sa.Column(sa.String(160), nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
