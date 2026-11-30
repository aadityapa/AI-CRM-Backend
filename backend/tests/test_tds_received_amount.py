"""TDS worked out from the amount received (30 Nov 2026, Finance ask).

Third way beside "value before GST" and "invoice total": Finance types what the
customer actually paid for an invoice; the TDS is the rest of its open balance
and exactly that typed amount is the cash mapped to the invoice.

Run:  cd backend && python -m pytest tests/test_tds_received_amount.py -q
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from fastapi import HTTPException

from tests.test_customer_receipts import FIN, ReceiptIn, _open_invoice, create_receipt, db  # noqa: F401


def test_received_split_is_pure_and_refuses_what_is_not_tds():
    from types import SimpleNamespace as NS
    from services.tds import implied_rate, received_split
    inv = NS(id=1, invoice_number="X-1", sub_total=Decimal("200424"), balance_amount=Decimal("236500"))
    out = received_split(inv, Decimal("216457.60"))
    assert out["amount"] == Decimal("20042.40") and out["received"] == Decimal("216457.60")
    assert out["base"] == "received" and out["rate"] is None
    assert implied_rate(out["amount"], inv.sub_total) == Decimal("10.00")
    for bad in (None, Decimal("0"), Decimal("236500"), Decimal("240000")):
        with pytest.raises(HTTPException):
            received_split(inv, bad)
    big = received_split(inv, Decimal("36076.32"))       # any amount is accepted — the rest is TDS
    assert big["amount"] == Decimal("200423.68") and big["received"] == Decimal("36076.32")


def test_typed_received_amount_is_the_cash_mapped_and_the_rest_is_tds(db):  # noqa: F811
    from routers.crm.customer_receipts import ReceiptTdsIn
    cust, a = _open_invoice(db, "RCV-1", 200424, 36076, day=3)
    _c, b = _open_invoice(db, "RCV-2", 100000, 18000, day=1)       # older — would be filled first
    res = create_receipt(ReceiptIn(customer_id=cust.id, received_date=date(2026, 11, 5), amount=Decimal("250000"),
                                   invoice_ids=[a.id, b.id],
                                   tds=[ReceiptTdsIn(invoice_id=a.id, tds_base="received",
                                                     received_amount=Decimal("216457.60"))]),
                         db=db, user=FIN)
    db.refresh(a); db.refresh(b)
    assert float(a.paid_amount) == 216457.60 and float(a.tds_deducted) == 20042.40
    assert float(a.balance_amount) == 0
    assert b.paid_amount == Decimal("33542.40")                # the rest went to the other invoice
    rec = a.tds_record
    assert rec.tds_base == "received" and float(rec.base_amount) == 216457.60 and rec.tds_rate is None
    assert "TDS 20,042.40 pending from client" in res["message"]


def test_record_tds_on_the_invoice_page_takes_the_received_amount(db):  # noqa: F811
    from routers.crm.finance import record_tds
    from schemas.finance import TdsCreateIn
    _c, inv = _open_invoice(db, "RCV-3", 100000, 18000)
    out = record_tds(inv.id, TdsCreateIn(tds_base="received", received_amount=Decimal("108000")), db=db, user=FIN)
    assert out["data"]["tds_amount"] == 10000
    db.refresh(inv)
    assert float(inv.balance_amount) == 108000                     # the cash is still to come
