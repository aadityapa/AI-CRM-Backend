"""Projects API: CRUD, team (project employees), timesheets view, communication matrix."""
from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from crm_deps import (  # noqa: F401
    gated_write_action, role_required,
    CurrentUser, PageParams, gated_create, gated_read, gated_write, get_crm_db, page_params,
)
from models import (
    BillingFrequency, Customer, CustomerLeavePolicy, Employee, LeavePolicyType, Project,
    ProjectCommunicationMatrix, ProjectEmployee, ProjectEmployeeLeaveDetail,
    ProjectEmployeeRate, ProjectLeavePolicy, ProjectStatus, Timesheet, TimesheetStatus,
)
from schemas.common import envelope
from schemas.leave import apply_leave_expire_timing_consistency
from schemas.projects import (
    ProjectEmployeeCarryForwardIn,
    CommMatrixIn, ProjectCreate, ProjectEmployeeIn, ProjectEmployeeLeaveDetailUpdate,
    ProjectEmployeeBillingUnitIn, ProjectEmployeeRateIn, ProjectEmployeeRateUpdate,
    ProjectEmployeeUpdate, ProjectCloseIn, ProjectLeavePolicyCreate, ProjectLeavePolicyUpdate, ProjectUpdate,
)
from services.crm_common import paginate
from services.project_employees import (
    apply_rate_rows, clear_other_current_rates, ensure_initial_rate,
    exit_project_employee,
    get_pe_or_404, group_pe_rows_by_employee, leave_detail_out, project_employee_detail_out,
    rate_out, seed_leave_details_from_customer_policy, set_pe_billing_unit,
    sync_pe_billing_from_current_rate, sync_pe_leave_from_customer_policy,
)
from services.projects import (
    add_history_entry, comm_entry_out, get_project_or_404, open_history_row,
    project_detail_out, project_employee_out, project_history, project_leave_policy_out,
    project_out, validate_project_refs,
)
from services.timesheets import refreeze_uninvoiced_sheets, timesheet_out

router = APIRouter(prefix="/api/projects", tags=["CRM: Projects"])

read_projects = gated_read("projects")
write_projects = gated_write("projects", "Sales_Head", "Finance")
create_projects = gated_create("projects", "Sales_Head", "Finance")
read_pe = gated_read("project-employees")
# Role list admin-editable: Users tab -> Action Permissions ("Map / edit
# project employees"). Admin/CEO always pass.
write_pe = gated_write_action("project_employee.manage", "project-employees", "Sales_Head", "HR", "Finance")
# The billing UNIT is Commercial Details, so it moves with the rate grant.
write_rates = gated_write_action("project_employee.rates", "project-employees",
                                 "Sales_Head", "Finance", "HR", "RMG")


def _apply_commercial_changes(db: Session, pe: ProjectEmployee, changes: dict,
                              user_id: int | None) -> list[dict]:
    """Rate / unit edits from either PE form, applied ONE way (both PUT routes).

    A unit change relabels the whole rate history (`set_pe_billing_unit`) and
    re-freezes the approved, not-yet-invoiced sheets it priced; a rate change
    upserts one row through `apply_rate_rows`, never stacking twins. Pops both
    keys from `changes` so the caller's generic setattr loop cannot bypass this."""
    moved: list[dict] = []
    unit = changes.pop("billing_unit", None)
    if unit is not None and set_pe_billing_unit(db, pe, unit):
        moved = refreeze_uninvoiced_sheets(
            db, pe, user_id,
            f"Billing unit changed to {getattr(unit, 'value', unit)} in Commercial Details")
    if "billing_rate" in changes:
        pe.billing_rate = changes.pop("billing_rate")
        # UPSERT through apply_rate_rows instead of blindly adding a row.
        # The old code appended a NEW rate at billing_date on every save of
        # this form, so repeated edits stacked duplicate effective dates —
        # histories grew twins like three rates all starting 01 Apr. Same
        # date now refines the existing row; a different date starts a new
        # one, exactly like the Map Employee wizard.
        from schemas.projects import MapRateIn
        apply_rate_rows(db, pe, [MapRateIn(
            effective_from=pe.billing_date or date.today(),
            rate=pe.billing_rate,
        )])
    return moved
# Closing a project exits its whole team (25 Sep 2026). Admin-editable role list.
close_projects = gated_write_action("project.close", "projects")


def _get_leave_policy_or_404(db: Session, policy_id: int) -> ProjectLeavePolicy:
    policy = db.get(ProjectLeavePolicy, policy_id)
    if policy is None:
        raise HTTPException(status_code=404, detail="Leave policy not found")
    return policy


def _reapply_team_leave(db: Session, project_id: int) -> None:
    """After a project leave policy changes, bring every active assignment's leave
    rows onto the project's current policies (12 Oct 2026 — the timesheet reads
    those rows, and they were only ever copied once at assignment). Best-effort:
    the policy change is already committed and must never be undone by this."""
    from services.project_employees import apply_project_leave_policies_to_team
    project = db.get(Project, project_id)
    if project is None:
        return
    try:
        apply_project_leave_policies_to_team(db, project)
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        logging.getLogger(__name__).exception(
            "re-applying leave policies failed for project %s", project_id)


def _apply_leave_policy_update(
    db: Session, policy: ProjectLeavePolicy, body: ProjectLeavePolicyUpdate,
) -> ProjectLeavePolicy:
    changes = body.model_dump(exclude_unset=True)
    if "leave_type_id" in changes and changes["leave_type_id"] is not None:
        if db.get(LeavePolicyType, changes["leave_type_id"]) is None:
            raise HTTPException(status_code=400, detail="Leave policy type not found")
        other = db.execute(
            select(ProjectLeavePolicy).where(
                ProjectLeavePolicy.project_id == policy.project_id,
                ProjectLeavePolicy.leave_type_id == changes["leave_type_id"],
                ProjectLeavePolicy.id != policy.id,
            ).limit(1)
        ).scalars().first()
        if other is not None:
            raise HTTPException(
                status_code=409,
                detail="A leave policy for this project/leave type already exists",
            )
    apply_leave_expire_timing_consistency(changes, existing_expire=policy.leave_expire)
    for field, value in changes.items():
        setattr(policy, field, value)
    db.commit()
    _reapply_team_leave(db, policy.project_id)
    db.refresh(policy)
    return policy


# Flat leave-policy routes MUST be registered before /{project_id} so FastAPI
# does not try to coerce "leave-policies" into an int project_id.
@router.put("/leave-policies/{policy_id}")
def update_project_leave_policy_by_id(
    policy_id: int,
    body: ProjectLeavePolicyUpdate,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(write_projects),
):
    policy = _get_leave_policy_or_404(db, policy_id)
    policy = _apply_leave_policy_update(db, policy, body)
    return envelope(data=project_leave_policy_out(db, policy), message="Leave policy updated")


@router.delete("/leave-policies/{policy_id}")
def delete_project_leave_policy_by_id(
    policy_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(write_projects),
):
    policy = _get_leave_policy_or_404(db, policy_id)
    policy.is_active = False
    db.commit()
    _reapply_team_leave(db, policy.project_id)
    return envelope(data=project_leave_policy_out(db, policy), message="Leave policy deactivated")


# ---------------------------------------------------------------- CRUD

@router.get("")
def list_projects(
    status: str | None = None,
    customer_id: int | None = None,
    opportunity_id: int | None = None,
    billing_frequency: str | None = None,
    billing_model: str | None = None,
    params: PageParams = Depends(page_params),
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(read_projects),
):
    stmt = select(Project).order_by(Project.id.desc())
    if billing_model:
        if billing_model not in ("TM", "SOW"):
            raise HTTPException(status_code=400, detail="billing_model must be TM or SOW")
        stmt = stmt.where(Project.billing_model == billing_model)
    if billing_frequency:
        try:
            stmt = stmt.where(Project.billing_frequency == BillingFrequency(billing_frequency))
        except ValueError:
            raise HTTPException(status_code=400, detail=f"Invalid billing_frequency: {billing_frequency}")
    if status:
        try:
            stmt = stmt.where(Project.status == ProjectStatus(status))
        except ValueError:
            raise HTTPException(status_code=400, detail=f"Invalid status: {status}")
    if customer_id is not None:
        stmt = stmt.where(Project.customer_id == customer_id)
    if opportunity_id is not None:
        stmt = stmt.where(Project.opportunity_id == opportunity_id)
    if params.search:
        stmt = stmt.where(Project.name.ilike(f"%{params.search}%"))
    items, meta = paginate(db, stmt, params.page, params.limit)
    return envelope(data=[project_out(p) for p in items], meta=meta)


@router.post("")
def create_project(
    body: ProjectCreate,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(create_projects),
):
    validate_project_refs(db, body.opportunity_id, body.customer_id)
    # Resolve explicit branch: client branch_id (wizard) → opportunity.branch_id.
    from models import CustomerBranch, Opportunity
    resolved_branch_id = body.branch_id
    if resolved_branch_id is not None:
        branch_row = db.get(CustomerBranch, resolved_branch_id)
        if branch_row is None or branch_row.customer_id != body.customer_id:
            raise HTTPException(status_code=400, detail="Branch not found for this customer")
    else:
        # Branch fallback via the opportunity only applies when one was linked.
        opp = db.get(Opportunity, body.opportunity_id) if body.opportunity_id else None
        if opp is not None and opp.branch_id is not None:
            opp_branch = db.get(CustomerBranch, opp.branch_id)
            # Never copy a foreign-customer opportunity.branch_id onto the project.
            if opp_branch is not None and opp_branch.customer_id == body.customer_id:
                resolved_branch_id = opp.branch_id
            else:
                resolved_branch_id = None
    # Apply only fields the client sent so unset policy columns can seed from branch.
    provided = body.model_fields_set
    project = Project(
        opportunity_id=body.opportunity_id,
        customer_id=body.customer_id,
        branch_id=resolved_branch_id,
        name=body.name,
        billing_cycle_start_day=body.billing_cycle_start_day,
        billing_cycle_end_day=body.billing_cycle_end_day,
        billing_frequency=body.billing_frequency,
        recurring_billing=body.recurring_billing,
        max_billable_hours_day=body.max_billable_hours_day,
        max_billable_hours_month=body.max_billable_hours_month,
        max_billable_days_month=body.max_billable_days_month,
        no_billing_period_days=body.no_billing_period_days,
        status=body.status,
        billing_model=body.billing_model,
        currency=(body.currency or "INR").upper(),
    )
    for attr in (
        "holidays_billable", "weekoff_billable", "leave_billable", "comp_off_billable",
        "hours_required_half_day", "hours_required_full_day",
        "hours_required_half_day_comp_off", "hours_required_full_day_comp_off",
        "working_hours_per_day",
        "is_max_billable_hours_per_day", "is_max_billable_hours_per_month",
        "is_max_billable_days_per_month", "is_initial_no_billing_period",
        "initial_no_billing_qty", "initial_no_billing_period",
    ):
        if attr in provided:
            setattr(project, attr, getattr(body, attr))
    db.add(project)
    # Seed unset billing props from the branch this project bills against
    # (project.branch_id → opportunity.branch_id). Only fills fields the client left unset;
    # never overwrites a provided value. Fields the branch doesn't set are left as-is.
    from services.timesheets import _project_branch
    branch = _project_branch(db, project)
    if branch is not None:
        provided = body.model_fields_set
        # (Project column, CustomerBranch column) — only pairs where both exist.
        for proj_attr, branch_attr in (
            ("billing_cycle_start_day", "billing_cycle_start_day"),
            ("billing_cycle_end_day", "billing_cycle_end_day"),
            ("max_billable_hours_day", "max_billable_hours_per_day"),
            ("max_billable_hours_month", "max_billable_hours_per_month"),
            ("max_billable_days_month", "max_billable_days_per_month"),
            ("no_billing_period_days", "initial_no_billing_qty"),
            ("holidays_billable", "holidays_billable"),
            ("weekoff_billable", "weekoff_billable"),
            ("leave_billable", "leave_billable"),
            ("comp_off_billable", "comp_off_billable"),
            ("is_max_billable_hours_per_day", "is_max_billable_hours_per_day"),
            ("is_max_billable_hours_per_month", "is_max_billable_hours_per_month"),
            ("is_max_billable_days_per_month", "is_max_billable_days_per_month"),
            ("hours_required_half_day", "hours_required_half_day"),
            ("hours_required_full_day", "hours_required_full_day"),
            ("hours_required_half_day_comp_off", "hours_required_half_day_comp_off"),
            ("hours_required_full_day_comp_off", "hours_required_full_day_comp_off"),
            ("working_hours_per_day", "working_hours_per_day"),
            ("is_initial_no_billing_period", "is_initial_no_billing_period"),
            ("initial_no_billing_qty", "initial_no_billing_qty"),
            ("initial_no_billing_period", "initial_no_billing_period"),
        ):
            if proj_attr in provided:
                continue
            val = getattr(branch, branch_attr, None)
            if val is not None:
                setattr(project, proj_attr, val)
        # billing_frequency is free-text on the branch; map to the project enum.
        # Accept both Bi_Weekly (canonical) and Bi-Weekly (UI label) from branch.
        if "billing_frequency" not in provided and branch.billing_frequency:
            raw = str(branch.billing_frequency).strip().replace("-", "_")
            try:
                project.billing_frequency = BillingFrequency(raw)
            except ValueError:
                # try title-case Monthly/Weekly variants already matching enum values
                try:
                    project.billing_frequency = BillingFrequency(branch.billing_frequency)
                except ValueError:
                    pass
    db.commit()
    db.refresh(project)
    return envelope(data=project_out(project), message="Project created")


@router.get("/all-employees")
def list_all_project_employees(
    p: PageParams = Depends(page_params),
    project_id: int | None = None,
    customer_id: int | None = None,
    opportunity_id: int | None = None,
    status: str | None = None,  # active | exited | all
    group_by: str | None = None,  # employee → nested groups (UC-12)
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(read_projects),
):
    """Global list of every Project Employee mapping across all projects (the
    Project Employees tab). One row per (employee × project) mapping — so the
    same person on two projects shows as two rows, each with its own rate.
    Pass group_by=employee for nested groups (one card per person, mappings[]).
    Defined BEFORE /{project_id} so this literal path wins."""
    base = (
        select(ProjectEmployee, Employee, Project, Customer.name.label("customer_name"))
        .join(Employee, Employee.id == ProjectEmployee.employee_id)
        .join(Project, Project.id == ProjectEmployee.project_id)
        .join(Customer, Customer.id == Project.customer_id, isouter=True)
    )
    if project_id is not None:
        base = base.where(ProjectEmployee.project_id == project_id)
    if customer_id is not None:
        base = base.where(Project.customer_id == customer_id)
    if opportunity_id is not None:
        # Opportunity detail tab: employees on projects born from this opportunity.
        base = base.where(Project.opportunity_id == opportunity_id)
    st = (status or "all").strip().lower()
    if st == "active":
        base = base.where(ProjectEmployee.is_active.is_(True), ProjectEmployee.is_exit.is_(False))
    elif st in ("exited", "exit", "inactive"):
        base = base.where(or_(ProjectEmployee.is_exit.is_(True), ProjectEmployee.is_active.is_(False)))
    if p.search:
        like = f"%{p.search.lower()}%"
        base = base.where(
            or_(
                func.lower(func.coalesce(Employee.first_name, "")).like(like),
                func.lower(func.coalesce(Employee.last_name, "")).like(like),
                func.lower(func.coalesce(Employee.email, "")).like(like),
                func.lower(Project.name).like(like),
                func.lower(func.coalesce(Customer.name, "")).like(like),
            )
        )
    grouped = (group_by or "").strip().lower() == "employee"
    if grouped:
        order = (Employee.first_name.asc(), Employee.last_name.asc(), Project.name.asc())
    else:
        order = (Project.name.asc(), Employee.first_name.asc())
    total = db.execute(select(func.count()).select_from(base.subquery())).scalar() or 0
    from sqlalchemy.orm import selectinload

    rows = db.execute(
        base.order_by(*order)
        .limit(p.limit).offset(p.offset)
        # One extra query for ALL rate histories on the page instead of a lazy
        # load per row — this list used to fire 3-4 queries per mapping.
        .options(selectinload(ProjectEmployee.rates))
    ).all()

    # Batch the per-row lookups ONCE for the page: designations, leave totals,
    # and PO summaries (per project, since several rows share a project).
    from models.masters import Designation
    from services.project_employees import pe_leave_balance_totals, project_po_summary

    desig_ids = {e.designation_id for _, e, _, _ in rows if e is not None and e.designation_id}
    desig_names = dict(db.execute(
        select(Designation.id, Designation.name).where(Designation.id.in_(desig_ids))
    ).all()) if desig_ids else {}
    leave_totals = pe_leave_balance_totals(db, [pe.id for pe, _, _, _ in rows])
    po_by_project: dict[int, dict] = {}

    flat: list[dict] = []
    for pe, emp, proj, customer_name in rows:
        d = project_employee_out(pe, emp)
        # Spec: role_title from PE.role_title, else employee designation name,
        # else employee.role_title (already folded into project_employee_out).
        if not d.get("role_title") and emp is not None and emp.designation_id:
            name = desig_names.get(emp.designation_id)
            if name:
                d["role_title"] = name
        d["project_name"] = proj.name
        d["customer_id"] = proj.customer_id
        d["customer_name"] = customer_name
        d["leave_balance_total"] = leave_totals.get(pe.id, 0.0)
        if pe.project_id not in po_by_project:
            po_by_project[pe.project_id] = project_po_summary(db, pe.project_id)
        po = po_by_project[pe.project_id]
        d["po_status"] = po.get("po_status")
        d["po_utilization_pct"] = po.get("utilization_pct")
        d["po_number"] = po.get("po_number")
        flat.append(d)
    pages = (total + p.limit - 1) // p.limit if p.limit else 1
    meta = {"page": p.page, "limit": p.limit, "total": total, "pages": pages,
            "group_by": "employee" if grouped else None}
    if grouped:
        data = group_pe_rows_by_employee(flat)
        return envelope(data=data, message="Project employees (grouped by employee)", meta=meta)
    return envelope(data=flat, message="Project employees", meta=meta)


# ---------------------------------------------------------------- PE detail / rates (literal /employees/... before /{project_id})

class ReleaseIn(BaseModel):
    kind: str = Field(default="release", pattern="^(release|extension)$")
    release_date: date
    informed_on: date | None = None
    note: str | None = Field(default=None, max_length=1000)


class ReleaseClearIn(BaseModel):
    note: str | None = Field(default=None, max_length=1000)


def _release_gate():
    from services.pe_release import RELEASE_ROLES
    return role_required(*RELEASE_ROLES)


@router.post("/employees/{pe_id}/release")
def set_pe_release(
    pe_id: int,
    body: ReleaseIn,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(_release_gate()),
):
    """Planned release / extension the customer announced (4 Nov 2026). A PLAN —
    reminders 30/15/5/2/1 days before, and the revenue forecast stops there. The
    person still leaves through the Exit action."""
    from services.pe_release import set_release

    pe = get_pe_or_404(db, pe_id)
    data = set_release(db, pe, body.release_date, body.kind, body.informed_on, body.note, user)
    db.commit()
    word = "Extension" if body.kind == "extension" else "Release date"
    return envelope(data=data, message=f"{word} saved — {body.release_date:%d %b %Y}")


@router.delete("/employees/{pe_id}/release")
def clear_pe_release(
    pe_id: int,
    body: ReleaseClearIn | None = None,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(_release_gate()),
):
    from services.pe_release import clear_release

    pe = get_pe_or_404(db, pe_id)
    data = clear_release(db, pe, body.note if body else None, user)
    db.commit()
    return envelope(data=data, message="Release date removed")


@router.get("/employees/{pe_id}")
def get_project_employee_detail(
    pe_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(read_pe),
):
    pe = get_pe_or_404(db, pe_id)
    return envelope(data=project_employee_detail_out(db, pe))


def backfill_pe_leave_credit_from_onboarding(db: Session, pe) -> dict:
    """Replay the monthly leave credit for one PE from its onboarding month to
    the current month (idempotent per `pe_credit:{pe}:{type}:{YYYY-MM}`)."""
    from services.project_employee_leave_credit import run_pe_leave_credit, run_pe_leave_credit_backfill
    today = date.today()
    start = pe.onboarding_date or today
    periods: list[str] = []
    y, m = start.year, start.month
    while (y, m) < (today.year, today.month):
        periods.append(f"{y:04d}-{m:02d}")
        m += 1
        if m > 12:
            y, m = y + 1, 1
    out = {"periods": periods, "months": 0}
    if periods:
        res = run_pe_leave_credit_backfill(db, periods=periods, pe_id=pe.id)
        out["months"] = len(periods)
        out["rows_credited"] = res.get("rows_credited")
    run_pe_leave_credit(db, today, pe_id=pe.id)
    db.commit()
    return out


@router.post("/employees/{pe_id}/leave/sync")
def sync_project_employee_leave_policies(
    pe_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(gated_write("project-employees", "Admin", "HR")),
):
    """Back-fill missing PE leave types from customer/branch policy (idempotent).

    Existing balances/consumed are never modified — only new leave types are added.
    """
    pe = get_pe_or_404(db, pe_id)
    result = sync_pe_leave_from_customer_policy(db, pe)
    db.commit()
    # Repair (11 Sep 2026): reverse monthly credits wrongly written on Comp-Off rows.
    from services.project_employee_leave_credit import repair_comp_off_over_credit
    reversed_amt = repair_comp_off_over_credit(db, pe)
    db.commit()
    # Catch-up credit (11 Sep 2026, user report: an employee onboarded in
    # January showed 0 leave in September). Replay every closed month from
    # onboarding to last month for THIS employee, then the current month —
    # idempotent per period, so re-syncing never double-credits.
    credited = backfill_pe_leave_credit_from_onboarding(db, pe)
    detail = project_employee_detail_out(db, pe)
    added_names = [a.get("leave_type_name") or f"#{a.get('leave_type_id')}" for a in result["added"]]
    msg = (
        f"Added {result['added_count']} leave type(s): {', '.join(added_names)}"
        if result["added_count"]
        else "Leave policies already in sync — nothing to add"
    )
    if credited.get("periods"):
        msg += f"; credited {credited['months']} month(s) ({credited['periods'][0]} → {credited['periods'][-1]})"
    if reversed_amt and float(reversed_amt) > 0:
        msg += f"; reversed {float(reversed_amt):g} wrongly auto-credited Comp-Off day(s)"
    result = {**result, "credit_backfill": credited}
    return envelope(
        data={
            **result,
            "leave_details": detail.get("leave_details"),
            "leave_summary": detail.get("leave_summary"),
            "leave_eligibility": detail.get("leave_eligibility"),
            "leave_balance_total": detail.get("leave_balance_total"),
        },
        message=msg,
    )


@router.put("/employees/{pe_id}")
def update_project_employee_by_id(
    pe_id: int,
    body: ProjectEmployeeUpdate,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(write_pe),
):
    pe = get_pe_or_404(db, pe_id)
    changes = body.model_dump(exclude_unset=True)
    exiting = (not pe.is_exit and changes.get("is_exit") is True) or (
        pe.is_active and changes.get("is_active") is False and changes.get("is_exit", True) is not False
    )
    deactivating = pe.is_active and changes.get("is_active") is False
    commercial = {k: changes.pop(k) for k in ("billing_rate", "billing_unit") if k in changes}
    for field, value in changes.items():
        setattr(pe, field, value)
    exit_summary = None
    if exiting or (pe.is_exit and deactivating):
        exit_summary = exit_project_employee(db, pe, exit_date=pe.exit_date or date.today())
        history = open_history_row(db, pe.project_id, pe.employee_id)
        if history:
            history.end_date = pe.exit_date or date.today()
    elif deactivating:
        history = open_history_row(db, pe.project_id, pe.employee_id)
        if history:
            history.end_date = date.today()
    _apply_commercial_changes(db, pe, commercial, user.id)
    db.commit()
    db.refresh(pe)
    data = project_employee_detail_out(db, pe)
    if exit_summary:
        data["exit_summary"] = exit_summary
    return envelope(data=data, message="Project employee updated")


@router.post("/employees/{pe_id}/exit")
def exit_project_employee_endpoint(
    pe_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(write_pe),
    exit_date: date | None = None,
):
    """Explicit exit: stop accrual, flag open periods, mark leave for settlement."""
    pe = get_pe_or_404(db, pe_id)
    summary = exit_project_employee(db, pe, exit_date=exit_date or date.today())
    history = open_history_row(db, pe.project_id, pe.employee_id)
    if history:
        history.end_date = pe.exit_date or date.today()
    db.commit()
    db.refresh(pe)
    data = project_employee_detail_out(db, pe)
    data["exit_summary"] = summary
    return envelope(data=data, message="Project employee exited")


@router.delete("/employees/{pe_id}")
def delete_project_employee(
    pe_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(write_pe),
):
    """Hard-delete a PE mapping.

    Cascades draft/non-approved timesheets and deletable invoices (+ unpaid TDS)
    linked to this assignment. Blocks when approved timesheets remain after
    invoice cascade fails, or when invoices have payments / credit notes
    (message lists invoice numbers).
    """
    from models import LeaveApplication
    from services.crm_common import commit_or_conflict
    from services.crm_delete import (
        cascade_delete_invoices,
        cascade_pe_draft_timesheets,
        invoices_for_timesheet_ids,
        pe_timesheet_query,
        purge_timesheet,
    )

    pe = get_pe_or_404(db, pe_id)
    ts_rows = list(db.execute(pe_timesheet_query(pe_id, pe.project_id, pe.employee_id)).scalars().all())
    ts_ids = [t.id for t in ts_rows]
    linked_invoices = invoices_for_timesheet_ids(db, ts_ids)
    if linked_invoices:
        # Cascade unpaid invoices; payments / credit notes raise 409 with numbers.
        cascade_delete_invoices(db, linked_invoices)
        db.flush()
        # Refresh timesheet list after invoice removal.
        ts_rows = list(db.execute(pe_timesheet_query(pe_id, pe.project_id, pe.employee_id)).scalars().all())

    # Cascade draft / rejected sheets; then purge remaining approved (invoices gone).
    cascade_pe_draft_timesheets(db, pe_id, pe.project_id, pe.employee_id)
    remaining = list(db.execute(pe_timesheet_query(pe_id, pe.project_id, pe.employee_id)).scalars().all())
    approved_left = [t for t in remaining if (
        t.status.value if hasattr(t.status, "value") else str(t.status)
    ) == TimesheetStatus.APPROVED.value]
    # After invoices cascaded, approved sheets are safe to purge for cleanup.
    for ts in approved_left:
        purge_timesheet(db, ts)

    approved_leave = db.execute(
        select(func.count()).select_from(LeaveApplication).where(
            LeaveApplication.project_employee_id == pe_id,
            LeaveApplication.status == "Approved",
        )
    ).scalar() or 0
    if approved_leave:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot delete: {approved_leave} approved leave application(s) exist. "
                "Cancel or remove them first."
            ),
        )
    for app in db.execute(
        select(LeaveApplication).where(LeaveApplication.project_employee_id == pe_id)
    ).scalars().all():
        app.project_employee_id = None
    db.delete(pe)
    commit_or_conflict(
        db,
        "Cannot delete: project employee is still referenced by other records.",
    )
    return envelope(data={"id": pe_id}, message="Project employee deleted")


@router.put("/employees/{pe_id}/leave/{leave_id}")
def update_pe_leave_detail(
    pe_id: int,
    leave_id: int,
    body: ProjectEmployeeLeaveDetailUpdate,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(gated_write("project-employees", "HR", "Sales_Head")),
):
    get_pe_or_404(db, pe_id)
    row = db.get(ProjectEmployeeLeaveDetail, leave_id)
    if not row or row.project_employee_id != pe_id:
        raise HTTPException(status_code=404, detail="Leave detail not found")
    for field, value in body.model_dump(exclude_unset=True).items():
        setattr(row, field, value)
    db.commit()
    db.refresh(row)
    policy = (
        db.get(CustomerLeavePolicy, row.customer_leave_policy_id)
        if row.customer_leave_policy_id else None
    )
    return envelope(
        data=leave_detail_out(row, policy=policy),
        message="Leave detail updated",
    )

@router.post("/employees/{pe_id}/leave/{leave_id}/carry-forward")
def set_pe_leave_carry_forward(
    pe_id: int,
    leave_id: int,
    body: ProjectEmployeeCarryForwardIn,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(gated_write("project-employees", "HR", "Sales_Head")),
):
    """Previous-year carry-forward for one PE leave row (15 Sep 2026).

    Books the figure as a Carry_Forward ledger event and moves the balance;
    re-posting the same year replaces the earlier figure (delta only)."""
    from services.project_employees import set_pe_carry_forward

    pe = get_pe_or_404(db, pe_id)
    row = db.get(ProjectEmployeeLeaveDetail, leave_id)
    if not row or row.project_employee_id != pe_id:
        raise HTTPException(status_code=404, detail="Leave detail not found")
    if body.from_year >= date.today().year:
        raise HTTPException(status_code=400, detail="Carry forward must come from a previous year")
    result = set_pe_carry_forward(db, pe, row, from_year=body.from_year, days=body.days,
                                  note=body.note, actor=getattr(user, "username", None))
    db.commit()
    db.refresh(row)
    policy = (db.get(CustomerLeavePolicy, row.customer_leave_policy_id)
              if row.customer_leave_policy_id else None)
    msg = (f"Carry forward from {body.from_year} set to {float(body.days):g} day(s)"
           if result["changed"] else "Carry forward unchanged")
    return envelope(data={**leave_detail_out(row, policy=policy), "carry_forward": result}, message=msg)


@router.put("/employees/{pe_id}/billing-unit")
def set_pe_billing_unit_endpoint(
    pe_id: int,
    body: ProjectEmployeeBillingUnitIn,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(write_rates),
):
    """Correct WHAT the rates are priced per — Hour / Day / Month / Year.

    Once saved, the unit had no editor anywhere (the Map Employee form defaulted
    to Month and every later screen only edited the amount), so an hourly rate
    saved as monthly could only be fixed in the database. Relabels the whole
    rate history and re-freezes approved sheets that are not invoiced yet."""
    pe = get_pe_or_404(db, pe_id)
    moved = _apply_commercial_changes(db, pe, {"billing_unit": body.billing_unit}, user.id)
    db.commit()
    db.refresh(pe)
    unit = getattr(pe.billing_unit, "value", pe.billing_unit)
    msg = f"Billing unit set to {unit}"
    if moved:
        msg += "; recalculated " + ", ".join(
            f"{m['month']} ({m['sub_total_before']:,.2f} → {m['sub_total_after']:,.2f})" for m in moved)
    return envelope(data={**project_employee_detail_out(db, pe), "recalculated": moved}, message=msg)


@router.get("/employees/{pe_id}/rates")
def list_pe_rates(
    pe_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(read_pe),
):
    get_pe_or_404(db, pe_id)
    rows = db.execute(
        select(ProjectEmployeeRate)
        .where(ProjectEmployeeRate.project_employee_id == pe_id)
        .order_by(ProjectEmployeeRate.effective_from.desc(), ProjectEmployeeRate.id.desc())
    ).scalars().all()
    return envelope(data=[rate_out(r) for r in rows])


@router.post("/employees/{pe_id}/rates")
def create_pe_rate(
    pe_id: int,
    body: ProjectEmployeeRateIn,
    db: Session = Depends(get_crm_db),
    # RMG added: they own invoice generation, and the Add Rate button on the
    # PO selection panel must work for the person raising the invoice.
    user: CurrentUser = Depends(write_rates),
):
    pe = get_pe_or_404(db, pe_id)
    if body.is_current_rate:
        clear_other_current_rates(db, pe.id)
    row = ProjectEmployeeRate(
        project_employee_id=pe.id,
        effective_from=body.effective_from,
        rate=body.rate,
        billing_unit=body.billing_unit or pe.billing_unit,
        is_current_rate=body.is_current_rate,
    )
    db.add(row)
    db.flush()
    if row.is_current_rate:
        sync_pe_billing_from_current_rate(pe, row)
    db.commit()
    db.refresh(row)
    return envelope(data=rate_out(row), message="Rate added")


@router.put("/employees/{pe_id}/rates/{rate_id}")
def update_pe_rate(
    pe_id: int,
    rate_id: int,
    body: ProjectEmployeeRateUpdate,
    db: Session = Depends(get_crm_db),
    # RMG added for the same reason as create_pe_rate (Edit Rate on PO panel).
    user: CurrentUser = Depends(write_rates),
):
    pe = get_pe_or_404(db, pe_id)
    row = db.get(ProjectEmployeeRate, rate_id)
    if not row or row.project_employee_id != pe_id:
        raise HTTPException(status_code=404, detail="Rate not found")
    changes = body.model_dump(exclude_unset=True)
    make_current = changes.pop("is_current_rate", None)
    for field, value in changes.items():
        setattr(row, field, value)
    if make_current is True:
        clear_other_current_rates(db, pe.id, keep_id=row.id)
        row.is_current_rate = True
        sync_pe_billing_from_current_rate(pe, row)
    elif make_current is False:
        row.is_current_rate = False
    elif row.is_current_rate:
        sync_pe_billing_from_current_rate(pe, row)
    db.commit()
    db.refresh(row)
    return envelope(data=rate_out(row), message="Rate updated")


@router.delete("/employees/{pe_id}/rates/{rate_id}")
def delete_pe_rate(
    pe_id: int,
    rate_id: int,
    db: Session = Depends(get_crm_db),
    # RMG matches create/update: whoever manages rates from the invoice flow
    # must be able to remove a wrong row too.
    user: CurrentUser = Depends(write_rates),
):
    pe = get_pe_or_404(db, pe_id)
    row = db.get(ProjectEmployeeRate, rate_id)
    if not row or row.project_employee_id != pe_id:
        raise HTTPException(status_code=404, detail="Rate not found")
    was_current = row.is_current_rate
    db.delete(row)
    db.flush()
    if was_current:
        replacement = db.execute(
            select(ProjectEmployeeRate)
            .where(ProjectEmployeeRate.project_employee_id == pe.id)
            .order_by(ProjectEmployeeRate.effective_from.desc())
        ).scalars().first()
        if replacement:
            replacement.is_current_rate = True
            sync_pe_billing_from_current_rate(pe, replacement)
    db.commit()
    return envelope(message="Rate deleted")


@router.get("/{project_id}")
def get_project(
    project_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(read_projects),
):
    project = get_project_or_404(db, project_id)
    return envelope(data=project_detail_out(db, project))


@router.get("/{project_id}/history")
def get_project_history(
    project_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(read_projects),
):
    """Project 360°: aggregated read-only history/health view of one project."""
    project = get_project_or_404(db, project_id)
    return envelope(data=project_history(db, project))


def _guard_currency_change(db: Session, project: Project, changes: dict) -> None:
    """A project's currency may change only while nothing was invoiced on it and
    no PO of the old currency is allocated to it (5 Dec 2026, 0174)."""
    new = (changes.get("currency") or "INR").upper()
    changes["currency"] = new
    if new == (project.currency or "INR"):
        return
    from models.finance import Invoice, POProjectAllocation, PurchaseOrder
    n = db.execute(select(func.count()).select_from(Invoice)
                   .where(Invoice.project_id == project.id)).scalar() or 0
    if n:
        raise HTTPException(status_code=409, detail=(
            f"The project's currency cannot change — {n} invoice(s) were raised on it in "
            f"{project.currency or 'INR'}"))
    other = db.execute(
        select(PurchaseOrder.po_number)
        .join(POProjectAllocation, POProjectAllocation.po_id == PurchaseOrder.id)
        .where(POProjectAllocation.project_id == project.id, PurchaseOrder.currency != new)
    ).scalars().first()
    if other:
        raise HTTPException(status_code=409, detail=(
            f"PO {other} on this project is in {project.currency or 'INR'} — remove it from the "
            "project first, or keep the project's currency"))


def _guard_status_change(db: Session, project: Project, changes: dict) -> None:
    """Status edits must not side-step the close flow (25 Sep 2026).

    * → Completed while people are still on the project: refused — only
      "Close project" knows the last working day and moves them to the bench.
    * Completed → Active/On_Hold: the project reopens and forgets its closure;
      the people who left are NOT put back (re-assign them deliberately).
    """
    from services.project_closure import _open_assignments, reopen_fields

    if "status" not in changes or changes["status"] is None:
        return
    new = getattr(changes["status"], "value", changes["status"])
    old = getattr(project.status, "value", project.status)
    if new == old:
        return
    if new == ProjectStatus.COMPLETED.value:
        if _open_assignments(db, project.id):
            raise HTTPException(
                status_code=400,
                detail="People are still working on this project. Use Close project to set the "
                       "last working day — they move to the bench after it.")
        if project.closed_at is None:
            project.closed_at = datetime.now(timezone.utc)
    elif old == ProjectStatus.COMPLETED.value:
        reopen_fields(project)


@router.put("/{project_id}")
def update_project(
    project_id: int,
    body: ProjectUpdate,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(write_projects),
):
    project = get_project_or_404(db, project_id)
    changes = body.model_dump(exclude_unset=True)
    # Field-level template enforcement — the API twin of the greyed inputs.
    from services.access_templates import reject_view_only_fields
    reject_view_only_fields(db, user.id, set(user.roles), 'projects', changes, {"name": "name", "customer_id": "customer_id", "branch_id": "branch_id",
        "status": "status", "billing_frequency": "billing_frequency",
        "billing_cycle_start_day": "billing_cycle_start_day",
        "billing_cycle_end_day": "billing_cycle_end_day",
        "recurring_billing": "recurring_billing",
        "week_off_billable": "billability", "holidays_billable": "billability",
        "leave_billable": "billability", "comp_off_billable": "billability",
        "hours_required_half_day": "thresholds", "hours_required_full_day": "thresholds",
        "max_billable_hours_day": "caps", "max_billable_hours_month": "caps"})

    validate_project_refs(db, changes.get("opportunity_id"), changes.get("customer_id"))
    if "branch_id" in changes and changes["branch_id"] is not None:
        from models import CustomerBranch
        cust_id = changes.get("customer_id", project.customer_id)
        branch_row = db.get(CustomerBranch, changes["branch_id"])
        if branch_row is None or branch_row.customer_id != cust_id:
            raise HTTPException(status_code=400, detail="Branch not found for this customer")
    # Guard hour threshold ordering when both (or one + existing) are present.
    half = changes.get("hours_required_half_day", project.hours_required_half_day)
    full = changes.get("hours_required_full_day", project.hours_required_full_day)
    if half is not None and full is not None and Decimal(str(half)) > Decimal(str(full)):
        raise HTTPException(
            status_code=400,
            detail="hours_required_half_day cannot exceed hours_required_full_day",
        )
    _guard_status_change(db, project, changes)
    if "currency" in changes:
        _guard_currency_change(db, project, changes)
    for field, value in changes.items():
        setattr(project, field, value)
    # If opportunity changed and branch_id was not explicitly set, adopt opp.branch_id
    # only when same-customer. Never clear an existing non-null project.branch_id
    # when the new opportunity points at a foreign/missing branch.
    if "opportunity_id" in changes and "branch_id" not in changes:
        from models import Opportunity
        opp = db.get(Opportunity, project.opportunity_id) if project.opportunity_id else None
        if opp is not None and opp.branch_id is not None:
            opp_branch = db.get(CustomerBranch, opp.branch_id)
            if opp_branch is not None and opp_branch.customer_id == project.customer_id:
                project.branch_id = opp.branch_id
            # else: keep existing project.branch_id (do not null it)
    db.commit()
    # A branch / customer change moves the leave chain too (12 Oct 2026).
    if {"branch_id", "customer_id", "opportunity_id"} & set(changes):
        _reapply_team_leave(db, project.id)
    db.refresh(project)
    return envelope(data=project_out(project), message="Project updated")


@router.delete("/{project_id}")
def delete_project(
    project_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(write_projects),
):
    """Hard-delete a project.

    Cascades team assignments, timesheets, and deletable invoices (+ unpaid TDS).
    Approved leave apps still block. Invoices with payments / credit notes 409
    with invoice numbers.
    """
    from models import (
        EmployeeProjectHistory, LeaveApplication, POProjectAllocation, TimesheetEntry,
    )
    from services.crm_common import commit_or_conflict
    from services.crm_delete import (
        cascade_delete_invoices,
        cascade_project_timesheets,
        invoices_for_project,
        purge_timesheet,
    )

    project = get_project_or_404(db, project_id)
    approved_leave = db.execute(
        select(func.count()).select_from(LeaveApplication).where(
            LeaveApplication.project_id == project_id,
            LeaveApplication.status == "Approved",
        )
    ).scalar() or 0
    if approved_leave:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot delete: {approved_leave} approved leave application(s) exist. "
                "Remove them first."
            ),
        )

    # Cascade deletable invoices first (payments / CNs block with numbers).
    invs = invoices_for_project(db, project_id)
    if invs:
        cascade_delete_invoices(db, invs)
        db.flush()

    # Draft sheets, then any remaining (approved) after invoices are gone.
    cascade_project_timesheets(db, project_id, include_approved=False)
    for ts in db.execute(
        select(Timesheet).where(Timesheet.project_id == project_id)
    ).scalars().all():
        purge_timesheet(db, ts)

    # HR project history has no cascade — drop with the project.
    for hist in db.execute(
        select(EmployeeProjectHistory).where(EmployeeProjectHistory.project_id == project_id)
    ).scalars().all():
        db.delete(hist)
    # Soft-clear leave apps that still point at this project (non-Approved only).
    for app in db.execute(
        select(LeaveApplication).where(LeaveApplication.project_id == project_id)
    ).scalars().all():
        app.project_id = None
        app.project_employee_id = None
    # Split-billing entries on *other* timesheets may still reference this project.
    for entry in db.execute(
        select(TimesheetEntry).where(TimesheetEntry.entry_project_id == project_id)
    ).scalars().all():
        entry.entry_project_id = None
    # Purge all PE rows (active + inactive) after finance/timesheet cascade.
    for pe in db.execute(
        select(ProjectEmployee).where(ProjectEmployee.project_id == project_id)
    ).scalars().all():
        for app in db.execute(
            select(LeaveApplication).where(LeaveApplication.project_employee_id == pe.id)
        ).scalars().all():
            app.project_employee_id = None
        db.delete(pe)
    # Drop PO allocations that only reference this project (non-financial orphan).
    allocs = db.execute(
        select(POProjectAllocation).where(POProjectAllocation.project_id == project_id)
    ).scalars().all()
    for a in allocs:
        db.delete(a)
    db.delete(project)
    commit_or_conflict(
        db,
        "Cannot delete: project is still referenced by other records. Remove dependencies first.",
    )
    return envelope(data={"id": project_id}, message="Project deleted")


# ---------------------------------------------------------------- leave policies (project-scoped)

@router.get("/{project_id}/leave-policies")
def list_project_leave_policies(
    project_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(read_projects),
):
    get_project_or_404(db, project_id)
    pols = db.execute(
        select(ProjectLeavePolicy)
        .where(ProjectLeavePolicy.project_id == project_id,
               ProjectLeavePolicy.is_active.is_(True))
        .order_by(ProjectLeavePolicy.id)
    ).scalars().all()
    return envelope(
        data=[project_leave_policy_out(db, p) for p in pols],
        message="Project leave policies",
    )


@router.post("/{project_id}/leave-policies")
def create_project_leave_policy(
    project_id: int,
    body: ProjectLeavePolicyCreate,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(write_projects),
):
    get_project_or_404(db, project_id)
    if db.get(LeavePolicyType, body.leave_type_id) is None:
        raise HTTPException(status_code=400, detail="Leave policy type not found")
    dup = db.execute(
        select(ProjectLeavePolicy).where(
            ProjectLeavePolicy.project_id == project_id,
            ProjectLeavePolicy.leave_type_id == body.leave_type_id,
        ).limit(1)
    ).scalars().first()
    data = apply_leave_expire_timing_consistency(body.model_dump())
    if dup is not None:
        if not dup.is_active:
            # Reactivate soft-deleted row with new values
            for field, value in data.items():
                setattr(dup, field, value)
            dup.is_active = True
            db.commit()
            _reapply_team_leave(db, project_id)
            db.refresh(dup)
            return envelope(data=project_leave_policy_out(db, dup),
                            message="Leave policy reactivated")
        raise HTTPException(
            status_code=409,
            detail="A leave policy for this project/leave type already exists",
        )
    policy = ProjectLeavePolicy(project_id=project_id, **data)
    db.add(policy)
    db.commit()
    _reapply_team_leave(db, project_id)
    db.refresh(policy)
    return envelope(data=project_leave_policy_out(db, policy), message="Leave policy created")


@router.put("/{project_id}/leave-policies/{policy_id}")
def update_project_leave_policy(
    project_id: int,
    policy_id: int,
    body: ProjectLeavePolicyUpdate,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(write_projects),
):
    """Nested alias — prefer PUT /api/projects/leave-policies/{id}."""
    get_project_or_404(db, project_id)
    policy = db.get(ProjectLeavePolicy, policy_id)
    if policy is None or policy.project_id != project_id:
        raise HTTPException(status_code=404, detail="Leave policy not found for this project")
    policy = _apply_leave_policy_update(db, policy, body)
    return envelope(data=project_leave_policy_out(db, policy), message="Leave policy updated")


@router.delete("/{project_id}/leave-policies/{policy_id}")
def delete_project_leave_policy(
    project_id: int,
    policy_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(write_projects),
):
    """Nested alias — prefer DELETE /api/projects/leave-policies/{id}."""
    get_project_or_404(db, project_id)
    policy = db.get(ProjectLeavePolicy, policy_id)
    if policy is None or policy.project_id != project_id:
        raise HTTPException(status_code=404, detail="Leave policy not found for this project")
    policy.is_active = False
    db.commit()
    _reapply_team_leave(db, policy.project_id)
    return envelope(data=project_leave_policy_out(db, policy), message="Leave policy deactivated")


# ---------------------------------------------------------------- close


def _guard_assignment_against_closure(project: Project, onboarding: date | None) -> None:
    """Nobody joins a closed project, or starts after its last working day."""
    from services.project_closure import STATE_CLOSED, closure_state

    if closure_state(project) == STATE_CLOSED:
        raise HTTPException(status_code=409,
                            detail="This project is closed. Reopen it before assigning people.")
    if project.end_date and onboarding and onboarding > project.end_date:
        raise HTTPException(
            status_code=400,
            detail=f"This project's last working day is {project.end_date:%d %b %Y}; "
                   "the onboarding date cannot be after it.")


@router.get("/{project_id}/close-preview")
def close_project_preview(
    project_id: int,
    end_date: date,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(read_projects),
):
    """Who rolls off, and on which day, if the project closed on `end_date`."""
    from services.project_closure import closure_out, team_preview

    project = get_project_or_404(db, project_id)
    return envelope(data={"closure": closure_out(project),
                          "end_date": end_date.isoformat(),
                          "team": team_preview(db, project, end_date)})


@router.post("/{project_id}/close")
def close_project(
    project_id: int,
    body: ProjectCloseIn,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(close_projects),
):
    """Set the last working day. A day already gone closes at once; a future day
    is scheduled and the daily job moves the team to the bench after it."""
    from services.project_closure import (
        ClosureConflict, ClosureError, Released, notify_closed, notify_scheduled,
        schedule_project_close,
    )

    project = get_project_or_404(db, project_id)
    try:
        result = schedule_project_close(db, project, end_date=body.end_date, reason=body.reason,
                                        user_id=user.id)
    except ClosureConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ClosureError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if result["state"] == "closed":
        released = [Released(r["pe_id"], r["employee_id"], r["name"], date.fromisoformat(r["exit_date"]))
                    for r in result["released"]]
        notify_closed(db, project, released, actor_id=user.id)
        message = f"Project closed — {len(released)} moved to the bench"
    else:
        notify_scheduled(db, project, result["team"], actor_id=user.id)
        message = f"Project closes after {body.end_date:%d %b %Y}"
    db.commit()
    db.refresh(project)
    return envelope(data={**result, "project": project_out(project)}, message=message)


@router.delete("/{project_id}/close")
def cancel_project_close_endpoint(
    project_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(close_projects),
):
    """Withdraw a SCHEDULED close; every exit date it capped is restored."""
    from services.project_closure import ClosureConflict, cancel_project_close

    project = get_project_or_404(db, project_id)
    try:
        restored = cancel_project_close(db, project)
    except ClosureConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    db.commit()
    db.refresh(project)
    return envelope(data={"project": project_out(project), "exits_restored": restored},
                    message="Scheduled close cancelled")


class EndDateIn(BaseModel):
    """Move a project's last working day (24 Nov 2026)."""
    end_date: date
    reason: str = Field(min_length=1, max_length=1000)


@router.get("/{project_id}/end-date-preview")
def end_date_preview(
    project_id: int,
    end_date: date,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(read_projects),
):
    """Who moves, which Draft timesheets appear, or what blocks it — before saving."""
    from services.project_end_date import preview

    project = get_project_or_404(db, project_id)
    return envelope(data=preview(db, project, end_date))


@router.put("/{project_id}/end-date")
def change_end_date_endpoint(
    project_id: int,
    body: EndDateIn,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(close_projects),
):
    """Change the last working day of a closed / closing project. A later day
    brings the team back (when it is still to come) and opens Draft timesheets
    for the new months; an earlier day caps the team and removes untouched
    sheets after it."""
    from services.project_closure import ClosureConflict, ClosureError
    from services.project_end_date import change_end_date

    project = get_project_or_404(db, project_id)
    try:
        result = change_end_date(db, project, new_end=body.end_date, reason=body.reason, user=user)
    except ClosureConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ClosureError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    db.commit()
    db.refresh(project)
    parts = [f"Last working day moved to {body.end_date:%d %b %Y}"]
    if result["back_on_project"]:
        parts.append(f"{len(result['back_on_project'])} back on the project")
    if result["draft_created"]:
        parts.append(f"{len(result['draft_created'])} Draft timesheet(s) created")
    if result["draft_filled"]:
        parts.append(f"days added to {len(result['draft_filled'])} Draft timesheet(s)")
    if result["sheets_removed"]:
        parts.append(f"{result['sheets_removed']} untouched timesheet(s) removed")
    return envelope(data={**result, "project": project_out(project)}, message=" · ".join(parts))


class StartDateIn(BaseModel):
    """Move a project's start date — its team's onboarding (24 Nov 2026)."""
    start_date: date
    pe_ids: list[int] | None = Field(default=None, max_length=500)
    reason: str | None = Field(default=None, max_length=1000)


def _pe_id_list(raw: str | None) -> list[int] | None:
    if raw is None or raw.strip() == "":
        return None
    try:
        return [int(x) for x in raw.split(",") if x.strip()]
    except ValueError:
        raise HTTPException(status_code=400, detail="pe_ids must be a list of numbers")


@router.get("/{project_id}/start-date")
def start_date_preview(
    project_id: int,
    start_date: date | None = None,
    pe_ids: str | None = None,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(read_projects),
):
    """The project's start (its team's earliest onboarding) and the team; with
    `start_date`, what moving it would do — Draft timesheets, removals, blocks."""
    from services.project_start_date import preview

    project = get_project_or_404(db, project_id)
    return envelope(data=preview(db, project, start_date, _pe_id_list(pe_ids)))


@router.put("/{project_id}/start-date")
def change_start_date_endpoint(
    project_id: int,
    body: StartDateIn,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(write_projects),
):
    """Move the start date: the chosen people's onboarding (and billing date /
    first rate / history) move to it; an earlier start opens Draft timesheets
    from that month, a later one removes untouched sheets before it."""
    from services.project_start_date import StartDateConflict, StartDateError, change_start_date

    project = get_project_or_404(db, project_id)
    try:
        result = change_start_date(db, project, new_start=body.start_date, pe_ids=body.pe_ids,
                                   reason=body.reason, user=user)
    except StartDateConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except StartDateError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    db.commit()
    # Leave credit for the months now on the project (idempotent per month).
    if result["draft_created"] or result["draft_filled"]:
        for pe in db.execute(select(ProjectEmployee).where(ProjectEmployee.project_id == project.id)).scalars():
            if pe.onboarding_date == body.start_date:
                try:
                    backfill_pe_leave_credit_from_onboarding(db, pe)
                except Exception:  # noqa: BLE001 — the date change is saved; leave catches up on sync
                    db.rollback()
                    logging.getLogger(__name__).warning("leave backfill after start-date change failed pe=%s", pe.id, exc_info=True)
    parts = [f"Start date moved to {body.start_date:%d %b %Y}"]
    if result["draft_created"]:
        parts.append(f"{len(result['draft_created'])} Draft timesheet(s) created")
    if result["draft_filled"]:
        parts.append(f"days added to {len(result['draft_filled'])} Draft timesheet(s)")
    if result["sheets_removed"]:
        parts.append(f"{len(result['sheets_removed'])} untouched timesheet(s) removed")
    if result["before_window"]:
        parts.append(f"no timesheet before the data start ({', '.join(result['before_window'])})")
    return envelope(data=result, message=" · ".join(parts))


class TeamReleaseIn(BaseModel):
    """One release / extension date for several people of a project (4 Nov 2026)."""
    kind: str = Field(default="release", pattern="^(release|extension)$")
    release_date: date
    pe_ids: list[int] = Field(min_length=1, max_length=500)
    informed_on: date | None = None
    note: str | None = Field(default=None, max_length=1000)


@router.post("/{project_id}/release")
def set_team_release(
    project_id: int,
    body: TeamReleaseIn,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(_release_gate()),
):
    """Record the customer's release (or extension) for several people at once.
    Each person is checked on their own (onboarding date, extension after the
    current date); one refusal never blocks the others — it is named in `skipped`."""
    from services.pe_release import set_release

    project = get_project_or_404(db, project_id)
    ids = list(dict.fromkeys(int(i) for i in body.pe_ids))
    rows = db.execute(
        select(ProjectEmployee).where(ProjectEmployee.id.in_(ids),
                                      ProjectEmployee.project_id == project.id)
    ).scalars().all()
    by_id = {pe.id: pe for pe in rows}
    saved, skipped = [], []
    for pe_id in ids:
        pe = by_id.get(pe_id)
        if pe is None:
            skipped.append({"pe_id": pe_id, "reason": "Not on this project"})
            continue
        try:
            with db.begin_nested():
                set_release(db, pe, body.release_date, body.kind, body.informed_on, body.note, user)
            saved.append(pe_id)
        except HTTPException as exc:
            skipped.append({"pe_id": pe_id, "reason": str(exc.detail)})
    if not saved:
        db.rollback()
        reason = skipped[0]["reason"] if skipped else "Nobody was picked"
        raise HTTPException(status_code=400, detail=f"Nothing was saved — {reason}")
    db.commit()
    word = "Extension" if body.kind == "extension" else "Release date"
    msg = f"{word} {body.release_date:%d %b %Y} saved for {len(saved)}"
    if skipped:
        msg += f" · {len(skipped)} skipped"
    return envelope(data={"saved": saved, "skipped": skipped}, message=msg)


# ---------------------------------------------------------------- team

@router.post("/{project_id}/employees")
def add_project_employee(
    project_id: int,
    body: ProjectEmployeeIn,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(write_pe),
):
    project = get_project_or_404(db, project_id)
    employee = db.get(Employee, body.employee_id)
    if not employee:
        raise HTTPException(status_code=400, detail="Employee not found")
    _guard_assignment_against_closure(project, body.onboarding_date)
    existing = db.execute(
        select(ProjectEmployee).where(
            ProjectEmployee.project_id == project.id,
            ProjectEmployee.employee_id == body.employee_id,
        )
    ).scalars().first()
    if existing and existing.is_active:
        raise HTTPException(status_code=409, detail="Employee is already assigned to this project")
    if existing:
        # Re-activate the previous (deactivated) assignment with the new terms.
        existing.onboarding_date = body.onboarding_date
        existing.experience_years = body.experience_years
        existing.project_experience_years = body.project_experience_years
        existing.work_mode = body.work_mode
        existing.billing_rate = body.billing_rate
        existing.billing_unit = body.billing_unit
        existing.is_active = True
        existing.is_exit = body.is_exit
        existing.exit_date = body.exit_date
        existing.billing_date = body.billing_date
        existing.settlement_pending = False
        pe = existing
    else:
        pe = ProjectEmployee(
            project_id=project.id,
            employee_id=body.employee_id,
            onboarding_date=body.onboarding_date,
            experience_years=body.experience_years,
            project_experience_years=body.project_experience_years,
            work_mode=body.work_mode,
            billing_rate=body.billing_rate,
            billing_unit=body.billing_unit,
            is_active=True,
            is_exit=body.is_exit,
            exit_date=body.exit_date,
            billing_date=body.billing_date,
            settlement_pending=False,
        )
        db.add(pe)
    db.flush()
    if body.rates:
        # The wizard's Commercial Details ARE the rate history; billing_rate is
        # re-derived from whichever row is in force today.
        apply_rate_rows(db, pe, body.rates)
    else:
        ensure_initial_rate(db, pe)
    seed_leave_details_from_customer_policy(db, pe, project)
    add_history_entry(db, project.id, employee, body.onboarding_date)
    db.commit()
    # A back-dated onboarding (11 Sep 2026) credits the months already gone by
    # right away instead of waiting for the nightly repair job.
    try:
        backfill_pe_leave_credit_from_onboarding(db, pe)
    except Exception:
        db.rollback()
    db.refresh(pe)
    return envelope(data=project_employee_out(pe, employee), message="Employee assigned to project")


@router.put("/{project_id}/employees/{pe_id}")
def update_project_employee(
    project_id: int,
    pe_id: int,
    body: ProjectEmployeeUpdate,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(write_pe),
):
    get_project_or_404(db, project_id)
    pe = db.get(ProjectEmployee, pe_id)
    if not pe or pe.project_id != project_id:
        raise HTTPException(status_code=404, detail="Project employee not found")
    changes = body.model_dump(exclude_unset=True)
    deactivating = pe.is_active and changes.get("is_active") is False
    commercial = {k: changes.pop(k) for k in ("billing_rate", "billing_unit") if k in changes}
    for field, value in changes.items():
        setattr(pe, field, value)
    if deactivating:
        history = open_history_row(db, project_id, pe.employee_id)
        if history:
            history.end_date = date.today()
    _apply_commercial_changes(db, pe, commercial, user.id)
    db.commit()
    db.refresh(pe)
    return envelope(data=project_employee_out(pe), message="Project employee updated")


class ChangeEmployeeIn(BaseModel):
    employee_id: int
    reason: str = Field(default="", max_length=500)


@router.post("/{project_id}/employees/{pe_id}/change-employee")
def change_project_employee_person(
    project_id: int,
    pe_id: int,
    body: ChangeEmployeeIn,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(write_pe),
):
    """Put another employee on this assignment (5 Dec 2026) — a mistaken mapping
    corrected while nothing was billed or approved for the person on it."""
    from services.project_employee_swap import change_employee
    get_project_or_404(db, project_id)
    pe = db.get(ProjectEmployee, pe_id)
    if not pe or pe.project_id != project_id:
        raise HTTPException(status_code=404, detail="Project employee not found")
    result = change_employee(db, pe, body.employee_id, body.reason)
    db.commit()
    db.refresh(pe)
    msg = f"{result['old_name']} replaced by {result['name']} on this project"
    if result["timesheets_moved"]:
        msg += f" · {result['timesheets_moved']} draft timesheet(s) moved"
    return envelope(data={**project_employee_out(pe), "change": result}, message=msg)


# ---------------------------------------------------------------- timesheets

def _coverage_today() -> date:
    """Seam for tests to freeze 'today' without patching the module's `date`
    (FastAPI resolves `date | None` annotations lazily, so a MagicMock there
    breaks route building)."""
    return date.today()


def _due_timesheet_rows(
    db: Session,
    project_id: int,
    existing: set[tuple[int, int, int]],
    employee_id: int | None,
) -> list[dict]:
    """Placeholder rows for every month a PE SHOULD have a timesheet but none
    exists — from onboarding month through the current month (or exit month).

    An onboarded employee with no sheet used to be invisible on this tab: the
    list showed what was filed, never what was missing, so "January exists"
    read as "everything is fine" even in June. Coverage is derived from the
    project-employee mapping, not from the sheets, so a month that was never
    created still shows — as `status: "Due"` with no id.
    """
    from services.billing_rules import owed_months

    today = _coverage_today()
    project = db.get(Project, project_id)
    pes = db.execute(
        select(ProjectEmployee).where(ProjectEmployee.project_id == project_id)
    ).scalars().all()

    rows: list[dict] = []
    seen: set[tuple[int, int, int]] = set()
    for pe in pes:
        if employee_id is not None and pe.employee_id != employee_id:
            continue
        if pe.onboarding_date is None:
            continue
        # 23 Oct 2026 (user report): owed from the data start month (Settings ▸
        # Billing) through the EARLIER of the person's exit date and the project's
        # last working day — a project closed on 30 Apr owes no May sheet.
        for y, m in owed_months(pe, project, today, start=pe.onboarding_date):
            key = (pe.employee_id, y, m)
            if key not in existing and key not in seen:
                seen.add(key)
                rows.append({
                    "id": None,
                    "project_id": project_id,
                    "employee_id": pe.employee_id,
                    "project_employee_id": pe.id,
                    "month": m,
                    "year": y,
                    "status": "Due",
                    "status_label": "Due — not created",
                    "rejection_reason": None,
                    "submitted_at": None,
                    "approved_by": None,
                    "approved_at": None,
                })
    return rows


@router.get("/{project_id}/timesheets")
def project_timesheets(
    project_id: int,
    month: int | None = None,
    year: int | None = None,
    status: str | None = None,
    employee_id: int | None = None,
    include_missing: bool = False,
    all_history: bool = False,
    params: PageParams = Depends(page_params),
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(gated_read("timesheets", "HR", "Finance", "Sales_Head")),
):
    from services.billing_rules import work_month_clause

    get_project_or_404(db, project_id)
    stmt = select(Timesheet).where(Timesheet.project_id == project_id).order_by(Timesheet.id.desc())
    if not all_history:
        stmt = stmt.where(work_month_clause(Timesheet.year, Timesheet.month))
    if month is not None:
        stmt = stmt.where(Timesheet.month == month)
    if year is not None:
        stmt = stmt.where(Timesheet.year == year)
    if employee_id is not None:
        # One person's full timesheet history on this project — the review
        # flow is per-employee, not per-page-of-everyone.
        stmt = stmt.where(Timesheet.employee_id == employee_id)
    # "Due" is a synthetic status (a sheet that does not exist); every stored
    # status filters the real rows as before.
    due_only = status == "Due"
    if status and not due_only:
        try:
            stmt = stmt.where(Timesheet.status == TimesheetStatus(status))
        except ValueError:
            raise HTTPException(status_code=400, detail=f"Invalid status: {status}")

    if not (include_missing or due_only):
        items, meta = paginate(db, stmt, params.page, params.limit)
        return envelope(data=[timesheet_out(ts) for ts in items], meta=meta)

    # Coverage view: merge real sheets with Due placeholders, newest first.
    real = [] if due_only else [timesheet_out(ts) for ts in db.execute(stmt).scalars().all()]
    # The existence check must ignore the month/year filters, or a filtered
    # request would resurrect months that do have sheets.
    all_keys = {
        (ts.employee_id, ts.year, ts.month)
        for ts in db.execute(
            select(Timesheet).where(Timesheet.project_id == project_id)
        ).scalars().all()
    }
    due = _due_timesheet_rows(db, project_id, all_keys, employee_id)
    if month is not None:
        due = [r for r in due if r["month"] == month]
    if year is not None:
        due = [r for r in due if r["year"] == year]

    combined = sorted(real + due, key=lambda r: (r["year"], r["month"]), reverse=True)
    total = len(combined)
    start_i = (params.page - 1) * params.limit
    page_rows = combined[start_i:start_i + params.limit]
    pages = (total + params.limit - 1) // params.limit if params.limit else 1
    meta = {"page": params.page, "limit": params.limit, "total": total, "pages": pages}
    return envelope(data=page_rows, meta=meta)


# ---------------------------------------------------------------- communication matrix

@router.get("/{project_id}/communication-matrix")
def list_communication_matrix(
    project_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(read_projects),
):
    get_project_or_404(db, project_id)
    rows = db.execute(
        select(ProjectCommunicationMatrix)
        .where(ProjectCommunicationMatrix.project_id == project_id)
        .order_by(ProjectCommunicationMatrix.id)
    ).scalars().all()
    return envelope(data=[comm_entry_out(e) for e in rows])


@router.post("/{project_id}/communication-matrix")
def add_communication_entry(
    project_id: int,
    body: CommMatrixIn,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(write_pe),
):
    get_project_or_404(db, project_id)
    entry = ProjectCommunicationMatrix(
        project_id=project_id,
        name=body.name,
        role=body.role,
        responsible_person=body.responsible_person,
        email=body.email,
        phone=body.phone,
        type=body.type,
    )
    db.add(entry)
    db.commit()
    db.refresh(entry)
    return envelope(data=comm_entry_out(entry), message="Communication matrix entry added")


@router.delete("/{project_id}/communication-matrix/{entry_id}")
def delete_communication_entry(
    project_id: int,
    entry_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(write_pe),
):
    get_project_or_404(db, project_id)
    entry = db.get(ProjectCommunicationMatrix, entry_id)
    if not entry or entry.project_id != project_id:
        raise HTTPException(status_code=404, detail="Communication matrix entry not found")
    db.delete(entry)
    db.commit()
    return envelope(message="Communication matrix entry deleted")


@router.get("/employees/{pe_id}/invoices")
def get_project_employee_invoices(
    pe_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(read_pe),
):
    """Read-only invoice preview per timesheet period for one Project Employee
    mapping (billable days × rate / split rates, PO drawdown, linked invoice)."""
    from services.project_employees import invoice_rollups_for_pe
    pe = get_pe_or_404(db, pe_id)
    return envelope(data=invoice_rollups_for_pe(db, pe))
