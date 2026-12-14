"""Rename the leave type "Additional Leaves" to "Unapproved Absence" (11 Dec 2026).

User ask: the trainees' no-limit, unpaid leave reads "Unapproved Absence" (shown in red)
so people think before applying. A database that ran 0176 before the rename has the
old name; this renames it (unless a type called "Unapproved Absence" already exists)
and the seeded policy's description. Downgrade puts the old name back.

Revision ID: 0177
Revises: 0176
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0177"
down_revision = "0176"
branch_labels = None
depends_on = None

OLD = "Additional Leaves"
NEW = "Unapproved Absence"


def _rename(old: str, new: str) -> None:
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT 1 FROM leave_policy_types WHERE lower(name) = lower(:n)"), {"n": new}).first():
        print(f"[0177] a leave type called '{new}' already exists — nothing renamed")
        return
    n = bind.execute(sa.text("UPDATE leave_policy_types SET name = :new WHERE lower(name) = lower(:old)"),
                     {"new": new, "old": old}).rowcount
    bind.execute(sa.text(
        "UPDATE company_leave_policies SET description = REPLACE(description, :o1, :n1) WHERE description LIKE :pat"),
        {"o1": "Additional Leaves have no limit and are unpaid", "n1": "Unapproved Absence has no limit and is unpaid",
         "pat": "%" + "Additional Leaves have no limit" + "%"})
    print(f"[0177] renamed {n} leave type(s) '{old}' -> '{new}'")


def upgrade() -> None:
    _rename(OLD, NEW)


def downgrade() -> None:
    _rename(NEW, OLD)
