"""An employee-only login never reads deal / position data (26 Nov 2026)."""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from services.employee_scope import employee_only, refuse_employee_only


def _user(*roles, admin=False):
    return SimpleNamespace(held_roles=set(roles), roles=set(roles), is_admin=admin, id=7)


def test_employee_and_interviewer_only_is_employee_only():
    assert employee_only(_user("Employee"))
    assert employee_only(_user("Employee", "Interviewer"))
    assert employee_only(_user("employee", "INTERVIEWER"))


def test_any_other_role_keeps_its_own_view():
    assert not employee_only(_user("Interviewer"))                 # panel-only login
    assert not employee_only(_user("Employee", "RMG"))
    assert not employee_only(_user("Employee", "GM"))
    assert not employee_only(_user("Employee", "Hiring Manager"))
    assert not employee_only(_user("Employee", admin=True))
    assert not employee_only(_user())


def test_refusal_is_a_403_that_points_to_my_workspace():
    with pytest.raises(HTTPException) as e:
        refuse_employee_only(_user("Employee", "Interviewer"))
    assert e.value.status_code == 403
    assert "My Workspace" in e.value.detail
    refuse_employee_only(_user("Sales"))                           # no raise


def test_requirement_and_opportunity_gates_refuse_an_employee():
    from services.requirements import ensure_visible
    from services.hiring_managers import ensure_opportunity
    emp = _user("Employee", "Interviewer")
    with pytest.raises(HTTPException) as e:
        ensure_visible(emp, SimpleNamespace(id=1, status="Open_For_Sourcing"), db=None)
    assert e.value.status_code == 403
    with pytest.raises(HTTPException):
        ensure_opportunity(None, emp, 1)


def test_role_name_sets_are_judged_the_same_way():
    from services.employee_scope import names_are_employee_only
    assert names_are_employee_only({"Employee", "Interviewer"})
    assert not names_are_employee_only({"Interviewer"})
    assert not names_are_employee_only({"Employee", "TA"})
    assert not names_are_employee_only(set())


def test_interview_platform_staff_gate_refuses_an_employee(monkeypatch):
    """25 Nov 2026: Reports / Dashboard / Integrity list every candidate."""
    import crm_deps
    monkeypatch.setattr(crm_deps, "_decode_bearer", lambda request: {"sub": "avinash"})
    monkeypatch.setattr(crm_deps, "_user_access_for_username",
                        lambda u, tab=None: (5, {"Employee", "Interviewer"}, None))
    with pytest.raises(HTTPException) as e:
        crm_deps.enforce_roles(SimpleNamespace(), "TA", "HR", tab="iv:candidates")
    assert e.value.status_code == 403 and "My AI reports" in e.value.detail
    monkeypatch.setattr(crm_deps, "_user_access_for_username", lambda u, tab=None: (6, {"TA"}, None))
    crm_deps.enforce_roles(SimpleNamespace(), "TA", "HR", tab="iv:candidates")   # no raise


def test_report_and_hr_gates_refuse_an_employee():
    import inspect
    import main
    assert "names_are_employee_only" in inspect.getsource(main._require_interview_report_reader)
    assert "_is_employee_only_username" in inspect.getsource(main._require_user)
    from routers.crm import dashboards
    assert "refuse_employee_only" in inspect.getsource(dashboards.hiring_control_tower)


def test_the_list_routes_call_the_refusal():
    import inspect
    from routers.crm import opportunities
    from services import requirements
    assert "refuse_employee_only" in inspect.getsource(opportunities.list_opportunities)
    assert "refuse_employee_only" in inspect.getsource(requirements.apply_visibility)
