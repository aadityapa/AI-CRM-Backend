"""Bench groups + Talent Pool groups, skill tags and direct apply (24 Nov 2026).

User asks: (1) take people who are not part of the billable bench
(management, internal staff) off the Bench tab into a group, so it is known
where they belong — nobody is deleted; (2) in the Talent Pool, groups that say
"good for this position" with every detail RMG needs, a skill can be added to a
candidate, and RMG applies straight from there.

Run:  cd backend && python -m pytest tests/test_bench_and_talent_groups.py -q
"""
from __future__ import annotations

import inspect

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from tests.test_bench_workspace import RMG, TODAY, _book
from tests.test_candidate_resumes import _candidate, _position, db  # noqa: F401
from models import BenchGroup, Candidate, CandidateSkill, Designation, Employee, Skill
from services import bench_desk as bd
from services import talent_groups as tg


# ------------------------------------------------------------------ pure

def test_suggested_group_reads_designation_and_department():
    assert bd.suggest_group_key("Director & CEO", None) == "management"
    assert bd.suggest_group_key("Vice President - Delivery", None) == "management"
    assert bd.suggest_group_key("Senior Executive", "Human Resources") == "internal"
    assert bd.suggest_group_key("Accountant", None) == "internal"
    assert bd.suggest_group_key("Senior Engineer", "Engineering") is None
    assert bd.suggest_group_key("Chief Architect", None) is None          # an architect bills
    assert bd.suggest_group_key(None, None) is None


def test_talent_group_skill_list_and_coverage():
    assert tg.clean_skills(["AUTOSAR", {"name": " autosar ", "must": False}, {"name": "CAN", "must": False}, 7]) == [
        {"name": "AUTOSAR", "must": True}, {"name": "CAN", "must": False}]
    cov = tg.coverage([{"skill": "AUTOSAR"}, {"skill": "CAN"}], ["AUTOSAR", "UDS"], ["CAN"])
    assert cov["score"] == 60.0 and cov["missing_must"] == ["UDS"] and cov["must"] == 1
    assert tg.coverage([], [], [])["score"] is None


# ------------------------------------------------------------------ bench groups

def test_a_group_takes_people_off_the_bench_and_back(db):
    asha, bala, chitra = _book(db)
    ceo_des = Designation(name="Director & CEO"); db.add(ceo_des); db.flush()
    chitra.designation_id = ceo_des.id
    db.flush()
    before = bd.people(db, "bench", today=TODAY)
    assert before["counts"]["bench"] == 2
    assert [s["id"] for s in before["suggestions"]] == [chitra.id]
    assert before["suggestions"][0]["suggested_group"] == "management"
    mgmt = next(g for g in before["groups"] if g["key"] == "management")
    trainees = next(g for g in before["groups"] if g["key"] == "trainees")
    assert not mgmt["counts_as_bench"] and trainees["counts_as_bench"]

    out = bd.move_people(db, [chitra.id, 9999], mgmt["id"], RMG, "Leadership")
    assert out["moved"] == 1 and out["skipped"] == [9999]
    after = bd.people(db, "bench", today=TODAY)
    assert {r["id"] for r in after["rows"]} == {asha.id}                     # off the Bench tab
    assert after["counts"]["bench"] == 1 and after["counts"]["out_of_pool"] == 1 and after["suggestions"] == []
    grouped = bd.people(db, "groups", today=TODAY)["rows"]
    assert grouped[0]["id"] == chitra.id and grouped[0]["group"]["name"] == "Management & leadership"
    assert grouped[0]["group"]["note"] == "Leadership" and grouped[0]["group"]["set_by_name"] == "Rita RMG"
    assert bd.people(db, "groups", group_id=trainees["id"], today=TODAY)["rows"] == []

    # a trainee group keeps the person on the Bench tab, with the label
    bd.move_people(db, [asha.id], trainees["id"], RMG)
    a = next(r for r in bd.people(db, "bench", today=TODAY)["rows"] if r["id"] == asha.id)
    assert a["group"]["name"] == "Trainees / upskilling"

    # back on the bench pool
    bd.move_people(db, [chitra.id], None, RMG)
    assert bd.people(db, "bench", today=TODAY)["counts"]["bench"] == 2
    assert bd.person(db, chitra.id, today=TODAY)["group"] is None


def test_groups_are_created_renamed_and_deleted(db):
    asha, _, _ = _book(db)
    g = bd.create_group(db, RMG, name="Long leave", color="rose")
    with pytest.raises(HTTPException) as e:
        bd.create_group(db, RMG, name="long leave")
    assert e.value.status_code == 409
    with pytest.raises(HTTPException):
        bd.create_group(db, RMG, name="ok name", color="neon")
    bd.update_group(db, g.id, name="Long leave / sabbatical", counts_as_bench=True)
    assert g.name == "Long leave / sabbatical" and g.counts_as_bench
    bd.move_people(db, [asha.id], g.id, RMG)
    assert bd.delete_group(db, g.id) == 1
    assert db.get(BenchGroup, g.id) is None
    assert bd.person(db, asha.id, today=TODAY)["group"] is None              # back in the pool


def test_out_of_pool_employees_are_not_offered_in_the_talent_pool(db):
    from services import talent_pool as tp
    asha, _, chitra = _book(db)
    bd.ensure_seeded(db)
    mgmt = db.execute(select(BenchGroup).where(BenchGroup.key == "management")).scalar_one()
    bd.move_people(db, [chitra.id], mgmt.id, RMG)
    assert tp.out_of_pool_employee_ids(db) == {chitra.id}


# ------------------------------------------------------------------ talent groups

def test_a_talent_group_for_a_position_copies_its_skills_and_scores_members(db):
    req = _position(db, "BLE Developer", ["BLE", "Zephyr"])
    cand = _candidate(db)
    other = Candidate(first_name="Kiran", email="kiran@mail.com", experience_years=1)
    db.add(other); db.flush()
    g = tg.create_group(db, RMG, name="BLE shortlist", requirement_id=req.id)
    assert [s["name"] for s in g.skills] == ["BLE", "Zephyr"] and all(s["must"] for s in g.skills)
    with pytest.raises(HTTPException) as e:
        tg.create_group(db, RMG, name="ble SHORTLIST")
    assert e.value.status_code == 409

    out = tg.add_members(db, g, [cand.id, other.id, cand.id, 4242], RMG, "phone screen ok")
    assert out["added"] == 2 and "not found" in out["message"]
    assert tg.add_members(db, g, [cand.id], RMG)["already"] == 1

    tg.tag_skill(db, cand.id, "BLE")
    tg.tag_skill(db, cand.id, "Zephyr RTOS ")                               # a brand-new master skill
    assert db.execute(select(Skill).where(Skill.name == "Zephyr RTOS")).scalar_one()
    assert len(db.execute(select(CandidateSkill).where(CandidateSkill.candidate_id == cand.id)).all()) == 2
    assert tg.tag_skill(db, cand.id, "ble")["already"]

    detail = tg.group_detail(db, g)
    rows = {r["candidate_id"]: r for r in detail["rows"]}
    assert detail["group"]["position"]["req_number"] == req.req_number and detail["group"]["position"]["open"]
    v = rows[cand.id]
    assert v["coverage"]["must"] == 2 and v["coverage"]["missing_must"] == []    # Zephyr RTOS ≈ Zephyr
    assert v["fit"]["scorable"] and v["fit"]["score"] > 0 and v["fit"]["experience_fit"] is True
    assert v["member"]["note"] == "phone screen ok" and v["groups"][0]["name"] == "BLE shortlist"
    k = rows[other.id]
    assert k["coverage"]["missing_must"] == ["BLE", "Zephyr"] and k["fit"]["experience_fit"] is False
    assert detail["rows"][0]["candidate_id"] == cand.id                       # best fit first
    assert detail["summary"]["members"] == 2 and detail["summary"]["all_must"] == 1

    assert tg.groups_of(db, [cand.id])[cand.id][0]["id"] == g.id
    assert tg.list_groups(db)[0]["members"] == 2
    assert tg.remove_member(db, g, other.id) and not tg.remove_member(db, g, other.id)
    creator = type("U", (), {"id": RMG.id, "is_admin": False})()
    stranger = type("U", (), {"id": 404, "is_admin": False})()
    assert tg.may_delete(g, creator, False) and not tg.may_delete(g, stranger, False)


def test_routes_are_declared_and_registered():
    from routers.crm import bench, talent_pool
    from services.access_registry import SUB_TABS
    from services.data_backup import DATASETS
    src = inspect.getsource(bench)
    assert src.index('"/groups"') < src.index('"/{employee_id}"') and src.index('"/move"') < src.index('"/{employee_id}"')
    psrc = inspect.getsource(talent_pool)
    assert psrc.index('"/groups/{group_id}"') < psrc.index('"/positions/{requirement_id}"')
    assert "groups" in SUB_TABS["talent-pool"]
    tables = {t for d in DATASETS for t in d.tables}
    assert {"bench_groups", "bench_group_members", "talent_groups", "talent_group_members"} <= tables
