"""Leave history — every leave request of one year, month by month (30 Dec 2026).

User ask: HR and the reporting manager track who took how much leave. One reader for
both: HR gets everyone (people who have left included), a reporting manager the people
under them (`employee_team.team_ids`) plus the requests that were addressed to them.

Each row is the same request row the other leave pages print (`company_leave.app_rows`)
with
* `by_month` — the request's days split over the months of the chosen year
  ({"2026-12": 1.5}), so a leave from 30 Dec to 2 Jan counts in both years rightly;
* `days_in_year` — their sum;
* `manager` — who the person reports to TODAY (`rm` is the manager it was sent to).
The page adds up the totals from `by_month`, so its filters and its figures agree.

Read-only. Leave typed straight onto a customer timesheet has no request and is not here.
"""
from __future__ import annotations

from datetime import date

from sqlalchemy import extract, func, or_, select
from sqlalchemy.orm import Session

from models import CompanyLeavePolicy, Employee, LeaveApplication
from services import company_leave as svc

MAX_ROWS = 5000


def clean_year(year: int | None, today: date) -> int:
    """This year when nothing usable is asked for."""
    return year if year and 2000 <= year <= today.year + 1 else today.year


def split_year(parts: dict[str, float], year: int) -> dict[str, float]:
    """PURE: only the months of `year`, rounded so 0.1 + 0.2 never prints as 0.30000000000000004."""
    return {k: round(v, 2) for k, v in sorted(parts.items()) if k.startswith(f"{year:04d}-") and v}


def _scope(employee_ids, rm_ids):
    """None = everyone; else the team's people or the requests addressed to the manager."""
    if employee_ids is None:
        return None
    return or_(LeaveApplication.employee_id.in_(list(employee_ids) or [-1]),
               LeaveApplication.rm_employee_id.in_(list(rm_ids or ()) or [-1]))


def years(db: Session, today: date, scope=None) -> list[int]:
    q = select(func.min(extract("year", LeaveApplication.from_date)),
               func.max(extract("year", LeaveApplication.to_date)))
    if scope is not None:
        q = q.where(scope)
    lo, hi = db.execute(q).one()
    lo, hi = int(lo or today.year), int(hi or today.year)
    return list(range(max(hi, today.year), min(lo, today.year) - 1, -1))


def history(db: Session, year: int | None = None, *, employee_ids=None, rm_ids=None,
            today: date | None = None) -> tuple[list[dict], dict]:
    today = today or svc._today()
    year = clean_year(year, today)
    first, last = date(year, 1, 1), date(year, 12, 31)
    scope = _scope(employee_ids, rm_ids)
    q = select(LeaveApplication).where(LeaveApplication.from_date <= last, LeaveApplication.to_date >= first)
    if scope is not None:
        q = q.where(scope)
    apps = list(db.execute(q.order_by(LeaveApplication.from_date.desc(), LeaveApplication.id.desc())
                           .limit(MAX_ROWS + 1)).scalars())
    truncated = len(apps) > MAX_ROWS
    apps = apps[:MAX_ROWS]

    team = set(employee_ids or ())
    ids = {a.employee_id for a in apps} | team
    emps = {e.id: e for e in db.execute(select(Employee).where(Employee.id.in_(ids))).scalars()} if ids else {}
    mgr_ids = {e.reporting_manager_id for e in emps.values() if e.reporting_manager_id}
    mgrs = {e.id: svc.name_of(e) for e in db.execute(
        select(Employee).where(Employee.id.in_(mgr_ids))).scalars()} if mgr_ids else {}
    weekends = {p.id: bool(p.count_weekends) for p in db.execute(select(CompanyLeavePolicy)).scalars()}

    def manager(e: Employee | None):
        mid = getattr(e, "reporting_manager_id", None)
        return {"id": mid, "name": mgrs[mid]} if mid in mgrs else None

    off_days: dict[str, set] = {}      # one holiday read per office, wide enough for a leave that crosses a year end

    def holidays(e: Employee | None) -> set:
        office = svc.office_of(e) or ""
        if office not in off_days:
            off_days[office] = svc.company_holidays(db, date(year - 1, 1, 1), date(year + 1, 12, 31), office)
        return off_days[office]

    rows = svc.app_rows(db, apps)
    for row, a in zip(rows, apps):
        e = emps.get(a.employee_id)
        company = a.company_policy_id is not None
        parts = split_year(svc._app_days_by_month(
            a, weekends.get(a.company_policy_id, False) if company else True,
            holidays(e) if company else set()), year)
        row["by_month"] = parts
        row["days_in_year"] = round(sum(parts.values()), 2)
        row["manager"] = manager(e)
        row["employee_active"] = bool(e is not None and e.is_active)

    people = [{"id": e.id, "name": svc.name_of(e), "code": e.employee_code, "manager": manager(e)}
              for e in sorted((emps[i] for i in team if i in emps), key=lambda x: svc.name_of(x).lower())]
    return rows, {"year": year, "years": years(db, today, scope), "today": today.isoformat(),
                  "people": people, "truncated": truncated}
