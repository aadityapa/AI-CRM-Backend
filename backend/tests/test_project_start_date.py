"""Change a project's START date from Edit project (24 Nov 2026) — `services.project_start_date`.

The start is the team's earliest onboarding. Moving it earlier moves the chosen
people's onboarding (billing date, first rate, history) and opens Draft
timesheets from the new month; moving it later removes untouched sheets before
it, and a locked one blocks.
"""
from __future__ import annotations

import importlib
from datetime import date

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
    return "CHAR(36)"


@compiles(INET, "sqlite")
def _i(e, c, **k):  # noqa: ANN001
    return "VARCHAR(45)"


for _m in [
    "base", "rbac", "customers", "opportunities", "projects", "leave", "timesheets",
    "finance", "hr", "candidates", "masters", "requirements", "profiles", "resumes",
    "ai_links", "scheduling", "user_profiles", "template_requests", "access_templates",
]:
    importlib.import_module(f"models.{_m}")

from models.base import Base  # noqa: E402
from models import (  # noqa: E402
    Customer, Employee, EmployeeProjectHistory, Project, ProjectEmployee, ProjectEmployeeRate,
    Timesheet, TimesheetEntry, TimesheetStatus,
)
from services import project_start_date as psd  # noqa: E402

TODAY = date(2026, 9, 25)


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


@pytest.fixture()
def team(db):
    cust = Customer(name="VISTEON"); db.add(cust); db.flush()
    proj = Project(customer_id=cust.id, name="Telematics - Testing"); db.add(proj); db.flush()
    people = []
    for name, onboard in (("Ruthvika", date(2026, 7, 1)), ("Kiran", date(2026, 8, 15))):
        emp = Employee(first_name=name, email=f"{name.lower()}@karnex.in"); db.add(emp); db.flush()
        pe = ProjectEmployee(project_id=proj.id, employee_id=emp.id, billing_rate=100000,
                             onboarding_date=onboard, billing_date=onboard)
        db.add(pe); db.flush()
        db.add(ProjectEmployeeRate(project_employee_id=pe.id, effective_from=onboard, rate=100000))
        db.add(EmployeeProjectHistory(employee_id=emp.id, project_id=proj.id, start_date=onboard))
        people.append((emp, pe))
    db.commit()
    return proj, people


class _U:
    id = 1
    full_name = "Admin"


def test_pure_rules():
    assert psd.project_start([None, date(2026, 7, 1), date(2026, 5, 2)]) == date(2026, 5, 2)
    assert psd.project_start([None]) is None
    assert psd.default_pick(date(2026, 7, 1), date(2026, 7, 1)) and psd.default_pick(None, date(2026, 7, 1))
    assert not psd.default_pick(date(2026, 8, 1), date(2026, 7, 1))
    assert psd.new_billing_date(None, date(2026, 7, 1), date(2026, 4, 1)) == date(2026, 4, 1)
    assert psd.new_billing_date(date(2026, 7, 1), date(2026, 7, 1), date(2026, 4, 1)) == date(2026, 4, 1)
    assert psd.new_billing_date(date(2026, 7, 20), date(2026, 7, 1), date(2026, 4, 1)) == date(2026, 7, 20)
    assert psd.new_billing_date(date(2026, 7, 1), date(2026, 6, 1), date(2026, 8, 1)) == date(2026, 8, 1)


def test_preview_shows_start_and_who_moves(db, team):
    proj, people = team
    p = psd.preview(db, proj, today=TODAY)
    assert p["start_date"] == "2026-07-01"
    picked = {t["name"]: t["picked"] for t in p["team"]}
    assert picked == {"Ruthvika": True, "Kiran": False}
    p = psd.preview(db, proj, date(2026, 4, 1), today=TODAY)
    assert p["direction"] == "earlier" and p["ok"]
    assert p["people"][0]["create"] == ["Apr 2026", "May 2026", "Jun 2026", "Jul 2026", "Aug 2026", "Sep 2026"]


def test_an_earlier_start_opens_draft_timesheets_from_that_month(db, team):
    proj, people = team
    (ruth, pr), (kiran, pk) = people
    # July already has a Draft from the old start; it gains nothing (whole month already).
    db.add(Timesheet(project_id=proj.id, employee_id=ruth.id, project_employee_id=pr.id,
                     year=2026, month=7, status=TimesheetStatus.APPROVED))
    db.commit()
    out = psd.change_start_date(db, proj, new_start=date(2026, 4, 10), pe_ids=None,
                                reason="Customer confirmed April start", user=_U(), today=TODAY)
    db.commit()
    assert pr.onboarding_date == date(2026, 4, 10) and pr.billing_date == date(2026, 4, 10)
    assert pk.onboarding_date == date(2026, 8, 15)          # joined later — untouched
    rate = db.query(ProjectEmployeeRate).filter_by(project_employee_id=pr.id).one()
    assert rate.effective_from == date(2026, 4, 10)
    assert db.query(EmployeeProjectHistory).filter_by(employee_id=ruth.id).one().start_date == date(2026, 4, 10)
    sheets = {t.month: t for t in db.query(Timesheet).filter_by(employee_id=ruth.id)}
    assert sorted(sheets) == [4, 5, 6, 7, 8, 9]
    assert getattr(sheets[7].status, "value", sheets[7].status) == "Approved"   # locked sheet left alone
    assert db.query(TimesheetEntry).filter_by(timesheet_id=sheets[4].id).count() == 21   # 10–30 Apr
    assert db.query(TimesheetEntry).filter_by(timesheet_id=sheets[5].id).count() == 31
    assert "Ruthvika · Apr 2026" in out["draft_created"] and len(out["draft_created"]) == 5


def test_a_later_start_removes_untouched_sheets_and_a_locked_one_blocks(db, team):
    proj, people = team
    (ruth, pr), _ = people
    db.add(Timesheet(project_id=proj.id, employee_id=ruth.id, project_employee_id=pr.id,
                     year=2026, month=7, status=TimesheetStatus.DRAFT))
    db.add(Timesheet(project_id=proj.id, employee_id=ruth.id, project_employee_id=pr.id,
                     year=2026, month=8, status=TimesheetStatus.APPROVED))
    db.commit()
    with pytest.raises(psd.StartDateConflict):
        psd.change_start_date(db, proj, new_start=date(2026, 8, 10), pe_ids=[pr.id], reason=None,
                              user=_U(), today=TODAY)
    db.rollback()
    out = psd.change_start_date(db, proj, new_start=date(2026, 7, 20), pe_ids=[pr.id], reason=None,
                                user=_U(), today=TODAY)
    db.commit()
    assert pr.onboarding_date == date(2026, 7, 20)
    assert out["sheets_removed"] == []                        # July is the new start month: trimmed, kept
    out = psd.change_start_date(db, proj, new_start=date(2026, 8, 1), pe_ids=[pr.id], reason=None,
                                user=_U(), today=TODAY)
    db.commit()
    assert out["sheets_removed"] == ["Ruthvika · Jul 2026"]


def test_refusals(db, team):
    proj, people = team
    with pytest.raises(psd.StartDateError):
        psd.change_start_date(db, proj, new_start=date(2026, 7, 1), pe_ids=None, reason=None,
                              user=_U(), today=TODAY)          # nobody moves
    (_, pr), _ = people
    pr.exit_date = date(2026, 8, 31); pr.is_exit = True; db.commit()
    with pytest.raises(psd.StartDateError):
        psd.change_start_date(db, proj, new_start=date(2026, 9, 5), pe_ids=[pr.id], reason=None,
                              user=_U(), today=TODAY)
