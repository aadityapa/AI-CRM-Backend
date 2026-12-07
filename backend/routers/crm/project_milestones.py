"""Milestones of a SOW project (30 Nov 2026) — see services/project_milestones.py.

* GET    /api/projects/{project_id}/milestones                   list + figures + POs
* POST   /api/projects/{project_id}/milestones                   add one
* PUT    /api/projects/{project_id}/milestones/{milestone_id}    change one
* DELETE /api/projects/{project_id}/milestones/{milestone_id}    remove one
* POST   /api/projects/{project_id}/milestones/{milestone_id}/invoice
                                                                 generate its tax invoice

Reading follows the project page. Sales (Sales · Sales Manager · Sales Head),
Finance and Admin / CEO keep the milestones by role — anyone else needs the
Projects tab at Edit. Generating the invoice is Finance's (`invoice.manage`).
"""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from crm_deps import CurrentUser, gated_read, gated_write, gated_write_action, get_crm_db, get_current_user
from models.po_billing import POBillingPlanItem
from schemas.common import envelope
from services import project_milestones as ms
from services.finance import get_project_or_404, serialize_invoice

router = APIRouter(prefix="/api/projects", tags=["CRM: project milestones"])

MS_READ = gated_read("projects")
_PROJECT_EDIT = gated_write("projects", "Sales", "Sales_Head", "Finance")
RAISE_WRITE = gated_write_action("invoice.manage", "invoices", "Finance")
MILESTONE_ROLES = {"Admin", "CEO", "Sales", "Sales_Head", "Finance"}


def milestone_writer(user: CurrentUser = Depends(get_current_user),
                     db: Session = Depends(get_crm_db)) -> CurrentUser:
    """Sales / Finance by role; anyone else through the Projects Edit grant."""
    if user.roles & MILESTONE_ROLES:
        return user
    return _PROJECT_EDIT(user, db)


def _passes(gate, user: CurrentUser, db: Session) -> bool:
    try:
        gate(user, db)
        return True
    except HTTPException:
        return False


class MilestoneIn(BaseModel):
    description: str = Field(default="", max_length=512)
    amount: float | None = None
    planned_date: date | None = None
    po_id: int | None = None
    notes: str | None = Field(default=None, max_length=2000)


class MilestoneInvoiceIn(BaseModel):
    invoice_number: str = Field(default="", max_length=64)
    invoice_date: date
    due_date: date | None = None
    po_id: int | None = None
    round_off: bool = False
    #: 0173 — rupees per 1 unit on a dollar PO (required there).
    exchange_rate: float | None = None


def _item(db: Session, project_id: int, milestone_id: int) -> POBillingPlanItem:
    item = db.get(POBillingPlanItem, milestone_id)
    if item is None or item.project_id != project_id:
        raise HTTPException(status_code=404, detail="Milestone not found")
    return item


def _payload(db: Session, project, user: CurrentUser) -> dict:
    data = ms.milestones_payload(db, project)
    data["can"] = {"edit": _passes(milestone_writer, user, db),
                   "raise": _passes(RAISE_WRITE, user, db)}
    return data


@router.get("/{project_id}/milestones")
def list_milestones(project_id: int, db: Session = Depends(get_crm_db),
                    user: CurrentUser = Depends(MS_READ)):
    project = get_project_or_404(db, project_id)
    return envelope(_payload(db, project, user))


@router.post("/{project_id}/milestones")
def add_milestone(project_id: int, body: MilestoneIn, db: Session = Depends(get_crm_db),
                  user: CurrentUser = Depends(milestone_writer)):
    project = get_project_or_404(db, project_id)
    item = ms.save_milestone(db, project, body.model_dump(), user.id)
    db.commit()
    return envelope(_payload(db, project, user), f"Milestone “{item.description}” added")


@router.put("/{project_id}/milestones/{milestone_id}")
def update_milestone(project_id: int, milestone_id: int, body: MilestoneIn,
                     db: Session = Depends(get_crm_db), user: CurrentUser = Depends(milestone_writer)):
    project = get_project_or_404(db, project_id)
    item = ms.save_milestone(db, project, body.model_dump(), user.id, _item(db, project_id, milestone_id))
    db.commit()
    return envelope(_payload(db, project, user), f"Milestone “{item.description}” updated")


@router.delete("/{project_id}/milestones/{milestone_id}")
def remove_milestone(project_id: int, milestone_id: int, db: Session = Depends(get_crm_db),
                     user: CurrentUser = Depends(milestone_writer)):
    project = get_project_or_404(db, project_id)
    item = _item(db, project_id, milestone_id)
    name = item.description
    ms.delete_milestone(db, project, item)
    db.commit()
    return envelope(_payload(db, project, user), f"Milestone “{name}” deleted")


@router.post("/{project_id}/milestones/{milestone_id}/invoice")
def raise_milestone_invoice(project_id: int, milestone_id: int, body: MilestoneInvoiceIn,
                            db: Session = Depends(get_crm_db), user: CurrentUser = Depends(RAISE_WRITE)):
    project = get_project_or_404(db, project_id)
    item = _item(db, project_id, milestone_id)
    inv = ms.raise_milestone_invoice(
        db, project, item, invoice_number=body.invoice_number, invoice_date=body.invoice_date,
        due_date=body.due_date, po_id=body.po_id, round_off=body.round_off, user_id=user.id,
        exchange_rate=body.exchange_rate)
    db.commit()
    db.refresh(inv)
    return envelope({"invoice": serialize_invoice(inv, detail=True, db=db),
                     "milestones": _payload(db, project, user)},
                    f"Invoice {inv.invoice_number} generated for “{item.description}”")
