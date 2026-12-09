"""9 Dec 2026 — the employee adds their own details; HR's referral policy."""
from datetime import date

import pytest
from fastapi import HTTPException

from services import employee_self_profile as sp
from services import referral_policy as rp


def test_skills_are_trimmed_and_deduplicated():
    assert sp.clean_skills([" Embedded C ", "embedded c", "", "CAN  Bus"]) == ["Embedded C", "CAN Bus"]


def test_dates_rule():
    today = date(2026, 12, 9)
    assert sp.date_problem(date(2020, 1, 1), date(2019, 1, 1), today)
    assert sp.date_problem(date(2027, 1, 1), None, today)
    assert sp.date_problem(date(2020, 1, 1), date(2024, 6, 1), today) is None


def test_basics_refuse_the_official_email_and_bad_phone():
    class E:
        email = "a.b@karnex.in"; skills = None; phone = None; personal_email = None; based_location = None
    e = E()
    with pytest.raises(HTTPException):
        sp.update_basics(e, {"personal_email": "A.B@karnex.in"})
    with pytest.raises(HTTPException):
        sp.update_basics(e, {"phone": "abc"})
    assert sp.update_basics(e, {"phone": "+91 98765 43210", "based_location": " Pune "}) == ["mobile", "location"]
    assert e.based_location == "Pune"


def test_only_hr_admin_ceo_manage_the_policy():
    class U:
        def __init__(self, roles): self.roles = roles
    assert rp.may_manage(U(["HR"])) and rp.may_manage(U(["CEO"]))
    assert not rp.may_manage(U(["Employee", "Interviewer"]))
    assert rp.file_path({"f": "../x.pdf"}) is None
