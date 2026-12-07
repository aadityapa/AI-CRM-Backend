"""Dollar POs, GST 0 % (export under LUT), one PO divided between employees (4 Dec 2026).

User ask: "on the PO's Commercial Details give ₹ and $ — one customer (VinFast)
sends the PO in dollars and is invoiced in dollars; when the GST slab is 0 %
the supply goes and no invoice carries tax; two employees work for the
customer on ONE PO — divide it between them."

Run:  cd backend && python -m pytest tests/test_currency_lut_shares.py -q
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from types import SimpleNamespace as NS

import pytest
from fastapi import HTTPException

from services import currency as cur
from tests.test_customer_receipts import db  # noqa: F401 — fixture
from tests.test_po_billing_plan import FIN


def test_pure_rules():
    assert cur.clean_currency("usd") == "USD" and cur.clean_currency("$") == "USD"
    assert cur.clean_currency("") == "INR"
    with pytest.raises(HTTPException):
        cur.clean_currency("EUR")
    assert cur.is_zero_rated_slab(0) and cur.is_zero_rated_slab("0.00")
    assert not cur.is_zero_rated_slab(None) and not cur.is_zero_rated_slab(18)
    assert cur.to_inr("100", "USD", "84.5") == Decimal("8450.00")
    assert cur.to_inr("100", "INR", "84.5") == Decimal("100")
    assert cur.format_money(339820, "INR") == "₹3,39,820.00"
    assert cur.format_money(40000.5, "USD") == "$40,000.50"
    assert cur.amount_in_words("40000.50", "USD") == "US Dollars Forty Thousand and Cents Fifty Only"
    assert cur.words_western(1234567).startswith("One Million Two Hundred Thirty Four Thousand")
    assert cur.lut_line("AD270326001234X", "Export under LUT") == "Export under LUT (LUT No. AD270326001234X)"


def test_shares_cannot_exceed_the_po_or_repeat():
    assert cur.plan_shares([{"employee_id": 1, "amount": 20000}, {"employee_id": 2, "amount": 20000}], 40000) \
        == [(1, Decimal("20000.00")), (2, Decimal("20000.00"))]
    with pytest.raises(HTTPException) as err:
        cur.plan_shares([{"employee_id": 1, "amount": 30000}, {"employee_id": 2, "amount": 20000}], 40000)
    assert "more than the PO value" in err.value.detail
    with pytest.raises(HTTPException):
        cur.plan_shares([{"employee_id": 1, "amount": 1}, {"employee_id": 1, "amount": 1}], 40000)


def test_zero_rated_gst_engine_and_renderer():
    from services.finance import compute_karnex_gst
    from services import tax_invoice as ti
    g = compute_karnex_gst(buyer={"state_code": "29"}, subtotal=1000.0, zero_rated=True)
    assert g["total_gst"] == 0 and g["grand_total"] == 1000.0
    inv = ti.Invoice(items=[ti.LineItem(billing_hours=1, rate_per_hour=40000)], currency="USD",
                     zero_rated=True, lut_line="Export under LUT", buyer=ti.Buyer(state_code="29"))
    t = ti.compute_totals(inv)
    assert t.total_gst == 0 and t.total == 40000
    assert t.amount_in_words == "US Dollars Forty Thousand Only"
    html = ti.render_invoice_html(inv, t)
    # 5 Dec 2026 — a zero-rated invoice prints no GST rows, an export box instead.
    assert "USD 40,000.00" in html and "Not applicable (LUT)" in html and "Export under LUT" in html
    assert "IGST @ 0%" not in html
    assert ti.format_inr(5) == "INR 5.00"           # the context is gone after rendering


def _setup(db, *, currency="USD", slab="0"):  # noqa: F811
    from models import Customer, Employee, POProjectAllocation, Project, PurchaseOrder
    cust = Customer(name="VinFast")
    db.add(cust); db.flush()
    proj = Project(name="VinFast T&M", customer_id=cust.id, status="Active", billing_frequency="Monthly",
                   currency=currency)
    db.add(proj); db.flush()
    e1 = Employee(first_name="Asha", last_name="R", email="asha@x.in")
    e2 = Employee(first_name="Ravi", last_name="K", email="ravi@x.in")
    db.add_all([e1, e2]); db.flush()
    po = PurchaseOrder(po_number="VF-1", customer_id=cust.id, total_value=Decimal("40000"),
                       consumed_value=0, balance_value=Decimal("40000"), status="Active",
                       start_date=date(2026, 4, 1), end_date=date(2027, 3, 31),
                       tax_slab=Decimal(slab), currency=currency)
    db.add(po); db.flush()
    db.add(POProjectAllocation(po_id=po.id, project_id=proj.id, allocated_amount=Decimal("40000")))
    db.commit()
    return cust, proj, po, e1, e2


def test_a_dollar_po_invoice_is_tax_free_and_needs_the_rate(db):  # noqa: F811
    from services.finance import serialize_invoice
    from services.manual_invoice import LineIn, create_manual_invoice
    _c, proj, po, _e1, _e2 = _setup(db)
    with pytest.raises(HTTPException) as err:
        create_manual_invoice(db, project_id=proj.id, po=po, invoice_number="VF-INV-1",
                              invoice_date=date(2026, 11, 30), lines=[LineIn("Services", Decimal("1"), Decimal("10000"))],
                              user_id=FIN.id)
    assert "exchange rate" in err.value.detail
    db.rollback()
    inv = create_manual_invoice(db, project_id=proj.id, po=po, invoice_number="VF-INV-1",
                                invoice_date=date(2026, 11, 30),
                                lines=[LineIn("Services", Decimal("1"), Decimal("10000"))],
                                user_id=FIN.id, exchange_rate="84.25")
    db.commit()
    assert inv.currency == "USD" and inv.zero_rated is True
    assert inv.tax_amount == 0 and inv.grand_total == Decimal("10000")
    assert inv.exchange_rate == Decimal("84.2500")
    data = serialize_invoice(inv, detail=True, db=db)
    assert data["currency"] == "USD" and data["zero_rated"] is True and data["gst"]["total_gst"] == 0
    assert data["grand_total_inr"] == 842500.0 and "LUT" in data["lut"]["line"]
    assert po.balance_value == Decimal("30000")      # drawn in dollars, before GST


def test_po_divided_between_two_employees(db):  # noqa: F811
    from models import Invoice, Timesheet
    from services.finance import consume_po_for_invoice, release_invoice_from_po, serialize_po
    _c, proj, po, e1, e2 = _setup(db, currency="INR", slab="18")
    cur.set_shares(db, po, [{"employee_id": e1.id, "amount": 25000}, {"employee_id": e2.id, "amount": 15000}])
    db.commit()
    ts = Timesheet(project_id=proj.id, employee_id=e2.id, year=2026, month=10, status="Approved")
    db.add(ts); db.flush()
    inv = Invoice(invoice_number="KX-1", po_id=po.id, project_id=proj.id, timesheet_id=ts.id,
                  invoice_date=date(2026, 11, 1), sub_total=Decimal("16000"), tax_amount=0,
                  grand_total=Decimal("16000"), balance_amount=Decimal("16000"))
    db.add(inv); db.flush()
    with pytest.raises(HTTPException) as err:
        consume_po_for_invoice(db, inv, po, FIN.id)
    assert "Ravi K's share" in err.value.detail and "₹15,000.00 left" in err.value.detail
    inv.sub_total = Decimal("12000")
    consume_po_for_invoice(db, inv, po, FIN.id)
    db.commit()
    shares = {s["employee_id"]: s for s in serialize_po(po, detail=True, db=db)["employee_shares"]}
    assert shares[e2.id]["consumed_amount"] == 12000 and shares[e2.id]["balance"] == 3000
    assert shares[e1.id]["consumed_amount"] == 0
    with pytest.raises(HTTPException):              # cannot drop below what was invoiced
        cur.set_shares(db, po, [{"employee_id": e1.id, "amount": 25000}, {"employee_id": e2.id, "amount": 10000}])
    release_invoice_from_po(db, inv)
    db.commit()
    assert cur.share_for(db, po.id, e2.id).consumed_amount == 0


def test_dollar_receipt_pays_only_dollar_invoices(db):  # noqa: F811
    from models import Invoice
    from routers.crm.customer_receipts import ReceiptIn, create_receipt
    cust, proj, po, _e1, _e2 = _setup(db)
    inv = Invoice(invoice_number="VF-2", po_id=po.id, project_id=proj.id, invoice_date=date(2026, 11, 1),
                  sub_total=Decimal("5000"), tax_amount=0, grand_total=Decimal("5000"),
                  balance_amount=Decimal("5000"), exchange_rate=Decimal("84"))
    db.add(inv); db.commit()
    assert inv.currency == "USD"
    with pytest.raises(HTTPException) as err:
        create_receipt(ReceiptIn(customer_id=cust.id, received_date=date(2026, 11, 20), amount=Decimal("5000"),
                                 invoice_ids=[inv.id], currency="INR"), db=db, user=FIN)
    assert "in INR" in err.value.detail
    out = create_receipt(ReceiptIn(customer_id=cust.id, received_date=date(2026, 11, 20), amount=Decimal("5000"),
                                   invoice_ids=[inv.id]), db=db, user=FIN)["data"]
    assert out["currency"] == "USD"


def test_migration_0173():
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0173_currency_lut_po_shares.py"
    spec = importlib.util.spec_from_file_location("m0173", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.revision == "0173" and mod.down_revision == "0172"
