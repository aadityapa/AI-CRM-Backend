"""Each cash payment records what it paid for: GST or value before GST (30 Nov 2026).

* ``invoice_payments.gst_part`` / ``base_part`` (Numeric 14,2, nullable).
* Back-fill (Postgres): every existing payment, invoice by invoice in the order
  it was recorded, through a frozen copy of ``services/payment_split`` — a
  payment that cleared what was left takes all the open GST, one equal to the
  open GST is GST, anything else is pro-rata of what was open. TDS and a
  settlement count on the value before GST. Prints one ``[0168]`` line.

Downgrade drops the two columns.

Revision ID: 0168
Revises: 0167
"""
from __future__ import annotations

from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal

import sqlalchemy as sa
from alembic import op

revision = "0168"
down_revision = "0167"
branch_labels = None
depends_on = None

TWO = Decimal("0.01")
TOL = Decimal("1.00")


def _d(v) -> Decimal:
    return Decimal(str(v if v is not None else 0))


def _q(v: Decimal) -> Decimal:
    return v.quantize(TWO, rounding=ROUND_HALF_UP)


def split(a, grand, gst, prior_cash, prior_gst, tds, adj):
    """Frozen copy of payment_split.split_payment (30 Nov 2026)."""
    a = _q(_d(a))
    if a <= 0:
        return Decimal("0.00"), Decimal("0.00")
    open_gst = max(Decimal("0"), _d(gst) - prior_gst)
    open_base = max(Decimal("0"), (_d(grand) - _d(gst)) - (prior_cash - prior_gst) - _d(tds) - _d(adj))
    open_total = open_gst + open_base
    if open_gst <= 0:
        return Decimal("0.00"), a
    if a >= open_total - TOL or abs(a - open_gst) <= TOL:
        g = min(a, open_gst)
    else:
        g = min(_q(a * open_gst / open_total), open_gst) if open_total > 0 else Decimal("0")
    g = _q(g)
    return g, _q(a - g)


def upgrade() -> None:
    bind = op.get_bind()
    cols = {c["name"] for c in sa.inspect(bind).get_columns("invoice_payments")}
    if "gst_part" not in cols:
        op.add_column("invoice_payments", sa.Column("gst_part", sa.Numeric(14, 2), nullable=True))
    if "base_part" not in cols:
        op.add_column("invoice_payments", sa.Column("base_part", sa.Numeric(14, 2), nullable=True))
    if bind.dialect.name != "postgresql":
        return
    invs = {r[0]: r for r in bind.execute(sa.text(
        "SELECT id, grand_total, tax_amount, COALESCE(tds_deducted,0), COALESCE(settled_adjustment,0) "
        "FROM invoices")).fetchall()}
    by_inv = defaultdict(list)
    for pid, iid, amount, pdate in bind.execute(sa.text(
            "SELECT id, invoice_id, amount, payment_date FROM invoice_payments "
            "WHERE gst_part IS NULL ORDER BY invoice_id, payment_date, id")).fetchall():
        by_inv[iid].append((pid, amount))
    n = 0
    for iid, pays in by_inv.items():
        inv = invs.get(iid)
        if inv is None:
            continue
        _, grand, gst, tds, adj = inv
        cash = gst_paid = Decimal("0")
        for pid, amount in pays:
            g, b = split(amount, grand, gst, cash, gst_paid, tds, adj)
            bind.execute(sa.text("UPDATE invoice_payments SET gst_part = :g, base_part = :b WHERE id = :i"),
                         {"g": g, "b": b, "i": pid})
            cash += _d(amount)
            gst_paid += g
            n += 1
    print(f"[0168] split {n} existing payment(s) into GST and value before GST")


def downgrade() -> None:
    with op.batch_alter_table("invoice_payments") as b:
        b.drop_column("base_part")
        b.drop_column("gst_part")
