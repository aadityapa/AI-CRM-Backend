"""Milestones of a SOW project — invoices without timesheets (30 Nov 2026).

User ask: "at project create ask T&M (with timesheet) or SOW (invoice by
milestone). For a SOW project replace the Timesheet tab with Milestones; Sales
adds, updates and deletes milestones; Finance generates the invoice from a
milestone — no rate, no quantity."

A milestone is a row of `po_billing_plan_items` with the project set — the
SAME table as the PO page's billing plan, so a milestone shows there too once
it has a PO, and Pending work / Predicted revenue read both. The PO is
optional while Sales plans; Finance picks it when the invoice is generated.

Rules (pinned by tests/test_project_milestones.py):
* Only a SOW project has milestones (`projects.billing_model`).
* A milestone needs what it is for and an amount BEFORE GST (> ₹0); the date
  and the PO are optional. A PO must belong to the project's customer and the
  milestones on one PO may not add up to more than its value.
* An invoiced milestone is locked — its invoice decides (edit / delete → 409).
* Generating the invoice: the number Finance types (once only), the invoice
  date, the PO (the milestone's, else the one picked), and ONE line = the
  milestone's description × its amount (`manual_invoice`). The due date follows
  the branch / PO credit days when blank.
"""
from __future__ import annotations

from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from models import Invoice, POProjectAllocation, Project, PurchaseOrder
from models.finance import POStatus
from models.po_billing import POBillingPlanItem
from services.billing_rules import is_sow
from services.po_billing_plan import STATES, serialize_item

MAX_MILESTONES = 120
NOT_SOW = ("This project bills from timesheets (T&M). Switch it to a SOW project in Edit project "
           "to bill it by milestone.")


def _d(v) -> Decimal:
    return Decimal(str(v or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def require_sow(project: Project) -> None:
    if not is_sow(project):
        raise HTTPException(status_code=400, detail=NOT_SOW)


def milestones_of(db: Session, project_id: int) -> list[POBillingPlanItem]:
    return list(db.execute(
        select(POBillingPlanItem).where(POBillingPlanItem.project_id == project_id)
        .order_by(POBillingPlanItem.s_no, POBillingPlanItem.id)
    ).scalars())


def _po_status(po: PurchaseOrder) -> str:
    return getattr(po.status, "value", po.status)


def project_pos(db: Session, project: Project, today: date | None = None) -> list[dict]:
    """The POs a milestone may draw: the project's own (allocated) first, then
    the customer's other live POs. Cancelled POs are left out."""
    today = today or date.today()
    linked = {pid for (pid,) in db.execute(
        select(POProjectAllocation.po_id).where(POProjectAllocation.project_id == project.id)).all()}
    pos = db.execute(
        select(PurchaseOrder).where(PurchaseOrder.customer_id == project.customer_id)
        .order_by(PurchaseOrder.id.desc())
    ).scalars().all()
    out = []
    for po in pos:
        status = _po_status(po)
        if status == POStatus.CANCELLED.value:
            continue
        # 0174: a $ project's milestones draw $ POs only.
        if (getattr(po, "currency", None) or "INR") != (getattr(project, "currency", None) or "INR"):
            continue
        out.append({
            "id": po.id, "po_number": po.po_number, "status": status,
            "total_value": float(_d(po.total_value)), "balance": float(_d(po.balance_value)),
            "start_date": po.start_date.isoformat() if po.start_date else None,
            "end_date": po.end_date.isoformat() if po.end_date else None,
            "expired": bool(po.end_date and po.end_date < today),
            "tax_slab": float(po.tax_slab) if po.tax_slab is not None else None,
            "currency": getattr(po, "currency", None) or "INR",
            "linked": po.id in linked,
        })
    out.sort(key=lambda p: (not p["linked"], p["status"] != POStatus.ACTIVE.value, p["expired"]))
    return out


def suggested_po(pos: list[dict], amount: float) -> int | None:
    """PURE — the PO to pre-select: a live, unexpired PO of the project whose
    balance pays the milestone, else any live PO that does, else None."""
    live = [p for p in pos if p["status"] == POStatus.ACTIVE.value and not p["expired"]]
    for group in ([p for p in live if p["linked"]], live):
        for p in group:
            if p["balance"] >= amount - 0.005:
                return p["id"]
    return None


def milestones_payload(db: Session, project: Project, today: date | None = None) -> dict:
    from services.crm_common import next_sequence_number
    from services.proforma import invoice_credit_days

    today = today or date.today()
    items = milestones_of(db, project.id)
    rows = [serialize_item(i, today) for i in items]
    pos = project_pos(db, project, today)
    po_numbers = {p["id"]: p["po_number"] for p in pos}
    for item, row in zip(items, rows):
        row["po_number"] = po_numbers.get(item.po_id) or (item.po.po_number if item.po_id and item.po else None)
        row["suggested_po_id"] = item.po_id or suggested_po(pos, row["amount"])
    total = sum((_d(r["amount"]) for r in rows), Decimal("0"))
    invoiced = sum((_d(r["invoice"]["sub_total"]) for r in rows if r["invoice"]), Decimal("0"))
    to_raise = sum((_d(r["amount"]) for r in rows if not r["invoice"]), Decimal("0"))
    collected = sum((_d(r["invoice"]["grand_total"]) - _d(r["invoice"]["balance"])
                     for r in rows if r["invoice"]), Decimal("0"))
    counts = {s: sum(1 for r in rows if r["state"] == s) for s in STATES}
    nxt = next((r for r in rows if r["state"] in ("overdue", "due", "upcoming", "unplanned")), None)
    po_value = sum((_d(p["total_value"]) for p in pos if p["linked"]), Decimal("0"))
    try:
        days, src = invoice_credit_days(db, project.id, None)
    except Exception:  # noqa: BLE001
        days, src = 30, "default"
    return {
        "project": {"id": project.id, "name": project.name, "customer_id": project.customer_id,
                    "billing_model": project.billing_model or "TM"},
        "items": rows,
        "summary": {
            "milestones": len(rows), "total": float(total), "invoiced": float(invoiced),
            "to_raise": float(to_raise), "collected": float(collected),
            "po_value": float(po_value), "counts": counts, "next": nxt,
            "progress_pct": round(float(invoiced / total * 100), 1) if total else 0.0,
        },
        "pos": pos,
        "credit_days": days, "credit_days_source": src,
        "currency": getattr(project, "currency", None) or "INR",
        "next_invoice_number": next_sequence_number(db, Invoice, Invoice.invoice_number, "INV"),
    }


def _clean(project: Project, db: Session, data: dict) -> dict:
    desc = " ".join(str(data.get("description") or "").split())
    if not desc:
        raise HTTPException(status_code=400, detail="Write what the milestone is for")
    if len(desc) > 512:
        raise HTTPException(status_code=400, detail="The description is too long (512 characters at most)")
    try:
        amount = _d(data.get("amount"))
    except Exception:
        raise HTTPException(status_code=400, detail="The amount must be a number")
    if amount <= 0:
        raise HTTPException(status_code=400, detail="The amount must be more than ₹0")
    planned = data.get("planned_date")
    if isinstance(planned, str):
        planned = date.fromisoformat(planned) if planned else None
    po_id = data.get("po_id") or None
    if po_id:
        po = db.get(PurchaseOrder, int(po_id))
        if po is None or po.customer_id != project.customer_id:
            raise HTTPException(status_code=400, detail="That PO is not this project's customer's")
        if _po_status(po) == POStatus.CANCELLED.value:
            raise HTTPException(status_code=400, detail=f"PO {po.po_number} is cancelled")
    notes = str(data.get("notes") or "").strip() or None
    return {"description": desc, "amount": amount, "planned_date": planned,
            "po_id": int(po_id) if po_id else None, "notes": notes}


def _check_po_total(db: Session, po_id: int | None, amount: Decimal, exclude_id: int | None) -> None:
    if not po_id:
        return
    po = db.get(PurchaseOrder, po_id)
    others = db.execute(
        select(POBillingPlanItem).where(POBillingPlanItem.po_id == po_id)
    ).scalars().all()
    total = amount + sum((_d(i.invoice.sub_total if i.invoice_id and i.invoice is not None else i.amount)
                          for i in others if i.id != exclude_id), Decimal("0"))
    if total > _d(po.total_value):
        raise HTTPException(status_code=400, detail=(
            f"Milestones on PO {po.po_number} would add up to ₹{total:,.2f} — more than its value "
            f"₹{_d(po.total_value):,.2f} (before GST). Lower the amount or pick another PO."))


def _renumber(db: Session, project_id: int) -> None:
    items = milestones_of(db, project_id)
    items.sort(key=lambda i: (i.planned_date or date.max, i.id or 0))
    for n, i in enumerate(items, start=1):
        i.s_no = n


def save_milestone(db: Session, project: Project, data: dict, user_id: int | None,
                   item: POBillingPlanItem | None = None) -> POBillingPlanItem:
    """Add (item None) or update one milestone. No commit."""
    require_sow(project)
    if item is not None:
        if item.project_id != project.id:
            raise HTTPException(status_code=404, detail="Milestone not found")
        if item.invoice_id:
            raise HTTPException(status_code=409, detail=(
                f"This milestone is already invoiced ({item.invoice.invoice_number if item.invoice else 'an invoice'}) "
                "— its invoice decides. Correct the invoice instead."))
    elif len(milestones_of(db, project.id)) >= MAX_MILESTONES:
        raise HTTPException(status_code=400, detail=f"At most {MAX_MILESTONES} milestones on a project")
    clean = _clean(project, db, data)
    _check_po_total(db, clean["po_id"], clean["amount"], item.id if item is not None else None)
    if item is None:
        item = POBillingPlanItem(project_id=project.id, created_by=user_id, s_no=0)
        db.add(item)
    for k, v in clean.items():
        setattr(item, k, v)
    db.flush()
    _renumber(db, project.id)
    db.flush()
    return item


def delete_milestone(db: Session, project: Project, item: POBillingPlanItem) -> None:
    if item.project_id != project.id:
        raise HTTPException(status_code=404, detail="Milestone not found")
    if item.invoice_id:
        raise HTTPException(status_code=409, detail=(
            "This milestone is already invoiced — delete or correct the invoice first."))
    db.delete(item)
    db.flush()
    _renumber(db, project.id)


def raise_milestone_invoice(db: Session, project: Project, item: POBillingPlanItem, *,
                            invoice_number: str, invoice_date: date, due_date: date | None,
                            po_id: int | None, round_off: bool, user_id: int | None,
                            exchange_rate=None) -> Invoice:
    """Generate the tax invoice of one milestone. No commit."""
    from services.manual_invoice import LineIn, create_manual_invoice

    require_sow(project)
    if item.project_id != project.id:
        raise HTTPException(status_code=404, detail="Milestone not found")
    if item.invoice_id:
        raise HTTPException(status_code=409, detail=(
            f"This milestone is already invoiced ({item.invoice.invoice_number if item.invoice else 'an invoice'})."))
    pid = item.po_id or po_id
    if not pid:
        raise HTTPException(status_code=400, detail="Pick the purchase order this invoice draws from")
    po = db.get(PurchaseOrder, int(pid))
    if po is None or po.customer_id != project.customer_id:
        raise HTTPException(status_code=400, detail="That PO is not this project's customer's")
    if item.po_id and po_id and int(po_id) != item.po_id:
        raise HTTPException(status_code=400, detail=(
            "This milestone is planned on another PO — change it on the milestone first."))
    if not item.po_id:
        _check_po_total(db, po.id, _d(item.amount), item.id)
    inv = create_manual_invoice(
        db, project_id=project.id, po=po, invoice_number=invoice_number, invoice_date=invoice_date,
        due_date=due_date, lines=[LineIn(item.description[:512], Decimal("1"), _d(item.amount))],
        user_id=user_id, round_off=round_off, require_number=True, exchange_rate=exchange_rate,
    )
    item.po_id = po.id
    item.invoice_id = inv.id
    db.flush()
    return inv
