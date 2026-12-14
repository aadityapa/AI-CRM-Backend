"""Company leave policies + mentors (11 Dec 2026, migration 0176).

* `company_leave_policies` — a policy HR writes once and applies to targets: an
  employee, a designation (Engineer…), a department, every trainee, or an employment
  type (Intern…) — `targets` [{kind, value}], `is_default` covers everyone else.
  `approval_mode` "any" = the reporting manager OR HR approves; "both" = the reporting
  manager first, then HR.
* `company_leave_rules` — one row per leave type inside a policy: how much is credited
  and how often, the monthly cap, the year-end rule (lapse / carry), paid or not, and
  `unlimited` (no balance kept — e.g. Trainees' "Unapproved Absence").
* `employee_mentors` — a senior who looks after one person (trainee / intern);
  `ended_at` closes it.
* `mentor_checkins` — the mentor's weekly note and 1–5 rating, one per person per week.

Balances stay where they always were: `employee_leave_balances` + the
`leave_accrual_events` ledger (credits carry the source `co:<emp>:<type>:<YYYY-MM>`).
"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.orm import relationship

from models.base import Base


class CompanyLeavePolicy(Base):
    __tablename__ = "company_leave_policies"

    id = sa.Column(sa.Integer, primary_key=True)
    name = sa.Column(sa.String(120), nullable=False, unique=True)
    description = sa.Column(sa.Text, nullable=True)
    targets = sa.Column(sa.JSON, nullable=True)          # [{kind, value}]
    is_default = sa.Column(sa.Boolean, nullable=False, server_default=sa.false())
    approval_mode = sa.Column(sa.String(8), nullable=False, server_default="any")
    count_weekends = sa.Column(sa.Boolean, nullable=False, server_default=sa.false())
    effective_from = sa.Column(sa.Date, nullable=True)
    is_active = sa.Column(sa.Boolean, nullable=False, server_default=sa.true())
    created_by = sa.Column(sa.Integer, nullable=True)
    updated_by_name = sa.Column(sa.String(160), nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)
    updated_at = sa.Column(sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)

    rules = relationship("CompanyLeaveRule", back_populates="policy", cascade="all, delete-orphan",
                         order_by="CompanyLeaveRule.sort_order")


class CompanyLeaveRule(Base):
    __tablename__ = "company_leave_rules"

    id = sa.Column(sa.Integer, primary_key=True)
    policy_id = sa.Column(sa.Integer, sa.ForeignKey("company_leave_policies.id", ondelete="CASCADE"),
                          nullable=False, index=True)
    leave_type_id = sa.Column(sa.Integer, sa.ForeignKey("leave_policy_types.id"), nullable=False)
    sort_order = sa.Column(sa.Integer, nullable=False, server_default="0")
    unlimited = sa.Column(sa.Boolean, nullable=False, server_default=sa.false())
    credit_frequency = sa.Column(sa.String(12), nullable=False, server_default="monthly")
    credit_amount = sa.Column(sa.Numeric(5, 2), nullable=False, server_default="0")
    max_per_month = sa.Column(sa.Numeric(5, 2), nullable=True)
    max_balance = sa.Column(sa.Numeric(6, 2), nullable=True)
    year_end = sa.Column(sa.String(12), nullable=False, server_default="lapse")
    carry_max = sa.Column(sa.Numeric(5, 2), nullable=True)
    is_paid = sa.Column(sa.Boolean, nullable=False, server_default=sa.true())
    allow_half_day = sa.Column(sa.Boolean, nullable=False, server_default=sa.true())
    note = sa.Column(sa.String(255), nullable=True)
    __table_args__ = (sa.UniqueConstraint("policy_id", "leave_type_id", name="uq_company_leave_rule"),)

    policy = relationship("CompanyLeavePolicy", back_populates="rules")
    leave_type = relationship("LeavePolicyType")


class EmployeeMentor(Base):
    __tablename__ = "employee_mentors"

    id = sa.Column(sa.Integer, primary_key=True)
    employee_id = sa.Column(sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"),
                            nullable=False, index=True)
    mentor_employee_id = sa.Column(sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"),
                                   nullable=False, index=True)
    note = sa.Column(sa.String(500), nullable=True)
    assigned_by = sa.Column(sa.Integer, nullable=True)
    assigned_by_name = sa.Column(sa.String(160), nullable=True)
    started_at = sa.Column(sa.Date, nullable=False, server_default=sa.func.current_date())
    ended_at = sa.Column(sa.Date, nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)


class MentorCheckin(Base):
    __tablename__ = "mentor_checkins"

    id = sa.Column(sa.Integer, primary_key=True)
    employee_id = sa.Column(sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"),
                            nullable=False, index=True)
    mentor_employee_id = sa.Column(sa.Integer, sa.ForeignKey("employees.id", ondelete="SET NULL"),
                                   nullable=True)
    week_start = sa.Column(sa.Date, nullable=False)       # the Monday of the week
    rating = sa.Column(sa.Integer, nullable=False)        # 1–5
    went_well = sa.Column(sa.Text, nullable=True)
    to_improve = sa.Column(sa.Text, nullable=True)
    next_goal = sa.Column(sa.Text, nullable=True)
    written_by = sa.Column(sa.Integer, nullable=True)
    written_by_name = sa.Column(sa.String(160), nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)
    updated_at = sa.Column(sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)
    __table_args__ = (sa.UniqueConstraint("employee_id", "week_start", name="uq_mentor_checkin_week"),)


class CompanyHoliday(Base):
    """Karnex's own holiday calendar for its employees (11 Dec 2026, migration 0178).

    Kept apart from `holidays` on purpose: a `holidays` row with no customer is read by
    every CUSTOMER timesheet and billing rule, so the office calendar must not live
    there. `locations` = the office cities a regional holiday applies to (empty = every
    office). An optional holiday is listed but never taken off a leave request.
    """
    __tablename__ = "company_holidays"

    id = sa.Column(sa.Integer, primary_key=True)
    holiday_date = sa.Column(sa.Date, nullable=False, index=True)
    year = sa.Column(sa.Integer, nullable=False, index=True)
    name = sa.Column(sa.String(120), nullable=False)
    kind = sa.Column(sa.String(16), nullable=False, server_default="National")   # National | Festival | Regional
    optional = sa.Column(sa.Boolean, nullable=False, server_default=sa.false())
    locations = sa.Column(sa.JSON, nullable=True)        # ["Pune", "Bangalore"]; empty = every office
    note = sa.Column(sa.String(255), nullable=True)
    is_active = sa.Column(sa.Boolean, nullable=False, server_default=sa.true())
    created_by_name = sa.Column(sa.String(160), nullable=True)
    updated_by_name = sa.Column(sa.String(160), nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)
    updated_at = sa.Column(sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)
    __table_args__ = (sa.UniqueConstraint("holiday_date", "name", name="uq_company_holiday_day_name"),)
