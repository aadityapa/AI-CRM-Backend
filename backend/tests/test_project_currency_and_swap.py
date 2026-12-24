"""Project currency + putting another employee on an assignment (5 Dec 2026).

User asks: (1) a VinFast project bills in dollars — ask the project's currency
at create, rates in it; (2) a project named for Manjeet Singh had Navakoti
Snigdha mapped by mistake and nothing let Sales change the person.

Run:  cd backend && python -m pytest tests/test_project_currency_and_swap.py -q
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from fastapi import HTTPException

from services import currency as cur
from tests.test_customer_receipts import db  # noqa: F401 — fixture
from tests.test_po_billing_plan import FIN


def _book(db, *, project_cur="USD", po_cur="USD"):  # noqa: F811
    from models import Customer, Employee, Project, ProjectEmployee, PurchaseOrder
    c = Customer(name="VinFast")
    db.add(c); db.flush()
    p = Project(name="Vinfast_T&M_Manjeet Singh", customer_id=c.id, status="Active",
                billing_frequency="Monthly", currency=project_cur)
    db.add(p); db.flush()
    wrong = Employee(first_name="Navakoti", last_name="Snigdha", email="ns@x.in")
    right = Employee(first_name="Manjeet", last_name="Singh", email="ms@x.in")
    db.add_all([wrong, right]); db.flush()
    pe = ProjectEmployee(project_id=p.id, employee_id=wrong.id, onboarding_date=date(2026, 10, 1),
                         billing_rate=Decimal("60"), billing_unit="Hourly", is_active=True)
    db.add(pe)
    po = PurchaseOrder(po_number="VF-9", customer_id=c.id, total_value=Decimal("92928"), consumed_value=0,
                       balance_value=Decimal("92928"), status="Active", tax_slab=Decimal("0"), currency=po_cur)
    db.add(po); db.commit()
    return c, p, pe, po, wrong, right


def test_po_must_be_in_the_projects_currency(db):  # noqa: F811
    _c, p, _pe, po, _w, _r = _book(db, project_cur="INR", po_cur="USD")
    msg = cur.po_project_mismatch(db, po, p.id)
    assert "is in USD but the project bills in INR" in msg
    with pytest.raises(HTTPException):
        cur.ensure_po_matches_project(db, po, p.id)
    p.currency = "USD"; db.commit()
    assert cur.po_project_mismatch(db, po, p.id) is None
    assert cur.planning_rates(db, [p.id]) == {p.id: Decimal("84")}   # no invoice yet → Settings default


def test_project_out_carries_the_currency(db):  # noqa: F811
    from services.projects import project_employee_out, project_out
    _c, p, pe, _po, _w, _r = _book(db)
    assert project_out(p)["currency"] == "USD"
    db.refresh(pe)
    assert project_employee_out(pe)["currency"] == "USD"


def test_currency_change_refused_once_a_po_of_another_currency_is_on_it(db):  # noqa: F811
    from models import POProjectAllocation
    from routers.crm.projects import _guard_currency_change
    _c, p, _pe, po, _w, _r = _book(db)
    changes = {"currency": "inr"}
    _guard_currency_change(db, p, changes)          # nothing on it yet → fine
    assert changes["currency"] == "INR"
    db.add(POProjectAllocation(po_id=po.id, project_id=p.id, allocated_amount=Decimal("1")))
    db.commit()
    with pytest.raises(HTTPException) as err:
        _guard_currency_change(db, p, {"currency": "INR"})
    assert "VF-9" in err.value.detail


def test_change_the_employee_on_an_assignment(db):  # noqa: F811
    from models import Timesheet
    from models.hr import EmployeeProjectHistory
    from services.project_employee_swap import change_employee, swap_block
    _c, p, pe, _po, wrong, right = _book(db)
    db.add(EmployeeProjectHistory(employee_id=wrong.id, project_id=p.id, start_date=date(2026, 10, 1)))
    ts = Timesheet(project_id=p.id, employee_id=wrong.id, project_employee_id=pe.id, year=2026, month=11,
                   status="Draft")
    db.add(ts); db.commit()
    assert swap_block(db, pe) is None
    with pytest.raises(HTTPException):
        change_employee(db, pe, right.id, "")          # a reason is required
    out = change_employee(db, pe, right.id, "Mapped the wrong person")
    db.commit()
    assert pe.employee_id == right.id and ts.employee_id == right.id
    assert out["timesheets_moved"] == 1 and out["old_name"] == "Navakoti Snigdha"
    hist = db.query(EmployeeProjectHistory).filter_by(project_id=p.id).all()
    assert [h.employee_id for h in hist] == [right.id]


def test_change_refused_once_a_timesheet_is_approved(db):  # noqa: F811
    from models import Timesheet
    from services.project_employee_swap import change_employee, swap_block
    _c, p, pe, _po, wrong, right = _book(db)
    db.add(Timesheet(project_id=p.id, employee_id=wrong.id, project_employee_id=pe.id, year=2026, month=10,
                     status="Approved"))
    db.commit()
    assert "already submitted or approved" in swap_block(db, pe)
    with pytest.raises(HTTPException) as err:
        change_employee(db, pe, right.id, "Mapped the wrong person")
    assert err.value.status_code == 409


def test_a_foreign_buyer_prints_no_blank_gstin_pan_or_state_lines():
    from types import SimpleNamespace as NS
    from services.tax_invoice import buyer_tax_lines

    vinfast = NS(pan="", gstn="—", state_name="", state_code="")
    assert buyer_tax_lines(vinfast) == []
    harman = NS(pan="AAACH1234A", gstn="27AAACH1234A1Z5", state_name="Maharashtra", state_code="27")
    assert buyer_tax_lines(harman) == ["PAN: AAACH1234A   GSTIN: 27AAACH1234A1Z5", "State: Maharashtra (27)"]


def test_a_zero_rated_invoice_prints_no_gst_rows_in_any_copy():
    """5 Dec 2026 — a VinFast (export under LUT) invoice printed CGST / SGST /
    IGST (0%) and "Total GST USD 0.00". It now prints an "Export of services"
    box, no tax rows and no "Tax Amount (in Words)"."""
    import io
    from docx import Document
    from services import tax_invoice as ti
    from services.tax_invoice_docx import build_invoice_docx

    inv = ti.Invoice(
        invoice_no="KRNX26-27-99-VS", invoice_date="05/12/2026", po_no="VF-1", po_date="01/12/2026",
        buyer=ti.Buyer(name="VinFast", address="Hai Phong, Vietnam", pan="", gstn="",
                       state_code="", state_name="", shipping="VinFast", shipping_address=""),
        items=[ti.LineItem(description="Contract Staffing Service", billing_hours=1, rate_per_hour=12000, amount_override=12000)],
        currency="USD", zero_rated=True, lut_line="Supply meant for export under LUT (LUT No. AD270)",
        lut_number="AD270",
    )
    rows = dict(ti.export_rows(inv))
    # 24 Dec 2026: the LUT ARN moved to the header, printed once.
    assert "LUT No." not in rows and rows["Billing currency"] == "US Dollar (USD)"
    html = ti.render_invoice_html(inv)
    assert "EXPORT OF SERVICES<" in html and "UNDER LUT · NO GST" not in html and "Tax Amount (in Words)" not in html
    assert "CGST" not in html and "TOTAL AMOUNT PAYABLE" in html
    body = Document(io.BytesIO(build_invoice_docx(inv))).element.body
    text = "".join(t.text or "" for t in body.iter() if t.tag.endswith("}t"))
    assert "TAX AMOUNT (IN WORDS)" not in text and "Not applicable (LUT)" in text
    assert "CGST" not in text and "UNDER LUT · NO GST" not in text

    gst = ti.Invoice(
        invoice_no="X", invoice_date="05/12/2026", po_no="", po_date="",
        buyer=ti.Buyer(name="Harman", address="Pune", pan="", gstn="27AAACH1234A1Z5",
                       state_code="27", state_name="Maharashtra", shipping="", shipping_address=""),
        items=[ti.LineItem(description="Service", billing_hours=1, rate_per_hour=100000, amount_override=100000)],
    )
    html2 = ti.render_invoice_html(gst)
    assert "CGST" in html2 and "Tax Amount (in Words)" in html2
