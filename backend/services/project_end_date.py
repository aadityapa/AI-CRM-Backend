"""Change a project's last working day after it was set (24 Nov 2026).

Reported with a screenshot: a project closed on 30 Jun 2026 ("PO ended and did
not renew") was extended by the customer, and nothing on the project page could
move the date — Edit project has no date, and Close project refuses a closed
project. The team stayed on the bench and no timesheet could be created for July.

`change_end_date` moves `project.end_date` and everything that hangs off it:

* **Later date (extension).** Every assignment that ended ON the old last
  working day (the closure capped or exited it there) runs to the new day —
  or to its own earlier plan, kept in `closure_capped_exits`. People who left
  before the old day are not touched (their exit is a fact about them).
  - New day still to come → the close becomes SCHEDULED again: the people are
    back on the project (not exited, active, accrual running), the project is
    Active, and the daily job closes it after the new day as usual.
  - New day already gone → the project stays closed; the people's exit date
    and their Project History rows move to the new day.
  Then every month from the old last day up to min(new day, this month) gets a
  **Draft** timesheet with its days generated (`new_draft_sheet`) — the
  "from that day the timesheet is in Draft, we add the days" ask. A Draft /
  Rejected sheet of the old last month gains the days it did not have.
* **Earlier date.** Assignments running past the new day are capped at it; the
  Draft / Rejected sheets of later months go (`drop_sheets_after_end`) and the
  days after it leave the Draft sheet of the new last month. A Submitted /
  Approved / invoiced sheet holding days after the new day blocks the change —
  the refusal names it.

The reason (≥ 10 characters) and old → new date go on the customer's Activity
Log. Caller commits.
"""
from __future__ import annotations

import logging
from calendar import monthrange
from datetime import date

import sqlalchemy as sa
from sqlalchemy.orm import Session

from models import Employee, Project, ProjectEmployee, ProjectStatus, Timesheet, TimesheetStatus
from services.project_closure import (
    MIN_REASON_LENGTH, STATE_CLOSED, STATE_OPEN, ClosureConflict, ClosureError, apply_project_close,
    closure_state,
)

log = logging.getLogger("karnex.projects.end_date")

EDITABLE = (TimesheetStatus.DRAFT, TimesheetStatus.REJECTED)


def _month_key(d: date) -> tuple[int, int]:
    return d.year, d.month


def months_between(first: date, last: date) -> list[tuple[int, int]]:
    """(year, month) from first's month through last's month, oldest first. PURE."""
    out: list[tuple[int, int]] = []
    y, m = first.year, first.month
    while (y, m) <= (last.year, last.month):
        out.append((y, m))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def new_exit_date(current: date | None, old_end: date, new_end: date, planned: str | None) -> date | None:
    """Where one assignment's exit goes when the project's last day moves. PURE.

    `planned` = the exit it had before the close capped it (closure_capped_exits),
    "" / None when it was open-ended. Returns None when the assignment is not
    affected (it left before the old last day, or before the new one).
    """
    if new_end >= old_end:
        if current is None or current != old_end:
            return None          # left earlier on their own, or open — leave it
        if planned:
            return min(date.fromisoformat(planned), new_end)
        return new_end
    # earlier: cap whoever runs past the new day
    if current is None or current > new_end:
        return new_end
    return None


def _names(db: Session, pes: list[ProjectEmployee]) -> dict[int, str]:
    ids = {pe.employee_id for pe in pes}
    if not ids:
        return {}
    rows = db.execute(sa.select(Employee.id, Employee.first_name, Employee.last_name)
                      .where(Employee.id.in_(ids))).all()
    return {r[0]: " ".join(p for p in (r[1], r[2]) if p) or f"Employee #{r[0]}" for r in rows}


def _locked_after(db: Session, project: Project, new_end: date) -> list[str]:
    """Sheets that cannot lose days after `new_end` (sent, approved or invoiced)."""
    from models.finance import Invoice
    from services.timesheets import sheet_period_bounds

    rows = db.execute(sa.select(Timesheet).where(Timesheet.project_id == project.id)).scalars().all()
    out = []
    for ts in rows:
        invoiced = db.execute(sa.select(sa.func.count(Invoice.id))
                              .where(Invoice.timesheet_id == ts.id)).scalar() or 0
        if ts.status in EDITABLE and not invoiced:
            continue
        pe = db.get(ProjectEmployee, ts.project_employee_id) if ts.project_employee_id else None
        _, end = sheet_period_bounds(ts, pe)
        if end > new_end:
            status = getattr(ts.status, "value", ts.status)
            out.append(f"{date(ts.year, ts.month, 1):%b %Y} ({'invoiced' if invoiced else status})")
    return out


def preview(db: Session, project: Project, new_end: date, today: date | None = None) -> dict:
    """What the change would do — the dialog shows this before saving."""
    today = today or date.today()
    old_end = project.end_date
    if old_end is None:
        return {"ok": False, "reason": "This project has no last working day yet — use Close project."}
    pes = list(db.execute(sa.select(ProjectEmployee).where(ProjectEmployee.project_id == project.id)
                          .order_by(ProjectEmployee.id)).scalars().all())
    capped = project.closure_capped_exits or {}
    names = _names(db, pes)
    people = []
    for pe in pes:
        to = new_exit_date(pe.exit_date, old_end, new_end, capped.get(str(pe.id)))
        if to is None:
            continue
        people.append({"project_employee_id": pe.id, "employee_id": pe.employee_id,
                       "name": names.get(pe.employee_id), "from": pe.exit_date.isoformat() if pe.exit_date else None,
                       "to": to.isoformat(), "back_on_project": bool(pe.is_exit and to >= today)})
    sheets: list[str] = []
    if new_end > old_end:
        last = min(new_end, today)
        sheets = [f"{date(y, m, 1):%b %Y}" for (y, m) in months_between(old_end, last)] if last >= old_end else []
    blocked = _locked_after(db, project, new_end) if new_end < old_end else []
    return {
        "ok": not blocked and new_end != old_end,
        "old_end": old_end.isoformat(),
        "new_end": new_end.isoformat(),
        "direction": "later" if new_end > old_end else ("earlier" if new_end < old_end else "same"),
        "state_after": STATE_CLOSED if new_end < today else "scheduled",
        "people": people,
        "draft_months": sheets,
        "blocked": blocked,
    }


def change_end_date(db: Session, project: Project, *, new_end: date, reason: str, user,
                    today: date | None = None) -> dict:
    """Move the last working day. Raises ClosureError / ClosureConflict. Caller commits."""
    from services.billing_rules import drop_sheets_after_end, month_in_window
    from services.projects import open_history_row
    from models import EmployeeProjectHistory, TimesheetEntry

    today = today or date.today()
    if closure_state(project) == STATE_OPEN or project.end_date is None:
        raise ClosureConflict("This project has no last working day yet — use Close project.")
    reason = (reason or "").strip()
    if len(reason) < MIN_REASON_LENGTH:
        raise ClosureError(f"Give a reason of at least {MIN_REASON_LENGTH} characters.")
    old_end = project.end_date
    if new_end == old_end:
        raise ClosureError(f"The last working day is already {old_end:%d %b %Y}.")

    pes = list(db.execute(sa.select(ProjectEmployee).where(ProjectEmployee.project_id == project.id)
                          .order_by(ProjectEmployee.id)).scalars().all())
    names = _names(db, pes)
    late = [names.get(pe.employee_id, f"#{pe.employee_id}") for pe in pes
            if pe.onboarding_date and pe.onboarding_date > new_end and not pe.is_exit]
    if late:
        raise ClosureError("These people start after that day — change their onboarding first: "
                           + ", ".join(sorted(late)) + ".")
    if new_end < old_end:
        blocked = _locked_after(db, project, new_end)
        if blocked:
            raise ClosureConflict(
                f"These timesheets already hold days after {new_end:%d %b %Y}: {', '.join(blocked)}. "
                "Reject or reopen them first (an invoiced one must be deleted first).")

    capped = dict(project.closure_capped_exits or {})
    moved: list[dict] = []
    moved_ids: set[int] = set()
    reopened: list[ProjectEmployee] = []
    for pe in pes:
        to = new_exit_date(pe.exit_date, old_end, new_end, capped.get(str(pe.id)))
        if to is None:
            continue
        if new_end < old_end and str(pe.id) not in capped:
            capped[str(pe.id)] = pe.exit_date.isoformat() if pe.exit_date else None
        moved_ids.add(pe.id)
        moved.append({"name": names.get(pe.employee_id), "from": pe.exit_date.isoformat() if pe.exit_date else None,
                      "to": to.isoformat()})
        prev_exit = pe.exit_date
        pe.exit_date = to
        if pe.is_exit:
            hist = db.execute(sa.select(EmployeeProjectHistory).where(
                EmployeeProjectHistory.project_id == project.id,
                EmployeeProjectHistory.employee_id == pe.employee_id,
                EmployeeProjectHistory.end_date == (prev_exit or old_end),
            ).order_by(EmployeeProjectHistory.start_date.desc())).scalars().first()
            if to >= today:
                # Back on the project until the new day: the close will exit them again.
                pe.is_exit = False
                pe.is_active = True
                pe.settlement_pending = False
                if hist is not None:
                    hist.end_date = None
                reopened.append(pe)
            elif hist is not None:
                hist.end_date = to
        elif not pe.is_active and to >= today:
            pe.is_active = True

    project.end_date = new_end
    project.closure_capped_exits = capped
    project.closed_reason = reason
    project.closed_by = getattr(user, "id", None)
    status_before = getattr(project.status, "value", project.status)
    if new_end >= today:
        # Scheduled again — the daily job closes it after the new day.
        if status_before == ProjectStatus.COMPLETED.value:
            project.status = ProjectStatus.ACTIVE
        project.closed_at = None
    db.flush()

    created: list[str] = []
    filled: list[str] = []
    removed = 0
    if new_end > old_end:
        from routers.crm.timesheets import add_missing_days, new_draft_sheet

        last = min(new_end, today)
        for pe in pes:
            if pe.id not in moved_ids:
                continue
            person_last = min(last, pe.exit_date or last)
            if person_last < old_end:
                continue
            for (y, m) in months_between(old_end, person_last):
                if not month_in_window(y, m):
                    continue
                ts = db.execute(sa.select(Timesheet).where(
                    Timesheet.project_id == project.id, Timesheet.employee_id == pe.employee_id,
                    Timesheet.year == y, Timesheet.month == m)).scalars().first()
                label = f"{names.get(pe.employee_id)} · {date(y, m, 1):%b %Y}"
                try:
                    with db.begin_nested():
                        if ts is None:
                            new_draft_sheet(db, project, pe, y, m, getattr(user, "id", None),
                                            note=f"last working day moved to {new_end:%d %b %Y}")
                            created.append(label)
                        elif ts.status in EDITABLE:
                            if ts.period_end_date and ts.period_end_date == old_end:
                                ts.period_end_date = min(new_end, date(y, m, monthrange(y, m)[1]))
                                db.flush()
                            if add_missing_days(db, ts, project, pe):
                                filled.append(label)
                        db.flush()
                except Exception:  # noqa: BLE001 — one month must not stop the rest
                    log.exception("project.end_date sheet failed project=%s pe=%s %s-%s",
                                  project.id, pe.id, y, m)
    else:
        removed = drop_sheets_after_end(db, project)
        # Days after the new end leave the Draft sheet of the new last month.
        drafts = db.execute(sa.select(Timesheet).where(
            Timesheet.project_id == project.id, Timesheet.status.in_(EDITABLE),
            Timesheet.year == new_end.year, Timesheet.month == new_end.month)).scalars().all()
        for ts in drafts:
            db.execute(sa.delete(TimesheetEntry).where(TimesheetEntry.timesheet_id == ts.id,
                                                       TimesheetEntry.entry_date > new_end))
            if ts.period_end_date and ts.period_end_date > new_end:
                ts.period_end_date = new_end
        if new_end < today and closure_state(project) != STATE_CLOSED:
            apply_project_close(db, project, today=today)

    if new_end < today and closure_state(project) != STATE_CLOSED and new_end > old_end:
        # Extended, but still in the past and somebody was not exited: close properly.
        apply_project_close(db, project, today=today)

    try:
        from services.customer_activity import record
        record(db, project.customer_id, "PROJECT_END_DATE_CHANGED",
               f"{project.name}: last working day moved from {old_end:%d %b %Y} to {new_end:%d %b %Y}. "
               f"Reason: {reason}", entity="project", entity_id=project.id, subject=project.name,
               changes={"end_date": {"old": old_end.isoformat(), "new": new_end.isoformat()}}, user=user)
    except Exception:  # noqa: BLE001
        log.warning("project end-date activity not written", exc_info=True)

    return {
        "old_end": old_end.isoformat(),
        "new_end": new_end.isoformat(),
        "state": closure_state(project),
        "moved": moved,
        "back_on_project": [names.get(pe.employee_id) for pe in reopened],
        "draft_created": created,
        "draft_filled": filled,
        "sheets_removed": removed,
    }
