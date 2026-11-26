"""One invoice number, once; Received TDS money given back (26 Nov 2026).

1. **Invoice numbers.** `invoices.invoice_number` was UNIQUE on the exact text,
   so "KRSW26-27-65-VS" and "krsw26-27-65-vs " were two numbers. The app now
   compares numbers with case and spaces ignored
   (`services.finance.ensure_unique_invoice_number`); this adds the same rule in
   the database — a unique index on `upper(replace(invoice_number, ' ', ''))` —
   so two people converting at the same moment cannot both win. Postgres only.
   When existing rows already clash, the index is NOT created (nothing is
   renamed for you); each clash is printed as a `[0162]` line — fix the numbers
   and run `alembic upgrade head` again after `alembic downgrade 0161`.

2. **Received TDS.** Undoing "TDS received" (or deleting an invoice) deleted
   the lines mapped from a Received TDS entry without giving the amount back,
   so the entry read ₹0 mapped and ₹0 to map. Every entry's
   `unallocated_amount` is restated as amount − what is still mapped (never
   below zero, never above the amount). The app now gives it back itself
   (`services.tds.return_to_tds_receipts`).

Revision ID: 0162
Revises: 0161
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0162"
down_revision = "0161"
branch_labels = None
depends_on = None

INDEX = "uq_invoices_number_key"


def _restate_tds_receipts(bind) -> None:
    insp = sa.inspect(bind)
    if not insp.has_table("tds_receipts") or not insp.has_table("tds_payments"):
        return
    cols = {c["name"] for c in insp.get_columns("tds_payments")}
    if "tds_receipt_id" not in cols:
        return
    rows = bind.execute(sa.text(
        "SELECT r.id, r.amount, r.unallocated_amount, "
        "COALESCE((SELECT SUM(p.amount) FROM tds_payments p WHERE p.tds_receipt_id = r.id), 0) AS mapped "
        "FROM tds_receipts r")).fetchall()
    fixed = 0
    for rid, amount, unalloc, mapped in rows:
        amount = float(amount or 0)
        want = round(min(max(amount - float(mapped or 0), 0.0), amount), 2)
        if abs(want - float(unalloc or 0)) >= 0.005:
            bind.execute(sa.text("UPDATE tds_receipts SET unallocated_amount = :u WHERE id = :i"),
                         {"u": want, "i": rid})
            fixed += 1
            print(f"[0162] Received TDS #{rid}: to map {float(unalloc or 0):,.2f} -> {want:,.2f}")
    if fixed:
        print(f"[0162] {fixed} Received TDS entr{'y' if fixed == 1 else 'ies'} restated")


def upgrade() -> None:
    bind = op.get_bind()
    _restate_tds_receipts(bind)
    if bind.dialect.name != "postgresql":
        return
    clashes = bind.execute(sa.text(
        "SELECT upper(replace(invoice_number, ' ', '')) AS k, string_agg(invoice_number || ' (#' || id || ')', ', ') "
        "FROM invoices GROUP BY 1 HAVING COUNT(*) > 1")).fetchall()
    if clashes:
        for key, which in clashes:
            print(f"[0162] invoice number used more than once: {which} — rename all but one")
        print(f"[0162] {INDEX} NOT created — the app still refuses new duplicates")
        return
    op.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {INDEX} ON invoices (upper(replace(invoice_number, ' ', '')))")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(f"DROP INDEX IF EXISTS {INDEX}")
