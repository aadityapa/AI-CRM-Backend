"""Bench & Deployed — tasks, daily activity and the in-tool resume (23 Nov 2026).

User ask: RMG / GM track every bench and deployed person with their whole
history; RMG assigns daily tasks; every employee gets a login (Access Control ▸
Users, role "Employee") to log their daily activity and keep their resume in
ONE company format; RMG, GM and CEO see all of it.

* `employee_tasks`          — a task RMG / GM give one person (title, due date,
                              priority); the person moves it Open → In progress
                              → Done with a progress note.
* `employee_daily_activity` — ONE entry per person per day (hours + what they
                              did), written by the person.
* `employee_resumes`        — the structured resume (one per person); the Word /
                              PDF file is rendered from it on download.
* `employee_resume_versions`— every save of a resume (who · when · the data),
                              newest kept (`services.employee_resume.MAX_VERSIONS`).

User ids are plain integers with no FK (like the other logs) so history outlives
a deleted login; the names are snapshotted.
"""
from __future__ import annotations

import sqlalchemy as sa

from models.base import Base


class EmployeeTask(Base):
    __tablename__ = "employee_tasks"

    id = sa.Column(sa.Integer, primary_key=True)
    employee_id = sa.Column(sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"),
                            nullable=False, index=True)
    title = sa.Column(sa.String(200), nullable=False)
    details = sa.Column(sa.Text, nullable=True)
    priority = sa.Column(sa.String(12), nullable=False, server_default="Medium")
    due_date = sa.Column(sa.Date, nullable=True)
    status = sa.Column(sa.String(16), nullable=False, server_default="Open", index=True)
    progress_note = sa.Column(sa.Text, nullable=True)
    assigned_by = sa.Column(sa.Integer, nullable=True)
    assigned_by_name = sa.Column(sa.String(160), nullable=True)
    updated_by_name = sa.Column(sa.String(160), nullable=True)
    done_at = sa.Column(sa.DateTime(timezone=True), nullable=True)
    #: A training task (0160): the plan it belongs to and the skill it trains.
    training_plan_id = sa.Column(sa.Integer, sa.ForeignKey("training_plans.id", ondelete="SET NULL"),
                                 nullable=True, index=True)
    skill = sa.Column(sa.String(120), nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
    updated_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


class EmployeeDailyActivity(Base):
    __tablename__ = "employee_daily_activity"
    __table_args__ = (sa.UniqueConstraint("employee_id", "activity_date", name="uq_employee_activity_day"),)

    id = sa.Column(sa.Integer, primary_key=True)
    employee_id = sa.Column(sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"),
                            nullable=False, index=True)
    activity_date = sa.Column(sa.Date, nullable=False, index=True)
    hours = sa.Column(sa.Numeric(4, 1), nullable=True)
    summary = sa.Column(sa.Text, nullable=False)
    task_ids = sa.Column(sa.JSON, nullable=True)          # tasks worked on that day
    written_by = sa.Column(sa.Integer, nullable=True)
    written_by_name = sa.Column(sa.String(160), nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
    updated_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


class EmployeeResume(Base):
    __tablename__ = "employee_resumes"

    id = sa.Column(sa.Integer, primary_key=True)
    employee_id = sa.Column(sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"),
                            nullable=False, unique=True)
    data = sa.Column(sa.JSON, nullable=False)
    updated_by = sa.Column(sa.Integer, nullable=True)
    updated_by_name = sa.Column(sa.String(160), nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
    updated_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


class BenchGroup(Base):
    """A group RMG / GM file people under so they leave (or stay in, with a
    label) the billable bench pool — "Management & leadership", "Internal staff",
    "Not deployable now", "Trainees" … (24 Nov 2026). `counts_as_bench` decides
    whether a member still counts on the Bench tab. `key` names the seeded
    groups the suggestions point at."""
    __tablename__ = "bench_groups"

    id = sa.Column(sa.Integer, primary_key=True)
    key = sa.Column(sa.String(40), nullable=True, unique=True)
    name = sa.Column(sa.String(80), nullable=False, unique=True)
    description = sa.Column(sa.String(300), nullable=True)
    color = sa.Column(sa.String(20), nullable=False, server_default="slate")
    counts_as_bench = sa.Column(sa.Boolean, nullable=False, server_default=sa.false())
    sort_order = sa.Column(sa.Integer, nullable=False, server_default="0")
    created_by = sa.Column(sa.Integer, nullable=True)
    created_by_name = sa.Column(sa.String(160), nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
    updated_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


class BenchGroupMember(Base):
    """One person's group (at most one). Deleting the person or the group
    removes the row — the person is simply back in the bench pool."""
    __tablename__ = "bench_group_members"

    id = sa.Column(sa.Integer, primary_key=True)
    employee_id = sa.Column(sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"),
                            nullable=False, unique=True)
    group_id = sa.Column(sa.Integer, sa.ForeignKey("bench_groups.id", ondelete="CASCADE"),
                         nullable=False, index=True)
    note = sa.Column(sa.String(500), nullable=True)
    set_by = sa.Column(sa.Integer, nullable=True)
    set_by_name = sa.Column(sa.String(160), nullable=True)
    set_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


class TalentGroup(Base):
    """A named shortlist in the Talent Pool (24 Nov 2026) — "Embedded C · Pune",
    "AUTOSAR for C-2026-00090" … with the skills it is about (must / nice) and,
    optionally, the position it is for. Shared by everyone who opens the pool."""
    __tablename__ = "talent_groups"

    id = sa.Column(sa.Integer, primary_key=True)
    name = sa.Column(sa.String(120), nullable=False)
    description = sa.Column(sa.Text, nullable=True)
    color = sa.Column(sa.String(20), nullable=False, server_default="teal")
    requirement_id = sa.Column(sa.Integer, sa.ForeignKey("requirements.id", ondelete="SET NULL"),
                               nullable=True, index=True)
    skills = sa.Column(sa.JSON, nullable=True)            # [{"name": "AUTOSAR", "must": true}]
    created_by = sa.Column(sa.Integer, nullable=True)
    created_by_name = sa.Column(sa.String(160), nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
    updated_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


class TalentGroupMember(Base):
    __tablename__ = "talent_group_members"
    __table_args__ = (sa.UniqueConstraint("group_id", "candidate_id", name="uq_talent_group_member"),)

    id = sa.Column(sa.Integer, primary_key=True)
    group_id = sa.Column(sa.Integer, sa.ForeignKey("talent_groups.id", ondelete="CASCADE"),
                         nullable=False, index=True)
    candidate_id = sa.Column(sa.Integer, sa.ForeignKey("candidates.id", ondelete="CASCADE"),
                             nullable=False, index=True)
    note = sa.Column(sa.String(500), nullable=True)
    added_by = sa.Column(sa.Integer, nullable=True)
    added_by_name = sa.Column(sa.String(160), nullable=True)
    added_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


class EmployeeResumeVersion(Base):
    __tablename__ = "employee_resume_versions"

    id = sa.Column(sa.Integer, primary_key=True)
    employee_id = sa.Column(sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"),
                            nullable=False, index=True)
    data = sa.Column(sa.JSON, nullable=False)
    note = sa.Column(sa.String(300), nullable=True)
    saved_by = sa.Column(sa.Integer, nullable=True)
    saved_by_name = sa.Column(sa.String(160), nullable=True)
    saved_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
