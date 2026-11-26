"""Change a project's START date from Edit project (24 Nov 2026).

Asked with a screenshot: "in our tool we need to update some project dates
because we need some old timesheets — when I click Edit Project show the
current date, let us update it, and from the updated month the timesheets are
added (Draft) in the Timesheet tab for the employee."

A project has no start column: its start is the day its team started — the
earliest ``project_employees.onboarding_date`` (`project_start`). Changing it
moves the onboarding of the people chosen (by default everyone who started on
the old start date, or has no date) and everything that hangs off it:

* the **billing date** when it was blank or the same as the old onboarding
  (a deliberately later first-billable day is kept);
* the **first rate row** when it started after the new day — days before the
  first rate bill at ₹0, so the rate starts with the person;
* the **Project History** row that started on the old day.

**Earlier start.** Every month from the new start through this month (never
past the person's exit / the project's last day, never before Settings ▸
Billing ▸ "Data starts from") that has no timesheet gets a **Draft** sheet
with its days (`new_draft_sheet`); a Draft / Rejected sheet that already
exists gains the days it did not have. A Submitted / Approved sheet is left
as it is.

**Later start.** Untouched Draft / Rejected sheets of months before the new
start go, the new start month's Draft loses the days before it; a Submitted /
Approved / invoiced sheet holding earlier days blocks the change (named).

Logged on the customer's Activity Log. Caller commits.
"""
from __future__ import annotations

import logging
from datetime import date

import sqlalchemy as sa
from sqlalchemy.orm import Session

from models import Employee, Project, ProjectEmployee, Timesheet, TimesheetStatus

log = logging.getLogger("karnex.projects.start_date")

EDITABLE = (TimesheetStatus.DRAFT, TimesheetStatus.REJECTED)


class StartDateError(ValueError):
    """A refusal the user can fix (400)."""


class StartDateConflict(ValueError):
    """Something on record blocks the change (409)."""


def project_start(onboardings) -> date | None:
    """The project's start = the earliest onboarding of its team. PURE."""
    days = [d for d in onboardings if d]
    return min(days) if days else None


def months_between(first: date, last: date) -> list[tuple[int, int]]:
    """(year, month) from first's month through last's month. PURE."""
    out: list[tuple[int, int]] = []
    y, m = first.year, first.month
    while (y, m) <= (last.year, last.month):
        out.append((y, m))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def default_pick(onboarding: date | None, old_start: date | None) -> bool:
    """Who moves with the project's start unless the user says otherwise. PURE."""
    return onboarding is None or old_start is None or onboarding == old_start


def new_billing_date(billing: date | None, old_onboarding: date | None, new_start: date) -> date | None:
    """Where the first billable date goes when the onboarding moves. PURE.

    Blank, or the same day as the old onboarding → the new start. A billing
    date that is earlier than a LATER new start moves with it (it cannot bill
    before the person is on the project). Any other deliberate later date stays.
    """
    if billing is None or billing == old_onboarding:
        return new_start
    if billing < new_start:
        return new_start
    return billing


def _label(y: int, m: int) -> str:
    return f"{date(y, m, 1):%b %Y}"


def _team(db: Session, project: Project) -> list[ProjectEmployee]:
    return list(db.execute(sa.select(ProjectEmployee).where(ProjectEmployee.project_id == project.id)
                           .order_by(ProjectEmployee.id)).scalars().all())


def _names(db: Session, pes) -> dict[int, str]:
    ids = {pe.employee_id for pe in pes}
    if not ids:
        return {}
    rows = db.execute(sa.select(Employee.id, Employee.first_name, Employee.last_name)
                      .where(Employee.id.in_(ids))).all()
    return {r[0]: " ".join(p for p in (r[1], r[2]) if p) or f"Employee #{r[0]}" for r in rows}


def _last_day(project: Project, pe: ProjectEmployee) -> date | None:
    days = [d for d in (pe.exit_date, project.end_date) if d]
    return min(days) if days else None


def _sheets(db: Session, project: Project, pe: ProjectEmployee) -> dict[tuple[int, int], Timesheet]:
    rows = db.execute(sa.select(Timesheet).where(Timesheet.project_id == project.id,
                                                 Timesheet.employee_id == pe.employee_id)).scalars().all()
    return {(t.year, t.month): t for t in rows}


def _invoiced(db: Session, ts: Timesheet) -> bool:
    from models.finance import Invoice
    return bool(db.execute(sa.select(sa.func.count(Invoice.id)).where(Invoice.timesheet_id == ts.id)).scalar())


def _plan_person(db: Session, project: Project, pe: ProjectEmployee, new_start: date, today: date,
                 name: str) -> dict:
    """What moving this one person to `new_start` would do."""
    from services.billing_rules import data_start_label, month_in_window
    from services.timesheets import sheet_period_bounds

    old = pe.onboarding_date
    last = _last_day(project, pe)
    out = {"project_employee_id": pe.id, "employee_id": pe.employee_id, "name": name,
           "from": old.isoformat() if old else None, "to": new_start.isoformat(),
           "create": [], "fill": [], "remove": [], "trim": [], "blocked": [], "before_window": [],
           "refusal": None}
    if last and new_start > last:
        out["refusal"] = f"{name} left on {last:%d %b %Y} — the start cannot be after that."
        return out
    sheets = _sheets(db, project, pe)
    earlier = old is None or new_start < old
    if earlier:
        end = min(today, last) if last else today
        if new_start <= end:
            for (y, m) in months_between(new_start, end):
                if not month_in_window(y, m):
                    out["before_window"].append(_label(y, m))
                    continue
                ts = sheets.get((y, m))
                if ts is None:
                    out["create"].append(_label(y, m))
                elif ts.status in EDITABLE and not _invoiced(db, ts):
                    if old is None or (y, m) <= (old.year, old.month):
                        out["fill"].append(_label(y, m))
        if out["before_window"]:
            out["window_note"] = (f"Timesheets start from {data_start_label()} (Settings ▸ Organisation ▸ "
                                  f"Billing ▸ Data starts from) — {', '.join(out['before_window'])} "
                                  "will not get a timesheet.")
    elif new_start > old:
        for (y, m), ts in sorted(sheets.items()):
            start, _ = sheet_period_bounds(ts, pe)
            if start >= new_start:
                continue
            locked = ts.status not in EDITABLE or _invoiced(db, ts)
            if locked:
                status = getattr(ts.status, "value", ts.status)
                out["blocked"].append(f"{_label(y, m)} ({'invoiced' if _invoiced(db, ts) else status})")
            elif (y, m) < (new_start.year, new_start.month):
                out["remove"].append(_label(y, m))
            else:
                out["trim"].append(_label(y, m))
    return out


def preview(db: Session, project: Project, new_start: date | None = None, pe_ids: list[int] | None = None,
            today: date | None = None) -> dict:
    """The current start + the team, and — with `new_start` — what saving would do."""
    from services.billing_rules import data_start_meta

    today = today or date.today()
    pes = _team(db, project)
    names = _names(db, pes)
    old_start = project_start(pe.onboarding_date for pe in pes)
    picked = set(pe_ids) if pe_ids is not None else {pe.id for pe in pes if default_pick(pe.onboarding_date, old_start)}
    team = [{
        "project_employee_id": pe.id, "employee_id": pe.employee_id, "name": names.get(pe.employee_id),
        "onboarding_date": pe.onboarding_date.isoformat() if pe.onboarding_date else None,
        "billing_date": pe.billing_date.isoformat() if pe.billing_date else None,
        "exit_date": pe.exit_date.isoformat() if pe.exit_date else None,
        "is_exit": bool(pe.is_exit),
        "started_with_project": default_pick(pe.onboarding_date, old_start),
        "picked": pe.id in picked,
    } for pe in pes]
    out = {"start_date": old_start.isoformat() if old_start else None, "team": team,
           "data_start": data_start_meta(), "end_date": project.end_date.isoformat() if project.end_date else None}
    if new_start is None:
        return out
    plans = [_plan_person(db, project, pe, new_start, today, names.get(pe.employee_id) or f"#{pe.employee_id}")
             for pe in pes if pe.id in picked and pe.onboarding_date != new_start]
    blocked = [f"{p['name']}: {b}" for p in plans for b in p["blocked"]]
    refusals = [p["refusal"] for p in plans if p["refusal"]]
    out.update({
        "new_start": new_start.isoformat(),
        "direction": ("earlier" if old_start and new_start < old_start else
                      "later" if old_start and new_start > old_start else "same" if old_start else "set"),
        "people": plans,
        "draft_months": sum(len(p["create"]) for p in plans),
        "blocked": blocked,
        "refusals": refusals,
        "ok": bool(plans) and not blocked and not refusals,
    })
    return out


def _move_rates(db: Session, pe: ProjectEmployee, old: date | None, new_start: date) -> None:
    from models import ProjectEmployeeRate

    first = db.execute(sa.select(ProjectEmployeeRate).where(ProjectEmployeeRate.project_employee_id == pe.id)
                       .order_by(ProjectEmployeeRate.effective_from)).scalars().first()
    if first is None:
        return
    if first.effective_from > new_start:
        # Days before the first rate bill at ₹0 — the rate starts with the person.
        first.effective_from = new_start
    elif old and first.effective_from == old and new_start > old:
        nxt = db.execute(sa.select(ProjectEmployeeRate).where(
            ProjectEmployeeRate.project_employee_id == pe.id, ProjectEmployeeRate.id != first.id,
            ProjectEmployeeRate.effective_from <= new_start)).scalars().first()
        if nxt is None:
            first.effective_from = new_start


def _drop_sheet(db: Session, ts: Timesheet) -> None:
    from models.timesheets import TimesheetActivityLog, TimesheetAttachment, TimesheetEntry

    for model in (TimesheetEntry, TimesheetActivityLog, TimesheetAttachment):
        db.execute(sa.delete(model).where(model.timesheet_id == ts.id))
    db.delete(ts)


def change_start_date(db: Session, project: Project, *, new_start: date, pe_ids: list[int] | None,
                      reason: str | None, user, today: date | None = None) -> dict:
    """Move the start for the chosen people. Raises StartDateError / StartDateConflict. Caller commits."""
    from models import EmployeeProjectHistory, TimesheetEntry
    from routers.crm.timesheets import add_missing_days, new_draft_sheet

    today = today or date.today()
    p = preview(db, project, new_start, pe_ids, today=today)
    if not p["team"]:
        raise StartDateError("This project has no team yet — map an employee first; the start is "
                             "their onboarding date.")
    if not p["people"]:
        raise StartDateError(f"Nobody's start changes — pick who starts on {new_start:%d %b %Y}.")
    if p["refusals"]:
        raise StartDateError(" ".join(p["refusals"]))
    if p["blocked"]:
        raise StartDateConflict(
            f"These timesheets already hold days before {new_start:%d %b %Y}: {'; '.join(p['blocked'])}. "
            "Reject or reopen them first (an invoiced one must be deleted first).")
    if project.end_date and new_start > project.end_date:
        raise StartDateError(f"The project's last working day is {project.end_date:%d %b %Y} — the start "
                             "cannot be after it.")

    pes = {pe.id: pe for pe in _team(db, project)}
    uid = getattr(user, "id", None)
    created: list[str] = []
    filled: list[str] = []
    removed: list[str] = []
    moved: list[dict] = []
    for plan in p["people"]:
        pe = pes[plan["project_employee_id"]]
        name = plan["name"]
        old = pe.onboarding_date
        pe.onboarding_date = new_start
        pe.billing_date = new_billing_date(pe.billing_date, old, new_start)
        _move_rates(db, pe, old, new_start)
        hist = db.execute(sa.select(EmployeeProjectHistory).where(
            EmployeeProjectHistory.project_id == project.id,
            EmployeeProjectHistory.employee_id == pe.employee_id,
        ).order_by(EmployeeProjectHistory.start_date)).scalars().first()
        if hist is not None and (old is None or hist.start_date == old or hist.start_date > new_start):
            hist.start_date = new_start
        db.flush()
        moved.append({"name": name, "from": plan["from"], "to": plan["to"]})

        sheets = _sheets(db, project, pe)
        if old is None or new_start < old:
            for (y, m) in months_between(new_start, min(today, _last_day(project, pe) or today)):
                label = _label(y, m)
                if label not in plan["create"] and label not in plan["fill"]:
                    continue
                ts = sheets.get((y, m))
                try:
                    with db.begin_nested():
                        if ts is None:
                            ts = new_draft_sheet(db, project, pe, y, m, uid,
                                                 note=f"project start moved to {new_start:%d %b %Y}")
                            sheets[(y, m)] = ts
                            created.append(f"{name} · {label}")
                        else:
                            if ts.period_start_date and old and ts.period_start_date == old:
                                ts.period_start_date = None
                                db.flush()
                            if add_missing_days(db, ts, project, pe):
                                filled.append(f"{name} · {label}")
                        db.flush()
                except Exception:  # noqa: BLE001 — one month must not stop the rest
                    log.exception("project.start_date sheet failed project=%s pe=%s %s-%s",
                                  project.id, pe.id, y, m)
        else:
            for (y, m), ts in sorted(sheets.items()):
                label = _label(y, m)
                if label in plan["remove"]:
                    _drop_sheet(db, ts)
                    removed.append(f"{name} · {label}")
                elif label in plan["trim"]:
                    db.execute(sa.delete(TimesheetEntry).where(TimesheetEntry.timesheet_id == ts.id,
                                                               TimesheetEntry.entry_date < new_start))
                    if ts.period_start_date and ts.period_start_date < new_start:
                        ts.period_start_date = new_start
            db.flush()

    try:
        from services.customer_activity import record
        who = ", ".join(f"{m['name']} ({m['from'] or 'no date'} → {m['to']})" for m in moved)
        record(db, project.customer_id, "PROJECT_START_DATE_CHANGED",
               f"{project.name}: start date moved to {new_start:%d %b %Y} — {who}."
               + (f" Reason: {reason.strip()}" if reason and reason.strip() else ""),
               entity="project", entity_id=project.id, subject=project.name,
               changes={"start_date": {"old": p["start_date"], "new": new_start.isoformat()}}, user=user)
    except Exception:  # noqa: BLE001
        log.warning("project start-date activity not written", exc_info=True)

    return {
        "old_start": p["start_date"],
        "new_start": new_start.isoformat(),
        "moved": moved,
        "draft_created": created,
        "draft_filled": filled,
        "sheets_removed": removed,
        "before_window": sorted({m for pl in p["people"] for m in pl["before_window"]}),
    }
