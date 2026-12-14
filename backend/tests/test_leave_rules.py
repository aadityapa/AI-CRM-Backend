"""Company leave — the pure rules (services/leave_rules.py, 11 Dec 2026)."""
from datetime import date

from services import leave_rules as r


def test_the_most_specific_policy_wins():
    pols = [
        {"id": 1, "targets": [], "is_default": True},
        {"id": 2, "targets": [{"kind": "trainee"}, {"kind": "employment_type", "value": "Intern"}]},
        {"id": 3, "targets": [{"kind": "designation", "value": "7"}]},
        {"id": 4, "targets": [{"kind": "employee", "value": "42"}]},
        {"id": 5, "targets": [{"kind": "designation", "value": "7"}], "is_active": False},
    ]
    trainee = {"employee_id": 1, "designation_id": 9, "trainee": True, "employment_type": "Full_Time"}
    intern = {"employee_id": 2, "designation_id": 9, "trainee": False, "employment_type": "Intern"}
    engineer = {"employee_id": 3, "designation_id": 7, "trainee": False, "employment_type": "Full_Time"}
    named = {"employee_id": 42, "designation_id": 7, "trainee": True}
    other = {"employee_id": 5, "designation_id": 1, "trainee": False}
    today = date(2026, 12, 11)
    assert r.match_policy(pols, trainee, today) == 2
    assert r.match_policy(pols, intern, today) == 2
    assert r.match_policy(pols, engineer, today) == 3
    assert r.match_policy(pols, named, today) == 4
    assert r.match_policy(pols, other, today) == 1
    future = [{"id": 9, "targets": [{"kind": "trainee"}], "effective_from": date(2027, 1, 1)}]
    assert r.match_policy(future, trainee, today) is None
    assert r.is_trainee("Software Trainee") and r.is_trainee(None, "Trainee Engineer")
    assert not r.is_trainee("Engineer", "")


def test_days_skip_weekends_and_holidays():
    # Fri 11 Dec – Tue 15 Dec 2026: Fri, Mon, Tue (+ Mon is a holiday)
    assert r.leave_days(date(2026, 12, 11), date(2026, 12, 15)) == 3
    assert r.leave_days(date(2026, 12, 11), date(2026, 12, 15), holidays={date(2026, 12, 14)}) == 2
    assert r.leave_days(date(2026, 12, 11), date(2026, 12, 15), count_weekends=True) == 5
    assert r.leave_days(date(2026, 12, 11), None, "Half_Day") == 0.5
    assert r.leave_days(date(2026, 12, 12), None, "Full_Day") == 0      # a Saturday
    assert r.days_by_month(date(2026, 11, 30), date(2026, 12, 1)) == {"2026-11": 1.0, "2026-12": 1.0}


def test_monthly_credits_from_joining_and_policy_start():
    today = date(2026, 12, 11)
    assert r.credit_months(2026, today, "monthly", effective_from=date(2026, 12, 1)) == ["2026-12"]
    assert r.credit_months(2026, today, "monthly", joined=date(2026, 9, 20)) == [
        "2026-09", "2026-10", "2026-11", "2026-12"]
    assert r.credit_months(2026, today, "none") == []
    assert r.credit_months(2027, today, "monthly") == []
    assert r.credit_months(2026, today, "quarterly")[:2] == ["2026-01", "2026-04"]


def test_year_end_and_caps():
    assert r.carry_amount(3, "lapse", None) == 0
    assert r.carry_amount(3, "carry_all", None) == 3
    assert r.carry_amount(3, "carry_upto", 2) == 2
    assert r.cap_credit(1, 4.5, 5) == 0.5
    assert r.cap_credit(1, 2, None) == 1


def test_one_leave_a_month():
    assert r.monthly_cap_problem({"2026-12": 1}, {}, 1, "Leave") is None
    msg = r.monthly_cap_problem({"2026-12": 1}, {"2026-12": 1}, 1, "Leave")
    assert "1 day(s) a month" in msg and "Dec 2026" in msg
    assert r.monthly_cap_problem({"2026-12": 5}, {"2026-12": 3}, None) is None   # Unapproved Absence (no cap)


def test_rm_or_hr_approves():
    # mode "any": either one settles it
    assert r.decision_problem("any", "hr", has_rm=True, rm_decision=None) is None
    assert r.decision_problem("any", "rm", has_rm=True, rm_decision=None) is None
    assert r.finalises("any", "rm", True, has_rm=True)
    assert r.finalises("any", "hr", True, has_rm=True)
    st = r.approval_stage("any", has_rm=True, rm_decision=None, hr_decision=None)
    assert st["waiting_for"] == "rm_or_hr"
    # mode "both": RM first, then HR
    assert "first" in r.decision_problem("both", "hr", has_rm=True, rm_decision=None)
    assert r.decision_problem("both", "hr", has_rm=True, rm_decision=None, override=True) is None
    assert not r.finalises("both", "rm", True, has_rm=True)
    assert r.finalises("both", "rm", False, has_rm=True)          # a rejection ends it
    assert r.decision_problem("both", "hr", has_rm=True, rm_decision="Approved") is None
    assert r.approval_stage("both", has_rm=True, rm_decision="Approved", hr_decision=None)["waiting_for"] == "hr"
    # nobody to ask but HR
    assert r.decision_problem("both", "rm", has_rm=False, rm_decision=None)
    assert r.approval_stage("both", has_rm=False, rm_decision=None, hr_decision=None)["waiting_for"] == "hr"
