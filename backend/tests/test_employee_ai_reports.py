"""An employee's own AI reports (11 Dec 2026).

Bini Viswanath (Employee + Interviewer) saw nothing on My AI reports although
11 AI interviews sat under his official email: they were run from the
Interview Platform (no Orbit AI L1 link) and the portal read only one
candidate record. The portal now reads every mailbox and every candidate
record, and lists interview records no link covers as kind "platform".

Run:  cd backend && python -m pytest tests/test_employee_ai_reports.py -q
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date

import pytest
from fastapi import HTTPException

from tests.test_ta_decision import db  # noqa: F401
from models import Employee
from services import employee_portal as ep


def test_person_emails_are_every_real_mailbox_once():
    emp = Employee(first_name="Bini", email="Bini.V@Karnex.in", personal_email="bini@gmail.com")
    assert ep.person_emails(emp, "bini.v@karnex.in") == ["bini.v@karnex.in", "bini@gmail.com"]
    emp2 = Employee(first_name="X", email="x.abc@import.karnex.in")
    assert ep.person_emails(emp2, None) == []


def test_interview_records_by_emails_on_sqlite(tmp_path):
    import auth_db
    path = tmp_path / "iv.db"
    with sqlite3.connect(path) as c:
        c.execute("CREATE TABLE interview_records (id TEXT PRIMARY KEY, candidate_name TEXT, candidate_email TEXT,"
                  " created_at_ist TEXT, updated_at_ist TEXT, submitted BOOLEAN, has_report BOOLEAN, payload TEXT)")
        c.execute("INSERT INTO interview_records VALUES ('r1','Bini',' BINI.V@karnex.in ','2026-11-01','2026-11-01',1,1,?)",
                  (json.dumps({"job_title": "CAPL", "final_status": "completed", "report": {}}),))
        c.execute("INSERT INTO interview_records VALUES ('r2','Other','other@x.com','2026-11-02','2026-11-02',1,1,'{}')")
    rows = auth_db.interview_records_by_emails(path, ["bini.v@karnex.in"])
    assert [r["id"] for r in rows] == ["r1"]
    assert rows[0]["job_title"] == "CAPL" and rows[0]["has_report"] is True
    assert auth_db.interview_records_by_emails(path, []) == []


def test_platform_interviews_are_listed_and_only_theirs_open(db, monkeypatch):  # noqa: F811
    bini = Employee(first_name="Bini", last_name="Viswanath", email="bini.v@karnex.in",
                    employee_code="K549", date_of_joining=date(2026, 7, 27))
    db.add(bini); db.commit()
    import auth_db
    recs = [{"id": "rec-1", "candidate_email": "bini.v@karnex.in", "created_at_ist": "2026-11-20T10:00:00",
             "updated_at_ist": "2026-11-20T10:40:00", "submitted": True, "has_report": True,
             "job_title": "Embedded C", "final_status": "completed"}]
    monkeypatch.setattr(auth_db, "interview_records_by_emails", lambda _t, emails, limit=200:
                        recs if "bini.v@karnex.in" in emails else [])
    monkeypatch.setattr(ep, "_record_scores", lambda ids: {"rec-1": {"overall_score_percent": 72.0}})
    rows = ep.interviews(db, bini)
    assert [(r["kind"], r["id"], r["overall"]) for r in rows] == [("platform", "rec-1", 72.0)]
    monkeypatch.setattr(auth_db, "get_interview_record_payload", lambda _t, rid: None)
    out = ep.interview_report(db, bini, "platform", "rec-1")
    assert out["available"] is False
    with pytest.raises(HTTPException) as e:
        ep.interview_report(db, bini, "platform", "someone-else")
    assert e.value.status_code == 404
