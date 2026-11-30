"""PO billing plan — SOW / fixed-price billing (30 Nov 2026).

User ask (Brakes India): no timesheets, just a PO; generate invoices against
the PO, typing the invoice number at generation, then map payments.

Run:  cd backend && python -m pytest tests/test_po_billing_plan.py -q
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from fastapi import HTTPException

from crm_deps import CurrentUser
from tests.test_customer_receipts import db  # noqa: F401 — fixture

FIN = CurrentUser(id=1, username="fin", full_name="Fin", roles={"Finance"})


def _sow(db, value="1200000", end=date(2027, 3, 31)):  # noqa: F811
    from models import Customer, POProjectAllocation, Project, PurchaseOrder
    cust = Customer(name="Brakes India")
    db.add(cust); db.flush()
    proj = Project(name="Brakes India SOW", customer_id=cust.id, status="Active", billing_frequency="Monthly")
    db.add(proj); db.flush()
    po = PurchaseOrder(po_number="BI-4500", customer_id=cust.id, total_value=Decimal(value),
                       consumed_value=0, balance_value=Decimal(value), status="Active",
                       start_date=date(2026, 4, 1), end_date=end, tax_slab=Decimal("18"))
    db.add(po); db.flush()
    db.add(POProjectAllocation(po_id=po.id, project_id=proj.id, allocated_amount=Decimal(value)))
    db.commit()
    return cust, proj, po


def test_item_state_is_derived():
    from services.po_billing_plan import item_state
    today = date(2026, 11, 30)
    assert item_state(None, False, today) == "unplanned"
    assert item_state(date(2026, 10, 31), False, today) == "overdue"
    assert item_state(date(2026, 11, 5), False, today) == "due"
    assert item_state(date(2026, 12, 1), False, today) == "upcoming"
    assert item_state(date(2026, 10, 31), True, today) == "invoiced"


def test_plan_saves_and_refuses_more_than_the_po(db):  # noqa: F811
    from routers.crm.po_billing_plan import PlanIn, get_billing_plan, put_billing_plan
    _c, _p, po = _sow(db)
    rows = [{"description": f"Milestone {i}", "amount": 400000, "planned_date": date(2026, 9 + i, 28)}
            for i in (1, 2, 3)]
    res = put_billing_plan(po.id, PlanIn(items=rows), db=db, user=FIN)
    d = res["data"]
    assert [r["description"] for r in d["items"]] == ["Milestone 1", "Milestone 2", "Milestone 3"]
    assert d["summary"]["planned"] == 1200000 and d["summary"]["not_planned"] == 0
    with pytest.raises(HTTPException) as err:
        put_billing_plan(po.id, PlanIn(items=rows + [{"description": "Extra", "amount": 1}]), db=db, user=FIN)
    assert err.value.status_code == 400 and "more than the PO value" in err.value.detail
    with pytest.raises(HTTPException):
        put_billing_plan(po.id, PlanIn(items=[{"description": "", "amount": 10}]), db=db, user=FIN)
    assert len(get_billing_plan(po.id, db=db, user=FIN)["data"]["items"]) == 3


def test_raise_invoice_uses_the_typed_number_and_locks_the_row(db):  # noqa: F811
    from routers.crm.po_billing_plan import PlanIn, RaiseIn, put_billing_plan, raise_plan_invoice
    _c, proj, po = _sow(db)
    d = put_billing_plan(po.id, PlanIn(items=[
        {"description": "Design phase — 30 %", "amount": 360000, "planned_date": date(2026, 10, 31)},
        {"description": "Build phase — 70 %", "amount": 840000, "planned_date": date(2027, 1, 31)},
    ]), db=db, user=FIN)["data"]
    first = d["items"][0]
    with pytest.raises(HTTPException) as err:     # the number must be typed
        raise_plan_invoice(po.id, first["id"], RaiseIn(invoice_number=" ", invoice_date=date(2026, 11, 2)),
                           db=db, user=FIN)
    assert err.value.status_code == 400 and "invoice number" in err.value.detail
    res = raise_plan_invoice(po.id, first["id"],
                             RaiseIn(invoice_number="KRNX26-27-40-BI", invoice_date=date(2026, 11, 2)),
                             db=db, user=FIN)
    inv = res["data"]["invoice"]
    assert inv["invoice_number"] == "KRNX26-27-40-BI"
    assert inv["project_id"] == proj.id and inv["po_id"] == po.id
    assert float(inv["sub_total"]) == 360000 and inv["lines"][0]["description"] == "Design phase — 30 %"
    db.refresh(po)
    assert float(po.balance_value) == 840000          # drawn by the value before GST
    plan = res["data"]["plan"]
    row = plan["items"][0]
    assert row["state"] == "invoiced" and row["invoice"]["invoice_number"] == "KRNX26-27-40-BI"
    assert plan["summary"]["raised"] == 360000 and plan["summary"]["to_raise"] == 840000
    # Raised twice → refused; the same number elsewhere → refused.
    with pytest.raises(HTTPException) as err:
        raise_plan_invoice(po.id, first["id"], RaiseIn(invoice_number="X-1", invoice_date=date(2026, 11, 2)),
                           db=db, user=FIN)
    assert err.value.status_code == 409
    with pytest.raises(HTTPException) as err:
        raise_plan_invoice(po.id, plan["items"][1]["id"],
                           RaiseIn(invoice_number="krnx26-27-40-bi", invoice_date=date(2026, 11, 3)),
                           db=db, user=FIN)
    assert err.value.status_code == 409
    # Saving the plan again keeps the raised row whatever is sent.
    put_billing_plan(po.id, PlanIn(items=[{"description": "Build phase — 70 %", "amount": 840000,
                                           "id": plan["items"][1]["id"]}]), db=db, user=FIN)
    from services.po_billing_plan import items_of
    assert len(items_of(db, po.id)) == 2


def test_new_invoice_form_number_and_lines(db):  # noqa: F811
    from routers.crm.finance import create_invoice
    from schemas.finance import InvoiceCreate
    _c, proj, po = _sow(db)
    res = create_invoice(InvoiceCreate(project_id=proj.id, po_id=po.id, invoice_number="BI-INV-7",
                                       invoice_date=date(2026, 11, 10),
                                       lines=[{"description": "Monthly fee — Nov 2026", "qty": 1, "rate": 100000},
                                              {"description": "Travel", "qty": 2, "rate": 2500}]),
                         db=db, user=FIN)
    inv = res["data"]
    assert inv["invoice_number"] == "BI-INV-7" and float(inv["sub_total"]) == 105000
    assert [ln["description"] for ln in inv["lines"]] == ["Monthly fee — Nov 2026", "Travel"]
    assert inv["due_date"]                              # credit days filled the due date
    # A bare sub_total still works and becomes one line.
    res = create_invoice(InvoiceCreate(project_id=proj.id, po_id=po.id, invoice_date=date(2026, 11, 11),
                                       invoice_number="BI-INV-8", sub_total=Decimal("5000")), db=db, user=FIN)
    assert len(res["data"]["lines"]) == 1 and float(res["data"]["sub_total"]) == 5000


def test_routes_are_registered_and_tables_backed_up():
    from routers.crm import _MODULES
    from services.data_backup import DATASETS
    assert "po_billing_plan" in _MODULES
    assert any("po_billing_plan_items" in d.tables for d in DATASETS)


def test_a_typed_line_prints_as_typed(db):  # noqa: F811
    """A hand-raised invoice prints Finance's wording on every copy — never the
    timesheet's "Contract Staffing Service <employee> - <month>"."""
    from models import Invoice
    from routers.crm.finance import create_invoice
    from schemas.finance import InvoiceCreate
    from services import tax_invoice as ti
    _c, proj, po = _sow(db)
    res = create_invoice(InvoiceCreate(project_id=proj.id, po_id=po.id, invoice_number="BI-INV-9",
                                       invoice_date=date(2026, 11, 10),
                                       lines=[{"description": "Milestone 1 – Design sign-off", "qty": 1,
                                               "rate": 250000}]), db=db, user=FIN)
    assert res["data"]["lines"][0]["description"] == "Milestone 1 – Design sign-off"
    inv = db.get(Invoice, res["data"]["id"])
    model = ti.map_crm_invoice_to_tax_invoice(db, inv)
    assert ti.service_cell(model.items[0], "desc", 1) == "Milestone 1 – Design sign-off"


def test_due_rows_reach_pending_work_and_the_forecast(db):  # noqa: F811
    from routers.crm.po_billing_plan import PlanIn, put_billing_plan
    from services import pending_billing
    from services.po_billing_plan import forecast_rows
    from services.revenue_forecast import month_prediction
    from services.revenue_report import Month
    cust, proj, po = _sow(db)
    put_billing_plan(po.id, PlanIn(items=[
        {"description": "Oct fee", "amount": 100000, "planned_date": date(2026, 10, 31)},
        {"description": "Feb fee", "amount": 100000, "planned_date": date(2027, 2, 28)},
    ]), db=db, user=FIN)
    rows = pending_billing.collect_rows(db, today=date(2026, 11, 30))
    sow = [r for r in rows if r["stage"] == "sow_to_raise"]
    assert [r["note"] for r in sow] == ["Oct fee"]            # Feb is not due yet
    assert sow[0]["next_owner"] == "Finance" and sow[0]["po_number"] == "BI-4500"
    assert sow[0]["project_id"] == proj.id and sow[0]["customer_id"] == cust.id
    fr = forecast_rows(db)
    assert month_prediction(fr, Month(2027, 2))["amount"] == 100000
    assert month_prediction(fr, Month(2027, 1))["amount"] == 0
    assert forecast_rows(db, customer_id=cust.id + 99) == []
