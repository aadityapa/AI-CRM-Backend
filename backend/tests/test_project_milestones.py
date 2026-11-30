"""SOW projects billed by milestone (30 Nov 2026).

User ask: "at project create ask T&M (timesheet) or SOW (milestones); a SOW
project has a Milestones tab instead of Timesheet; Sales adds / updates /
deletes milestones; the invoice is generated from the milestone — no Rate, no
Qty."

Run:  cd backend && python -m pytest tests/test_project_milestones.py -q
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from fastapi import HTTPException

from crm_deps import CurrentUser
from tests.test_customer_receipts import db  # noqa: F401 — fixture
from tests.test_po_billing_plan import FIN, _sow

SALES = CurrentUser(id=2, username="sales", full_name="Sales", roles={"Sales"})
HR = CurrentUser(id=3, username="hr", full_name="HR", roles={"HR"})


def _make_sow(db, value="1200000"):  # noqa: F811
    cust, proj, po = _sow(db, value)
    proj.billing_model = "SOW"
    db.commit()
    return cust, proj, po


def test_sow_owes_no_timesheet_and_cannot_create_one():
    from types import SimpleNamespace as NS
    from services.billing_rules import is_sow, owed_months
    pe = NS(billing_date=date(2026, 4, 1), onboarding_date=date(2026, 4, 1), exit_date=None)
    tm = NS(billing_model="TM", end_date=None)
    sow = NS(billing_model="SOW", end_date=None)
    assert is_sow(sow) and not is_sow(tm) and not is_sow(NS())
    assert owed_months(pe, sow, date(2026, 11, 30)) == []
    assert owed_months(pe, tm, date(2026, 11, 30), start=date(2026, 10, 1)) == [(2026, 10), (2026, 11)]


def test_sales_adds_updates_deletes_and_a_tm_project_refuses(db):  # noqa: F811
    from routers.crm.project_milestones import (
        MilestoneIn, add_milestone, list_milestones, milestone_writer, remove_milestone, update_milestone,
    )
    _c, proj, po = _sow(db)                         # still T&M
    with pytest.raises(HTTPException) as err:
        add_milestone(proj.id, MilestoneIn(description="M1", amount=1000), db=db, user=SALES)
    assert "timesheets (T&M)" in err.value.detail
    proj.billing_model = "SOW"; db.commit()

    d = add_milestone(proj.id, MilestoneIn(description="Build", amount=700000,
                                           planned_date=date(2027, 1, 31)), db=db, user=SALES)["data"]
    d = add_milestone(proj.id, MilestoneIn(description="Design sign-off", amount=500000,
                                           planned_date=date(2026, 10, 31), po_id=po.id), db=db, user=SALES)["data"]
    assert [r["description"] for r in d["items"]] == ["Design sign-off", "Build"]   # ordered by date
    assert d["summary"]["total"] == 1200000 and d["summary"]["to_raise"] == 1200000
    assert d["items"][1]["suggested_po_id"] == po.id                                  # the project's PO
    assert d["can"]["edit"] is True and d["can"]["raise"] is False                   # Sales does not raise

    first = d["items"][0]
    with pytest.raises(HTTPException) as err:       # more than the PO on one PO
        update_milestone(proj.id, first["id"], MilestoneIn(description="Design", amount=1300000, po_id=po.id),
                         db=db, user=SALES)
    assert "more than its value" in err.value.detail
    d = update_milestone(proj.id, first["id"], MilestoneIn(description="Design", amount=400000, po_id=po.id,
                                                           planned_date=date(2026, 10, 31)),
                         db=db, user=SALES)["data"]
    assert d["items"][0]["amount"] == 400000
    d = remove_milestone(proj.id, d["items"][1]["id"], db=db, user=SALES)["data"]
    assert len(d["items"]) == 1 and len(list_milestones(proj.id, db=db, user=FIN)["data"]["items"]) == 1

    with pytest.raises(HTTPException):              # HR is neither Sales nor templated
        milestone_writer(user=HR, db=db)


def test_finance_generates_the_invoice_from_the_milestone(db):  # noqa: F811
    from routers.crm.project_milestones import (
        MilestoneIn, MilestoneInvoiceIn, add_milestone, raise_milestone_invoice, remove_milestone,
    )
    _c, proj, po = _make_sow(db)
    item = add_milestone(proj.id, MilestoneIn(description="Milestone 1 — Design sign-off", amount=632123),
                         db=db, user=SALES)["data"]["items"][0]
    with pytest.raises(HTTPException) as err:       # no PO picked
        raise_milestone_invoice(proj.id, item["id"], MilestoneInvoiceIn(
            invoice_number="INV-2026-015", invoice_date=date(2026, 11, 30)), db=db, user=FIN)
    assert "purchase order" in err.value.detail
    res = raise_milestone_invoice(proj.id, item["id"], MilestoneInvoiceIn(
        invoice_number="INV-2026-015", invoice_date=date(2026, 11, 30), po_id=po.id), db=db, user=FIN)
    inv = res["data"]["invoice"]
    assert inv["invoice_number"] == "INV-2026-015" and float(inv["sub_total"]) == 632123
    lines = inv.get("lines") or inv.get("line_items") or []
    assert lines and lines[0]["description"] == "Milestone 1 — Design sign-off"
    ms = res["data"]["milestones"]
    assert ms["items"][0]["state"] == "invoiced" and ms["items"][0]["po_id"] == po.id
    assert ms["summary"]["invoiced"] == 632123
    db.refresh(po)
    assert po.balance_value == Decimal("1200000") - Decimal("632123")
    with pytest.raises(HTTPException) as err:       # locked once invoiced
        remove_milestone(proj.id, item["id"], db=db, user=SALES)
    assert err.value.status_code == 409


def test_a_due_milestone_without_po_reaches_pending_work(db):  # noqa: F811
    from routers.crm.project_milestones import MilestoneIn, add_milestone
    from services.pending_billing import collect_rows
    _c, proj, _po = _make_sow(db)
    add_milestone(proj.id, MilestoneIn(description="Kick-off", amount=100000,
                                       planned_date=date(2026, 11, 15)), db=db, user=SALES)
    rows = [r for r in collect_rows(db, today=date(2026, 11, 30)) if r["stage"] == "sow_to_raise"]
    assert len(rows) == 1 and rows[0]["po_id"] is None and rows[0]["project_id"] == proj.id
    assert rows[0]["note"] == "Kick-off"
