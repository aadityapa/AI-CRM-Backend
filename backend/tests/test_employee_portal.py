"""The employee's own portal — My Workspace (25 Nov 2026).

User ask: an Employee dashboard with nothing about billing; their own AI
interview reports; every open position with just its name and JD and an Apply
button; the resume they write themselves.

Run:  cd backend && python -m pytest tests/test_employee_portal.py -q
"""
from __future__ import annotations

from datetime import date

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from tests.test_ta_decision import db  # noqa: F401
from crm_deps import CurrentUser
from models import (CandidateProfile, Customer, Employee, Opportunity, OpportunityApprovalStatus,
                    OppType, PipelineStage, Requirement, RequirementSkill, RequirementStatus, Resume, Skill)
from routers.crm import my_workspace as mw
from services import employee_portal as ep

ASHA_LOGIN = CurrentUser(id=11, username="asha", full_name="Asha Rao", email="asha@karnex.in", roles={"Employee"})


def _book(db, tmp_path, monkeypatch):
    import services.crm_common as cc
    monkeypatch.setattr(cc, "CRM_UPLOAD_DIR", tmp_path)
    cust = Customer(name="Harman", legal_entity_name="Harman International"); db.add(cust); db.flush()
    opp = Opportunity(opp_id="C-2026-00500", title="IVI", customer_id=cust.id, opp_type=OppType.T_AND_M,
                      created_by=1, pipeline_stage=PipelineStage.ACTIVE,
                      approval_status=OpportunityApprovalStatus.APPROVED)
    held = Opportunity(opp_id="C-2026-00501", title="Held", customer_id=cust.id, opp_type=OppType.T_AND_M,
                       created_by=1, pipeline_stage=PipelineStage.ON_HOLD,
                       approval_status=OpportunityApprovalStatus.APPROVED)
    db.add_all([opp, held]); db.flush()
    req = Requirement(req_number="REQ-500", opportunity_id=opp.id, customer_id=cust.id, title="CAPL Test Engineer",
                      no_of_positions=2, status=RequirementStatus.OPEN_FOR_SOURCING,
                      rmg_jd_text="Test Harman ECUs with CAPL and Python.", budget_ctc_max=1500000,
                      experience_min=3, experience_max=6, created_by=1)
    gone = Requirement(req_number="REQ-501", opportunity_id=held.id, customer_id=cust.id, title="Held role",
                       no_of_positions=1, status=RequirementStatus.ON_HOLD, rmg_jd_text="x", created_by=1)
    db.add_all([req, gone]); db.flush()
    capl, py, autosar = Skill(name="CAPL"), Skill(name="Python"), Skill(name="AUTOSAR")
    db.add_all([capl, py, autosar]); db.flush()
    db.add_all([RequirementSkill(requirement_id=req.id, skill_id=capl.id, is_mandatory=True),
                RequirementSkill(requirement_id=req.id, skill_id=py.id, is_mandatory=False),
                RequirementSkill(requirement_id=req.id, skill_id=autosar.id, is_mandatory=False)])
    asha = Employee(first_name="Asha", last_name="Rao", email="asha@karnex.in", employee_code="K1",
                    date_of_joining=date(2025, 1, 1), skills=["Python"], user_id=11, experience_years=4)
    db.add(asha); db.commit()
    return asha, req, gone


@pytest.fixture()
def told(monkeypatch):
    out = []
    import services.careers as c
    monkeypatch.setattr(c, "notify_tas", lambda _db, req, row, name, **k: out.append((req.id, name, k.get("via"))))
    return out


def test_open_roles_show_only_the_name_and_jd(db, tmp_path, monkeypatch):
    asha, req, gone = _book(db, tmp_path, monkeypatch)
    resume_data = {"skills": [{"label": "Tools", "items": "CAPL, CANoe"}]}
    out = ep.open_roles(db, asha, resume_data)
    assert [r["id"] for r in out["roles"]] == [req.id]                 # a held deal's role is not offered
    role = out["roles"][0]
    # 27 Nov 2026: location / work mode / band are shown; the customer, budget and rate never.
    assert set(role) == {"id", "opportunity_id", "title", "code", "jd", "skills", "posted", "fit", "applied",
                         "location", "cities", "work_mode", "experience", "experience_min", "experience_max",
                         "openings", "jd_files"}
    assert role["experience"] == "3–6 yrs" and "customer" not in role and "budget" not in str(role)
    assert "Harman" not in role["jd"] and "our client" in role["jd"]   # the customer is never named
    assert role["fit"]["matched"] == ["CAPL", "Python"] and role["fit"]["band"] == "good"
    assert "CANoe" in out["your_skills"] and role["applied"] is None


def test_apply_lands_at_sourcing_as_internal_and_tells_ta(db, tmp_path, monkeypatch, told):
    asha, req, gone = _book(db, tmp_path, monkeypatch)
    out = ep.apply(db, asha, ASHA_LOGIN, req.id, "Keen on HIL testing")
    assert out["applied"] and out["how"] == "new"
    prof = db.get(CandidateProfile, out["profile_id"])
    assert prof.candidate_type == "Internal" and prof.opportunity_id == req.opportunity_id
    row = db.execute(select(Resume).where(Resume.requirement_id == req.id)).scalars().one()
    assert row.source_portal == ep.PORTAL and row.resume_file_url.endswith(".pdf")
    assert (tmp_path / "employee_applications").exists()
    assert told == [(req.id, "Asha Rao", "employee")]
    # the role now reads "applied", and a second click is refused
    role = ep.open_roles(db, asha)["roles"][0]
    assert role["applied"]["state"] == "in_progress"
    with pytest.raises(HTTPException) as e:
        ep.apply(db, asha, ASHA_LOGIN, req.id)
    assert e.value.status_code == 409
    with pytest.raises(HTTPException):
        ep.apply(db, asha, ASHA_LOGIN, gone.id)                     # not open
    apps = ep.applications(db, asha)
    assert apps[0]["title"] == "CAPL Test Engineer" and apps[0]["label"].startswith("In progress")
    assert "customer" not in apps[0]


def test_status_words_and_learning_report():
    assert ep._status_words({"group": "closed", "stage": {"label": "Technical Interview"}},
                            "RMG_Rejected")["label"] == "Not taken forward"
    assert ep._status_words({}, "Joined")["state"] == "joined"
    assert ep.fit_band(None) == "unknown" and ep.fit_band(40) == "some"
    rec = {"questions": ["Please introduce yourself.", "What is CAN?"], "answers": ["Hi", "A bus"],
           "report": {"overall_score": 7.2, "recommendation": "Reject", "overall_fitment": "Low",
                      "per_question": [{}, {"score": 6, "improvement_areas": ["arbitration"]}],
                      "strengths": ["clear"]}}
    r = ep.learning_report(rec)
    assert "recommendation" not in r and "fitment" not in r              # no hiring verdict for the person
    assert r["question_list"][0]["question"] == "What is CAN?" and r["question_list"][0]["missed"] == ["arbitration"]


def test_the_routes_stay_on_the_person_and_hide_billing(db, tmp_path, monkeypatch):
    asha, req, gone = _book(db, tmp_path, monkeypatch)
    row = mw._private({"name": "Asha", "group": {"id": 1}, "suggested_group": "management", "has_login": True,
                       "timeline": [{"project": "IVI", "billing_rate": 100, "billing_unit": "Hourly"}]})
    assert "group" not in row and "billing_rate" not in row["timeline"][0]
    other = CurrentUser(id=99, username="x", full_name="X", email="x@karnex.in", roles={"Employee"})
    with pytest.raises(HTTPException) as e:
        mw.my_opportunities(db=db, user=other)
    assert e.value.status_code == 404
    with pytest.raises(HTTPException) as e:
        ep.interview_report(db, asha, "ai_l1", 12345)
    assert e.value.status_code == 404
