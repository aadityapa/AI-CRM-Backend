"""My Team — a reporting manager sees and tasks the people under them (27 Nov 2026).

Run:  cd backend && python -m pytest tests/test_employee_team.py -q
"""
from __future__ import annotations

from datetime import date

import pytest
from fastapi import HTTPException

from tests.test_ta_decision import db  # noqa: F401
from tests.test_employee_portal import ASHA_LOGIN, _book
from models import Employee
from services import employee_team as team
from services.employee_portal import jd_files_for


def _people(db, asha):
    lead = Employee(first_name="Lead", last_name="One", email="lead@karnex.in", is_active=True,
                    reporting_manager_id=asha.id)
    db.add(lead); db.flush()
    dev = Employee(first_name="Dev", last_name="Two", email="dev@karnex.in", is_active=True,
                   reporting_manager_id=lead.id)
    gone = Employee(first_name="Gone", last_name="Three", email="gone@karnex.in", is_active=True,
                    reporting_manager_id=asha.id, last_working_day=date(2020, 1, 1))
    stranger = Employee(first_name="Else", last_name="Where", email="else@karnex.in", is_active=True)
    db.add_all([dev, gone, stranger]); db.commit()
    return lead, dev, gone, stranger


def test_the_team_is_the_reporting_tree_of_active_people(db, tmp_path, monkeypatch):
    asha, _, _ = _book(db, tmp_path, monkeypatch)
    lead, dev, gone, stranger = _people(db, asha)
    assert team.is_manager(db, asha) and not team.is_manager(db, dev)
    levels = team.team_ids(db, asha, date(2026, 11, 27))
    assert levels == {lead.id: 1, dev.id: 2}            # Gone left; the stranger reports to nobody
    out = team.team(db, asha, today=date(2026, 11, 27))
    assert [r["name"] for r in out["rows"]] == ["Lead One", "Dev Two"]
    assert out["rows"][1]["reports_to"] == "Lead One" and out["counts"]["direct"] == 1
    assert "group" not in out["rows"][0] and "billing_rate" not in str(out["rows"][0]["current"])
    assert [r["name"] for r in team.team(db, asha, flag="direct", today=date(2026, 11, 27))["rows"]] == ["Lead One"]


def test_a_manager_tasks_only_their_own_people(db, tmp_path, monkeypatch):
    asha, _, _ = _book(db, tmp_path, monkeypatch)
    lead, dev, _, stranger = _people(db, asha)
    t = team.assign_task(db, asha, dev.id, ASHA_LOGIN, title="Finish the CAPL course", priority="High")
    db.commit()
    assert t.assigned_by_name == "Asha Rao"
    with pytest.raises(HTTPException) as exc:
        team.assign_task(db, asha, stranger.id, ASHA_LOGIN, title="x")
    assert exc.value.status_code == 404
    team.change_task(db, asha, t.id, ASHA_LOGIN, status="In_Progress"); db.commit()
    assert t.status == "In_Progress"
    detail = team.member_detail(db, asha, dev.id)
    assert detail["level"] == 2 and detail["tasks"][0]["title"] == "Finish the CAPL course"
    assert len(detail["week"]) == 7 and "entries" in detail
    team.remove_task(db, asha, t.id); db.commit()
    assert team.member_detail(db, asha, dev.id)["tasks"] == []


def test_open_roles_carry_the_jd_files(db, tmp_path, monkeypatch):
    from models import OpportunityAttachment, RequirementAttachment
    asha, req, _ = _book(db, tmp_path, monkeypatch)
    db.add(RequirementAttachment(requirement_id=req.id, kind="rmg_jd", file_name="JD.pdf",
                                 file_url="/api/crm-files/requirement_attachments/jd.pdf"))
    db.add(OpportunityAttachment(opportunity_id=req.opportunity_id, kind="customer_jd", file_name="Cust.docx",
                                 file_url="/api/crm-files/opportunity_attachments/c.docx"))
    db.commit()
    files = jd_files_for(db, [req.id], [req.opportunity_id])
    assert [f["by"] for f in files[("req", req.id)]] == ["RMG"]
    assert files[("opp", req.opportunity_id)][0]["name"] == "Cust.docx"
