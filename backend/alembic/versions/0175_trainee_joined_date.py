"""Trainee joined date on employees (9 Dec 2026).

`employees.trainee_joined_date` — for trainees (designation Trainee or
employment type Intern): the day they joined as a trainee. `date_of_joining`
stays the full-time joining date. Bench & Deployed counts the bench from the
earlier of the two. Nothing is backfilled.

Revision ID: 0175
Revises: 0174
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0175"
down_revision = "0174"
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "trainee_joined_date" not in {c["name"] for c in insp.get_columns("employees")}:
        op.add_column("employees", sa.Column("trainee_joined_date", sa.Date, nullable=True))


def downgrade() -> None:
    op.drop_column("employees", "trainee_joined_date")
