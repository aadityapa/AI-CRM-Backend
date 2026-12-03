"""What each cash payment paid for — GST or value before GST (30 Nov 2026).

Finance report: HARMAN paid ₹36,076.32 (exactly the GST) on a ₹2,36,500 invoice;
the rest comes later, less TDS. The invoice must read Partially paid with the value
before GST still due, and close cleanly when the rest arrives.

Run:  cd backend && python -m pytest tests/test_payment_split.py -q
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from tests.test_customer_receipts import FIN, _open_invoice, db  # noqa: F401
from routers.crm.customer_receipts import (
    AllocateIn, AllocateItemIn, ReceiptIn, ReceiptTdsIn, allocate_receipt, create_receipt,
)
from models import InvoicePayment
from services import money_split, payment_split as ps

D = Decimal


def test_gst_first_pro_rata_and_the_final_payment():
    # HARMAN: grand 2,36,500 (sub 2,00,424, GST 36,076.32, round off −0.32).
    kw = dict(grand_total=D("236500"), gst=D("36076.32"))
    g, b, how = ps.split_payment(D("36076.32"), **kw)
    assert (g, b, how) == (D("36076.32"), D("0.00"), "gst_first")
    # The rest later, 10 % TDS (20,042.40) already booked → the final payment.
    g, b, how = ps.split_payment(D("180381.28"), **kw, prior_cash=D("36076.32"),
                                 prior_gst=D("36076.32"), tds=D("20042.40"))
    assert (g, b, how) == (D("0.00"), D("180381.28"), "no_gst")
    # Any other part payment is pro-rata of what is open.
    g, b, how = ps.split_payment(D("118250"), **kw)
    assert how == "pro_rata" and g == D("18038.16") and g + b == D("118250")
    # A payment that clears everything takes all the GST.
    g, b, how = ps.split_payment(D("236500"), **kw)
    assert (g, how) == (D("36076.32"), "final")
    # A payment recorded before 0168 is read pro-rata of the invoice.
    cash, gst_paid = ps.prior_split([(D("118250"), None)], **kw)
    assert cash == D("118250") and gst_paid == D("18038.16")


def test_a_part_payment_leaves_the_value_before_gst_due_and_the_rest_closes_it(db):
    cust, inv = _open_invoice(db, "KRSW-14", D("200424"), D("36076.32"))
    # Today: only the GST hits the bank — mapped as cash, no TDS.
    rid = create_receipt(ReceiptIn(customer_id=cust.id, received_date=date(2026, 5, 25), amount=D("36076.32"),
                                   items=[AllocateItemIn(invoice_id=inv.id, amount=D("36076.32"))]),
                         db=db, user=FIN)["data"]["id"]
    db.refresh(inv)
    assert getattr(inv.payment_status, "value", inv.payment_status) == "Partially_Paid"
    assert float(inv.balance_amount) == 200424.0
    pay = db.query(InvoicePayment).filter_by(invoice_id=inv.id).one()
    assert (pay.gst_part, pay.base_part) == (D("36076.32"), D("0.00"))
    parts = ps.invoice_parts(sub_total=inv.sub_total, grand_total=inv.grand_total, gst=inv.tax_amount,
                             payments=[(pay.amount, pay.gst_part)])
    assert parts["base_due"] == 200424.0 and parts["gst_due"] == 0.0
    nxt = ps.expected_next(sub_total=inv.sub_total, grand_total=inv.grand_total, gst=inv.tax_amount,
                           payments=[(pay.amount, pay.gst_part)])
    assert nxt[0] == {"rate": 10, "tds": 20042.4, "cash": 180381.6}
    # The dashboard's Due (Ex. Tax) is the whole value before GST, not a pro-rata share.
    row = money_split.invoice_money({"sub_total": 200424, "grand_total": 236500.32, "balance": 200424,
                                     "status": "Partially_Paid"}, 36076.32, None, 0.10, gst_cash=36076.32)
    assert row["due_ex"] == 200424.0 and row["received_ex"] == 0.0

    # Later: the rest arrives less 10 % TDS on the value before GST → Paid.
    rid2 = create_receipt(ReceiptIn(customer_id=cust.id, received_date=date(2026, 7, 2), amount=D("180381.60")),
                          db=db, user=FIN)["data"]["id"]
    allocate_receipt(rid2, AllocateIn(items=[AllocateItemIn(invoice_id=inv.id)],
                                      tds=[ReceiptTdsIn(invoice_id=inv.id, tds_rate=D("10"))]), db=db, user=FIN)
    db.refresh(inv)
    assert getattr(inv.payment_status, "value", inv.payment_status) == "Paid"
    assert float(inv.tds_deducted) == 20042.4 and float(inv.balance_amount) == 0
    second = db.query(InvoicePayment).filter_by(invoice_id=inv.id).order_by(InvoicePayment.id.desc()).first()
    assert (second.gst_part, second.base_part) == (D("0.00"), D("180381.60"))
    assert rid != rid2


def test_payments_by_month_use_the_split_when_every_payment_has_one():
    class M:
        key, start, end = "2026-03", date(2026, 3, 1), date(2026, 3, 31)
    inv = {"id": 1, "invoice_date": date(2026, 3, 31), "sub_total": 200424, "grand_total": 236500,
           "balance": 200423.68, "status": "Partially_Paid"}
    split = money_split.money_by_month([M], [inv], [{"invoice_id": 1, "amount": 36076.32, "gst_part": 36076.32}],
                                       {}, 0.10)["2026-03"]
    old = money_split.money_by_month([M], [inv], [{"invoice_id": 1, "amount": 36076.32, "gst_part": None}],
                                     {}, 0.10)["2026-03"]
    assert split["due_ex"] == 200423.68 and old["due_ex"] < 170000
