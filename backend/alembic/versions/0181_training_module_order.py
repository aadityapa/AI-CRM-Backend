"""Module order set by Admin / RMG (21 Dec 2026).

User ask: "in Admin, change the order of a course's modules as needed, then assign
to the trainee; the trainee sees the changed order in his login". A trainee's order
already lives on `training_progress.position` (one row per module given); the assign
dialog now sends the modules in the order picked, and RMG / the manager can reorder a
training already given (started modules stay where they are).

This migration adds the COURSE's own default order: `training_courses.custom_order`
TRUE = an Admin / RMG fixed the order by hand, so a OneDrive sync no longer resets
`training_modules.position` from the folder numbers (new folders go to the end).
`order_set_by_name` / `order_set_at` say who and when. Nothing existing changes.

Revision ID: 0181
Revises: 0180
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0181"
down_revision = "0180"
branch_labels = None
depends_on = None

_COLS = (
    ("custom_order", lambda: sa.Column("custom_order", sa.Boolean, nullable=False, server_default=sa.false())),
    ("order_set_by_name", lambda: sa.Column("order_set_by_name", sa.String(160), nullable=True)),
    ("order_set_at", lambda: sa.Column("order_set_at", sa.DateTime(timezone=True), nullable=True)),
)


def upgrade() -> None:
    have = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("training_courses")}
    for name, make in _COLS:
        if name not in have:
            op.add_column("training_courses", make())


def downgrade() -> None:
    have = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("training_courses")}
    for name, _ in reversed(_COLS):
        if name in have:
            op.drop_column("training_courses", name)
