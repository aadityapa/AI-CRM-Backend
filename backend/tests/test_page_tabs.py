"""Six sidebar pages are grantable tabs (25 Nov 2026, migration 0161)."""
from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from services.access_registry import FIELDS_BY_TAB, SUB_TABS, TABS

PAGES = ("screening-desk", "careers-applications", "e-invoices",
         "received-amounts", "received-tds", "expenses")


def _migration():
    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0161_page_tabs.py"
    spec = importlib.util.spec_from_file_location("m0161", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_every_page_is_a_tab_and_new_sub_tabs_are_listed():
    for p in PAGES:
        assert p in TABS
    assert set(SUB_TABS["dashboard"]) == {"finance", "customer", "sales", "people", "billing", "approvals"}
    assert set(SUB_TABS["bench"]) == {"bench", "deployed", "groups", "insights", "training", "courses"}
    assert set(SUB_TABS["my-workspace"]) == {"home", "opportunities", "applications", "interviews", "training",
                                             "today", "tasks", "resume", "history", "referrals", "team"}
    assert "tab:tds-receipts" in FIELDS_BY_TAB["customers"]
    assert "tab:readiness" in FIELDS_BY_TAB["candidates"]


def test_the_migration_keeps_what_each_role_saw():
    m = _migration()
    assert m.pages_for("Finance", {"invoices": "create"}, None, True) == [
        "e-invoices", "received-amounts", "received-tds", "expenses"]
    assert m.pages_for("RMG", {"requirements": "edit"}, None, True) == [
        "screening-desk", "careers-applications"]
    # RMG whose saved Approvals list dropped the screening decision: no desk.
    assert m.pages_for("RMG", {"requirements": "edit"}, ["requirement.engineering_approve"], True) == [
        "careers-applications"]
    assert m.pages_for("GM", {}, None, False) == ["screening-desk", "careers-applications"]
    assert m.pages_for("Sales Manager", {"invoices": "view"}, [], False) == ["e-invoices"]
    assert m.pages_for("HR", {"invoices": "view"}, None, True) == []
    assert m.pages_for("TA", {"requirements": "edit"}, None, True) == ["careers-applications"]


def test_page_or_admits_the_page_grant_only_on_a_403(monkeypatch):
    import crm_deps

    def refuse(user, db):
        raise HTTPException(status_code=403, detail="no")

    dep = crm_deps.page_or("expenses", refuse)
    user = SimpleNamespace(id=7, roles={"GM"})
    monkeypatch.setattr(crm_deps, "page_granted", lambda db, u, pages, mode="view": pages == "expenses")
    assert dep(user=user, db=None) is user
    monkeypatch.setattr(crm_deps, "page_granted", lambda db, u, pages, mode="view": False)
    with pytest.raises(HTTPException):
        dep(user=user, db=None)
