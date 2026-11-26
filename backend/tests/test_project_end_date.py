"""Change a project's last working day (24 Nov 2026) — `services.project_end_date`.

A project can now be closed with a LAST WORKING DAY and a reason. A future day
is scheduled (assignments capped, team keeps working), a past day closes at
once, and the daily job exits the team the day after. Everything runs on
in-memory SQLite with the usual Postgres-type shims.
"""
from __future__ import annotations

import importlib
import inspect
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
    Customer, Employee, EmployeeProjectHistory, Project, ProjectEmployee, ProjectStatus,
    Timesheet, TimesheetStatus,
)
from services import project_closure as pc  # noqa: E402
from services import project_end_date as ped  # noqa: E402
from models import TimesheetEntry  # noqa: E402

TODAY = date(2026, 9, 25)
REASON = "Customer ended the engagement"


@pytest.fixture()
def db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    s = Session(bind=engine, future=True)
    from models.base import users_table_stub
    s.execute(users_table_stub.insert().values(id=1))
    s.commit()
    # Mail is exercised elsewhere; here we only record that it was asked for.
    sent: list[str] = []
    monkeypatch.setattr(pc, "_notify", lambda db, project, **kw: sent.append(kw["event"]))
    s.info["sent"] = sent
    try:
        yield s
    finally:
        s.close()


@pytest.fixture()
def team(db):
    cust = Customer(name="HARMAN"); db.add(cust); db.flush()
    proj = Project(customer_id=cust.id, name="Infotainment"); db.add(proj); db.flush()
    people = []
    for i, (name, onboard, exit_on) in enumerate([
        ("Asha", date(2026, 1, 5), None),
        ("Ravi", date(2026, 3, 1), date(2026, 10, 10)),   # planned exit AFTER the close
        ("Meena", date(2026, 2, 1), date(2026, 9, 20)),   # planned exit BEFORE the close
    ]):
        emp = Employee(first_name=name, email=f"{name.lower()}@karnex.in"); db.add(emp); db.flush()
        pe = ProjectEmployee(project_id=proj.id, employee_id=emp.id, billing_rate=100000,
                             onboarding_date=onboard, exit_date=exit_on)
        db.add(pe); db.flush()
        db.add(EmployeeProjectHistory(employee_id=emp.id, project_id=proj.id, start_date=onboard))
        people.append((emp, pe))
    db.commit()
    return proj, people



class _U:
    id = 1
    full_name = "Admin"


def _close(db, proj, end):
    pc.schedule_project_close(db, proj, end_date=end, reason=REASON, user_id=1, today=TODAY)
    db.commit()


def test_new_exit_date_rules():
    o, n = date(2026, 6, 30), date(2026, 8, 31)
    assert ped.new_exit_date(o, o, n, None) == n                       # capped at the old day → new day
    assert ped.new_exit_date(o, o, n, "2026-07-15") == date(2026, 7, 15)  # its own plan stays
    assert ped.new_exit_date(date(2026, 6, 10), o, n, None) is None     # left earlier — untouched
    assert ped.new_exit_date(o, o, date(2026, 6, 15), None) == date(2026, 6, 15)
    assert ped.new_exit_date(date(2026, 6, 10), o, date(2026, 6, 15), None) is None
    assert ped.months_between(date(2026, 6, 30), date(2026, 9, 2)) == [(2026, 6), (2026, 7), (2026, 8), (2026, 9)]


def test_extending_a_closed_project_into_the_future_brings_the_team_back(db, team):
    proj, people = team
    _close(db, proj, date(2026, 7, 31))
    assert pc.closure_state(proj) == pc.STATE_CLOSED
    (asha, pa), (ravi, pr), (meena, pm) = people
    assert pa.is_exit and pa.exit_date == date(2026, 7, 31)
    out = ped.change_end_date(db, proj, new_end=date(2026, 10, 31), reason="Customer renewed the PO",
                              user=_U(), today=TODAY)
    db.commit()
    assert proj.end_date == date(2026, 10, 31)
    assert pc.closure_state(proj) == pc.STATE_SCHEDULED and proj.closed_at is None
    assert proj.status == ProjectStatus.ACTIVE
    assert not pa.is_exit and pa.is_active and pa.exit_date == date(2026, 10, 31)
    assert pr.exit_date == date(2026, 10, 10)          # its own later plan comes back
    # Meena's own plan (20 Sep) was capped by the close; it comes back — and is past.
    assert pm.exit_date == date(2026, 9, 20) and pm.is_exit
    hist = db.query(EmployeeProjectHistory).filter_by(employee_id=asha.id).one()
    assert hist.end_date is None
    # Draft sheets from the old last month through this month, days generated.
    sheets = db.query(Timesheet).filter_by(employee_id=asha.id).order_by(Timesheet.month).all()
    assert [(t.month, getattr(t.status, "value", t.status)) for t in sheets] == [
        (7, "Draft"), (8, "Draft"), (9, "Draft")]
    assert db.query(TimesheetEntry).filter_by(timesheet_id=sheets[1].id).count() == 31
    assert "Asha · Aug 2026" in out["draft_created"]


def test_extending_in_the_past_keeps_it_closed_and_opens_draft_sheets(db, team):
    proj, people = team
    _close(db, proj, date(2026, 6, 30))
    (asha, pa), *_ = people
    ped.change_end_date(db, proj, new_end=date(2026, 8, 31), reason="PO extended to August",
                        user=_U(), today=TODAY)
    db.commit()
    assert pc.closure_state(proj) == pc.STATE_CLOSED
    assert pa.is_exit and pa.exit_date == date(2026, 8, 31)
    assert db.query(EmployeeProjectHistory).filter_by(employee_id=asha.id).one().end_date == date(2026, 8, 31)
    months = [t.month for t in db.query(Timesheet).filter_by(employee_id=asha.id).order_by(Timesheet.month)]
    assert months == [6, 7, 8]
    aug = db.query(Timesheet).filter_by(employee_id=asha.id, month=8).one()
    assert db.query(TimesheetEntry).filter_by(timesheet_id=aug.id).count() == 31


def test_an_earlier_day_drops_untouched_sheets_and_a_locked_one_blocks(db, team):
    proj, people = team
    _close(db, proj, date(2026, 8, 31))
    (asha, pa), *_ = people
    # A Draft for August and an Approved one for July.
    db.add(Timesheet(project_id=proj.id, employee_id=asha.id, project_employee_id=pa.id,
                     year=2026, month=8, status=TimesheetStatus.DRAFT))
    db.add(Timesheet(project_id=proj.id, employee_id=asha.id, project_employee_id=pa.id,
                     year=2026, month=7, status=TimesheetStatus.APPROVED))
    db.commit()
    with pytest.raises(pc.ClosureConflict):
        ped.change_end_date(db, proj, new_end=date(2026, 6, 30), reason="Ended earlier than planned",
                            user=_U(), today=TODAY)
    db.rollback()
    out = ped.change_end_date(db, proj, new_end=date(2026, 7, 31), reason="Ended earlier than planned",
                              user=_U(), today=TODAY)
    db.commit()
    assert pa.exit_date == date(2026, 7, 31)
    assert out["sheets_removed"] == 1
    assert [t.month for t in db.query(Timesheet).filter_by(employee_id=asha.id)] == [7]


def test_refusals(db, team):
    proj, _ = team
    with pytest.raises(pc.ClosureConflict):
        ped.change_end_date(db, proj, new_end=date(2026, 9, 1), reason="no end yet so refuse",
                            user=_U(), today=TODAY)
    _close(db, proj, date(2026, 7, 31))
    with pytest.raises(pc.ClosureError):
        ped.change_end_date(db, proj, new_end=date(2026, 9, 1), reason="short", user=_U(), today=TODAY)
    with pytest.raises(pc.ClosureError):
        ped.change_end_date(db, proj, new_end=date(2026, 7, 31), reason="the same day again",
                            user=_U(), today=TODAY)
    p = ped.preview(db, proj, date(2026, 9, 30), today=TODAY)
    assert p["direction"] == "later" and p["draft_months"] == ["Jul 2026", "Aug 2026", "Sep 2026"]
