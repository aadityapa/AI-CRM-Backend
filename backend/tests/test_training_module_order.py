"""Module order set by Admin / RMG, per trainee and as the course default (21 Dec 2026).

Run:  cd backend && python -m pytest tests/test_training_module_order.py -q
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from models import Employee
from services import training_assessments as tests
from services import training_learning as learning
from services import training_library as lib
from tests.test_customer_receipts import db  # noqa: F401 — fixture
from tests.test_training_library import QS, RMG


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setenv("AUTH_SECRET", "x" * 48)


def _three(db):  # noqa: F811
    c = lib.create_course(db, RMG, title="Comman")
    mods = [lib.add_module(db, c, title=t) for t in ("CAN", "CAN-LIN", "CANoe")]
    db.commit()
    for m in mods:
        tests.save(db, m, questions=QS, pass_mark=60)
        tests.approve(db, m, RMG)
    emp = Employee(first_name="Avdhoot", last_name="Bhilare", email="avdhoot@karnex.in", is_active=True)
    db.add(emp); db.commit()
    return c, mods, emp


def test_pure_order_helpers():
    mods = [SimpleNamespace(id=i) for i in (1, 2, 3)]
    assert [m.id for m in learning.order_modules(mods, [3, 1, 3])] == [3, 1]
    assert [m.id for m in learning.order_modules(mods, None)] == [1, 2, 3]
    rows = [{"id": 10, "started": True}, {"id": 11}, {"id": 12}]
    assert learning.plan_reorder(rows, [12, 10, 11]) == ([10, 12, 11], [10])     # started stays first
    assert learning.plan_reorder(rows, [10, 12, 11]) == ([10, 12, 11], [])
    with pytest.raises(ValueError):
        learning.plan_reorder(rows, [10, 11])


def test_the_trainee_learns_in_the_order_picked(db):  # noqa: F811
    c, (can, lin, canoe), emp = _three(db)
    learning.assign(db, RMG, emp, c, module_ids=[canoe.id, can.id, lin.id])
    a = learning.for_employee(db, emp.id, employee_view=True)[0]
    assert [m["title"] for m in a["modules"]] == ["CANoe", "CAN", "CAN-LIN"]
    assert [m["status"] for m in a["modules"]] == ["open", "locked", "locked"]
    assert a["custom_order"] is True and a["modules"][0]["course_position"] == 3


def test_reorder_keeps_started_modules_in_place(db):  # noqa: F811
    c, (can, lin, canoe), emp = _three(db)
    learning.assign(db, RMG, emp, c)
    a = learning.for_employee(db, emp.id, employee_view=True)[0]
    assert a["custom_order"] is False
    p_can, p_lin, p_canoe = (m["id"] for m in a["modules"])
    t = learning.start_test(db, emp, p_can)                              # CAN started
    learning.submit_test(db, emp, t["attempt_id"], {})
    from models.training_library import TrainingAssignment
    asg = db.get(TrainingAssignment, a["id"])
    out = learning.reorder(db, asg, [p_canoe, p_lin, p_can], user=RMG)
    assert out["changed"] and out["kept_in_place"] == ["CAN"]
    a = learning.for_employee(db, emp.id, employee_view=True)[0]
    assert [m["title"] for m in a["modules"]] == ["CAN", "CANoe", "CAN-LIN"]
    assert [m["status"] for m in a["modules"]] == ["done", "open", "locked"]
    with pytest.raises(HTTPException):
        learning.reorder(db, asg, [p_can, p_lin], user=RMG)


def test_course_default_order_and_reset(db):  # noqa: F811
    c, (can, lin, canoe), emp = _three(db)
    lib.set_course_order(db, c, [canoe.id, can.id, lin.id], user=RMG)
    assert c.custom_order is True and c.order_set_by_name == "Riya RMG"
    learning.assign(db, RMG, emp, c)                                    # no list = the course's order
    a = learning.for_employee(db, emp.id, employee_view=True)[0]
    assert [m["title"] for m in a["modules"]] == ["CANoe", "CAN", "CAN-LIN"]
    assert a["custom_order"] is False                                    # it IS the course order
    with pytest.raises(HTTPException):
        lib.set_course_order(db, c, [can.id], user=RMG)
    lib.reset_course_order(db, c)
    assert c.custom_order is False


def test_a_onedrive_sync_keeps_an_order_set_by_hand(db, monkeypatch):  # noqa: F811
    from services import ms_graph
    from models.training_library import TrainingModule
    tree = {"root": [{"id": "c1", "name": "Comman", "folder": True}],
            "c1": [{"id": "m1", "name": "01 - CAN", "folder": True}, {"id": "m2", "name": "02 - CANoe", "folder": True}],
            "m1": [], "m2": [], "m3": []}
    monkeypatch.setattr(lib, "onedrive_settings", lambda: {"owner": "p@karnex.in", "folder": "T", "link": ""})
    monkeypatch.setattr(ms_graph, "root_folder", lambda **k: {"drive_id": "d", "item_id": "root", "name": "T"})
    monkeypatch.setattr(ms_graph, "children", lambda d, i: [dict(x) for x in tree.get(i, [])])
    lib.sync_library(db, RMG)
    can, canoe = db.query(TrainingModule).order_by(TrainingModule.position).all()
    course = lib.course_or_404(db, can.course_id)
    lib.set_course_order(db, course, [canoe.id, can.id], user=RMG)
    tree["c1"].append({"id": "m3", "name": "03 - UDS", "folder": True})
    lib.sync_library(db, RMG)
    db.expire_all()
    assert [m.title for m in db.query(TrainingModule).order_by(TrainingModule.position)] == ["CANoe", "CAN", "UDS"]
    lib.reset_course_order(db, lib.course_or_404(db, can.course_id))
    db.expire_all()
    assert [m.title for m in db.query(TrainingModule).order_by(TrainingModule.position)] == ["CAN", "CANoe", "UDS"]
