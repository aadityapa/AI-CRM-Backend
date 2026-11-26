"""Invoices ▸ Pending (26 Nov 2026): every timesheet / Proforma that has not
yet become a tax invoice, at the step it is stuck on.

Run:  cd backend && python -m pytest tests/test_pending_billing.py -q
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
from services import pending_billing as pb  # noqa: E402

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


def _by_stage(rows):
    out: dict[str, list] = {}
    for r in rows:
        out.setdefault(r["stage"], []).append(r)
    return out


def test_every_step_before_the_tax_invoice_is_listed(db, monkeypatch):
    monkeypatch.setenv("BILLING_DATA_START_MONTH", "2026-03")
    _seed(db)
    out = pb.pending_billing(db, pb.PendingFilters(limit=100), today=TODAY)
    st = _by_stage(out["rows"])
    assert [r["employee"] for r in st["not_submitted"]] == ["Aakash Malwade"]   # Oct only; Nov still running
    assert st["rejected"][0]["note"] == "Leave on 3 Oct missing"
    assert st["awaiting_approval"][0]["employee"] == "Chetan Iyer"
    assert st["awaiting_approval"][0]["waiting_days"] == 12
    assert st["awaiting_approval"][0]["next_owner"] == "GM"
    assert [r["amount"] for r in st["to_raise"]] == [250000]
    assert st["proforma"][0]["proforma_number"] == "PI-2026-010"
    assert st["proforma"][0]["amount"] == 236000
    assert st["returned"][0]["note"] == "Wrong PO"
    assert [(r["employee"], r["month"]) for r in st["not_created"]] == [("Bina Rao", "2026-10")]
    # The fully invoiced sheet is not pending; a sheet with a live PI is not "to raise".
    keys = {r["key"] for r in out["rows"]}
    assert not any(r["stage"] == "to_raise" and r["employee"] == "Bina Rao" for r in out["rows"])
    assert len(keys) == len(out["rows"])
    assert out["meta"]["counts"]["proforma"] == {"count": 1, "amount": 236000.0}


def test_filters_narrow_rows_and_counts_but_never_the_options(db, monkeypatch):
    monkeypatch.setenv("BILLING_DATA_START_MONTH", "2026-03")
    s = _seed(db)
    out = pb.pending_billing(db, pb.PendingFilters(customer_id=s["harman"].id, limit=100), today=TODAY)
    assert {r["customer"] for r in out["rows"]} == {"Harman"}
    assert out["meta"]["counts"]["proforma"]["count"] == 0
    assert {c["name"] for c in out["meta"]["options"]["customers"]} == {"Uno Minda", "Harman"}
    only = pb.pending_billing(db, pb.PendingFilters(stage=("awaiting_approval",), limit=100), today=TODAY)
    assert [r["stage"] for r in only["rows"]] == ["awaiting_approval"]
    assert only["meta"]["counts"]["rejected"]["count"] == 1          # counts ignore the stage
    found = pb.pending_billing(db, pb.PendingFilters(search="k103", limit=100), today=TODAY)
    assert {r["employee"] for r in found["rows"]} == {"Chetan Iyer"}
    month = pb.pending_billing(db, pb.PendingFilters(month="2026-09", limit=100), today=TODAY)
    assert {r["month"] for r in month["rows"]} == {"2026-09"}


def test_pure_rules():
    assert pb.parse_stages("proforma,awaiting_approval") == ("awaiting_approval", "proforma")
    with pytest.raises(ValueError):
        pb.parse_stages("nope")
    with pytest.raises(ValueError):
        pb.parse_month("2026-13")
    assert pb.period_text(2026, 5, date(2026, 4, 21), date(2026, 5, 30)) == "21 Apr – 30 May 2026"
    assert pb.period_text(2026, 5, None, None) is None
    rows = [{"waiting_days": 3, "amount": 5}, {"waiting_days": 9, "amount": 1}]
    assert [r["waiting_days"] for r in pb.sort_rows(rows, "waiting")] == [9, 3]
    assert [r["amount"] for r in pb.sort_rows(rows, "amount")] == [5, 1]
    assert "Stage" in pb.to_csv([]).splitlines()[0]


def test_group_sorts_and_waiting_chips(db, monkeypatch):
    monkeypatch.setenv("BILLING_DATA_START_MONTH", "2026-03")
    _seed(db)
    out = pb.pending_billing(db, pb.PendingFilters(sort="customer", limit=100), today=TODAY)
    names = [r["customer"] for r in out["rows"]]
    assert names == sorted(names, key=str.lower)                       # grouped A→Z
    b = out["meta"]["wait_buckets"]
    assert set(b) == {"under_3", "d3", "d15", "d30"}
    assert b["under_3"] + sum(1 for r in out["rows"] if (r["waiting_days"] or 0) >= 3) == out["meta"]["total"]
    # The 15+ chip still counts the 3+ rows while 15+ is the filter on.
    only = pb.pending_billing(db, pb.PendingFilters(waiting_min=15, limit=100), today=TODAY)
    assert only["meta"]["wait_buckets"]["d3"] == b["d3"]
    assert all((r["waiting_days"] or 0) >= 15 for r in only["rows"])
    assert pb.wait_buckets([{"waiting_days": 0}, {"waiting_days": 20}, {"waiting_days": 40}]) == \
        {"under_3": 1, "d3": 2, "d15": 2, "d30": 1}


def test_route_is_declared_before_the_invoice_id_route_and_gated():
    from routers.crm import finance
    src = inspect.getsource(finance)
    assert src.index('"/invoices/pending-work"') < src.index('@router.get("/invoices/{invoice_id}")')
    assert "PENDING_READ" in inspect.getsource(finance.invoices_pending_work)
    assert "refuse_employee_only" in inspect.getsource(finance.PENDING_READ)
