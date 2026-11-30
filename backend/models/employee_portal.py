"""What an employee adds about themselves in My Workspace (27 Nov 2026).

* `employee_career_entries` — the person's OWN work history: projects and jobs
  before (or beside) Karnex, typed by the employee. Karnex projects stay in
  `employee_project_history` (system-made); these never touch billing.
  Admin / CEO may correct or remove any entry; the employee only their own.
* `employee_referrals`      — "refer a friend": the candidate record the
  referral created (and the candidacy, when a position was picked), who
  referred them and when. The employee sees the plain-words status only.
"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from models.base import USERS_FK, Base

CAREER_KINDS = ("project", "employment", "education", "certification")


class EmployeeCareerEntry(Base):
    __tablename__ = "employee_career_entries"

    id = sa.Column(sa.Integer, primary_key=True)
    employee_id = sa.Column(sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"),
                            nullable=False, index=True)
    kind = sa.Column(sa.String(24), nullable=False, server_default="project")
    title = sa.Column(sa.String(200), nullable=False)
    organisation = sa.Column(sa.String(200), nullable=True)
    role = sa.Column(sa.String(160), nullable=True)
    location = sa.Column(sa.String(120), nullable=True)
    start_date = sa.Column(sa.Date, nullable=True)
    end_date = sa.Column(sa.Date, nullable=True)
    is_current = sa.Column(sa.Boolean, nullable=False, server_default=sa.false())
    description = sa.Column(sa.Text, nullable=True)
    skills = sa.Column(JSONB, nullable=True)          # ["AUTOSAR", "C"]
    added_by_user_id = sa.Column(sa.Integer, sa.ForeignKey(USERS_FK, ondelete="SET NULL"), nullable=True)
    added_by_name = sa.Column(sa.String(160), nullable=True)
    updated_by_name = sa.Column(sa.String(160), nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
    updated_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


class EmployeeReferral(Base):
    __tablename__ = "employee_referrals"

    id = sa.Column(sa.Integer, primary_key=True)
    employee_id = sa.Column(sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"),
                            nullable=False, index=True)
    candidate_id = sa.Column(sa.Integer, sa.ForeignKey("candidates.id", ondelete="CASCADE"),
                             nullable=False, index=True)
    requirement_id = sa.Column(sa.Integer, sa.ForeignKey("requirements.id", ondelete="SET NULL"), nullable=True)
    profile_id = sa.Column(sa.Integer, sa.ForeignKey("candidate_profiles.id", ondelete="SET NULL"), nullable=True)
    resume_id = sa.Column(sa.Integer, sa.ForeignKey("resumes.id", ondelete="SET NULL"), nullable=True)
    friend_name = sa.Column(sa.String(200), nullable=False)
    friend_email = sa.Column(sa.String(255), nullable=True)
    friend_phone = sa.Column(sa.String(32), nullable=True)
    note = sa.Column(sa.Text, nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())

    __table_args__ = (sa.UniqueConstraint("employee_id", "candidate_id", "requirement_id",
                                          name="uq_employee_referral"),)
