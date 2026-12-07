"""The billing plan of a purchase order — SOW / fixed-price billing (30 Nov 2026).

User ask (Brakes India): "for this customer we don't have any timesheet, just a
PO; we need to generate invoices based on the PO and then map payments."

A plan is the list of invoices to raise against one PO — monthly amounts or
milestones — each with a description, a planned date and an amount BEFORE GST.
"Raise invoice" on a row creates the tax invoice (`manual_invoice`) with the
number Finance types, and the row points at it. From then on it is an ordinary
invoice: customer approval → IRN → Received Amount mapping.

Rules (pinned by tests/test_po_billing_plan.py):
* A row's state is DERIVED: invoiced (its invoice exists) · overdue (planned
  before today) · due (planned this month) · upcoming · unplanned (no date).
* The plan may not add up to more than the PO value; a raised row is locked
  (its invoice decides) — to change it, delete / correct the invoice.
* Saving REPLACES the list of open rows; raised rows are kept whatever is sent.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from models import Invoice, POProjectAllocation, Project, PurchaseOrder
from models.finance import InvoiceKind
from models.po_billing import POBillingPlanItem

MAX_ROWS = 120
STATES = ("overdue", "due", "upcoming", "unplanned", "invoiced")
STATE_LABELS = {
    "overdue": "Overdue — raise it",
    "due": "Due this month",
    "upcoming": "Upcoming",
    "unplanned": "No date set",
    "invoiced": "Invoiced",
}


def _d(v) -> Decimal:
    return Decimal(str(v or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def month_end(d: date) -> date:
    nxt = date(d.year + (d.month == 12), 1 if d.month == 12 else d.month + 1, 1)
    return nxt - timedelta(days=1)


def item_state(planned: date | None, invoiced: bool, today: date) -> str:
    """PURE — what a plan row needs: before this month = overdue, this month =
    due, later = upcoming."""
    if invoiced:
        return "invoiced"
    if planned is None:
        return "unplanned"
    if planned < date(today.year, today.month, 1):
        return "overdue"
    if planned <= month_end(today):
        return "due"
    return "upcoming"


def po_projects(db: Session, po: PurchaseOrder) -> list[dict]:
    rows = db.execute(
        select(Project.id, Project.name).join(POProjectAllocation, POProjectAllocation.project_id == Project.id)
        .where(POProjectAllocation.po_id == po.id).order_by(Project.name)
    ).all()
    return [{"id": r.id, "name": r.name} for r in rows]


def customer_projects(db: Session, po: PurchaseOrder) -> list[dict]:
    """Projects of the PO's customer — a PO not yet allocated still needs one."""
    rows = db.execute(
        select(Project.id, Project.name).where(Project.customer_id == po.customer_id).order_by(Project.name)
    ).all()
    return [{"id": r.id, "name": r.name} for r in rows]


def project_for(db: Session, po: PurchaseOrder, item: POBillingPlanItem | None,
                wanted: int | None = None) -> int:
    """The project an invoice is raised on: the one asked for, else the row's,
    else the PO's only project. 400 with the reason otherwise."""
    pid = wanted or (item.project_id if item is not None else None)
    allowed = {p["id"] for p in customer_projects(db, po)} | {p["id"] for p in po_projects(db, po)}
    if pid:
        if pid not in allowed:
            raise HTTPException(status_code=400, detail="That project is not this PO's customer's")
        return int(pid)
    linked = po_projects(db, po)
    if len(linked) == 1:
        return linked[0]["id"]
    if not linked:
        mine = customer_projects(db, po)
        if len(mine) == 1:
            return mine[0]["id"]
    raise HTTPException(status_code=400, detail="Pick the project this invoice is for")


def _invoice_brief(inv: Invoice | None) -> dict | None:
    if inv is None:
        return None
    from services.billing_rules import INVOICE_STAGES, stage_of_invoice
    stage = stage_of_invoice(inv)
    return {
        "id": inv.id, "invoice_number": inv.invoice_number,
        "invoice_date": inv.invoice_date.isoformat() if inv.invoice_date else None,
        "sub_total": float(inv.sub_total or 0), "grand_total": float(inv.grand_total or 0),
        "balance": float(inv.balance_amount or 0), "stage": stage,
        "stage_label": dict(INVOICE_STAGES).get(stage, stage),
    }


def serialize_item(item: POBillingPlanItem, today: date) -> dict:
    inv = item.invoice if item.invoice_id else None
    state = item_state(item.planned_date, inv is not None, today)
    return {
        "id": item.id, "s_no": item.s_no, "description": item.description,
        "planned_date": item.planned_date.isoformat() if item.planned_date else None,
        "amount": float(item.amount or 0),
        "percent": float(item.percent) if item.percent is not None else None,
        "project_id": item.project_id, "notes": item.notes, "po_id": item.po_id,
        "state": state, "state_label": STATE_LABELS[state],
        "invoice": _invoice_brief(inv),
    }


def items_of(db: Session, po_id: int) -> list[POBillingPlanItem]:
    return list(db.execute(
        select(POBillingPlanItem).where(POBillingPlanItem.po_id == po_id)
        .order_by(POBillingPlanItem.s_no, POBillingPlanItem.id)
    ).scalars())


def plan_payload(db: Session, po: PurchaseOrder, today: date | None = None) -> dict:
    from services.crm_common import next_sequence_number
    from services.proforma import invoice_credit_days

    today = today or date.today()
    items = items_of(db, po.id)
    rows = [serialize_item(i, today) for i in items]
    planned = sum((_d(r["amount"]) for r in rows), Decimal("0"))
    raised = sum((_d(r["invoice"]["sub_total"]) for r in rows if r["invoice"]), Decimal("0"))
    to_raise = sum((_d(r["amount"]) for r in rows if not r["invoice"]), Decimal("0"))
    total = _d(po.total_value)
    counts = {s: sum(1 for r in rows if r["state"] == s) for s in STATES}
    nxt = next((r for r in rows if r["state"] in ("overdue", "due", "upcoming", "unplanned")), None)
    linked = po_projects(db, po)
    try:
        days, src = invoice_credit_days(db, linked[0]["id"] if len(linked) == 1 else None, po)
    except Exception:
        days, src = 30, "default"
    other_invoices = db.execute(
        select(Invoice).where(Invoice.po_id == po.id, Invoice.kind != InvoiceKind.PROFORMA.value)
        .where(Invoice.id.notin_([r["invoice"]["id"] for r in rows if r["invoice"]] or [0]))
    ).scalars().all()
    return {
        "po": {
            "id": po.id, "po_number": po.po_number, "customer_id": po.customer_id,
            "total_value": float(total), "consumed": float(_d(po.consumed_value)),
            "balance": float(_d(po.balance_value)),
            "start_date": po.start_date.isoformat() if po.start_date else None,
            "end_date": po.end_date.isoformat() if po.end_date else None,
            "tax_slab": float(po.tax_slab) if po.tax_slab is not None else None,
            "currency": getattr(po, "currency", None) or "INR",
            "status": getattr(po.status, "value", po.status),
        },
        "items": rows,
        "summary": {
            "po_value": float(total), "planned": float(planned), "not_planned": float(max(total - planned, Decimal("0"))),
            "raised": float(raised), "to_raise": float(to_raise), "counts": counts,
            "next": nxt,
            "other_invoices": len(other_invoices),
            "other_invoiced": float(sum((_d(i.sub_total) for i in other_invoices), Decimal("0"))),
        },
        "projects": linked or customer_projects(db, po),
        "project_linked": bool(linked),
        "credit_days": days, "credit_days_source": src,
        "next_invoice_number": next_sequence_number(db, Invoice, Invoice.invoice_number, "INV"),
    }


def _row_value(raw, key):
    return raw.get(key) if isinstance(raw, dict) else getattr(raw, key, None)


def save_plan(db: Session, po: PurchaseOrder, raw_items, user_id: int | None) -> None:
    """Replace the OPEN rows with `raw_items`; raised rows stay as they are.
    No commit."""
    existing = items_of(db, po.id)
    locked = [i for i in existing if i.invoice_id]
    open_rows = {i.id: i for i in existing if not i.invoice_id}
    locked_ids = {i.id for i in locked}

    allowed_projects = {p["id"] for p in customer_projects(db, po)}
    cleaned: list[dict] = []
    for n, raw in enumerate(raw_items or [], start=1):
        rid = _row_value(raw, "id")
        if rid in locked_ids:
            continue  # a raised row is decided by its invoice
        desc = " ".join(str(_row_value(raw, "description") or "").split())
        if not desc:
            raise HTTPException(status_code=400, detail=f"Row {n}: write what this invoice is for")
        if len(desc) > 512:
            raise HTTPException(status_code=400, detail=f"Row {n}: the description is too long")
        try:
            amount = _d(_row_value(raw, "amount"))
        except Exception:
            raise HTTPException(status_code=400, detail=f"Row {n}: the amount must be a number")
        if amount <= 0:
            raise HTTPException(status_code=400, detail=f"Row {n}: the amount must be more than ₹0")
        planned = _row_value(raw, "planned_date")
        if isinstance(planned, str):
            planned = date.fromisoformat(planned) if planned else None
        pct = _row_value(raw, "percent")
        pid = _row_value(raw, "project_id")
        if pid and int(pid) not in allowed_projects:
            raise HTTPException(status_code=400, detail=f"Row {n}: that project is not this customer's")
        cleaned.append({
            "id": rid if rid in open_rows else None, "description": desc, "amount": amount,
            "planned_date": planned, "percent": _d(pct) if pct not in (None, "") else None,
            "project_id": int(pid) if pid else None,
            "notes": (str(_row_value(raw, "notes") or "").strip() or None),
        })
    if len(cleaned) + len(locked) > MAX_ROWS:
        raise HTTPException(status_code=400, detail=f"At most {MAX_ROWS} rows in a plan")

    total = sum((r["amount"] for r in cleaned), Decimal("0")) + sum(
        (_d(i.invoice.sub_total if i.invoice is not None else i.amount) for i in locked), Decimal("0"))
    po_value = _d(po.total_value)
    if total > po_value:
        raise HTTPException(status_code=400, detail=(
            f"The plan adds up to ₹{total:,.2f} — more than the PO value ₹{po_value:,.2f} "
            "(before GST). Reduce a row or renew the PO."))

    keep = {r["id"] for r in cleaned if r["id"]}
    for rid, row in open_rows.items():
        if rid not in keep:
            db.delete(row)
    s_no = 0
    ordered = sorted(
        [("locked", i) for i in locked] + [("new", r) for r in cleaned],
        key=lambda t: (
            (t[1].planned_date if t[0] == "locked" else t[1]["planned_date"]) or date.max,
        ),
    )
    for kind, r in ordered:
        s_no += 1
        if kind == "locked":
            r.s_no = s_no
            continue
        row = open_rows.get(r["id"]) if r["id"] else None
        if row is None:
            row = POBillingPlanItem(po_id=po.id, created_by=user_id)
            db.add(row)
        row.s_no = s_no
        row.description = r["description"]
        row.amount = r["amount"]
        row.planned_date = r["planned_date"]
        row.percent = r["percent"]
        row.project_id = r["project_id"]
        row.notes = r["notes"]
    db.flush()


def raise_invoice(db: Session, po: PurchaseOrder, item: POBillingPlanItem, *, invoice_number: str,
                  invoice_date: date, due_date: date | None, description: str | None,
                  amount, project_id: int | None, round_off: bool, user_id: int | None,
                  exchange_rate=None) -> Invoice:
    """Create the tax invoice for one plan row. No commit."""
    from services.manual_invoice import LineIn, create_manual_invoice

    if item.po_id != po.id:
        raise HTTPException(status_code=404, detail="Plan row not found")
    if item.invoice_id:
        raise HTTPException(status_code=409, detail=(
            f"This row is already invoiced ({item.invoice.invoice_number if item.invoice else 'an invoice'})."))
    pid = project_for(db, po, item, project_id)
    amt = _d(amount if amount not in (None, "") else item.amount)
    if amt <= 0:
        raise HTTPException(status_code=400, detail="The amount must be more than 0")
    desc = " ".join(str(description or item.description or "").split())
    if not desc:
        raise HTTPException(status_code=400, detail="Write what this invoice is for")
    inv = create_manual_invoice(
        db, project_id=pid, po=po, invoice_number=invoice_number, invoice_date=invoice_date,
        due_date=due_date, lines=[LineIn(desc[:512], Decimal("1"), amt)], user_id=user_id,
        round_off=round_off, require_number=True, exchange_rate=exchange_rate,
    )
    item.invoice_id = inv.id
    item.project_id = item.project_id or pid
    db.flush()
    return inv


def due_rows(db: Session, today: date | None = None) -> list[tuple[POBillingPlanItem, PurchaseOrder]]:
    """Open plan rows planned up to the end of this month (Pending work)."""
    today = today or date.today()
    rows = db.execute(
        select(POBillingPlanItem, PurchaseOrder)
        .outerjoin(PurchaseOrder, PurchaseOrder.id == POBillingPlanItem.po_id)
        .where(POBillingPlanItem.invoice_id.is_(None),
               POBillingPlanItem.planned_date.isnot(None),
               POBillingPlanItem.planned_date <= month_end(today))
        .order_by(POBillingPlanItem.planned_date)
    ).all()
    # A SOW milestone may have no PO yet (0167) — it is still due.
    return [(r[0], r[1]) for r in rows]


def planned_by_month(db: Session, start: date, end: date) -> dict[str, Decimal]:
    """Open plan amounts by planned month "YYYY-MM" within [start, end] — the
    forecast's SOW part (timesheet customers come from the deployed team)."""
    out: dict[str, Decimal] = {}
    try:
        with db.begin_nested():
            rows = db.execute(
                select(POBillingPlanItem.planned_date, POBillingPlanItem.amount)
                .where(POBillingPlanItem.invoice_id.is_(None),
                       POBillingPlanItem.planned_date.isnot(None),
                       POBillingPlanItem.planned_date >= start,
                       POBillingPlanItem.planned_date <= end)
            ).all()
    except Exception:
        return out
    for d, amt in rows:
        key = f"{d.year:04d}-{d.month:02d}"
        out[key] = out.get(key, Decimal("0")) + _d(amt)
    return out


def forecast_rows(db: Session, customer_id: int | None = None, scope=None) -> list[dict]:
    """The open billing-plan rows as forecast entries (30 Nov 2026): one dict per
    row, ``{"sow": {"YYYY-MM": amount}, customer_id, project_id}`` —
    `revenue_forecast.month_prediction` adds them to Predicted revenue beside the
    deployed team (a SOW customer has no team). Never raises."""
    from services.revenue_report import project_in

    out: list[dict] = []
    try:
        with db.begin_nested():
            rows = db.execute(
                select(POBillingPlanItem, PurchaseOrder, Project.customer_id)
                .outerjoin(PurchaseOrder, PurchaseOrder.id == POBillingPlanItem.po_id)
                .outerjoin(Project, Project.id == POBillingPlanItem.project_id)
                .where(POBillingPlanItem.invoice_id.is_(None), POBillingPlanItem.planned_date.isnot(None))
            ).all()
            single: dict[int, int | None] = {}
            for po_id, pid in db.execute(select(POProjectAllocation.po_id, POProjectAllocation.project_id)).all():
                single[po_id] = pid if po_id not in single else None
    except Exception:  # noqa: BLE001 — a DB before 0166 has no plan
        return out
    for item, po, project_customer in rows:
        cid = po.customer_id if po is not None else project_customer
        if customer_id and cid != customer_id:
            continue
        pid = item.project_id or (single.get(po.id) if po is not None else None)
        if scope and not project_in(pid, scope):
            continue
        d = item.planned_date
        out.append({"sow": {f"{d.year:04d}-{d.month:02d}": float(item.amount or 0)},
                    "customer_id": cid, "project_id": pid, "plan_item_id": item.id})
    return out
