"""Modules open in order — or all at once — decided per training (24 Dec 2026).

User ask (screenshot of a trainee's V&V course: Doors and Robo_Frame_Python locked
"Opens when the module before is finished"): the person who gives the training decides
whether the trainee must finish one module before the next opens.

Adds `training_assignments.in_order` (TRUE = today's rule, every existing training
keeps it). FALSE = every module of the training is open at once; the files inside a
module still open one by one, each after its test. Nothing else changes.

Revision ID: 0183
Revises: 0182
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0183"
down_revision = "0182"
branch_labels = None
depends_on = None


def upgrade() -> None:
    cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("training_assignments")}
    if "in_order" not in cols:
        op.add_column("training_assignments",
                      sa.Column("in_order", sa.Boolean, nullable=False, server_default=sa.true()))


def downgrade() -> None:
    op.drop_column("training_assignments", "in_order")
