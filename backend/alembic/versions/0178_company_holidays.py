"""Karnex holiday calendar for employees (11 Dec 2026).

User ask: HR uploads / keeps the company holiday calendar on the Leave Desk and every
employee sees it on their Leave tab. A new table `company_holidays`, apart from
`holidays`: a `holidays` row with no customer is read by every customer timesheet and
billing rule, so Karnex's office calendar must not go there.

Leave already skipped the company-wide (no customer, no branch) `holidays` rows when
counting leave days; those rows are COPIED here (this year and later) so nothing an
employee sees changes on deploy. The originals stay where they are.

Revision ID: 0178
Revises: 0177
"""
from __future__ import annotations

from datetime import date

import sqlalchemy as sa
from alembic import op

revision = "0178"
down_revision = "0177"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "company_holidays",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("holiday_date", sa.Date, nullable=False),
        sa.Column("year", sa.Integer, nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False, server_default="National"),
        sa.Column("optional", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("locations", sa.JSON, nullable=True),
        sa.Column("note", sa.String(255), nullable=True),
        sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("created_by_name", sa.String(160), nullable=True),
        sa.Column("updated_by_name", sa.String(160), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("holiday_date", "name", name="uq_company_holiday_day_name"),
    )
    op.create_index("ix_company_holidays_holiday_date", "company_holidays", ["holiday_date"])
    op.create_index("ix_company_holidays_year", "company_holidays", ["year"])

    bind = op.get_bind()
    rows = bind.execute(sa.text(
        "SELECT holiday_date, name, holiday_type, observance FROM holidays "
        "WHERE customer_id IS NULL AND branch_id IS NULL AND is_active = :t "
        "AND holiday_date >= :since ORDER BY holiday_date"),
        {"t": True, "since": date(date.today().year, 1, 1)}).fetchall()
    seen: set[tuple] = set()
    n = 0
    for d, name, htype, obs in rows:
        key = (str(d), (name or "").strip().lower())
        if not name or key in seen:
            continue
        seen.add(key)
        kind = "Regional" if (htype or "") == "Regional" else "National"
        y = d.year if hasattr(d, "year") else int(str(d)[:4])
        bind.execute(sa.text(
            "INSERT INTO company_holidays (holiday_date, year, name, kind, optional, is_active, created_by_name) "
            "VALUES (:d, :y, :n, :k, :o, :a, :b)"),
            {"d": d, "y": y, "n": name.strip()[:120], "k": kind, "o": (obs or "") == "Optional", "a": True,
             "b": "Copied from Holidays (0178)"})
        n += 1
    print(f"[0178] company_holidays created; {n} company-wide holiday(s) copied from holidays")


def downgrade() -> None:
    op.drop_index("ix_company_holidays_year", table_name="company_holidays")
    op.drop_index("ix_company_holidays_holiday_date", table_name="company_holidays")
    op.drop_table("company_holidays")
