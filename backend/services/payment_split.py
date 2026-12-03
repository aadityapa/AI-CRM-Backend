"""What each cash payment on an invoice paid for: GST or value before GST (30 Nov 2026).

Finance report: HARMAN paid ₹36,076.32 on a ₹2,36,500 invoice — exactly the GST —
and the rest comes later. The invoice must read Partially paid with the value
before GST still due, and the dashboards' Received / Due (Ex. Tax) must say so.

The rule for one cash payment `A`, given what is still open on the invoice:

* open GST   = the invoice's GST (``tax_amount``) − GST already paid in cash.
* open base  = (grand total − GST) − value-before-GST already paid in cash
               − TDS deducted − a settlement adjustment (TDS and a settlement are
               always on the value before GST: TDS is deducted from it, and GST
               is never written off).
* A payment that clears everything left (within ₹1) → all the open GST, the rest
  value before GST.
* A payment equal to the open GST (within ₹1) → GST. Customers often pay the GST
  first (they need it in their GSTR-2B) and the base later, less TDS.
* Anything else → pro-rata of what is open (open GST ÷ everything open) — the
  usual allocation of a part payment against a GST invoice.

Grand total − GST (not ``sub_total``) is the base side, so a round-off lands on
the value before GST and the GST stays exactly what the invoice charges.

Payments recorded before 0168 carry no split; for them the GST share is
estimated pro-rata of the invoice (``tax_amount ÷ grand_total``).

`split_payment` is PURE; `split_for` reads the invoice's earlier payments.
"""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

TWO = Decimal("0.01")
MATCH_TOLERANCE = Decimal("1.00")


def _d(v) -> Decimal:
    try:
        return Decimal(str(v if v is not None else 0))
    except Exception:  # noqa: BLE001
        return Decimal("0")


def _q(v: Decimal) -> Decimal:
    return v.quantize(TWO, rounding=ROUND_HALF_UP)


def open_parts(*, grand_total, gst, prior_cash, prior_gst, tds=0, adjusted=0) -> tuple[Decimal, Decimal]:
    """(open GST, open value before GST) — never below 0. PURE."""
    grand, g = _d(grand_total), _d(gst)
    open_gst = max(Decimal("0"), g - _d(prior_gst))
    prior_base = _d(prior_cash) - _d(prior_gst)
    open_base = max(Decimal("0"), (grand - g) - prior_base - _d(tds) - _d(adjusted))
    return _q(open_gst), _q(open_base)


def split_payment(amount, *, grand_total, gst, prior_cash=0, prior_gst=0, tds=0,
                  adjusted=0) -> tuple[Decimal, Decimal, str]:
    """(gst part, value-before-GST part, how) for one cash payment. PURE.

    `how` names the rule used: "final" · "gst_first" · "pro_rata" · "no_gst"."""
    a = _q(_d(amount))
    if a <= 0:
        return Decimal("0.00"), Decimal("0.00"), "none"
    open_gst, open_base = open_parts(grand_total=grand_total, gst=gst, prior_cash=prior_cash,
                                     prior_gst=prior_gst, tds=tds, adjusted=adjusted)
    open_total = open_gst + open_base
    if open_gst <= 0:
        return Decimal("0.00"), a, "no_gst"
    if a >= open_total - MATCH_TOLERANCE:
        g = min(a, open_gst)
        how = "final"
    elif abs(a - open_gst) <= MATCH_TOLERANCE:
        g = min(a, open_gst)
        how = "gst_first"
    else:
        g = _q(a * open_gst / open_total) if open_total > 0 else Decimal("0")
        g = min(g, open_gst)
        how = "pro_rata"
    g = _q(g)
    return g, _q(a - g), how


def prior_split(rows, *, grand_total, gst) -> tuple[Decimal, Decimal]:
    """(cash, GST in it) over earlier payments [(amount, gst_part|None)]. PURE.
    A payment with no split (before 0168) is read pro-rata of the invoice."""
    grand, g = _d(grand_total), _d(gst)
    ratio = (g / grand) if grand > 0 else Decimal("0")
    cash = gst_paid = Decimal("0")
    for amount, gst_part in rows:
        cash += _d(amount)
        gst_paid += _d(gst_part) if gst_part is not None else _q(_d(amount) * ratio)
    return _q(cash), _q(gst_paid)


def split_for(db: Session, invoice, amount) -> dict:
    """{"gst_part", "base_part"} for a NEW cash payment on `invoice` — read before
    the payment is added. TDS / a settlement already booked count first."""
    from models import InvoicePayment

    rows = []
    if getattr(invoice, "id", None):
        rows = db.execute(select(InvoicePayment.amount, InvoicePayment.gst_part)
                          .where(InvoicePayment.invoice_id == invoice.id)).all()
    cash, gst_paid = prior_split(rows, grand_total=invoice.grand_total, gst=invoice.tax_amount)
    g, b, _ = split_payment(amount, grand_total=invoice.grand_total, gst=invoice.tax_amount,
                            prior_cash=cash, prior_gst=gst_paid,
                            tds=getattr(invoice, "tds_deducted", 0),
                            adjusted=getattr(invoice, "settled_adjustment", 0))
    return {"gst_part": g, "base_part": b}


def invoice_parts(*, sub_total, grand_total, gst, payments, tds=0, adjusted=0,
                  paid_in_full=False) -> dict:
    """Where the invoice's value before GST and its GST stand. PURE.

    `payments` = [(amount, gst_part|None)]. Returns received / due for each side:
    value before GST counts cash on the base + TDS + a settlement."""
    cash, gst_paid = prior_split(payments, grand_total=grand_total, gst=gst)
    sub, g = _d(sub_total), _d(gst)
    base_cash = cash - gst_paid
    if paid_in_full:
        return {"base_received": float(_q(sub)), "base_due": 0.0, "gst_received": float(_q(g)),
                "gst_due": 0.0, "base_cash": float(_q(base_cash)), "gst_cash": float(gst_paid)}
    base_in = min(sub, max(Decimal("0"), base_cash + _d(tds) + _d(adjusted)))
    gst_in = min(g, gst_paid)
    return {"base_received": float(_q(base_in)), "base_due": float(_q(sub - base_in)),
            "gst_received": float(_q(gst_in)), "gst_due": float(_q(g - gst_in)),
            "base_cash": float(_q(base_cash)), "gst_cash": float(gst_paid)}


def expected_next(*, sub_total, grand_total, gst, payments, tds=0, adjusted=0, rates=(10, 2)) -> list[dict]:
    """What the customer should still send at each usual TDS rate. PURE.

    TDS is on the invoice's value before GST; a TDS already booked counts."""
    cash, gst_paid = prior_split(payments, grand_total=grand_total, gst=gst)
    open_gst, open_base = open_parts(grand_total=grand_total, gst=gst, prior_cash=cash,
                                     prior_gst=gst_paid, tds=tds, adjusted=adjusted)
    out = []
    for r in rates:
        t = Decimal("0") if _d(tds) > 0 else min(open_base, _q(_d(sub_total) * _d(r) / 100))
        out.append({"rate": r, "tds": float(t), "cash": float(_q(open_gst + open_base - t))})
    return out
