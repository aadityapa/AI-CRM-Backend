"""PO billing plan — SOW / fixed-price billing (30 Nov 2026).

* GET  /api/purchase-orders/{po_id}/billing-plan            the plan + PO figures
* PUT  /api/purchase-orders/{po_id}/billing-plan            replace the open rows
* POST /api/purchase-orders/{po_id}/billing-plan/{item_id}/invoice
                                                            raise the tax invoice
* GET  /api/billing-plan/due                                every row due / overdue

Reading follows the PO page (`pos` tab: Finance · Sales Head · Sales); the plan
is written with the PO's own right (`po.manage`) and an invoice is raised with
the invoice right (`invoice.manage`, Finance) — Admin / CEO always.
"""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from crm_deps import CurrentUser, gated_read, gated_write_action, get_crm_db
from models.po_billing import POBillingPlanItem
from schemas.common import envelope
from services import po_billing_plan as plan
from services.finance import get_po_or_404, serialize_invoice

router = APIRouter(prefix="/api", tags=["CRM: PO billing plan"])

PLAN_READ = gated_read("pos", "Finance", "Sales_Head", "Sales")
PLAN_WRITE = gated_write_action("po.manage", "pos", "Finance")
RAISE_WRITE = gated_write_action("invoice.manage", "invoices", "Finance")


class PlanRowIn(BaseModel):
    id: int | None = None
    description: str = Field(default="", max_length=512)
    planned_date: date | None = None
    amount: float | None = None
    percent: float | None = None
    project_id: int | None = None
    notes: str | None = Field(default=None, max_length=2000)


class PlanIn(BaseModel):
    items: list[PlanRowIn] = Field(default_factory=list)


class RaiseIn(BaseModel):
    invoice_number: str = Field(default="", max_length=64)
    invoice_date: date
    due_date: date | None = None
    description: str | None = Field(default=None, max_length=512)
    amount: float | None = None
    project_id: int | None = None
    exchange_rate: float | None = None
    round_off: bool = False


@router.get("/billing-plan/due")
def billing_plan_due(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(PLAN_READ)):
    """Every open plan row planned up to the end of this month, oldest first."""
    today = date.today()
    rows = []
    for item, po in plan.due_rows(db, today):
        row = plan.serialize_item(item, today)
        row.update({"po_id": po.id if po else None, "po_number": po.po_number if po else None,
                    "customer_id": po.customer_id if po else None})
        rows.append(row)
    return envelope(rows, meta={"total": len(rows)})


@router.get("/purchase-orders/{po_id}/billing-plan")
def get_billing_plan(po_id: int, db: Session = Depends(get_crm_db),
                     user: CurrentUser = Depends(PLAN_READ)):
    po = get_po_or_404(db, po_id)
    return envelope(plan.plan_payload(db, po))


@router.put("/purchase-orders/{po_id}/billing-plan")
def put_billing_plan(po_id: int, body: PlanIn, db: Session = Depends(get_crm_db),
                     user: CurrentUser = Depends(PLAN_WRITE)):
    po = get_po_or_404(db, po_id)
    plan.save_plan(db, po, [r.model_dump() for r in body.items], user.id)
    from services.crm_common import log_activity
    from models import POActivityLog
    try:
        with db.begin_nested():
            log_activity(db, POActivityLog, "po_id", po.id, user.id, "BILLING_PLAN_SAVED",
                         f"Billing plan saved — {len(body.items)} row(s)")
    except Exception:
        pass
    db.commit()
    return envelope(plan.plan_payload(db, po), "Billing plan saved")


@router.post("/purchase-orders/{po_id}/billing-plan/{item_id}/invoice")
def raise_plan_invoice(po_id: int, item_id: int, body: RaiseIn, db: Session = Depends(get_crm_db),
                       user: CurrentUser = Depends(RAISE_WRITE)):
    po = get_po_or_404(db, po_id)
    item = db.get(POBillingPlanItem, item_id)
    if item is None or item.po_id != po.id:
        raise HTTPException(status_code=404, detail="Plan row not found")
    inv = plan.raise_invoice(
        db, po, item, invoice_number=body.invoice_number, invoice_date=body.invoice_date,
        due_date=body.due_date, description=body.description, amount=body.amount,
        project_id=body.project_id, round_off=body.round_off, user_id=user.id,
        exchange_rate=body.exchange_rate,
    )
    db.commit()
    db.refresh(inv)
    return envelope({"invoice": serialize_invoice(inv, detail=True, db=db),
                     "plan": plan.plan_payload(db, po)},
                    f"Invoice {inv.invoice_number} raised for “{item.description}”")
