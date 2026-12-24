"""Tab exceptions for one login (24 Dec 2026).

Reported: "I unticked the Emails tab for Amit Yadav but he still sees it" — the
saved list was only ever ADDED to the role's tabs. These pin that an untick now
removes the tab (menu payload and server gate), that the role still decides
everything else, and that lists saved the old way keep what they gave.
"""
import json

import pytest
from fastapi import HTTPException

import crm_deps
import routers.crm.users_admin as users_router
import routers.crm.me as me_router
from models.user_profiles import UserProfile
from services import tab_exceptions as tx
from services.access_templates import effective_access
from tests.role_grants import give_role, set_builtin
from tests.test_role_permissions import db  # noqa: F401 — the shared fixture

from fastapi import FastAPI
from fastapi.testclient import TestClient

TA_TABS = {"dashboard": "view", "emails": "view", "candidates": "edit", "reports": "view"}


def _login(uid=5, *roles):
    return crm_deps.CurrentUser(id=uid, username=f"u{uid}", roles=set(roles or ("TA",)))


def _save(db, uid, value):
    p = db.query(UserProfile).filter_by(user_id=uid).one_or_none() or UserProfile(user_id=uid)
    p.tab_access = json.dumps(value) if value is not None else None
    db.add(p)
    db.commit()


# ------------------------------------------------------------------ pure
def test_parse_reads_both_formats():
    assert tx.parse(None) is None and tx.parse("not json") is None
    old = tx.parse('["crm:emails", "iv:ats"]')
    assert old == {"add": {"emails": "create", "iv:ats": "create"}, "hide": [], "legacy": True}
    assert tx.parse('{"v":2,"add":{"pos":"view"},"hide":["crm:emails"]}') == {
        "add": {"pos": "view"}, "hide": ["emails"], "legacy": False}


def test_only_the_difference_from_the_role_is_kept():
    role = {"emails": "view", "candidates": "edit"}
    assert tx.clean({"emails": "view", "candidates": "view"}, [], role) is None
    got = tx.clean({"emails": "create", "pos": "view", "dashboard": "edit"}, ["candidates", "dashboard", "users"], role)
    assert got == {"v": 2, "add": {"emails": "create", "pos": "view"}, "hide": ["candidates"]}
    assert tx.clean({"pos": "view"}, ["pos"], {})["add"] == {}          # hide wins
    assert tx.clean({"e-invoices": "view"}, [], {})["add"] == {"e-invoices": "view", "invoices": "view"}
    assert tx.clean({}, ["reports/rmg_productivity", "leave-desk", "my-learning"], {})["hide"]
    for bad in (({"nope": "view"}, []), ({"pos": "own"}, []), ({}, ["nope"]), ({}, ["reports/nope"])):
        with pytest.raises(ValueError):
            tx.clean(*bad, {})


# -------------------------------------------------------------- resolver + gates
def test_unticking_a_role_tab_removes_it_and_the_server_refuses_it(db):
    set_builtin(db, 5, "TA", TA_TABS)
    gate = crm_deps.gated_read("emails", "TA")
    assert gate(_login(), db).id == 5
    _save(db, 5, {"v": 2, "add": {}, "hide": ["emails"]})
    acc = effective_access(db, 5, {"TA"})
    assert "emails" not in acc["tabs"] and "emails" not in acc["visible_tabs"] and acc["hidden"] == ["emails"]
    assert acc["tabs"]["candidates"] == "edit"                          # the rest is the role's, same level
    with pytest.raises(HTTPException) as e:
        gate(_login(), db)
    assert e.value.status_code == 403 and "switched off for your login" in e.value.detail
    # A role that later gains a tab: this login gets it, and Emails stays hidden.
    set_builtin(db, 5, "TA", {**TA_TABS, "talent-pool": "view"})
    acc = effective_access(db, 5, {"TA"})
    assert acc["tabs"]["talent-pool"] == "view" and "emails" not in acc["tabs"]


def test_untick_works_when_the_role_has_no_permissions_set(db):
    set_builtin(db, 6, "TA", None)
    _save(db, 6, {"v": 2, "add": {"pos": "view"}, "hide": ["emails"]})
    acc = effective_access(db, 6, {"TA"})
    assert acc["visible_tabs"] is None                                  # role rules still decide the rest
    with pytest.raises(HTTPException):
        crm_deps.gated_read("emails", "TA")(_login(6), db)
    assert crm_deps.gated_read("candidates", "TA")(_login(6), db)
    assert crm_deps.gated_read("pos", "Finance")(_login(6), db)         # the extra tab opens
    with pytest.raises(HTTPException):
        crm_deps.gated_write("pos", "Finance")(_login(6), db)           # at the level given only


def test_extra_tab_never_lowers_or_closes_a_role_tab(db):
    set_builtin(db, 5, "TA", TA_TABS)
    _save(db, 5, {"v": 2, "add": {"candidates": "view", "pos": "edit"}, "hide": []})
    acc = effective_access(db, 5, {"TA"})
    assert acc["tabs"]["candidates"] == "edit" and acc["tabs"]["pos"] == "edit" and acc["added"] == ["pos"]


def test_a_list_saved_the_old_way_keeps_what_it_gave(db):
    set_builtin(db, 5, "TA", TA_TABS)
    _save(db, 5, ["crm:dashboard", "crm:pos"])
    acc = effective_access(db, 5, {"TA"})
    assert acc["tabs"]["emails"] == "view" and acc["tabs"]["pos"] == "create" and acc["hidden"] == []


def test_a_screener_does_not_get_a_hidden_page_back(db, monkeypatch):
    import services.action_permissions as ap
    monkeypatch.setattr(ap, "screens_as_rmg", lambda *_: True)
    give_role(db, 7, {"dashboard": "view"}, name="GM")
    pool = crm_deps.screener_or(crm_deps.gated_read("talent-pool", "TA"))
    reqs = crm_deps.screener_or(crm_deps.gated_read("requirements", "TA"))
    gm = _login(7, "GM")
    assert pool(gm, db) and reqs(gm, db)                                # as before: the approval admits
    _save(db, 7, {"v": 2, "add": {}, "hide": ["requirements", "talent-pool"]})
    with pytest.raises(HTTPException):
        pool(gm, db)
    assert reqs(gm, db)                                                 # the RMG Desk still reads its rows
    _save(db, 7, {"v": 2, "add": {}, "hide": ["requirements", "screening-desk"]})
    with pytest.raises(HTTPException):
        reqs(gm, db)


def test_a_page_opened_by_role_or_membership_can_be_hidden(db):
    set_builtin(db, 5, "TA", TA_TABS)
    page = crm_deps.page_or("careers-applications", crm_deps.gated_read("candidates", "TA"))
    groups = crm_deps.not_hidden("task-groups", crm_deps.any_crm_role)
    assert page(_login(), db) and groups(_login(), db)
    _save(db, 5, {"v": 2, "add": {}, "hide": ["careers-applications", "task-groups"]})
    for gate in (page, groups):
        with pytest.raises(HTTPException):
            gate(_login(), db)
    assert groups(_login(5, "Admin"), db)                               # never Admin / CEO


def test_hiding_one_report_leaves_the_others_as_the_role_had_them(db):
    set_builtin(db, 5, "TA", TA_TABS)
    _save(db, 5, {"v": 2, "add": {}, "hide": ["reports/productivity"]})
    u = _login()
    assert crm_deps.subtab_choice_for(db, u, "reports", "productivity") == "hide"
    assert crm_deps.subtab_choice_for(db, u, "reports", "profiles") == "default"
    # The role ticked ONE section and it is hidden here: the others must not appear.
    set_builtin(db, 5, "TA", TA_TABS, {"reports": {"tab:productivity": "view"}})
    assert crm_deps.subtab_choice_for(db, u, "reports", "profiles") == "hide"
    # Same for a role with no permissions set.
    set_builtin(db, 6, "TA", None)
    _save(db, 6, {"v": 2, "add": {}, "hide": ["reports/productivity"]})
    assert crm_deps.subtab_choice_for(db, _login(6), "reports", "productivity") == "hide"


# --------------------------------------------------------------------- API
@pytest.fixture()
def client(db):  # noqa: F811
    from models.base import users_table_stub
    import sqlalchemy as sa
    have = {c["name"] for c in sa.inspect(db.get_bind()).get_columns("registration_data")}
    for col in ("full_name", "email", "username", "role", "is_active"):
        if col not in have:
            db.execute(sa.text(f"ALTER TABLE registration_data ADD COLUMN {col} {'BOOLEAN DEFAULT 1' if col == 'is_active' else 'TEXT'}"))
    db.execute(users_table_stub.insert().values(id=5))
    db.execute(sa.text("UPDATE registration_data SET full_name='Amit', username='amit', role='hr', is_active=1 WHERE id=5"))
    db.commit()
    app = FastAPI()
    app.include_router(users_router.router)
    app.include_router(me_router.router)
    who = {"u": crm_deps.CurrentUser(id=1, username="admin", roles={"Admin"})}

    def _db():
        yield db
    app.dependency_overrides[crm_deps.get_crm_db] = _db
    app.dependency_overrides[crm_deps.get_current_user] = lambda: who["u"]
    c = TestClient(app)
    c.who = who
    return c


def test_manage_page_round_trip(client, db):
    prefix = next(r.path for r in users_router.router.routes if r.path.endswith("/{user_id}/tab-access"))
    url = prefix.replace("{user_id}", "5")
    set_builtin(db, 5, "TA", TA_TABS)
    _save(db, 5, ["crm:dashboard", "crm:candidates", "crm:reports"])   # Emails was unticked, the old way
    page = client.get(url).json()["data"]
    assert page["role_tabs"]["emails"] == "view" and page["exceptions"]["legacy"] is True
    assert page["unticked_before"] == ["emails"]
    assert {"task-groups", "talent-pool", "iv:ats"} <= {t["key"] for t in page["tabs"]}
    assert "leave-desk" in {t["key"] for t in page["hide_only"]}
    reports = next(t for t in page["tabs"] if t["key"] == "reports")
    assert "rmg_productivity" in {s["key"] for s in reports["subtabs"]}

    r = client.post(url, json={"add": {}, "hide": ["emails"]})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["exceptions"] == {"add": {}, "hide": ["emails"], "legacy": False}
    client.who["u"] = _login()
    me = client.get("/api/me").json()["data"]
    assert "crm:emails" not in me["tab_access"] and me["access"]["hidden"] == ["emails"]
    client.who["u"] = crm_deps.CurrentUser(id=1, username="admin", roles={"Admin"})
    assert client.post(url, json={"add": {"nope": "view"}}).status_code == 400
    assert client.post(url, json={"add": {}, "hide": []}).json()["data"]["exceptions"] is None
    assert "emails" in effective_access(db, 5, {"TA"})["tabs"]
    client.who["u"] = _login()
    assert client.post(url, json={"hide": ["emails"]}).status_code == 403


def test_admin_keeps_every_tab(db):
    _save(db, 9, {"v": 2, "add": {}, "hide": ["emails"]})
    assert effective_access(db, 9, {"Admin"})["full"] is True
    assert crm_deps.gated_read("emails")(_login(9, "Admin"), db)


def test_audit_line_names_the_tabs():
    from services.access_audit import describe
    line = describe({"tab_exceptions": None, "tab_access": ["crm:pos"]},
                    {"tab_exceptions": {"add": {"pos": "view"}, "hide": ["emails", "reports/revenue"], "legacy": False}})
    assert line == "Tab exceptions: none → hidden: Emails, Reports ▸ Revenue · extra: Purchase Orders (view)"


def test_the_emails_lists_refuse_a_login_without_the_tab(db):
    """The lists themselves had no tab check — hiding Emails was menu-only."""
    import inspect

    from routers.crm import candidates as c
    for fn in (c.email_tags, c.email_threads, c.email_conversations):
        assert inspect.signature(fn).parameters["user"].default.dependency is c.EMAILS_READ
    set_builtin(db, 5, "TA", TA_TABS)
    assert c.EMAILS_READ(_login(), db)
    _save(db, 5, {"v": 2, "add": {}, "hide": ["emails"]})
    with pytest.raises(HTTPException):
        c.EMAILS_READ(_login(), db)
