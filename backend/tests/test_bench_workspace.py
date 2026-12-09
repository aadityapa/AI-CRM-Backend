"""Bench & Deployed + My Workspace + the company resume (23 Nov 2026).

User ask: RMG / GM / CEO track bench and deployed people with their whole
history; RMG gives tasks; every employee logs daily activity and keeps one
resume format; the file is named after the person.

Run:  cd backend && python -m pytest tests/test_bench_workspace.py -q
"""
from __future__ import annotations

import inspect
from datetime import date, timedelta

import pytest
from fastapi import HTTPException

from tests.test_ta_decision import db  # noqa: F401
from crm_deps import CurrentUser
from models import (Customer, Designation, Employee, EmployeeEducation, EmployeeResumeVersion,
                    Project, ProjectEmployee)
from services import bench_desk as bd
from services import employee_resume as er

TODAY = date(2026, 11, 23)
RMG = CurrentUser(id=5, username="rmg", full_name="Rita RMG", roles={"RMG"})
ASHA_LOGIN = CurrentUser(id=11, username="asha", full_name="Asha Rao", email="asha@karnex.in", roles={"Employee"})


# ------------------------------------------------------------------ pure

def test_bench_periods_are_the_gaps_between_assignments():
    j = date(2025, 1, 1)
    # never placed → one period from joining
    assert bd.bench_periods(j, [], TODAY) == [{"start": j, "end": None, "days": (TODAY - j).days + 1}]
    # joined, waited, worked, waited again (still on the bench)
    p = bd.bench_periods(j, [(date(2025, 3, 1), date(2025, 12, 31))], TODAY)
    assert [(x["start"], x["end"]) for x in p] == [(j, date(2025, 2, 28)), (date(2026, 1, 1), None)]
    # overlapping / touching assignments merge; a running one leaves no open period
    p = bd.bench_periods(j, [(date(2025, 1, 1), date(2025, 6, 30)), (date(2025, 7, 1), None)], TODAY)
    assert p == []
    assert bd.bench_bucket(10) == "0_15" and bd.bench_bucket(45) == "31_60" and bd.bench_bucket(90) == "60_plus"


def test_the_resume_is_cleaned_scored_and_named_after_the_person():
    data = er.clean_resume({
        "name": " Abhishek Singh ", "headline": "Automotive Software Tester", "email": "a@x.com",
        "phone": "+91 9", "location": "Pune, India", "summary": "x" * 130, "junk": 1,
        "skills": [{"label": "Automation", "items": "Python, CAPL"}, {"label": "", "items": ""}],
        "projects": [{"title": "IVI", "duration": "1.5 years", "bullets": "- one\n• two\n\n"}],
        "education": [{"institute": "RMD Sinhgad", "degree": "BE", "score": "8.06/10"}],
    })
    assert "junk" not in data and len(data["skills"]) == 1
    assert data["projects"][0]["bullets"] == ["one", "two"]
    assert er.completeness(data)["percent"] == 100
    assert er.completeness({"name": "A"})["missing"][0] == "Headline (your role)"
    assert er.file_stem('Abhishek / Singh?') == "Abhishek Singh" and er.file_stem("") == "Resume"
    docx = er.render_docx(data)
    pdf = er.render_pdf(data)
    assert docx[:2] == b"PK" and pdf[:4] == b"%PDF"
    import io
    from docx import Document
    text = "\n".join(p.text for p in Document(io.BytesIO(docx)).paragraphs)
    for heading in ("PROFESSIONAL SUMMARY", "TECHNICAL SKILLS", "PROJECT DETAILS", "EDUCATION", "Abhishek Singh",
                    "Automation: Python, CAPL", "Project 1: IVI (1.5 years)"):
        assert heading in text


# ------------------------------------------------------------------ the book

def _book(db):
    cust = Customer(name="Harman"); db.add(cust); db.flush()
    proj = Project(customer_id=cust.id, name="IVI Validation"); db.add(proj)
    old = Project(customer_id=cust.id, name="ABS Testing"); db.add(old)
    des = Designation(name="Test Engineer"); db.add(des); db.flush()
    asha = Employee(first_name="Asha", last_name="Rao", email="asha@karnex.in", employee_code="K1",
                    date_of_joining=date(2025, 1, 1), designation_id=des.id, skills=["Python", "CAPL"], user_id=11)
    bala = Employee(first_name="Bala", email="bala@karnex.in", employee_code="K2", date_of_joining=date(2025, 6, 1),
                    skills=["Android"])
    chitra = Employee(first_name="Chitra", email="chitra@karnex.in", employee_code="K3",
                      date_of_joining=date(2026, 11, 1))
    gone = Employee(first_name="Gone", email="gone@karnex.in", is_active=False)
    db.add_all([asha, bala, chitra, gone]); db.flush()
    db.add_all([
        ProjectEmployee(project_id=old.id, employee_id=asha.id, billing_rate=1000, billing_unit="Hourly",
                        onboarding_date=date(2025, 2, 1), exit_date=date(2025, 12, 31), is_exit=True),
        ProjectEmployee(project_id=proj.id, employee_id=bala.id, billing_rate=200000, billing_unit="Monthly",
                        onboarding_date=date(2025, 7, 1), release_date=date(2026, 12, 10)),
    ])
    db.add(EmployeeEducation(employee_id=asha.id, course="BE", university="RMD Sinhgad", end_date=date(2022, 6, 1)))
    db.flush()
    return asha, bala, chitra


def test_bench_and_deployed_lists_with_history(db):
    asha, bala, chitra = _book(db)
    bench = bd.people(db, "bench", today=TODAY)
    assert {r["name"] for r in bench["rows"]} == {"Asha Rao", "Chitra"}       # inactive people never listed
    assert bench["counts"]["bench"] == 2 and bench["counts"]["deployed"] == 1
    a = next(r for r in bench["rows"] if r["id"] == asha.id)
    assert a["bench_since"] == "2026-01-01" and a["bench_days"] == (TODAY - date(2026, 1, 1)).days + 1
    assert a["last_project"]["project"] == "ABS Testing" and a["designation"] == "Test Engineer"
    assert a["has_login"] and bench["rows"][0]["id"] == asha.id               # longest bench first
    dep = bd.people(db, "deployed", today=TODAY)["rows"]
    assert dep[0]["current"][0]["project"] == "IVI Validation" and dep[0]["current"][0]["customer"] == "Harman"
    assert [r["id"] for r in bd.people(db, "bench", search="capl", today=TODAY)["rows"]] == [asha.id]
    assert [r["id"] for r in bd.people(db, "deployed", flag="releasing_30", today=TODAY)["rows"]] == [bala.id]
    with pytest.raises(HTTPException):
        bd.people(db, "everyone", today=TODAY)

    detail = bd.person(db, asha.id, today=TODAY)
    kinds = [(t["kind"], t["start"]) for t in detail["timeline"]]
    assert kinds == [("bench", "2026-01-01"), ("project", "2025-02-01"), ("bench", "2025-01-01")]
    assert detail["education"][0]["university"] == "RMD Sinhgad"


def test_tasks_and_daily_activity(db, monkeypatch):
    asha, _, _ = _book(db)
    told = []
    monkeypatch.setattr(bd, "_tell_employee", lambda _db, emp, t, u: told.append(t.title))
    monkeypatch.setattr(bd, "today_ist", lambda: TODAY)
    t = bd.create_task(db, asha.id, RMG, title="Finish AUTOSAR course", priority="High",
                       due_date=TODAY - timedelta(days=1))
    assert told == ["Finish AUTOSAR course"] and t.assigned_by_name == "Rita RMG"
    with pytest.raises(HTTPException):
        bd.create_task(db, asha.id, RMG, title="x")
    assert bd.people(db, "bench", today=TODAY)["counts"]["tasks_overdue"] == 1

    # the person moves it, never cancels it, and never touches someone else's
    bd.employee_update_task(db, t.id, [asha.id], ASHA_LOGIN, status="Done", progress_note="Completed module 1-4")
    assert t.status == "Done" and t.done_at is not None
    with pytest.raises(HTTPException):
        bd.employee_update_task(db, t.id, [asha.id], ASHA_LOGIN, status="Cancelled", progress_note=None)
    with pytest.raises(HTTPException) as e:
        bd.employee_update_task(db, t.id, [999], ASHA_LOGIN, status="Open", progress_note=None)
    assert e.value.status_code == 404

    a = bd.save_activity(db, asha.id, ASHA_LOGIN, day=TODAY, summary="Studied CAN TP and UDS 0x22", hours=6,
                         task_ids=[t.id, 999], today=TODAY)
    assert a.task_ids == [t.id]
    bd.save_activity(db, asha.id, ASHA_LOGIN, day=TODAY, summary="Rewritten: CAN TP + UDS", today=TODAY)
    assert len(bd.activity_for(db, asha.id, TODAY, TODAY)) == 1               # one entry per day
    for bad in (TODAY + timedelta(days=1), TODAY - timedelta(days=bd.ACTIVITY_BACK_DAYS + 1)):
        with pytest.raises(HTTPException):
            bd.save_activity(db, asha.id, ASHA_LOGIN, day=bad, summary="something long enough", today=TODAY)
    with pytest.raises(HTTPException):
        bd.save_activity(db, asha.id, ASHA_LOGIN, day=TODAY, summary="short", today=TODAY)
    row = next(r for r in bd.people(db, "bench", today=TODAY)["rows"] if r["id"] == asha.id)
    assert row["logged_today"] and row["tasks_open"] == 0


def test_resume_prefills_from_records_then_saves_with_versions(db):
    asha, _, _ = _book(db)
    first = er.load(db, asha)
    assert not first["saved"] and first["data"]["name"] == "Asha Rao"
    assert first["data"]["headline"] == "Test Engineer"
    assert first["data"]["skills"][0]["items"] == "Python, CAPL"
    assert first["data"]["projects"][0]["title"] == "ABS Testing"           # never the customer
    assert first["data"]["education"][0]["institute"] == "RMD Sinhgad"
    assert first["file_name"] == "Asha Rao"
    data = dict(first["data"], summary="Automotive tester " * 10)
    er.save(db, asha, data, ASHA_LOGIN, "first draft")
    er.save(db, asha, dict(data, headline="Senior Tester"), RMG)
    again = er.load(db, asha)
    assert again["saved"] and again["data"]["headline"] == "Senior Tester" and again["updated_by_name"] == "Rita RMG"
    assert [v["by"] for v in again["versions"]] == ["Rita RMG", "Asha Rao"]
    assert db.query(EmployeeResumeVersion).count() == 2
    with pytest.raises(HTTPException):
        er.save(db, asha, {"name": ""}, RMG)


def test_my_workspace_is_only_your_own_record(db):
    from routers.crm import my_workspace as mw
    asha, _, _ = _book(db)
    assert mw._me(db, ASHA_LOGIN).id == asha.id
    with pytest.raises(HTTPException) as e:
        mw._me(db, CurrentUser(id=99, username="x", email="nobody@karnex.in", roles={"Employee"}))
    assert e.value.status_code == 404
    out = mw._private({"timeline": [{"kind": "project", "billing_rate": 1000, "billing_unit": "Hourly", "project": "P"}]})
    assert "billing_rate" not in out["timeline"][0]


def test_routes_and_registry():
    from routers.crm import bench, my_workspace
    from services.access_registry import TABS
    from services.data_backup import DATASETS
    assert {"bench", "my-workspace"} <= set(TABS)
    src = inspect.getsource(bench)
    assert 'screener_or(gated_read(TAB, "RMG"))' in src and 'screener_or(gated_write(TAB, "RMG"))' in src
    assert src.index('"/tasks/{task_id}"') < src.index('"/{employee_id}"')
    assert "gated_read(TAB)" in inspect.getsource(my_workspace)
    tables = {t for d in DATASETS for t in d.tables}
    assert {"employee_tasks", "employee_daily_activity", "employee_resumes", "employee_resume_versions"} <= tables


def test_bench_counts_from_the_trainee_joined_date():
    from types import SimpleNamespace as NS
    emp = NS(trainee_joined_date=date(2026, 7, 6), date_of_joining=date(2026, 12, 7))
    assert bd.karnex_start(emp) == date(2026, 7, 6)
    assert bd.karnex_start(NS(trainee_joined_date=None, date_of_joining=date(2026, 12, 7))) == date(2026, 12, 7)
    p = bd.bench_periods(bd.karnex_start(emp), [], date(2026, 12, 9))
    assert p[0]["start"] == date(2026, 7, 6)
