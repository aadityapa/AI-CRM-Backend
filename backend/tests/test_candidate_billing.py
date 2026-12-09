"""Reports ▸ Candidate Billing Data (9 Dec 2026).

Run:  cd backend && python -m pytest tests/test_candidate_billing.py -q
"""
from __future__ import annotations

import importlib
import inspect
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import ARRAY, INET, JSONB, UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool


@compiles(JSONB, "sqlite")
def _j(e, c, **k):  # noqa: ANN001
    return "JSON"


@compiles(ARRAY, "sqlite")
def _a(e, c, **k):  # noqa: ANN001
    return "JSON"


@compiles(UUID, "sqlite")
def _u(e, c, **k):  # noqa: ANN001
    return "VARCHAR(36)"


@compiles(INET, "sqlite")
def _i(e, c, **k):  # noqa: ANN001
    return "VARCHAR(64)"


for _m in [
    "base", "rbac", "customers", "opportunities", "projects", "leave", "timesheets",
    "finance", "hr", "candidates", "masters", "requirements", "profiles", "resumes",
    "ai_links", "scheduling", "user_profiles", "template_requests", "access_templates",
]:
    importlib.import_module(f"models.{_m}")

from models.base import Base  # noqa: E402
from services import candidate_billing as cb  # noqa: E402

TODAY = date(2026, 11, 26)


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    s = Session(bind=engine, future=True)
    from models.base import users_table_stub
    s.execute(users_table_stub.insert().values(id=1))
    s.commit()
    try:
        yield s
    finally:
        s.close()


def _seed(db):
    from models import Customer, Employee, Invoice, Project, ProjectEmployee, Timesheet, TimesheetStatus
    uno, harman = Customer(name="Uno Minda"), Customer(name="Harman")
    db.add_all([uno, harman])
    db.flush()
    p1 = Project(name="CREAT T&M", customer_id=uno.id)
    p2 = Project(name="Harman ADAS", customer_id=harman.id)
    a = Employee(first_name="Aakash", last_name="Malwade", email="a@karnex.in", employee_code="K101")
    b = Employee(first_name="Bina", last_name="Rao", email="b@karnex.in", employee_code="K102")
    c = Employee(first_name="Chetan", last_name="Iyer", email="c@karnex.in", employee_code="K103")
    db.add_all([p1, p2, a, b, c])
    db.flush()
    now = datetime(2026, 11, 20, tzinfo=timezone.utc)
    sheets = {
        "draft_old": Timesheet(project_id=p1.id, employee_id=a.id, year=2026, month=10, status=TimesheetStatus.DRAFT),
        "draft_now": Timesheet(project_id=p1.id, employee_id=a.id, year=2026, month=11, status=TimesheetStatus.DRAFT),
        "rejected": Timesheet(project_id=p1.id, employee_id=b.id, year=2026, month=10,
                              status=TimesheetStatus.REJECTED, rejection_reason="Leave on 3 Oct missing"),
        "submitted": Timesheet(project_id=p2.id, employee_id=c.id, year=2026, month=10,
                               status=TimesheetStatus.SUBMITTED, submitted_at=now - timedelta(days=6)),
        "approved": Timesheet(project_id=p2.id, employee_id=c.id, year=2026, month=9,
                              status=TimesheetStatus.APPROVED, approved_at=now - timedelta(days=3),
                              approved_figures={"totals": {"sub_total": 250000}}),
        "with_pi": Timesheet(project_id=p1.id, employee_id=b.id, year=2026, month=9,
                             status=TimesheetStatus.APPROVED, approved_at=now - timedelta(days=10),
                             approved_figures={"totals": {"sub_total": 200000}}),
        "returned": Timesheet(project_id=p1.id, employee_id=a.id, year=2026, month=9,
                              status=TimesheetStatus.APPROVED, approved_at=now - timedelta(days=12),
                              approved_figures={"totals": {"sub_total": 180000}}),
        "done": Timesheet(project_id=p2.id, employee_id=c.id, year=2026, month=8,
                          status=TimesheetStatus.APPROVED, approved_at=now - timedelta(days=40),
                          approved_figures={"totals": {"sub_total": 100}}),
    }
    db.add_all(sheets.values())
    db.flush()
    db.add_all([
        Invoice(invoice_number="PI-2026-010", proforma_number="PI-2026-010", kind="Proforma",
                project_id=p1.id, timesheet_id=sheets["with_pi"].id, invoice_date=date(2026, 11, 18),
                sub_total=200000, tax_amount=36000, grand_total=236000),
        Invoice(invoice_number="PI-2026-008", proforma_number="PI-2026-008", kind="Proforma",
                project_id=p1.id, timesheet_id=sheets["returned"].id, invoice_date=date(2026, 11, 10),
                sub_total=180000, tax_amount=32400, grand_total=212400,
                returned_at=now - timedelta(days=2), returned_reason="Wrong PO", returned_by=1),
        Invoice(invoice_number="INV-2026-050", kind="Tax", project_id=p2.id, timesheet_id=sheets["done"].id,
                invoice_date=date(2026, 9, 5), sub_total=100, tax_amount=18, grand_total=118),
    ])
    # An assignment with no October sheet at all.
    db.add(ProjectEmployee(project_id=p2.id, employee_id=b.id, onboarding_date=date(2026, 10, 1),
                           billing_date=date(2026, 10, 1), billing_rate=100000, is_active=True))
    db.commit()
    return {"uno": uno, "harman": harman, "p1": p1, "p2": p2, "a": a, "b": b, "c": c}



def _entries(db, sheet, hours, days):
    from models.timesheets import TimesheetEntry
    for i in range(int(days)):
        db.add(TimesheetEntry(timesheet_id=sheet.id, entry_date=date(sheet.year, sheet.month, i + 1),
                              hours_worked=hours / days, billable_hours=hours / days, billable_days=1))


def test_pure_window_and_label():
    assert cb.billing_month_label(2026, 7) == "Jul-26"
    assert cb.window("fy", "2026-07", None, None)[:2] == ((2026, 4), (2027, 3))
    assert cb.window("fy", "2027-02", None, None)[:2] == ((2026, 4), (2027, 3))
    assert cb.window("quarter", "2026-11", None, None)[:2] == ((2026, 10), (2026, 12))
    assert cb.window("custom", None, "2026-05", "2026-08", None)[:2] == ((2026, 5), (2026, 8))
    with pytest.raises(ValueError):
        cb.window("custom", None, "2026-09", "2026-08")


def test_rows_hours_days_and_filters(db, monkeypatch):
    s = _seed(db)
    from models import Timesheet
    sheets = db.query(Timesheet).all()
    approved = [t for t in sheets if str(getattr(t.status, "value", t.status)) == "Approved"]
    for t in sheets:
        _entries(db, t, 176, 22)
    db.commit()
    out = cb.candidate_billing(db, period="fy", anchor="2026-09", sort="employee")
    assert len(out["rows"]) == len([t for t in approved if (t.year, t.month) >= (2026, 4)])
    r = next(x for x in out["rows"] if x["billing_month"] == "Sep-26" and x["resource"] == "Aakash Malwade")
    assert r["emp_id"] == "K101" and r["client"] == "Uno Minda" and r["hours"] == 176 and r["days"] == 22
    assert r["invoice_state"] == "none"            # its Proforma was returned
    done = next(x for x in out["rows"] if x["billing_month"] == "Aug-26")
    assert done["invoice"] == "INV-2026-050" and done["invoice_state"] == "invoiced"
    assert out["totals"]["hours"] == 176 * len(out["rows"])
    only = cb.candidate_billing(db, period="fy", anchor="2026-09", customer_id=s["harman"].id)
    assert {x["client"] for x in only["rows"]} == {"Harman"}
    assert {c["name"] for c in only["options"]["customers"]} == {"Uno Minda", "Harman"}
    allst = cb.candidate_billing(db, period="all", statuses=list(cb.STATUSES))
    assert len(allst["rows"]) == len(sheets)
    inv = cb.candidate_billing(db, period="all", invoiced="yes")
    assert [x["billing_month"] for x in inv["rows"]] == ["Aug-26"]
    g = cb.candidate_billing(db, period="all", group_by="customer")
    assert sum(x["totals"]["rows"] for x in g["groups"]) == len(g["rows"])
    assert "Emp ID,Client,Resource Name,Billing Month,Hours,Days" in cb.to_csv(g["rows"])
    assert cb.to_xlsx(g["rows"], "All months", g["totals"])[:2] == b"PK"
