"""Who gets "X finished <test>" (28 Dec 2026): the person's Reporting Manager and RMG only.

Reported with a screenshot: an Admin who had GIVEN the training got a mail for every test.

Run:  cd backend && python -m pytest tests/test_training_done_recipients.py -q
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from models import Employee, Notification, NotificationRoute, Role, UserRole
from models.base import users_table_stub
from models.rbac import RoleName
from services import training_learning as learning
from tests.test_screening_notifications import RMG, SALES, TA, db  # noqa: F401 — fixture

ADMIN, ADMIN_RMG, RM = 20, 21, 22
RESULT = {"passed": True, "score": 98, "correct": 39, "total": 40}


@pytest.fixture()
def people(db):  # noqa: F811
    for col in ("is_active BOOLEAN DEFAULT 1", "email TEXT", "full_name TEXT"):
        try:
            db.execute(sa.text(f"ALTER TABLE registration_data ADD COLUMN {col}"))
        except sa.exc.OperationalError:
            pass
    for uid in (ADMIN, ADMIN_RMG, RM):
        db.execute(users_table_stub.insert().values(id=uid))
    admin = Role(name=RoleName.ADMIN)
    db.add(admin)
    db.flush()
    rmg = db.query(Role).filter(Role.name == RoleName.RMG).one()
    db.add_all([UserRole(user_id=ADMIN, role_id=admin.id), UserRole(user_id=ADMIN_RMG, role_id=admin.id),
                UserRole(user_id=ADMIN_RMG, role_id=rmg.id)])
    mgr = Employee(first_name="Rina", last_name="Manager", email="rm@x.in", user_id=RM, is_active=True)
    db.add(mgr)
    db.flush()
    emp = Employee(first_name="Aditya", last_name="A", email="a@x.in", reporting_manager_id=mgr.id, is_active=True)
    db.add(emp)
    db.commit()
    return db, emp, mgr


def _told(db, emp, given_by):  # noqa: F811
    learning._tell_done(db, emp, SimpleNamespace(id=1, title="Android", assigned_by=given_by),
                        SimpleNamespace(id=2, title="Bluetooth"), RESULT, "Bluetooth module")
    return {n.user_id: n.link for n in db.query(Notification)}


def test_only_rmg_and_the_reporting_manager_hear(people):
    db, emp, _ = people  # noqa: F811
    told = _told(db, emp, ADMIN)                       # an Admin gave the training
    assert set(told) == {RMG, RM}                      # not ADMIN, not ADMIN_RMG, not TA / Sales
    assert f"p=bench/{emp.id}" in told[RMG]
    assert f"p=my-team/{emp.id}" in told[RM]           # a manager has no Bench page


def test_an_admin_who_is_the_reporting_manager_still_hears(people):
    db, emp, mgr = people  # noqa: F811
    mgr.user_id = ADMIN
    db.commit()
    assert set(_told(db, emp, TA)) == {RMG, ADMIN}


def test_no_manager_means_rmg_only(people):
    db, emp, _ = people  # noqa: F811
    emp.reporting_manager_id = None
    db.commit()
    assert set(_told(db, emp, SALES)) == {RMG}


def test_email_flows_can_switch_it_off_for_everyone(people):
    db, emp, _ = people  # noqa: F811
    db.add(NotificationRoute(event=learning.DONE_EVENT, roles=[], extra_emails=[], enabled=False))
    db.commit()
    assert _told(db, emp, ADMIN) == {}
