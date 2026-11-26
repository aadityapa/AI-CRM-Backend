"""Approach → train → re-interview (25 Nov 2026). services/training_plans.py."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from fastapi import HTTPException

from tests.test_ta_decision import db  # noqa: F401
from crm_deps import CurrentUser
from models import Employee, EmployeeTask
from models.training import TrainingInterview, TrainingPlan
from services import position_match as pm
from services import training_plans as tp

RMG = CurrentUser(id=5, username="rmg", full_name="Rita RMG", roles={"RMG"})


def test_pure_rules():
    s = tp.clean_skills([{"name": " AUTOSAR "}, "autosar", {"name": "CAN", "current": 2, "target": 1}, {"name": ""}])
    assert s == [{"name": "AUTOSAR", "current": None, "target": 4}, {"name": "CAN", "current": 2, "target": 2}]
    assert tp.passed(72, 65) and tp.passed(72, None)
    assert not tp.passed(69.9, 80) and not tp.passed(80, 50) and not tp.passed(None, None)
    assert tp.uplift(Decimal("48"), Decimal("74.5")) == 26.5 and tp.uplift(None, 70) is None
    assert tp.rate(2, 3) == 67 and tp.rate(0, 0) is None
    tpls = [{"job_id": "a", "skills": ["Java"]}, {"job_id": "b", "skills": ["CAN", "AUTOSAR"]}]
    assert tp.suggest_template(tpls, ["autosar", "can"]) == "b"


def test_position_match_counts_mandatory_double():
    pos = {"requirement_id": 1, "req_number": "R1", "title": "BSW", "opportunity_id": 9, "opp_id": "C-1",
           "customer": "X", "open": 2, "experience_min": 3, "experience_max": 6,
           "skills": [{"name": "AUTOSAR", "must": True}, {"name": "CAN", "must": False}]}
    m = pm.match(["autosar classic", "Python"], pos, 4)
    assert m["score"] == 67 and m["matched"] == ["AUTOSAR"] and m["missing"] == ["CAN"] and m["exp_fit"] is True
    assert pm.best_positions(["Python"], [pos]) == []
    assert pm.best_positions(["AUTOSAR", "CAN"], [pos], skip_opportunity_ids=[9]) == []
    assert pm.best_positions(["AUTOSAR", "CAN"], [pos])[0]["score"] == 100


def test_plan_tasks_interview_result_and_close(db, monkeypatch):  # noqa: F811
    emp = Employee(first_name="Asha", last_name="Rao", email="asha@karnex.in", employee_code="K1",
                   date_of_joining=date(2025, 1, 1), skills=["Python"])
    db.add(emp)
    db.flush()
    with pytest.raises(HTTPException):
        tp.create_plan(db, RMG, employee_id=emp.id, skills=[])
    p = tp.create_plan(db, RMG, employee_id=emp.id, skills=["CAPL", "CANoe"], target_date=date(2026, 12, 31))
    db.flush()
    tasks = db.query(EmployeeTask).filter(EmployeeTask.training_plan_id == p.id).all()
    assert {t.skill for t in tasks} == {"CAPL", "CANoe"} and all(t.priority == "High" for t in tasks)
    assert tp.add_training_tasks(db, p, RMG) == 0                       # never twice
    with pytest.raises(HTTPException) as e:
        tp.create_plan(db, RMG, employee_id=emp.id, skills=["X"])       # one open plan per person
    assert e.value.status_code == 409
    assert p.trainer_name == "Rita RMG" and p.status == "Active"

    # A re-interview result decides the plan (the score is read back from the report).
    iv = TrainingInterview(plan_id=p.id, kind="re_interview", invite_token="tok1", status="Scheduled")
    db.add(iv)
    p.status = "Interview_due"
    db.flush()
    import auth_db
    monkeypatch.setattr(auth_db, "interview_ids_by_invite", lambda target, toks: {"tok1": "rec1"})
    monkeypatch.setattr(tp, "_record_scores", lambda ids: {"rec1": {"overall_score_percent": 76.0,
                                                                    "communication_score_percent": 64.0,
                                                                    "technical_score_percent": 78.0,
                                                                    "recommendation": "Hire"}})
    monkeypatch.setattr(tp, "_tell_trainer", lambda *a, **k: None)
    assert tp.sync_interviews(db, [iv]) == 1
    assert iv.status == "Completed" and float(iv.overall_score) == 76.0 and p.status == "Passed"
    out = tp.plan_out(p, {"name": "Asha"}, {"total": 2, "done": 1, "by_skill": {}}, [iv], 3)
    assert out["after"] == 76.0 and out["tasks_percent"] == 50 and out["interviews"][0]["passed"] is True

    with pytest.raises(HTTPException):
        tp.close_plan(db, p, RMG, "closed", "")                         # a reason is needed
    tp.close_plan(db, p, RMG, "closed", "Moved to another team")
    assert p.status == "Closed" and p.closed_by_name == "Rita RMG"
    tp.reopen_plan(db, p, RMG)
    assert p.status == "Active"
    a = tp.analytics(db)
    assert a["total"] == 1 and any(r["name"] == "CAPL" for r in a["by_skill"])
    assert tp.plans_by_employee(db, [emp.id])[emp.id]["plan_id"] == p.id
    assert db.query(TrainingPlan).count() == 1
