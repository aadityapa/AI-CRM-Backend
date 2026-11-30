"""My Workspace: the employee's own history + refer a friend + login linking (27 Nov 2026).

Run:  cd backend && python -m pytest tests/test_employee_history_and_referrals.py -q
"""
from __future__ import annotations

from datetime import date

import pytest
from fastapi import HTTPException

from tests.test_ta_decision import db  # noqa: F401
from tests.test_employee_portal import ASHA_LOGIN, _book
from crm_deps import CurrentUser
from models import Candidate, CandidateProfile, Employee
from services import employee_career as career
from services import employee_referrals as refs
from services.panel_interviews import my_employee_ids

ADMIN = CurrentUser(id=1, username="admin", full_name="Admin", email="admin@karnex.in", roles={"Admin"})


def test_entry_rules_are_plain_words():
    e = career.clean_entry({"kind": "project", "title": "  ADAS   camera ", "skills": "C, c, AUTOSAR ,"})
    assert e["title"] == "ADAS camera" and e["skills"] == ["C", "AUTOSAR"]
    assert career.entry_problem(dict(e), today=date(2026, 11, 27)) == "When did it start? Add the start date."
    e["start_date"], e["end_date"] = date(2026, 5, 1), date(2026, 4, 1)
    assert "before the start" in career.entry_problem(dict(e), today=date(2026, 11, 27))
    e["is_current"] = True
    assert career.entry_problem(e, today=date(2026, 11, 27)) is None and e["end_date"] is None
    with pytest.raises(HTTPException):
        career.clean_entry({"kind": "hobby", "title": "x"})


def test_employee_owns_entries_and_admin_may_remove_them(db, tmp_path, monkeypatch):
    asha, req, _ = _book(db, tmp_path, monkeypatch)
    row = career.create_entry(db, asha.id, {"title": "Cluster HMI", "organisation": "Bosch", "start_date": "2022-01-01",
                                            "end_date": "2023-06-30", "skills": ["Qt"]}, ASHA_LOGIN)
    db.commit()
    assert row.added_by_name == "Asha Rao"
    out = career.list_entries(db, asha.id)
    assert out[0]["title"] == "Cluster HMI" and out[0]["kind_label"] == "Project"
    other = Employee(first_name="Ben", email="ben@karnex.in"); db.add(other); db.commit()
    with pytest.raises(HTTPException) as exc:                      # Ben cannot touch Asha's entry
        career.get_entry(db, row.id, employee_id=other.id)
    assert exc.value.status_code == 404
    career.update_entry(db, row, {"role": "HMI developer"}, ADMIN)
    assert row.updated_by_name == "Admin"
    career.delete_entry(db, row); db.commit()
    assert career.list_entries(db, asha.id) == []


def test_referral_with_a_position_lands_at_sourcing(db, tmp_path, monkeypatch):
    asha, req, _ = _book(db, tmp_path, monkeypatch)
    told = []
    monkeypatch.setattr(refs, "_notify", lambda *a, **k: told.append(a[5]))
    out = refs.refer(db, asha, ASHA_LOGIN, name="Ravi Kumar", email="Ravi@Example.com", phone="9876543210",
                     note="Worked with me on CAN tools", requirement_id=req.id,
                     file_url="/api/crm-files/resumes/x.pdf", file_sha256="abc", file_size=10)
    assert out["state"] == "in_progress" and out["title"] == "CAPL Test Engineer"
    cand = db.query(Candidate).filter(Candidate.email == "ravi@example.com").one()
    assert cand.created_by_name.startswith("Referral · Asha Rao")
    prof = db.query(CandidateProfile).filter(CandidateProfile.candidate_id == cand.id).one()
    assert prof.opportunity_id == req.opportunity_id
    assert told == ["Ravi Kumar"]
    with pytest.raises(HTTPException) as exc:                      # the same friend twice → 409
        refs.refer(db, asha, ASHA_LOGIN, name="Ravi Kumar", email="ravi@example.com", phone="",
                   note="", requirement_id=req.id, file_url="/api/crm-files/resumes/y.pdf",
                   file_sha256="def", file_size=10)
    assert exc.value.status_code == 409
    assert refs.referral_counts(db, asha) == {"total": 1, "live": 1, "joined": 0}
    assert refs.referred_by(db, [cand.id])[cand.id].startswith("Referral · Asha Rao")


def test_referral_without_a_position_joins_the_pool(db, tmp_path, monkeypatch):
    asha, req, _ = _book(db, tmp_path, monkeypatch)
    monkeypatch.setattr(refs, "_notify", lambda *a, **k: None)
    out = refs.refer(db, asha, ASHA_LOGIN, name="Meena S", email="meena@example.com", phone="",
                     note="", requirement_id=None, file_url=None, file_sha256=None, file_size=None)
    assert out["state"] == "pool" and out["title"] is None
    with pytest.raises(HTTPException):                             # a position needs the resume
        refs.refer(db, asha, ASHA_LOGIN, name="Meena S", email="meena2@example.com", phone="",
                   note="", requirement_id=req.id, file_url=None, file_sha256=None, file_size=None)
    with pytest.raises(HTTPException):                             # not yourself
        refs.refer(db, asha, ASHA_LOGIN, name="Asha", email="ASHA@karnex.in", phone="", note="",
                   requirement_id=None, file_url=None, file_sha256=None, file_size=None)


def test_login_matches_the_record_by_any_mailbox_whatever_the_case(db, tmp_path, monkeypatch):
    _book(db, tmp_path, monkeypatch)
    payal = Employee(first_name="Payal", email="HR-Entered@Karnex.in ", personal_email="payal.k@gmail.com")
    db.add(payal); db.commit()
    login = CurrentUser(id=77, username="payal", full_name="Payal", email="hr-entered@karnex.in", roles={"Employee"})
    assert my_employee_ids(db, login) == [payal.id]
    by_personal = CurrentUser(id=78, username="payal.k@gmail.com", full_name="Payal", email="", roles={"Employee"})
    assert my_employee_ids(db, by_personal) == [payal.id]
    nobody = CurrentUser(id=79, username="x", full_name="X", email="x@karnex.in", roles={"Employee"})
    assert my_employee_ids(db, nobody) == []


def test_admin_finds_a_record_whose_email_has_nothing_in_common_with_the_login(db, monkeypatch):
    """30 Nov 2026: Payal's login is payal.kanwar@karnex.in, HR's record carries
    another mailbox — the Manage card offers it by name and by search."""
    from routers.crm import employee_career as ec

    rec = Employee(first_name="Payal", last_name="Kanwar", email="pk.typo@karnex.in", employee_code="K-310")
    other = Employee(first_name="Ravi", last_name="Shah", email="ravi@karnex.in")
    db.add_all([rec, other]); db.commit()
    monkeypatch.setattr(ec, "_login_row", lambda _db, uid: {
        "id": uid, "full_name": "Payal  Kanwar", "email": "payal.kanwar@karnex.in", "username": "payal.kanwar"})
    admin = CurrentUser(id=1, username="admin", full_name="Admin", email="", roles={"Admin"})
    out = ec.employee_link(500, q=None, db=db, user=admin)["data"]
    assert out["matches"] == [] and [m["id"] for m in out["name_matches"]] == [rec.id]
    found = ec.employee_link(500, q="k-310", db=db, user=admin)["data"]["search"]
    assert found == []                                  # already offered under "same name"
    found = ec.employee_link(500, q="ravi", db=db, user=admin)["data"]["search"]
    assert [m["id"] for m in found] == [other.id]
    assert ec.name_parts(" Payal   Kanwar ") == ("payal", "kanwar")
