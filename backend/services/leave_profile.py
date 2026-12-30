"""One person's leave, and everyone's balances — the "like Keka" view (30 Dec 2026).

User ask: the Leave Desk ▸ Balances tab as good as Keka's, and the same view when HR
opens an intern in Employees: proper balances with the leave history.

`person(db, emp, year)` — what one year looked like for one person:
* a balance card per leave type of their policy: credited · carried in · changed by HR ·
  taken · waiting · available, the next credit, and what lapses on 31 December. A year
  that is over says what was left, what lapsed and what moved on;
* a leave type they no longer have (a trainee who went full-time) stays as an `old` card,
  so nothing HR needs later disappears;
* `history` — every request of the year (`leave_history`), days split by month;
* `stats` — days taken by month, by weekday and by leave type;
* `ledger` — every credit and debit of the year (the passbook), project leave left out.

`balances(db, year)` — one row a person for the Balances tab: this year everyone a policy
covers (plus how many active people have no policy); an earlier year everyone who was
credited or took company leave in it, people who left included.

A leave belongs to the balance of the year its FIRST day is in (as approval books it);
the month and weekday figures count each day where it falls.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from models import (
    Department, Designation, Employee, EmployeeLeaveBalance, LeaveAccrualEvent, LeaveApplication, LeavePolicyType,
)
from services import company_leave as svc
from services import leave_history as lh
from services import leave_rules as rules
from services.bench_desk import karnex_start
from services.ist import to_ist


# ------------------------------------------------------------------ PURE

def event_year(source: str | None, created_year: int, app_years: dict[int, int]) -> int:
    """The balance year a ledger entry belongs to: a credit's own month, the year a carry
    went into, the year that lapsed, the year of the leave — else the day it was written."""
    parts = (source or "").split(":")
    try:
        if parts[0] == "co" and len(parts) == 4:
            return int(parts[3][:4])
        if parts[0] in ("co_carry", "co_lapse"):
            return int(parts[-1])
        if parts[0] in ("leave_application", "leave_cancel"):
            return app_years.get(int(parts[1]), created_year)
    except (ValueError, IndexError):
        pass
    return created_year


def next_credit_day(frequency: str, today: date) -> date | None:
    """The next 1st a credit lands on (None for a type HR gives by hand)."""
    if frequency == "yearly":
        return date(today.year + 1, 1, 1)
    if frequency not in ("monthly", "quarterly"):
        return None
    y, m = today.year, today.month
    while True:
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        if frequency == "monthly" or m in (1, 4, 7, 10):
            return date(y, m, 1)


def leave_dates(from_date: date, to_date: date, days: float, *, half: bool, count_weekends: bool, holidays) -> dict:
    """{date: part of a day} — the counted days of one request, adding up to its stored days."""
    if half:
        return {from_date: days} if days else {}
    span = [from_date + timedelta(days=i) for i in range((to_date - from_date).days + 1)]
    kept = [d for d in span if rules.counted(d, count_weekends, holidays)] or span
    return {d: days / len(kept) for d in kept} if days else {}


def _r(v: float) -> float:
    return round(float(v or 0), 2)


# ------------------------------------------------------------------ the cards

def _own_apps(db: Session, employee_ids, year: int) -> dict[int, list[LeaveApplication]]:
    """Pending / Approved company leave touching the year (project leave has its own balance)."""
    out: dict[int, list] = defaultdict(list)
    for a in db.execute(select(LeaveApplication).where(
            LeaveApplication.employee_id.in_(list(employee_ids) or [-1]), LeaveApplication.project_employee_id.is_(None),
            LeaveApplication.status.in_(svc.LIVE),
            LeaveApplication.from_date <= date(year, 12, 31), LeaveApplication.to_date >= date(year, 1, 1),
    ).order_by(LeaveApplication.from_date, LeaveApplication.id)).scalars():
        out[a.employee_id].append(a)
    return out


def _balance_rows(db: Session, employee_ids, year: int) -> dict[int, dict[int, EmployeeLeaveBalance]]:
    out: dict[int, dict] = defaultdict(dict)
    for r in db.execute(select(EmployeeLeaveBalance).where(
            EmployeeLeaveBalance.employee_id.in_(list(employee_ids) or [-1]), EmployeeLeaveBalance.year == year)).scalars():
        out[r.employee_id][r.leave_type_id] = r
    return out


def _events(db: Session, employee_id: int, year: int) -> list[LeaveAccrualEvent]:
    """The year's ledger, newest first, without the entries of a customer project's leave."""
    evs = [e for e in db.execute(select(LeaveAccrualEvent).where(LeaveAccrualEvent.employee_id == employee_id)
                                 .order_by(LeaveAccrualEvent.id.desc()).limit(2000)).scalars()
           if not (e.source or "").startswith("pe_") and "PE#" not in (e.note or "")]
    ids = {int(e.source.split(":")[1]) for e in evs
           if (e.source or "").startswith(("leave_application:", "leave_cancel:")) and e.source.split(":")[1].isdigit()}
    app_years = {i: d.year for i, d in db.execute(select(LeaveApplication.id, LeaveApplication.from_date)
                                                  .where(LeaveApplication.id.in_(ids))).all()} if ids else {}
    return [e for e in evs if event_year(e.source, _made(e, year), app_years) == year]


def _made(e, default: int) -> int:
    made = to_ist(e.created_at) if e.created_at else None
    return made.year if made else default


def _credits_due(emp: Employee, policy, today: date, sources: set[str], last_year: dict) -> bool:
    """Is a credit (or this year's carry) still to be written? The daily job keeps this False."""
    joined = karnex_start(emp)
    for rule in policy.rules:
        if rule.unlimited:
            continue
        t = rule.leave_type_id
        if t in last_year and f"co_carry:{emp.id}:{t}:{today.year}" not in sources:
            return True
        if any(f"co:{emp.id}:{t}:{mk}" not in sources for mk in rules.credit_months(
                today.year, today, rule.credit_frequency, joined=joined, effective_from=policy.effective_from)):
            return True
    return False


def _cards(emp: Employee, policy, year: int, today: date, types: dict[int, str], *, rows: dict, apps: list,
           events, holidays) -> list[dict]:
    """Reads nothing: `rows` = {leave type: balance row}, `apps` = `_own_apps`, `events` = ledger
    entries of the year (only hr_adjust / co_lapse are read), `holidays` = the office's days off."""
    by_type: dict[int, list] = defaultdict(list)
    for a in apps:
        by_type[a.leave_type_id].append(a)
    ruled = {r.leave_type_id: r for r in (policy.rules if policy else [])}
    closed, month_key = year < today.year, f"{today:%Y-%m}"

    def used(t: int) -> bool:
        r = rows.get(t)
        return bool(by_type.get(t)) or bool(r and (r.accrued or r.consumed or r.carry_forward))

    def card(t: int, rule) -> dict:
        row, mine = rows.get(t), by_type.get(t, [])
        days = lambda st: _r(sum(float(svc._d(a.days)) for a in mine  # noqa: E731
                                 if a.status == st and a.from_date.year == year))
        balance, taken, pending = _r(svc._f(row.balance)) if row else 0.0, days("Approved"), days("Pending")
        unlimited = bool(rule and rule.unlimited)
        this_month = 0.0 if year != today.year else sum(svc._app_days_by_month(
            a, bool(policy and policy.count_weekends), holidays).get(month_key, 0.0) for a in mine)
        cap = svc._f(rule.max_per_month) if rule else None
        ledger = [e for e in events if e.leave_type_id == t]
        adjusted = _r(sum(float(e.amount or 0) for e in ledger if (e.source or "").startswith("hr_adjust")))
        lapsed = _r(sum(abs(float(e.amount or 0)) for e in ledger if (e.source or "").startswith("co_lapse:")))
        accrued = _r(svc._f(row.accrued)) if row else 0.0
        c = {
            "leave_type_id": t, "name": types.get(t, "Leave"), "unlimited": unlimited, "old": rule is None,
            "is_paid": bool(rule.is_paid) if rule else True, "allow_half_day": bool(rule.allow_half_day) if rule else True,
            "credit_frequency": rule.credit_frequency if rule else "none",
            "credit_amount": svc._f(rule.credit_amount) if rule else None, "max_per_month": cap,
            "year_end": rule.year_end if rule else "lapse", "carry_max": svc._f(rule.carry_max) if rule else None,
            "accrued": accrued, "carried": _r(svc._f(row.carry_forward)) if row else 0.0,
            "taken": taken, "pending": pending, "balance": balance,
            "available": None if unlimited else max(0.0, _r(balance - pending)),
            "this_month": _r(this_month), "month_left": None if cap is None else max(0.0, _r(cap - this_month)),
            "note": rule.note if rule else None,
            # what the balance is made of: credited + carried + adjusted − taken − other_used = balance
            "credited": _r(accrued - adjusted), "adjusted": adjusted,
            "other_used": max(0.0, _r((svc._f(row.consumed) if row else 0.0) - taken)),
            "closed": closed, "lapsed": lapsed,
            "carried_out": _r(max(0.0, balance - lapsed)) if closed and rule and not unlimited else 0.0,
            "will_lapse": 0.0, "next_credit": None,
        }
        if rule is not None and not unlimited and year == today.year and emp.is_active:
            left = max(0.0, balance - pending)
            keeps = rules.carry_amount(left, rule.year_end, c["carry_max"])
            c["will_lapse"] = _r(left - keeps)
            day = next_credit_day(rule.credit_frequency, today)
            if day and not (emp.last_working_day and emp.last_working_day < day):
                c["next_credit"] = {"date": day.isoformat(), "days": _r(rules.cap_credit(
                    svc._f(rule.credit_amount) or 0, keeps if day.year > year else left, svc._f(rule.max_balance)))}
        return c

    out = [card(t, r) for t, r in ruled.items() if year == today.year or used(t)]
    return out + [card(t, None) for t in sorted(set(rows) | set(by_type)) if t not in ruled and used(t)]


# ------------------------------------------------------------------ one person

def _names(db: Session) -> tuple[dict, dict, dict]:
    pick = lambda m: {x.id: x.name for x in db.execute(select(m)).scalars()}  # noqa: E731
    return pick(LeavePolicyType), pick(Designation), pick(Department)


def _employee(emp: Employee, desig: dict, dept: dict) -> dict:
    joined = karnex_start(emp)
    return {"id": emp.id, "name": svc.name_of(emp), "code": emp.employee_code, "is_active": bool(emp.is_active),
            "designation": desig.get(emp.designation_id) or emp.role_title, "department": dept.get(emp.department_id),
            "employment_type": emp.employment_type, "joined": joined.isoformat() if joined else None,
            "last_working_day": emp.last_working_day.isoformat() if emp.last_working_day else None}


def _stats(db: Session, emp: Employee, history: list[dict], year: int) -> dict:
    from models import CompanyLeavePolicy
    approved = [h for h in history if h["status"] == "Approved"]
    months, week, kinds = [0.0] * 12, [0.0] * 7, defaultdict(float)
    for h in approved:
        kinds[h["leave_type_name"]] += h["days_in_year"]
        for k, v in h["by_month"].items():
            months[int(k[5:]) - 1] += v
    ids = [h["id"] for h in approved]
    if ids:
        weekends = {p.id: bool(p.count_weekends) for p in db.execute(select(CompanyLeavePolicy)).scalars()}
        off = svc.company_holidays(db, date(year - 1, 1, 1), date(year + 1, 12, 31), svc.office_of(emp))
        for a in db.execute(select(LeaveApplication).where(LeaveApplication.id.in_(ids))).scalars():
            company = a.company_policy_id is not None
            for d, part in leave_dates(a.from_date, a.to_date, float(svc._d(a.days)),
                                       half=a.leave_period_type == "Half_Day",
                                       count_weekends=weekends.get(a.company_policy_id, False) if company else True,
                                       holidays=off if company else set()).items():
                if d.year == year:
                    week[d.weekday()] += part
    return {
        "taken": _r(sum(months)), "waiting": _r(sum(h["days_in_year"] for h in history if h["status"] == "Pending")),
        "unpaid": _r(sum(h["days_in_year"] for h in approved if h["is_paid"] is False)),
        "by_month": [_r(v) for v in months], "by_weekday": [_r(v) for v in week],
        "by_type": [{"name": n, "days": _r(v)} for n, v in sorted(kinds.items(), key=lambda x: -x[1])],
    }


def person(db: Session, emp: Employee, year: int | None = None, today: date | None = None) -> dict:
    """Never commits (the caller does — this year's credits are brought up to date)."""
    today = today or svc._today()
    year = lh.clean_year(year, today)
    types, desig, dept = _names(db)
    policy = svc.policy_for(db, emp, today)
    if policy is not None:
        svc.ensure_credits(db, emp, today, policy)
    rm = svc.reporting_manager(db, emp)
    history, meta = lh.history(db, year, employee_ids={emp.id}, rm_ids=(), today=today)
    events = _events(db, emp.id, year)
    own_years = {y for (y,) in db.execute(select(EmployeeLeaveBalance.year).where(
        EmployeeLeaveBalance.employee_id == emp.id,
        or_(EmployeeLeaveBalance.accrued != 0, EmployeeLeaveBalance.consumed != 0,
            EmployeeLeaveBalance.carry_forward != 0))).all()}
    return {
        "employee": _employee(emp, desig, dept), "policy": svc.policy_brief(policy),
        "reporting_manager": {"id": rm.id, "name": svc.name_of(rm)} if rm else None,
        "year": year, "years": sorted(own_years | set(meta["years"]) | {today.year, year}, reverse=True),
        "today": today.isoformat(),
        "cards": _cards(emp, policy, year, today, types, rows=_balance_rows(db, [emp.id], year)[emp.id],
                        apps=_own_apps(db, [emp.id], year)[emp.id], events=events,
                        holidays=svc.company_holidays(db, date(year, 1, 1), date(year, 12, 31), svc.office_of(emp))),
        "applications": history, "stats": _stats(db, emp, history, year),
        "ledger": [{"id": e.id, "leave_type_id": e.leave_type_id, "leave_type_name": types.get(e.leave_type_id, ""),
                    "kind": e.event_type, "amount": svc._f(e.amount), "balance_after": svc._f(e.balance_after),
                    "note": e.note, "at": e.created_at.isoformat() if e.created_at else None} for e in events],
    }


# ------------------------------------------------------------------ everyone

def balances(db: Session, year: int | None = None, today: date | None = None) -> tuple[list[dict], dict]:
    """(rows, meta). Never commits."""
    today = today or svc._today()
    year = min(lh.clean_year(year, today), today.year)
    types, desig, dept = _names(db)
    pols = svc.all_policies(db, active_only=True)
    active = list(db.execute(select(Employee).where(Employee.is_active.is_(True))
                             .order_by(Employee.first_name, Employee.id)).scalars())
    policy_of = {e.id: svc.policy_for(db, e, today, pols) for e in active}
    uncovered = sum(1 for e in active if policy_of[e.id] is None)
    if year == today.year:
        people = [e for e in active if policy_of[e.id] is not None]
    else:
        ids = {i for (i,) in db.execute(select(LeaveAccrualEvent.employee_id).where(
            LeaveAccrualEvent.source.like(f"co:%:{year}-%")).distinct()).all()}
        ids |= {i for (i,) in db.execute(select(LeaveApplication.employee_id).where(
            LeaveApplication.company_policy_id.is_not(None),
            LeaveApplication.from_date >= date(year, 1, 1), LeaveApplication.from_date <= date(year, 12, 31),
        ).distinct()).all()}
        people = list(db.execute(select(Employee).where(Employee.id.in_(ids or {-1}))
                                 .order_by(Employee.first_name, Employee.id)).scalars())

    ids = [e.id for e in people]
    ledger: dict[int, list] = defaultdict(list)
    for ev in db.execute(select(LeaveAccrualEvent.employee_id, LeaveAccrualEvent.leave_type_id, LeaveAccrualEvent.amount,
                                LeaveAccrualEvent.source, LeaveAccrualEvent.created_at).where(
            LeaveAccrualEvent.employee_id.in_(ids or [-1]),
            or_(LeaveAccrualEvent.source.like("co%"), LeaveAccrualEvent.source.like("hr_adjust%")))).all():
        ledger[ev.employee_id].append(ev)
    if year == today.year:
        before = _balance_rows(db, ids, year - 1)
        for e in people:
            if _credits_due(e, policy_of[e.id], today, {ev.source for ev in ledger[e.id]}, before[e.id]):
                svc.ensure_credits(db, e, today, policy_of[e.id])
    rows, own = _balance_rows(db, ids, year), _own_apps(db, ids, year)
    mgr = {m.id: svc.name_of(m) for m in db.execute(select(Employee).where(Employee.id.in_(
        {e.reporting_manager_id for e in people if e.reporting_manager_id != e.id} - {None} or {-1}),
        Employee.is_active.is_(True))).scalars()}
    off: dict = {}

    def holidays(e: Employee):
        office = svc.office_of(e) or ""
        if office not in off:
            off[office] = svc.company_holidays(db, date(year, 1, 1), date(year, 12, 31), office)
        return off[office]

    leaves: dict[int, list[LeaveApplication]] = defaultdict(list)
    for a in db.execute(select(LeaveApplication).where(
            LeaveApplication.employee_id.in_(ids or [-1]), LeaveApplication.status == "Approved",
            LeaveApplication.from_date <= date(year, 12, 31), LeaveApplication.to_date >= date(year, 1, 1),
    ).order_by(LeaveApplication.from_date)).scalars():
        leaves[a.employee_id].append(a)

    def brief(a: LeaveApplication | None) -> dict | None:
        return a and {"from_date": a.from_date.isoformat(), "to_date": a.to_date.isoformat(),
                      "days": svc._f(a.days), "leave_type_name": types.get(a.leave_type_id, "Leave"),
                      "leave_period_type": a.leave_period_type, "half_day_part": a.half_day_part}

    out = []
    for e in people:
        policy, mine = policy_of.get(e.id) or svc.policy_for(db, e, today, pols), leaves[e.id]
        events = [ev for ev in ledger[e.id] if event_year(ev.source, _made(ev, year), {}) == year]
        out.append({
            **_employee(e, desig, dept), "policy": svc.policy_brief(policy),
            "reporting_manager": ({"id": e.reporting_manager_id, "name": mgr[e.reporting_manager_id]}
                                  if e.reporting_manager_id in mgr else None),
            "cards": _cards(e, policy, year, today, types, rows=rows[e.id], apps=own[e.id], events=events, holidays=holidays(e)),
            "last_leave": brief(next((a for a in reversed(mine) if a.from_date <= today), None)),
            "next_leave": brief(next((a for a in mine if a.from_date > today), None)),
            "away_today": any(a.from_date <= today <= a.to_date for a in mine),
        })
    first = db.execute(select(EmployeeLeaveBalance.year).join(
        LeaveAccrualEvent, LeaveAccrualEvent.employee_id == EmployeeLeaveBalance.employee_id).where(
        LeaveAccrualEvent.source.like("co:%")).order_by(EmployeeLeaveBalance.year).limit(1)).scalar()
    return out, {"year": year, "years": list(range(today.year, min(first or today.year, today.year) - 1, -1)),
                 "today": today.isoformat(), "uncovered": uncovered}
