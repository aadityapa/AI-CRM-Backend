"""Bench & Deployed: tasks, daily activity, the in-tool resume + the Employee role (23 Nov 2026).

User ask: RMG / GM track bench and deployed people with their whole history;
RMG gives daily tasks; every employee gets a login to log daily activity and
fill one company resume format; RMG, GM and CEO see everything.

* four tables — `employee_tasks`, `employee_daily_activity`, `employee_resumes`,
  `employee_resume_versions` (see `models/bench.py`);
* the **Employee** custom role is SEEDED (grants only `my-workspace: edit`) so
  Admin creates a login in Access Control ▸ Users, ticks "Employee" and the
  person lands on My Workspace. Skipped when a role of that name exists;
* the new `bench` tab is added (edit) to the SAVED permissions of the built-in
  RMG role and of custom roles named GM — only where a tab list was configured
  (NULL = the product's rules, which already admit them). Never lowered.

Revision ID: 0157
Revises: 0156
"""
from __future__ import annotations

import json

import sqlalchemy as sa
from alembic import op

revision = "0157"
down_revision = "0156"
branch_labels = None
depends_on = None

ROLE_NAME = "Employee"
ROLE_DESCRIPTION = ("Every Karnex employee: logs daily activity, updates the tasks RMG gives, "
                    "keeps their resume in the company format. Nothing else.")
TAB_ACCESS = {"my-workspace": "edit"}
_RANK = {"view": 1, "edit": 2, "create": 3}


def _ts():
    return sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


def upgrade() -> None:
    op.create_table(
        "employee_tasks",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("employee_id", sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("details", sa.Text, nullable=True),
        sa.Column("priority", sa.String(12), nullable=False, server_default="Medium"),
        sa.Column("due_date", sa.Date, nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="Open"),
        sa.Column("progress_note", sa.Text, nullable=True),
        sa.Column("assigned_by", sa.Integer, nullable=True),
        sa.Column("assigned_by_name", sa.String(160), nullable=True),
        sa.Column("updated_by_name", sa.String(160), nullable=True),
        sa.Column("done_at", sa.DateTime(timezone=True), nullable=True),
        _ts(),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_employee_tasks_employee_id", "employee_tasks", ["employee_id"])
    op.create_index("ix_employee_tasks_status", "employee_tasks", ["status"])

    op.create_table(
        "employee_daily_activity",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("employee_id", sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False),
        sa.Column("activity_date", sa.Date, nullable=False),
        sa.Column("hours", sa.Numeric(4, 1), nullable=True),
        sa.Column("summary", sa.Text, nullable=False),
        sa.Column("task_ids", sa.JSON, nullable=True),
        sa.Column("written_by", sa.Integer, nullable=True),
        sa.Column("written_by_name", sa.String(160), nullable=True),
        _ts(),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("employee_id", "activity_date", name="uq_employee_activity_day"),
    )
    op.create_index("ix_employee_daily_activity_employee_id", "employee_daily_activity", ["employee_id"])
    op.create_index("ix_employee_daily_activity_activity_date", "employee_daily_activity", ["activity_date"])

    op.create_table(
        "employee_resumes",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("employee_id", sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"),
                  nullable=False, unique=True),
        sa.Column("data", sa.JSON, nullable=False),
        sa.Column("updated_by", sa.Integer, nullable=True),
        sa.Column("updated_by_name", sa.String(160), nullable=True),
        _ts(),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )

    op.create_table(
        "employee_resume_versions",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("employee_id", sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False),
        sa.Column("data", sa.JSON, nullable=False),
        sa.Column("note", sa.String(300), nullable=True),
        sa.Column("saved_by", sa.Integer, nullable=True),
        sa.Column("saved_by_name", sa.String(160), nullable=True),
        sa.Column("saved_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_employee_resume_versions_employee_id", "employee_resume_versions", ["employee_id"])

    bind = op.get_bind()
    exists = bind.execute(sa.text("SELECT id FROM custom_roles WHERE lower(name) = lower(:n)"),
                          {"n": ROLE_NAME}).scalar()
    if exists is None:
        bind.execute(
            sa.text("INSERT INTO custom_roles (name, description, is_active, tab_access, field_access, "
                    "action_access, department, created_at, updated_at) "
                    "VALUES (:n, :d, :active, :tabs, :fields, :actions, :dep, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"),
            {"n": ROLE_NAME, "d": ROLE_DESCRIPTION, "active": True, "tabs": json.dumps(TAB_ACCESS),
             "fields": json.dumps({}), "actions": json.dumps([]), "dep": "other"},
        )

    # The new tab on SAVED permissions of RMG / GM (never lowered; NULL untouched).
    _grant(bind, "SELECT id, tab_access FROM roles WHERE CAST(name AS TEXT) = 'RMG'", "roles")
    _grant(bind, "SELECT id, tab_access FROM custom_roles WHERE lower(name) = 'gm'", "custom_roles")


def _grant(bind, query: str, table: str) -> None:
    try:
        rows = bind.execute(sa.text(query)).fetchall()
    except Exception:  # noqa: BLE001 — a database without the column / enum value
        return
    for rid, raw in rows:
        if raw is None:
            continue
        tabs = raw if isinstance(raw, dict) else json.loads(raw or "{}")
        if not isinstance(tabs, dict) or not tabs:
            continue
        if _RANK.get(tabs.get("bench"), 0) >= _RANK["edit"]:
            continue
        tabs["bench"] = "edit"
        bind.execute(sa.text(f"UPDATE {table} SET tab_access = :t WHERE id = :i"),
                     {"t": json.dumps(tabs), "i": rid})


def downgrade() -> None:
    op.drop_table("employee_resume_versions")
    op.drop_table("employee_resumes")
    op.drop_table("employee_daily_activity")
    op.drop_table("employee_tasks")
