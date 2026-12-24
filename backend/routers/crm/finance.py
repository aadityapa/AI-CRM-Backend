"""Finance module: purchase orders, allocations, invoices, payments, TDS.

Writes: Finance (Admin implicit). Reads: Finance + Sales_Head.
All GST/TDS math and balance mutations go through services/tax.py.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

import sqlalchemy as sa
from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from crm_deps import (
    CurrentUser, PageParams, gated_read, gated_write, gated_write_action,
    get_crm_db, get_current_user, page_params, role_required,
)
from models import (
    Customer,
    CustomerBranch,
    Employee,
    Invoice,
    InvoiceLine,
    InvoicePayment,
    PaymentStatus,
    POProjectAllocation,
    POStatus,
    Project,
    PurchaseOrder,
    TdsPayment,
    TdsRecord,
    TdsStatus,
    Timesheet,
    TimesheetActivityLog,
)
from models.finance import InvoiceKind
from schemas.common import RejectIn, envelope
from schemas.finance import (
    AddressSnapshotIn,
    AllocationHsnUpdate,
    AllocationIn,
    ConvertProformaIn,
    InvoiceCreate,
    InvoiceUpdate,
    PaymentIn,
    PaymentReverseIn,
    ProjectCreatePOIn,
    PurchaseOrderCreate,
    PurchaseOrderRenewIn,
    PurchaseOrderUpdate,
    TdsCreateIn,
    TdsPaymentIn,
)
from services import currency as _currency
from services import zero_rated as _zero_rated
from services import tax
from services.crm_common import log_activity, next_sequence_number, paginate, save_upload
from services.invoice_format import format_summary, normalize_invoice_format
from services.proforma import convert_to_tax_invoice, return_to_gm
from services import invoice_customer_approval as invoice_approval
from services.finance import (
    apply_gst_split,
    apply_invoice_gst_totals,
    apply_round_off,
    assert_po_allows_new_drawdown,
    compute_karnex_gst,
    consume_po_for_invoice,
    ensure_po_covers,
    ensure_unique_invoice_number,
    normalize_invoice_number,
    ensure_unique_po_number,
    fetch_po_activity_log,
    get_invoice_or_404,
    get_po_or_404,
    get_project_or_404,
    karnex_gst_tax_and_grand,
    log_po_activity,
    normalize_buyer_state_code_input,
    po_draw_amount,
    po_invoice_rows,
    primary_branch,
    primary_contact,
    require_tax_invoice,
    resolve_billing_branch,
    serialize_allocation,
    serialize_invoice,
    serialize_payment,
    serialize_po,
    serialize_tds,
    serialize_tds_payment,
    validate_branch,
    validate_contact,
    validate_customer,
)
from services.invoice_pdf import generate_invoice_pdf

router = APIRouter(prefix="/api", tags=["CRM: Finance"])

# Role lists admin-editable: Users tab -> Action Permissions. Admin/CEO always pass.
PO_WRITE = gated_write_action("po.manage", "pos", "Finance")
# Read floor includes Sales & Sales Head so the Access Template can grant them the
# PO tab (Admin/CEO/Finance always allowed). Without Sales here the role check
# rejects the tab before the template is ever consulted. Writes stay Finance-only.
PO_READ = gated_read("pos", "Finance", "Sales_Head", "Sales")
# PO expiry is a dashboard heads-up card (not the PO tab): role-only so Sales &
# Sales Head see it even without "pos" tab access. Admin/CEO included by default.
PO_EXPIRY_READ = role_required("Finance", "Sales_Head", "Sales")
INV_WRITE = gated_write_action("invoice.manage", "invoices", "Finance")
# Same as PO_READ: Sales & Sales Head can be granted the Invoices tab via the
# Access Template; writes remain Finance-only.
INV_READ = gated_read("invoices", "Finance", "Sales_Head", "Sales")
TDS_READ = gated_read("tds", "Finance")


def _enum_or_400(enum_cls, value: str, field: str):
    try:
        return enum_cls(value)
    except ValueError:
        allowed = ", ".join(m.value for m in enum_cls)
        raise HTTPException(status_code=400, detail=f"Invalid {field} '{value}'. Allowed: {allowed}")


def _status_value(status) -> str:
    return status.value if hasattr(status, "value") else str(status)


def _address_snapshot_dict(addr: AddressSnapshotIn | dict | None) -> dict | None:
    if addr is None:
        return None
    raw = addr.model_dump() if hasattr(addr, "model_dump") else dict(addr)
    cleaned = {k: (v.strip() if isinstance(v, str) else v) for k, v in raw.items()}
    if not any(cleaned.values()):
        return None
    return cleaned


# ===========================================================================
# Purchase orders
# ===========================================================================

@router.post("/purchase-orders")
def create_purchase_order(body: PurchaseOrderCreate, db: Session = Depends(get_crm_db),
                          user: CurrentUser = Depends(PO_WRITE)):
    validate_customer(db, body.customer_id)
    validate_branch(db, body.customer_id, body.billing_branch_id)
    validate_branch(db, body.customer_id, body.delivery_branch_id)
    validate_contact(db, body.customer_id, body.contact_person_id)
    _zero_rated.check_zero_rated_po(db, customer_id=body.customer_id,
                                    billing_branch_id=body.billing_branch_id,
                                    currency=body.currency, tax_slab=body.tax_slab,
                                    sez_supply=body.sez_supply)
    if body.employee_id is not None:
        from models import Employee
        if db.get(Employee, body.employee_id) is None:
            raise HTTPException(status_code=400, detail="employee_id: employee not found")

    po_number = (body.po_number or "").strip() or next_sequence_number(
        db, PurchaseOrder, PurchaseOrder.po_number, "PO")
    ensure_unique_po_number(db, po_number)

    po = PurchaseOrder(
        po_number=po_number,
        customer_id=body.customer_id,
        billing_branch_id=body.billing_branch_id,
        delivery_branch_id=body.delivery_branch_id,
        received_date=body.received_date,
        start_date=body.start_date,
        end_date=body.end_date,
        contact_person_id=body.contact_person_id,
        employee_id=body.employee_id,
        po_type=body.po_type,
        payment_terms=body.payment_terms,
        terms_conditions=body.terms_conditions,
        tax_slab=body.tax_slab,
        total_value=body.total_value,
        consumed_value=Decimal("0"),
        balance_value=body.total_value,  # total - consumed(0)
        status=POStatus.ACTIVE,
        billing_address_snapshot=_address_snapshot_dict(body.billing_address),
        delivery_address_snapshot=_address_snapshot_dict(body.delivery_address),
        currency=_currency.clean_currency(body.currency),
    )
    apply_gst_split(po, body.inter_state)
    db.add(po)
    db.flush()
    if body.employee_shares:
        _currency.set_shares(db, po, [s.model_dump() for s in body.employee_shares])
        db.flush()
    log_po_activity(db, po.id, user.id, "PO_CREATED",
                    comment=f"Purchase order {po.po_number} created"
                            + (f" in {po.currency}" if po.currency != "INR" else "")
                            + (" · GST 0 %: supply to an SEZ unit under LUT"
                               if body.sez_supply and _currency.is_zero_rated_slab(po.tax_slab) else ""))
    db.commit()
    db.refresh(po)
    return envelope(serialize_po(po, detail=True, db=db), "Purchase order created")


@router.get("/purchase-orders")
def list_purchase_orders(status: str | None = None, customer_id: int | None = None,
                         project_id: int | None = None,
                         pp: PageParams = Depends(page_params),
                         db: Session = Depends(get_crm_db),
                         user: CurrentUser = Depends(PO_READ)):
    stmt = select(PurchaseOrder)
    if status:
        stmt = stmt.where(PurchaseOrder.status == _enum_or_400(POStatus, status, "status"))
    if customer_id is not None:
        stmt = stmt.where(PurchaseOrder.customer_id == customer_id)
    if project_id is not None:
        # PROJECT-scoped POs (user decision, 27 Aug 2026): only POs that are
        # ALLOCATED to this project, or raised FOR one of its mapped employees
        # (purchase_orders.employee_id, 0086) — the project page used to list
        # the customer's entire PO book.
        from sqlalchemy import or_ as sa_or
        from models import ProjectEmployee
        alloc_pos = select(POProjectAllocation.po_id).where(
            POProjectAllocation.project_id == project_id)
        emp_ids = select(ProjectEmployee.employee_id).where(
            ProjectEmployee.project_id == project_id)
        stmt = stmt.where(sa_or(
            PurchaseOrder.id.in_(alloc_pos),
            PurchaseOrder.employee_id.in_(emp_ids),
        ))
    if pp.search:
        stmt = stmt.where(PurchaseOrder.po_number.ilike(f"%{pp.search}%"))
    stmt = stmt.order_by(PurchaseOrder.id.desc())
    items, meta = paginate(db, stmt, pp.page, pp.limit)
    rows = [serialize_po(po) for po in items]
    # Employee names on LIST rows too (28 Aug 2026): per-employee POs are the
    # norm now, so the PO book names who each PO was raised for. Batched —
    # one query per page, not one per row.
    emp_ids = {r["employee_id"] for r in rows if r.get("employee_id")}
    if emp_ids:
        from models import Employee
        names = {
            eid: " ".join(p for p in [first, last] if p) or f"#{eid}"
            for eid, first, last in db.execute(
                select(Employee.id, Employee.first_name, Employee.last_name)
                .where(Employee.id.in_(emp_ids))
            ).all()
        }
        for r in rows:
            r["employee_name"] = names.get(r.get("employee_id"))
    return envelope(rows, meta=meta)


# NOTE: this static route MUST be declared before GET /purchase-orders/{po_id}
# below, otherwise FastAPI would try to match "reports" as po_id (422).
# NOTE: literal route — MUST stay above /purchase-orders/{po_id} or FastAPI
# tries to coerce "check-number" into a po_id.
@router.get("/purchase-orders/check-number")
def check_po_number(po_number: str,
                    exclude_id: int | None = None,
                    db: Session = Depends(get_crm_db),
                    user: CurrentUser = Depends(PO_READ)):
    """Live duplicate check for the New-PO form (26 Aug 2026): a duplicate PO
    number used to surface only at Create, on the last step, as an easily
    missed toast — the field now warns while typing. `exclude_id` lets edit
    mode skip the record itself."""
    value = (po_number or "").strip()
    if not value:
        return envelope(data={"available": True})
    stmt = select(PurchaseOrder).where(PurchaseOrder.po_number == value)
    if exclude_id is not None:
        stmt = stmt.where(PurchaseOrder.id != exclude_id)
    existing = db.execute(stmt).scalars().first()
    if existing is None:
        return envelope(data={"available": True})
    cust = db.get(Customer, existing.customer_id) if existing.customer_id else None
    return envelope(data={
        "available": False,
        "existing": {"id": existing.id, "po_number": existing.po_number,
                     "customer_name": cust.name if cust else None},
    })


@router.get("/purchase-orders/reports/expiry")
def po_expiry_report(days: int = 45, db: Session = Depends(get_crm_db),
                     user: CurrentUser = Depends(PO_EXPIRY_READ)):
    """Active POs past (expired) or within `days` (default 45) of their end_date.

    Reporting-only: PO status is never auto-flipped (POStatus enum unchanged).
    Feeds the dashboard's PO-expiry warning card.
    """
    today = date.today()
    horizon = today + timedelta(days=max(1, min(days, 365)))
    rows = db.execute(
        select(PurchaseOrder, Customer.name)
        .join(Customer, Customer.id == PurchaseOrder.customer_id)
        .where(
            PurchaseOrder.status == POStatus.ACTIVE,
            PurchaseOrder.end_date.is_not(None),
            PurchaseOrder.end_date <= horizon,
        )
        .order_by(PurchaseOrder.end_date, PurchaseOrder.id)
    ).all()

    expired: list[dict] = []
    expiring_soon: list[dict] = []
    for po, customer_name in rows:
        row = {
            "id": po.id,
            "po_number": po.po_number,
            "customer_name": customer_name,
            "end_date": po.end_date.isoformat(),
            "balance_value": float(po.balance_value) if po.balance_value is not None else None,
            "total_value": float(po.total_value) if po.total_value is not None else None,
        }
        if po.end_date < today:
            row["days_overdue"] = (today - po.end_date).days
            expired.append(row)
        else:
            row["days_left"] = (po.end_date - today).days
            expiring_soon.append(row)
    return envelope({"expired": expired, "expiring_soon": expiring_soon})


@router.get("/zero-rated-audit")
def zero_rated_audit(db: Session = Depends(get_crm_db),
                     user: CurrentUser = Depends(role_required("Finance"))):
    """24 Dec 2026: every GST 0 % PO of an Indian customer and the invoices on it."""
    return envelope(_zero_rated.audit(db))


@router.get("/purchase-orders/{po_id}")
def get_purchase_order(po_id: int, db: Session = Depends(get_crm_db),
                       user: CurrentUser = Depends(PO_READ)):
    po = get_po_or_404(db, po_id)
    return envelope(serialize_po(po, detail=True, db=db))


@router.put("/purchase-orders/{po_id}")
def update_purchase_order(po_id: int, body: PurchaseOrderUpdate,
                          db: Session = Depends(get_crm_db),
                          user: CurrentUser = Depends(PO_WRITE)):
    po = get_po_or_404(db, po_id)
    if _status_value(po.status) == POStatus.CANCELLED.value:
        raise HTTPException(status_code=400, detail="Cannot update a cancelled purchase order")
    data = body.model_dump(exclude_unset=True)
    # Field-level template enforcement — the API twin of the greyed inputs.
    from services.access_templates import reject_view_only_fields
    reject_view_only_fields(db, user.id, set(user.roles), 'pos', data, {"po_number": "po_number", "customer_id": "customer_id",
        "contact_person_id": "contact_person_id", "po_type": "po_type",
        "start_date": "dates", "end_date": "dates", "payment_terms": "payment_terms",
        "tax_slab": "tax_slab", "total_value": "total_value", "status": "status"})


    if "po_number" in data and data["po_number"]:
        new_number = data["po_number"].strip()
        ensure_unique_po_number(db, new_number, exclude_id=po.id)
        po.po_number = new_number
    # CUSTOMER CHANGE (user request, 26 Aug 2026): a wrong pick on the New PO
    # form must be fixable — but only while nothing customer-scoped hangs off
    # the PO yet. Invoices or project allocations against the old customer
    # would become cross-customer garbage, so those block the change with a
    # message saying exactly what to remove. Runs BEFORE the branch/contact
    # blocks so their validation targets the NEW customer.
    if "customer_id" in data and data["customer_id"] is not None \
            and data["customer_id"] != po.customer_id:
        if po.invoices:
            raise HTTPException(status_code=400,
                                detail=f"Cannot change customer: {len(po.invoices)} invoice(s) "
                                       "exist against this PO")
        if po.allocations:
            raise HTTPException(status_code=400,
                                detail=f"Cannot change customer: {len(po.allocations)} project "
                                       "allocation(s) exist — remove them first")
        validate_customer(db, data["customer_id"])
        po.customer_id = data["customer_id"]
        # Old-customer references are meaningless now — cleared unless the
        # same payload provides replacements (validated below, new customer).
        if "billing_branch_id" not in data:
            po.billing_branch_id = None
        if "delivery_branch_id" not in data:
            po.delivery_branch_id = None
        if "contact_person_id" not in data:
            po.contact_person_id = None
    if "billing_branch_id" in data:
        validate_branch(db, po.customer_id, data["billing_branch_id"])
        po.billing_branch_id = data["billing_branch_id"]
    if "delivery_branch_id" in data:
        validate_branch(db, po.customer_id, data["delivery_branch_id"])
        po.delivery_branch_id = data["delivery_branch_id"]
    if "contact_person_id" in data:
        validate_contact(db, po.customer_id, data["contact_person_id"])
        po.contact_person_id = data["contact_person_id"]
    if "employee_id" in data:
        if data["employee_id"] is not None:
            from models import Employee
            if db.get(Employee, data["employee_id"]) is None:
                raise HTTPException(status_code=400, detail="employee_id: employee not found")
        po.employee_id = data["employee_id"]
    for field in ("received_date", "start_date", "end_date", "po_type",
                  "payment_terms", "terms_conditions"):
        if field in data:
            setattr(po, field, data[field])

    if "total_value" in data and data["total_value"] is not None:
        new_total = Decimal(str(data["total_value"]))
        if new_total < Decimal(str(po.consumed_value or 0)):
            raise HTTPException(status_code=400,
                                detail="total_value cannot be below already consumed value")
        po.total_value = new_total
        # Recompute balance through the tax layer (delta 0 re-derives balance/status).
        tax.apply_po_consumption(po, 0)

    if "currency" in data and data["currency"] is not None:
        new_cur = _currency.clean_currency(data["currency"])
        if new_cur != (po.currency or "INR"):
            if po.invoices:
                raise HTTPException(status_code=400, detail=(
                    f"Cannot change the currency: {len(po.invoices)} invoice(s) exist on this PO"))
            po.currency = new_cur

    # 24 Dec 2026: GST 0 % only for a foreign customer (or an SEZ unit under LUT).
    old_zero = _currency.is_zero_rated_slab(po.tax_slab)
    new_slab = data["tax_slab"] if "tax_slab" in data else po.tax_slab
    if _currency.is_zero_rated_slab(new_slab) and (
            not old_zero or any(k in data for k in ("customer_id", "billing_branch_id", "currency"))):
        _zero_rated.check_zero_rated_po(db, customer_id=po.customer_id,
                                        billing_branch_id=po.billing_branch_id,
                                        currency=po.currency, tax_slab=new_slab,
                                        sez_supply=bool(data.get("sez_supply")))
    if "tax_slab" in data or "inter_state" in data:
        if "tax_slab" in data:
            po.tax_slab = data["tax_slab"]
        inter_state = data.get("inter_state")
        if inter_state is None:
            inter_state = bool(po.igst and Decimal(str(po.igst)) > 0)
        apply_gst_split(po, inter_state)

    if "billing_address" in data:
        po.billing_address_snapshot = _address_snapshot_dict(data["billing_address"])
    if "delivery_address" in data:
        po.delivery_address_snapshot = _address_snapshot_dict(data["delivery_address"])
    if body.employee_shares is not None:
        _currency.set_shares(db, po, [s.model_dump() for s in body.employee_shares])
    elif "total_value" in data and po.employee_shares:
        # A smaller PO value must still hold the shares already set.
        _currency.plan_shares([{"employee_id": s.employee_id, "amount": s.amount}
                               for s in po.employee_shares], po.total_value)

    restamped: list[str] = []
    if old_zero != _currency.is_zero_rated_slab(po.tax_slab):
        db.flush()
        restamped = _zero_rated.restamp_proformas(db, po)
    data.pop("sez_supply", None)
    changed = ", ".join(sorted(data.keys())) or "nothing"
    log_po_activity(db, po.id, user.id, "PO_UPDATED",
                    comment=f"Purchase order {po.po_number} updated ({changed})"
                            + (f" · Proforma(s) re-rated: {', '.join(restamped)}" if restamped else ""))
    db.commit()
    db.refresh(po)
    return envelope(serialize_po(po, detail=True, db=db),
                    "Purchase order updated" + (
                        f" · GST on Proforma {', '.join(restamped)} updated to match" if restamped else ""))


@router.delete("/purchase-orders/{po_id}")
def delete_purchase_order(po_id: int, db: Session = Depends(get_crm_db),
                          user: CurrentUser = Depends(PO_WRITE)):
    from services.crm_common import commit_or_conflict
    from services.crm_delete import cascade_delete_invoices

    po = get_po_or_404(db, po_id)
    # Cascade deletable invoices (+ unpaid TDS); payments / credit notes still 409
    # with invoice numbers.
    if po.invoices:
        cascade_delete_invoices(db, list(po.invoices))
        db.flush()
    db.delete(po)
    commit_or_conflict(db, "Cannot delete: purchase order is still referenced by other records.")
    return envelope(message="Purchase order deleted")


@router.post("/purchase-orders/{po_id}/allocate-project")
def allocate_project(po_id: int, body: AllocationIn, db: Session = Depends(get_crm_db),
                     user: CurrentUser = Depends(PO_WRITE)):
    po = get_po_or_404(db, po_id)
    get_project_or_404(db, body.project_id)
    from services.currency import ensure_po_matches_project
    ensure_po_matches_project(db, po, body.project_id)   # 0174

    allocated_sum = db.execute(
        select(func.coalesce(func.sum(POProjectAllocation.allocated_amount), 0))
        .where(POProjectAllocation.po_id == po.id)
    ).scalar() or Decimal("0")
    if Decimal(str(allocated_sum)) + body.allocated_amount > Decimal(str(po.total_value)):
        raise HTTPException(status_code=400,
                            detail="Total allocations would exceed the PO total value")

    alloc = db.execute(
        select(POProjectAllocation).where(
            POProjectAllocation.po_id == po.id,
            POProjectAllocation.project_id == body.project_id,
        )
    ).scalar_one_or_none()
    if alloc is None:
        alloc = POProjectAllocation(po_id=po.id, project_id=body.project_id,
                                    allocated_amount=body.allocated_amount,
                                    consumed_amount=Decimal("0"),
                                    hsn_sac=body.hsn_sac,
                                    contact_person_id=body.contact_person_id)
        db.add(alloc)
    else:
        alloc.allocated_amount = Decimal(str(alloc.allocated_amount)) + body.allocated_amount
        if body.hsn_sac is not None:
            alloc.hsn_sac = body.hsn_sac
        if body.contact_person_id is not None:
            alloc.contact_person_id = body.contact_person_id
    db.flush()
    log_po_activity(db, po.id, user.id, "PROJECT_ALLOCATED",
                    comment=f"Project #{body.project_id} allocated "
                            f"{float(body.allocated_amount):.2f} on PO {po.po_number}",
                    section="allocations", record_id=alloc.id)
    db.commit()
    db.refresh(alloc)
    return envelope(serialize_allocation(alloc), "Project allocation saved")


@router.put("/purchase-orders/{po_id}/allocations/{allocation_id}")
def update_allocation(po_id: int, allocation_id: int, body: AllocationHsnUpdate,
                      db: Session = Depends(get_crm_db),
                      user: CurrentUser = Depends(PO_WRITE)):
    """Update an allocation's HSN/SAC code."""
    po = get_po_or_404(db, po_id)
    alloc = db.get(POProjectAllocation, allocation_id)
    if alloc is None or alloc.po_id != po.id:
        raise HTTPException(status_code=404, detail="Allocation not found on this purchase order")
    alloc.hsn_sac = body.hsn_sac
    log_po_activity(db, po.id, user.id, "ALLOCATION_UPDATED",
                    comment=f"HSN/SAC set to '{body.hsn_sac or ''}' on allocation "
                            f"#{alloc.id} (project #{alloc.project_id})",
                    section="allocations", record_id=alloc.id)
    db.commit()
    db.refresh(alloc)
    return envelope(serialize_allocation(alloc), "Allocation updated")


@router.post("/purchase-orders/{po_id}/cancel")
def cancel_purchase_order(po_id: int, db: Session = Depends(get_crm_db),
                          user: CurrentUser = Depends(PO_WRITE)):
    po = get_po_or_404(db, po_id)
    if po.invoices:
        raise HTTPException(status_code=400,
                            detail="Cannot cancel a PO with invoices raised against it")
    po.status = POStatus.CANCELLED
    log_po_activity(db, po.id, user.id, "PO_CANCELLED",
                    comment=f"Purchase order {po.po_number} cancelled")
    db.commit()
    return envelope(serialize_po(po), "Purchase order cancelled")


@router.post("/purchase-orders/{po_id}/renew")
def renew_purchase_order(po_id: int, body: PurchaseOrderRenewIn,
                         db: Session = Depends(get_crm_db),
                         user: CurrentUser = Depends(PO_WRITE)):
    """Raise the next PO in a series, carrying the old one's terms forward.

    The expiry notices told Finance a PO was running out but left them to
    re-key customer, branches, contact, tax and payment terms into a fresh
    form — the same fields, from the same customer, every time. This copies
    them and records the link.

    What deliberately does NOT happen:

    * **The old PO is not touched.** No status change, no cancel, no closing
      date moved. Invoices may still be in flight against it, and its consumed
      and balance figures have to stay reconcilable.
    * **No money carries over.** An unspent balance belongs to the order it was
      raised under; carrying it forward would silently inflate the new PO and
      double-count the customer's commitment.
    * **No allocations carry over.** Which projects the new order funds is a
      decision, not a copy — the previous split is usually the starting point,
      not the answer.
    """
    old = get_po_or_404(db, po_id)
    if old.status == POStatus.CANCELLED:
        raise HTTPException(
            status_code=400,
            detail="This purchase order was cancelled. Raise a new PO instead of renewing it.",
        )

    po_number = (body.po_number or "").strip()
    if not po_number:
        raise HTTPException(status_code=400, detail="Enter the new PO number from the customer")
    ensure_unique_po_number(db, po_number)

    def pick(field: str):
        """Body value when supplied, otherwise the old PO's."""
        value = getattr(body, field, None)
        return getattr(old, field) if value is None else value

    start_date = body.start_date
    if start_date is None and old.end_date is not None:
        # Default the renewal to start the day the old one ends, so the two do
        # not overlap and there is no uncovered day between them.
        start_date = old.end_date + timedelta(days=1)

    inter_state = body.inter_state
    if inter_state is None:
        inter_state = bool(old.igst and Decimal(str(old.igst)) > 0)

    new = PurchaseOrder(
        po_number=po_number,
        customer_id=old.customer_id,
        billing_branch_id=pick("billing_branch_id"),
        delivery_branch_id=pick("delivery_branch_id"),
        received_date=body.received_date or date.today(),
        start_date=start_date,
        end_date=body.end_date,
        contact_person_id=pick("contact_person_id"),
        po_type=pick("po_type"),
        payment_terms=pick("payment_terms"),
        terms_conditions=pick("terms_conditions"),
        tax_slab=pick("tax_slab"),
        total_value=body.total_value,
        consumed_value=Decimal("0"),
        balance_value=body.total_value,
        status=POStatus.ACTIVE,
        billing_address_snapshot=old.billing_address_snapshot,
        delivery_address_snapshot=old.delivery_address_snapshot,
        renewed_from_po_id=old.id,
        currency=getattr(old, "currency", None) or "INR",
    )
    apply_gst_split(new, bool(inter_state))
    db.add(new)
    db.flush()

    log_po_activity(db, new.id, user.id, "PO_CREATED",
                    comment=f"Purchase order {new.po_number} created as a renewal of "
                            f"{old.po_number}")
    # Also on the old PO, so its own history explains where the work went.
    log_po_activity(db, old.id, user.id, "PO_RENEWED",
                    comment=f"Renewed by {new.po_number}")
    db.commit()
    db.refresh(new)
    return envelope(serialize_po(new, detail=True, db=db),
                    f"Purchase order {new.po_number} created as a renewal of {old.po_number}")


@router.get("/purchase-orders/{po_id}/invoices")
def list_po_invoices(po_id: int, db: Session = Depends(get_crm_db),
                     user: CurrentUser = Depends(PO_READ)):
    """Tab 10 'Invoices' grid: every invoice raised against this PO."""
    po = get_po_or_404(db, po_id)
    return envelope(po_invoice_rows(db, po))


@router.post("/purchase-orders/{po_id}/attachments")
def add_po_attachment(po_id: int, file: UploadFile = File(...),
                      db: Session = Depends(get_crm_db),
                      user: CurrentUser = Depends(PO_WRITE)):
    """Upload a PO attachment; kind is inferred from the content type."""
    po = get_po_or_404(db, po_id)
    kind = "image" if (file.content_type or "").lower().startswith("image/") else "file"
    url = save_upload(file, "po_attachments")
    entry = {"name": file.filename or "attachment", "url": url, "kind": kind}
    po.attachments = list(po.attachments or []) + [entry]  # reassign: JSONB change tracking
    log_po_activity(db, po.id, user.id, "ATTACHMENT_ADDED",
                    comment=f"Attachment '{entry['name']}' ({kind}) added",
                    section="attachments", record_id=len(po.attachments) - 1)
    db.commit()
    return envelope({"attachment": entry, "attachments": po.attachments},
                    "Attachment uploaded")


@router.delete("/purchase-orders/{po_id}/attachments/{index}")
def delete_po_attachment(po_id: int, index: int, db: Session = Depends(get_crm_db),
                         user: CurrentUser = Depends(PO_WRITE)):
    po = get_po_or_404(db, po_id)
    attachments = list(po.attachments or [])
    if index < 0 or index >= len(attachments):
        raise HTTPException(status_code=404, detail="Attachment not found")
    removed = attachments.pop(index)
    po.attachments = attachments  # reassign: JSONB change tracking
    log_po_activity(db, po.id, user.id, "ATTACHMENT_REMOVED",
                    comment=f"Attachment '{(removed or {}).get('name')}' removed",
                    section="attachments", record_id=index)
    db.commit()
    return envelope({"attachments": po.attachments}, "Attachment removed")


@router.get("/purchase-orders/{po_id}/activity-log")
def get_po_activity_log(po_id: int, db: Session = Depends(get_crm_db),
                        user: CurrentUser = Depends(PO_READ)):
    get_po_or_404(db, po_id)
    return envelope(fetch_po_activity_log(db, po_id))


@router.post("/projects/{project_id}/create-po")
def create_po_from_project(project_id: int, body: ProjectCreatePOIn,
                           db: Session = Depends(get_crm_db),
                           user: CurrentUser = Depends(PO_WRITE)):
    """One-click PO: customer/branch/contact derived from the project; full allocation."""
    project = get_project_or_404(db, project_id)
    branch = primary_branch(db, project.customer_id)
    contact = primary_contact(db, project.customer_id, branch.id if branch else None)
    _zero_rated.check_zero_rated_po(db, customer_id=project.customer_id,
                                    billing_branch_id=branch.id if branch else None,
                                    currency=getattr(project, "currency", None) or "INR",
                                    tax_slab=body.tax_slab, sez_supply=body.sez_supply)

    po = PurchaseOrder(
        po_number=next_sequence_number(db, PurchaseOrder, PurchaseOrder.po_number, "PO"),
        customer_id=project.customer_id,
        billing_branch_id=branch.id if branch else None,
        delivery_branch_id=branch.id if branch else None,
        received_date=body.received_date,
        start_date=body.start_date,
        end_date=body.end_date,
        contact_person_id=contact.id if contact else None,
        po_type=body.po_type,
        payment_terms=body.payment_terms,
        tax_slab=body.tax_slab,
        total_value=body.total_value,
        consumed_value=Decimal("0"),
        balance_value=body.total_value,
        status=POStatus.ACTIVE,
    )
    apply_gst_split(po, body.inter_state)
    db.add(po)
    db.flush()
    alloc = POProjectAllocation(po_id=po.id, project_id=project.id,
                                allocated_amount=body.total_value,
                                consumed_amount=Decimal("0"))
    db.add(alloc)
    db.flush()
    log_po_activity(db, po.id, user.id, "PO_CREATED",
                    comment=f"Purchase order {po.po_number} created from project "
                            f"'{project.name}' (full allocation)")
    log_po_activity(db, po.id, user.id, "PROJECT_ALLOCATED",
                    comment=f"Project #{project.id} allocated "
                            f"{float(body.total_value):.2f} on PO {po.po_number}",
                    section="allocations", record_id=alloc.id)
    db.commit()
    db.refresh(po)
    return envelope(serialize_po(po, detail=True, db=db), "Purchase order created from project")


# ===========================================================================
# Invoices
# ===========================================================================

@router.post("/invoices")
def create_invoice(body: InvoiceCreate, db: Session = Depends(get_crm_db),
                   user: CurrentUser = Depends(INV_WRITE)):
    """A tax invoice raised by hand — no timesheet (30 Nov 2026: one module,
    `services/manual_invoice`, shared with the PO billing plan). The number is
    the one Finance types (blank = the next INV-YYYY-NNN, for older clients);
    the lines say what the money is for — when lines are sent they decide the
    sub-total; a bare `sub_total` becomes one line."""
    from services.manual_invoice import clean_lines, create_manual_invoice

    po = get_po_or_404(db, body.po_id) if body.po_id is not None else None
    lines = clean_lines([ln.model_dump() for ln in (body.lines or [])])
    invoice = create_manual_invoice(
        db, project_id=body.project_id, po=po, invoice_number=body.invoice_number,
        invoice_date=body.invoice_date, due_date=body.due_date, lines=lines,
        sub_total=body.sub_total, user_id=user.id, round_off=bool(body.round_off),
        require_number=False, exchange_rate=body.exchange_rate,
    )
    db.commit()
    db.refresh(invoice)
    return envelope(serialize_invoice(invoice, detail=True, db=db),
                    f"Invoice {invoice.invoice_number} created")


@router.get("/invoices")
def list_invoices(payment_status: str | None = None, project_id: int | None = None,
                  po_id: int | None = None, customer_id: int | None = None,
                  kind: str | None = None,
                  customer_approved: bool | None = None,
                  branch_id: int | None = None, employee_id: int | None = None,
                  month: str | None = None,
                  einvoice: bool | None = None,
                  irn_from: date | None = None, irn_to: date | None = None,
                  all_history: bool = False,
                  stage: str | None = None,
                  with_stage_counts: bool = False,
                  status: str | None = None,
                  with_status_counts: bool = False,
                  invoice_from: date | None = None, invoice_to: date | None = None,
                  due_from: date | None = None, due_to: date | None = None,
                  amount_min: float | None = None, amount_max: float | None = None,
                  pp: PageParams = Depends(page_params),
                  db: Session = Depends(get_crm_db), user: CurrentUser = Depends(INV_READ)):
    """16 Oct 2026 (user ask): `branch_id` (the project's branch, else the PO's
    billing branch), `employee_id` (the billed timesheet's employee) and
    `month` "YYYY-MM" (the timesheet period, else the invoice date) narrow the
    list; search also matches the employee's name; every row says its branch,
    month and employee (`services/invoice_facets`).

    23 Oct 2026: the list starts at the data start WORK month (Settings ▸
    Billing ▸ Data starts from, `billing_rules`); `all_history=true` lifts it.
    `customer_approved=false` is `billing_rules.awaiting_customer_clause()` —
    the same rule as the Sales Manager's "Confirm with customer" tile."""
    from services import billing_rules
    from services.invoice_facets import invoice_facets

    stmt = select(Invoice)
    # 2 Nov 2026: a SEARCH looks through every invoice ever raised — an invoice
    # number typed in must be found even when its work month is before the
    # data start (Settings ▸ Billing). Browsing a tab keeps the window.
    if pp.search:
        all_history = True
    if not all_history:
        stmt = stmt.where(billing_rules.invoice_window_clause())
    stmt = _invoice_common_filters(stmt, project_id=project_id, customer_id=customer_id, po_id=po_id,
                                   branch_id=branch_id, employee_id=employee_id, month=month,
                                   search=pp.search, invoice_from=invoice_from, invoice_to=invoice_to,
                                   due_from=due_from, due_to=due_to,
                                   amount_min=amount_min, amount_max=amount_max)
    base = stmt
    # 26 Oct 2026: the Status column's filter (CSV of `billing_rules.INVOICE_STATUS_KEYS`).
    status_keys = [x.strip() for x in (status or "").split(",") if x.strip()]
    bad = [x for x in status_keys if x not in billing_rules.INVOICE_STATUS_KEYS]
    if bad:
        raise HTTPException(status_code=400,
                            detail=f"status must be one of: {', '.join(billing_rules.INVOICE_STATUS_KEYS)}")
    # 24 Oct 2026: the Invoices tabs — ONE stage per invoice
    # (`billing_rules.invoice_stage_case`). 20 Nov 2026: a CSV of stages — the
    # All tab's Stage filter picks several ("everything still open").
    stage_keys = [x.strip() for x in (stage or "").split(",") if x.strip()]
    bad_stages = [x for x in stage_keys if x not in billing_rules.INVOICE_STAGE_KEYS]
    if bad_stages:
        raise HTTPException(status_code=400,
                            detail=f"stage must be one of: {', '.join(billing_rules.INVOICE_STAGE_KEYS)}")
    if stage_keys:
        stmt = stmt.where(billing_rules.invoice_stage_case().in_(stage_keys))
    tab_stmt = stmt                      # the tab before the Status filter — its status counts
    if status_keys:
        stmt = stmt.where(billing_rules.invoice_status_case().in_(status_keys))
    if kind:
        # "Proforma" = Finance's review queue; "Tax" = issued invoices. Blank = both.
        stmt = stmt.where(Invoice.kind == _enum_or_400(InvoiceKind, kind, "kind").value)
    if customer_approved is not None:
        # 5 Oct 2026: Finance's "Customer approved" list (true) / the invoices
        # still waiting for the Sales Manager's confirmation (false). Tax only.
        stmt = stmt.where(Invoice.kind == InvoiceKind.TAX.value,
                          Invoice.customer_approved_at.isnot(None) if customer_approved
                          else Invoice.customer_approved_at.is_(None))
    if einvoice is not None:
        # 21 Oct 2026: the Invoices ▸ E-invoice tab (true) = every tax invoice
        # with its IRN in; false = approved by the customer, IRN still to add.
        if einvoice and not invoice_approval.may_view_einvoice(user, db):
            raise HTTPException(status_code=403, detail="Only Finance and Sales open the e-invoices.")
        stmt = stmt.where(Invoice.kind == InvoiceKind.TAX.value,
                          Invoice.irn_number.isnot(None) if einvoice
                          else sa.and_(Invoice.irn_number.is_(None), Invoice.customer_approved_at.isnot(None)))
    if irn_from is not None:
        stmt = stmt.where(sa.func.coalesce(Invoice.ack_date, sa.cast(Invoice.irn_recorded_at, sa.Date)) >= irn_from)
    if irn_to is not None:
        stmt = stmt.where(sa.func.coalesce(Invoice.ack_date, sa.cast(Invoice.irn_recorded_at, sa.Date)) <= irn_to)
    if payment_status:
        stmt = stmt.where(
            Invoice.payment_status == _enum_or_400(PaymentStatus, payment_status, "payment_status"))
    if einvoice:
        stmt = stmt.order_by(Invoice.irn_recorded_at.desc().nullslast(), Invoice.id.desc())
    elif customer_approved:
        stmt = stmt.order_by(Invoice.customer_approved_at.desc().nullslast(), Invoice.id.desc())
    else:
        stmt = stmt.order_by(Invoice.id.desc())
    items, meta = paginate(db, stmt, pp.page, pp.limit)
    rows = [serialize_invoice(inv) for inv in items]
    see_irn = invoice_approval.may_view_einvoice(user, db)
    # Customer on every LIST row (14 Sep 2026): the Projects hub groups the
    # tab by customer. One batched query for the page — via the PO when the
    # invoice has one (the billed party), else the project's customer.
    proj_ids = {inv.project_id for inv in items if inv.project_id}
    proj_cust = dict(db.execute(select(Project.id, Project.customer_id)
                                .where(Project.id.in_(proj_ids))).all()) if proj_ids else {}
    cust_ids = {inv.po.customer_id for inv in items if inv.po is not None and inv.po.customer_id} | set(proj_cust.values())
    cust_names = dict(db.execute(select(Customer.id, sa.func.coalesce(Customer.legal_entity_name, Customer.name))
                                 .where(Customer.id.in_(cust_ids))).all()) if cust_ids else {}
    facets = invoice_facets(db, items)
    # Paid · TDS pending: one query for the page, never a lazy load per row.
    from models.finance import TdsRecord, TdsStatus
    page_ids = [inv.id for inv in items]
    tds_open = set(db.execute(select(TdsRecord.invoice_id).where(
        TdsRecord.invoice_id.in_(page_ids), TdsRecord.tds_status != TdsStatus.PAID)).scalars()) if page_ids else set()
    for inv, r in zip(items, rows):
        r.update({k: v for k, v in (facets.get(inv.id) or {}).items()})
        cid = (inv.po.customer_id if inv.po is not None and inv.po.customer_id else proj_cust.get(inv.project_id))
        r["customer_id"] = cid
        r["customer_name"] = cust_names.get(cid)
        r["customer_approved_at"] = inv.customer_approved_at.isoformat() if inv.customer_approved_at else None
        r["stage"] = billing_rules.stage_of_invoice(inv)
        r.update(_status_of(inv, r["stage"], inv.id in tds_open))
        if see_irn:
            # The IRN itself stays on the invoice page; the list says only whether it is in.
            r["irn_recorded"] = bool(inv.irn_number)
            r["ack_number"] = inv.ack_number
            if einvoice:
                # The E-invoice tab prints the IRN, the dates and who recorded it.
                r["irn_number"] = inv.irn_number
                r["ack_date"] = inv.ack_date.isoformat() if inv.ack_date else None
                r["irn_recorded_at"] = inv.irn_recorded_at.isoformat() if inv.irn_recorded_at else None
                r["irn_recorded_by"] = inv.irn_recorded_by
    if einvoice and see_irn:
        from services.revenue_report import _user_names
        rec_ids = {r.get("irn_recorded_by") for r in rows if r.get("irn_recorded_by")}
        rec_names = _user_names(db, rec_ids) if rec_ids else {}
        for r in rows:
            r["irn_recorded_by_name"] = rec_names.get(r.get("irn_recorded_by") or 0)
    if customer_id is not None:
        # The Branch filter's choices for this customer (any role reading invoices).
        meta = {**(meta or {}), "branches": [{"id": b_id, "name": b_name} for b_id, b_name in db.execute(
            select(CustomerBranch.id, CustomerBranch.branch_name)
            .where(CustomerBranch.customer_id == customer_id).order_by(CustomerBranch.branch_name)).all()]}
    meta = {**(meta or {}), "data_start": None if all_history else billing_rules.data_start_meta()}
    if with_stage_counts:
        # One grouped query over the same customer / branch / month / search set —
        # every tab's count, whichever tab is open (24 Oct 2026).
        stage_col = billing_rules.invoice_stage_case().label("stage")
        sub = base.with_only_columns(Invoice.id, stage_col).subquery()
        counts = {k: 0 for k in billing_rules.INVOICE_STAGE_KEYS}
        for st, n in db.execute(select(sub.c.stage, sa.func.count()).group_by(sub.c.stage)).all():
            if st in counts:
                counts[st] = int(n)
        meta["stage_counts"] = counts
    if with_status_counts:
        # The Status filter's choices for the open tab, each with its count, and
        # the employee / PO pickers over the same set (26 Oct 2026).
        status_col = billing_rules.invoice_status_case().label("status_key")
        sub = tab_stmt.with_only_columns(Invoice.id, status_col).subquery()
        found = {st: int(n) for st, n in db.execute(
            select(sub.c.status_key, sa.func.count()).group_by(sub.c.status_key)).all()}
        keys = billing_rules.statuses_for_stages(stage_keys)
        labels = dict(billing_rules.INVOICE_STATUSES)
        meta["status_counts"] = [{"key": k, "label": labels[k], "count": found.get(k, 0)} for k in keys]
        # 27 Oct 2026: the pickers come from the tab WITHOUT the employee / PO
        # filters they control — choosing an employee used to empty both lists.
        opt_stmt = select(Invoice)
        if not all_history:
            opt_stmt = opt_stmt.where(billing_rules.invoice_window_clause())
        opt_stmt = _invoice_common_filters(opt_stmt, project_id=project_id, customer_id=customer_id,
                                           branch_id=branch_id, month=month, search=pp.search,
                                           invoice_from=invoice_from, invoice_to=invoice_to,
                                           due_from=due_from, due_to=due_to,
                                           amount_min=amount_min, amount_max=amount_max)
        if stage_keys:
            opt_stmt = opt_stmt.where(billing_rules.invoice_stage_case().in_(stage_keys))
        meta["filter_options"] = _invoice_filter_options(db, opt_stmt)
    return envelope(data=rows, meta=meta)


def _status_of(inv, stage: str, tds_pending: bool) -> dict:
    """The Status column of one row: key, words, days late (PURE over the row)."""
    from services import billing_rules
    returned = bool(getattr(inv, "returned_at", None))
    key = billing_rules.invoice_status(stage=stage, returned=returned, tds_pending=tds_pending,
                                       due=inv.due_date, invoice_date=inv.invoice_date)
    days_late = None
    if key == "overdue":
        due = inv.due_date or (inv.invoice_date + timedelta(days=billing_rules.DEFAULT_TERMS_DAYS)
                               if inv.invoice_date else None)
        days_late = (date.today() - due).days if due else None
    return {"status_key": key, "status_label": dict(billing_rules.INVOICE_STATUSES)[key],
            "days_late": days_late}


def _invoice_filter_options(db: Session, stmt) -> dict:
    """Employees and POs that appear in the open tab — the More filters pickers."""
    ids = stmt.with_only_columns(Invoice.id).subquery()
    emps = db.execute(
        select(Employee.id, Employee.first_name, Employee.last_name)
        .join(Timesheet, Timesheet.employee_id == Employee.id)
        .join(Invoice, Invoice.timesheet_id == Timesheet.id)
        .where(Invoice.id.in_(select(ids.c.id))).distinct()).all()
    pos = db.execute(
        select(PurchaseOrder.id, PurchaseOrder.po_number)
        .join(Invoice, Invoice.po_id == PurchaseOrder.id)
        .where(Invoice.id.in_(select(ids.c.id))).distinct()).all()
    return {
        "employees": sorted(({"id": i, "name": " ".join(x for x in (f, l) if x) or f"#{i}"}
                             for i, f, l in emps), key=lambda e: e["name"].lower()),
        "pos": sorted(({"id": i, "name": n or f"#{i}"} for i, n in pos), key=lambda p: str(p["name"])),
    }


def _invoice_common_filters(stmt, *, project_id=None, customer_id=None, po_id=None, branch_id=None,
                            employee_id=None, month=None, search=None, invoice_from=None, invoice_to=None,
                            due_from=None, due_to=None, amount_min=None, amount_max=None):
    """The list filters every Invoices tab shares (project · customer · PO ·
    branch · employee · work month · search). The tab itself (stage, kind,
    payment status…) is applied on top, so the tab counts use exactly these."""
    if project_id is not None:
        stmt = stmt.where(Invoice.project_id == project_id)
    if customer_id is not None:
        # The row prints the PO's customer, else the project's (20 Oct 2026 the
        # filter learnt the PO). 27 Oct 2026: the SAME one rule as the row and the
        # Billing Tracker (`billing_rules.invoice_customer_clause`), so an invoice
        # whose project and PO name different customers lists under ONE of them.
        from services.billing_rules import invoice_customer_clause
        stmt = stmt.where(invoice_customer_clause(customer_id))
    if po_id is not None:
        stmt = stmt.where(Invoice.po_id == po_id)
    if branch_id is not None:
        stmt = stmt.where(sa.or_(
            Invoice.project_id.in_(select(Project.id).where(Project.branch_id == branch_id)),
            sa.and_(Invoice.project_id.in_(select(Project.id).where(Project.branch_id.is_(None))),
                    Invoice.po_id.in_(select(PurchaseOrder.id).where(PurchaseOrder.billing_branch_id == branch_id)))))
    if employee_id is not None:
        stmt = stmt.where(Invoice.timesheet_id.in_(
            select(Timesheet.id).where(Timesheet.employee_id == employee_id)))
    if month:
        try:
            y, m = int(month[:4]), int(month[5:7])
            first = date(y, m, 1)
        except (ValueError, IndexError):
            raise HTTPException(status_code=400, detail="month must be YYYY-MM")
        nxt = date(y + (m == 12), 1 if m == 12 else m + 1, 1)
        stmt = stmt.where(sa.or_(
            Invoice.timesheet_id.in_(select(Timesheet.id).where(Timesheet.year == y, Timesheet.month == m)),
            sa.and_(Invoice.timesheet_id.is_(None), Invoice.invoice_date >= first, Invoice.invoice_date < nxt)))
    if invoice_from is not None:
        stmt = stmt.where(Invoice.invoice_date >= invoice_from)
    if invoice_to is not None:
        stmt = stmt.where(Invoice.invoice_date <= invoice_to)
    if due_from is not None or due_to is not None:
        # 27 Oct 2026: the EFFECTIVE due date (own, else invoice date + 30) —
        # the rule the Overdue status uses; an invoice with no stored due date
        # used to drop out of every due-date range.
        from services.billing_rules import due_range_clause
        stmt = stmt.where(due_range_clause(due_from, due_to))
    if amount_min is not None:
        stmt = stmt.where(Invoice.grand_total >= amount_min)
    if amount_max is not None:
        stmt = stmt.where(Invoice.grand_total <= amount_max)
    if search:
        like = f"%{search}%"
        # 2 Nov 2026: also the PO number, the project and the customer (project's
        # or PO's) — what Finance has in hand when a payment advice arrives.
        cust_ids = select(Customer.id).where(sa.or_(Customer.name.ilike(like),
                                                     Customer.legal_entity_name.ilike(like)))
        stmt = stmt.where(sa.or_(
            Invoice.invoice_number.ilike(like), Invoice.proforma_number.ilike(like),
            Invoice.po_id.in_(select(PurchaseOrder.id).where(sa.or_(
                PurchaseOrder.po_number.ilike(like), PurchaseOrder.customer_id.in_(cust_ids)))),
            Invoice.project_id.in_(select(Project.id).where(sa.or_(
                Project.name.ilike(like), Project.customer_id.in_(cust_ids)))),
            Invoice.timesheet_id.in_(select(Timesheet.id).join(Employee, Employee.id == Timesheet.employee_id)
                                     .where(sa.or_(Employee.first_name.ilike(like), Employee.last_name.ilike(like),
                                                   Employee.employee_code.ilike(like))))))
    return stmt


#: The approvals that make someone part of the timesheet → tax invoice chain.
PENDING_ACTIONS = ("timesheet.approve", "timesheet.generate_invoice", "invoice.convert_proforma")


def PENDING_READ(user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_crm_db)) -> CurrentUser:
    """Invoices ▸ Pending (26 Nov 2026): whoever reads the Invoices list, plus
    whoever acts on the chain — the GM approves sheets / raises Proformas, and
    may hold no Invoices grant — or reads Timesheets by page grant."""
    try:
        return INV_READ(user, db)
    except HTTPException as exc:
        if exc.status_code != 403:
            raise
        from crm_deps import page_granted
        from services.action_permissions import user_may
        from services.employee_scope import refuse_employee_only
        refuse_employee_only(user)
        if any(user_may(db, user, a) for a in PENDING_ACTIONS) or page_granted(db, user, ("timesheets",)):
            return user
        raise


def _pending_filters(stage, customer_id, branch_id, project_id, employee_id, owner_id, month, search,
                     waiting_min, sort, page, limit):
    from services import pending_billing as pb
    from services.search_terms import clean_search
    try:
        stages = pb.parse_stages(stage)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return pb.PendingFilters(stage=stages, customer_id=customer_id, branch_id=branch_id, project_id=project_id,
                             employee_id=employee_id, owner_id=owner_id, month=month or None,
                             search=clean_search(search) or None, waiting_min=waiting_min,
                             sort=sort or "waiting", page=page, limit=limit)


# Literal BEFORE the parametric sibling — otherwise 'pending-work' binds as invoice_id.
@router.get("/invoices/pending-work")
def invoices_pending_work(
    stage: str | None = None, customer_id: int | None = None, branch_id: int | None = None,
    project_id: int | None = None, employee_id: int | None = None, owner_id: int | None = None,
    month: str | None = None, search: str | None = None, waiting_min: int | None = None,
    sort: str = "waiting", page: int = 1, limit: int = 25, format: str | None = None,
    db: Session = Depends(get_crm_db), user: CurrentUser = Depends(PENDING_READ),
):
    """Every timesheet / Proforma that has not yet become a tax invoice, at the
    step it is stuck on (services/pending_billing.py). `format=csv` = every
    filtered row."""
    from fastapi.responses import Response

    from services import pending_billing as pb
    from services.action_permissions import user_may
    from services.billing_rules import data_start_meta

    f = _pending_filters(stage, customer_id, branch_id, project_id, employee_id, owner_id, month, search,
                         waiting_min, sort, page, limit)
    try:
        out = pb.pending_billing(db, f, export=(format == "csv"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if format == "csv":
        return Response(pb.to_csv(out["rows"]), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="pending-billing.csv"'})
    meta = out["meta"]
    meta["data_start"] = data_start_meta()
    meta["can"] = {
        "approve": bool(user.is_admin or user_may(db, user, "timesheet.approve")),
        "raise": bool(user.is_admin or user_may(db, user, "timesheet.generate_invoice")),
        "convert": bool(user.is_admin or user_may(db, user, "invoice.convert_proforma")),
    }
    return envelope(out["rows"], meta=meta)


@router.get("/invoices/next-number")
def next_invoice_number(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(INV_READ)):
    """The number the next generated invoice would get (INV-YYYY-NNN) — shown
    prefilled in the Generate dialog so the reviewer can keep or change it."""
    return envelope({"invoice_number": next_sequence_number(db, Invoice, Invoice.invoice_number, "INV")})


@router.get("/invoices/number-check")
def invoice_number_check(number: str = "", exclude_id: int | None = None,
                         db: Session = Depends(get_crm_db), user: CurrentUser = Depends(INV_READ)):
    """Is this invoice number free? (26 Nov 2026) — the Generate / change
    dialogs ask while the number is typed, so a taken number is caught before
    Generate is pressed. The same rule (`ensure_unique_invoice_number`) still
    decides on save. Declared before `/invoices/{invoice_id}`."""
    from services.finance import invoice_number_owner, find_invoice_number

    normalized = normalize_invoice_number(number)
    holder = find_invoice_number(db, normalized, exclude_id=exclude_id) if normalized else None
    return envelope({
        "number": normalized,
        "available": bool(normalized) and holder is None,
        "taken_by": None if holder is None else {
            "id": holder.id, "invoice_number": holder.invoice_number,
            "kind": "Proforma" if holder.is_proforma else "Tax",
            "words": invoice_number_owner(db, holder),
        },
    })


@router.get("/invoices/{invoice_id}")
def get_invoice(invoice_id: int, request: Request, db: Session = Depends(get_crm_db),
                user: CurrentUser = Depends(INV_READ)):
    invoice = get_invoice_or_404(db, invoice_id)
    # The QR's public link needs an absolute origin: Settings → public base URL
    # wins; the caller's origin is the fallback so a LAN deployment still works.
    origin = str(request.base_url).rstrip("/") if request else ""
    return envelope(_with_approval(db, invoice, user,
                                   serialize_invoice(invoice, detail=True, db=db, share_base_url=origin)))


def _with_approval(db: Session, invoice: Invoice, user, data: dict) -> dict:
    """Customer approval for everyone who reads the invoice; the e-invoice IRN
    block only for Finance / Admin / CEO (`invoice_approval.payload`)."""
    from services.revenue_report import _user_names

    from services.invoice_facets import invoice_facets

    # Who did each Finance step (21 Oct 2026, user ask: "show the name of who
    # took the Finance action, like Customer approved"): the tax invoice issuer
    # (0144), every payment's recorder (0144) and whoever booked the TDS.
    payments = list(getattr(invoice, "payments", None) or [])
    tds = getattr(invoice, "tds_record", None)
    ids = set(invoice_approval.user_ids(invoice))
    ids |= {i for i in [getattr(invoice, "issued_by", None),
                        getattr(tds, "created_by", None) if tds is not None else None,
                        getattr(invoice, "settled_by", None),
                        getattr(invoice, "closure_approved_by", None),
                        *[getattr(p, "created_by", None) for p in payments]] if i}
    names = _user_names(db, ids) if ids else {}
    data.update(invoice_approval.payload(invoice, user, names))
    issued_at = getattr(invoice, "issued_at", None)
    data["issued"] = {
        "by": getattr(invoice, "issued_by", None),
        "by_name": names.get(getattr(invoice, "issued_by", None) or 0),
        "at": issued_at.isoformat() if issued_at is not None else None,
    }
    # Settled in full (0154) — who closed the small balance, why, and whether
    # this login may do it now (Finance / Admin / CEO by role).
    from services import invoice_settlement
    data["settlement"] = invoice_settlement.payload(invoice, names)
    may_settle = bool(user is not None and (getattr(user, "is_admin", False) or "Finance" in (user.roles or set())))
    data["can_settle"] = may_settle and invoice_settlement.settle_block(invoice) is None
    data["can_undo_settlement"] = may_settle and data["settlement"] is not None
    # Amounts typed by Admin / CEO (0159) — shown to everyone, changed by Admin / CEO.
    from services import invoice_amounts
    data["amount_correction"] = invoice_amounts.payload(invoice)
    data["can_correct_amounts"] = bool(user is not None and getattr(user, "is_admin", False))
    # Step 4 (20 Nov 2026): Admin / CEO final approval once everything is done.
    from services import invoice_closure
    if (getattr(invoice, "kind", None) or "Tax") != "Proforma":
        data["closure"] = invoice_closure.payload(invoice, user, names)
    if isinstance(data.get("payments"), list):
        for row in data["payments"]:
            row["recorded_by_name"] = names.get(row.get("created_by") or 0)
    if isinstance(data.get("tds_record"), dict) and tds is not None:
        data["tds_record"]["created_by_name"] = names.get(getattr(tds, "created_by", None) or 0)
    # Value before GST vs GST — received and still due (0168, 30 Nov 2026).
    if (getattr(invoice, "kind", None) or "Tax") != "Proforma":
        from services import payment_split
        pays = [(p.amount, getattr(p, "gst_part", None)) for p in payments]
        common = dict(sub_total=invoice.sub_total, grand_total=invoice.grand_total, gst=invoice.tax_amount,
                      payments=pays, tds=getattr(invoice, "tds_deducted", 0),
                      adjusted=getattr(invoice, "settled_adjustment", 0))
        data["money_parts"] = {
            **payment_split.invoice_parts(**common, paid_in_full=str(invoice.payment_status) in ("Paid", "PaymentStatus.PAID")
                                          or getattr(invoice.payment_status, "value", None) == "Paid"),
            "expected_next": payment_split.expected_next(**common),
        }
    # What the invoice is FOR — the work month, a cross-month period, the
    # employee, the branch (20 Oct 2026, user ask: "show which month this
    # invoice is" on the invoice page header).
    data.update({k: v for k, v in (invoice_facets(db, [invoice]).get(invoice.id) or {}).items()
                 if k not in data or data.get(k) is None})
    data.update(download_names(invoice, data.get("employee")))
    return data


def download_names(invoice, facet_employee: str | None = None) -> dict:
    """The file names every download of this invoice uses (24 Nov 2026, user
    ask: the on-screen "Tax Invoice (PDF)" read `TaxInvoice_<no>` while Word
    read `<Employee>_<no>`). Same rule as the server PDF / Word: the employee
    on the first line, else the timesheet's employee."""
    from services import tax_invoice as ti

    lines = sorted(list(getattr(invoice, "lines", None) or []),
                   key=lambda ln: (getattr(ln, "s_no", None) or 0, getattr(ln, "id", None) or 0))
    emp = ti.employee_from_line_description(getattr(lines[0], "description", None)) if lines else ""
    emp = emp or (facet_employee or "")
    no = (getattr(invoice, "invoice_number", None) or "").strip()
    proforma = (getattr(invoice, "kind", None) or "Tax") == "Proforma"
    return {
        "file_stem": ti.file_stem(emp, no, proforma=proforma),
        "einvoice_file_stem": ti.file_stem(emp, no, einvoice=True),
    }


class CustomerApprovalIn(BaseModel):
    note: str | None = Field(default=None, max_length=1000)


class EInvoiceIn(BaseModel):
    irn: str = Field(min_length=1, max_length=80)
    ack_number: str = Field(min_length=1, max_length=40)
    ack_date: date | None = None


class BulkCustomerApprovalIn(BaseModel):
    invoice_ids: list[int] = Field(min_length=1, max_length=invoice_approval.MAX_BULK)
    note: str | None = Field(default=None, max_length=500)


# Literal path (three segments, literal second) — never shadowed by /{invoice_id}/….
@router.post("/invoices/customer-approval/bulk")
def confirm_customer_approval_bulk(body: BulkCustomerApprovalIn, db: Session = Depends(get_crm_db),
                                   user: CurrentUser = Depends(INV_READ)):
    """Sales Manager / Sales Head confirm the customer's approval of many tax
    invoices at once from My Tasks (16 Oct 2026). Each refused one says why;
    Finance gets ONE notice for the batch."""
    invoices = db.execute(select(Invoice).where(Invoice.id.in_(set(body.invoice_ids)))
                          .order_by(Invoice.invoice_date, Invoice.id)).scalars().all()
    done, skipped = invoice_approval.confirm_many(db, invoices, user, body.note)
    db.commit()
    missing = set(body.invoice_ids) - {i.id for i in invoices}
    skipped += [{"invoice_id": i, "invoice_number": None, "reason": "Invoice not found"} for i in sorted(missing)]
    return envelope({"confirmed": [i.id for i in done], "skipped": skipped},
                    f"{len(done)} invoice(s) confirmed as approved by the customer — Finance notified"
                    + (f", {len(skipped)} skipped" if skipped else ""))


@router.post("/invoices/{invoice_id}/customer-approval")
def confirm_customer_approval(invoice_id: int, body: CustomerApprovalIn | None = None,
                              db: Session = Depends(get_crm_db), user: CurrentUser = Depends(INV_READ)):
    """Sales Manager / Sales Head: the customer accepted the original invoice
    unchanged — Finance is told to record the IRN (5 Oct 2026)."""
    invoice = get_invoice_or_404(db, invoice_id)
    invoice_approval.confirm_customer_approval(db, invoice, user, body.note if body else None)
    db.commit()
    db.refresh(invoice)
    return envelope(_with_approval(db, invoice, user, serialize_invoice(invoice, detail=True, db=db)),
                    f"Customer approval of {invoice.invoice_number} confirmed — Finance notified")


@router.delete("/invoices/{invoice_id}/customer-approval")
def withdraw_customer_approval(invoice_id: int, db: Session = Depends(get_crm_db),
                               user: CurrentUser = Depends(INV_READ)):
    """Undo a confirmation made by mistake (only before Finance records the IRN)."""
    invoice = get_invoice_or_404(db, invoice_id)
    invoice_approval.withdraw_customer_approval(db, invoice, user)
    db.commit()
    db.refresh(invoice)
    return envelope(_with_approval(db, invoice, user, serialize_invoice(invoice, detail=True, db=db)),
                    f"Customer approval of {invoice.invoice_number} withdrawn")


@router.put("/invoices/{invoice_id}/einvoice")
def record_einvoice(invoice_id: int, body: EInvoiceIn, db: Session = Depends(get_crm_db),
                    user: CurrentUser = Depends(INV_READ)):
    """Finance records the e-invoice IRN + Acknowledgement No. on a
    customer-approved tax invoice (Finance / Admin / CEO only)."""
    invoice = get_invoice_or_404(db, invoice_id)
    invoice_approval.record_irn(db, invoice, user, irn=body.irn, ack_number=body.ack_number,
                                ack_date=body.ack_date)
    db.commit()
    db.refresh(invoice)
    return envelope(_with_approval(db, invoice, user, serialize_invoice(invoice, detail=True, db=db)),
                    f"IRN saved on {invoice.invoice_number}")


# ---------------------------------------------------------------------------
# The address printed on an invoice (0143, 21 Oct 2026)
# ---------------------------------------------------------------------------

_PBase, _PField = BaseModel, Field
PARTY_FIX = role_required("Finance")      # Finance + Admin / CEO


class _PartyIn(_PBase):
    name: str | None = _PField(default=None, max_length=255)
    line1: str | None = _PField(default=None, max_length=1000)
    line2: str | None = _PField(default=None, max_length=255)
    city: str | None = _PField(default=None, max_length=120)
    state: str | None = _PField(default=None, max_length=120)
    pincode: str | None = _PField(default=None, max_length=16)
    country: str | None = _PField(default=None, max_length=120)
    gstin: str | None = _PField(default=None, max_length=15)
    pan: str | None = _PField(default=None, max_length=10)
    #: 26 Oct 2026 — pick one of the customer's branches (its id + label move
    #: onto the invoice) and / or type the branch label printed under the name
    #: ("Visteon - Bangalore"). None = keep what the invoice prints today.
    branch_id: int | None = None
    branch_name: str | None = _PField(default=None, max_length=255)


class InvoicePartiesIn(_PBase):
    buyer: _PartyIn
    shipping: _PartyIn | None = None
    reason: str = _PField(min_length=1, max_length=1000)
    #: Also put this address on these other invoices (ids from GET …/parties
    #: `same_address`) — the earlier invoices of the customer that print the
    #: same address as this one.
    apply_to: list[int] = _PField(default_factory=list, max_length=500)
    #: 26 Oct 2026: also point the invoice's PO at the buyer's branch
    #: (`buyer.branch_id`), so NEW invoices on it print the right branch.
    move_po_to_branch: bool = False


def _parties_payload(db: Session, invoice) -> dict:
    from services import invoice_parties as ip
    snap = ip.snapshot_of(invoice)
    live_c, live_b, live_d = ip.resolve_live(db, invoice)
    if snap is not None:
        c, b, d = ip.as_namespaces(snap)
        c = c or live_c
    else:
        c, b, d = live_c, live_b, live_d
    frozen_buyer = ip.buyer_form(b, c)
    current_buyer = ip.buyer_form(live_b, live_c)
    po = invoice.po or (db.get(PurchaseOrder, invoice.po_id) if invoice.po_id else None)
    same = ip.same_address_invoices(db, invoice, ip.customer_id_of(db, invoice))
    return {
        "invoice_id": invoice.id, "invoice_number": invoice.invoice_number,
        "invoice_date": invoice.invoice_date.isoformat() if invoice.invoice_date else None,
        "kind": invoice.kind, "irn_recorded": bool(getattr(invoice, "irn_number", None)),
        "frozen": snap is not None,
        "captured_at": (snap or {}).get("captured_at"), "source": (snap or {}).get("source"),
        "corrected": (snap or {}).get("corrected"),
        "printed": {"buyer": frozen_buyer, "shipping": ip.shipping_form(d, frozen_buyer["name"])},
        "current": {"buyer": current_buyer, "shipping": ip.shipping_form(live_d, current_buyer["name"]),
                    "branch_id": live_b.id if live_b is not None else None,
                    "branch_name": live_b.branch_name if live_b is not None else None},
        "customer_address_changed": ip.address_key(snap) != ip.address_key(ip.capture(db, invoice))
        if snap is not None else False,
        "po": ({"po_number": po.po_number, "billing": ip.po_form(po, "billing"),
                "delivery": ip.po_form(po, "delivery")} if po is not None else None),
        # 26 Oct 2026: every branch of the customer, so a PO raised on the wrong
        # branch can be corrected in one click ("Use the Bangalore branch").
        "branches": [{"id": br.id, "branch_name": br.branch_name, "is_primary": bool(br.is_primary),
                      "buyer": ip.buyer_form(br, c), "shipping": ip.shipping_form(br, None)}
                     for br in ip.customer_branches(db, ip.customer_id_of(db, invoice))],
        "po_billing_branch": ({"id": po.billing_branch_id} if po is not None and po.billing_branch_id else None),
        "same_address": [{"id": o.id, "invoice_number": o.invoice_number,
                          "invoice_date": o.invoice_date.isoformat() if o.invoice_date else None,
                          "kind": o.kind} for o in same],
    }


@router.get("/invoices/{invoice_id}/parties")
def get_invoice_parties(invoice_id: int, db: Session = Depends(get_crm_db),
                        user: CurrentUser = Depends(INV_READ)):
    """The buyer / shipping details this invoice prints, the customer's records
    today, the PO's own address, and the earlier invoices printing the same
    address — what the "Address on this invoice" card and its correction dialog
    show (services/invoice_parties.py)."""
    invoice = get_invoice_or_404(db, invoice_id)
    return envelope(_parties_payload(db, invoice), "Invoice address")


@router.put("/invoices/{invoice_id}/parties")
def correct_invoice_parties(invoice_id: int, body: InvoicePartiesIn, db: Session = Depends(get_crm_db),
                            user: CurrentUser = Depends(PARTY_FIX)):
    """Finance corrects the address printed on an issued invoice — typically to
    put back the address it was really sent with before the customer moved —
    and may apply the same address to the earlier invoices listed by GET.
    Logged on the customer's Activity Log with before → after."""
    from services import invoice_parties as ip
    from services.customer_activity import record as record_customer_event
    invoice = get_invoice_or_404(db, invoice_id)
    customer_id = ip.customer_id_of(db, invoice)
    allowed = {o.id for o in ip.same_address_invoices(db, invoice, customer_id)} if body.apply_to else set()
    stray = [i for i in body.apply_to if i not in allowed]
    if stray:
        raise HTTPException(status_code=400, detail=(
            "Only earlier invoices of this customer that print the same address can be corrected "
            f"together — not {', '.join(str(i) for i in stray)}"))
    targets = [invoice] + [get_invoice_or_404(db, i) for i in body.apply_to]
    buyer = body.buyer.model_dump()
    shipping = body.shipping.model_dump() if body.shipping else None
    result = None
    for inv in targets:
        result = ip.correct(db, inv, buyer=buyer, shipping=shipping, reason=body.reason, actor=user)
    po_note = ""
    if body.move_po_to_branch:
        moved = ip.move_po_to_branch(db, invoice, body.buyer.branch_id)
        if moved["changed"]:
            po = moved["po"]
            log_po_activity(db, po.id, user.id, "BILLING_BRANCH_CHANGED",
                            comment=(f"Billing branch {moved['from'] or '—'} → {moved['to']} "
                                     f"(corrected from invoice {invoice.invoice_number}): {body.reason.strip()}"),
                            section="billing")
            if customer_id:
                record_customer_event(
                    db, customer_id, "PO_BRANCH_CHANGED",
                    f"PO {po.po_number} now bills {moved['to']}: {body.reason.strip()}",
                    entity="po", entity_id=po.id, subject=po.po_number, user=user,
                    changes={"Billing branch": [moved["from"], moved["to"]]})
            po_note = f"; PO {po.po_number} now bills {moved['to']}"
    if customer_id and result is not None:
        numbers = ", ".join(i.invoice_number for i in targets)
        before, after = result["before"], result["after"]
        record_customer_event(
            db, customer_id, "INVOICE_ADDRESS_CORRECTED",
            f"Address printed on {numbers} corrected: {body.reason.strip()}",
            entity="invoice", entity_id=invoice.id, subject=invoice.invoice_number, user=user,
            changes={"Buyer": [before[0] if before else None, after[0] if after else None],
                     "Address": [before[1] if before else None, after[1] if after else None],
                     "GSTIN": [before[2] if before else None, after[2] if after else None],
                     "Shipping address": [before[3] if before else None, after[3] if after else None],
                     "Invoices": [None, numbers]})
    db.commit()
    db.refresh(invoice)
    n = len(targets)
    return envelope(_parties_payload(db, invoice),
                    f"Address corrected on {n} invoice{'s' if n > 1 else ''}{po_note}")


@router.api_route("/invoices/{invoice_id}", methods=["PUT", "PATCH"])
def update_invoice(invoice_id: int, body: InvoiceUpdate, db: Session = Depends(get_crm_db),
                   user: CurrentUser = Depends(INV_WRITE)):
    invoice = get_invoice_or_404(db, invoice_id)
    data = body.model_dump(exclude_unset=True)
    # Field-level template enforcement — the API twin of the greyed inputs.
    from services.access_templates import reject_view_only_fields
    reject_view_only_fields(db, user.id, set(user.roles), 'invoices', data, {"invoice_number": "invoice_number", "po_id": "po_id", "project_id": "project_id",
        "invoice_date": "invoice_date", "due_date": "due_date", "sub_total": "sub_total",
        "payment_status": "payment_status"})

    # A PROFORMA is Finance's to correct directly (23 Sep 2026): it is a
    # document under review, not yet issued, so the change-request workflow
    # (which exists to keep an ISSUED invoice's history) does not apply. Its
    # PI number is not editable — the tax number is chosen at conversion.
    if invoice.is_proforma:
        if "invoice_number" in data and (data["invoice_number"] or "").strip() not in ("", invoice.invoice_number):
            raise HTTPException(status_code=400, detail=(
                "A Proforma keeps its PI number — type the invoice number when generating the original invoice"))
        data.pop("invoice_number", None)
        if "invoice_format" in data:
            invoice.invoice_format = normalize_invoice_format(data["invoice_format"])
            log_timesheet_activity(db, invoice, user.id, "PROFORMA_FORMAT_CHANGED",
                                   f"Finance set the invoice format: {format_summary(invoice.invoice_format)}")
        if data.get("round_off") is not None:
            apply_round_off(invoice, bool(data["round_off"]))
    elif "invoice_format" in data:
        raise HTTPException(status_code=400,
                            detail="The column format is fixed once the original invoice is generated")
    elif data.get("round_off") is not None:
        raise HTTPException(status_code=400,
                            detail="Round off is chosen before the original invoice is generated")

    for field in ("invoice_date", "due_date"):
        if field in data:
            setattr(invoice, field, data[field])
    # Invoice number is editable (11 Sep 2026, user request) — the customer's
    # numbering scheme sometimes has to win over INV-YYYY-NNN. Unique across
    # invoices; blank keeps the current number.
    # Header edits after generation go through the change-request workflow
    # (routers/crm/invoice_revisions.py) — reason, approval, history,
    # notifications. Direct PUT stays for Admin/CEO only.
    if (not user.is_admin and not invoice.is_proforma
            and any(k in data for k in ("invoice_number", "invoice_date", "due_date"))):
        raise HTTPException(status_code=403, detail=(
            "Generated invoices are changed through a change request (Edit → give a reason) so the "
            "change is approved and kept in the invoice history"))
    if "invoice_number" in data and data["invoice_number"] is not None:
        new_no = normalize_invoice_number(data["invoice_number"])
        if new_no and new_no != invoice.invoice_number:
            invoice.invoice_number = ensure_unique_invoice_number(db, new_no, exclude_id=invoice.id)
    # Prefer model_fields_set so an explicit null/blank clear is never dropped.
    if "buyer_state_code" in body.model_fields_set or "buyer_state_code" in data:
        invoice.buyer_state_code = normalize_buyer_state_code_input(
            data["buyer_state_code"] if "buyer_state_code" in data else body.buyer_state_code
        )
        po = invoice.po or (db.get(PurchaseOrder, invoice.po_id) if invoice.po_id else None)
        project = invoice.project or db.get(Project, invoice.project_id)
        branch = resolve_billing_branch(db, po=po, project=project)
        gst = compute_karnex_gst(
            branch=branch,
            state_code_override=invoice.buyer_state_code,
            items=[{"billing_hours": float(l.qty or 0), "rate_per_hour": float(l.rate or 0)}
                   for l in invoice.lines],
            subtotal=float(invoice.sub_total or 0),
            zero_rated=bool(getattr(invoice, "zero_rated", False)),
        )
        apply_invoice_gst_totals(invoice, gst)
        db.add(invoice)
    db.commit()
    db.refresh(invoice)
    return envelope(serialize_invoice(invoice, detail=True, db=db), "Invoice updated")


# ------------------------------------------------ Proforma → Tax (23 Sep 2026)

def log_timesheet_activity(db: Session, invoice: Invoice, user_id: int, action: str, note: str) -> None:
    """Invoice events are logged on the SOURCE TIMESHEET's activity log — that
    is where Sales / GM / Finance already read the sheet's history, and a
    manual invoice (no timesheet) has nothing to log against."""
    if invoice.timesheet_id:
        log_activity(db, TimesheetActivityLog, "timesheet_id", invoice.timesheet_id, user_id, action, note)


CONVERT_PROFORMA = gated_write_action("invoice.convert_proforma", "invoices", "Finance")


@router.post("/invoices/{invoice_id}/convert")
def convert_proforma(invoice_id: int, body: ConvertProformaIn | None = None,
                     db: Session = Depends(get_crm_db), user: CurrentUser = Depends(CONVERT_PROFORMA)):
    """Finance generates the ORIGINAL (tax) invoice from a reviewed Proforma.
    Same row, real number, PO drawn down now; the Sales Manager is notified."""
    invoice = get_invoice_or_404(db, invoice_id)
    invoice = convert_to_tax_invoice(
        db, invoice, user,
        invoice_number=body.invoice_number if body else None,
        invoice_date=body.invoice_date if body else None,
        round_off=body.round_off if body else None,
        exchange_rate=body.exchange_rate if body else None,
    )
    log_timesheet_activity(db, invoice, user.id, "INVOICE_GENERATED",
                           f"Original invoice {invoice.invoice_number} generated from proforma "
                           f"{getattr(invoice, '_converted_from', None) or '—'} for {float(invoice.grand_total or 0):,.2f}")
    db.commit()
    db.refresh(invoice)
    return envelope(serialize_invoice(invoice, detail=True, db=db),
                    f"Original invoice {invoice.invoice_number} generated — Sales Manager notified")


@router.post("/invoices/{invoice_id}/return")
def return_proforma(invoice_id: int, body: RejectIn,
                    db: Session = Depends(get_crm_db), user: CurrentUser = Depends(CONVERT_PROFORMA)):
    """Finance sends the Proforma back to the GM with a reason (≥10 chars)."""
    invoice = get_invoice_or_404(db, invoice_id)
    try:
        reason = body.validated_reason()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    invoice = return_to_gm(db, invoice, user, reason)
    log_timesheet_activity(db, invoice, user.id, "PROFORMA_RETURNED",
                           f"Finance returned proforma {invoice.invoice_number}: {reason}")
    db.commit()
    db.refresh(invoice)
    return envelope(serialize_invoice(invoice, detail=True, db=db),
                    f"Proforma {invoice.invoice_number} returned to the GM")


@router.delete("/invoices/{invoice_id}")
def delete_invoice(invoice_id: int, db: Session = Depends(get_crm_db),
                   user: CurrentUser = Depends(INV_WRITE)):
    from services.crm_common import commit_or_conflict
    from services.crm_delete import cascade_delete_invoice, undo_invoice_admin

    invoice = get_invoice_or_404(db, invoice_id)
    if not user.is_admin:
        # Cascades owned unpaid TDS; blocks on payments / received TDS / credit notes.
        cascade_delete_invoice(db, invoice)
        commit_or_conflict(db, "Cannot delete: invoice is still referenced by other records.")
        return envelope(message="Invoice deleted")
    # Admin / CEO (20 Nov 2026): payments and received TDS go with the invoice;
    # money from a Received Amount goes back on account. Credit notes still block.
    from services.invoice_payments import invoice_customer_ids

    cid, _ = invoice_customer_ids(db, invoice)
    summary = undo_invoice_admin(db, invoice)
    if cid is not None and (summary["payments_reversed"] or summary["tds_paid_reversed"]):
        from services import customer_activity

        customer_activity.record(
            db, cid, "INVOICE_DELETED_BY_ADMIN",
            f"{summary['invoice_number']} deleted by Admin with {summary['payments_reversed']} payment(s) of "
            f"{summary['payments_amount']:,.2f} and TDS received of {summary['tds_paid_reversed']:,.2f}"
            + (f" — {summary['back_on_account']:,.2f} back on account" if summary["back_on_account"] else ""),
            entity="invoice", entity_id=invoice_id, subject=summary["invoice_number"], user=user)
    commit_or_conflict(db, "Cannot delete: invoice is still referenced by other records.")
    msg = "Invoice deleted"
    if summary["payments_reversed"] or summary["tds_paid_reversed"]:
        msg += (f" — {summary['payments_reversed']} payment(s) and the TDS recorded on it removed"
                + (f"; {summary['back_on_account']:,.2f} back on account" if summary["back_on_account"] else ""))
    return envelope(data=summary, message=msg)


@router.post("/invoices/{invoice_id}/generate-pdf")
def generate_invoice_pdf_endpoint(invoice_id: int, db: Session = Depends(get_crm_db),
                                  user: CurrentUser = Depends(INV_WRITE)):
    invoice = get_invoice_or_404(db, invoice_id)
    project = db.get(Project, invoice.project_id)
    po = db.get(PurchaseOrder, invoice.po_id) if invoice.po_id else None
    customer_id = po.customer_id if po else (project.customer_id if project else None)
    customer = db.get(Customer, customer_id) if customer_id else None

    branch = resolve_billing_branch(db, po=po, project=project, customer_id=customer_id)

    # Same shared GST resolver + engine as invoice detail / Tax Invoice PDF.
    gst = compute_karnex_gst(
        branch=branch,
        state_code_override=invoice.buyer_state_code,
        items=[{"billing_hours": float(l.qty or 0), "rate_per_hour": float(l.rate or 0)}
               for l in invoice.lines],
        subtotal=float(invoice.sub_total or 0),
        zero_rated=bool(getattr(invoice, "zero_rated", False)),
    )
    tax_lines: list = []
    if gst.get("intra"):
        tax_lines.append(("CGST @ 9%", gst["cgst"]))
        tax_lines.append(("SGST @ 9%", gst["sgst"]))
    elif float(gst.get("total_gst") or 0) > 0:
        tax_lines.append(("IGST @ 18%", gst["igst"]))

    customer_name = None
    if customer is not None:
        customer_name = customer.legal_entity_name or customer.name

    url = generate_invoice_pdf({
        "invoice_number": invoice.invoice_number,
        "invoice_date": invoice.invoice_date.isoformat() if invoice.invoice_date else None,
        "due_date": invoice.due_date.isoformat() if invoice.due_date else None,
        "customer_name": customer_name,
        "billing_address": branch.billing_address if branch else None,
        "gstin": branch.gstin if branch else None,
        "project_name": project.name if project else None,
        "po_number": po.po_number if po else None,
        "payment_terms": po.payment_terms if po else None,
        "tax_lines": tax_lines,
        "lines": [
            {"s_no": l.s_no, "description": l.description, "qty": l.qty,
             "rate": l.rate, "amount": l.amount}
            for l in invoice.lines
        ],
        "sub_total": invoice.sub_total,
        "grand_total": gst["grand_total"],
    })
    invoice.invoice_pdf_url = url
    db.commit()
    return envelope({"invoice_pdf_url": url}, "Invoice PDF generated")


@router.post("/invoices/{invoice_id}/record-payment")
def record_payment(invoice_id: int, body: PaymentIn, db: Session = Depends(get_crm_db),
                   user: CurrentUser = Depends(INV_WRITE)):
    invoice = get_invoice_or_404(db, invoice_id)
    require_tax_invoice(invoice, "recording a payment")
    invoice_approval.require_payment_open(invoice)
    if body.amount <= 0 or body.amount > Decimal(str(invoice.balance_amount)):
        raise HTTPException(status_code=400,
                            detail="Payment amount must be positive and not exceed the balance amount")
    from services import invoice_payments

    payment = invoice_payments.record_payment(
        db, invoice, payment_date=body.payment_date, amount=body.amount,
        payment_mode=body.payment_mode, reference_number=body.reference_number, notes=body.notes,
        attachment_url=body.attachment_url, receipt_id=body.receipt_id,
        add_to_received=body.add_to_received, user=user)
    db.commit()
    db.refresh(payment)
    msg = "Payment recorded"
    if body.receipt_id is not None:
        msg += f" from received amount #{body.receipt_id}"
    elif body.add_to_received and payment.receipt_id:
        msg += f" and added to Received Amount (#{payment.receipt_id})"
    return envelope(
        {"payment": serialize_payment(payment), "invoice": serialize_invoice(invoice)}, msg)


@router.get("/invoices/{invoice_id}/payment-options")
def payment_options(invoice_id: int, db: Session = Depends(get_crm_db),
                    user: CurrentUser = Depends(INV_READ)):
    """What the Record Payment dialog may link the payment to (2 Nov 2026):
    the invoice's customer / branch and its received amounts still on account."""
    from services import invoice_payments

    invoice = get_invoice_or_404(db, invoice_id)
    cid, _ = invoice_payments.invoice_customer_ids(db, invoice)
    branch_id, branch_name = invoice_payments.invoice_branch(db, invoice)
    customer = db.get(Customer, cid) if cid else None
    return envelope({
        "customer_id": cid,
        "customer_name": getattr(customer, "name", None),
        "branch_id": branch_id,
        "branch_name": branch_name,
        "receipts_on_account": invoice_payments.receipts_on_account(db, invoice),
    })


@router.post("/invoices/{invoice_id}/payments/{payment_id}/reverse")
def reverse_payment(invoice_id: int, payment_id: int, body: PaymentReverseIn,
                    db: Session = Depends(get_crm_db), user: CurrentUser = Depends(INV_WRITE)):
    """Undo one payment recorded by mistake (2 Nov 2026, Admin ask). Finance /
    Admin / CEO; a reason is required and the event is kept on the customer's
    Activity Log. Money from a received amount goes back on account."""
    from services import invoice_payments

    invoice = get_invoice_or_404(db, invoice_id)
    payment = db.get(InvoicePayment, payment_id)
    if payment is None or payment.invoice_id != invoice.id:
        raise HTTPException(status_code=404, detail="That payment is not on this invoice")
    out = invoice_payments.reverse_payment(db, invoice, payment, reason=body.reason,
                                           remove_receipt=body.remove_receipt, user=user)
    db.commit()
    db.refresh(invoice)
    msg = f"Payment of {out['amount']:,.2f} reversed"
    if out["receipt_removed"]:
        msg += f" and received amount #{out['receipt_id']} removed"
    elif out["back_on_account"]:
        msg += f" — the money is back on account on received amount #{out['receipt_id']}"
    return envelope({"invoice": serialize_invoice(invoice), **out}, msg)


@router.post("/invoices/{invoice_id}/payments/upload")
def upload_payment_proof(invoice_id: int, file: UploadFile = File(...),
                         db: Session = Depends(get_crm_db),
                         user: CurrentUser = Depends(INV_WRITE)):
    """Upload a payment proof first; pass the returned url as attachment_url
    when recording the payment (record-payment / tds-payment)."""
    get_invoice_or_404(db, invoice_id)
    url = save_upload(file, "payment_proofs")
    return envelope({"url": url}, "Payment proof uploaded")


# ===========================================================================
# TDS
# ===========================================================================

@router.post("/invoices/{invoice_id}/record-tds")
def record_tds(invoice_id: int, body: TdsCreateIn, db: Session = Depends(get_crm_db),
               user: CurrentUser = Depends(gated_write("tds", "Finance"))):
    invoice = get_invoice_or_404(db, invoice_id)
    require_tax_invoice(invoice, "recording TDS")
    invoice_approval.require_payment_open(invoice)
    from services import tds as tds_svc
    figures = tds_svc.work_out(invoice, rate=body.tds_rate, base=body.tds_base,
                               amount=body.tds_amount, received=body.received_amount)
    record = tds_svc.book(db, invoice, figures, section=body.section, user_id=user.id)
    db.commit()
    db.refresh(record)
    return envelope(serialize_tds(record, invoice_number=invoice.invoice_number), "TDS recorded")


@router.post("/invoices/{invoice_id}/tds-payment")
def tds_payment(invoice_id: int, body: TdsPaymentIn, db: Session = Depends(get_crm_db),
                user: CurrentUser = Depends(gated_write("tds", "Finance"))):
    invoice = get_invoice_or_404(db, invoice_id)
    record = invoice.tds_record
    if record is None:
        raise HTTPException(status_code=404, detail="No TDS record for this invoice")
    if body.amount <= 0 or body.amount > Decimal(str(record.tds_balance)):
        raise HTTPException(status_code=400,
                            detail="TDS payment must be positive and not exceed the TDS balance")
    payment = TdsPayment(
        tds_record_id=record.id,
        payment_date=body.payment_date or date.today(),
        amount=body.amount,
        transaction_id=body.transaction_id,
        attachment_url=body.attachment_url,
        notes=body.notes,
    )
    db.add(payment)
    tax.apply_tds_payment(record, body.amount)
    db.commit()
    db.refresh(record)
    db.refresh(payment)
    data = serialize_tds(record, invoice_number=invoice.invoice_number)
    data["payment"] = serialize_tds_payment(payment)
    return envelope(data, "TDS payment recorded")


@router.get("/invoices/{invoice_id}/tds-payments")
def list_tds_payments(invoice_id: int, db: Session = Depends(get_crm_db),
                      user: CurrentUser = Depends(INV_READ)):
    invoice = get_invoice_or_404(db, invoice_id)
    record = invoice.tds_record
    if record is None:
        return envelope([])
    return envelope([serialize_tds_payment(p) for p in record.payments])


class TdsUndoReceivedIn(BaseModel):
    reason: str = Field(default="", max_length=500)


@router.post("/invoices/{invoice_id}/tds-payments/undo")
def undo_tds_received(invoice_id: int, body: TdsUndoReceivedIn, db: Session = Depends(get_crm_db),
                      user: CurrentUser = Depends(gated_write("tds", "Finance"))):
    """Undo "TDS received (Form 16A)" on an invoice (20 Nov 2026). Until now a
    received TDS could not be taken back at all, so the invoice could never be
    unmapped or deleted. The TDS reads Pending from client again; a reason is
    required and kept on the customer's Activity Log."""
    from services import tds as tds_svc

    invoice = get_invoice_or_404(db, invoice_id)
    record = invoice.tds_record
    if record is None or not tds_svc.is_received(record):
        raise HTTPException(status_code=409, detail="No TDS is marked received on this invoice")
    back = tds_svc.undo_received(db, record, reason=body.reason, user=user)
    db.commit()
    db.refresh(record)
    return envelope(serialize_tds(record, invoice_number=invoice.invoice_number),
                    f"TDS received of {float(back):,.2f} undone — pending from client again")


class SettleIn(BaseModel):
    reason: str = Field(default="", max_length=1000)


class BulkSettleIn(BaseModel):
    invoice_ids: list[int] = Field(min_length=1, max_length=500)
    reason: str = Field(default="", max_length=1000)


class ClosureIn(BaseModel):
    note: str | None = Field(default=None, max_length=1000)


class ClosureUndoIn(BaseModel):
    reason: str = Field(default="", max_length=1000)


class BulkClosureIn(BaseModel):
    invoice_ids: list[int] = Field(min_length=1, max_length=500)
    note: str | None = Field(default=None, max_length=1000)


# Literal path — declared before /invoices/{invoice_id}/closure-approval.
@router.post("/invoices/closure-approval/bulk")
def approve_invoice_closure_bulk(body: BulkClosureIn, db: Session = Depends(get_crm_db),
                                 user: CurrentUser = Depends(role_required())):
    """Admin / CEO approve many fully collected invoices at once (20 Nov 2026)."""
    from services import invoice_closure

    invoices = db.execute(select(Invoice).where(Invoice.id.in_(set(body.invoice_ids)))
                          .order_by(Invoice.invoice_date, Invoice.id)).scalars().all()
    done, skipped = invoice_closure.approve_many(db, invoices, user, body.note)
    db.commit()
    return envelope({"approved": [i.id for i in done], "skipped": skipped},
                    f"{len(done)} invoice(s) approved and closed — Finance notified"
                    + (f", {len(skipped)} skipped" if skipped else ""))


@router.post("/invoices/{invoice_id}/closure-approval")
def approve_invoice_closure(invoice_id: int, body: ClosureIn | None = None, db: Session = Depends(get_crm_db),
                            user: CurrentUser = Depends(role_required())):
    """Admin / CEO sign off an invoice once it is collected in full and its TDS
    received (step 4 of the journey, 20 Nov 2026)."""
    from services import invoice_closure

    invoice = get_invoice_or_404(db, invoice_id)
    invoice_closure.approve(db, invoice, user, body.note if body else None)
    db.commit()
    db.refresh(invoice)
    return envelope(_with_approval(db, invoice, user, serialize_invoice(invoice, detail=True, db=db)),
                    f"{invoice.invoice_number} approved and closed — Finance notified")


@router.post("/invoices/{invoice_id}/closure-approval/undo")
def undo_invoice_closure(invoice_id: int, body: ClosureUndoIn, db: Session = Depends(get_crm_db),
                         user: CurrentUser = Depends(role_required())):
    from services import invoice_closure

    invoice = get_invoice_or_404(db, invoice_id)
    invoice_closure.undo(db, invoice, user, body.reason)
    db.commit()
    db.refresh(invoice)
    return envelope(_with_approval(db, invoice, user, serialize_invoice(invoice, detail=True, db=db)),
                    f"Approval of {invoice.invoice_number} undone")


@router.post("/invoices/settle-in-full/bulk")
def settle_invoices_in_full_bulk(body: BulkSettleIn, db: Session = Depends(get_crm_db),
                                 user: CurrentUser = Depends(role_required("Finance"))):
    """Settle many Partially paid invoices in one step (20 Nov 2026, Finance ask —
    small balances left by rounding / bank charges). Each invoice in its own
    savepoint; one that cannot be settled is named in `skipped`."""
    from fastapi import HTTPException as _Http
    from services import invoice_settlement

    if len((body.reason or "").strip()) < invoice_settlement.MIN_REASON:
        raise HTTPException(status_code=400,
                            detail=f"Say why (at least {invoice_settlement.MIN_REASON} characters)")
    done, skipped, total = [], [], Decimal("0")
    invoices = db.execute(select(Invoice).where(Invoice.id.in_(set(body.invoice_ids)))).scalars().all()
    for inv in invoices:
        num = inv.invoice_number or f"#{inv.id}"
        try:
            with db.begin_nested():
                adj = invoice_settlement.settle_in_full(db, inv, reason=body.reason, user=user)
            done.append(num)
            total += Decimal(str(adj))
        except _Http as exc:
            skipped.append({"invoice_number": num, "reason": exc.detail})
    db.commit()
    msg = f"{len(done)} invoice(s) settled in full — {float(total):,.2f} adjusted"
    if skipped:
        msg += f"; {len(skipped)} skipped"
    return envelope({"settled": done, "skipped": skipped, "adjusted": float(total)}, msg)


@router.post("/invoices/{invoice_id}/settle-in-full")
def settle_invoice_in_full(invoice_id: int, body: SettleIn, db: Session = Depends(get_crm_db),
                           user: CurrentUser = Depends(role_required("Finance"))):
    """Close a Partially paid invoice as Paid (20 Nov 2026): the balance left is
    adjusted, not received. Finance / Admin / CEO only (by role)."""
    from services import invoice_settlement

    invoice = get_invoice_or_404(db, invoice_id)
    adj = invoice_settlement.settle_in_full(db, invoice, reason=body.reason, user=user)
    db.commit()
    db.refresh(invoice)
    return envelope(_with_approval(db, invoice, user, serialize_invoice(invoice, detail=True, db=db)),
                    f"{invoice.invoice_number} settled in full — {float(adj):,.2f} adjusted, invoice reads Paid")


@router.post("/invoices/{invoice_id}/settle-in-full/undo")
def undo_invoice_settlement(invoice_id: int, body: SettleIn, db: Session = Depends(get_crm_db),
                            user: CurrentUser = Depends(role_required("Finance"))):
    from services import invoice_settlement

    invoice = get_invoice_or_404(db, invoice_id)
    adj = invoice_settlement.undo_settlement(db, invoice, reason=body.reason, user=user)
    db.commit()
    db.refresh(invoice)
    return envelope(_with_approval(db, invoice, user, serialize_invoice(invoice, detail=True, db=db)),
                    f"Settlement undone — {float(adj):,.2f} is open on {invoice.invoice_number} again")


class AmountsIn(BaseModel):
    """Admin / CEO type an invoice's amounts by hand (24 Nov 2026, 0159)."""
    sub_total: Decimal = Field(gt=0)
    cgst: Decimal = Field(default=Decimal("0"), ge=0)
    sgst: Decimal = Field(default=Decimal("0"), ge=0)
    igst: Decimal = Field(default=Decimal("0"), ge=0)
    round_off: Decimal | None = None
    reason: str = Field(min_length=1, max_length=1000)


class AmountsUndoIn(BaseModel):
    reason: str = Field(min_length=1, max_length=1000)


@router.put("/invoices/{invoice_id}/amounts")
def correct_invoice_amounts(invoice_id: int, body: AmountsIn, request: Request,
                            db: Session = Depends(get_crm_db),
                            user: CurrentUser = Depends(role_required())):
    """Set the invoice's amounts to the figures of the invoice that was issued
    (sub-total · CGST / SGST / IGST · round-off). Admin / CEO only, by role —
    never template-widenable. Logged in the change history + Activity Log."""
    from services import invoice_amounts

    invoice = get_invoice_or_404(db, invoice_id)
    try:
        res = invoice_amounts.correct_amounts(
            db, invoice, sub_total=body.sub_total, cgst=body.cgst, sgst=body.sgst, igst=body.igst,
            round_off=body.round_off, reason=body.reason, user=user)
    except invoice_amounts.AmountsError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except invoice_amounts.AmountsConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    db.commit()
    db.refresh(invoice)
    msg = (f"{invoice.invoice_number}: total ₹{res['before']['grand_total'] or 0:,.2f} → "
           f"₹{float(invoice.grand_total):,.2f}")
    if res["excess_received"]:
        msg += f" · ₹{res['excess_received']:,.2f} more was received than the new total"
    origin = str(request.base_url).rstrip("/") if request else ""
    return envelope(_with_approval(db, invoice, user,
                                   serialize_invoice(invoice, detail=True, db=db, share_base_url=origin)), msg)


@router.post("/invoices/{invoice_id}/amounts/undo")
def undo_invoice_amounts(invoice_id: int, body: AmountsUndoIn, request: Request,
                         db: Session = Depends(get_crm_db),
                         user: CurrentUser = Depends(role_required())):
    """Put back the amounts from before the hand correction. Admin / CEO only."""
    from services import invoice_amounts

    invoice = get_invoice_or_404(db, invoice_id)
    try:
        invoice_amounts.undo_correction(db, invoice, reason=body.reason, user=user)
    except invoice_amounts.AmountsError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except invoice_amounts.AmountsConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    db.commit()
    db.refresh(invoice)
    origin = str(request.base_url).rstrip("/") if request else ""
    return envelope(_with_approval(db, invoice, user,
                                   serialize_invoice(invoice, detail=True, db=db, share_base_url=origin)),
                    f"{invoice.invoice_number}: amounts put back — total ₹{float(invoice.grand_total):,.2f}")


@router.get("/tds")
def list_tds(tds_status: str | None = None, customer_id: int | None = None,
             pp: PageParams = Depends(page_params),
             db: Session = Depends(get_crm_db), user: CurrentUser = Depends(TDS_READ)):
    """The TDS register (16 Oct 2026): what each customer withheld and whether
    it is still pending from them (Form 16A not in yet). Rows carry the invoice,
    customer, rate / base, the receipt it was booked with and how long it has
    been pending; `meta.pending_total` is over the whole filter."""
    from models import CustomerReceipt

    stmt = (
        select(TdsRecord)
        .join(Invoice, Invoice.id == TdsRecord.invoice_id)
        .join(Project, Project.id == Invoice.project_id)
        .join(Customer, Customer.id == Project.customer_id)
    )
    if tds_status:
        stmt = stmt.where(TdsRecord.tds_status == _enum_or_400(TdsStatus, tds_status, "tds_status"))
    if customer_id is not None:
        stmt = stmt.where(Project.customer_id == customer_id)
    if pp.search:
        like = f"%{pp.search}%"
        stmt = stmt.where(or_(Invoice.invoice_number.ilike(like), Customer.name.ilike(like)))
    pending_total = db.execute(
        stmt.with_only_columns(func.coalesce(func.sum(TdsRecord.tds_balance), 0)).order_by(None)
    ).scalar()
    stmt = stmt.order_by(TdsRecord.id.desc())
    items, meta = paginate(db, stmt, pp.page, pp.limit)

    invoice_ids = {r.invoice_id for r in items}
    lookup: dict = {}
    if invoice_ids:
        rows = db.execute(
            select(Invoice, Customer.id, Customer.name)
            .join(Project, Project.id == Invoice.project_id)
            .join(Customer, Customer.id == Project.customer_id)
            .where(Invoice.id.in_(invoice_ids))
        ).all()
        lookup = {row[0].id: row for row in rows}
    receipt_ids = {r.receipt_id for r in items if getattr(r, "receipt_id", None)}
    receipts = {rc.id: rc for rc in db.execute(
        select(CustomerReceipt).where(CustomerReceipt.id.in_(receipt_ids))).scalars().all()} if receipt_ids else {}
    today = date.today()
    data = []
    for r in items:
        inv, cust_id, cust_name = lookup.get(r.invoice_id, (None, None, None))
        row = serialize_tds(r, invoice_number=inv.invoice_number if inv else None, customer_name=cust_name)
        rc = receipts.get(getattr(r, "receipt_id", None))
        since = rc.received_date if rc is not None else (r.created_at.date() if getattr(r, "created_at", None)
                                                          else (inv.invoice_date if inv else None))
        row.update({
            "customer_id": cust_id,
            "invoice_date": inv.invoice_date.isoformat() if inv and inv.invoice_date else None,
            "sub_total": float(inv.sub_total or 0) if inv else None,
            "grand_total": float(inv.grand_total or 0) if inv else None,
            "invoice_payment_status": getattr(inv.payment_status, "value", inv.payment_status) if inv else None,
            "receipt_date": rc.received_date.isoformat() if rc is not None and rc.received_date else None,
            "receipt_reference": rc.reference_number if rc is not None else None,
            "deducted_on": since.isoformat() if since else None,
            "pending_days": (today - since).days if since and float(r.tds_balance or 0) > 0 else None,
        })
        data.append(row)
    meta = {**(meta or {}), "pending_total": float(pending_total or 0)}
    return envelope(data, meta=meta)


@router.delete("/tds/{tds_id}")
def delete_tds(
    tds_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(gated_write("tds", "Finance")),
):
    """Hard-delete a TDS record. TDS already marked received blocks Finance
    (with where to undo it); Admin / CEO undo it in the same step."""
    from models import CustomerReceipt
    from services import tds as tds_svc
    from services.crm_common import commit_or_conflict

    record = db.get(TdsRecord, tds_id)
    if record is None:
        raise HTTPException(status_code=404, detail="TDS record not found")
    invoice = record.invoice
    receipt = db.get(CustomerReceipt, record.receipt_id) if record.receipt_id else None
    amount = Decimal(str(record.tds_amount or 0))
    tds_svc.unbook(db, record, force=user.is_admin, user=user)  # back on the invoice balance
    if receipt is not None:
        receipt.tds_total = max(Decimal(str(receipt.tds_total or 0)) - amount, Decimal("0"))
    commit_or_conflict(db, "Cannot delete: TDS record is still referenced by other records.")
    return envelope(
        data={"id": tds_id, "invoice_id": invoice.id if invoice else None},
        message="TDS record deleted",
    )
