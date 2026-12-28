"""Deployed heads vs invoices on the Revenue page (28 Dec 2026).

Run:  cd backend && python -m pytest tests/test_deployed_invoices.py -q
"""
from __future__ import annotations

import inspect
from datetime import date, datetime, timezone
from io import BytesIO

import pytest
from openpyxl import load_workbook

from models import Customer, Employee, Invoice, PaymentStatus, Project, ProjectEmployee, Timesheet, TimesheetStatus
from services import deployed_invoices as di
from tests.test_revenue_report import db  # noqa: F401 — fixture

TODAY = date(2026, 12, 28)
A, D, S = TimesheetStatus.APPROVED, TimesheetStatus.DRAFT, TimesheetStatus.SUBMITTED


def test_pure_rules():
    assert di.deployed_span(None, None, None, True, None) is None                  # left, no date
    assert di.deployed_span(date(2026, 8, 5), date(2026, 8, 1), date(2026, 9, 9), False, date(2026, 8, 20)) == (
        date(2026, 8, 1), date(2026, 8, 20))
    span = (date(2026, 8, 15), None)
    assert di.days_in(span, date(2026, 8, 1), date(2026, 8, 31)) == (date(2026, 8, 15), date(2026, 8, 31))
    assert di.days_in(span, date(2026, 7, 1), date(2026, 7, 31)) is None
    k = dict(status="Approved", tax=0, fully=False, live_proforma=False, returned=False, total=100.0, running=False)
    assert di.state_of(**k) == "to_raise"
    assert di.state_of(**{**k, "tax": 1, "fully": True}) == "invoiced"
    assert di.state_of(**{**k, "tax": 1}) == "part"
    assert di.state_of(**{**k, "tax": 1, "live_proforma": True}) == "proforma"
    assert di.state_of(**{**k, "returned": True}) == "returned"
    assert di.state_of(**{**k, "total": 0.0}) == "zero"
    assert di.state_of(**{**k, "status": None, "running": True}) == "running"
    assert di.state_of(**{**k, "status": None}) == "not_created"


@pytest.fixture()
def book(db):  # noqa: F811
    s = db
    h, v = Customer(name="HARMAN"), Customer(name="VISTEON")
    s.add_all([h, v]); s.flush()
    p1 = Project(customer_id=h.id, name="IVI"); p2 = Project(customer_id=v.id, name="Cluster")
    sow = Project(customer_id=v.id, name="Fixed", billing_model="SOW")
    s.add_all([p1, p2, sow]); s.flush()
    ids = {}

    def person(name, proj, start=date(2026, 1, 1), **kw):
        e = Employee(first_name=name, email=f"{name}@x.in", employee_code=name[:2]); s.add(e); s.flush()
        s.add(ProjectEmployee(project_id=proj.id, employee_id=e.id, billing_rate=100, onboarding_date=start,
                              billing_date=kw.pop("billing", start), **kw))
        ids[name] = (e, proj)

    def sheet(name, status, month=8, total=100000, **kw):
        e, proj = ids[name]
        t = Timesheet(project_id=proj.id, employee_id=e.id, month=month, year=2026, status=status,
                      approved_figures={"line_items": [{}], "totals": {"sub_total": total}} if status == A else None, **kw)
        s.add(t); s.flush()
        return t

    def inv(number, proj, ts=None, kind="Tax", amount=100000, **kw):
        i = Invoice(invoice_number=number, project_id=proj.id, timesheet_id=ts.id if ts else None, kind=kind,
                    invoice_date=date(2026, 9, 5), sub_total=amount, tax_amount=0, grand_total=amount, paid_amount=0,
                    balance_amount=amount, payment_status=PaymentStatus.UNPAID, **kw)
        s.add(i); s.flush()
        return i

    person("Invoiced", p1); inv("T-1", p1, sheet("Invoiced", A))
    person("Left", p1, is_exit=True, is_active=False, exit_date=date(2026, 8, 20)); inv("T-2", p1, sheet("Left", A))
    person("Split", p1); t = sheet("Split", A); inv("T-3a", p1, t, amount=60000, split_no=1)
    person("Proforma", p1); inv("PI-1", p1, sheet("Proforma", A), kind="Proforma")
    person("Returned", p2); inv("PI-2", p2, sheet("Returned", A), kind="Proforma",
                                returned_at=datetime(2026, 9, 9, tzinfo=timezone.utc))
    person("Approved", p2); sheet("Approved", A)
    person("Submitted", p2); sheet("Submitted", S)
    person("Draft", p2); sheet("Draft", D)
    person("Nosheet", p2)
    person("Fixed", sow)
    person("Later", p1, start=date(2026, 9, 1))                              # not deployed in August
    person("Gone", p1, is_exit=True, is_active=False, exit_date=date(2026, 7, 31))
    person("Free", p1, start=date(2026, 8, 1), billing=date(2026, 9, 1))
    person("Cycle", p2, start=date(2026, 8, 25))                             # Aug days sit on the September sheet
    sheet("Cycle", D, month=9, period_start_date=date(2026, 8, 21), period_end_date=date(2026, 9, 20))
    m = inv("M-1", p1); m.invoice_date = date(2026, 8, 10)                   # by hand
    inv("T-9", p1, sheet("Gone", A))                                         # a sheet for somebody already gone
    s.commit()
    s.info["ids"] = (h, v, p1, p2)
    return s


def test_every_deployed_head_of_the_month_and_its_invoice(book):
    d = di.deployed_invoices(book, "2026-08", today=TODAY)
    states = {r["employee"]: r["state"] for r in d["rows"]}
    assert states == {
        "Invoiced": "invoiced", "Left": "invoiced", "Split": "part", "Proforma": "proforma", "Returned": "returned",
        "Approved": "to_raise", "Submitted": "awaiting_approval", "Draft": "not_submitted", "Nosheet": "not_created",
        "Fixed": "sow", "Free": "before_billing", "Cycle": "other_sheet"}
    c = d["counts"]
    assert (c["heads"], c["expected"], c["invoiced"], c["pending"], c["not_needed"]) == (12, 9, 2, 7, 3)
    # Every tax invoice of the page is accounted for: on a head, or named with the reason.
    assert d["invoices_total"] == 5 and c["invoices"] == 3
    assert {o["number"]: o["reason"] for o in d["other_invoices"]} == {
        "M-1": "Raised by hand, no timesheet", "T-9": "Not on the project in Aug 2026"}
    split = next(r for r in d["rows"] if r["employee"] == "Split")
    assert split["amount"] == 60000 and split["waiting_amount"] == 40000
    left = next(r for r in d["rows"] if r["employee"] == "Left")
    assert left["to"] == "2026-08-20" and not left["full_month"]


def test_the_total_is_the_invoice_trackers(book):
    from services.revenue_invoice_tracker import invoice_tracker
    for q in ({}, {"customer_id": book.info["ids"][0].id}, {"project_id": book.info["ids"][3].id}):
        assert di.deployed_invoices(book, "2026-08", today=TODAY, **q)["invoices_total"] == \
            invoice_tracker(book, "2026-08", today=TODAY, **q)["count"]


def test_filters_quarter_and_the_running_month(book, monkeypatch):
    h, v, p1, p2 = book.info["ids"]
    assert {r["customer"] for r in di.deployed_invoices(book, "2026-08", customer_id=h.id, today=TODAY)["rows"]} == {"HARMAN"}
    assert {r["project"] for r in di.deployed_invoices(book, "2026-08", project_id=p2.id, today=TODAY)["rows"]} == {"Cluster"}
    q = di.deployed_invoices(book, "2026-08", "quarter", today=TODAY)               # Jul – Sep
    assert [r["month"] for r in q["rows"] if r["employee"] == "Nosheet"] == ["2026-07", "2026-08", "2026-09"]
    # A quarter still running lists only the months begun; the open month is "still running".
    now = di.deployed_invoices(book, "2026-08", "quarter", today=date(2026, 8, 10))
    assert {r["month"] for r in now["rows"]} == {"2026-07", "2026-08"}
    assert next(r for r in now["rows"] if r["employee"] == "Nosheet" and r["month"] == "2026-08")["state"] == "running"
    monkeypatch.setenv("BILLING_DATA_START_MONTH", "2026-09")
    early = di.deployed_invoices(book, "2026-08", today=TODAY)
    assert early["rows"] == [] and early["not_counted_before"] == "September 2026"


def test_excel_and_route(book):
    from routers.crm import reports
    from services.revenue_export import build_deployed_workbook
    d = di.deployed_invoices(book, "2026-08", today=TODAY)
    wb = load_workbook(BytesIO(build_deployed_workbook(d)))
    assert wb.sheetnames == ["Deployed vs invoices", "Other invoices"] and wb.worksheets[0].max_row == 14
    only = load_workbook(BytesIO(build_deployed_workbook(d, "pending")))
    assert only.sheetnames == ["Deployed vs invoices"] and only.worksheets[0].max_row == 9
    assert "REVENUE_READ" in inspect.getsource(reports.revenue_deployed_invoices)
