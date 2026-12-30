"""HR module: employees, leave balances, project history.

Writes: HR (Admin implicit). Reads: HR + Finance + Sales_Head.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

import sqlalchemy as sa
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from crm_deps import (
    CurrentUser, PageParams, any_crm_role, gated_create, gated_read, gated_write, get_crm_db,
    page_params,
)
from models import (
    Designation,
    Employee,
    EmployeeEducation,
    EmployeeExperienceDetail,
    EmployeeLeaveBalance,
    EmployeeProjectHistory,
    LeavePolicyType,
    ProfileType,
    ProjectEmployee,
    Timesheet,
)
from schemas.common import envelope
from services.employee_separation import SEPARATION_FIELDS, apply_separation
from schemas.employees import (
    EmployeeCreate,
    EmployeeEducationCreate,
    EmployeeEducationUpdate,
    EmployeeExperienceCreate,
    EmployeeExperienceUpdate,
    EmployeeUpdate,
    LeaveBalanceUpsertItem,
)
from services.crm_common import paginate, save_upload
from services.employees import (
    employee_history,
    ensure_unique_email,
    ensure_unique_employee_code,
    get_education_or_404,
    get_employee_or_404,
    get_experience_or_404,
    leave_matrix,
    project_history_context,
    project_names,
    serialize_education,
    serialize_employee,
    serialize_experience,
    serialize_leave_balance,
    serialize_project_history,
    validate_candidate_profile,
    validate_department,
    validate_designation,
    validate_leave_type,
    validate_manager,
    validate_user_link,
)

router = APIRouter(prefix="/api/employees", tags=["CRM: Employees"])
# Flat routes for education/experience row operations (spec: /api/education/{id} ...).
subform_router = APIRouter(prefix="/api", tags=["CRM: Employees"])

EMP_WRITE = gated_write("employees", "HR")
EMP_CREATE = gated_create("employees", "HR")
# Read floor includes Sales & RMG so the Access Template can grant them the
# Employees tab (Admin/CEO always pass). Without them here the role check
# rejects the tab before the template is consulted (sidebar shows, data 403s).
# Writes stay HR-only.
EMP_READ = gated_read("employees", "HR", "Finance", "Sales_Head", "Sales", "RMG")


# ===========================================================================
# Employees CRUD
# ===========================================================================

@router.post("")
def create_employee(body: EmployeeCreate, db: Session = Depends(get_crm_db),
                    user: CurrentUser = Depends(EMP_CREATE)):
    ensure_unique_email(db, body.email)
    validate_user_link(db, body.user_id)
    validate_department(db, body.department_id)
    validate_designation(db, body.designation_id)
    validate_manager(db, body.reporting_manager_id, "reporting_manager_id")
    validate_manager(db, body.reporting_hr_id, "reporting_hr_id")
    if body.employee_code:
        ensure_unique_employee_code(db, body.employee_code)
    validate_candidate_profile(db, body.candidate_profile_id)

    emp = Employee(**body.model_dump())
    db.add(emp)
    db.commit()
    db.refresh(emp)
    return envelope(serialize_employee(emp, db, detail=True), "Employee created")


#: Orderings the list offers. `date_of_joining` stays the DEFAULT so the list
#: does not change under anyone who already knows it.
#:
#: `recently_updated` exists because DOJ cannot answer "who changed just now"
#: (22 Sep 2026): an internal employee who joined Karnex in 2022 and was placed
#: with a customer today still sorts by 2022 and lands near the bottom — which
#: is what the user noticed after the Joined sync.
_EMPLOYEE_SORTS = {
    "date_of_joining": lambda: (sa.nulls_last(Employee.date_of_joining.desc()),
                                Employee.id.desc()),
    "recently_updated": lambda: (sa.nulls_last(Employee.updated_at.desc()),
                                 Employee.id.desc()),
    "name": lambda: (Employee.first_name.asc(), Employee.last_name.asc()),
}
#: Latest first (29 Sep 2026, user ask): a joiner — a new employee OR an
#: internal one whose record the join just updated — tops the list.
DEFAULT_EMPLOYEE_SORT = "recently_updated"


@router.get("")
def list_employees(is_active: bool | None = None, department_id: int | None = None,
                   profile_type: str | None = None,
                   employment_type: str | None = None,
                   sort_by: str | None = None,
                   deployment: str | None = None,
                   pp: PageParams = Depends(page_params),
                   db: Session = Depends(get_crm_db), user: CurrentUser = Depends(EMP_READ)):
    """`deployment=bench|deployed` (25 Sep 2026): Bench = an ACTIVE employee with
    no live project assignment today — which is where a closed project's team
    lands. Every row also carries `deployment_status` + its live projects."""
    from services.project_closure import (
        BENCH, DEPLOYED, deployment_by_employee, live_assignment_filter,
    )

    from models.bench import BenchGroup, BenchGroupMember
    from services import bench_desk

    stmt = select(Employee)
    if deployment:
        # 26 Nov 2026 (user report: "On the bench" listed management too):
        # bench = active, no live project AND not filed under a group that
        # leaves the bench pool (Management, Internal staff …, Bench &
        # Deployed ▸ Groups — the same rule as that page). `group:<id>` lists
        # a group's members, "grouped" everyone filed under any group.
        wanted = deployment.strip().lower()
        live = (select(ProjectEmployee.id)
                .where(ProjectEmployee.employee_id == Employee.id,
                       *live_assignment_filter(date.today()))
                .exists())
        out_of_pool = (select(BenchGroupMember.id)
                       .join(BenchGroup, BenchGroup.id == BenchGroupMember.group_id)
                       .where(BenchGroupMember.employee_id == Employee.id,
                              BenchGroup.counts_as_bench.is_(False))
                       .exists())
        member_of = select(BenchGroupMember.employee_id)
        if wanted == "deployed":
            stmt = stmt.where(live)
        elif wanted == "bench":
            stmt = stmt.where(Employee.is_active.is_(True), ~live, ~out_of_pool)
        elif wanted == "grouped":
            stmt = stmt.where(Employee.id.in_(member_of))
        elif wanted.startswith("group:") and wanted[6:].isdigit():
            stmt = stmt.where(Employee.id.in_(member_of.where(BenchGroupMember.group_id == int(wanted[6:]))))
        else:
            raise HTTPException(status_code=400,
                                detail="Invalid deployment. Allowed: bench, deployed, grouped, group:<id>")
    if is_active is not None:
        stmt = stmt.where(Employee.is_active.is_(is_active))
    if department_id is not None:
        stmt = stmt.where(Employee.department_id == department_id)
    if profile_type:
        try:
            stmt = stmt.where(Employee.profile_type == ProfileType(profile_type))
        except ValueError:
            allowed = ", ".join(m.value for m in ProfileType)
            raise HTTPException(status_code=400,
                                detail=f"Invalid profile_type '{profile_type}'. Allowed: {allowed}")
    if employment_type:
        # One key, or "none" = not recorded yet (20 Nov 2026).
        from services.employees import EMPLOYMENT_TYPES
        if employment_type == "none":
            stmt = stmt.where(or_(Employee.employment_type.is_(None), Employee.employment_type == ""))
        elif employment_type in EMPLOYMENT_TYPES:
            stmt = stmt.where(Employee.employment_type == employment_type)
        else:
            raise HTTPException(status_code=400, detail=(
                f"Invalid employment_type '{employment_type}'. Allowed: "
                f"{', '.join(EMPLOYMENT_TYPES)}, none"))
    if pp.search:
        needle = f"%{pp.search}%"
        stmt = stmt.where(or_(
            Employee.first_name.ilike(needle),
            Employee.last_name.ilike(needle),
            (Employee.first_name + " " + sa.func.coalesce(Employee.last_name, "")).ilike(needle),
            Employee.email.ilike(needle),
            Employee.employee_code.ilike(needle),
        ))
    key = (sort_by or DEFAULT_EMPLOYEE_SORT).strip()
    if key not in _EMPLOYEE_SORTS:
        allowed = ", ".join(sorted(_EMPLOYEE_SORTS))
        raise HTTPException(status_code=400,
                            detail=f"Invalid sort_by '{sort_by}'. Allowed: {allowed}")
    stmt = stmt.order_by(*_EMPLOYEE_SORTS[key]())
    items, meta = paginate(db, stmt, pp.page, pp.limit)
    deployment_map = deployment_by_employee(db, [e.id for e in items])
    group_map = bench_desk.memberships(db, [e.id for e in items])
    rows = []
    for e in items:
        row = serialize_employee(e)
        slot = deployment_map.get(e.id, {"status": BENCH, "projects": []})
        # An inactive / resigned person is neither deployed nor "on the bench".
        row["deployment_status"] = slot["status"] if (e.is_active or slot["status"] == DEPLOYED) else None
        row["current_projects"] = slot["projects"]
        g = group_map.get(e.id)
        row["group"] = ({"id": g["id"], "name": g["name"], "color": g["color"],
                         "counts_as_bench": g["counts_as_bench"]} if g else None)
        rows.append(row)
    meta = dict(meta or {})
    try:
        with db.begin_nested():
            meta["groups"] = bench_desk.groups_list(db)
            meta["bench_suggestions"] = bench_desk.bench_suggestions(db)
    except Exception:  # noqa: BLE001 — the list never fails on the group extras
        meta.setdefault("groups", [])
        meta.setdefault("bench_suggestions", [])
    return envelope(rows, meta=meta)


@router.get("/interviewer-names")
def interviewer_names(db: Session = Depends(get_crm_db),
                      user: CurrentUser = Depends(any_crm_role)):
    """Active employees, as a name picker for the interview-round forms.

    Deliberately NOT `EMP_READ` (1 Sep 2026): TA schedules the interview but has
    no Employees access, so the full list 403'd and the picker came back empty.
    This returns only what naming an interviewer needs — id, name, email,
    designation — never salary, address or any other employee field.
    `any_crm_role` (7 Oct 2026): a GM / custom-role screener books rounds too
    and the old role list 403'd them.
    """
    rows = db.execute(
        select(Employee).where(Employee.is_active.is_(True))
        .order_by(Employee.first_name, Employee.last_name)
    ).scalars().all()
    desigs = {d.id: d.name for d in db.execute(select(Designation)).scalars().all()}
    return envelope([
        {
            "id": e.id,
            "name": " ".join(p for p in (e.first_name, e.last_name) if p) or f"Employee #{e.id}",
            "email": e.email,
            "designation": desigs.get(e.designation_id),
        }
        for e in rows
    ])


# --- Excel import/export (26 Aug 2026) ------------------------------------
# NOTE: literal routes — MUST stay above GET /{employee_id} or FastAPI tries
# to coerce "import-template" / "export" into an int.

_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@router.get("/import-template")
def employee_import_template(db: Session = Depends(get_crm_db),
                             user: CurrentUser = Depends(EMP_READ)):
    """A fillable .xlsx with every employee field + a Reference sheet of the
    valid Departments / Designations / manager codes. Fill → Bulk upload."""
    from fastapi import Response
    from services.employee_excel import build_template_workbook
    data = build_template_workbook(db)
    return Response(data, media_type=_XLSX_MIME,
                    headers={"Content-Disposition": 'attachment; filename="employee-import-template.xlsx"'})


@router.get("/export")
def employee_export(status: str = "all", missing_only: bool = False,
                    db: Session = Depends(get_crm_db),
                    user: CurrentUser = Depends(EMP_READ)):
    """Every employee in the bulk upload's own layout — every field, the blank
    key details highlighted — so HR fills the gaps and uploads it back
    (30 Nov 2026). ``status`` all · active · inactive; ``missing_only`` keeps
    the people with a key detail missing."""
    from fastapi import Response
    from services.employee_excel import build_export_workbook
    if status not in ("all", "active", "inactive"):
        raise HTTPException(status_code=400, detail="status must be all, active or inactive")
    data = build_export_workbook(db, status=status, missing_only=missing_only)
    name = "employees-missing-details.xlsx" if missing_only else "employees.xlsx"
    return Response(data, media_type=_XLSX_MIME,
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


# Access-registry field keys a bulk upload may touch (the same map PUT uses).
_BULK_LOCKS = ("name", "email", "phone", "employee_code", "profile_type", "department_id",
               "designation_id", "reporting", "employment_type", "current_ctc", "bank_details",
               "addresses", "separation")


def _bulk_locked_fields(db: Session, user: CurrentUser) -> list[str]:
    """Field keys this login's role keeps view-only on Employees — their
    columns are ignored by a bulk upload, exactly like the greyed inputs."""
    from services.access_templates import reject_view_only_fields
    locked = []
    for key in _BULK_LOCKS:
        try:
            reject_view_only_fields(db, user.id, set(user.roles), "employees", {key: 1}, {key: key})
        except HTTPException:
            locked.append(key)
    return locked


def _bulk_can_create(db: Session, user: CurrentUser) -> bool:
    if user.is_admin:
        return True
    try:
        from services.access_registry import mode_satisfies
        from services.access_templates import effective_access
        acc = effective_access(db, user.id, set(user.roles))
        if acc.get("full"):
            return True
        if acc.get("visible_tabs") is not None:
            return mode_satisfies((acc.get("tabs") or {}).get("employees"), "create")
    except Exception:  # noqa: BLE001 — fall back to the role rule
        pass
    return "HR" in user.roles


@router.post("/bulk-import")
def employee_bulk_import(file: UploadFile = File(...),
                         mode: str = Form("fill"),
                         dry_run: bool = Form(False),
                         db: Session = Depends(get_crm_db),
                         user: CurrentUser = Depends(EMP_WRITE)):
    """Upload the Employees Excel: existing people are matched (Karnex ID →
    Official Email → Employee Code) and their BLANK details filled; new rows
    become new employees. ``mode=overwrite`` also replaces values that differ.
    A blank cell never erases. ``dry_run`` answers what would happen and saves
    nothing. Per-row savepoints — one bad row fails alone (30 Nov 2026)."""
    from services.employee_excel import MODES, import_workbook
    if not (file.filename or "").lower().endswith(".xlsx"):
        raise HTTPException(status_code=400, detail="Upload the Employees Excel (.xlsx)")
    if mode not in MODES:
        raise HTTPException(status_code=400, detail="mode must be fill or overwrite")
    content = file.file.read()
    if len(content) > 10 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File too large (max 10 MB)")
    try:
        result = import_workbook(db, content, mode=mode,
                                 can_create=_bulk_can_create(db, user), actor=user,
                                 locked_fields=_bulk_locked_fields(db, user))
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc))
    result["dry_run"] = dry_run
    if dry_run:
        db.rollback()
        return envelope(result, message="Preview — nothing saved yet: " + result["summary"])
    db.commit()
    import logging
    logging.getLogger("karnex.crm.employees").info(
        "employees.bulk_upload by=%s mode=%s %s", user.id, mode, result["summary"])
    return envelope(result, message=result["summary"])


@router.get("/{employee_id}")
def get_employee(employee_id: int, db: Session = Depends(get_crm_db),
                 user: CurrentUser = Depends(EMP_READ)):
    emp = get_employee_or_404(db, employee_id)
    data = serialize_employee(emp, db, detail=True)
    try:                                          # their Orbit login, for the header (30 Dec 2026)
        with db.begin_nested():
            from services.employee_login import login_state
            data["login"] = login_state(db, emp)
    except Exception:  # noqa: BLE001
        pass
    # Where they are today + their bench group, for the page header (26 Nov 2026).
    try:
        with db.begin_nested():
            from services import bench_desk
            from services.project_closure import BENCH, DEPLOYED, deployment_by_employee
            slot = deployment_by_employee(db, [emp.id]).get(emp.id, {"status": BENCH, "projects": []})
            data["deployment_status"] = slot["status"] if (emp.is_active or slot["status"] == DEPLOYED) else None
            data["current_projects"] = slot["projects"]
            g = bench_desk.memberships(db, [emp.id]).get(emp.id)
            data["group"] = ({"id": g["id"], "name": g["name"], "color": g["color"],
                              "counts_as_bench": g["counts_as_bench"]} if g else None)
    except Exception:  # noqa: BLE001 — the page never fails on the extras
        data.setdefault("deployment_status", None)
    return envelope(data)


@router.get("/{employee_id}/history")
def get_employee_history(employee_id: int, db: Session = Depends(get_crm_db),
                         user: CurrentUser = Depends(EMP_READ)):
    """Employee 360-degree history: profile, projects, timesheets, billing,
    leave, education, experience and a chronological event timeline."""
    emp = get_employee_or_404(db, employee_id)
    return envelope(employee_history(db, emp))


@router.put("/{employee_id}")
def update_employee(employee_id: int, body: EmployeeUpdate, db: Session = Depends(get_crm_db),
                    user: CurrentUser = Depends(EMP_WRITE)):
    emp = get_employee_or_404(db, employee_id)
    data = body.model_dump(exclude_unset=True)
    # Field-level template enforcement — the API twin of the greyed inputs.
    from services.access_templates import reject_view_only_fields
    reject_view_only_fields(db, user.id, set(user.roles), "employees", data, {
        "title": "name", "first_name": "name", "middle_name": "name", "last_name": "name",
        "display_name": "name",
        "email": "email", "personal_email": "email", "phone": "phone",
        "employee_code": "employee_code", "profile_type": "profile_type",
        "department_id": "department_id", "designation_id": "designation_id",
        "reporting_manager_id": "reporting", "reporting_hr_id": "reporting",
        "employment_type": "employment_type",
        "current_ctc": "current_ctc", "bank_account_details": "bank_details",
        "present_address": "addresses", "permanent_address": "addresses",
        "is_resigned": "separation", "date_of_resignation": "separation",
        "last_working_day": "separation",
    })

    if "email" in data and data["email"]:
        ensure_unique_email(db, data["email"], exclude_id=emp.id)
    if "user_id" in data:
        validate_user_link(db, data["user_id"], exclude_employee_id=emp.id)
    if "department_id" in data:
        validate_department(db, data["department_id"])
    if "designation_id" in data:
        validate_designation(db, data["designation_id"])
    if "reporting_manager_id" in data:
        validate_manager(db, data["reporting_manager_id"], "reporting_manager_id", self_id=emp.id)
    if "reporting_hr_id" in data:
        validate_manager(db, data["reporting_hr_id"], "reporting_hr_id", self_id=emp.id)
    if "employee_code" in data and data["employee_code"]:
        ensure_unique_employee_code(db, data["employee_code"], exclude_id=emp.id)
    if "candidate_profile_id" in data:
        validate_candidate_profile(db, data["candidate_profile_id"])

    was_active = bool(emp.is_active)
    for field, value in data.items():
        setattr(emp, field, value)
    message = "Employee updated"
    # Separation recorded → Status follows it (16 Oct 2026): Inactive once the
    # last working day has passed, else on notice until the daily job's turn.
    if SEPARATION_FIELDS & set(data) and not ("is_active" in data and data["is_active"]):
        if apply_separation(emp):
            message = "Employee updated — marked Inactive (last working day has passed)"
        elif emp.last_working_day and emp.is_active:
            message = (f"Employee updated — stays Active until the last working day "
                       f"({emp.last_working_day:%d %b %Y}), then becomes Inactive and the Orbit login is switched off")
    # The Orbit login follows the Status (30 Dec 2026, user ask).
    from services.employee_login import status_changed
    login = status_changed(db, emp, was_active, user)
    if login:
        message += f" · {login}"
    db.commit()
    db.refresh(emp)
    return envelope(serialize_employee(emp, db, detail=True), message)


@router.delete("/{employee_id}")
def delete_employee(employee_id: int, db: Session = Depends(get_crm_db),
                    user: CurrentUser = Depends(EMP_WRITE)):
    """Delete an employee.

    HR: only a record with no history (no assignment, timesheet or leave) —
    anything else answers 409 and says to deactivate instead.
    Admin / CEO (20 Nov 2026, user rule): in ONE step, with everything that is
    only theirs (``crm_delete.purge_employee``). A tax invoice raised from their
    timesheets still blocks — money is deleted on the invoice, not here.
    """
    import logging
    from services.crm_common import commit_or_conflict
    from services.crm_delete import employee_delete_footprint, footprint_words, purge_employee

    emp = get_employee_or_404(db, employee_id)
    name = " ".join(x for x in (emp.first_name, emp.last_name) if x) or f"#{emp.id}"
    if user.is_admin:
        removed = purge_employee(db, emp)
        db.delete(emp)
        commit_or_conflict(db, "Cannot delete: employee is still referenced by other records.")
        logging.getLogger("karnex.crm.employees").info(
            "employee.deleted_by_admin id=%s name=%s by=%s removed=%s",
            employee_id, name, user.id, removed)
        gone = footprint_words({k: v for k, v in removed.items() if k != "proformas"})
        if removed.get("proformas"):
            gone.append(f"{removed['proformas']} Proforma(s)")
        msg = f"Employee {name} deleted" + (f" with {', '.join(gone)}" if gone else "")
        return envelope(data={"id": employee_id, "removed": removed}, message=msg)

    parts = footprint_words(employee_delete_footprint(db, emp.id))
    if parts:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Cannot delete {name}: they have {', '.join(parts)}. "
                "Deactivate them instead — or ask Admin / CEO, who can delete the "
                "employee with everything recorded on them."
            ),
        )
    # Clear self-FK manager pointers so peers don't block the delete.
    for other in db.execute(
        select(Employee).where(
            or_(
                Employee.reporting_manager_id == emp.id,
                Employee.reporting_hr_id == emp.id,
            )
        )
    ).scalars().all():
        if other.reporting_manager_id == emp.id:
            other.reporting_manager_id = None
        if other.reporting_hr_id == emp.id:
            other.reporting_hr_id = None
    db.delete(emp)
    commit_or_conflict(db, "Cannot delete: employee is still referenced by other records.")
    return envelope(message=f"Employee {name} deleted")


# ===========================================================================
# Leave balances
# ===========================================================================

@router.get("/{employee_id}/leave-balances")
def get_leave_balances(employee_id: int, year: int | None = None,
                       db: Session = Depends(get_crm_db), user: CurrentUser = Depends(EMP_READ)):
    emp = get_employee_or_404(db, employee_id)
    target_year = year or datetime.now().year
    rows = db.execute(
        select(EmployeeLeaveBalance, LeavePolicyType.name)
        .join(LeavePolicyType, LeavePolicyType.id == EmployeeLeaveBalance.leave_type_id)
        .where(EmployeeLeaveBalance.employee_id == emp.id,
               EmployeeLeaveBalance.year == target_year)
        .order_by(EmployeeLeaveBalance.leave_type_id)
    ).all()
    data = [serialize_leave_balance(row[0], leave_type_name=row[1]) for row in rows]
    return envelope(data, meta={"year": target_year})


@router.put("/{employee_id}/leave-balances")
def upsert_leave_balances(employee_id: int, body: list[LeaveBalanceUpsertItem],
                          db: Session = Depends(get_crm_db),
                          user: CurrentUser = Depends(EMP_WRITE)):
    emp = get_employee_or_404(db, employee_id)
    if not body:
        raise HTTPException(status_code=400, detail="At least one leave balance entry is required")

    results = []
    for item in body:
        validate_leave_type(db, item.leave_type_id)
        row = db.execute(
            select(EmployeeLeaveBalance).where(
                EmployeeLeaveBalance.employee_id == emp.id,
                EmployeeLeaveBalance.leave_type_id == item.leave_type_id,
                EmployeeLeaveBalance.year == item.year,
            )
        ).scalar_one_or_none()
        if row is None:
            row = EmployeeLeaveBalance(
                employee_id=emp.id, leave_type_id=item.leave_type_id, year=item.year,
                accrued=Decimal("0"), consumed=Decimal("0"), carry_forward=Decimal("0"),
            )
            db.add(row)

        if item.accrued is not None:
            row.accrued = item.accrued
        if item.consumed is not None:
            row.consumed = item.consumed
        if item.carry_forward is not None:
            row.carry_forward = item.carry_forward

        accrued = Decimal(str(row.accrued or 0))
        consumed = Decimal(str(row.consumed or 0))
        carry_forward = Decimal(str(row.carry_forward or 0))
        if consumed > accrued + carry_forward:
            raise HTTPException(
                status_code=400,
                detail=(f"Consumed ({consumed}) cannot exceed accrued + carry_forward "
                        f"({accrued + carry_forward}) for leave_type_id {item.leave_type_id}, "
                        f"year {item.year}"),
            )
        # Balance is ALWAYS recomputed server-side; client-supplied balances are ignored.
        row.balance = accrued + carry_forward - consumed
        results.append(row)

    db.commit()
    type_names = {
        lt.id: lt.name
        for lt in db.execute(
            select(LeavePolicyType).where(
                LeavePolicyType.id.in_({r.leave_type_id for r in results}))
        ).scalars().all()
    }
    data = [serialize_leave_balance(r, leave_type_name=type_names.get(r.leave_type_id))
            for r in results]
    return envelope(data, "Leave balances saved")


# ===========================================================================
# Project history
# ===========================================================================

@router.get("/{employee_id}/project-history")
def get_project_history(employee_id: int, db: Session = Depends(get_crm_db),
                        user: CurrentUser = Depends(EMP_READ)):
    emp = get_employee_or_404(db, employee_id)
    rows = db.execute(
        select(EmployeeProjectHistory)
        .where(EmployeeProjectHistory.employee_id == emp.id)
        .order_by(EmployeeProjectHistory.start_date, EmployeeProjectHistory.id)
    ).scalars().all()
    names = project_names(db, {r.project_id for r in rows})
    # ONE batched pass for the whole list — see project_history_context.
    context = project_history_context(db, rows, emp.id)
    data = [serialize_project_history(r, project_name=names.get(r.project_id),
                                      context=context.get(r.project_id))
            for r in rows]
    return envelope(data)


# ===========================================================================
# Leave matrix (Tab 13 "Leaves" section)
# ===========================================================================

@router.get("/{employee_id}/leave-matrix")
def get_leave_matrix(employee_id: int, year: int | None = None,
                     db: Session = Depends(get_crm_db), user: CurrentUser = Depends(EMP_READ)):
    emp = get_employee_or_404(db, employee_id)
    target_year = year or datetime.now().year
    return envelope(leave_matrix(db, emp.id, target_year), meta={"year": target_year})


# ===========================================================================
# CV upload
# ===========================================================================

@router.post("/{employee_id}/cv")
def upload_cv(employee_id: int, file: UploadFile = File(...),
              db: Session = Depends(get_crm_db), user: CurrentUser = Depends(EMP_WRITE)):
    emp = get_employee_or_404(db, employee_id)
    emp.cv_url = save_upload(file, "employee_cv")
    db.commit()
    return envelope({"cv_url": emp.cv_url}, "CV uploaded")


# ===========================================================================
# Education subform
# ===========================================================================

def _check_range(start, end, start_label: str, end_label: str) -> None:
    if start and end and end < start:
        raise HTTPException(status_code=400,
                            detail=f"{end_label} cannot be before {start_label}")


@router.get("/{employee_id}/education")
def list_education(employee_id: int, db: Session = Depends(get_crm_db),
                   user: CurrentUser = Depends(EMP_READ)):
    emp = get_employee_or_404(db, employee_id)
    rows = db.execute(
        select(EmployeeEducation)
        .where(EmployeeEducation.employee_id == emp.id)
        .order_by(EmployeeEducation.id)
    ).scalars().all()
    return envelope([serialize_education(r) for r in rows])


@router.post("/{employee_id}/education")
def add_education(employee_id: int, body: EmployeeEducationCreate,
                  db: Session = Depends(get_crm_db), user: CurrentUser = Depends(EMP_WRITE)):
    emp = get_employee_or_404(db, employee_id)
    _check_range(body.start_date, body.end_date, "start_date", "end_date")
    row = EmployeeEducation(employee_id=emp.id, **body.model_dump())
    db.add(row)
    db.commit()
    db.refresh(row)
    return envelope(serialize_education(row), "Education added")


@subform_router.put("/education/{education_id}")
def update_education(education_id: int, body: EmployeeEducationUpdate,
                     db: Session = Depends(get_crm_db), user: CurrentUser = Depends(EMP_WRITE)):
    row = get_education_or_404(db, education_id)
    data = body.model_dump(exclude_unset=True)
    for field, value in data.items():
        setattr(row, field, value)
    _check_range(row.start_date, row.end_date, "start_date", "end_date")
    db.commit()
    db.refresh(row)
    return envelope(serialize_education(row), "Education updated")


@subform_router.delete("/education/{education_id}")
def delete_education(education_id: int, db: Session = Depends(get_crm_db),
                     user: CurrentUser = Depends(EMP_WRITE)):
    row = get_education_or_404(db, education_id)
    db.delete(row)
    db.commit()
    return envelope(message="Education deleted")


@subform_router.post("/education/{education_id}/certificate")
def upload_education_certificate(education_id: int, file: UploadFile = File(...),
                                 db: Session = Depends(get_crm_db),
                                 user: CurrentUser = Depends(EMP_WRITE)):
    row = get_education_or_404(db, education_id)
    row.certificate_url = save_upload(file, "employee_education_certs")
    db.commit()
    return envelope({"certificate_url": row.certificate_url}, "Certificate uploaded")


# ===========================================================================
# Experience subform
# ===========================================================================

@router.get("/{employee_id}/experience")
def list_experience(employee_id: int, db: Session = Depends(get_crm_db),
                    user: CurrentUser = Depends(EMP_READ)):
    emp = get_employee_or_404(db, employee_id)
    rows = db.execute(
        select(EmployeeExperienceDetail)
        .where(EmployeeExperienceDetail.employee_id == emp.id)
        .order_by(EmployeeExperienceDetail.id)
    ).scalars().all()
    return envelope([serialize_experience(r) for r in rows])


@router.post("/{employee_id}/experience")
def add_experience(employee_id: int, body: EmployeeExperienceCreate,
                   db: Session = Depends(get_crm_db), user: CurrentUser = Depends(EMP_WRITE)):
    emp = get_employee_or_404(db, employee_id)
    _check_range(body.date_of_joining, body.date_of_relieving,
                 "date_of_joining", "date_of_relieving")
    row = EmployeeExperienceDetail(employee_id=emp.id, **body.model_dump())
    db.add(row)
    db.commit()
    db.refresh(row)
    return envelope(serialize_experience(row), "Experience added")


@subform_router.put("/experience/{experience_id}")
def update_experience(experience_id: int, body: EmployeeExperienceUpdate,
                      db: Session = Depends(get_crm_db), user: CurrentUser = Depends(EMP_WRITE)):
    row = get_experience_or_404(db, experience_id)
    data = body.model_dump(exclude_unset=True)
    for field, value in data.items():
        setattr(row, field, value)
    _check_range(row.date_of_joining, row.date_of_relieving,
                 "date_of_joining", "date_of_relieving")
    db.commit()
    db.refresh(row)
    return envelope(serialize_experience(row), "Experience updated")


@subform_router.delete("/experience/{experience_id}")
def delete_experience(experience_id: int, db: Session = Depends(get_crm_db),
                      user: CurrentUser = Depends(EMP_WRITE)):
    row = get_experience_or_404(db, experience_id)
    db.delete(row)
    db.commit()
    return envelope(message="Experience deleted")


@subform_router.post("/experience/{experience_id}/certificate")
def upload_experience_certificate(experience_id: int, file: UploadFile = File(...),
                                  db: Session = Depends(get_crm_db),
                                  user: CurrentUser = Depends(EMP_WRITE)):
    row = get_experience_or_404(db, experience_id)
    row.certificate_url = save_upload(file, "employee_experience_certs")
    db.commit()
    return envelope({"certificate_url": row.certificate_url}, "Certificate uploaded")
