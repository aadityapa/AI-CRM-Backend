"""Put another employee on a project assignment (5 Dec 2026).

Reported: a project named for Manjeet Singh had Navakoti Snigdha mapped by
mistake, and nothing let Sales put the right person on it. A mapping is the
PROJECT side (dates, rates, leave rows, release plan); the person on it may be
corrected while nothing has been billed or approved for them yet:

* refused once a timesheet of the assignment is Submitted / Approved, or any
  timesheet of it has an invoice (that is someone's billed work — exit them and
  assign the other person instead);
* refused when the new person is already on the project, or has a leave
  application approved against this assignment;
* Draft / Rejected timesheets move to the new person (refused when the new person
  already has a sheet for that month on this project);
* pending / rejected leave applications, the assignment's leave-ledger rows
  (``pe_*:<pe id>:`` sources) and the Project History row move with it;
* everything per assignment (rates, leave balances, release plan) stays.

``swap_block(db, pe)`` is the reason in words, or None — the Team step shows it.
"""
from __future__ import annotations

from datetime import date

from fastapi import HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from models import Employee, LeaveAccrualEvent, LeaveApplication, ProjectEmployee
from models.finance import Invoice
from models.hr import EmployeeProjectHistory
from models.timesheets import Timesheet, TimesheetStatus

MIN_REASON = 5
_OPEN_SHEETS = (TimesheetStatus.DRAFT.value, TimesheetStatus.REJECTED.value)


def _ev(v) -> str:
    return getattr(v, "value", v) or ""


def _sheets(db: Session, pe: ProjectEmployee) -> list[Timesheet]:
    return list(db.execute(select(Timesheet).where(or_(
        Timesheet.project_employee_id == pe.id,
        (Timesheet.project_id == pe.project_id) & (Timesheet.employee_id == pe.employee_id),
    ))).scalars().all())


def swap_block(db: Session, pe: ProjectEmployee) -> str | None:
    """Why this assignment's person can no longer be changed — or None."""
    sheets = _sheets(db, pe)
    locked = [t for t in sheets if _ev(t.status) not in _OPEN_SHEETS]
    if locked:
        return (f"{len(locked)} timesheet(s) of this person are already submitted or approved — "
                "exit them from the project and assign the other person instead")
    ids = [t.id for t in sheets]
    if ids:
        n = db.execute(select(func.count()).select_from(Invoice)
                       .where(Invoice.timesheet_id.in_(ids))).scalar() or 0
        if n:
            return (f"{n} invoice(s) were raised from this person's timesheets — "
                    "exit them from the project and assign the other person instead")
    approved = db.execute(select(func.count()).select_from(LeaveApplication).where(
        LeaveApplication.project_employee_id == pe.id,
        LeaveApplication.status == "Approved",
    )).scalar() or 0
    if approved:
        return f"{approved} approved leave application(s) are on this assignment"
    return None


def swap_blocks(db: Session, pes: list[ProjectEmployee]) -> dict[int, str | None]:
    out: dict[int, str | None] = {}
    for pe in pes:
        try:
            with db.begin_nested():
                out[pe.id] = swap_block(db, pe)
        except Exception:  # pragma: no cover - a read never fails the page
            out[pe.id] = None
    return out


def _name(e: Employee | None) -> str:
    if not e:
        return "the employee"
    return " ".join(x for x in (e.first_name, e.last_name) if x) or e.email or f"Employee #{e.id}"


def change_employee(db: Session, pe: ProjectEmployee, new_employee_id: int, reason: str = "") -> dict:
    """Move the assignment to another person. Does not commit."""
    reason = (reason or "").strip()
    if len(reason) < MIN_REASON:
        raise HTTPException(status_code=400, detail="Say in a few words why the employee changes")
    if new_employee_id == pe.employee_id:
        raise HTTPException(status_code=400, detail="That is already the employee on this assignment")
    new = db.get(Employee, new_employee_id)
    if not new:
        raise HTTPException(status_code=400, detail="Employee not found")
    other = db.execute(select(ProjectEmployee).where(
        ProjectEmployee.project_id == pe.project_id,
        ProjectEmployee.employee_id == new_employee_id,
    )).scalars().first()
    if other:
        raise HTTPException(status_code=409, detail=f"{_name(new)} is already on this project")
    block = swap_block(db, pe)
    if block:
        raise HTTPException(status_code=409, detail=f"The employee cannot be changed — {block}.")

    old = db.get(Employee, pe.employee_id)
    old_id = pe.employee_id
    sheets = _sheets(db, pe)
    for ts in sheets:
        clash = db.execute(select(Timesheet.id).where(
            Timesheet.project_id == pe.project_id, Timesheet.employee_id == new_employee_id,
            Timesheet.year == ts.year, Timesheet.month == ts.month, Timesheet.id != ts.id,
        )).first()
        if clash:
            raise HTTPException(status_code=409, detail=(
                f"{_name(new)} already has a timesheet for {ts.month:02d}/{ts.year} on this project"))
    for ts in sheets:
        ts.employee_id = new_employee_id
        ts.project_employee_id = pe.id
    moved_leave = 0
    for app in db.execute(select(LeaveApplication).where(
            LeaveApplication.project_employee_id == pe.id)).scalars().all():
        app.employee_id = new_employee_id
        moved_leave += 1
    for ev in db.execute(select(LeaveAccrualEvent).where(
            LeaveAccrualEvent.employee_id == old_id,
            or_(LeaveAccrualEvent.source.like(f"pe_credit:{pe.id}:%"),
                LeaveAccrualEvent.source.like(f"pe_carry:{pe.id}:%"),
                LeaveAccrualEvent.source.like(f"pe_cycle_expire:{pe.id}:%"),
                LeaveAccrualEvent.source.like(f"pe_expire:{pe.id}:%"),
                LeaveAccrualEvent.source.like(f"pe_relink:{pe.id}:%"),
                LeaveAccrualEvent.note.like(f"%PE#{pe.id}%")))).scalars().all():
        ev.employee_id = new_employee_id
    history = db.execute(select(EmployeeProjectHistory).where(
        EmployeeProjectHistory.project_id == pe.project_id,
        EmployeeProjectHistory.employee_id == old_id,
        EmployeeProjectHistory.end_date.is_(None),
    )).scalars().all()
    if history:
        for h in history:
            h.employee_id = new_employee_id
    else:
        from services.projects import add_history_entry
        add_history_entry(db, pe.project_id, new, pe.onboarding_date or date.today())
    pe.employee_id = new_employee_id
    db.flush()
    try:
        from services import customer_activity
        from models import Project
        project = db.get(Project, pe.project_id)
        if project is not None:
            customer_activity.record(
                db, project.customer_id, "PROJECT_EMPLOYEE_CHANGED",
                f"{project.name}: {_name(old)} replaced by {_name(new)} — {reason}",
                entity="project", entity_id=project.id, subject=project.name)
    except Exception:  # pragma: no cover - the log never undoes the change
        pass
    return {
        "pe_id": pe.id, "old_employee_id": old_id, "old_name": _name(old),
        "employee_id": new_employee_id, "name": _name(new),
        "timesheets_moved": len(sheets), "leave_moved": moved_leave,
    }
