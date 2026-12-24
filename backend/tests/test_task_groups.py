"""Task groups — team task management like IBM DOORS (21 Dec 2026).

Run:  cd backend && python -m pytest tests/test_task_groups.py -q
"""
from __future__ import annotations

import pytest
from fastapi import HTTPException

from crm_deps import CurrentUser
from services import task_groups as svc
from tests.test_customer_receipts import db  # noqa: F401 — fixture

LEAD = CurrentUser(id=1, username="ravi", full_name="Ravi Kulkarni", roles={"Team Lead"}, held_roles={"Team Lead"})
DEV = CurrentUser(id=2, username="avdhoot", full_name="Avdhoot", roles={"Employee"}, held_roles={"Employee"})
REV = CurrentUser(id=3, username="kiran", full_name="Kiran", roles={"Employee"}, held_roles={"Employee"})
VIEW = CurrentUser(id=4, username="anil", full_name="Anil", roles={"Sales_Head"}, held_roles={"Sales_Head"})
OUT = CurrentUser(id=5, username="out", full_name="Outsider", roles={"Employee"}, held_roles={"Employee"})
ADMIN = CurrentUser(id=9, username="admin", full_name="Admin", roles={"Admin"}, held_roles={"Admin"})
NAMES = {1: "Ravi Kulkarni", 2: "Avdhoot", 3: "Kiran", 4: "Anil", 5: "Outsider", 9: "Admin"}


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    told: list = []
    monkeypatch.setattr(svc, "user_names", lambda db, ids: {int(i): NAMES[int(i)] for i in ids if int(i) in NAMES})
    monkeypatch.setattr(svc, "_tell", lambda db, ids, actor, title, *a, **k: told.append((sorted(set(ids) - {actor.id}), title)))
    monkeypatch.setattr(svc, "_employee_facts", lambda db, ids: {})
    return told


def _group(db):  # noqa: F811
    g = svc.create_group(db, LEAD, name="Bluetooth stack", members=[
        {"user_id": 2, "role": "Member"}, {"user_id": 3, "role": "Reviewer"}, {"user_id": 4, "role": "Viewer"}])
    return g


def test_who_may_create(db):  # noqa: F811
    assert svc.may_create(db, LEAD) and svc.may_create(db, ADMIN)
    assert svc.may_create(db, VIEW)                          # Sales Head by role
    assert not svc.may_create(db, DEV)
    with pytest.raises(HTTPException) as e:
        svc.create_group(db, DEV, name="Mine")
    assert e.value.status_code == 403


def test_the_group_is_private_and_people_are_told(db, _quiet):  # noqa: F811
    g = _group(db)
    assert [t for t in _quiet if "added" in t[1]]                # each member told
    assert svc.load_group(db, g.id, DEV)[1] == "Member"
    assert svc.load_group(db, g.id, ADMIN)[1] == "Admin"         # Admin sees every group
    with pytest.raises(HTTPException) as e:
        svc.load_group(db, g.id, OUT)
    assert e.value.status_code == 404
    assert [r["name"] for r in svc.groups_for(db, DEV)] == ["Bluetooth stack"]
    assert svc.groups_for(db, OUT) == []


def test_status_rules_pure():
    item = {"kind": "task", "status": "In Progress", "assignee_id": 2, "created_by": 1, "reviewer_id": None}
    assert svc.move_problem("Viewer", 4, item, "Completed")
    assert "Say why" in svc.move_problem("Member", 2, item, "Blocked", reason="")
    assert svc.move_problem("Member", 2, item, "Blocked", reason="waiting for logs") is None
    assert "reviewer" in svc.move_problem("Member", 2, item, "Code Review")
    assert svc.move_problem("Member", 2, item, "Code Review", reviewer_id=3) is None
    assert "after the review" in svc.move_problem("Member", 2, item, "Completed")
    assert "only the tasks given" in svc.move_problem("Member", 5, item, "Blocked", reason="xxxxx")
    rev = {**item, "status": "Code Review", "reviewer_id": 3}
    assert svc.move_problem("Reviewer", 3, rev, "Completed") is None
    assert "what to change" in svc.move_problem("Reviewer", 3, rev, "In Progress")
    assert svc.move_problem("Owner", 1, item, "Completed") is None


def test_the_task_flow(db, _quiet):  # noqa: F811
    g = _group(db)
    _, role = svc.load_group(db, g.id, LEAD)
    t = svc.create_item(db, g, role, LEAD, {"title": "Pairing fails on 2nd phone", "assignee_id": 2, "reviewer_id": 3})
    assert svc.item_code("task", t.number) == "TASK-001"
    with pytest.raises(HTTPException):                          # a member gives a task to someone else
        svc.create_item(db, g, "Member", DEV, {"title": "For Kiran", "assignee_id": 3})
    svc.move(db, g, "Member", DEV, t, "In Progress")
    svc.move(db, g, "Member", DEV, t, "Blocked", reason="Waiting for Harman log access")
    assert t.blocked_reason and t.blocked_since is not None
    assert any("Blocked" in x[1] for x in _quiet)
    svc.move(db, g, "Member", DEV, t, "In Progress")
    assert t.blocked_reason is None
    svc.move(db, g, "Member", DEV, t, "Code Review", reviewer_id=3)
    assert any("Review asked" in x[1] and x[0] == [3] for x in _quiet)
    with pytest.raises(HTTPException):
        svc.move(db, g, "Member", DEV, t, "Completed")
    svc.move(db, g, "Reviewer", REV, t, "Completed", reason="Looks good")
    assert t.status == "Completed" and t.completed_at is not None
    with pytest.raises(HTTPException):
        svc.move(db, g, "Viewer", VIEW, t, "In Progress")
    d = svc.item_detail(db, g, "Member", DEV, t)
    assert [a["action"] for a in d["activity"]].count("STATUS") == 5


def test_comments_mentions_and_traceability(db, _quiet):  # noqa: F811
    g = _group(db)
    req = svc.create_item(db, g, "Owner", LEAD, {"kind": "requirement", "title": "Support 2 paired phones"})
    t = svc.create_item(db, g, "Owner", LEAD, {"title": "Fix link key", "assignee_id": 2, "requirement_id": req.id})
    assert svc.coverage(db, g)["rows"][0]["state"] == "no_test"
    svc.add_comment(db, g, "Owner", LEAD, t, "@Avdhoot please add the HCI log", mentions=[2, 5])
    assert any(x[0] == [2] and "mentioned" in x[1] for x in _quiet)      # outsider 5 never mentioned
    with pytest.raises(HTTPException):
        svc.add_comment(db, g, "Owner", LEAD, t, "", files=[{"url": "http://evil/x"}])
    s = svc.create_spec(db, g, "Member", DEV, {"title": "Multi-phone pairing", "requirement_id": req.id, "task_id": t.id})
    c1 = svc.save_case(db, g, "Member", DEV, s, {"title": "Pair phone A"})
    c2 = svc.save_case(db, g, "Member", DEV, s, {"title": "Pair phone B"})
    assert svc.coverage(db, g)["rows"][0]["state"] == "not_run"
    svc.run_case(db, g, "Member", DEV, s, c1, "Pass")
    with pytest.raises(HTTPException):
        svc.run_case(db, g, "Member", DEV, s, c2, "Fail", "")
    svc.run_case(db, g, "Member", DEV, s, c2, "Fail", "Call drops")
    assert svc.coverage(db, g)["rows"][0]["state"] == "failing"
    svc.run_case(db, g, "Member", DEV, s, c2, "Pass")
    assert svc.coverage(db, g)["rows"][0]["state"] == "in_progress"
    svc.move(db, g, "Owner", LEAD, t, "Completed")
    cov = svc.coverage(db, g)
    assert cov["rows"][0]["state"] == "covered" and cov["covered_pct"] == 100
    svc.add_spec_file(db, g, "Member", DEV, s, url="/api/crm-files/task_groups/a.pdf", name="TS v1.pdf", size=10)
    svc.add_spec_file(db, g, "Member", DEV, s, url="/api/crm-files/task_groups/b.pdf", name="TS v2.pdf", size=12)
    d = svc.spec_detail(db, g, s)
    assert d["version"] == 2 and [f["version"] for f in d["files"]] == [2, 1] and len(d["runs"]) == 3
    dash = svc.dashboard(db, g)
    assert dash["counts"]["done"] == 1 and dash["tests"]["Pass"] == 2
    assert "TASK-001" in svc.export_csv(db, g)


def test_members_roles_and_the_last_owner(db):  # noqa: F811
    g = _group(db)
    with pytest.raises(HTTPException):
        svc.add_members(db, g, "Member", DEV, [{"user_id": 5}])
    with pytest.raises(HTTPException):
        svc.remove_member(db, g, "Owner", LEAD, 1)                # last owner
    svc.change_member(db, g, "Owner", LEAD, 3, "Manager")
    with pytest.raises(HTTPException):
        svc.change_member(db, g, "Manager", REV, 1, "Member")     # a Manager cannot demote the Owner
    svc.remove_member(db, g, "Member", DEV, 2)                    # anyone may leave
    with pytest.raises(HTTPException):
        svc.load_group(db, g.id, DEV)
    with pytest.raises(HTTPException):
        svc.delete_group(db, g, "Owner", LEAD, "wrong name")
    svc.delete_group(db, g, "Owner", LEAD, "bluetooth stack")
