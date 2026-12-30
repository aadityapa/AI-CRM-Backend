"""One person's leave and the Balances tab (30 Dec 2026).

Run:  cd backend && python -m pytest tests/test_leave_profile.py -q
"""
from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import event

from tests.test_leave_history import _emp, _leave
from tests.test_ta_decision import db  # noqa: F401
from models import CompanyLeavePolicy, CompanyLeaveRule, LeavePolicyType
from services import company_leave as svc
from services import leave_profile as lp

TODAY = date(2026, 12, 30)


def _setup(db, year_end="lapse", carry_max=None):
    t = LeavePolicyType(name="Leave"); a = LeavePolicyType(name="Unapproved Absence")
    db.add_all([t, a]); db.flush()
    pol = CompanyLeavePolicy(name="Trainees", targets=[], is_default=True, approval_mode="any", count_weekends=False,
                             is_active=True, effective_from=date(2026, 10, 1))
    pol.rules = [CompanyLeaveRule(leave_type_id=t.id, unlimited=False, credit_frequency="monthly", credit_amount=1,
                                  max_per_month=1, year_end=year_end, carry_max=carry_max, is_paid=True, allow_half_day=True),
                 CompanyLeaveRule(leave_type_id=a.id, unlimited=True, credit_frequency="none", is_paid=False,
                                  allow_half_day=True, year_end="lapse")]
    db.add(pol); db.flush()
    return t, a, pol


def _approve(db, *args, **kw):
    app = _leave(db, *args, **kw)
    svc.apply_consumption(db, app)
    return app


class _User:
    id = 1; full_name = "Hema HR"; username = "hema"


def test_event_year_and_next_credit():
    assert lp.event_year("co:5:1:2026-12", 2027, {}) == 2026
    assert lp.event_year("co_lapse:5:1:2026", 2027, {}) == 2026
    assert lp.event_year("co_carry:5:1:2027", 2027, {}) == 2027
    assert lp.event_year("leave_application:9", 2026, {9: 2027}) == 2027
    assert lp.event_year("hr_adjust:5:20261230", 2026, {}) == 2026 and lp.event_year(None, 2026, {}) == 2026
    assert lp.next_credit_day("monthly", TODAY) == date(2027, 1, 1)
    assert lp.next_credit_day("quarterly", date(2026, 2, 3)) == date(2026, 4, 1)
    assert lp.next_credit_day("yearly", TODAY) == date(2027, 1, 1) and lp.next_credit_day("none", TODAY) is None


def test_leave_dates_add_up_to_the_stored_days():
    d = lp.leave_dates(date(2026, 12, 18), date(2026, 12, 21), 2, half=False, count_weekends=False, holidays=set())
    assert d == {date(2026, 12, 18): 1.0, date(2026, 12, 21): 1.0}          # Fri + Mon
    assert lp.leave_dates(TODAY, TODAY, 0.5, half=True, count_weekends=False, holidays=set()) == {TODAY: 0.5}


def test_a_card_explains_its_balance(db):
    t, a, _ = _setup(db)
    e = _emp(db, "Asha", date_of_joining=date(2026, 10, 5))
    svc.ensure_credits(db, e, TODAY)
    _approve(db, e, t, date(2026, 10, 9), date(2026, 10, 9), 1)
    _approve(db, e, a, date(2026, 11, 2), date(2026, 11, 3), 2, is_paid=False)
    _leave(db, e, t, date(2026, 12, 31), date(2026, 12, 31), 0.5, status="Pending", period="Half_Day")
    svc.adjust_balance(db, _User(), e, t.id, 2, "Weekend release work", 2026)
    db.commit()
    p = lp.person(db, e, 2026, TODAY)
    c = {x["name"]: x for x in p["cards"]}
    leave = c["Leave"]
    assert (leave["credited"], leave["adjusted"], leave["taken"], leave["pending"], leave["balance"], leave["available"]) == (3, 2, 1, 0.5, 4, 3.5)
    assert leave["credited"] + leave["carried"] + leave["adjusted"] - leave["taken"] - leave["other_used"] == leave["balance"]
    assert leave["will_lapse"] == 3.5 and leave["next_credit"] == {"date": "2027-01-01", "days": 1}
    assert c["Unapproved Absence"]["unlimited"] and c["Unapproved Absence"]["taken"] == 2
    assert p["stats"]["taken"] == 3 and p["stats"]["unpaid"] == 2 and p["stats"]["by_month"][9:] == [1, 2, 0]
    assert p["stats"]["by_weekday"] == [1, 1, 0, 0, 1, 0, 0]                # Mon, Tue, Fri
    assert any("Weekend release" in x["note"] for x in p["ledger"]) and len(p["applications"]) == 3


def test_the_card_agrees_with_the_employees_own_page(db):
    t, _, _ = _setup(db)
    e = _emp(db, "Asha", date_of_joining=date(2026, 10, 5))
    svc.ensure_credits(db, e, TODAY)
    _approve(db, e, t, date(2026, 12, 9), date(2026, 12, 9), 1); db.commit()
    own = svc.summary(db, e, TODAY)["cards"]
    for mine, hr in zip(own, lp.person(db, e, 2026, TODAY)["cards"], strict=True):
        assert {k: hr[k] for k in mine} == mine


@pytest.mark.parametrize("rule, cap, out, lapsed", [("lapse", None, 0, 2), ("carry_all", None, 2, 0), ("carry_upto", 1, 1, 1)])
def test_a_finished_year_says_what_moved_on_and_what_lapsed(db, rule, cap, out, lapsed):
    t, _, _ = _setup(db, rule, cap)
    e = _emp(db, "Asha", date_of_joining=date(2026, 10, 5))
    svc.ensure_credits(db, e, TODAY)
    _approve(db, e, t, date(2026, 10, 9), date(2026, 10, 9), 1); db.commit()
    c = lp.person(db, e, 2026, date(2027, 1, 4))["cards"][0]
    assert (c["closed"], c["balance"], c["lapsed"], c["carried_out"], c["next_credit"]) == (True, 2, lapsed, out, None)


def test_a_trainee_who_went_full_time_keeps_the_old_balance(db):
    t, _, pol = _setup(db)
    e = _emp(db, "Asha", date_of_joining=date(2026, 10, 5))
    svc.ensure_credits(db, e, TODAY); pol.is_active = False; db.commit()
    p = lp.person(db, e, 2026, TODAY)
    assert p["policy"] is None and [(c["name"], c["old"], c["balance"]) for c in p["cards"]] == [("Leave", True, 3)]


def test_balances_covers_everyone_and_past_years_keep_leavers(db):
    t, _, pol = _setup(db)
    boss = _emp(db, "Boss", date_of_joining=date(2026, 10, 5))
    e = _emp(db, "Asha", boss, date_of_joining=date(2026, 10, 5))
    _approve(db, e, t, date(2026, 12, 30), date(2026, 12, 30), 1); db.commit()
    rows, meta = lp.balances(db, None, TODAY); db.commit()
    asha = next(r for r in rows if r["name"] == "Asha X")
    assert [r["name"] for r in rows] == ["Asha X", "Boss X"] and meta["uncovered"] == 0 and meta["years"] == [2026]
    assert asha["cards"][0]["balance"] == 2 and asha["away_today"] and asha["reporting_manager"]["name"] == "Boss X"
    assert asha["cards"] == lp.person(db, e, 2026, TODAY)["cards"]
    e.is_active = False; db.commit()
    rows, meta = lp.balances(db, 2026, date(2027, 1, 4))
    assert "Asha X" in [r["name"] for r in rows] and meta["years"] == [2027, 2026]
    pol.is_active = False; db.commit()
    assert lp.balances(db, None, TODAY)[1]["uncovered"] == 1


def test_the_list_does_not_query_per_person(db):
    _setup(db)
    def count(n):
        for i in range(n):
            _emp(db, f"P{n}x{i}", date_of_joining=date(2026, 10, 5))
        db.commit(); lp.balances(db, None, TODAY); db.commit()
        seen = []
        hook = lambda *a: seen.append(a[2])  # noqa: E731
        event.listen(db.get_bind(), "before_cursor_execute", hook)
        db.expire_all(); lp.balances(db, None, TODAY)
        event.remove(db.get_bind(), "before_cursor_execute", hook)
        return len(seen)
    assert count(3) == count(12)


def test_the_routes_stay_behind_the_leave_desk_grant():
    import inspect
    from routers.crm import leave_desk as r
    assert "Depends(HR_READ)" in inspect.getsource(r.hr_balances) and "Depends(HR_READ)" in inspect.getsource(r.hr_employee_leave)
