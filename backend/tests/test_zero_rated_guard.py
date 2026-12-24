"""GST 0 % only for a foreign customer; a Proforma follows its PO's slab (24 Dec 2026).

Report: Visteon (Indian GSTIN, billed in ₹) got a Proforma printed as "Export of Services ·
Not applicable (LUT)" because its PO had GST slab 0 %.

Run:  cd backend && python -m pytest tests/test_zero_rated_guard.py -q
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from fastapi import HTTPException

from services import zero_rated as zr
from tests.test_customer_receipts import db  # noqa: F401 — fixture
from tests.test_po_billing_plan import FIN


def _book(db, *, currency="INR", gstin="29AACCV3261H2Z7", slab="0"):  # noqa: F811
    from models import Customer, CustomerBranch, Project, PurchaseOrder
    cust = Customer(name="Visteon")
    db.add(cust); db.flush()
    br = CustomerBranch(customer_id=cust.id, branch_name="Visteon - Bangalore", gstin=gstin, state="Karnataka")
    db.add(br); db.flush()
    proj = Project(name="Visteon T&M", customer_id=cust.id, branch_id=br.id, status="Active",
                   billing_frequency="Monthly", currency=currency)
    db.add(proj); db.flush()
    po = PurchaseOrder(po_number="NTC00DAQ", customer_id=cust.id, billing_branch_id=br.id,
                       total_value=Decimal("1000000"), consumed_value=0, balance_value=Decimal("1000000"),
                       status="Active", start_date=date(2026, 4, 1), end_date=date(2027, 3, 31),
                       tax_slab=Decimal(slab), currency=currency)
    db.add(po); db.flush()
    return cust, br, proj, po


def test_who_may_have_zero_rated(db):  # noqa: F811
    cust, br, _p, _po = _book(db)
    msg = zr.zero_rated_refusal(db, customer_id=cust.id, billing_branch_id=br.id, currency="INR", tax_slab=0)
    assert msg and "Indian customer" in msg and "29AACCV3261H2Z7" in msg and "SEZ" in msg
    assert zr.zero_rated_refusal(db, customer_id=cust.id, billing_branch_id=br.id, currency="INR",
                                 tax_slab=0, sez_supply=True) is None
    assert zr.zero_rated_refusal(db, customer_id=cust.id, billing_branch_id=br.id, currency="INR",
                                 tax_slab=18) is None


def test_a_foreign_dollar_customer_keeps_zero_rated(db):  # noqa: F811
    cust, br, _p, _po = _book(db, currency="USD", gstin=None)
    assert zr.zero_rated_refusal(db, customer_id=cust.id, billing_branch_id=br.id, currency="USD",
                                 tax_slab=0) is None


def test_create_and_update_refuse_zero_on_an_indian_po(db):  # noqa: F811
    from routers.crm.finance import create_purchase_order, update_purchase_order
    from schemas.finance import PurchaseOrderCreate, PurchaseOrderUpdate
    cust, br, _p, po = _book(db, slab="18")
    with pytest.raises(HTTPException) as err:
        create_purchase_order(PurchaseOrderCreate(customer_id=cust.id, billing_branch_id=br.id, po_number="X-2",
                                                  total_value=Decimal("1000"), tax_slab=Decimal("0")),
                              db=db, user=FIN)
    assert err.value.status_code == 400 and "Indian customer" in err.value.detail
    with pytest.raises(HTTPException):
        update_purchase_order(po.id, PurchaseOrderUpdate(tax_slab=Decimal("0")), db=db, user=FIN)
    out = update_purchase_order(po.id, PurchaseOrderUpdate(tax_slab=Decimal("0"), sez_supply=True), db=db, user=FIN)
    assert out["data"]["po_number"] == "NTC00DAQ"


def test_fixing_the_po_slab_re_rates_its_proforma(db):  # noqa: F811
    from models import Invoice, InvoiceLine
    from routers.crm.finance import update_purchase_order
    from schemas.finance import PurchaseOrderUpdate
    _c, _br, proj, po = _book(db)
    pi = Invoice(invoice_number="PI-2026-001", kind="Proforma", po_id=po.id, project_id=proj.id,
                 invoice_date=date(2026, 12, 24), sub_total=Decimal("168000"), tax_amount=0,
                 grand_total=Decimal("168000"), balance_amount=Decimal("168000"))
    db.add(pi); db.flush()
    db.add(InvoiceLine(invoice_id=pi.id, s_no=1, description="Contract Staffing Service", qty=Decimal("168"),
                       rate=Decimal("1000"), amount=Decimal("168000")))
    db.commit()
    assert pi.zero_rated is True                     # stamped from the 0 % PO, as reported
    out = update_purchase_order(po.id, PurchaseOrderUpdate(tax_slab=Decimal("18")), db=db, user=FIN)
    assert "PI-2026-001" in out["message"]
    db.refresh(pi)
    assert pi.zero_rated is False
    assert pi.tax_amount == Decimal("30240.00") and pi.grand_total == Decimal("198240.00")


def test_audit_lists_the_wrong_po_and_its_invoices(db):  # noqa: F811
    from models import Invoice
    _c, _br, proj, po = _book(db)
    db.add(Invoice(invoice_number="PI-9", kind="Proforma", po_id=po.id, project_id=proj.id,
                   invoice_date=date(2026, 12, 24), sub_total=Decimal("100"), tax_amount=0,
                   grand_total=Decimal("100"), balance_amount=Decimal("100")))
    db.commit()
    out = zr.audit(db)
    assert [p["po_number"] for p in out["pos"]] == ["NTC00DAQ"]
    assert out["invoices"][0]["number"] == "PI-9" and out["invoices"][0]["zero_rated"] is True


def test_a_foreign_tax_code_in_the_gstin_box_is_not_indian(db):  # noqa: F811
    # Finance often types VinFast's Vietnam Tax Code in the branch's GSTIN box.
    cust, br, _p, _po = _book(db, currency="USD", gstin="0202357718")
    assert zr.zero_rated_refusal(db, customer_id=cust.id, billing_branch_id=br.id, currency="USD",
                                 tax_slab=0) is None
