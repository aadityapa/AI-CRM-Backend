"""An employee's Status switches their Orbit login (30 Dec 2026).

Run:  cd backend && python -m pytest tests/test_employee_login.py -q
"""
from __future__ import annotations

from datetime import date
from types import SimpleNamespace

from sqlalchemy import select, text

from models import Employee, UserAccessLog
from services import employee_login as el
from tests.test_access_safety import db  # noqa: F401  (logins 1 = Admin, 2 + 3 = Sales, 4 = spare)

HR = SimpleNamespace(id=3, full_name="Hema HR", username="hema", is_admin=False)
ADMIN = SimpleNamespace(id=1, full_name="Karan Singh", username="karan", is_admin=True)


def _emp(db, uid=None, email="x@karnex.in", active=True, **kw):
    e = Employee(first_name=kw.pop("first_name", "Bala"), last_name="S", email=email, user_id=uid, is_active=active, **kw)
    db.add(e); db.commit()
    return e


def _on(db, uid):
    return bool(db.execute(text("SELECT is_active FROM registration_data WHERE id = :i"), {"i": uid}).scalar())


def _set(db, e, active, actor=HR):
    was = e.is_active; e.is_active = active
    words = el.status_changed(db, e, was, actor); db.commit()
    return words


def test_inactive_switches_the_login_off_and_active_brings_it_back(db):
    e = _emp(db, 2, portal_access=True)
    assert el.login_state(db, e) == {"username": "u2", "active": True}
    assert _set(db, e, False) == "Orbit login u2 switched off"
    assert not _on(db, 2) and e.portal_access is False and _on(db, 3)
    log = db.execute(select(UserAccessLog)).scalar_one()
    assert (log.action, log.actor_name, log.subject_name) == ("user.deactivated", "Hema HR", "Bala S")
    assert _set(db, e, True) == "Orbit login u2 is on again"
    assert _on(db, 2) and e.portal_access is True


def test_a_login_is_found_by_either_email(db):
    a = _emp(db, None, " U2@Karnex.in ")
    b = _emp(db, None, "b@karnex.in", personal_email="u3@karnex.in")
    _set(db, a, False, ADMIN); _set(db, b, False, ADMIN)
    assert not _on(db, 2) and not _on(db, 3)


def test_a_candidates_interview_account_is_left_alone(db):
    db.execute(text("UPDATE registration_data SET role = 'candidate' WHERE id IN (2, 4)")); db.commit()
    a, b = _emp(db, None, "u2@karnex.in"), _emp(db, None, "u4@karnex.in")   # 2 holds a CRM role, 4 does not
    _set(db, a, False); _set(db, b, False)
    assert not _on(db, 2) and _on(db, 4)


def test_what_an_admin_switched_off_stays_off(db):
    from services import access_audit
    e = _emp(db, 2)
    db.execute(text("UPDATE registration_data SET is_active = 0 WHERE id = 2"))
    access_audit.record(db, actor=ADMIN, action="user.deactivated", target_user_id=2, reason="Test account")
    assert _set(db, e, False) == "" and _set(db, e, True) == "" and not _on(db, 2)


def test_only_an_admin_switches_off_an_admin_login(db):
    e = _emp(db, 1)
    words = _set(db, e, False)
    assert "left on" in words and "Admin" in words and _on(db, 1)
    e2 = _emp(db, None, "u4@karnex.in")
    from models import Role, RoleName, UserRole
    db.add(UserRole(user_id=4, role_id=db.execute(select(Role.id).where(Role.name == RoleName.ADMIN)).scalar_one())); db.commit()
    assert _set(db, e2, False, ADMIN) == "Orbit login u4 switched off"
    # the last Admin can never be switched off this way
    _set(db, e, True)
    assert "left on" in _set(db, e, False, SimpleNamespace(id=9, is_admin=True, full_name="Z", username="z")) and _on(db, 1)


def test_never_your_own_login(db):
    e = _emp(db, 3)
    assert "your own login" in _set(db, e, False) and _on(db, 3)


def test_a_rehired_person_and_somebody_elses_login_are_safe(db):
    old = _emp(db, None, "u2@karnex.in")
    _emp(db, 2, "new@karnex.in")                                     # hired again on a new record
    assert "another active" in _set(db, old, False) and _on(db, 2)
    wrong = _emp(db, 4, "u3@karnex.in", first_name="Spare")           # linked to 4, carries 3's mail
    _set(db, wrong, False, ADMIN)
    assert not _on(db, 4) and _on(db, 3)


def test_the_daily_job_and_the_team(db):
    from services.employee_separation import run_employee_separations
    e = _emp(db, 2, last_working_day=date(2026, 12, 29)); stay = _emp(db, 3, "g@karnex.in", last_working_day=date(2026, 12, 30))
    assert run_employee_separations(db, date(2026, 12, 30))["employee_ids"] == [e.id]
    assert not _on(db, 2) and _on(db, 3) and stay.is_active
    assert "29 Dec 2026" in db.execute(select(UserAccessLog.reason)).scalar_one()


def test_people_who_left_earlier_are_listed_and_switched_off_together(db):
    from crm_deps import PageParams
    from services.users_admin import list_users
    _emp(db, 2, active=False); _emp(db, 1, "boss@karnex.in", active=False); _emp(db, 3, "g@karnex.in")
    page = PageParams(page=1, limit=25, search=None, sort_by=None, sort_dir="asc")
    rows, meta = list_users(db, page, status="left")
    assert [r["id"] for r in rows] == [1, 2] and meta["counts"]["left"] == 2
    r = el.switch_off_left(db, [1, 2, 3], ADMIN); db.commit()
    assert r["off"] == ["u2"] and r["left_on"][0][0] == "u1"          # your own stays, 3 never left
    assert _on(db, 1) and _on(db, 3) and not _on(db, 2)


def test_every_path_that_changes_the_status_is_wired():
    import inspect
    from routers.crm import employees as r
    from routers.crm import users_admin as u
    from services import candidate_profiles, employee_excel
    for fn in (r.update_employee, employee_excel.import_workbook, candidate_profiles._sync_employee_from_joined_profile):
        assert "status_changed(" in inspect.getsource(fn)
    assert "Depends(admin_only)" in inspect.getsource(u.switch_off_left)
