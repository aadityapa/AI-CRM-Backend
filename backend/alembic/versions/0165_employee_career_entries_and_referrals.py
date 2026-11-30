"""Employee-entered career history + refer-a-friend (27 Nov 2026).

* `employee_career_entries` — projects / jobs the employee adds about themselves
  in My Workspace (Admin / CEO may correct or remove any of them).
* `employee_referrals`      — the candidate an employee referred, the position
  (optional) and the candidacy it created.

Downgrade drops both tables.

Revision ID: 0165
Revises: 0164
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0165"
down_revision = "0164"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if not insp.has_table("employee_career_entries"):
        op.create_table(
            "employee_career_entries",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("employee_id", sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"),
                      nullable=False, index=True),
            sa.Column("kind", sa.String(24), nullable=False, server_default="project"),
            sa.Column("title", sa.String(200), nullable=False),
            sa.Column("organisation", sa.String(200), nullable=True),
            sa.Column("role", sa.String(160), nullable=True),
            sa.Column("location", sa.String(120), nullable=True),
            sa.Column("start_date", sa.Date, nullable=True),
            sa.Column("end_date", sa.Date, nullable=True),
            sa.Column("is_current", sa.Boolean, nullable=False, server_default=sa.false()),
            sa.Column("description", sa.Text, nullable=True),
            sa.Column("skills", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
            sa.Column("added_by_user_id", sa.Integer,
                      sa.ForeignKey("registration_data.id", ondelete="SET NULL"), nullable=True),
            sa.Column("added_by_name", sa.String(160), nullable=True),
            sa.Column("updated_by_name", sa.String(160), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
    if not insp.has_table("employee_referrals"):
        op.create_table(
            "employee_referrals",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("employee_id", sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"),
                      nullable=False, index=True),
            sa.Column("candidate_id", sa.Integer, sa.ForeignKey("candidates.id", ondelete="CASCADE"),
                      nullable=False, index=True),
            sa.Column("requirement_id", sa.Integer, sa.ForeignKey("requirements.id", ondelete="SET NULL"),
                      nullable=True),
            sa.Column("profile_id", sa.Integer, sa.ForeignKey("candidate_profiles.id", ondelete="SET NULL"),
                      nullable=True),
            sa.Column("resume_id", sa.Integer, sa.ForeignKey("resumes.id", ondelete="SET NULL"), nullable=True),
            sa.Column("friend_name", sa.String(200), nullable=False),
            sa.Column("friend_email", sa.String(255), nullable=True),
            sa.Column("friend_phone", sa.String(32), nullable=True),
            sa.Column("note", sa.Text, nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("employee_id", "candidate_id", "requirement_id", name="uq_employee_referral"),
        )


def downgrade() -> None:
    op.drop_table("employee_referrals")
    op.drop_table("employee_career_entries")
