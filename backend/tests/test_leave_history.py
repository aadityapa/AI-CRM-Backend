"""Leave history — HR sees everyone, a manager their own people (30 Dec 2026).

Run:  cd backend && python -m pytest tests/test_leave_history.py -q
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

from tests.test_ta_decision import db  # noqa: F401
from models import CompanyLeavePolicy, Employee, LeaveApplication, LeavePolicyType
from services import leave_history as lh

TODAY = date(2026, 12, 30)


def _emp(db, first, mgr=None, **kw):
    e = Employee(first_name=first, last_name="X", email=f"{first.lower()}@karnex.in", is_active=True,
                 employee_code=f"E-{first}", reporting_manager_id=mgr.id if mgr else None, **kw)
    db.add(e); db.flush()
    return e


def _leave(db, emp, t, start, end, days, status="Approved", **kw):
    a = LeaveApplication(employee_id=emp.id, leave_type_id=t.id, from_date=start, to_date=end,
                         days=Decimal(str(days)), status=status, applied_at=datetime.now(timezone.utc),
                         leave_period_type=kw.pop("period", "Multi_Day" if end > start else "Full_Day"), **kw)
    db.add(a); db.flush()
    return a


def _book(db):
    t = LeavePolicyType(name="Leave"); db.add(t); db.flush()
    pol = CompanyLeavePolicy(name="Trainees", targets=[], is_default=True, approval_mode="any",
                             count_weekends=False, is_active=True)
    db.add(pol); db.flush()
    boss = _emp(db, "Boss"); lead = _emp(db, "Lead", boss); dev = _emp(db, "Dev", lead)
    other = _emp(db, "Other")
    # Wed 30 Dec 2026 – Mon 4 Jan 2027: 2 working days in 2026, 2 in 2027
    cross = _leave(db, dev, t, date(2026, 12, 30), date(2027, 1, 4), 4, company_policy_id=pol.id)
    half = _leave(db, lead, t, date(2026, 11, 3), date(2026, 11, 3), 0.5, period="Half_Day", company_policy_id=pol.id)
    gone = _leave(db, other, t, date(2026, 5, 4), date(2026, 5, 4), 1, status="Rejected")
    db.commit()
    return boss, lead, dev, other, cross, half, gone


def test_split_year_keeps_only_that_year():
    assert lh.split_year({"2026-12": 0.1 + 0.2, "2027-01": 1, "2026-11": 0}, 2026) == {"2026-12": 0.3}
    assert lh.clean_year(None, TODAY) == 2026 and lh.clean_year(1900, TODAY) == 2026
    assert lh.clean_year(2025, TODAY) == 2025


def test_hr_sees_everyone_and_a_leave_over_new_year_is_split(db):
    boss, lead, dev, other, cross, half, gone = _book(db)
    rows, meta = lh.history(db, 2026, today=TODAY)
    by = {r["id"]: r for r in rows}
    assert set(by) == {cross.id, half.id, gone.id}
    assert by[cross.id]["by_month"] == {"2026-12": 2.0} and by[cross.id]["days_in_year"] == 2.0
    assert by[half.id]["by_month"] == {"2026-11": 0.5}
    assert by[cross.id]["manager"] == {"id": lead.id, "name": "Lead X"}
    assert meta["years"] == [2027, 2026] and meta["people"] == [] and not meta["truncated"]
    rows27, _ = lh.history(db, 2027, today=TODAY)
    assert [r["by_month"] for r in rows27] == [{"2027-01": 2.0}]


def test_people_who_left_stay_in_hrs_history(db):
    _, _, _, other, _, _, gone = _book(db)
    other.is_active = False; db.commit()
    rows, _ = lh.history(db, 2026, today=TODAY)
    assert next(r for r in rows if r["id"] == gone.id)["employee_active"] is False


def test_a_manager_sees_only_their_people(db):
    boss, lead, dev, other, cross, half, gone = _book(db)
    rows, meta = lh.history(db, 2026, employee_ids={lead.id, dev.id}, rm_ids=[boss.id], today=TODAY)
    assert {r["id"] for r in rows} == {cross.id, half.id}
    assert [p["name"] for p in meta["people"]] == ["Dev X", "Lead X"]      # also those with no leave
    # nobody on the team = nothing, never everybody
    rows, meta = lh.history(db, 2026, employee_ids=set(), rm_ids=[], today=TODAY)
    assert rows == [] and meta["people"] == [] and meta["years"] == [2026]


def test_a_request_sent_to_the_manager_stays_after_the_person_moves(db):
    boss, lead, dev, other, cross, half, gone = _book(db)
    gone.rm_employee_id = boss.id; db.commit()
    rows, _ = lh.history(db, 2026, employee_ids={lead.id}, rm_ids=[boss.id], today=TODAY)
    assert {r["id"] for r in rows} == {half.id, gone.id}


def test_the_routes_are_gated():
    import inspect
    from routers.crm import leave_desk as r
    assert "Depends(HR_READ)" in inspect.getsource(r.hr_history)
    src = inspect.getsource(r.team_history)
    assert "team_ids(db, emp)" in src and "employee_ids=set(team)" in src
