"""A cheap fingerprint of the money data the dashboards read (17 Dec 2026).

The CEO / Finance dashboards take a second or so to build. Instead of every
open dashboard rebuilding them every few seconds, the browser asks for this
fingerprint (one small SQL statement, a few ms) every 10 seconds and rebuilds the
dashboard only when it changed — so a payment Finance maps on one login shows on
every other open dashboard within seconds.

The fingerprint is counts, highest ids and sums of the columns the figures come
from (a delete changes a count, an edit changes a sum or `updated_at`). It says
nothing about the money itself — it is only compared for equality.
"""
from __future__ import annotations

import hashlib

from sqlalchemy import text
from sqlalchemy.orm import Session

# One sub-select per table; every one is a single aggregate row.
_PARTS: tuple[tuple[str, str], ...] = (
    ("invoices", "count(*), coalesce(max(id),0), coalesce(sum(grand_total),0), coalesce(sum(balance_amount),0), "
                 "coalesce(sum(paid_amount),0), coalesce(sum(tds_deducted),0), coalesce(sum(settled_adjustment),0), "
                 "count(customer_approved_at), count(irn_number), count(closure_approved_at)"),
    ("invoice_payments", "count(*), coalesce(max(id),0), coalesce(sum(amount),0)"),
    ("customer_receipts", "count(*), coalesce(max(id),0), coalesce(sum(amount),0), coalesce(sum(unallocated_amount),0)"),
    ("tds_records", "count(*), coalesce(max(id),0), coalesce(sum(tds_amount),0), coalesce(sum(tds_paid),0)"),
    ("tds_receipts", "count(*), coalesce(max(id),0), coalesce(sum(unallocated_amount),0)"),
    ("timesheets", "count(*), coalesce(max(id),0), max(updated_at)"),
    ("purchase_orders", "count(*), coalesce(max(id),0), coalesce(sum(balance_value),0)"),
    ("project_employees", "count(*), coalesce(max(id),0), coalesce(sum(billing_rate),0), "
                          "count(exit_date), count(release_date)"),
    ("expenses", "count(*), coalesce(max(id),0), coalesce(sum(amount),0)"),
    ("credit_notes", "count(*), coalesce(max(id),0)"),
)


def money_version(db: Session) -> str:
    """A short hash that changes whenever the dashboard money could. A table that
    cannot be read (an older database) is left out rather than failing."""
    pieces: list[str] = []
    for table, cols in _PARTS:
        try:
            with db.begin_nested():
                row = db.execute(text(f"SELECT {cols} FROM {table}")).first()
            pieces.append(f"{table}:{tuple(row) if row else ()}")
        except Exception:  # noqa: BLE001 — a missing table / column must not break the poll
            pieces.append(f"{table}:?")
    return hashlib.sha1("|".join(pieces).encode()).hexdigest()[:16]
