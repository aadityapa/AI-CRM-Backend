"""Company leave policies, the RM → HR leave flow, mentors (11 Dec 2026).

* `company_leave_policies` + `company_leave_rules` — HR's leave policies, applied to
  an employee / designation / department / every trainee / an employment type.
* `leave_applications` gains the reporting-manager and HR decisions
  (`rm_employee_id`, `rm_decision` … `hr_decision` …), `approval_mode`,
  `company_policy_id`, `is_paid`, `half_day_part`.
* `employee_mentors` + `mentor_checkins` — a mentor per person and their weekly
  check-in (note + 1–5 rating).
* Seeds the leave types "Leave" and "Unapproved Absence" (when missing) and the policy
  **"Trainees & Interns"** (when no policy of that name exists): applied to every
  trainee and to employment type Intern; "Leave" = 1 paid day credited each month,
  at most 1 a month, lapses at 31 December (no carry forward); "Unapproved Absence"
  (first named "Additional Leaves", renamed the same day — see 0177) = no limit, unpaid. HR can change all of it on the Leave page.

Revision ID: 0176
Revises: 0175
"""
from __future__ import annotations

import json
from datetime import date

import sqlalchemy as sa
from alembic import op

revision = "0176"
down_revision = "0175"
branch_labels = None
depends_on = None

_APP_COLS = (
    ("company_policy_id", sa.Integer),
    ("approval_mode", lambda: sa.String(8)),
    ("rm_employee_id", sa.Integer),
    ("rm_decision", lambda: sa.String(12)),
    ("rm_decided_at", lambda: sa.DateTime(timezone=True)),
    ("rm_decided_by", sa.Integer),
    ("rm_note", sa.Text),
    ("hr_decision", lambda: sa.String(12)),
    ("hr_decided_at", lambda: sa.DateTime(timezone=True)),
    ("hr_decided_by", sa.Integer),
    ("hr_note", sa.Text),
    ("is_paid", sa.Boolean),
    ("half_day_part", lambda: sa.String(12)),
)


def _type(t):
    return t() if callable(t) and not isinstance(t, type) else t


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "company_leave_policies" not in tables:
        op.create_table(
            "company_leave_policies",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("name", sa.String(120), nullable=False, unique=True),
            sa.Column("description", sa.Text, nullable=True),
            sa.Column("targets", sa.JSON, nullable=True),
            sa.Column("is_default", sa.Boolean, nullable=False, server_default=sa.false()),
            sa.Column("approval_mode", sa.String(8), nullable=False, server_default="any"),
            sa.Column("count_weekends", sa.Boolean, nullable=False, server_default=sa.false()),
            sa.Column("effective_from", sa.Date, nullable=True),
            sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.true()),
            sa.Column("created_by", sa.Integer, nullable=True),
            sa.Column("updated_by_name", sa.String(160), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
    if "company_leave_rules" not in tables:
        op.create_table(
            "company_leave_rules",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("policy_id", sa.Integer,
                      sa.ForeignKey("company_leave_policies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("leave_type_id", sa.Integer, sa.ForeignKey("leave_policy_types.id"), nullable=False),
            sa.Column("sort_order", sa.Integer, nullable=False, server_default="0"),
            sa.Column("unlimited", sa.Boolean, nullable=False, server_default=sa.false()),
            sa.Column("credit_frequency", sa.String(12), nullable=False, server_default="monthly"),
            sa.Column("credit_amount", sa.Numeric(5, 2), nullable=False, server_default="0"),
            sa.Column("max_per_month", sa.Numeric(5, 2), nullable=True),
            sa.Column("max_balance", sa.Numeric(6, 2), nullable=True),
            sa.Column("year_end", sa.String(12), nullable=False, server_default="lapse"),
            sa.Column("carry_max", sa.Numeric(5, 2), nullable=True),
            sa.Column("is_paid", sa.Boolean, nullable=False, server_default=sa.true()),
            sa.Column("allow_half_day", sa.Boolean, nullable=False, server_default=sa.true()),
            sa.Column("note", sa.String(255), nullable=True),
            sa.UniqueConstraint("policy_id", "leave_type_id", name="uq_company_leave_rule"),
        )
        op.create_index("ix_company_leave_rules_policy_id", "company_leave_rules", ["policy_id"])
    if "employee_mentors" not in tables:
        op.create_table(
            "employee_mentors",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("employee_id", sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"),
                      nullable=False),
            sa.Column("mentor_employee_id", sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"),
                      nullable=False),
            sa.Column("note", sa.String(500), nullable=True),
            sa.Column("assigned_by", sa.Integer, nullable=True),
            sa.Column("assigned_by_name", sa.String(160), nullable=True),
            sa.Column("started_at", sa.Date, nullable=False, server_default=sa.func.current_date()),
            sa.Column("ended_at", sa.Date, nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_employee_mentors_employee_id", "employee_mentors", ["employee_id"])
        op.create_index("ix_employee_mentors_mentor_employee_id", "employee_mentors", ["mentor_employee_id"])
    if "mentor_checkins" not in tables:
        op.create_table(
            "mentor_checkins",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("employee_id", sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"),
                      nullable=False),
            sa.Column("mentor_employee_id", sa.Integer, sa.ForeignKey("employees.id", ondelete="SET NULL"),
                      nullable=True),
            sa.Column("week_start", sa.Date, nullable=False),
            sa.Column("rating", sa.Integer, nullable=False),
            sa.Column("went_well", sa.Text, nullable=True),
            sa.Column("to_improve", sa.Text, nullable=True),
            sa.Column("next_goal", sa.Text, nullable=True),
            sa.Column("written_by", sa.Integer, nullable=True),
            sa.Column("written_by_name", sa.String(160), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("employee_id", "week_start", name="uq_mentor_checkin_week"),
        )
        op.create_index("ix_mentor_checkins_employee_id", "mentor_checkins", ["employee_id"])

    have = {c["name"] for c in insp.get_columns("leave_applications")}
    for name, typ in _APP_COLS:
        if name not in have:
            op.add_column("leave_applications", sa.Column(name, _type(typ), nullable=True))
    if "company_policy_id" not in have:
        op.create_index("ix_leave_applications_company_policy_id", "leave_applications", ["company_policy_id"])
    if "rm_employee_id" not in have:
        op.create_index("ix_leave_applications_rm_employee_id", "leave_applications", ["rm_employee_id"])

    _seed(bind)


def _type_id(bind, name: str) -> int:
    row = bind.execute(sa.text("SELECT id FROM leave_policy_types WHERE lower(name) = lower(:n)"),
                       {"n": name}).first()
    if row:
        return int(row[0])
    bind.execute(sa.text("INSERT INTO leave_policy_types (name) VALUES (:n)"), {"n": name})
    return int(bind.execute(sa.text("SELECT id FROM leave_policy_types WHERE name = :n"), {"n": name}).first()[0])


def _seed(bind) -> None:
    name = "Trainees & Interns"
    if bind.execute(sa.text("SELECT id FROM company_leave_policies WHERE name = :n"), {"n": name}).first():
        return
    leave_id = _type_id(bind, "Leave")
    extra_id = _type_id(bind, "Unapproved Absence")
    targets = json.dumps([{"kind": "trainee", "value": ""}, {"kind": "employment_type", "value": "Intern"}])
    today = date.today()
    bind.execute(sa.text(
        "INSERT INTO company_leave_policies (name, description, targets, is_default, approval_mode, "
        "count_weekends, effective_from, is_active, updated_by_name) "
        "VALUES (:n, :d, :t, :f, 'any', :f, :ef, :tr, 'Orbit setup')"),
        {"n": name, "t": targets, "f": False, "tr": True, "ef": date(today.year, today.month, 1),
         "d": "1 paid Leave each month (at most 1 a month), lapses at the end of December — no carry "
              "forward. Unapproved Absence has no limit and is unpaid."})
    pid = int(bind.execute(sa.text("SELECT id FROM company_leave_policies WHERE name = :n"), {"n": name}).first()[0])
    rows = (
        {"t": leave_id, "o": 1, "u": False, "fq": "monthly", "a": 1, "m": 1, "ye": "lapse", "p": True,
         "note": "1 paid leave a month; whatever is left lapses on 31 December."},
        {"t": extra_id, "o": 2, "u": True, "fq": "none", "a": 0, "m": None, "ye": "lapse", "p": False,
         "note": "No limit — taken beyond the monthly Leave, unpaid."},
    )
    for r in rows:
        bind.execute(sa.text(
            "INSERT INTO company_leave_rules (policy_id, leave_type_id, sort_order, unlimited, credit_frequency, "
            "credit_amount, max_per_month, year_end, is_paid, allow_half_day, note) "
            "VALUES (:pid, :t, :o, :u, :fq, :a, :m, :ye, :p, :hd, :note)"),
            {"pid": pid, "hd": True, **r})
    print(f"[0176] seeded policy '{name}' (Leave + Unapproved Absence)")


def downgrade() -> None:
    for name, _ in _APP_COLS:
        try:
            op.drop_column("leave_applications", name)
        except Exception:  # noqa: BLE001
            pass
    for t in ("mentor_checkins", "employee_mentors", "company_leave_rules", "company_leave_policies"):
        op.drop_table(t)
