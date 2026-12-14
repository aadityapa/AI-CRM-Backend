"""Company leave — policies, credits, applying and the RM → HR approval (11 Dec 2026).

User ask (Keka-style):
* HR writes leave policies and applies them to a role — every trainee, interns,
  engineers… (`leave_rules.match_policy`). Trainees get "Leave" (1 paid day a month,
  at most 1 a month, lapses at the end of December) and "Unapproved Absence" (no limit).
* The employee sees their balance and applies from their own login.
* The reporting manager (RM) and HR are told at once. Either of them approving
  approves the leave (policy approval_mode "any"); a policy may instead ask for the
  RM first and then HR ("both"). A rejection by either ends it.

Balances live in `employee_leave_balances` (per employee · leave type · year) with the
`leave_accrual_events` ledger. A credit's ledger source is `co:<emp>:<type>:<YYYY-MM>`,
so `ensure_credits` can run any number of times (the person's own page and the daily
job `company_leave_credit` both call it) and never credits a month twice. The year end
writes `co_carry:<emp>:<type>:<year>` (and `co_lapse:` for what did not carry).

Project leave (a deployed employee's customer policy) keeps its own balances
(`project_employee_leave_details`); only the approval flow is shared.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from models import (
    CompanyLeavePolicy, CompanyLeaveRule, Designation, Employee, EmployeeLeaveBalance, LeaveAccrualEvent,
    LeaveApplication, LeavePolicyType,
)
from services import leave_rules as rules

log = logging.getLogger("karnex.leave")

ZERO = Decimal("0")
LIVE = ("Pending", "Approved")


def _d(v) -> Decimal:
    return Decimal(str(v)) if v is not None else ZERO


def _f(v):
    return float(v) if v is not None else None


def _today() -> date:
    from services.bench_desk import today_ist
    return today_ist()


def name_of(emp: Employee | None) -> str:
    if emp is None:
        return ""
    return " ".join(p for p in (emp.first_name, emp.last_name) if p) or (emp.email or "")


def user_name(user) -> str:
    return (getattr(user, "full_name", "") or getattr(user, "username", "") or "").strip()


# ------------------------------------------------------------------ who is covered by which policy

def employee_facts(db: Session, emp: Employee) -> dict:
    dname = None
    if emp.designation_id:
        d = db.get(Designation, emp.designation_id)
        dname = d.name if d else None
    return {"employee_id": emp.id, "designation_id": emp.designation_id, "department_id": emp.department_id,
            "employment_type": emp.employment_type, "trainee": rules.is_trainee(dname, emp.role_title),
            "designation": dname}


def _policy_dict(p: CompanyLeavePolicy) -> dict:
    return {"id": p.id, "targets": rules.clean_targets(p.targets), "is_default": bool(p.is_default),
            "is_active": bool(p.is_active), "effective_from": p.effective_from}


def all_policies(db: Session, *, active_only: bool = False) -> list[CompanyLeavePolicy]:
    q = select(CompanyLeavePolicy).order_by(CompanyLeavePolicy.id)
    if active_only:
        q = q.where(CompanyLeavePolicy.is_active.is_(True))
    return list(db.execute(q).scalars())


def policy_for(db: Session, emp: Employee, today: date | None = None,
               policies: list[CompanyLeavePolicy] | None = None) -> CompanyLeavePolicy | None:
    try:
        pols = policies if policies is not None else all_policies(db, active_only=True)
    except Exception:  # noqa: BLE001 - a database before 0176
        return None
    pid = rules.match_policy([_policy_dict(p) for p in pols], employee_facts(db, emp), today or _today())
    return next((p for p in pols if p.id == pid), None)


def rule_for(policy: CompanyLeavePolicy | None, leave_type_id: int) -> CompanyLeaveRule | None:
    if policy is None:
        return None
    return next((r for r in policy.rules if r.leave_type_id == leave_type_id), None)


def company_holidays(db: Session, start: date, end: date, office: str | None = None) -> set[date]:
    """Karnex's mandatory holidays (Leave Desk ▸ Holiday calendar) for the person's office
    — not counted as leave days. `office` None = every office's holidays."""
    from services.company_holidays import holidays_for
    return {h.holiday_date for h in holidays_for(db, start, end, office, mandatory_only=True)}


def holidays_list(db: Session, year: int, office: str | None = None) -> list[dict]:
    """The year's holidays that apply to the person's office (optional ones included)."""
    from services.company_holidays import holidays_for
    return [{"date": h.holiday_date.isoformat(), "name": h.name, "optional": bool(h.optional),
             "kind": h.kind or "National"}
            for h in holidays_for(db, date(year, 1, 1), date(year, 12, 31), office)]


def office_of(emp: Employee | None) -> str | None:
    """The person's office city for the holiday calendar ("" = not on record)."""
    return (getattr(emp, "based_location", None) or getattr(emp, "work_location", None) or "") if emp else None


# ------------------------------------------------------------------ the reporting manager

def reporting_manager(db: Session, emp: Employee) -> Employee | None:
    if not emp.reporting_manager_id or emp.reporting_manager_id == emp.id:
        return None
    rm = db.get(Employee, emp.reporting_manager_id)
    return rm if rm is not None and rm.is_active else None


def rm_login_ids(db: Session, rm_employee_id: int | None) -> list[int]:
    from services.panel_interviews import panel_user_ids
    return panel_user_ids(db, rm_employee_id) if rm_employee_id else []


# ------------------------------------------------------------------ balances + credits

def balance_row(db: Session, employee_id: int, leave_type_id: int, year: int, *,
                create: bool = True) -> EmployeeLeaveBalance | None:
    row = db.execute(select(EmployeeLeaveBalance).where(
        EmployeeLeaveBalance.employee_id == employee_id, EmployeeLeaveBalance.leave_type_id == leave_type_id,
        EmployeeLeaveBalance.year == year)).scalars().first()
    if row is None and create:
        row = EmployeeLeaveBalance(employee_id=employee_id, leave_type_id=leave_type_id, year=year,
                                   accrued=0, consumed=0, balance=0, carry_forward=0)
        db.add(row)
        db.flush()
    return row


def recalc(row: EmployeeLeaveBalance) -> None:
    row.balance = _d(row.accrued) + _d(row.carry_forward) - _d(row.consumed)


def _sources(db: Session, employee_id: int) -> set[str]:
    rows = db.execute(select(LeaveAccrualEvent.source).where(
        LeaveAccrualEvent.employee_id == employee_id, LeaveAccrualEvent.source.like("co%"))).all()
    return {r[0] for r in rows if r[0]}


def _event(db, emp_id, type_id, kind, amount, after, source, note) -> None:
    db.add(LeaveAccrualEvent(employee_id=emp_id, leave_type_id=type_id, event_type=kind, amount=amount,
                             balance_after=after, source=source, note=(note or "")[:255]))


def ensure_credits(db: Session, emp: Employee, today: date | None = None,
                   policy: CompanyLeavePolicy | None = None) -> int:
    """Credit every month the person's policy owes them (this year and, from January,
    the year just ended) and apply the year-end rule. Idempotent. Returns the number
    of credits written. Never commits."""
    today = today or _today()
    policy = policy or policy_for(db, emp, today)
    if policy is None or not emp.is_active:
        return 0
    from services.bench_desk import karnex_start
    joined = karnex_start(emp)
    eff = policy.effective_from
    # last year too only when the policy already ran then (a late credit run in January)
    first_year = today.year - 1 if (eff and eff.year < today.year) else today.year
    if joined and joined.year > first_year:
        first_year = joined.year
    sources = _sources(db, emp.id)
    written = 0
    for rule in policy.rules:
        if rule.unlimited:
            continue
        tname = rule.leave_type.name if rule.leave_type else "Leave"
        for year in range(first_year, today.year + 1):
            row = balance_row(db, emp.id, rule.leave_type_id, year)
            # the year end: what the year before leaves behind
            ckey = f"co_carry:{emp.id}:{rule.leave_type_id}:{year}"
            if ckey not in sources:
                prev = balance_row(db, emp.id, rule.leave_type_id, year - 1, create=False)
                if prev is not None:
                    prev_bal = float(_d(prev.balance))
                    carry = rules.carry_amount(prev_bal, rule.year_end, _f(rule.carry_max))
                    if carry > 0:
                        row.carry_forward = _d(row.carry_forward) + Decimal(str(carry))
                        recalc(row)
                    _event(db, emp.id, rule.leave_type_id, "Carry_Forward", Decimal(str(carry)), row.balance,
                           ckey, f"{tname}: {carry:g} day(s) carried from {year - 1}")
                    lapsed = max(0.0, prev_bal - carry)
                    if lapsed > 0:
                        _event(db, emp.id, rule.leave_type_id, "Lapse", Decimal(str(-lapsed)), ZERO,
                               f"co_lapse:{emp.id}:{rule.leave_type_id}:{year - 1}",
                               f"{tname}: {lapsed:g} day(s) of {year - 1} lapsed at the year end")
                    sources.add(ckey)
            for mk in rules.credit_months(year, today, rule.credit_frequency, joined=joined, effective_from=eff):
                key = f"co:{emp.id}:{rule.leave_type_id}:{mk}"
                if key in sources:
                    continue
                amt = rules.cap_credit(float(_d(rule.credit_amount)), float(_d(row.balance)), _f(rule.max_balance))
                row.accrued = _d(row.accrued) + Decimal(str(amt))
                recalc(row)
                _event(db, emp.id, rule.leave_type_id, "Accrual", Decimal(str(amt)), row.balance, key,
                       f"{policy.name}: {tname} for {date(int(mk[:4]), int(mk[5:]), 1):%b %Y}")
                sources.add(key)
                written += 1
    db.flush()
    return written


def run_credit_job(db: Session, today: date | None = None) -> dict:
    """Daily: credit every active employee covered by a policy. Each person in a savepoint."""
    today = today or _today()
    pols = all_policies(db, active_only=True)
    if not pols:
        return {"employees": 0, "credits": 0}
    people = credits = 0
    for emp in db.execute(select(Employee).where(Employee.is_active.is_(True))).scalars():
        try:
            with db.begin_nested():
                pol = policy_for(db, emp, today, pols)
                if pol is None:
                    continue
                credits += ensure_credits(db, emp, today, pol)
                people += 1
        except Exception:  # noqa: BLE001
            log.exception("leave credit failed for employee %s", emp.id)
    db.commit()
    return {"employees": people, "credits": credits}


def _app_days_by_month(app: LeaveApplication, count_weekends: bool, holidays) -> dict[str, float]:
    if app.leave_period_type == "Half_Day":
        return {f"{app.from_date:%Y-%m}": float(_d(app.days))} if _d(app.days) > 0 else {}
    parts = rules.days_by_month(app.from_date, app.to_date, app.leave_period_type,
                                count_weekends=count_weekends, holidays=holidays)
    total = sum(parts.values())
    stored = float(_d(app.days))
    if total and abs(total - stored) > 1e-9:       # an older request counted differently
        parts = {k: v * stored / total for k, v in parts.items()}
    return parts


def _live_apps(db: Session, employee_id: int, *, leave_type_id: int | None = None,
               start: date | None = None, end: date | None = None, statuses=LIVE) -> list[LeaveApplication]:
    q = select(LeaveApplication).where(LeaveApplication.employee_id == employee_id,
                                       LeaveApplication.status.in_(statuses))
    if leave_type_id is not None:
        q = q.where(LeaveApplication.leave_type_id == leave_type_id)
    if start is not None:
        q = q.where(LeaveApplication.to_date >= start)
    if end is not None:
        q = q.where(LeaveApplication.from_date <= end)
    return list(db.execute(q).scalars())


def summary(db: Session, emp: Employee, today: date | None = None) -> dict:
    """The person's leave page: their policy, a balance card per leave type, this
    year's holidays. Credits are brought up to date first (caller commits)."""
    today = today or _today()
    policy = policy_for(db, emp, today)
    if policy is not None:
        ensure_credits(db, emp, today, policy)
    cards = []
    if policy is not None:
        year_start, year_end = date(today.year, 1, 1), date(today.year, 12, 31)
        holidays = company_holidays(db, year_start, year_end, office_of(emp))
        for rule in policy.rules:
            t = rule.leave_type
            row = balance_row(db, emp.id, rule.leave_type_id, today.year, create=False)
            apps = _live_apps(db, emp.id, leave_type_id=rule.leave_type_id, start=year_start, end=year_end)
            pending = sum(float(_d(a.days)) for a in apps if a.status == "Pending")
            taken = sum(float(_d(a.days)) for a in apps if a.status == "Approved")
            month_key = f"{today:%Y-%m}"
            this_month = sum(_app_days_by_month(a, policy.count_weekends, holidays).get(month_key, 0.0) for a in apps)
            balance = float(_d(row.balance)) if row else 0.0
            cards.append({
                "leave_type_id": rule.leave_type_id, "name": t.name if t else "Leave",
                "unlimited": bool(rule.unlimited), "is_paid": bool(rule.is_paid),
                "allow_half_day": bool(rule.allow_half_day),
                "credit_frequency": rule.credit_frequency, "credit_amount": _f(rule.credit_amount),
                "max_per_month": _f(rule.max_per_month), "year_end": rule.year_end, "carry_max": _f(rule.carry_max),
                "accrued": _f(row.accrued) if row else 0.0, "carried": _f(row.carry_forward) if row else 0.0,
                "taken": taken, "pending": pending, "balance": balance,
                "available": None if rule.unlimited else max(0.0, balance - pending),
                "this_month": this_month,
                "month_left": (None if rule.max_per_month is None
                               else max(0.0, float(_d(rule.max_per_month)) - this_month)),
                "note": rule.note,
            })
    rm = reporting_manager(db, emp)
    return {
        "policy": policy_brief(policy), "cards": cards, "year": today.year,
        "holidays": holidays_list(db, today.year, office_of(emp)),
        "office": office_of(emp) or None,
        "reporting_manager": {"id": rm.id, "name": name_of(rm)} if rm else None,
        "count_weekends": bool(policy.count_weekends) if policy else False,
    }


def policy_brief(p: CompanyLeavePolicy | None) -> dict | None:
    if p is None:
        return None
    return {"id": p.id, "name": p.name, "description": p.description, "approval_mode": p.approval_mode,
            "approval_words": ("The reporting manager approves first, then HR" if p.approval_mode == "both"
                               else "Your reporting manager or HR approves")}


# ------------------------------------------------------------------ applying (company policy)

def check_and_count(db: Session, emp: Employee, policy: CompanyLeavePolicy, rule: CompanyLeaveRule, *,
                    period: str, from_date: date, to_date: date | None, exclude_app_id: int | None = None
                    ) -> tuple[date, Decimal]:
    """Validate one company-policy request; returns (to_date, days). 400 with the reason."""
    tname = rule.leave_type.name if rule.leave_type else "Leave"
    to_date = to_date or from_date
    if period in ("Full_Day", "Half_Day"):
        to_date = from_date
    if to_date < from_date:
        raise HTTPException(status_code=400, detail="The last day is before the first day.")
    if (to_date - from_date).days > 92:
        raise HTTPException(status_code=400, detail="One request can cover at most three months.")
    if period == "Half_Day" and not rule.allow_half_day:
        raise HTTPException(status_code=400, detail=f"{tname} cannot be taken as a half day.")
    holidays = company_holidays(db, from_date, to_date, office_of(emp))
    parts = rules.days_by_month(from_date, to_date, period, count_weekends=policy.count_weekends,
                                holidays=holidays)
    days = sum(parts.values())
    if days <= 0:
        raise HTTPException(status_code=400,
                            detail="Those days are weekends or company holidays — no leave is needed.")
    # one request at a time per day
    for a in _live_apps(db, emp.id, start=from_date, end=to_date):
        if a.id != exclude_app_id:
            raise HTTPException(status_code=409, detail=(
                f"You already have a {a.status.lower()} request covering {a.from_date:%d %b} – "
                f"{a.to_date:%d %b %Y}. Cancel it first or pick other days."))
    # the monthly cap
    if rule.max_per_month is not None:
        first_month = date(from_date.year, from_date.month, 1)
        all_h = company_holidays(db, first_month, date(to_date.year, 12, 31), office_of(emp))
        taken: dict[str, float] = {}
        for a in _live_apps(db, emp.id, leave_type_id=rule.leave_type_id, start=first_month, end=to_date):
            if a.id == exclude_app_id:
                continue
            for k, v in _app_days_by_month(a, policy.count_weekends, all_h).items():
                taken[k] = taken.get(k, 0.0) + v
        problem = rules.monthly_cap_problem(parts, taken, float(_d(rule.max_per_month)), tname)
        if problem:
            raise HTTPException(status_code=400, detail=problem)
    # the balance (unlimited types keep none)
    if not rule.unlimited:
        ensure_credits(db, emp, None, policy)
        year = from_date.year
        row = balance_row(db, emp.id, rule.leave_type_id, year, create=False)
        bal = float(_d(row.balance)) if row else 0.0
        pending = sum(float(_d(a.days)) for a in _live_apps(
            db, emp.id, leave_type_id=rule.leave_type_id, start=date(year, 1, 1), end=date(year, 12, 31),
            statuses=("Pending",)) if a.id != exclude_app_id)
        available = max(0.0, bal - pending)
        if days > available + 1e-9:
            extra = rule_for(policy, _additional_type_id(policy, rule))
            hint = (f" You can apply for {extra.leave_type.name} instead." if extra and extra.leave_type else "")
            raise HTTPException(status_code=400, detail=(
                f"Not enough {tname}: you asked for {days:g} day(s), {available:g} available"
                f"{' (' + format(pending, 'g') + ' waiting for approval)' if pending else ''}.{hint}"))
    return to_date, Decimal(str(days))


def _additional_type_id(policy: CompanyLeavePolicy, current: CompanyLeaveRule) -> int:
    for r in policy.rules:
        if r.unlimited and r.leave_type_id != current.leave_type_id:
            return r.leave_type_id
    return -1


def stamp_approvers(db: Session, app: LeaveApplication, emp: Employee, policy: CompanyLeavePolicy | None) -> None:
    rm = reporting_manager(db, emp)
    app.rm_employee_id = rm.id if rm else None
    app.approval_mode = (policy.approval_mode if policy and policy.approval_mode in rules.APPROVAL_MODES
                         else "any")
    if policy is not None:
        app.company_policy_id = policy.id


# ------------------------------------------------------------------ the approval flow

def stage_of(db: Session, app: LeaveApplication) -> dict:
    has_rm = bool(app.rm_employee_id)
    st = rules.approval_stage(app.approval_mode or "any", has_rm=has_rm, rm_decision=app.rm_decision,
                              hr_decision=app.hr_decision, status=app.status)
    return st


def is_hr(db: Session, user) -> bool:
    if getattr(user, "is_admin", False) or user.has_any("HR"):
        return True
    try:
        from services.action_permissions import user_may
        return bool(user_may(db, user, "leave.approve"))
    except Exception:  # noqa: BLE001
        return False


def is_rm_of(db: Session, user, app: LeaveApplication) -> bool:
    if not app.rm_employee_id:
        return False
    from services.panel_interviews import my_employee_ids
    return app.rm_employee_id in set(my_employee_ids(db, user))


def capacities(db: Session, user, app: LeaveApplication) -> list[str]:
    out = []
    if is_rm_of(db, user, app):
        out.append("rm")
    if is_hr(db, user):
        out.append("hr")
    return out


def can_decide(db: Session, user, app: LeaveApplication, *, my_ids=None, hr: bool | None = None) -> dict:
    """{"rm": bool, "hr": bool, "reason": str|None} — what this login may do now.
    `my_ids` / `hr` let a list pass what it worked out once."""
    out = {"rm": False, "hr": False, "reason": None}
    if app.status != "Pending":
        return out
    if my_ids is None and hr is None:
        caps = capacities(db, user, app)
    else:
        caps = (["rm"] if app.rm_employee_id and app.rm_employee_id in (my_ids or ()) else []) + (["hr"] if hr else [])
    mode = app.approval_mode or "any"
    for c in caps:
        p = rules.decision_problem(mode, c, has_rm=bool(app.rm_employee_id), rm_decision=app.rm_decision,
                                   override=bool(getattr(user, "is_admin", False)))
        if p is None:
            out[c] = True
        else:
            out["reason"] = p
    return out


def apply_consumption(db: Session, app: LeaveApplication) -> None:
    """Approval moves the balance: a project leave reduces the assignment's leave row,
    any other leave the employee's balance for the year of the first day."""
    from services.project_employees import consume_pe_leave, credit_pe_leave
    leave_type = db.get(LeavePolicyType, app.leave_type_id)
    lname = leave_type.name if leave_type else "Leave"
    days = _d(app.days)
    is_comp = bool(leave_type and "comp" in (leave_type.name or "").lower() and "off" in (leave_type.name or "").lower())
    if app.project_employee_id is not None:
        if app.comp_off_type == "Earned":
            pe_row = credit_pe_leave(db, app.project_employee_id, app.leave_type_id, days)
            kind, amount = "Comp_Off_Credit", days
        else:
            pe_row = consume_pe_leave(db, app.project_employee_id, app.leave_type_id, days, allow_negative=is_comp)
            kind, amount = "Consumption", -days
        _event(db, app.employee_id, app.leave_type_id, kind, amount, pe_row.leave_balance,
               f"leave_application:{app.id}",
               f"PE#{app.project_employee_id} {lname} approved ({app.from_date.isoformat()} → {app.to_date.isoformat()})")
        return
    row = balance_row(db, app.employee_id, app.leave_type_id, app.from_date.year)
    if app.comp_off_type == "Earned":
        row.accrued = _d(row.accrued) + days
        kind, amount = "Comp_Off_Credit", days
    else:
        row.consumed = _d(row.consumed) + days
        kind, amount = "Consumption", -days
    recalc(row)
    _event(db, app.employee_id, app.leave_type_id, kind, amount, row.balance, f"leave_application:{app.id}",
           f"{lname} approved ({app.from_date.isoformat()} → {app.to_date.isoformat()})")


def reverse_consumption(db: Session, app: LeaveApplication) -> None:
    """Undo an approved leave's balance movement (a cancelled future leave)."""
    from services.project_employees import credit_pe_leave
    days = _d(app.days)
    if app.project_employee_id is not None:
        pe_row = credit_pe_leave(db, app.project_employee_id, app.leave_type_id, days)
        _event(db, app.employee_id, app.leave_type_id, "Adjustment", days, pe_row.leave_balance,
               f"leave_cancel:{app.id}", "Approved leave cancelled — days given back")
        return
    row = balance_row(db, app.employee_id, app.leave_type_id, app.from_date.year)
    row.consumed = max(ZERO, _d(row.consumed) - days)
    recalc(row)
    _event(db, app.employee_id, app.leave_type_id, "Adjustment", days, row.balance, f"leave_cancel:{app.id}",
           "Approved leave cancelled — days given back")


def _rows(db: Session, app: LeaveApplication) -> list[tuple[str, str]]:
    emp = db.get(Employee, app.employee_id)
    lt = db.get(LeavePolicyType, app.leave_type_id)
    when = (f"{app.from_date:%d %b %Y}" if app.from_date == app.to_date
            else f"{app.from_date:%d %b} – {app.to_date:%d %b %Y}")
    if app.leave_period_type == "Half_Day":
        when += " (half day" + (f", {app.half_day_part.replace('_', ' ').lower()}" if app.half_day_part else "") + ")"
    return [("Employee", name_of(emp)), ("Leave type", lt.name if lt else "Leave"), ("When", when),
            ("Days", f"{float(_d(app.days)):g}"), ("Reason", app.reason or "—")]


def notify_submitted(db: Session, app: LeaveApplication, actor=None) -> None:
    """The reporting manager and HR hear about a new request at once (Keka)."""
    from services.notify import notify_role, notify_user
    emp = db.get(Employee, app.employee_id)
    lt = db.get(LeavePolicyType, app.leave_type_id)
    who, what = name_of(emp), (lt.name if lt else "leave")
    rows = _rows(db, app)
    days = f"{float(_d(app.days)):g}"
    mode = app.approval_mode or "any"
    rm_ids = rm_login_ids(db, app.rm_employee_id)
    for uid in rm_ids:
        if actor is not None and uid == getattr(actor, "id", None):
            continue
        try:
            with db.begin_nested():
                notify_user(db, uid, f"Leave request — {who}",
                            f"{who} applied for {days} day(s) of {what}. Please approve or reject it.",
                            f"my-leave?tab=team&focus={app.id}", actor=actor, event="leave.rm_review",
                            rows=rows, dedupe_key=f"leave.rm_review:{app.id}:{uid}")
        except Exception:  # noqa: BLE001
            log.exception("RM leave notice failed")
    rm = db.get(Employee, app.rm_employee_id) if app.rm_employee_id else None
    hr_msg = (f"{who} applied for {days} day(s) of {what}. "
              + (f"{name_of(rm)} (reporting manager) approves first; then it comes to you."
                 if mode == "both" and rm else
                 (f"{name_of(rm)} (reporting manager) or you can approve it." if rm else
                  "There is no reporting manager on record — HR decides.")))
    try:
        with db.begin_nested():
            notify_role(db, "HR", f"Leave application — {who}", hr_msg, f"leave-desk?focus={app.id}",
                        exclude_user_id=getattr(actor, "id", None), actor=actor, event="leave.submitted",
                        rows=rows, dedupe_prefix=f"leave.submitted:{app.id}")
    except Exception:  # noqa: BLE001
        log.exception("HR leave notice failed")


def _tell(db: Session, app: LeaveApplication, title: str, message: str, *, to_employee: bool = True,
          to_rm: bool = False, to_hr: bool = False, actor=None, event: str = "leave.decision") -> None:
    from services.notify import notify_employee, notify_role, notify_user
    rows = _rows(db, app)
    emp = db.get(Employee, app.employee_id)
    try:
        with db.begin_nested():
            if to_employee and emp is not None:
                notify_employee(db, emp, title, message, "my-leave", actor=actor, event=event, rows=rows,
                                dedupe_key=f"{event}:{app.id}:{app.status}:{app.rm_decision}:{app.hr_decision}")
            if to_rm:
                for uid in rm_login_ids(db, app.rm_employee_id):
                    if uid != getattr(actor, "id", None):
                        notify_user(db, uid, title.replace("Your leave", f"{name_of(emp)}'s leave"), message,
                                    f"my-leave?tab=team&focus={app.id}", actor=actor, event="leave.team_update",
                                    rows=rows, dedupe_key=f"leave.team_update:{app.id}:{app.status}:{uid}")
            if to_hr:
                notify_role(db, "HR", title.replace("Your leave", f"{name_of(emp)}'s leave"), message,
                            f"leave-desk?focus={app.id}", exclude_user_id=getattr(actor, "id", None), actor=actor,
                            event="leave.team_update", rows=rows,
                            dedupe_prefix=f"leave.hr_update:{app.id}:{app.status}:{app.rm_decision}")
    except Exception:  # noqa: BLE001
        log.exception("leave decision notice failed")


def decide(db: Session, app: LeaveApplication, user, as_: str, approve: bool, note: str | None = None) -> str:
    """Record an approve / reject as the reporting manager ("rm") or HR ("hr").
    Returns the message for the screen. Never commits."""
    if app.status != "Pending":
        raise HTTPException(status_code=409, detail=f"This request is already {app.status.lower()}.")
    if as_ == "rm" and not is_rm_of(db, user, app):
        raise HTTPException(status_code=403, detail="Only the reporting manager can decide here.")
    if as_ == "hr" and not is_hr(db, user):
        raise HTTPException(status_code=403, detail="Only HR can decide here.")
    mode = app.approval_mode or "any"
    has_rm = bool(app.rm_employee_id)
    problem = rules.decision_problem(mode, as_, has_rm=has_rm, rm_decision=app.rm_decision,
                                     override=bool(getattr(user, "is_admin", False)))
    if problem:
        raise HTTPException(status_code=409, detail=problem)
    note = (note or "").strip() or None
    if not approve and (not note or len(note) < 5):
        raise HTTPException(status_code=400, detail="Write the reason for rejecting (5+ characters).")
    now = datetime.now(timezone.utc)
    word = "Approved" if approve else "Rejected"
    who = user_name(user) or ("the reporting manager" if as_ == "rm" else "HR")
    if as_ == "rm":
        app.rm_decision, app.rm_decided_at, app.rm_decided_by, app.rm_note = word, now, user.id, note
    else:
        app.hr_decision, app.hr_decided_at, app.hr_decided_by, app.hr_note = word, now, user.id, note
    lt = db.get(LeavePolicyType, app.leave_type_id)
    what = lt.name if lt else "leave"
    when = (f"{app.from_date:%d %b %Y}" if app.from_date == app.to_date
            else f"{app.from_date:%d %b} – {app.to_date:%d %b %Y}")
    if not rules.finalises(mode, as_, approve, has_rm=has_rm):
        _tell(db, app, "Your leave — approved by your manager",
              f"{who} approved your {what} ({when}). It now goes to HR for the final approval.",
              to_employee=True, to_hr=True, actor=user, event="leave.rm_approved")
        return "Approved — it now goes to HR"
    app.decided_at, app.decided_by = now, user.id
    if approve:
        apply_consumption(db, app)
        app.status = "Approved"
        _tell(db, app, "Your leave is approved",
              f"{who} approved your {what} ({when}). Enjoy your time off.",
              to_rm=(as_ == "hr"), to_hr=(as_ == "rm"), actor=user)
        return "Leave approved"
    app.status = "Rejected"
    app.rejection_reason = note
    _tell(db, app, "Your leave request was not approved",
          f"{who} rejected your {what} ({when}): {note}", to_rm=(as_ == "hr"), to_hr=(as_ == "rm"), actor=user)
    return "Leave rejected"


def cancel(db: Session, app: LeaveApplication, user, today: date | None = None) -> str:
    """The person cancels their own request: a pending one, or an approved one whose
    first day is still ahead (the days go back to the balance). Never commits."""
    today = today or _today()
    if app.status == "Pending":
        app.status = "Cancelled"
        app.decided_at = datetime.now(timezone.utc)
        _tell(db, app, "Leave request withdrawn", f"{name_of(db.get(Employee, app.employee_id))} withdrew the request.",
              to_employee=False, to_rm=True, to_hr=True, actor=user, event="leave.cancelled")
        return "Request withdrawn"
    if app.status == "Approved":
        if app.from_date <= today:
            raise HTTPException(status_code=409,
                                detail="This leave has already started — ask HR to change it.")
        reverse_consumption(db, app)
        app.status = "Cancelled"
        app.decided_at = datetime.now(timezone.utc)
        _tell(db, app, "Approved leave cancelled",
              f"{name_of(db.get(Employee, app.employee_id))} cancelled an approved leave; the days are back in "
              f"their balance.", to_employee=False, to_rm=True, to_hr=True, actor=user, event="leave.cancelled")
        return "Leave cancelled — the days are back in your balance"
    raise HTTPException(status_code=409, detail=f"This request is already {app.status.lower()}.")


# ------------------------------------------------------------------ rows for the screens

def _user_names(db: Session, ids) -> dict[int, str]:
    ids = {int(i) for i in ids if i}
    if not ids:
        return {}
    try:
        from services.revenue_report import _user_names as names
        return names(db, ids)
    except Exception:  # noqa: BLE001
        return {}


def app_rows(db: Session, apps: list[LeaveApplication], user=None) -> list[dict]:
    emp_ids = {a.employee_id for a in apps} | {a.rm_employee_id for a in apps if a.rm_employee_id}
    emps = {e.id: e for e in db.execute(select(Employee).where(Employee.id.in_(emp_ids))).scalars()} if emp_ids else {}
    types = {t.id: t.name for t in db.execute(select(LeavePolicyType)).scalars()}
    names = _user_names(db, [x for a in apps for x in (a.rm_decided_by, a.hr_decided_by, a.decided_by)])
    my_ids = hr = None
    if user is not None:
        from services.panel_interviews import my_employee_ids
        my_ids, hr = set(my_employee_ids(db, user)), is_hr(db, user)
    out = []
    for a in apps:
        e = emps.get(a.employee_id)
        rm = emps.get(a.rm_employee_id) if a.rm_employee_id else None
        row = {
            "id": a.id, "employee_id": a.employee_id, "employee_name": name_of(e),
            "employee_code": getattr(e, "employee_code", None),
            "leave_type_id": a.leave_type_id, "leave_type_name": types.get(a.leave_type_id, "Leave"),
            "leave_period_type": a.leave_period_type, "half_day_part": a.half_day_part,
            "from_date": a.from_date.isoformat(), "to_date": a.to_date.isoformat(), "days": _f(a.days),
            "reason": a.reason, "status": a.status, "is_paid": a.is_paid,
            "project_id": a.project_id, "project_employee_id": a.project_employee_id,
            "applied_at": a.applied_at.isoformat() if a.applied_at else None,
            "approval_mode": a.approval_mode or "any",
            "rm": {"id": rm.id, "name": name_of(rm)} if rm else None,
            "rm_decision": a.rm_decision, "rm_note": a.rm_note,
            "rm_decided_at": a.rm_decided_at.isoformat() if a.rm_decided_at else None,
            "rm_decided_by_name": names.get(a.rm_decided_by),
            "hr_decision": a.hr_decision, "hr_note": a.hr_note,
            "hr_decided_at": a.hr_decided_at.isoformat() if a.hr_decided_at else None,
            "hr_decided_by_name": names.get(a.hr_decided_by),
            "rejection_reason": a.rejection_reason,
            "stage": stage_of(db, a),
        }
        if user is not None:
            row["can"] = can_decide(db, user, a, my_ids=my_ids, hr=hr)
        out.append(row)
    return out


def on_leave(db: Session, day: date, employee_ids=None, until: date | None = None) -> list[dict]:
    """Approved leave covering `day` (or any day up to `until`), with the people."""
    until = until or day
    q = select(LeaveApplication).where(LeaveApplication.status == "Approved",
                                       LeaveApplication.from_date <= until, LeaveApplication.to_date >= day)
    if employee_ids is not None:
        ids = list(employee_ids)
        if not ids:
            return []
        q = q.where(LeaveApplication.employee_id.in_(ids))
    apps = list(db.execute(q.order_by(LeaveApplication.from_date)).scalars())
    return app_rows(db, apps)


# ------------------------------------------------------------------ HR: policies

def _clean_rule(r: dict) -> dict:
    freq = str(r.get("credit_frequency") or "monthly")
    if freq not in rules.CREDIT_FREQUENCIES:
        raise HTTPException(status_code=400, detail=f"Credit frequency must be one of {', '.join(rules.CREDIT_FREQUENCIES)}.")
    ye = str(r.get("year_end") or "lapse")
    if ye not in rules.YEAR_END_RULES:
        raise HTTPException(status_code=400, detail="Year end must be lapse, carry_all or carry_upto.")
    unlimited = bool(r.get("unlimited"))

    def num(key, lo=0.0, hi=366.0):
        v = r.get(key)
        if v in (None, ""):
            return None
        try:
            f = float(v)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail=f"{key.replace('_', ' ')} must be a number.")
        if f < lo or f > hi:
            raise HTTPException(status_code=400, detail=f"{key.replace('_', ' ')} must be between {lo:g} and {hi:g}.")
        return f
    amount = num("credit_amount", 0, 60) or 0.0
    if not unlimited and freq != "none" and amount <= 0:
        raise HTTPException(status_code=400, detail="Give how many days are credited, or choose No credit.")
    carry_max = num("carry_max", 0, 366)
    if ye == "carry_upto" and carry_max is None:
        raise HTTPException(status_code=400, detail="Give the most days that may carry forward.")
    return {"unlimited": unlimited, "credit_frequency": "none" if unlimited else freq,
            "credit_amount": 0 if unlimited else amount, "max_per_month": num("max_per_month", 0.5, 31),
            "max_balance": None if unlimited else num("max_balance", 0, 366), "year_end": ye,
            "carry_max": carry_max if ye == "carry_upto" else None, "is_paid": bool(r.get("is_paid", True)),
            "allow_half_day": bool(r.get("allow_half_day", True)),
            "note": (str(r.get("note") or "").strip() or None)}


def leave_type_by_name(db: Session, name: str) -> LeavePolicyType:
    name = " ".join(str(name or "").split())[:120]
    if not name:
        raise HTTPException(status_code=400, detail="Every leave type needs a name.")
    from sqlalchemy import func
    t = db.execute(select(LeavePolicyType).where(func.lower(LeavePolicyType.name) == name.lower())).scalars().first()
    if t is None:
        t = LeavePolicyType(name=name)
        db.add(t)
        db.flush()
    return t


def save_policy(db: Session, user, data: dict, policy: CompanyLeavePolicy | None = None) -> CompanyLeavePolicy:
    name = " ".join(str(data.get("name") or "").split())[:120]
    if not name:
        raise HTTPException(status_code=400, detail="Give the policy a name.")
    clash = db.execute(select(CompanyLeavePolicy).where(CompanyLeavePolicy.name == name)).scalars().first()
    if clash is not None and (policy is None or clash.id != policy.id):
        raise HTTPException(status_code=409, detail=f"A policy called \"{name}\" already exists.")
    targets = rules.clean_targets(data.get("targets"))
    is_default = bool(data.get("is_default"))
    if not targets and not is_default:
        raise HTTPException(status_code=400, detail="Apply the policy to someone — a role, a designation, "
                                                    "an employment type — or make it the default policy.")
    mode = str(data.get("approval_mode") or "any")
    if mode not in rules.APPROVAL_MODES:
        raise HTTPException(status_code=400, detail="Approval must be \"any\" or \"both\".")
    raw_rules = data.get("rules") or []
    if not raw_rules:
        raise HTTPException(status_code=400, detail="Add at least one leave type.")
    cleaned = []
    seen = set()
    for r in raw_rules:
        t = (db.get(LeavePolicyType, int(r["leave_type_id"])) if r.get("leave_type_id")
             else leave_type_by_name(db, r.get("leave_type_name") or ""))
        if t is None:
            raise HTTPException(status_code=400, detail="Unknown leave type.")
        if t.id in seen:
            raise HTTPException(status_code=400, detail=f"{t.name} is listed twice.")
        seen.add(t.id)
        cleaned.append((t, _clean_rule(r)))
    eff = data.get("effective_from")
    if isinstance(eff, str):
        eff = date.fromisoformat(eff) if eff else None
    if policy is None:
        policy = CompanyLeavePolicy(created_by=getattr(user, "id", None))
        db.add(policy)
        if eff is None:
            t = _today()
            eff = date(t.year, t.month, 1)
    if is_default:  # one default at a time
        for other in all_policies(db):
            if other is not policy and other.is_default:
                other.is_default = False
    policy.name = name
    policy.description = (str(data.get("description") or "").strip() or None)
    policy.targets = targets
    policy.is_default = is_default
    policy.approval_mode = mode
    policy.count_weekends = bool(data.get("count_weekends"))
    policy.effective_from = eff
    policy.is_active = bool(data.get("is_active", True))
    policy.updated_by_name = user_name(user)[:160] or None
    policy.updated_at = datetime.now(timezone.utc)
    db.flush()
    keep = {t.id for t, _ in cleaned}
    for r in list(policy.rules):
        if r.leave_type_id not in keep:
            policy.rules.remove(r)
    by_type = {r.leave_type_id: r for r in policy.rules}
    for i, (t, vals) in enumerate(cleaned):
        r = by_type.get(t.id)
        if r is None:
            r = CompanyLeaveRule(leave_type_id=t.id)
            policy.rules.append(r)
        r.sort_order = i + 1
        for k, v in vals.items():
            setattr(r, k, v)
    db.flush()
    return policy


def covered_employees(db: Session, policy: CompanyLeavePolicy, pols=None, today: date | None = None) -> list[Employee]:
    """Active people this policy covers right now (the best match wins)."""
    pols = pols if pols is not None else all_policies(db, active_only=True)
    today = today or _today()
    out = []
    if not policy.is_active:
        return out
    for emp in db.execute(select(Employee).where(Employee.is_active.is_(True))).scalars():
        p = policy_for(db, emp, today, pols)
        if p is not None and p.id == policy.id:
            out.append(emp)
    return out


def policy_out(db: Session, p: CompanyLeavePolicy, *, covered: int | None = None, labels=None) -> dict:
    labels = labels or {}
    targets = []
    for t in rules.clean_targets(p.targets):
        label = rules.TARGET_LABELS[t["kind"]]
        val = labels.get((t["kind"], t["value"]), t["value"])
        targets.append({**t, "label": label if t["kind"] == "trainee" else f"{label}: {val}"})
    return {
        "id": p.id, "name": p.name, "description": p.description, "targets": targets,
        "is_default": bool(p.is_default), "approval_mode": p.approval_mode, "count_weekends": bool(p.count_weekends),
        "effective_from": p.effective_from.isoformat() if p.effective_from else None,
        "is_active": bool(p.is_active), "updated_by_name": p.updated_by_name,
        "updated_at": p.updated_at.isoformat() if p.updated_at else None,
        "covered": covered,
        "rules": [{
            "id": r.id, "leave_type_id": r.leave_type_id, "leave_type_name": r.leave_type.name if r.leave_type else "",
            "unlimited": bool(r.unlimited), "credit_frequency": r.credit_frequency,
            "credit_amount": _f(r.credit_amount), "max_per_month": _f(r.max_per_month),
            "max_balance": _f(r.max_balance), "year_end": r.year_end, "carry_max": _f(r.carry_max),
            "is_paid": bool(r.is_paid), "allow_half_day": bool(r.allow_half_day), "note": r.note,
        } for r in p.rules],
    }


def target_labels(db: Session) -> dict:
    from models import Department
    out = {}
    for d in db.execute(select(Designation)).scalars():
        out[("designation", str(d.id))] = d.name
    for d in db.execute(select(Department)).scalars():
        out[("department", str(d.id))] = d.name
    for e in db.execute(select(Employee.id, Employee.first_name, Employee.last_name)).all():
        out[("employee", str(e[0]))] = " ".join(x for x in (e[1], e[2]) if x)
    for k, v in (("Full_Time", "Full-Time"), ("Part_Time", "Part-Time"), ("Contract", "Contract / Consultant"),
                 ("Intern", "Intern")):
        out[("employment_type", k)] = v
    return out


def adjust_balance(db: Session, user, emp: Employee, leave_type_id: int, amount: float, note: str,
                   year: int | None = None) -> EmployeeLeaveBalance:
    if not note or len(note.strip()) < 5:
        raise HTTPException(status_code=400, detail="Write why the balance changes (5+ characters).")
    if amount == 0 or abs(amount) > 60:
        raise HTTPException(status_code=400, detail="Give a change between −60 and 60 days (not 0).")
    year = year or _today().year
    row = balance_row(db, emp.id, leave_type_id, year)
    row.accrued = _d(row.accrued) + Decimal(str(amount))
    recalc(row)
    _event(db, emp.id, leave_type_id, "Adjustment", Decimal(str(amount)), row.balance,
           f"hr_adjust:{emp.id}:{datetime.now(timezone.utc):%Y%m%d%H%M%S}",
           f"HR ({user_name(user)}): {note.strip()}")
    return row


def ledger(db: Session, emp_id: int, year: int) -> list[dict]:
    types = {t.id: t.name for t in db.execute(select(LeavePolicyType)).scalars()}
    q = (select(LeaveAccrualEvent).where(LeaveAccrualEvent.employee_id == emp_id)
         .order_by(LeaveAccrualEvent.created_at.desc(), LeaveAccrualEvent.id.desc()).limit(200))
    out = []
    for ev in db.execute(q).scalars():
        if ev.created_at and ev.created_at.year not in (year, year + 1) and not (ev.source or "").endswith(str(year)):
            continue
        out.append({"id": ev.id, "leave_type_name": types.get(ev.leave_type_id, ""), "kind": ev.event_type,
                    "amount": _f(ev.amount), "balance_after": _f(ev.balance_after), "note": ev.note,
                    "at": ev.created_at.isoformat() if ev.created_at else None})
    return out
