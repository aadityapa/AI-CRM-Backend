"""Timesheets API: monthly sheets, daily entries with server-computed billables,
submit/approve/reject workflow, attachment upload, summary rollups,
activity log, and the timesheet-due report/reminders (migration 0021)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from crm_deps import (  # noqa: F401 - gated_write kept for other endpoints
    gated_write_action,
    CurrentUser, PageParams, gated_write, get_crm_db, get_current_user,
    page_params, require_access,
)
from models import (
    AttendanceStatus, Customer, Employee, EntryLocation, Invoice, InvoiceLine, PaymentStatus,
    POProjectAllocation, POStatus, Project,
    ProjectEmployee, PurchaseOrder, Timesheet, TimesheetActivityLog, TimesheetAttachment,
    TimesheetEntry, TimesheetStatus,
)
from schemas.common import RejectIn, envelope
from schemas.timesheets import GenerateInvoiceIn, TimesheetCreate, TimesheetEntryIn
from models.finance import InvoiceKind
from services.crm_common import log_activity, next_sequence_number, paginate, save_upload, save_upload_hashed
from services.finance import (
    active_po_allocation_for_project, apply_round_off, assert_po_allows_new_drawdown, ensure_po_covers,
    ensure_unique_invoice_number, po_draw_amount, resolve_or_create_po_allocation_for_project,
    karnex_gst_tax_and_grand, serialize_invoice,
)
from services.invoice_format import format_summary
from services.org_settings import split_po_rules
from services.notify import notify_employee, notify_role, notify_roles, notify_user
from services.proforma import (
    PROFORMA_PREFIX, customer_invoice_format, invoice_credit_days, notify_proforma_ready,
    plan_date_splits, plan_splits, replaceable_proforma, resolve_invoice_format, returned_proformas,
    round_per_day,
)
from services.invoice_parties import freeze as freeze_parties
from services.timesheets import (
    BillingPolicy,
    accrue_comp_off, approvals_report_rows, attachment_out, build_generated_entry,
    compute_billables, consume_timesheet_leaves, day_name, due_report_rows, effective_billing_policy,
    ensure_project_branch_id, freeze_invoice_figures, resolve_timesheet_display_branch,
    reverse_timesheet_ledger_effects,
    employee_display_name, employee_for_user, entry_out, for_submission_report_rows,
    get_timesheet_or_404, leave_billable_by_type_map,
    billing_progress, invoices_for, live_invoices,
    linked_invoice_for, list_attachments, period_label, persist_recomputed_entries,
    resolve_entry_fields, validate_timesheet_leave_balances,
    timesheet_detail_out, timesheet_invoice_preview, timesheet_out, timesheet_summary,
    _due_rows, _project_branch,
    date_range, follow_on_window, holidays_for_project_range, overlapping_sheet,
    period_window_error, sheet_holiday_dates,
    assignment_window_error, overlapping_sheets, period_options, sheet_is_open,
)

router = APIRouter(prefix="/api/timesheets", tags=["CRM: Timesheets"])

TS_VIEW = require_access("timesheets", mode="view")
TS_EDIT = require_access("timesheets", mode="edit")

EDITABLE_STATUSES = (TimesheetStatus.DRAFT, TimesheetStatus.REJECTED)


def _apply_frozen_figures(ts, preview: dict) -> bool:
    """Swap live preview figures for the ones frozen at approval (0075).

    Returns True when the live recompute DISAGREES with the frozen figures —
    the caller surfaces that instead of silently billing either number.
    Sheets approved before 0075 (or with no computable preview at approval)
    have no snapshot and keep live figures, exactly as before.
    """
    frozen = getattr(ts, "approved_figures", None)
    if (ts.status != TimesheetStatus.APPROVED or not frozen
            or not frozen.get("line_items")):
        return False
    live_sub = float(preview["totals"].get("sub_total") or 0)
    frozen_sub = float(frozen["totals"].get("sub_total") or 0)
    # Snapshots taken before 25 Sep 2026 carry no rate/unit check — the live
    # line's verdict still applies to the rate the frozen figures were built on.
    live_lines = preview.get("line_items") or []
    warning = live_lines[0].get("rate_unit_warning") if live_lines else None
    preview["line_items"] = [
        {**li, "rate_unit_warning": li.get("rate_unit_warning", warning)}
        for li in frozen["line_items"]
    ]
    preview["totals"]["sub_total"] = frozen_sub
    preview["totals"]["frozen_at"] = frozen.get("frozen_at")
    drifted = abs(live_sub - frozen_sub) > 0.005
    preview["totals"]["live_sub_total"] = live_sub
    preview["totals"]["figures_drifted"] = drifted
    return drifted


def _is_staff(user: CurrentUser) -> bool:
    """HR/Finance/RMG — due/approvals reports and approve/reject/invoice gates."""
    return user.is_admin or user.has_any("HR", "Finance", "RMG")


def _can_manage_sheets(user: CurrentUser) -> bool:
    """Create/list/edit daily entries for any assigned employee (delivery owners)."""
    return user.is_admin or user.has_any("HR", "Finance", "RMG", "Sales", "Sales_Head")


def _is_owner(db: Session, user: CurrentUser, timesheet: Timesheet) -> bool:
    emp = employee_for_user(db, user.id)
    return bool(emp and emp.id == timesheet.employee_id)


def _require_owner_or(db: Session, user: CurrentUser, timesheet: Timesheet,
                      *roles: str) -> None:
    """Owner / role / TEMPLATE check for one sheet.

    Template-aware since 27 Aug 2026: this was the last template-blind check
    on the timesheet pages — a Sales user whose Access Template granted
    Timesheets = Edit still hit "Not allowed to access this timesheet" on the
    invoice panel, because only the hardcoded role list was consulted. Now,
    per the authoritative-template model: a template granting the timesheets
    tab (any mode) passes; a template that OMITS the tab refuses even roles
    the list would allow. Untemplated users keep the original role/owner rule.
    Write strength is still enforced by each endpoint's TS_EDIT dependency.
    """
    if user.is_admin or _is_owner(db, user, timesheet):
        return
    from crm_deps import _template_verdict
    verdict = _template_verdict(db, user, "timesheets", "view")  # raises 403 when
    # the user is templated and the tab is not granted — authoritative.
    if verdict is True:
        return
    if user.has_any(*roles):
        return
    raise HTTPException(status_code=403, detail="Not allowed to access this timesheet")


# ---------------------------------------------------------------- create / list

def _reject_future_period(month: int, year: int) -> None:
    """A timesheet may exist only up to the CURRENT month (31 Aug 2026, user
    bug report: a December-2025 sheet created with year 2026 sat four months
    in the future while December 2025 still showed as Due). A typo'd year must
    fail loudly at create/import time, not surface later in due-tracking,
    leave consumption or invoicing."""
    from datetime import date as _date
    today = _date.today()
    if (year, month) > (today.year, today.month):
        month_name = _date(2000, month, 1).strftime("%B")
        hint = (f" Did you mean {month_name} {year - 1}?"
                if (year - 1, month) <= (today.year, today.month) else "")
        raise HTTPException(
            status_code=400,
            detail=(f"{month_name} {year} is in the future — timesheets can only be "
                    f"created up to the current month.{hint}"))


def new_draft_sheet(db: Session, project: Project, assignment: ProjectEmployee, year: int, month: int,
                    user_id: int | None, *, generate_days: bool = True, note: str | None = None) -> Timesheet:
    """Create one month's Draft sheet (no checks, no commit) — the ONE creation
    path: the New timesheet button and a project's changed last working day
    (24 Nov 2026) both use it."""
    ts = Timesheet(
        project_id=project.id,
        employee_id=assignment.employee_id,
        project_employee_id=assignment.id,
        month=month,
        year=year,
        status=TimesheetStatus.DRAFT,
    )
    # Follow on from last month's sheet (19 Oct 2026): when it ended on the
    # 20th (a 21st–20th cycle), this one starts on the 21st of last month —
    # nobody has to remember to move the start date, and no day falls between.
    follow = follow_on_window(db, project.id, assignment.employee_id, year, month, assignment)
    follow_start = follow[0] if follow else None
    if follow is not None:
        ts.period_start_date = follow[0]
        ts.period_end_date = follow[1]
    db.add(ts)
    db.flush()
    # The sheet's leave choices are the assignment's leave rows — bring them onto
    # the project's CURRENT leave policies first (12 Oct 2026: policies added on
    # the project after the employee was mapped never reached the timesheet).
    _sync_assignment_leave(db, assignment, project)
    if generate_days:
        # Mid-month join/exit: generate ONLY the days the employee was on the
        # project. A full-month grid for a 10th-of-the-month joiner both looks
        # wrong and bills wrong (Monthly rates count the padded days). A
        # follow-on start (above) may begin in the previous month.
        add_missing_days(db, ts, project, assignment)
    log_activity(db, TimesheetActivityLog, "timesheet_id", ts.id, user_id, "TS_CREATED",
                 f"Timesheet created for {period_label(year, month)}"
                 + (f" — starts {follow_start.strftime('%d-%b-%Y')}, the day after last "
                    "month's timesheet ended" if follow_start is not None else "")
                 + (f" — {note}" if note else ""))
    return ts


def add_missing_days(db: Session, ts: Timesheet, project: Project, pe: ProjectEmployee | None) -> int:
    """Generate the days of the sheet's window it does not have yet. Returns how many."""
    from services.timesheets import sheet_period_bounds
    window_start, window_end = sheet_period_bounds(ts, pe)
    have = set(db.execute(select(TimesheetEntry.entry_date)
                          .where(TimesheetEntry.timesheet_id == ts.id)).scalars().all())
    days = [d for d in date_range(window_start, window_end) if d not in have]
    if not days:
        return 0
    holiday_dates = holidays_for_project_range(db, project, window_start, window_end)
    ensure_project_branch_id(db, project, pe=pe)
    policy = effective_billing_policy(db, project, pe=pe)
    branch = resolve_timesheet_display_branch(db, project, pe=pe)
    for d in days:
        db.add(build_generated_entry(
            timesheet_id=ts.id, d=d, holiday_dates=holiday_dates,
            project=project, policy=policy, branch=branch,
        ))
    return len(days)


@router.post("")
def create_timesheet(
    body: TimesheetCreate,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(get_current_user),
    _acc: CurrentUser = Depends(TS_EDIT),
):
    if not _can_manage_sheets(user):
        # Self-service: the caller's linked employee must be the timesheet's employee.
        emp = employee_for_user(db, user.id)
        if not emp or emp.id != body.employee_id:
            raise HTTPException(
                status_code=403,
                detail="Requires HR/Finance/RMG/Sales role or a timesheet for your own employee profile",
            )
    project = db.get(Project, body.project_id)
    if not project:
        raise HTTPException(status_code=400, detail="Project not found")
    from services.billing_rules import SOW_TIMESHEET_REFUSAL, is_sow
    if is_sow(project):
        raise HTTPException(status_code=400, detail=SOW_TIMESHEET_REFUSAL)
    if not db.get(Employee, body.employee_id):
        raise HTTPException(status_code=400, detail="Employee not found")
    if body.project_employee_id is not None:
        assignment = db.get(ProjectEmployee, body.project_employee_id)
        if assignment is None:
            raise HTTPException(status_code=400, detail="Project assignment not found")
        if assignment.project_id != body.project_id or assignment.employee_id != body.employee_id:
            raise HTTPException(status_code=400, detail="Project assignment does not match project/employee")
    else:
        assignment = db.execute(
            select(ProjectEmployee).where(
                ProjectEmployee.project_id == body.project_id,
                ProjectEmployee.employee_id == body.employee_id,
            )
        ).scalars().first()
    if not assignment:
        raise HTTPException(status_code=400, detail="Employee is not assigned to this project")
    _reject_future_period(body.month, body.year)
    # 23 Oct 2026 (user reports): no sheet before the data start month, and none
    # for a month that starts after the project's / the person's last working day.
    from services import billing_rules
    refusal = (billing_rules.start_refusal(body.year, body.month)
               or billing_rules.end_refusal(body.year, body.month, project, assignment))
    if refusal:
        raise HTTPException(status_code=400, detail=refusal)
    duplicate = db.execute(
        select(Timesheet).where(
            Timesheet.project_id == body.project_id,
            Timesheet.employee_id == body.employee_id,
            Timesheet.month == body.month,
            Timesheet.year == body.year,
        )
    ).scalars().first()
    if duplicate:
        db.refresh(duplicate)
        entries = db.execute(
            select(TimesheetEntry).where(TimesheetEntry.timesheet_id == duplicate.id)
            .order_by(TimesheetEntry.entry_date)
        ).scalars().all()
        return envelope(
            data=timesheet_detail_out(db, duplicate, entries),
            message="Timesheet already exists for this period",
        )
    ts = new_draft_sheet(db, project, assignment, body.year, body.month, user.id,
                         generate_days=body.generate_days)
    db.commit()
    db.refresh(ts)
    entries = db.execute(
        select(TimesheetEntry).where(TimesheetEntry.timesheet_id == ts.id)
        .order_by(TimesheetEntry.entry_date)
    ).scalars().all()
    return envelope(
        data=timesheet_detail_out(db, ts, entries) if entries else timesheet_out(ts),
        message="Timesheet created",
    )


@router.get("")
def list_timesheets(
    project_id: int | None = None,
    employee_id: int | None = None,
    month: int | None = None,
    year: int | None = None,
    status: str | None = None,
    all_history: bool = False,
    params: PageParams = Depends(page_params),
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(get_current_user),
    _acc: CurrentUser = Depends(TS_VIEW),
):
    from services import billing_rules

    stmt = select(Timesheet).order_by(Timesheet.id.desc())
    if not all_history:
        # 23 Oct 2026: from the data start work month (Settings ▸ Billing).
        stmt = stmt.where(billing_rules.work_month_clause(Timesheet.year, Timesheet.month))
    if not _can_manage_sheets(user):
        emp = employee_for_user(db, user.id)
        if not emp:
            return envelope(data=[], meta={"page": params.page, "limit": params.limit,
                                           "total": 0, "pages": 0})
        stmt = stmt.where(Timesheet.employee_id == emp.id)
    if project_id is not None:
        stmt = stmt.where(Timesheet.project_id == project_id)
    if employee_id is not None:
        stmt = stmt.where(Timesheet.employee_id == employee_id)
    if month is not None:
        stmt = stmt.where(Timesheet.month == month)
    if year is not None:
        stmt = stmt.where(Timesheet.year == year)
    # Status pills (20 Oct 2026 list redesign): counts over every filter EXCEPT
    # the status, so each pill says what clicking it lists. One grouped query.
    base_for_counts = stmt
    if status:
        try:
            stmt = stmt.where(Timesheet.status == TimesheetStatus(status))
        except ValueError:
            raise HTTPException(status_code=400, detail=f"Invalid status: {status}")
    items, meta = paginate(db, stmt, params.page, params.limit)
    try:
        sub = base_for_counts.order_by(None).subquery()
        grouped = db.execute(select(sub.c.status, func.count()).group_by(sub.c.status)).all()
        meta = {**(meta or {}), "status_counts": {
            getattr(s, "value", s): int(n) for s, n in grouped}}
    except Exception:  # noqa: BLE001 — counts are a convenience, never a failure
        pass
    rows = [timesheet_out(ts) for ts in items]
    # Invoice state on every row (one query): the list shows the Proforma /
    # invoice number, or the parts and what is left on a split sheet (0141).
    from services.timesheets import _invoice_map, billing_progress, invoice_ref, live_invoices
    inv_map = _invoice_map(db, [ts.id for ts in items])
    by_id = {ts.id: ts for ts in items}
    for r in rows:
        invs = inv_map.get(r["id"], [])
        first = (live_invoices(invs) or invs or [None])[0]
        r["invoice"] = invoice_ref(first)
        if invs:
            prog = billing_progress(None, by_id[r["id"]], invs)
            r["billing"] = {"parts": len([i for i in invs if i.split_no is not None]),
                            "split": prog["split"], "fully_billed": prog["fully_billed"],
                            "remaining": prog["remaining"]}
    # Names on LIST rows, server-side (31 Aug 2026, user bug report): the page
    # used to resolve names from a client fetch of /api/employees?limit=100 —
    # with 289 employees, anyone past the first page rendered as "#400".
    # Batched: one query per page for employees, one for projects.
    emp_ids = {r["employee_id"] for r in rows if r.get("employee_id")}
    proj_ids = {r["project_id"] for r in rows if r.get("project_id")}
    from services.timesheets import employee_display_name
    emp_names = {e.id: employee_display_name(e) for e in db.execute(
        select(Employee).where(Employee.id.in_(emp_ids))).scalars().all()} if emp_ids else {}
    proj_rows = db.execute(
        select(Project.id, Project.name, Project.customer_id, Customer.name)
        .join(Customer, Customer.id == Project.customer_id, isouter=True)
        .where(Project.id.in_(proj_ids))).all() if proj_ids else []
    proj_names = {pid: name for pid, name, _, _ in proj_rows}
    # Customer on every row (14 Sep 2026): the Projects hub groups the tab by customer.
    proj_cust = {pid: (cid, cname) for pid, _, cid, cname in proj_rows}
    for r in rows:
        r["employee_name"] = emp_names.get(r.get("employee_id"))
        r["project_name"] = proj_names.get(r.get("project_id"))
        cid, cname = proj_cust.get(r.get("project_id"), (None, None))
        r["customer_id"] = cid
        r["customer_name"] = cname
    meta = {**(meta or {}), "data_start": None if all_history else billing_rules.data_start_meta()}
    return envelope(data=rows, meta=meta)


# ---------------------------------------------------------------- period

from pydantic import BaseModel as _PeriodBase  # noqa: E402


class PeriodIn(_PeriodBase):
    start_date: date
    end_date: date
    # 20 Oct 2026: when an OPEN neighbouring sheet (Draft / Rejected, nothing
    # invoiced) already covers some of these days, shorten it and MOVE those
    # days — hours, leave and all — onto this sheet instead of refusing.
    adjust_neighbours: bool = False
    # 20 Oct 2026: days this change REMOVES go to the open sheet right next to
    # them (April takes 21–31 Mar when March shrinks to 20 Mar) instead of
    # being deleted with their hours.
    hand_over_removed: bool = False


# --- Excel bulk import (26 Aug 2026) ---------------------------------------
# NOTE: literal routes — declared before every /{timesheet_id} sibling.

_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_TS_IMPORT_HEADERS = ["Date", "Hours Worked", "Status", "Leave Type",
                      "Leave Period", "Location", "Remarks"]
_TS_STATUS_MAP = {s.value.lower().replace("_", " "): s for s in AttendanceStatus}


@router.get("/import-template")
def timesheet_import_template(db: Session = Depends(get_crm_db),
                              user: CurrentUser = Depends(TS_VIEW)):
    """Fillable .xlsx for the bulk timesheet import — one row per day. Rows
    can span several months; the importer splits them into monthly sheets."""
    import io
    from fastapi import Response
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from models import LeavePolicyType

    wb = Workbook()
    ws = wb.active
    ws.title = "Timesheet"
    head_font = Font(bold=True, color="FFFFFF")
    head_fill = PatternFill("solid", fgColor="2563EB")
    hints = [
        "Required · DD/MM/YYYY or an Excel date",
        "Number, e.g. 8 or 8.5",
        "Present / Absent / Half Day / Leave / Holiday / Week Off — blank keeps the auto-generated day",
        "Required when Status is Leave — name from the Reference sheet",
        "Full / Half AM / Half PM (default Full)",
        "Onsite / Remote (default Onsite)",
        "Optional note (saved as the leave reason)",
    ]
    for col, header in enumerate(_TS_IMPORT_HEADERS, start=1):
        c = ws.cell(row=1, column=col, value=header)
        c.font = head_font
        c.fill = head_fill
        c.alignment = Alignment(vertical="center")
        ws.column_dimensions[c.column_letter].width = max(16, len(header) + 4)
    hint_font = Font(italic=True, color="64748B")
    for col, hint in enumerate(hints, start=1):
        ws.cell(row=2, column=col, value=hint).font = hint_font
    ws.freeze_panes = "A2"

    ref = wb.create_sheet("Reference")
    ref.cell(row=1, column=1, value="Leave Types").font = Font(bold=True)
    names = db.execute(select(LeavePolicyType.name).order_by(LeavePolicyType.name)).scalars().all()
    for i, name in enumerate(names, start=2):
        ref.cell(row=i, column=1, value=name)
    ref.column_dimensions["A"].width = 32

    buf = io.BytesIO()
    wb.save(buf)
    return Response(buf.getvalue(), media_type=_XLSX_MIME,
                    headers={"Content-Disposition": 'attachment; filename="timesheet-import-template.xlsx"'})


def _attach_import_source(db: Session, user: CurrentUser, file: UploadFile, content: bytes,
                          timesheet_ids: list[int]) -> None:
    """Attach the uploaded file to every sheet it touched (27 Aug 2026): the
    original is then visible in each sheet's Attachments section, so whoever
    verifies the grid can open the source right on the timesheet page. Stored
    once on disk; one attachment row per sheet; the same file re-imported into
    the same sheet adds no duplicate. Best-effort: a failure here must never
    undo a successful import."""
    if not timesheet_ids:
        return
    try:
        import hashlib
        import uuid as _uuid

        from services.crm_common import CRM_UPLOAD_DIR, safe_upload_extension
        target_dir = CRM_UPLOAD_DIR / "timesheets"
        target_dir.mkdir(parents=True, exist_ok=True)
        ext = safe_upload_extension(file.filename or "import.bin")
        stored = target_dir / f"{_uuid.uuid4().hex}{ext}"
        stored.write_bytes(content)
        src_url = f"/api/crm-files/timesheets/{stored.name}"
        src_sha = hashlib.sha256(content).hexdigest()
        for tid in timesheet_ids:
            _ts = db.get(Timesheet, tid)
            if _ts is None:
                continue
            dupe = db.execute(select(TimesheetAttachment).where(
                TimesheetAttachment.timesheet_id == tid,
                TimesheetAttachment.file_sha256 == src_sha,
            )).scalars().first()
            if dupe:
                continue
            db.add(TimesheetAttachment(
                timesheet_id=tid, file_url=src_url,
                file_name=f"Imported source — {file.filename or 'import'}",
                file_sha256=src_sha, file_size=len(content),
                kind="import_source", uploaded_by=user.id,
            ))
            if not _ts.file_attachment_url:
                _ts.file_attachment_url = src_url
            log_activity(db, TimesheetActivityLog, "timesheet_id", tid, user.id,
                         "ATTACHMENT_ADDED",
                         f"Import source file attached: {file.filename or 'import'}")
        db.commit()
    except Exception:
        db.rollback()


@router.post("/bulk-import")
def timesheet_bulk_import(
    project_id: int,
    employee_id: int,
    file: UploadFile = File(...),
    year: int | None = None,
    month: int | None = None,
    timesheet_id: int | None = None,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(get_current_user),
    _acc: CurrentUser = Depends(TS_EDIT),
):
    """Import timesheet data for ONE employee on ONE project.

    ``timesheet_id`` (20 Oct 2026, "Fill from file" on a sheet): every day the
    file gives inside THAT sheet's period goes onto that sheet — a 21 Feb –
    20 Mar sheet takes its February days too, instead of them being pushed
    onto the February sheet by calendar month.

    An .xlsx (template or customer matrix) is PARSED: rows may span months;
    each month becomes (or reuses) a Draft sheet with its full day grid
    generated, then the file's rows are applied through the EXACT same path
    as the entry editor — so billables, leave balances, comp-off and activity
    logs all behave identically. Submitted/Approved months are skipped.

    A PDF is READ the same way (25 Sep 2026, Sales request): its tables and
    text lines go through `services.timesheet_import` — the customer matrix
    (a date row, then the code row, weekday rows in between are skipped) or a
    day-per-row list. `year`/`month` complete bare day numbers (1 2 3 …) and
    are required only when nothing in the file says which month it is. A PDF
    with nothing readable (a scan) and any other allowed file (image, Word…)
    is ATTACHED to that month's Draft sheet instead, as before. The original
    file is always attached to every sheet it filled.
    """
    import io as _io
    from openpyxl import load_workbook

    from services import timesheet_import as tsi

    content = file.file.read()
    if len(content) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File too large (max 5 MB)")
    fname = (file.filename or "").lower()
    is_xlsx, is_pdf = fname.endswith(".xlsx"), fname.endswith(".pdf")
    if not (is_xlsx or is_pdf):
        return _attach_only_import(db, user, _acc, file, content, project_id, employee_id, year, month)
    if month is not None and not 1 <= month <= 12:
        raise HTTPException(status_code=400, detail="Month must be 1–12")

    target: Timesheet | None = None
    target_window: tuple[date, date] | None = None
    if timesheet_id is not None:
        from services.timesheets import sheet_period_bounds as _bounds
        target = get_timesheet_or_404(db, timesheet_id)
        if target.project_id != project_id or target.employee_id != employee_id:
            raise HTTPException(status_code=400, detail="That timesheet belongs to another employee or project")
        if target.status not in EDITABLE_STATUSES:
            raise HTTPException(status_code=409, detail=(
                f"This timesheet is {getattr(target.status, 'value', target.status)} — "
                "it can only be filled while Draft or Rejected"))
        _t_pe = db.get(ProjectEmployee, target.project_employee_id) if target.project_employee_id else None
        target_window = _bounds(target, _t_pe)
        year, month = target.year, target.month

    ws = None
    if is_xlsx:
        try:
            wb = load_workbook(_io.BytesIO(content), data_only=True)
        except Exception:
            raise HTTPException(status_code=400,
                                detail="Not a readable .xlsx file — download the template and fill it in")
        ws = wb["Timesheet"] if "Timesheet" in wb.sheetnames else wb.active
        grids = tsi.xlsx_grids(wb)
    else:
        grids = tsi.pdf_grids(content)

    def _cell(v):
        return "" if v is None else str(v).strip()

    def _parse_day(v, row_no: int) -> date:
        d = tsi.parse_date(v)
        if d is None:
            raise ValueError(f"Row {row_no}: cannot read the date '{_cell(v)}' — use DD/MM/YYYY")
        return d

    # Our own template is recognised by its header row; every other layout
    # (customer matrix, day list, PDF) goes through services.timesheet_import.
    is_template = bool(is_xlsx and ws is not None and ws.max_row and [
        _cell(c.value).lower() for c in ws[1][:3]] == [h.lower() for h in _TS_IMPORT_HEADERS[:3]])

    # Present hours come from the project's own policy (max hrs/day, else 8) —
    # a code carries a status, not hours.
    from services.timesheets import default_hours_worked
    _proj_row = db.get(Project, project_id)
    _full_hours = default_hours_worked(
        _proj_row, _project_branch(db, _proj_row) if _proj_row else None,
        effective_billing_policy(db, _proj_row) if _proj_row else None)
    _hours_for = {"full": _full_hours, "half": _full_hours / 2, "none": Decimal("0")}

    # ---- parse every row up front so a bad file fails BEFORE any DB write --
    parsed: dict[tuple[int, int], list[TimesheetEntryIn]] = {}
    failed_rows: list[dict] = []

    day_marks = [] if is_template else tsi.read_day_marks(grids, year, month, window=target_window)
    for mark in day_marks:
        d, code = mark.day, mark.code
        mapped = tsi.status_for(code) if code else None
        if mapped is not None:
            att, kind = mapped
            hours = mark.hours if (mark.hours is not None and kind != "none") else _hours_for[kind]
        elif not code and mark.hours is not None and mark.hours > 0:
            att, hours = AttendanceStatus.PRESENT, mark.hours       # an hours-only sheet
        elif not code:
            continue  # unmarked day — keep whatever the generated grid says
        else:
            failed_rows.append({"row": 0, "error": f"{d.isoformat()}: unknown code '{code}' "
                                "(use P / WO / H / L / A / HD)"})
            continue
        parsed.setdefault((d.year, d.month), []).append(TimesheetEntryIn(
            entry_date=d,
            hours_worked=hours,
            attendance_status=att,
            leave_period="Full" if att == AttendanceStatus.LEAVE else None,
            location=EntryLocation.ONSITE,
        ))

    if is_pdf and not day_marks:
        # Scanned / free-form PDF: nothing readable — keep it as evidence on
        # the month's sheet (needs the month) exactly as before.
        return _attach_only_import(db, user, _acc, file, content, project_id, employee_id, year, month,
                                   note="no day-by-day attendance could be read from this PDF")

    row_no = 1
    for raw in ws.iter_rows(min_row=2, values_only=True) if is_template else []:
        row_no += 1
        raw = list(raw) + [None] * (len(_TS_IMPORT_HEADERS) - len(raw))
        date_v, hours_v, status_v, ltype_v, lperiod_v, loc_v, remark_v = raw[:7]
        if not _cell(date_v) and not _cell(hours_v) and not _cell(status_v):
            continue  # blank / hint row
        try:
            d = _parse_day(date_v, row_no)
            hours = Decimal(_cell(hours_v).replace(",", "") or "0")
            if hours < 0 or hours > 24:
                raise ValueError(f"Row {row_no}: Hours Worked must be between 0 and 24")
            status_s = _cell(status_v).lower().replace("_", " ").replace("-", " ")
            if not status_s and not _cell(hours_v):
                continue  # nothing to override for this day — keep the generated row
            att = _TS_STATUS_MAP.get(status_s) if status_s else AttendanceStatus.PRESENT
            if att is None:
                raise ValueError(f"Row {row_no}: Status '{_cell(status_v)}' is not valid "
                                 "(Present / Absent / Half Day / Leave / Holiday / Week Off)")
            ltype = _cell(ltype_v) or None
            if att == AttendanceStatus.LEAVE and not ltype:
                raise ValueError(f"Row {row_no}: Leave Type is required when Status is Leave")
            lperiod_s = _cell(lperiod_v).lower().replace("_", " ")
            lperiod = {"": None, "full": "Full", "half am": "Half_AM",
                       "half pm": "Half_PM", "half": "Half_AM"}.get(lperiod_s, "INVALID")
            if lperiod == "INVALID":
                raise ValueError(f"Row {row_no}: Leave Period must be Full / Half AM / Half PM")
            loc_s = _cell(loc_v).lower()
            location = (EntryLocation.REMOTE if loc_s.startswith("rem")
                        else EntryLocation.ONSITE)
            item = TimesheetEntryIn(
                entry_date=d,
                hours_worked=hours,
                attendance_status=att,
                leave_type=ltype,
                leave_period=lperiod,
                leave_reason=(_cell(remark_v)[:255] or None),
                location=location,
            )
            month_items = parsed.setdefault((d.year, d.month), [])
            if any(x.entry_date == d for x in month_items):
                raise ValueError(f"Row {row_no}: duplicate date {d.isoformat()} in the file")
            month_items.append(item)
        except ValueError as exc:
            failed_rows.append({"row": row_no, "error": str(exc)})
        except Exception as exc:
            failed_rows.append({"row": row_no, "error": f"Row {row_no}: {exc}"})
    if not parsed and not failed_rows:
        raise HTTPException(status_code=400, detail=(
            "No attendance could be read from this file. Use the template, or a sheet with a row of "
            "dates and a row of codes (P / WO / H / L / A / HD) under it"))

    # ---- header-vs-dates year mismatch (31 Aug 2026, user file) -----------
    # Real customer sheets carry a header block ("Year 2025 / Month Dec")
    # while the DATE ROW was dragged out with the wrong year (Dec-2026).
    # When the dates land in the FUTURE but the header declares a valid past
    # period for the SAME month, trust the header: shift the dates and say so
    # in the result. Anything ambiguous is left alone for the future-period
    # guard to reject loudly.
    year_corrections: dict[tuple[int, int], str] = {}
    _hdr = tsi.header_period(grids)
    if _hdr:
        _hy, _hm = _hdr
        _today = date.today()
        for (_y, _m) in sorted(parsed.keys()):
            if (_m == _hm and _y != _hy
                    and (_y, _m) > (_today.year, _today.month)
                    and (_hy, _hm) <= (_today.year, _today.month)):
                _items = parsed.pop((_y, _m))
                _fixed = []
                for _it in _items:
                    try:
                        _nd = _it.entry_date.replace(year=_hy)
                    except ValueError:
                        continue  # Feb-29 → no such day in the header year
                    _fixed.append(_it.model_copy(update={"entry_date": _nd}))
                parsed.setdefault((_hy, _hm), []).extend(_fixed)
                year_corrections[(_hy, _hm)] = (
                    f"File dates said {period_label(_y, _m)} but the header says "
                    f"{_hy} — imported as {period_label(_hy, _hm)}")

    if target is not None:
        # One sheet: every day of the file inside its period, whatever the
        # calendar month. Days outside the period are named, not lost silently.
        every = [it for items in parsed.values() for it in items]
        inside = [it for it in every if target_window[0] <= it.entry_date <= target_window[1]]
        outside = len(every) - len(inside)
        parsed = {(target.year, target.month): inside} if inside else {}
        if outside:
            failed_rows.append({"row": 0, "error": (
                f"{outside} day(s) in the file fall outside this sheet's period "
                f"({target_window[0].strftime('%d-%b-%Y')} – {target_window[1].strftime('%d-%b-%Y')}) "
                "and were left alone")})
        if not inside:
            raise HTTPException(status_code=400, detail=(
                "None of the days in this file fall inside this sheet's period "
                f"({target_window[0].strftime('%d-%b-%Y')} – {target_window[1].strftime('%d-%b-%Y')})"))
        year_corrections = {}

    # ---- one month at a time: get-or-create the Draft sheet, apply rows ----
    months: list[dict] = []
    for (year, month) in sorted(parsed.keys()):
        items = sorted(parsed[(year, month)], key=lambda x: x.entry_date)
        label = period_label(year, month)
        if (year, month) in year_corrections:
            label = f"{label} ({year_corrections[(year, month)]})"
        try:
            if target is not None:
                ts_id = target.id
            else:
                created = create_timesheet(
                    TimesheetCreate(project_id=project_id, employee_id=employee_id,
                                    year=year, month=month, generate_days=True),
                    db=db, user=user, _acc=_acc,
                )
                ts_id = created["data"]["id"]
            ts = db.get(Timesheet, ts_id)
            if ts.status not in EDITABLE_STATUSES:
                months.append({"period": label, "timesheet_id": ts_id, "applied": 0,
                               "skipped": f"Sheet is {getattr(ts.status, 'value', ts.status)} — locked"})
                continue
            # Clamp to the employee's window on the project — historic days
            # before the PE onboarding date would 400 the whole month. Report
            # the clamp loudly: the usual cause is an onboarding date left as
            # "today" when the mapping was created.
            from services.timesheets import sheet_period_bounds
            pe_row = db.get(ProjectEmployee, ts.project_employee_id) if ts.project_employee_id else None
            win_start, win_end = sheet_period_bounds(ts, pe_row)
            in_window = [it for it in items if win_start <= it.entry_date <= win_end]
            clamped = len(items) - len(in_window)
            note = (f"{clamped} day(s) outside the employee's project window "
                    f"({win_start.isoformat()} – {win_end.isoformat()}) skipped — "
                    "fix the Project Employee onboarding date if history should count"
                    if clamped else None)
            if not in_window:
                months.append({"period": label, "timesheet_id": ts_id, "applied": 0,
                               "skipped": note or "No days fall inside the employee's project window"})
                continue
            upsert_entries(ts_id, in_window, db=db, user=user, _acc=_acc)
            # Repair pass: imported months whose PRE-EXISTING grid misclassified
            # weekends (Absent + LOP on Sat/Sun) come out clean.
            _ts_obj = db.get(Timesheet, ts_id)
            if _ts_obj is not None:
                _reclassify_sheet_days(db, _ts_obj, user)
                db.commit()
            counts: dict[str, int] = {}
            for it in in_window:
                k = it.attendance_status.value if it.attendance_status else "Present"
                counts[k] = counts.get(k, 0) + 1
            months.append({"period": label, "timesheet_id": ts_id, "applied": len(in_window),
                           "skipped": note, "counts": counts})
        except HTTPException as exc:
            db.rollback()
            months.append({"period": label, "timesheet_id": None, "applied": 0,
                           "skipped": str(exc.detail)})
        except Exception as exc:
            db.rollback()
            months.append({"period": label, "timesheet_id": None, "applied": 0,
                           "skipped": f"Failed: {exc}"})

    _attach_import_source(db, user, file, content,
                          [m["timesheet_id"] for m in months if m.get("timesheet_id")])

    ok = [m for m in months if not m["skipped"]]
    summary = (f"{len(ok)} month(s) imported"
               + (f" · {len(months) - len(ok)} skipped" if len(months) != len(ok) else "")
               + (f" · {len(failed_rows)} row(s) failed" if failed_rows else ""))
    return envelope({"months": months, "failed_rows": failed_rows, "summary": summary},
                    message=summary)


def _attach_only_import(db: Session, user: CurrentUser, _acc: CurrentUser, file: UploadFile,
                        content: bytes, project_id: int, employee_id: int,
                        year: int | None, month: int | None, note: str | None = None):
    """The unreadable branch of bulk-import (Word, images, scanned PDFs):
    get-or-create the month's Draft sheet and attach the file to it. Returns
    the same `{months, …}` shape as the parsing branch so the import dialog
    needs one result renderer. `note` says why nothing was read."""
    from services.crm_common import safe_upload_extension
    safe_upload_extension(file.filename or "")        # 400 for a type we never store
    if not (year and month):
        raise HTTPException(status_code=400, detail=(
            f"{(note or 'this file cannot be read day by day').capitalize()} — choose the month it "
            "belongs to and it will be attached to that month's sheet"))
    if not 1 <= month <= 12:
        raise HTTPException(status_code=400, detail="Month must be 1–12")
    created = create_timesheet(
        TimesheetCreate(project_id=project_id, employee_id=employee_id,
                        year=year, month=month, generate_days=True),
        db=db, user=user, _acc=_acc,
    )
    ts_id = created["data"]["id"]
    ts = db.get(Timesheet, ts_id)
    label = period_label(year, month)
    if ts.status not in EDITABLE_STATUSES:
        raise HTTPException(status_code=409,
                            detail=f"{label} is {getattr(ts.status, 'value', ts.status)} — locked; "
                                   "attach the file from the sheet's Attachments section instead")
    _attach_import_source(db, user, file, content, [ts_id])
    summary = (f"{file.filename or 'File'} attached to {label}"
               + (f" ({note})" if note else "") + " — fill the day grid in the editor")
    return envelope({"months": [{"period": label, "timesheet_id": ts_id, "applied": 0,
                                 "skipped": None, "attached": True}],
                     "failed_rows": [], "summary": summary}, message=summary)


def _reclassify_sheet_days(db: Session, ts: Timesheet, user: CurrentUser) -> int:
    """Weekend/holiday repair (27 Aug 2026): re-derive every entry's day type
    from the CURRENT billing policy. Sheets generated before a policy was
    configured (or by legacy paths) carry Sat/Sun as WORKING days, so an
    untouched weekend reads Absent + LOP 1.0 — seen live on the Harman July
    sheets. Only untouched days (no hours, no leave) have their attendance
    corrected; real entered work on a weekend is preserved (it becomes a
    worked week-off and the billing ladder handles it).
    Returns how many entries changed. Caller commits."""
    from decimal import Decimal as _D

    from services.timesheets import (
        classify_calendar_day, compute_billables, effective_billing_policy,
        resolve_timesheet_display_branch,
    )

    project = db.get(Project, ts.project_id)
    pe = db.get(ProjectEmployee, ts.project_employee_id) if ts.project_employee_id else None
    branch = resolve_timesheet_display_branch(db, project, pe=pe)
    policy = effective_billing_policy(db, project, pe=pe, branch=branch)
    holiday_dates = sheet_holiday_dates(db, project, ts, pe)
    entries = db.execute(
        select(TimesheetEntry).where(TimesheetEntry.timesheet_id == ts.id)
    ).scalars().all()
    fixed = 0
    for e in entries:
        day_type, is_working, def_att, _hours = classify_calendar_day(
            e.entry_date, holiday_dates, week_off_days=policy.week_off_days)
        changed = False
        if getattr(e, "day_type", None) != day_type or bool(e.is_working) != is_working:
            e.day_type = day_type
            e.is_working = is_working
            changed = True
        hours_now = _D(str(e.hours_worked or 0))
        untouched = (not e.leave_type) and hours_now == 0 and e.attendance_status in (
            AttendanceStatus.ABSENT, AttendanceStatus.PRESENT,
            AttendanceStatus.WEEK_OFF, AttendanceStatus.HOLIDAY)
        if not is_working and untouched and e.attendance_status != def_att:
            e.attendance_status = def_att
            changed = True
        if changed:
            bh, bd = compute_billables(
                is_working=e.is_working, hours_worked=hours_now,
                attendance_status=e.attendance_status, leave_period=e.leave_period,
                project=project, policy=policy)
            e.billable_hours, e.billable_days = bh, bd
            fixed += 1
    return fixed


@router.post("/{timesheet_id}/reclassify-days")
def reclassify_days(
    timesheet_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(get_current_user),
    _acc: CurrentUser = Depends(TS_EDIT),
):
    """Repair a Draft/Rejected sheet whose weekends/holidays were classified
    as working days (Absent + LOP) — see _reclassify_sheet_days."""
    ts = db.get(Timesheet, timesheet_id)
    if ts is None:
        raise HTTPException(status_code=404, detail="Timesheet not found")
    if ts.status not in EDITABLE_STATUSES:
        raise HTTPException(status_code=400,
                            detail="Only Draft or Rejected sheets can be reclassified")
    fixed = _reclassify_sheet_days(db, ts, user)
    if fixed:
        log_activity(db, TimesheetActivityLog, "timesheet_id", ts.id, user.id,
                     "DAYS_RECLASSIFIED",
                     f"{fixed} day(s) re-derived from the billing policy "
                     "(week-offs/holidays corrected)")
    db.commit()
    return envelope({"fixed": fixed},
                    message=(f"{fixed} day(s) corrected" if fixed
                             else "All days already match the policy"))


@router.patch("/{timesheet_id}/period")
def update_period(
    timesheet_id: int,
    body: PeriodIn,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(get_current_user),
    _acc: CurrentUser = Depends(TS_EDIT),
):
    """Adjust ONE sheet's start/end window (Draft/Rejected only).

    The window normally derives from the PE's onboarding/exit dates; this is
    the deliberate per-sheet override for transfers, unpaid gaps and
    corrections. The day grid follows the new window immediately:

    * days newly inside the window are generated (holiday/week-off aware),
    * days now outside it are DELETED — with their hours, which is exactly
      what shrinking the period means. The activity log records the change,
      and comp-off is re-accrued so a removed weekend claws its credit back.
    """
    from services.timesheets import (
        pe_period_bounds, sheet_period_bounds,
    )

    ts = get_timesheet_or_404(db, timesheet_id)
    _require_owner_or(db, user, ts, "HR", "Finance", "RMG", "Sales", "Sales_Head")
    if ts.status not in EDITABLE_STATUSES:
        raise HTTPException(status_code=400,
                            detail="The period can only be edited while the timesheet is Draft or Rejected")

    # Cross-month periods are allowed (19 Oct 2026): "the March timesheet runs
    # 20 Feb – 20 Mar". The window must still touch its own month, stay within
    # MAX_PERIOD_DAYS and never share a day with another sheet of this
    # employee on this project — one day, one sheet.
    problem = period_window_error(ts.year, ts.month, body.start_date, body.end_date)
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    pe = db.get(ProjectEmployee, ts.project_employee_id) if ts.project_employee_id else None
    # Days before the employee joined / after they left would be pre-filled as
    # working days and billed (20 Oct 2026, "amount wrong").
    emp_row = db.get(Employee, ts.employee_id)
    out_of_assignment = assignment_window_error(
        pe, body.start_date, body.end_date, employee_display_name(emp_row) or "The employee")
    if out_of_assignment:
        raise HTTPException(status_code=400, detail=out_of_assignment)
    old_start, old_end = sheet_period_bounds(ts, pe)
    handed = (_hand_over_removed_days(db, user, ts, old_start, old_end, body.start_date, body.end_date)
              if body.hand_over_removed else [])
    moved_in = _take_days_from_neighbours(db, user, ts, body.start_date, body.end_date,
                                          allowed=body.adjust_neighbours)
    # Store NULL when the override equals the derived window — the sheet then
    # keeps following the PE record if HR later corrects onboarding/exit.
    derived = pe_period_bounds(ts.year, ts.month, pe)
    ts.period_start_date = None if body.start_date == derived[0] else body.start_date
    ts.period_end_date = None if body.end_date == derived[1] else body.end_date

    project = db.get(Project, ts.project_id)
    existing = {
        e.entry_date: e
        for e in db.execute(
            select(TimesheetEntry).where(TimesheetEntry.timesheet_id == ts.id)
        ).scalars().all()
    }
    removed = 0
    for d, row in list(existing.items()):
        if not (body.start_date <= d <= body.end_date):
            db.delete(row)
            del existing[d]
            removed += 1
    added = 0
    if project is not None:
        holiday_dates = holidays_for_project_range(db, project, body.start_date, body.end_date)
        ensure_project_branch_id(db, project, pe=pe)
        policy = effective_billing_policy(db, project, pe=pe)
        branch = resolve_timesheet_display_branch(db, project, pe=pe)
        for d in date_range(body.start_date, body.end_date):
            if d not in existing:
                db.add(build_generated_entry(
                    timesheet_id=ts.id, d=d, holiday_dates=holiday_dates,
                    project=project, policy=policy, branch=branch,
                ))
                added += 1
    db.flush()
    entries = db.execute(
        select(TimesheetEntry).where(TimesheetEntry.timesheet_id == ts.id)
        .order_by(TimesheetEntry.entry_date)
    ).scalars().all()
    # Removed weekend work must claw back its real-time comp-off credit.
    accrue_comp_off(db, ts, entries)
    moved_note = "".join(f"; {n} day{'s' if n != 1 else ''} moved from {label}"
                         for label, n in moved_in)
    moved_note += "".join(f"; {n} day{'s' if n != 1 else ''} handed to {label}"
                          for label, n in handed)
    log_activity(
        db, TimesheetActivityLog, "timesheet_id", ts.id, user.id, "PERIOD_CHANGED",
        f"Period {old_start.isoformat()}–{old_end.isoformat()} → "
        f"{body.start_date.isoformat()}–{body.end_date.isoformat()} "
        f"(+{added} day{'s' if added != 1 else ''}, -{removed}{moved_note})")
    db.commit()
    db.refresh(ts)
    message = "Timesheet period updated"
    notes = ([f"{n} day{'s' if n != 1 else ''} moved over from {label}" for label, n in moved_in]
             + [f"{n} day{'s' if n != 1 else ''} handed to {label} with their hours" for label, n in handed])
    if notes:
        message += " — " + ", ".join(notes)
    return envelope(data=timesheet_detail_out(db, ts, entries), message=message)


def _hand_over_removed_days(db: Session, user: CurrentUser, ts: Timesheet, old_start: date, old_end: date,
                            start: date, end: date) -> list[tuple[str, int]]:
    """Days the new period drops go to the OPEN sheet right next to them, with
    what was typed on them: the tail (after ``end``) to the next sheet when it
    starts the day after ``old_end``, the head (before ``start``) to the
    previous sheet when it ends the day before ``old_start``. A locked or
    absent neighbour → nothing moves (the days are deleted as before)."""
    from datetime import timedelta

    from services.timesheets import pe_period_bounds
    out: list[tuple[str, int]] = []
    sides = []
    if end < old_end:
        sides.append(("tail", end + timedelta(days=1), old_end))
    if start > old_start:
        sides.append(("head", old_start, start - timedelta(days=1)))
    for side, d_from, d_to in sides:
        probe = (old_end + timedelta(days=1)) if side == "tail" else (old_start - timedelta(days=1))
        hit = next((t for t in overlapping_sheets(db, ts, probe, probe)), None)
        if hit is None:
            continue
        other, o_start, o_end = hit
        if not sheet_is_open(db, other):
            continue
        label = period_label(other.year, other.month)
        new_start, new_end = (d_from, o_end) if side == "tail" else (o_start, d_to)
        problem = period_window_error(other.year, other.month, new_start, new_end)
        if problem:
            raise HTTPException(status_code=409, detail=(
                f"{label} timesheet cannot take {d_from.strftime('%d-%b-%Y')} – {d_to.strftime('%d-%b-%Y')}: "
                f"{problem}. Untick “give the removed days to {label}” to delete them instead"))
        o_pe = db.get(ProjectEmployee, other.project_employee_id) if other.project_employee_id else None
        derived = pe_period_bounds(other.year, other.month, o_pe)
        other.period_start_date = None if new_start == derived[0] else new_start
        other.period_end_date = None if new_end == derived[1] else new_end
        theirs = {e.entry_date for e in db.execute(
            select(TimesheetEntry).where(TimesheetEntry.timesheet_id == other.id)).scalars()}
        count = 0
        for row in db.execute(select(TimesheetEntry).where(
                TimesheetEntry.timesheet_id == ts.id,
                TimesheetEntry.entry_date >= d_from, TimesheetEntry.entry_date <= d_to)).scalars().all():
            if row.entry_date in theirs:
                continue
            row.timesheet_id = other.id
            count += 1
        db.flush()
        rest = db.execute(select(TimesheetEntry).where(TimesheetEntry.timesheet_id == other.id)
                          .order_by(TimesheetEntry.entry_date)).scalars().all()
        accrue_comp_off(db, other, rest)
        log_activity(
            db, TimesheetActivityLog, "timesheet_id", other.id, user.id, "PERIOD_CHANGED",
            f"Period {o_start.isoformat()}–{o_end.isoformat()} → {new_start.isoformat()}–"
            f"{new_end.isoformat()} ({count} day{'s' if count != 1 else ''} handed over from "
            f"{period_label(ts.year, ts.month)})")
        out.append((label, count))
    return out


@router.get("/{timesheet_id}/period-options")
def get_period_options(
    timesheet_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(get_current_user),
    _acc: CurrentUser = Depends(TS_VIEW),
):
    """The sheets either side, the employee's dates on the project and the
    free span — so the Change-period dialog never offers a period that would
    be refused."""
    ts = get_timesheet_or_404(db, timesheet_id)
    return envelope(data=period_options(db, ts))


def _take_days_from_neighbours(db: Session, user: CurrentUser, ts: Timesheet,
                               start: date, end: date, *, allowed: bool) -> list[tuple[str, int]]:
    """Make start..end free for ``ts``. A LOCKED neighbour (submitted,
    approved or invoiced) refuses with the dates that are free; an OPEN one is
    shortened — only when ``allowed`` — and its days in the span are MOVED to
    ``ts`` with their hours and leave, never re-typed. Returns
    [(neighbour label, days moved)]."""
    from datetime import timedelta

    from services.timesheets import pe_period_bounds

    clashes = overlapping_sheets(db, ts, start, end)
    if not clashes:
        return []
    for other, o_start, o_end in clashes:
        label = period_label(other.year, other.month)
        if not sheet_is_open(db, other):
            status = getattr(other.status, "value", other.status)
            if o_end < date(ts.year, ts.month, 1):
                hint = f"start this sheet on {(o_end + timedelta(days=1)).strftime('%d-%b-%Y')} or later"
            else:
                hint = f"end this sheet on {(o_start - timedelta(days=1)).strftime('%d-%b-%Y')} or earlier"
            raise HTTPException(status_code=409, detail=(
                f"{label} timesheet ({status}) already covers {o_start.strftime('%d-%b-%Y')} to "
                f"{o_end.strftime('%d-%b-%Y')} — those days are already billed there, so {hint}"))
        if not allowed:
            raise HTTPException(status_code=409, detail=(
                f"{label} timesheet already covers {o_start.strftime('%d-%b-%Y')} to "
                f"{o_end.strftime('%d-%b-%Y')} — confirm moving those days to this sheet"))

    moved: list[tuple[str, int]] = []
    for other, o_start, o_end in clashes:
        label = period_label(other.year, other.month)
        if o_start < start:          # the neighbour sits before: it now ends the day before
            new_start, new_end = o_start, start - timedelta(days=1)
        elif o_end > end:            # the neighbour sits after: it now starts the day after
            new_start, new_end = end + timedelta(days=1), o_end
        else:
            raise HTTPException(status_code=409, detail=(
                f"This period would swallow the whole {label} timesheet "
                f"({o_start.strftime('%d-%b-%Y')} – {o_end.strftime('%d-%b-%Y')}) — delete or shorten that sheet first"))
        problem = period_window_error(other.year, other.month, new_start, new_end)
        if problem:
            raise HTTPException(status_code=409, detail=(
                f"{label} timesheet cannot give up those days: {problem}"))
        o_pe = db.get(ProjectEmployee, other.project_employee_id) if other.project_employee_id else None
        derived = pe_period_bounds(other.year, other.month, o_pe)
        other.period_start_date = None if new_start == derived[0] else new_start
        other.period_end_date = None if new_end == derived[1] else new_end
        mine = {e.entry_date for e in db.execute(
            select(TimesheetEntry).where(TimesheetEntry.timesheet_id == ts.id)).scalars()}
        count = 0
        for row in db.execute(
                select(TimesheetEntry).where(TimesheetEntry.timesheet_id == other.id)).scalars().all():
            if new_start <= row.entry_date <= new_end:
                continue
            if row.entry_date in mine or not (start <= row.entry_date <= end):
                db.delete(row)       # cannot happen in practice; never two rows for one day
                continue
            row.timesheet_id = ts.id  # the day moves with what was typed on it
            count += 1
        db.flush()
        rest = db.execute(select(TimesheetEntry).where(TimesheetEntry.timesheet_id == other.id)
                          .order_by(TimesheetEntry.entry_date)).scalars().all()
        accrue_comp_off(db, other, rest)
        log_activity(
            db, TimesheetActivityLog, "timesheet_id", other.id, user.id, "PERIOD_CHANGED",
            f"Period {o_start.isoformat()}–{o_end.isoformat()} → {new_start.isoformat()}–"
            f"{new_end.isoformat()} ({count} day{'s' if count != 1 else ''} moved to "
            f"{period_label(ts.year, ts.month)})")
        moved.append((label, count))
    return moved


# ---------------------------------------------------------------- entries

def _sync_assignment_leave(db: Session, pe: ProjectEmployee, project: Project | None) -> dict | None:
    """Best-effort: the assignment's leave rows follow the current project →
    branch → customer leave policies. Never fails the caller (savepoint)."""
    from services.project_employees import apply_effective_leave_policies
    try:
        with db.begin_nested():
            out = apply_effective_leave_policies(db, pe, project)
        out.pop("created_rows", None)
        return out
    except Exception:  # noqa: BLE001
        import logging
        logging.getLogger(__name__).exception("leave sync failed for PE#%s", pe.id)
        return None


@router.post("/{timesheet_id}/leave/sync")
def sync_timesheet_leave(
    timesheet_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(get_current_user),
    _acc: CurrentUser = Depends(TS_EDIT),
):
    """Bring this sheet's leave types onto the project's current leave policies.

    The timesheet's leave choices are the employee's leave rows on the
    assignment. A sheet opened before the project's policies were set up shows
    none (or the customer's); this adds the missing types and re-points rows
    still on an older policy — the same rule Edit Project now runs for the team.
    Used / credited balances are never rewritten. Same gate as editing entries.
    """
    ts = get_timesheet_or_404(db, timesheet_id)
    _require_owner_or(db, user, ts, "HR", "Finance", "RMG", "Sales", "Sales_Head")
    pe = db.get(ProjectEmployee, ts.project_employee_id) if ts.project_employee_id else None
    if pe is None:
        raise HTTPException(status_code=400,
                            detail="This timesheet is not linked to a project assignment")
    out = _sync_assignment_leave(db, pe, db.get(Project, ts.project_id))
    if out is None:
        raise HTTPException(status_code=500, detail="Could not apply the leave policies — try again")
    db.commit()
    added, relinked = out.get("added", 0), out.get("relinked", 0)
    if added or relinked:
        msg = (f"Leave updated from the project's policies — {added} type(s) added, "
               f"{relinked} moved to the current policy")
    else:
        msg = "Leave already follows the project's policies"
    entries = db.execute(
        select(TimesheetEntry).where(TimesheetEntry.timesheet_id == ts.id)
        .order_by(TimesheetEntry.entry_date)
    ).scalars().all()
    return envelope(data=timesheet_detail_out(db, ts, entries), message=msg)


@router.post("/{timesheet_id}/entries")
def upsert_entries(
    timesheet_id: int,
    entries: list[TimesheetEntryIn],
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(get_current_user),
    _acc: CurrentUser = Depends(TS_EDIT),
):
    ts = get_timesheet_or_404(db, timesheet_id)
    _require_owner_or(db, user, ts, "HR", "Finance", "RMG", "Sales", "Sales_Head")
    if ts.status not in EDITABLE_STATUSES:
        raise HTTPException(
            status_code=400,
            detail="Entries can only be edited while the timesheet is Draft or Rejected",
        )
    if not entries:
        raise HTTPException(status_code=400, detail="At least one entry is required")
    project = db.get(Project, ts.project_id)
    pe = db.get(ProjectEmployee, ts.project_employee_id) if ts.project_employee_id else None
    if project is not None:
        ensure_project_branch_id(db, project, pe=pe)
    policy = effective_billing_policy(db, project, pe=pe) if project else BillingPolicy()
    # Project-scoped leave-type → billable map (same for every employee on this project).
    leave_by_type = leave_billable_by_type_map(db, project, pe=pe) if project else {}
    holiday_dates = sheet_holiday_dates(db, project, ts, pe)
    existing = {
        e.entry_date: e
        for e in db.execute(
            select(TimesheetEntry).where(TimesheetEntry.timesheet_id == ts.id)
        ).scalars().all()
    }
    # Mid-month join/exit: entries may only cover the employee's actual window
    # on the project, not the whole calendar month. sheet_period_bounds, not
    # pe_period_bounds — a sheet whose period was PATCHed wider must accept
    # its new days, and one PATCHed narrower must reject the amputated days a
    # stale browser tab could otherwise silently re-add to the bill.
    from services.timesheets import sheet_period_bounds
    pe_row = db.get(ProjectEmployee, ts.project_employee_id) if ts.project_employee_id else None
    win_start, win_end = sheet_period_bounds(ts, pe_row)
    seen = set()
    for item in entries:
        d = item.entry_date
        if not (win_start <= d <= win_end):
            raise HTTPException(
                status_code=400,
                detail=f"Entry date {d.isoformat()} is outside the timesheet period "
                       f"{win_start.isoformat()} to {win_end.isoformat()}",
            )
        if d in seen:
            raise HTTPException(status_code=400,
                                detail=f"Duplicate entry date in payload: {d.isoformat()}")
        seen.add(d)
        day_type, is_working, hours_worked, attendance_status, leave_type, leave_period = (
            resolve_entry_fields(d=d, item=item, holiday_dates=holiday_dates, policy=policy)
        )
        if item.entry_project_id is not None:
            split_proj = db.get(Project, item.entry_project_id)
            if split_proj is None:
                raise HTTPException(status_code=400, detail=f"Split project #{item.entry_project_id} not found")
        billable_hours, billable_days = compute_billables(
            is_working=is_working,
            hours_worked=hours_worked,
            attendance_status=attendance_status,
            leave_period=leave_period,
            project=project,
            policy=policy,
            leave_type=leave_type,
            leave_billable_by_type=leave_by_type,
        )
        row = existing.get(d)
        if row is None:
            row = TimesheetEntry(timesheet_id=ts.id, entry_date=d)
            db.add(row)
            existing[d] = row
        row.day_of_week = day_name(d)
        row.day_type = day_type
        row.is_working = is_working
        row.hours_worked = hours_worked
        row.attendance_status = attendance_status
        row.leave_type = leave_type
        row.leave_period = leave_period
        # Optional note from Apply-leave dialog; cleared when row is not Leave.
        if attendance_status == AttendanceStatus.LEAVE:
            reason = (getattr(item, "leave_reason", None) or "").strip() or None
            row.leave_reason = reason[:255] if reason else None
        else:
            row.leave_reason = None
        row.location = item.location or EntryLocation.ONSITE
        row.view_flag = bool(item.view_flag)
        row.entry_project_id = item.entry_project_id
        row.billable_hours = billable_hours
        row.billable_days = billable_days
    # Soft unknown-type check; over-balance leave converts to Loss of Pay (no reject).
    all_entries = list(existing.values())
    validate_timesheet_leave_balances(db, ts, all_entries)
    # Persist LOP-aware billables (paid portion only).
    persist_recomputed_entries(db, ts, all_entries)
    # REAL-TIME comp-off (credit mode): worked week-off in week 1 is usable
    # leave in week 2 — the employee should not wait for month-end submit and
    # approval to spend a day they already earned. Safe on every save because
    # accrue_comp_off applies only the DELTA vs what this sheet already
    # granted (removing the weekend hours claws the credit back the same
    # way), and it self-noops when the policy bills weekend work instead of
    # crediting it. Submit/approve keep their existing calls, which then
    # apply a zero delta.
    accrue_comp_off(db, ts, all_entries)
    log_activity(db, TimesheetActivityLog, "timesheet_id", ts.id, user.id, "ENTRIES_UPDATED",
                 f"{len(entries)} entries upserted")
    db.commit()
    rows = db.execute(
        select(TimesheetEntry).where(TimesheetEntry.timesheet_id == ts.id)
        .order_by(TimesheetEntry.entry_date)
    ).scalars().all()
    return envelope(data=[entry_out(e) for e in rows],
                    message=f"{len(entries)} entries upserted")


# ---------------------------------------------------------------- workflow

#: Who is told a sheet awaits approval — the GM approves (23 Sep 2026, the
#: `timesheet.approve` action default), the CEO sees it. Only the DEFAULT route:
#: Settings ▸ Email flows can widen it.
TS_APPROVER_ROLES = ("GM", "CEO")


def _submitter_user_id(db: Session, ts: Timesheet) -> int | None:
    """Who last submitted this sheet (the Sales person who filled it), from the
    activity log — the sheet itself records no submitter. Falls back to who
    created it."""
    for action in ("TS_SUBMITTED", "TS_CREATED"):
        uid = db.execute(
            select(TimesheetActivityLog.user_id)
            .where(TimesheetActivityLog.timesheet_id == ts.id,
                   TimesheetActivityLog.action_type == action)
            .order_by(TimesheetActivityLog.id.desc()).limit(1)
        ).scalar()
        if uid:
            return int(uid)
    return None


def _timesheet_context(db: Session, ts: Timesheet) -> tuple[Employee | None, str, list[tuple[str, str]]]:
    """(employee, period label, detail rows for the email body)."""
    emp = db.get(Employee, ts.employee_id) if ts.employee_id else None
    period = period_label(ts.year, ts.month)
    project = db.get(Project, ts.project_id) if getattr(ts, "project_id", None) else None
    rows: list[tuple[str, str]] = [
        ("Employee", employee_display_name(emp) if emp else f"#{ts.employee_id}"),
        ("Period", period),
    ]
    if project is not None:
        rows.append(("Project", getattr(project, "name", "") or f"#{project.id}"))
    billable = getattr(ts, "total_billable_days", None)
    if billable is not None:
        rows.append(("Billable days", str(billable)))
    return emp, period, rows


@router.post("/{timesheet_id}/submit")
def submit_timesheet(
    timesheet_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(get_current_user),
    _acc: CurrentUser = Depends(TS_EDIT),
):
    ts = get_timesheet_or_404(db, timesheet_id)
    _require_owner_or(db, user, ts, "HR", "RMG", "Sales", "Sales_Head")
    if ts.status not in EDITABLE_STATUSES:
        raise HTTPException(status_code=400,
                            detail="Only Draft or Rejected timesheets can be submitted")
    has_entries = db.execute(
        select(TimesheetEntry.id).where(TimesheetEntry.timesheet_id == ts.id).limit(1)
    ).first()
    if not has_entries:
        raise HTTPException(status_code=400, detail="Cannot submit a timesheet with no entries")
    # Recompute + persist billables from CURRENT project policy before locking the sheet.
    # Over-balance leave converts to Loss of Pay (no hard reject).
    entries = db.execute(
        select(TimesheetEntry).where(TimesheetEntry.timesheet_id == ts.id)
        .order_by(TimesheetEntry.entry_date)
    ).scalars().all()
    validate_timesheet_leave_balances(db, ts, entries)
    persist_recomputed_entries(db, ts, entries)
    # DECISION (ISSUE-2): apply leave consume + comp-off accrue at submit
    # (idempotent with approve via timesheet:{id} / ts.comp_off_accrued deltas).
    consume_timesheet_leaves(db, ts, entries)
    accrue_comp_off(db, ts, entries)
    # NEVER block timesheet submit for PO reasons (D8). Invoice generate still gates.
    ts.status = TimesheetStatus.SUBMITTED
    ts.submitted_at = datetime.now(timezone.utc)
    ts.rejection_reason = None
    log_activity(db, TimesheetActivityLog, "timesheet_id", ts.id, user.id, "TS_SUBMITTED",
                 f"Timesheet for {period_label(ts.year, ts.month)} submitted for approval")

    # Tell the approvers. Until now submit notified nobody at all, so an
    # approver only found out by opening the approvals report — and invoicing
    # the customer sits behind this approval.
    # Recipients = the route's roles (GM + CEO by default) PLUS everyone who
    # may actually approve (25 Sep 2026): approval can come from a template's
    # or custom role's Approvals, so a GM on a template — not in a role called
    # "GM" — was never told a sheet was waiting.
    from services.action_permissions import user_ids_who_may
    emp, period, rows = _timesheet_context(db, ts)
    who = employee_display_name(emp) if emp else f"Employee #{ts.employee_id}"
    by = user.full_name or user.username
    notify_roles(
        db, TS_APPROVER_ROLES,
        f"Timesheet submitted for approval — {who}, {period}",
        f"{by} submitted {who}'s timesheet for {period}. It is waiting for your approval.",
        f"timesheets/{ts.id}",
        exclude_user_id=user.id,
        actor=user,
        event="timesheet.submitted",
        rows=rows + [("Submitted by", by)],
        dedupe_prefix=f"timesheet.submitted:{ts.id}:{ts.submitted_at.isoformat() if ts.submitted_at else ''}",
        user_ids=user_ids_who_may(db, "timesheet.approve"),
    )

    db.commit()
    db.refresh(ts)
    return envelope(data=timesheet_out(ts), message="Timesheet submitted")


@router.post("/{timesheet_id}/recalculate")
def recalculate_timesheet(
    timesheet_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(gated_write_action("timesheet.approve", "timesheets")),
):
    """Re-freeze an APPROVED, not-yet-invoiced sheet against the CURRENT policy
    (11 Sep 2026, user request). Approval freezes the figures (0075), so fixing
    a branch policy — e.g. unticking Weekoff Billable — did not reach sheets
    already approved. This re-runs the same computation and freeze; comp-off
    accrual and leave consumption are re-applied as deltas. An invoiced sheet
    is refused: change the invoice through a change request instead."""
    ts = get_timesheet_or_404(db, timesheet_id)
    if ts.status != TimesheetStatus.APPROVED:
        raise HTTPException(status_code=400, detail="Only Approved timesheets can be recalculated")
    live = live_invoices(invoices_for(db, ts))
    if live:
        raise HTTPException(status_code=409, detail=(
            f"Invoice {', '.join(i.invoice_number for i in live)} was generated from this sheet — request "
            f"a change on the invoice instead (or undo the invoice first)"))
    entries = db.execute(
        select(TimesheetEntry).where(TimesheetEntry.timesheet_id == ts.id)
        .order_by(TimesheetEntry.entry_date)
    ).scalars().all()
    before = (ts.approved_figures or {}).get("totals", {}).get("sub_total")
    earned = accrue_comp_off(db, ts, entries)
    consume_timesheet_leaves(db, ts, entries)
    _snap = freeze_invoice_figures(db, ts, entries, recalculated_by=user.id)
    after = _snap["totals"]["sub_total"]
    log_activity(db, TimesheetActivityLog, "timesheet_id", ts.id, user.id, "TS_RECALCULATED",
                 f"Figures recalculated against the current billing policy: sub-total "
                 f"{float(before or 0):,.2f} → {float(after or 0):,.2f}"
                 + (f"; comp-off delta {float(earned):g} day(s)" if earned and float(earned) else ""))
    db.commit()
    return envelope(data={"sub_total_before": before, "sub_total_after": after,
                          "line_items": _snap["line_items"]},
                    message=f"Recalculated — sub-total {float(before or 0):,.2f} → {float(after or 0):,.2f}")


@router.post("/{timesheet_id}/approve")
def approve_timesheet(
    timesheet_id: int,
    db: Session = Depends(get_crm_db),
    # An APPROVAL action: Timesheets: Edit (what Sales needs to fill the sheet)
    # never implies it. Decided by the user's template / role Approvals, else
    # the action's role list (default GM). Admin/CEO always pass.
    user: CurrentUser = Depends(gated_write_action("timesheet.approve", "timesheets")),
):
    ts = get_timesheet_or_404(db, timesheet_id)
    if ts.status != TimesheetStatus.SUBMITTED:
        raise HTTPException(status_code=400, detail="Only Submitted timesheets can be approved")
    ts.status = TimesheetStatus.APPROVED
    ts.approved_by = user.id
    ts.approved_at = datetime.now(timezone.utc)
    # Idempotent with submit-time consume + accrue (deltas vs prior ledger /
    # ts.comp_off_accrued — no double-apply on submit then approve).
    entries = db.execute(
        select(TimesheetEntry).where(TimesheetEntry.timesheet_id == ts.id)
        .order_by(TimesheetEntry.entry_date)
    ).scalars().all()
    earned = accrue_comp_off(db, ts, entries)
    consume_timesheet_leaves(db, ts, entries)
    # FREEZE the money at the moment of decision (0075). Every read recomputes
    # billables from the CURRENT policy, so a policy edit after approval used
    # to silently change what this approved sheet would invoice. The reviewer
    # approved THESE figures — generate-invoice bills them, and the preview
    # flags any live drift instead of silently picking a side. Taken AFTER
    # consume_timesheet_leaves so the frozen paid-vs-LOP split is final.
    try:
        freeze_invoice_figures(db, ts, entries)
    except Exception:
        # No assignment / preview not computable — approval itself must not
        # fail over a freeze; such a sheet simply keeps live figures.
        ts.approved_figures = None
    comp_off_note = ""
    if earned and float(earned) > 0:
        comp_off_note = (f" — {float(earned):g} comp-off day(s) credited to the "
                         f"employee's leave balance")
    log_activity(db, TimesheetActivityLog, "timesheet_id", ts.id, user.id, "TS_APPROVED",
                 f"Timesheet approved{comp_off_note}")

    # The employee is the one waiting on this, and is often the one person who
    # cannot see a bell — employees.user_id is nullable, so contractors and new
    # joiners have no login at all. notify_employee emails them regardless.
    emp, period, rows = _timesheet_context(db, ts)
    notify_employee(
        db, emp,
        f"Timesheet approved — {period}",
        f"Your timesheet for {period} was approved{comp_off_note}.",
        f"timesheets/{ts.id}",
        actor=user,
        event="timesheet.approved",
        rows=rows,
        dedupe_key=f"timesheet.approved:{ts.id}",
    )

    db.commit()
    db.refresh(ts)
    msg = "Timesheet approved" + comp_off_note
    return envelope(data=timesheet_out(ts), message=msg)


class TimesheetRejectIn(RejectIn):
    """Reject, optionally UNDOING the invoice raised from the sheet.

    `undo_invoice` is honoured for Admin/CEO only (3 Sep 2026, user decision:
    a wrong timesheet invoiced by mistake must be reversible, and the people
    who may reverse anything are Admin/CEO). Everyone else still gets the 409.
    """
    undo_invoice: bool = False


@router.post("/{timesheet_id}/reject")
def reject_timesheet(
    timesheet_id: int,
    body: TimesheetRejectIn,
    db: Session = Depends(get_crm_db),
    # Same rule as approve (an APPROVAL action, default GM).
    user: CurrentUser = Depends(gated_write_action("timesheet.reject", "timesheets")),
):
    ts = get_timesheet_or_404(db, timesheet_id)
    # APPROVED is rejectable too (0075) — it is the correction path when the
    # figures frozen at approval have drifted from a live recompute (policy or
    # rate changed after the decision): reject → fix → resubmit → re-approve
    # freezes the corrected numbers. Only until an invoice exists; after that
    # the money has left the building and correction is a credit-note problem
    # — unless Admin/CEO explicitly undo the invoice along with the sheet.
    if ts.status not in (TimesheetStatus.SUBMITTED, TimesheetStatus.APPROVED):
        raise HTTPException(status_code=400,
                            detail="Only Submitted or Approved timesheets can be rejected")
    try:
        reason = body.validated_reason()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    # 0141: a split sheet has several invoices — every one blocks, every one is undone.
    # 26 Oct 2026: a Proforma Finance RETURNED does not block — it waits to be
    # replaced when the corrected sheet is raised again (same PI number).
    linked_all = live_invoices(invoices_for(db, ts)) if ts.status == TimesheetStatus.APPROVED else []
    linked = linked_all[0] if linked_all else None
    undo_summary: dict | None = None
    if linked is not None:
        if body.undo_invoice and user.is_admin:
            from services.crm_delete import undo_invoice_admin
            for extra in linked_all[1:]:
                undo_invoice_admin(db, extra)               # 409s on credit notes
            undo_summary = undo_invoice_admin(db, linked)   # 409s on credit notes
            if len(linked_all) > 1:
                undo_summary = {**(undo_summary or {}),
                                "invoice_number": ", ".join(i.invoice_number for i in linked_all)}
        elif body.undo_invoice:
            raise HTTPException(status_code=403,
                                detail="Only Admin/CEO can undo an invoice that was already generated.")
        else:
            raise HTTPException(status_code=409,
                                detail=f"Invoice {', '.join(i.invoice_number for i in linked_all)} was already generated from this "
                                       "timesheet, so it cannot be rejected any more. Admin/CEO can undo "
                                       "the invoice together with the sheet; otherwise cancel that invoice "
                                       "first (Finance → Invoices) — or raise a credit note if it has "
                                       "already gone to the customer.")
    ts.status = TimesheetStatus.REJECTED
    ts.rejection_reason = reason
    ts.approved_figures = None  # figures re-freeze on the next approval
    # DECISION (ISSUE-2): reverse leave consume + comp-off credit from submit.
    reverse_timesheet_ledger_effects(db, ts)
    log_activity(db, TimesheetActivityLog, "timesheet_id", ts.id, user.id, "TS_REJECTED",
                 f"Timesheet rejected: {reason}")
    if undo_summary is not None:
        # Every reversed rupee on the record — this is the audit trail for a
        # deliberate finance undo, so it has to say exactly what disappeared.
        bits = [f"invoice {undo_summary['invoice_number']} (₹{undo_summary['grand_total']:,.2f}) deleted",
                "PO consumption reversed"]
        if undo_summary["payments_reversed"]:
            bits.append(f"{undo_summary['payments_reversed']} payment(s) totalling "
                        f"₹{undo_summary['payments_amount']:,.2f} removed")
        if undo_summary["tds_paid_reversed"]:
            bits.append(f"TDS paid ₹{undo_summary['tds_paid_reversed']:,.2f} removed")
        log_activity(db, TimesheetActivityLog, "timesheet_id", ts.id, user.id, "INVOICE_UNDONE",
                     "Admin/CEO undo — " + "; ".join(bits))

    # Rejection silently reverses the employee's leave and comp-off ledger
    # (reverse_timesheet_ledger_effects above), so telling them matters twice
    # over: they must resubmit, and their balances just moved.
    emp, period, rows = _timesheet_context(db, ts)
    # One rejection per SUBMISSION: a resubmitted sheet rejected again with a
    # reason of the same length used to be swallowed by the dedupe key.
    round_key = ts.submitted_at.isoformat() if ts.submitted_at else ""
    notify_employee(
        db, emp,
        f"Timesheet rejected — {period}",
        f"Your timesheet for {period} was rejected: {reason}. "
        f"Please correct it and submit again.",
        f"timesheets/{ts.id}",
        actor=user,
        event="timesheet.rejected",
        rows=rows + [("Reason", reason)],
        dedupe_key=f"timesheet.rejected:{ts.id}:{round_key}:{len(reason)}",
    )
    # The person who FILLED and submitted the sheet (usually Sales) must fix
    # it — tell them who rejected it and why (25 Sep 2026). Skipped when they
    # are the rejecter, or the employee already told above.
    submitter = _submitter_user_id(db, ts)
    if submitter and submitter != user.id and submitter != getattr(emp, "user_id", None):
        who = employee_display_name(emp) if emp else f"Employee #{ts.employee_id}"
        by = user.full_name or user.username
        notify_user(
            db, submitter,
            f"Timesheet rejected — {who}, {period}",
            f"{by} rejected {who}'s timesheet for {period}. Reason: {reason}. "
            f"Please correct it and submit again.",
            f"timesheets/{ts.id}",
            actor=user,
            event="timesheet.rejected",
            rows=rows + [("Rejected by", by), ("Reason", reason)],
            dedupe_key=f"timesheet.rejected.submitter:{ts.id}:{submitter}:{round_key}:{len(reason)}",
        )
    if undo_summary is not None:
        # Finance must know an invoice vanished from their books.
        notify_role(
            db, "Finance",
            f"Invoice {undo_summary['invoice_number']} undone — {period}",
            f"{user.full_name or user.username} (Admin/CEO) rejected the approved timesheet for "
            f"{period} and undid invoice {undo_summary['invoice_number']} "
            f"(₹{undo_summary['grand_total']:,.2f}). Reason: {reason}",
            f"timesheets/{ts.id}",
            exclude_user_id=user.id, actor=user, event="timesheet.invoice_undone",
            dedupe_prefix=f"timesheet.invoice_undone:{ts.id}:{undo_summary['invoice_number']}",
        )

    db.commit()
    db.refresh(ts)
    msg = "Timesheet rejected"
    if undo_summary is not None:
        msg += f" — invoice {undo_summary['invoice_number']} undone"
    return envelope(data=timesheet_out(ts), message=msg)


class ReopenForCorrectionIn(_PeriodBase):
    note: str | None = None


@router.post("/{timesheet_id}/reopen-for-correction")
def reopen_for_correction(
    timesheet_id: int,
    body: ReopenForCorrectionIn,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(get_current_user),
):
    """Finance returned this sheet's Proforma — send the approved sheet back so it
    can be corrected and submitted again (26 Oct 2026, user ask). Same effect as
    a rejection (status Rejected, frozen figures dropped, leave / comp-off
    reversed until the next submit), but open to the people who work the sheet
    (Sales family, RMG / GM, the approvers) and ONLY while the sheet carries a
    returned Proforma and no live invoice. The returned Proforma stays and is
    replaced — same PI number — when the corrected sheet is raised again."""
    from services.returned_proformas import may_reopen

    ts = get_timesheet_or_404(db, timesheet_id)
    if not may_reopen(db, user):
        raise HTTPException(status_code=403, detail="You cannot reopen timesheets for correction")
    _require_owner_or(db, user, ts, "HR", "RMG", "Sales", "Sales_Head")
    if ts.status != TimesheetStatus.APPROVED:
        raise HTTPException(status_code=409, detail="Only an approved timesheet can be reopened for correction")
    docs = invoices_for(db, ts)
    returned = returned_proformas(db, ts)
    if not returned:
        raise HTTPException(status_code=409,
                            detail="Finance has not returned a Proforma for this timesheet — ask the GM to reject it instead")
    if live_invoices(docs):
        raise HTTPException(status_code=409,
                            detail="Another invoice from this timesheet is still live — cancel it first (Finance → Invoices)")
    why = "; ".join(f"{r.proforma_number or r.invoice_number}: {r.returned_reason}" for r in returned
                    if r.returned_reason) or "Finance returned the Proforma"
    note = " ".join((body.note or "").split())
    reason = f"Reopened for correction — Finance returned {why}" + (f". Note: {note}" if note else "")
    ts.status = TimesheetStatus.REJECTED
    ts.rejection_reason = reason[:2000]
    ts.approved_figures = None
    reverse_timesheet_ledger_effects(db, ts)
    log_activity(db, TimesheetActivityLog, "timesheet_id", ts.id, user.id, "TS_REOPENED", reason)

    emp, period, rows = _timesheet_context(db, ts)
    who = employee_display_name(emp) if emp else f"Employee #{ts.employee_id}"
    by = user.full_name or user.username
    submitter = _submitter_user_id(db, ts)
    if submitter and submitter != user.id:
        notify_user(
            db, submitter,
            f"Timesheet reopened for correction — {who}, {period}",
            f"{by} reopened {who}'s timesheet for {period} after Finance returned the Proforma. "
            f"Reason: {why}. Correct it and submit again.",
            f"timesheets/{ts.id}", actor=user, event="timesheet.reopened",
            rows=rows + [("Reopened by", by), ("Finance said", why)],
            dedupe_key=f"timesheet.reopened:{ts.id}:{returned[0].returned_at.isoformat() if returned[0].returned_at else ''}",
        )
    db.commit()
    db.refresh(ts)
    return envelope(data=timesheet_out(ts),
                    message=f"Timesheet for {period} reopened — correct it and submit again")


# ---------------------------------------------------------------- attachment / summary / detail

@router.post("/{timesheet_id}/attachment")
def upload_attachment(
    timesheet_id: int,
    file: UploadFile = File(...),
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(get_current_user),
    _acc: CurrentUser = Depends(TS_EDIT),
):
    """Legacy single-file upload (kept for back-compat; prefer /attachments)."""
    ts = get_timesheet_or_404(db, timesheet_id)
    _require_owner_or(db, user, ts, "HR", "Finance", "RMG", "Sales", "Sales_Head")
    ts.file_attachment_url = save_upload(file, "timesheets")
    log_activity(db, TimesheetActivityLog, "timesheet_id", ts.id, user.id, "ATTACHMENT_ADDED",
                 f"Attachment uploaded: {ts.file_attachment_url}")
    db.commit()
    return envelope(data={"file_attachment_url": ts.file_attachment_url},
                    message="Attachment uploaded")


@router.get("/{timesheet_id}/attachments")
def list_timesheet_attachments(
    timesheet_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(get_current_user),
    _acc: CurrentUser = Depends(TS_VIEW),
):
    ts = get_timesheet_or_404(db, timesheet_id)
    _require_owner_or(db, user, ts, "HR", "Finance", "RMG", "Sales", "Sales_Head")
    return envelope(data=list_attachments(db, ts))


@router.post("/{timesheet_id}/attachments")
def add_timesheet_attachment(
    timesheet_id: int,
    file: UploadFile = File(...),
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(get_current_user),
    _acc: CurrentUser = Depends(TS_EDIT),
):
    ts = get_timesheet_or_404(db, timesheet_id)
    _require_owner_or(db, user, ts, "HR", "Finance", "RMG", "Sales", "Sales_Head")
    url, sha, size = save_upload_hashed(file, "timesheets")
    att = TimesheetAttachment(
        timesheet_id=ts.id,
        file_url=url,
        file_name=file.filename,
        file_sha256=sha,
        file_size=size,
        kind="timesheet",
        uploaded_by=user.id,
    )
    db.add(att)
    if not ts.file_attachment_url:
        ts.file_attachment_url = url
    log_activity(db, TimesheetActivityLog, "timesheet_id", ts.id, user.id, "ATTACHMENT_ADDED",
                 f"Attachment uploaded: {url}")
    db.commit()
    db.refresh(att)
    return envelope(data=attachment_out(att), message="Attachment uploaded")


@router.delete("/attachments/{attachment_id}")
def delete_timesheet_attachment(
    attachment_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(get_current_user),
    _acc: CurrentUser = Depends(TS_EDIT),
):
    att = db.get(TimesheetAttachment, attachment_id)
    if att is None:
        raise HTTPException(status_code=404, detail="Attachment not found")
    ts = get_timesheet_or_404(db, att.timesheet_id)
    _require_owner_or(db, user, ts, "HR", "Finance", "RMG", "Sales", "Sales_Head")
    db.delete(att)
    remaining = db.execute(
        select(TimesheetAttachment).where(TimesheetAttachment.timesheet_id == ts.id)
        .order_by(TimesheetAttachment.uploaded_at.desc())
    ).scalars().first()
    ts.file_attachment_url = remaining.file_url if remaining else None
    log_activity(db, TimesheetActivityLog, "timesheet_id", ts.id, user.id, "ATTACHMENT_REMOVED",
                 f"Attachment #{attachment_id} deleted")
    db.commit()
    return envelope(data={"id": attachment_id}, message="Attachment deleted")


@router.delete("/{timesheet_id}")
def delete_timesheet(
    timesheet_id: int,
    force: bool = False,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(get_current_user),
    _acc: CurrentUser = Depends(TS_EDIT),
):
    """Hard-delete a timesheet (Draft/Submitted/Approved/Rejected).

    Reverses leave consume + comp-off accrual first (same as reject). A linked
    invoice normally blocks (409). ADMIN/CEO may pass ``force=true`` to also
    cascade-delete the linked invoice (reversing its PO consumption) in the same
    transaction — used to clean up test data. The invoice's own hard blockers
    (recorded payments / TDS payments / credit notes) still prevent deletion.
    """
    from services.crm_common import commit_or_conflict

    ts = get_timesheet_or_404(db, timesheet_id)
    _require_owner_or(db, user, ts, "HR", "Finance", "RMG", "Sales", "Sales_Head")
    linked_all = invoices_for(db, ts)
    linked = linked_all[0] if linked_all else None
    if linked is not None:
        # Force delete (cascade the invoice too) is allowed for Sales / Sales_Head
        # / RMG plus Admin/CEO (Admin/CEO satisfy every gate implicitly).
        can_force = user.is_admin or bool(
            {"Sales", "Sales_Head", "RMG"} & set(getattr(user, "roles", []))
        )
        if not (force and can_force):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Cannot delete: timesheet is linked to invoice "
                    f"{', '.join(i.invoice_number for i in linked_all)}. Delete that invoice first, or use "
                    f"Force delete to remove both."
                ),
            )
        # Force path (Admin/CEO): cascade the invoice — reverses PO consumption,
        # still blocks on the invoice's own payments/TDS/credit notes.
        from services.crm_delete import cascade_delete_invoice
        for inv in linked_all:
            cascade_delete_invoice(db, inv)
    # DECISION (ISSUE-2): Submitted/Approved may have leave + comp-off ledger rows;
    # reverse is idempotent for Draft/Rejected (no prior deltas).
    reverse_timesheet_ledger_effects(db, ts)
    # Activity log has no cascade — remove manually.
    for log in db.execute(
        select(TimesheetActivityLog).where(TimesheetActivityLog.timesheet_id == ts.id)
    ).scalars().all():
        db.delete(log)
    db.delete(ts)
    commit_or_conflict(db, "Cannot delete: timesheet is still referenced by other records.")
    return envelope(data={"id": timesheet_id}, message="Timesheet deleted")


@router.get("/{timesheet_id}/summary")
def get_timesheet_summary(
    timesheet_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(get_current_user),
    _acc: CurrentUser = Depends(TS_VIEW),
):
    ts = get_timesheet_or_404(db, timesheet_id)
    _require_owner_or(db, user, ts, "HR", "Finance", "RMG", "Sales", "Sales_Head")
    entries = db.execute(
        select(TimesheetEntry).where(TimesheetEntry.timesheet_id == ts.id)
        .order_by(TimesheetEntry.entry_date)
    ).scalars().all()
    return envelope(data=timesheet_summary(db, ts, entries))


# ---------------------------------------------------------------- invoice preview / generation

@router.get("/{timesheet_id}/invoice-preview")
def get_invoice_preview(
    timesheet_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(get_current_user),
    _acc: CurrentUser = Depends(TS_VIEW),
):
    """Computed invoice subform (line items + totals); nothing is persisted.

    Visible to Finance, HR, Admin — and to the timesheet's own employee.
    """
    ts = get_timesheet_or_404(db, timesheet_id)
    _require_owner_or(db, user, ts, "Finance", "HR")
    preview = timesheet_invoice_preview(db, ts)
    _apply_frozen_figures(ts, preview)
    # Best-effort GST for the payment breakdown popup: same engine the real
    # generation uses, fed by the auto-resolved PO. Advisory — the binding
    # figure is computed at generation against the PO the reviewer picks.
    try:
        alloc = active_po_allocation_for_project(db, ts.project_id)
        po = db.get(PurchaseOrder, alloc.po_id) if alloc is not None else None
        sub_total = Decimal(str(preview["totals"]["sub_total"]))
        # lines=[] on purpose: tax must be computed on the EXACT sub-total.
        # Feeding qty x rate re-derives the base from the display-rounded qty
        # (0.96 x 2,000 = 1,920 while the amount is 1,913.04), so the popup's
        # tax disagreed with its own sub-total by a few rupees.
        tax_amount, grand_total, gst = karnex_gst_tax_and_grand(
            db, po=po, project_id=ts.project_id, lines=[], sub_total=sub_total,
        )
        preview["totals"]["tax_amount"] = float(tax_amount)
        preview["totals"]["grand_total"] = float(grand_total)
        preview["totals"]["gst"] = gst
    except Exception:
        # No PO / no branch state yet — the popup shows sub-total only.
        preview["totals"].setdefault("tax_amount", None)
        preview["totals"].setdefault("grand_total", None)
    return envelope(data=preview)


@router.get("/{timesheet_id}/po-options")
def timesheet_po_options(
    timesheet_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(gated_write_action("timesheet.generate_invoice", "timesheets")),
):
    """Everything the reviewer needs to pick a PO before generating the invoice.

    Two halves, both read-only:

    * ``pos`` — every PO of the project's customer that could fund this invoice
      (Active, not expired, or already allocated to this project), each with its
      total / used / balance and start date, plus this project's own allocation
      numbers when one exists.
    * ``rate`` — the rate this timesheet's month actually bills at, read from
      the mapping's Commercial Details (project_employee_rates). When a rate
      change lands mid-month the sub-periods are listed, because that is what
      the invoice will really charge — hiding the split here would make the
      PO drawdown look wrong later.
    """
    from services.project_employee_billing import RateRow, rate_for_date, split_period_by_rate
    from services.project_employees import load_rate_rows
    from services.timesheets import get_assignment_or_400, sheet_billing_bounds

    ts = get_timesheet_or_404(db, timesheet_id)
    project = db.get(Project, ts.project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")

    # ---- POs of the customer ------------------------------------------------
    today = date.today()
    alloc_by_po = {
        a.po_id: a
        for a in db.execute(
            select(POProjectAllocation)
            .where(POProjectAllocation.project_id == ts.project_id)
        ).scalars()
    }
    pos = db.execute(
        select(PurchaseOrder)
        .where(PurchaseOrder.customer_id == project.customer_id)
        .order_by(PurchaseOrder.start_date.asc().nulls_last(), PurchaseOrder.id)
    ).scalars().all()

    def _num(v):
        return float(v) if v is not None else None

    # Employee tags (28 Aug 2026): per-employee POs are the norm for customers
    # like Harman, so the picker names who each PO was raised for and flags the
    # ones tagged to THIS timesheet's employee. Batched — one query.
    from models import Employee
    emp_ids = {po.employee_id for po in pos if getattr(po, "employee_id", None)}
    emp_names: dict[int, str] = {}
    if emp_ids:
        for eid, first, last in db.execute(
            select(Employee.id, Employee.first_name, Employee.last_name)
            .where(Employee.id.in_(emp_ids))
        ).all():
            emp_names[eid] = " ".join(p for p in [first, last] if p) or f"#{eid}"

    # POs this employee was billed against before (30 Sep 2026): most customers
    # never tag a PO to a person, so "this employee's POs" was empty and the GM
    # searched the customer's whole book. An invoice raised from one of THIS
    # employee's timesheets is the other proof a PO is theirs. One query.
    billed_before: dict[int, int] = {}
    if ts.employee_id:
        for po_id, n in db.execute(
            select(Invoice.po_id, func.count(Invoice.id))
            .join(Timesheet, Timesheet.id == Invoice.timesheet_id)
            .where(Timesheet.employee_id == ts.employee_id, Invoice.po_id.isnot(None))
            .group_by(Invoice.po_id)
        ).all():
            billed_before[int(po_id)] = int(n or 0)

    # 0173 — POs divided between employees: this employee's share of each.
    from models import POEmployeeShare
    shares_by_po: dict[int, dict] = {}
    divided: set[int] = set()
    po_ids_all = [po.id for po in pos]
    if po_ids_all:
        for sh in db.execute(select(POEmployeeShare).where(POEmployeeShare.po_id.in_(po_ids_all))).scalars():
            divided.add(sh.po_id)
            if ts.employee_id and sh.employee_id == ts.employee_id:
                amt, used = float(sh.amount or 0), float(sh.consumed_amount or 0)
                shares_by_po[sh.po_id] = {"amount": amt, "used": used, "balance": max(amt - used, 0.0)}

    allow_expired = split_po_rules()["allow_expired_po"]
    from services.currency import project_currency
    _project_cur = project_currency(db, ts.project_id)
    po_rows = []
    for po in pos:
        status = getattr(po.status, "value", po.status)
        expired = bool(po.end_date and po.end_date < today)
        # An EXPIRED PO stays selectable by request — many customers keep
        # billing against a PO past its end date while the renewal is signed —
        # unless Admin switched that off (`billing.allow_expired_po`). The
        # dropdown labels it "(expired)"; a cancelled PO is never on the menu,
        # and a zero balance is caught by the balance check on generate.
        selectable = status != POStatus.CANCELLED.value and (allow_expired or not expired)
        # 0174: a $ project draws $ POs only (and a ₹ project ₹ POs).
        cur_mismatch = (getattr(po, "currency", None) or "INR") != _project_cur
        if cur_mismatch:
            selectable = False
        # Cancelled POs that never funded this project are noise, not options.
        if status == POStatus.CANCELLED.value and po.id not in alloc_by_po:
            continue
        alloc = alloc_by_po.get(po.id)
        po_rows.append({
            "id": po.id,
            "po_number": po.po_number,
            "po_type": getattr(po.po_type, "value", po.po_type),
            "status": status,
            "start_date": po.start_date.isoformat() if po.start_date else None,
            "end_date": po.end_date.isoformat() if po.end_date else None,
            "total_value": _num(po.total_value),
            "used_value": _num(po.consumed_value),
            "balance_value": _num(po.balance_value),
            "expired": expired,
            "selectable": selectable,
            "project_allocated": _num(alloc.allocated_amount) if alloc else None,
            "project_used": _num(alloc.consumed_amount) if alloc else None,
            "employee_id": getattr(po, "employee_id", None),
            "employee_name": emp_names.get(getattr(po, "employee_id", None) or 0),
            # "This employee's PO" = tagged to them OR billed for them before.
            "employee_match": bool(
                (getattr(po, "employee_id", None) and po.employee_id == ts.employee_id)
                or po.id in billed_before or po.id in shares_by_po),
            "currency": getattr(po, "currency", None) or "INR",
            "currency_mismatch": cur_mismatch,
            "zero_rated": po.tax_slab is not None and float(po.tax_slab) == 0,
            # Divided between employees: None = not divided; else this
            # person's share ({amount, used, balance}) or {"none": True}.
            "employee_share": (shares_by_po.get(po.id) or {"none": True}) if po.id in divided else None,
            "tagged_to_employee": bool(getattr(po, "employee_id", None)
                                       and po.employee_id == ts.employee_id),
            "billed_before": billed_before.get(po.id, 0),
        })

    # Pre-select the PO already funding this project, if any.
    existing = active_po_allocation_for_project(db, ts.project_id)

    # ---- suggestion: the one obvious PO, when there is one ------------------
    # Live = selectable, not expired, Active, with balance (None = uncapped
    # Open PO, treated as live). Prefer a live employee-tagged PO whose dates
    # cover this timesheet's month (per-employee monthly POs); fall back to a
    # single live tagged PO. Never guess between several — the reviewer picks.
    _pe_sug = db.get(ProjectEmployee, ts.project_employee_id) if ts.project_employee_id else None
    sug_start, sug_end = sheet_billing_bounds(ts, _pe_sug)

    def _live(r):
        return (r["selectable"] and not r["expired"] and r["status"] == "Active"
                and (r["balance_value"] is None or r["balance_value"] > 0))

    def _covers(r):
        s = date.fromisoformat(r["start_date"]) if r["start_date"] else None
        e = date.fromisoformat(r["end_date"]) if r["end_date"] else None
        return (s is None or s <= sug_end) and (e is None or e >= sug_start)

    matched_live = [r for r in po_rows if r["employee_match"] and _live(r)]
    covering = [r for r in matched_live if _covers(r)]
    suggested = (covering[0] if len(covering) == 1
                 else matched_live[0] if len(matched_live) == 1 else None)

    # 27 Nov 2026 — no live PO: the work month may sit on a PO that has since
    # EXPIRED (Feb 2026 work billed in Nov). Suggest the PO whose dates cover the
    # month and whose balance pays the sheet, rather than leaving the project's
    # funding PO (often a later period with too little left) pre-selected.
    if suggested is None:
        try:
            _left = Decimal(str(billing_progress(db, ts).get("remaining") or 0))
        except Exception:  # noqa: BLE001 — a suggestion is advice only
            _left = Decimal(0)
        usable = [r for r in po_rows
                  if r["selectable"] and r["status"] != "Cancelled" and _covers(r)
                  and (r["balance_value"] is None or r["balance_value"] > 0)
                  and (r["employee_match"] or r.get("project_allocated") is not None)]
        enough = [r for r in usable
                  if r["balance_value"] is None or Decimal(str(r["balance_value"])) >= _left]
        pool = enough or usable
        pool.sort(key=lambda r: (not r["employee_match"],
                                 -(float(r["balance_value"]) if r["balance_value"] is not None else 1e18)))
        if pool:
            suggested = pool[0]

    # ---- the month's rate from Commercial Details ---------------------------
    assignment = get_assignment_or_400(db, ts)
    period_start, period_end = sheet_billing_bounds(ts, assignment)
    rate_rows = load_rate_rows(db, assignment.id)
    unit = getattr(assignment.billing_unit, "value", assignment.billing_unit)
    if not rate_rows:
        rate_rows = [RateRow.of(period_start, Decimal(assignment.billing_rate or 0))]
    if unit == "Yearly":
        # Keep this panel honest with the invoice engine, which bills a Yearly
        # assignment at its monthly equivalent.
        rate_rows = [RateRow.of(r.effective_from, r.rate / Decimal(12)) for r in rate_rows]
    subs = split_period_by_rate(period_start, period_end, rate_rows)
    # The stored row whose rate is in force for this period — Edit Rate in the
    # UI targets exactly this row (raw stored value, NOT the /12 Yearly view).
    from models import ProjectEmployeeRate
    current_row = db.execute(
        select(ProjectEmployeeRate)
        .where(ProjectEmployeeRate.project_employee_id == assignment.id,
               ProjectEmployeeRate.effective_from <= period_end)
        .order_by(ProjectEmployeeRate.effective_from.desc(), ProjectEmployeeRate.id.desc())
    ).scalars().first()
    rate_info = {
        "month": f"{ts.year}-{ts.month:02d}",
        "billing_unit": unit,
        "rate": _num(rate_for_date(rate_rows, period_end) or Decimal(assignment.billing_rate or 0)),
        "rate_split": len({s.rate for s in subs}) > 1,
        "sub_periods": [
            {"from": s.start.isoformat(), "to": s.end.isoformat(), "rate": _num(s.rate)}
            for s in subs
        ],
        "source": "Project Employee — Commercial Details",
        # For the Edit Rate / Add Rate buttons on the selection panel.
        "project_employee_id": assignment.id,
        "current_rate_row": {
            "id": current_row.id,
            "effective_from": current_row.effective_from.isoformat(),
            "rate": _num(current_row.rate),
        } if current_row is not None else None,
    }

    ts_emp = db.get(Employee, ts.employee_id) if ts.employee_id else None
    customer = db.get(Customer, project.customer_id) if project.customer_id else None
    progress = billing_progress(db, ts)
    # 0142 — what the dialog needs to split the sheet BY DATES and show each
    # part's amount before it is raised (the server prices it the same way).
    split_unit = progress.get("billing_unit") or unit
    s_window, s_days = split_day_weights(db, ts, split_unit)
    split_days = {
        "start": s_window[0].isoformat(), "end": s_window[1].isoformat(),
        "basis": "hours" if split_unit == "Hourly" else "days",
        "days": [{"date": d.isoformat(), "weight": float(w)} for d, w in s_days],
        "taken": [{"start": i.split_start.isoformat(), "end": i.split_end.isoformat(),
                   "split_no": i.split_no, "invoice_number": i.invoice_number}
                  for i in live_invoices(invoices_for(db, ts))
                  if i.split_no is not None and i.split_start is not None and i.split_end is not None],
    }
    return envelope(data={
        "pos": po_rows,
        # Names for the dialog's header (30 Sep 2026): the GM confirms WHOSE
        # month is being billed to WHOM without a second lookup.
        "project_name": project.name,
        "customer_name": customer.name if customer else None,
        "selected_po_id": existing.po_id if existing is not None else None,
        "suggested_po_id": suggested["id"] if suggested else None,
        "timesheet_employee_name": (
            " ".join(p for p in [ts_emp.first_name, ts_emp.last_name] if p)
            if ts_emp else None),
        "rate": rate_info,
        # Pre-fills the GM's "Invoice format" step: the customer's saved
        # column choice, and — when Finance returned the Proforma — why.
        "invoice_format": customer_invoice_format(db, ts.project_id),
        "returned_proforma": (
            {"invoice_number": returned.invoice_number, "reason": returned.returned_reason,
             "returned_at": returned.returned_at.isoformat() if returned.returned_at else None}
            if (returned := replaceable_proforma(db, ts)) is not None else None),
        # 0141 — how much of the sheet is already raised, and what is left, so
        # the dialog can split the rest across POs.
        "billing_progress": progress,
        "split_days": split_days,
        # Admin's split-PO rules (Settings ▸ Organisation ▸ Billing): the
        # dialog hides the split, caps the lines and marks expired POs off.
        "split_rules": split_po_rules(),
        "project_currency": _project_cur,
    })


@router.post("/{timesheet_id}/generate-invoice")
def generate_invoice_from_timesheet(
    timesheet_id: int,
    body: GenerateInvoiceIn | None = None,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(gated_write_action("timesheet.generate_invoice", "timesheets")),
):
    """Raise the PROFORMA invoice for an Approved timesheet (one per timesheet).

    Flow since 23 Sep 2026: the GM verifies the sheet and raises a Proforma
    (this route) → Finance reviews it on the invoice page and converts it to
    the original tax invoice (`POST /api/invoices/{id}/convert`) or returns it
    with a reason (`…/return`) → the GM reissues (`…/reissue`).

    sub_total comes from the invoice preview and tax from the KARNEX GST
    engine, exactly as the tax invoice will print — but NO PO balance moves
    here: the drawdown happens at conversion (`consume_po_for_invoice`), when
    the document becomes money against the PO. The PO is still resolved and
    validated now so the GM learns about a missing/expired PO before Finance
    does.
    """
    ts = get_timesheet_or_404(db, timesheet_id)
    if ts.status != TimesheetStatus.APPROVED:
        raise HTTPException(status_code=400,
                            detail="Only Approved timesheets can be invoiced")
    if body is not None and body.splits:
        return _raise_split_proformas(db, ts, body, user)
    # A Proforma Finance RETURNED is replaced by this call (same PI number);
    # anything else already on the sheet blocks a second document.
    live = live_invoices(invoices_for(db, ts))
    if live:
        if any(i.split_no is not None for i in live):
            raise HTTPException(status_code=409, detail=(
                "This timesheet is split across POs — raise what is left from the "
                "\"Split across POs\" section"))
        raise HTTPException(status_code=409,
                            detail="An invoice has already been generated for this timesheet")
    returned = replaceable_proforma(db, ts)

    preview = timesheet_invoice_preview(db, ts)  # 400s when no assignment exists
    if _apply_frozen_figures(ts, preview):
        log_activity(db, TimesheetActivityLog, "timesheet_id", ts.id, user.id,
                     "INVOICE_FIGURES_DRIFTED",
                     f"Live recompute gives {preview['totals']['live_sub_total']:,.2f} "
                     f"but the amount frozen at approval "
                     f"({preview['totals']['sub_total']:,.2f}) is billed. "
                     "Policy or calendar changed after approval — reject and "
                     "re-approve the sheet if the new figures are intended.")

    # Reviewer overrides from the editable Generate dialog. Applied to the
    # single line BEFORE tax/PO checks so every downstream figure (GST, PO
    # drawdown, balance guard) uses the verified numbers. Overrides are
    # logged — an invoice that differs from the computed sheet must say why
    # it does and who decided.
    override_qty = getattr(body, "quantity", None) if body is not None else None
    override_rate = getattr(body, "rate_per_unit", None) if body is not None else None
    if (override_qty is not None or override_rate is not None) and preview["line_items"]:
        li = preview["line_items"][0]
        qty = Decimal(str(override_qty if override_qty is not None else li["total_billed_qty"]))
        rate = Decimal(str(override_rate if override_rate is not None else li["rate_per_unit"]))
        amount = (qty * rate).quantize(Decimal("0.01"))
        li["total_billed_qty"] = float(qty)
        li["rate_per_unit"] = float(rate)
        li["amount"] = float(amount)
        preview["totals"]["sub_total"] = float(amount)
        log_activity(db, TimesheetActivityLog, "timesheet_id", ts.id, user.id,
                     "INVOICE_CALC_OVERRIDDEN",
                     f"Reviewer set qty={float(qty):g}, rate={float(rate):g}, "
                     f"amount={float(amount):,.2f} before generating the invoice")

    # Per-day round off (24 Oct 2026, 0148): a part month bills days × the
    # per-day figure rounded to the rupee; a full month is left exact. Not with
    # a manual qty / rate (that already decides the figure).
    per_day_round = None
    if (body is not None and getattr(body, "round_per_day", False) and preview["line_items"]
            and override_qty is None and override_rate is None):
        li = preview["line_items"][0]
        per_day_round = round_per_day(unit=li.get("billing_unit"), rate=li.get("rate_per_unit"),
                                      amount=li.get("amount"), per_day=li.get("per_day_charge"))
        if per_day_round is not None:
            li["total_billed_qty"] = float(per_day_round["days"])
            li["rate_per_unit"] = float(per_day_round["per_day"])
            li["amount"] = float(per_day_round["amount"])
            preview["totals"]["sub_total"] = float(per_day_round["amount"])
            log_activity(db, TimesheetActivityLog, "timesheet_id", ts.id, user.id, "INVOICE_PER_DAY_ROUNDED",
                         f"Per-day amount rounded to {float(per_day_round['per_day']):,.0f}: "
                         f"{float(per_day_round['days']):g} days = {float(per_day_round['amount']):,.2f} "
                         f"(was {float(per_day_round['before']):,.2f})")
    elif preview["line_items"] and override_qty is None and override_rate is None:
        # The default for every part month (24 Oct 2026, later): billed days ×
        # the per-day figure to the paisa, stored as days / per-day so the
        # printed row reads "30 × ₹8,387.10 = ₹2,51,613.00". Also corrects a
        # sheet frozen before the fix (its 4-dp qty lost up to ₹13).
        li = preview["line_items"][0]
        per_day_round = round_per_day(unit=li.get("billing_unit"), rate=li.get("rate_per_unit"),
                                      amount=li.get("amount"), per_day=li.get("per_day_charge"),
                                      step=Decimal("0.01"))
        if per_day_round is not None:
            li["total_billed_qty"] = float(per_day_round["days"])
            li["rate_per_unit"] = float(per_day_round["per_day"])
            li["amount"] = float(per_day_round["amount"])
            preview["totals"]["sub_total"] = float(per_day_round["amount"])

    sub_total = Decimal(str(preview["totals"]["sub_total"]))

    po_id = body.po_id if body is not None else None
    if po_id is not None:
        # The reviewer picked a PO in the selection step. Validate it really
        # can fund this project, then draw down from it — creating the
        # project allocation on first use. An EXPIRED PO is allowed here by
        # request (the picker labels it); a cancelled one never is.
        po = db.get(PurchaseOrder, po_id)
        project = db.get(Project, ts.project_id)
        if po is None or project is None or po.customer_id != project.customer_id:
            raise HTTPException(status_code=400,
                                detail="Selected PO does not belong to this project's customer")
        if getattr(po.status, "value", po.status) == POStatus.CANCELLED.value:
            raise HTTPException(status_code=400, detail="Selected PO is cancelled")
        _refuse_expired_po(po, split_po_rules())
        alloc = db.execute(
            select(POProjectAllocation).where(
                POProjectAllocation.po_id == po.id,
                POProjectAllocation.project_id == ts.project_id,
            )
        ).scalars().first()
        if alloc is None:
            alloc = POProjectAllocation(
                po_id=po.id,
                project_id=ts.project_id,
                allocated_amount=Decimal(str(po.balance_value or 0)),
                consumed_amount=Decimal("0"),
            )
            db.add(alloc)
            db.flush()
    else:
        # No selection sent. Auto-linking is only safe when it cannot pick the
        # wrong PO: an explicit allocation, or exactly one live candidate.
        # With several live POs the old behaviour raised the invoice with NO
        # PO at all — silently skipping the drawdown — so that now refuses.
        alloc = resolve_or_create_po_allocation_for_project(db, ts.project_id)
        if alloc is None:
            project = db.get(Project, ts.project_id)
            live = db.execute(
                select(PurchaseOrder).where(
                    PurchaseOrder.customer_id == project.customer_id,
                    PurchaseOrder.status == POStatus.ACTIVE,
                )
            ).scalars().all()
            live = [p for p in live
                    if (p.end_date is None or p.end_date >= date.today())
                    and Decimal(str(p.balance_value or 0)) > 0]
            if live:
                raise HTTPException(
                    status_code=400,
                    detail="This customer has multiple live POs — select which PO funds "
                           "this invoice before generating",
                )
        po = db.get(PurchaseOrder, alloc.po_id) if alloc is not None else None
    if po_id is None:
        # Auto-resolved POs keep the strict guard (no billing an expired PO the
        # reviewer never saw). An explicitly selected PO already passed its own
        # checks above, and may legitimately be expired.
        assert_po_allows_new_drawdown(po, action="generate invoice")

    line_rows = [
        InvoiceLine(
            s_no=int(li.get("s_no") or i),
            description=str(li.get("description") or ""),
            qty=Decimal(str(li.get("total_billed_qty") or 0)),
            rate=Decimal(str(li.get("rate_per_unit") or 0)),
            amount=Decimal(str(li.get("amount") or 0)),
        )
        for i, li in enumerate(preview["line_items"], start=1)
    ]
    # lines=[] on purpose — GST on the EXACT sub-total, identical to the
    # preview popup. Feeding the lines re-derived the tax base from qty x rate,
    # which under a mid-month rate split differs from the split-sum amount, so
    # the generated invoice could carry a different tax than the preview the
    # reviewer just approved. (Monthly lines now reconcile by construction,
    # but the split Hourly/Daily case does not.)
    tax_amount, grand_total, _gst = karnex_gst_tax_and_grand(
        db, po=po, project_id=ts.project_id, lines=[], sub_total=sub_total,
    )
    ensure_po_covers(po, po_draw_amount(sub_total))   # a PO covers the value before GST
    from services.currency import ensure_po_matches_project, ensure_share_covers
    ensure_po_matches_project(db, po, ts.project_id)   # 0174 — $ project, $ PO
    ensure_share_covers(db, po, ts.employee_id, po_draw_amount(sub_total))

    # The Proforma is dated the day the GM raises it; Finance may correct the
    # date before converting. Due date = invoice date + the branch's invoice
    # credit days, else the PO's payment terms, else 30 (invoice_credit_days).
    invoice_dt = date.today()
    if returned is not None:
        # Reissue: the returned document goes, its number stays.
        proforma_number = returned.proforma_number or returned.invoice_number
        log_activity(db, TimesheetActivityLog, "timesheet_id", ts.id, user.id, "PROFORMA_REISSUED",
                     f"Proforma {proforma_number} reissued after Finance returned it: {returned.returned_reason}")
        db.delete(returned)
        db.flush()
    else:
        proforma_number = next_sequence_number(db, Invoice, Invoice.invoice_number, PROFORMA_PREFIX, Invoice.proforma_number)
        ensure_unique_invoice_number(db, proforma_number)
    invoice_format = resolve_invoice_format(db, ts.project_id, getattr(body, "invoice_format", None))
    invoice = Invoice(
        invoice_number=proforma_number,
        proforma_number=proforma_number,
        kind=InvoiceKind.PROFORMA.value,
        invoice_format=invoice_format,
        po_id=po.id if po is not None else None,
        project_id=ts.project_id,
        timesheet_id=ts.id,
        invoice_date=invoice_dt,
        due_date=invoice_dt + timedelta(days=invoice_credit_days(db, ts.project_id, po)[0]),
        sub_total=sub_total,
        tax_amount=tax_amount,
        grand_total=grand_total,
        paid_amount=Decimal("0"),
        balance_amount=grand_total,
        payment_status=PaymentStatus.UNPAID,
        lines=line_rows,
        per_day_rate=per_day_round["per_day"] if per_day_round else None,
        per_day_days=per_day_round["days"] if per_day_round else None,
    )
    apply_round_off(invoice, bool(getattr(body, "round_off", False)))
    grand_total = invoice.grand_total
    db.add(invoice)
    db.flush()
    freeze_parties(db, invoice)          # 0143 — the address of the day stays on it
    log_activity(db, TimesheetActivityLog, "timesheet_id", ts.id, user.id, "PROFORMA_GENERATED",
                 f"Proforma invoice {proforma_number} raised for {float(grand_total):,.2f} "
                 f"({format_summary(invoice_format)})")
    notify_proforma_ready(db, invoice, ts, user)
    db.commit()
    db.refresh(invoice)
    return envelope(
        data={"invoice": serialize_invoice(invoice, detail=True, db=db), "timesheet_id": ts.id},
        message=f"Proforma invoice {proforma_number} raised — Finance has been notified",
    )


def _refuse_expired_po(po: PurchaseOrder, rules: dict) -> None:
    """A PO past its end date may be drawn only while Admin allows it
    (Settings ▸ Organisation ▸ Billing, `billing.allow_expired_po`)."""
    if not rules.get("allow_expired_po", True) and po.end_date and po.end_date < date.today():
        raise HTTPException(status_code=400, detail=(
            f"PO {po.po_number} ended on {po.end_date:%d %b %Y} — billing an expired PO is "
            "switched off. Renew the PO, or ask Admin to allow it in Settings ▸ Organisation ▸ Billing"))


def split_day_weights(db: Session, ts: Timesheet, unit: str | None) -> tuple[tuple, list[tuple]]:
    """0142 — (window, [(date, weight)]) for splitting a sheet BY DATES.

    Weight = billable hours on an Hourly rate, else billable days — the same
    billed days the sheet's invoice counts, so a Monthly rate is shared by
    them. Every day of the window is listed (0 where nothing is billable)."""
    from services.timesheets import sheet_period_bounds as _bounds
    pe = db.get(ProjectEmployee, ts.project_employee_id) if ts.project_employee_id else None
    window = _bounds(ts, pe)
    rows = db.execute(select(TimesheetEntry).where(TimesheetEntry.timesheet_id == ts.id)).scalars().all()
    by_day: dict[date, Decimal] = {}
    for e in rows:
        w = e.billable_hours if unit == "Hourly" else e.billable_days
        by_day[e.entry_date] = by_day.get(e.entry_date, Decimal("0")) + Decimal(str(w or 0))
    days = []
    d = window[0]
    while d <= window[1]:
        days.append((d, by_day.get(d, Decimal("0"))))
        d += timedelta(days=1)
    return window, days


def _raise_split_proformas(db: Session, ts: Timesheet, body: GenerateInvoiceIn,
                           user: CurrentUser):
    """0141 — one Proforma per PO for an Approved sheet whose month one PO
    cannot cover. Each part: its own PI number, PO, GST and due date; the
    parts add back to the figure frozen at approval (`plan_splits` — the last
    part of a finishing split takes the exact remainder). A part may be raised
    later (the rest stays "to bill"). Returned parts are replaced, their PI
    numbers reused. No PO balance moves here — conversion draws each part."""
    rules = split_po_rules()
    if not rules["enabled"]:
        raise HTTPException(status_code=403, detail=(
            "Splitting a timesheet across POs is switched off — Admin can turn it on in "
            "Settings ▸ Organisation ▸ Billing"))
    if body.quantity is not None or body.rate_per_unit is not None:
        raise HTTPException(status_code=400, detail=(
            "Qty / rate overrides cannot be combined with a split — fix the rate in "
            "Commercial Details, then split"))
    invs = invoices_for(db, ts)
    live_parts = [i for i in live_invoices(invs) if i.split_no is not None]
    if len(live_parts) + len(body.splits) > rules["max_parts"]:
        raise HTTPException(status_code=400, detail=(
            f"A timesheet may be split into at most {rules['max_parts']} parts "
            f"({len(live_parts)} already raised) — Admin sets this in Settings ▸ Organisation ▸ Billing"))
    if any(i.split_no is None for i in live_invoices(invs)):
        raise HTTPException(status_code=409,
                            detail="An invoice for the whole timesheet already exists")
    preview = timesheet_invoice_preview(db, ts)
    _apply_frozen_figures(ts, preview)
    li = (preview.get("line_items") or [{}])[0]
    progress = billing_progress(db, ts, invs)
    total = Decimal(str(preview["totals"]["sub_total"]))
    live = live_invoices(invs)
    already = sum((Decimal(str(i.sub_total or 0)) for i in live), Decimal("0"))
    remaining = max(Decimal("0"), total - already)
    if remaining <= Decimal("0.01"):
        raise HTTPException(status_code=409, detail="Nothing is left to bill on this timesheet")
    total_qty = Decimal(str(li.get("total_billed_qty") or 0))
    used_qty = sum((Decimal(str(i.split_qty or 0)) for i in live), Decimal("0"))
    rate = Decimal(str(li["rate_per_unit"])) if li.get("rate_per_unit") else None
    unit_name = str(li.get("billing_unit") or progress.get("billing_unit") or "")
    raw = [s.model_dump() for s in body.splits]
    dated = any(s.get("start_date") or s.get("end_date") for s in raw)
    ranges: dict[int, dict] = {}
    if dated:
        # 0142 — split BY DATES: the server prices each date range.
        if any(i.split_start is None for i in live if i.split_no is not None):
            raise HTTPException(status_code=409, detail=(
                "This timesheet was already split by hours / amount — raise the rest the same way"))
        window, days = split_day_weights(db, ts, unit_name)
        taken = [(i.split_start, i.split_end) for i in live
                 if i.split_no is not None and i.split_start is not None]
        try:
            dparts = plan_date_splits(raw, days=days, window=window, total=total, taken=taken)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        ranges = {p["po_id"]: p for p in dparts}
        raw = [{"po_id": p["po_id"], "amount": float(p["amount"])} for p in dparts]
    elif any(i.split_start is not None for i in live if i.split_no is not None):
        raise HTTPException(status_code=409, detail=(
            "This timesheet was split by dates — give the remaining days a date range"))
    try:
        parts = plan_splits(
            raw, remaining=remaining,
            remaining_qty=max(Decimal("0"), total_qty - used_qty) if total_qty else None,
            rate=rate, unit=str(li.get("billing_unit") or progress.get("billing_unit") or ""),
            rate_split=bool(li.get("rate_split")))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    project = db.get(Project, ts.project_id)
    pos: dict[int, PurchaseOrder] = {}
    for p in parts:
        po = db.get(PurchaseOrder, p["po_id"])
        if po is None or project is None or po.customer_id != project.customer_id:
            raise HTTPException(status_code=400,
                                detail="A selected PO does not belong to this project's customer")
        if getattr(po.status, "value", po.status) == POStatus.CANCELLED.value:
            raise HTTPException(status_code=400, detail=f"PO {po.po_number} is cancelled")
        _refuse_expired_po(po, rules)
        ensure_po_covers(po, po_draw_amount(p["amount"]))   # names the PO in its 400
        from services.currency import ensure_po_matches_project, ensure_share_covers
        ensure_po_matches_project(db, po, ts.project_id)
        ensure_share_covers(db, po, ts.employee_id, po_draw_amount(p["amount"]))
        pos[po.id] = po
        if db.execute(select(POProjectAllocation).where(
                POProjectAllocation.po_id == po.id,
                POProjectAllocation.project_id == ts.project_id)).scalars().first() is None:
            db.add(POProjectAllocation(po_id=po.id, project_id=ts.project_id,
                                       allocated_amount=Decimal(str(po.balance_value or 0)),
                                       consumed_amount=Decimal("0")))
            db.flush()

    # Returned parts go; their PI numbers are reused in order.
    reuse = [r.proforma_number or r.invoice_number for r in returned_proformas(db, ts)]
    for r in returned_proformas(db, ts):
        db.delete(r)
    db.flush()
    next_no = max([i.split_no or 0 for i in live] + [0]) + 1
    unit = str(li.get("billing_unit") or "")
    unit_word = {"Hourly": "hours", "Daily": "days"}.get(unit, "of the month")
    invoice_format = resolve_invoice_format(db, ts.project_id, getattr(body, "invoice_format", None))
    created: list[Invoice] = []
    for p in parts:
        po = pos[p["po_id"]]
        if reuse:
            number = reuse.pop(0)
        else:
            number = next_sequence_number(db, Invoice, Invoice.invoice_number, PROFORMA_PREFIX, Invoice.proforma_number)
            ensure_unique_invoice_number(db, number)
        qty = p["qty"]
        rng = ranges.get(p["po_id"])
        if rng is not None:
            share = (f"{rng['start']:%d %b %Y} to {rng['end']:%d %b %Y}, "
                     f"{rng['days']} day{'s' if rng['days'] != 1 else ''}")
        else:
            share = (f"{qty.normalize():f} of {total_qty.normalize():f} {unit_word}"
                     if qty is not None and total_qty and unit in ("Hourly", "Daily")
                     else f"₹{p['amount']:,.2f} of ₹{total:,.2f}")
        desc = f"{li.get('description') or 'Services'} — part {next_no} (PO {po.po_number}: {share})"
        tax_amount, grand_total, _gst = karnex_gst_tax_and_grand(
            db, po=po, project_id=ts.project_id, lines=[], sub_total=p["amount"])
        invoice_dt = date.today()
        inv = Invoice(
            invoice_number=number, proforma_number=number, kind=InvoiceKind.PROFORMA.value,
            invoice_format=invoice_format, po_id=po.id, project_id=ts.project_id,
            timesheet_id=ts.id, split_no=next_no, split_qty=qty,
            split_start=rng["start"] if rng else None, split_end=rng["end"] if rng else None,
            invoice_date=invoice_dt,
            due_date=invoice_dt + timedelta(days=invoice_credit_days(db, ts.project_id, po)[0]),
            sub_total=p["amount"], tax_amount=tax_amount, grand_total=grand_total,
            paid_amount=Decimal("0"), balance_amount=grand_total, payment_status=PaymentStatus.UNPAID,
            lines=[InvoiceLine(s_no=1, description=desc[:500],
                               qty=qty if qty is not None else Decimal("1"),
                               rate=rate if (rate is not None and qty is not None) else p["amount"],
                               amount=p["amount"])],
        )
        apply_round_off(inv, bool(getattr(body, "round_off", False)))
        db.add(inv)
        db.flush()
        freeze_parties(db, inv)          # 0143 — the address of the day stays on it
        created.append(inv)
        log_activity(db, TimesheetActivityLog, "timesheet_id", ts.id, user.id, "PROFORMA_GENERATED",
                     f"Proforma {number} raised for part {next_no} on PO {po.po_number}: "
                     f"{share} = {float(p['amount']):,.2f} before GST ({format_summary(invoice_format)})")
        notify_proforma_ready(db, inv, ts, user)
        next_no += 1
    db.commit()
    for inv in created:
        db.refresh(inv)
    progress = billing_progress(db, ts)
    left = progress.get("remaining") or 0
    msg = (f"{len(created)} Proforma{'s' if len(created) > 1 else ''} raised "
           f"({', '.join(i.invoice_number for i in created)}) — Finance has been notified")
    if left > 0.01:
        msg += f". ₹{left:,.2f} of this timesheet is still to bill."
    return envelope(
        data={"invoices": [serialize_invoice(i, detail=True, db=db) for i in created],
              "invoice": serialize_invoice(created[0], detail=True, db=db),
              "timesheet_id": ts.id, "billing_progress": progress},
        message=msg,
    )


# ---------------------------------------------------------------- activity log

@router.get("/{timesheet_id}/activity-log")
def get_timesheet_activity_log(
    timesheet_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(get_current_user),
    _acc: CurrentUser = Depends(TS_VIEW),
):
    """Chronological timesheet audit trail with user names (PO-activity-log style)."""
    ts = get_timesheet_or_404(db, timesheet_id)
    _require_owner_or(db, user, ts, "HR", "Finance", "Sales_Head")
    rows = db.execute(
        text(
            "SELECT l.id, l.user_id, r.username, r.full_name, l.action_type, l.comment, "
            "       l.timestamp "
            "FROM timesheet_activity_log l "
            "LEFT JOIN registration_data r ON r.id = l.user_id "
            "WHERE l.timesheet_id = :tid "
            "ORDER BY l.timestamp ASC, l.id ASC"
        ),
        {"tid": ts.id},
    ).mappings().all()
    return envelope(data=[
        {
            "id": row["id"],
            "comment": row["comment"],
            "timestamp": row["timestamp"].isoformat() if row["timestamp"] else None,
            "action_type": row["action_type"],
            "user": row["full_name"] or row["username"],
            "user_id": row["user_id"],
        }
        for row in rows
    ])


# ---------------------------------------------------------------- reports (register before /{timesheet_id})

@router.get("/reports/due")
def timesheets_report_due(
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(gated_write("timesheets", "HR", "Finance", "RMG")),
):
    """RMG due report: one row per active assignment/month lacking approval."""
    rows = due_report_rows(db)
    return envelope(data=rows, message=f"{len(rows)} due row(s)")


@router.get("/reports/for-submission")
def timesheets_report_for_submission(
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(gated_write("timesheets", "HR", "Finance", "RMG")),
):
    rows = for_submission_report_rows(db)
    return envelope(data=rows, message=f"{len(rows)} timesheet(s) pending submission")


@router.get("/reports/approvals")
def timesheets_report_approvals(
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(gated_write("timesheets", "HR", "Finance", "RMG")),
):
    rows = approvals_report_rows(db)
    return envelope(data=rows, message=f"{len(rows)} timesheet(s) for approval review")


# ---------------------------------------------------------------- timesheet due (legacy month filter)

def _validate_period_params(month: int, year: int) -> None:
    if not 1 <= month <= 12:
        raise HTTPException(status_code=400, detail="month must be between 1 and 12")
    if year < 2000 or year > 2100:
        raise HTTPException(status_code=400, detail="year is out of range")


@router.get("/due")
def timesheets_due(
    month: int,
    year: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(gated_write("timesheets", "HR", "Finance", "RMG")),
):
    """Active assignments with no Approved/Submitted timesheet for the period.

    NOTE: on-demand report — this app has no cron scheduler, so pair it with
    POST /api/timesheets/due/remind to nudge employees.
    """
    _validate_period_params(month, year)
    rows = _due_rows(db, month, year)
    return envelope(data=rows,
                    message=f"{len(rows)} assignment(s) due for {period_label(year, month)}")


@router.post("/due/remind")
def remind_timesheets_due(
    month: int,
    year: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(gated_write("timesheets", "HR", "RMG")),
):
    """Bell-notify linked users of employees whose timesheets are due (on-demand)."""
    _validate_period_params(month, year)
    rows = _due_rows(db, month, year)
    notified = 0
    for row in rows:
        emp = db.get(Employee, row["employee_id"])
        if not emp or not emp.user_id:
            continue
        project_label = row["project_title"] or f"project #{row['project_id']}"
        notify_user(
            db, emp.user_id,
            f"Timesheet due for {period_label(year, month)} — {project_label}",
            f"Your timesheet for {period_label(year, month)} on {project_label} is "
            f"{row['status'].lower()}. Please create/submit it.",
            "/timesheets", actor=user,
        )
        notified += 1
    db.commit()
    return envelope(data={"due": len(rows), "notified": notified},
                    message=f"{notified} employee notification(s) created")


@router.get("/{timesheet_id}")
def get_timesheet(
    timesheet_id: int,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(get_current_user),
    _acc: CurrentUser = Depends(TS_VIEW),
):
    ts = get_timesheet_or_404(db, timesheet_id)
    _require_owner_or(db, user, ts, "HR", "Finance", "RMG", "Sales", "Sales_Head")
    entries = db.execute(
        select(TimesheetEntry).where(TimesheetEntry.timesheet_id == ts.id)
        .order_by(TimesheetEntry.entry_date)
    ).scalars().all()
    data = timesheet_detail_out(db, ts, entries)
    # Persist lazy same-customer branch backfill from ensure_project_branch_id.
    project = db.get(Project, ts.project_id)
    if project is not None and db.is_modified(project):
        db.commit()
    return envelope(data=data)
