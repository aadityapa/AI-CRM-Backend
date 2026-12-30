"""Leave desk API (/api/leave) — 11 Dec 2026, Keka-style.

* `/me…` — the person's own leave: balances from their company leave policy, this
  year's holidays, their requests; apply; withdraw / cancel.
* `/team…` — a reporting manager's queue: requests of the people who report to them
  (`leave_applications.rm_employee_id`), approve / reject, who of the team is away;
  `/team/history` = the team's leave of one year.
* `/hr…` — HR: every request with approve / reject, who is on leave, the leave
  policies (create · edit · apply to a role / designation / employment type…),
  balances with adjustments, "credit now", and `/hr/history` = everyone's leave of one year.

Approving is `services.company_leave.decide` everywhere, so the rule (either the RM
or HR approves — or, per policy, the RM first and then HR) is one rule.
"""
from __future__ import annotations

from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from crm_deps import CurrentUser, gated_read, gated_write, get_crm_db, get_current_user
from models import (
    CompanyLeavePolicy, Department, Designation, Employee, LeaveApplication, LeavePolicyType,
)
from routers.crm.leave_applications import submit_leave
from schemas.common import envelope
from schemas.leave import LeaveApplicationCreate
from services import company_leave as svc
from services import leave_rules as rules

router = APIRouter(prefix="/api/leave", tags=["CRM: Leave desk"])

HR_READ = gated_read("leave-applications", "HR")
HR_WRITE = gated_write("leave-applications", "HR")

NOT_LINKED = ("Your login is not linked to an Employees record yet, so leave cannot be shown. "
              "Ask HR / Admin to link it (Access Control ▸ Users ▸ Manage ▸ Employees record).")


def _me(db: Session, user) -> Employee:
    from routers.crm.my_workspace import _me as workspace_me
    try:
        return workspace_me(db, user)
    except HTTPException as exc:
        if exc.status_code == 404:
            raise HTTPException(status_code=404, detail=NOT_LINKED)
        raise


def _app_or_404(db: Session, app_id: int) -> LeaveApplication:
    app = db.get(LeaveApplication, app_id)
    if app is None:
        raise HTTPException(status_code=404, detail="Leave request not found")
    return app


class ApplyIn(BaseModel):
    leave_type_id: int
    leave_period_type: str = "Full_Day"
    from_date: date
    to_date: date | None = None
    half_day_part: str | None = None
    reason: str | None = Field(default=None, max_length=1000)
    project_employee_id: int | None = None


class DecideIn(BaseModel):
    note: str | None = Field(default=None, max_length=1000)


# ------------------------------------------------------------------ the person's own leave

def _project_leave(db: Session, emp: Employee) -> list[dict]:
    """A deployed person's customer leave (balances kept on the assignment)."""
    from models import ProjectEmployee, ProjectEmployeeLeaveDetail
    pes = db.execute(select(ProjectEmployee).where(
        ProjectEmployee.employee_id == emp.id, ProjectEmployee.is_active.is_(True),
        ProjectEmployee.is_exit.is_(False))).scalars().all()
    out = []
    types = {t.id: t.name for t in db.execute(select(LeavePolicyType)).scalars()}
    for pe in pes:
        rows = db.execute(select(ProjectEmployeeLeaveDetail).where(
            ProjectEmployeeLeaveDetail.project_employee_id == pe.id)).scalars().all()
        if not rows:
            continue
        out.append({
            "project_employee_id": pe.id, "project_id": pe.project_id,
            "project_name": getattr(getattr(pe, "project", None), "name", None) or f"Project #{pe.project_id}",
            "types": [{"leave_type_id": r.leave_type_id, "name": types.get(r.leave_type_id, "Leave"),
                       "balance": float(r.leave_balance or 0)} for r in rows],
        })
    return out


@router.get("/me")
def my_leave(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(get_current_user)):
    emp = _me(db, user)
    data = svc.summary(db, emp)
    db.commit()                                   # credits brought up to date
    apps = db.execute(select(LeaveApplication).where(LeaveApplication.employee_id == emp.id)
                      .order_by(LeaveApplication.from_date.desc(), LeaveApplication.id.desc())
                      .limit(200)).scalars().all()
    data["applications"] = svc.app_rows(db, list(apps))
    try:
        data["project_leave"] = _project_leave(db, emp)
    except Exception:  # noqa: BLE001
        data["project_leave"] = []
    from services.employee_team import is_manager
    try:
        data["is_manager"] = bool(is_manager(db, emp))
    except Exception:  # noqa: BLE001
        data["is_manager"] = False
    data["employee"] = {"id": emp.id, "name": svc.name_of(emp)}
    return envelope(data=data)


@router.post("/me/apply")
def apply_leave(body: ApplyIn, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(get_current_user)):
    emp = _me(db, user)
    create = LeaveApplicationCreate(
        leave_type_id=body.leave_type_id, leave_period_type=body.leave_period_type, from_date=body.from_date,
        to_date=body.to_date, half_day_part=body.half_day_part, reason=(body.reason or "").strip() or None,
        project_employee_id=body.project_employee_id)
    app = submit_leave(db, user, emp, create)
    rm = db.get(Employee, app.rm_employee_id) if app.rm_employee_id else None
    msg = (f"Leave request sent to {svc.name_of(rm)} and HR" if rm else "Leave request sent to HR")
    return envelope(data=svc.app_rows(db, [app])[0], message=msg)


@router.post("/me/{app_id}/cancel")
def cancel_my_leave(app_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(get_current_user)):
    emp = _me(db, user)
    app = _app_or_404(db, app_id)
    if app.employee_id != emp.id:
        raise HTTPException(status_code=404, detail="Leave request not found")
    msg = svc.cancel(db, app, user)
    db.commit()
    return envelope(data=svc.app_rows(db, [app])[0], message=msg)


# ------------------------------------------------------------------ the reporting manager

def _my_ids(db: Session, user) -> list[int]:
    from services.panel_interviews import my_employee_ids
    return list(my_employee_ids(db, user))


@router.get("/team")
def team_requests(status: str = "pending", db: Session = Depends(get_crm_db),
                  user: CurrentUser = Depends(get_current_user)):
    mine = _my_ids(db, user)
    if not mine:
        return envelope(data=[], meta={"counts": {"pending": 0, "all": 0}, "on_leave": [], "team_size": 0})
    q = select(LeaveApplication).where(LeaveApplication.rm_employee_id.in_(mine))
    base = q
    if status == "pending":
        q = q.where(LeaveApplication.status == "Pending")
    apps = db.execute(q.order_by(LeaveApplication.status != "Pending", LeaveApplication.from_date.desc(),
                                 LeaveApplication.id.desc()).limit(300)).scalars().all()
    pending = db.execute(select(func.count()).select_from(
        base.where(LeaveApplication.status == "Pending").subquery())).scalar() or 0
    total = db.execute(select(func.count()).select_from(base.subquery())).scalar() or 0
    from services.employee_team import team_ids
    team: dict = {}
    for me_id in mine:
        emp = db.get(Employee, me_id)
        if emp is not None:
            try:
                team.update(team_ids(db, emp))
            except Exception:  # noqa: BLE001
                pass
    today = svc._today()
    away = svc.on_leave(db, today, list(team.keys()), until=today + timedelta(days=13)) if team else []
    return envelope(data=svc.app_rows(db, list(apps), user),
                    meta={"counts": {"pending": int(pending), "all": int(total)}, "on_leave": away,
                          "team_size": len(team)})


@router.get("/team/history")
def team_history(year: int | None = None, db: Session = Depends(get_crm_db),
                 user: CurrentUser = Depends(get_current_user)):
    """The reporting manager's people (every level below them): their leave of one year."""
    from services.employee_team import team_ids
    from services.leave_history import history
    mine = _my_ids(db, user)
    team: dict = {}
    for me_id in mine:
        emp = db.get(Employee, me_id)
        if emp is not None:
            team.update(team_ids(db, emp))
    rows, meta = history(db, year, employee_ids=set(team), rm_ids=mine)
    return envelope(data=rows, meta=meta)


def _decide_as_rm(db: Session, user, app_id: int, approve: bool, note: str | None):
    app = _app_or_404(db, app_id)
    if not svc.is_rm_of(db, user, app):
        raise HTTPException(status_code=404, detail="Leave request not found")
    msg = svc.decide(db, app, user, "rm", approve, note)
    db.commit()
    return envelope(data=svc.app_rows(db, [app], user)[0], message=msg)


@router.post("/team/{app_id}/approve")
def rm_approve(app_id: int, body: DecideIn, db: Session = Depends(get_crm_db),
               user: CurrentUser = Depends(get_current_user)):
    return _decide_as_rm(db, user, app_id, True, body.note)


@router.post("/team/{app_id}/reject")
def rm_reject(app_id: int, body: DecideIn, db: Session = Depends(get_crm_db),
              user: CurrentUser = Depends(get_current_user)):
    return _decide_as_rm(db, user, app_id, False, body.note)


# ------------------------------------------------------------------ HR: requests

@router.get("/hr/requests")
def hr_requests(status: str | None = "Pending", search: str | None = None, month: str | None = None,
                leave_type_id: int | None = None, page: int = 1, limit: int = 50,
                db: Session = Depends(get_crm_db), user: CurrentUser = Depends(HR_READ)):
    limit = max(1, min(limit, 200))
    q = select(LeaveApplication).join(Employee, Employee.id == LeaveApplication.employee_id)
    if status and status != "all":
        q = q.where(LeaveApplication.status == status)
    if leave_type_id:
        q = q.where(LeaveApplication.leave_type_id == leave_type_id)
    if month:
        try:
            first, last = rules.month_bounds(month)
        except Exception:  # noqa: BLE001
            raise HTTPException(status_code=400, detail="month must be YYYY-MM")
        q = q.where(LeaveApplication.from_date <= last, LeaveApplication.to_date >= first)
    if search and search.strip():
        term = f"%{search.strip().lower()}%"
        q = q.where(or_(func.lower(Employee.first_name).like(term), func.lower(Employee.last_name).like(term),
                        func.lower(Employee.employee_code).like(term), func.lower(Employee.email).like(term)))
    total = db.execute(select(func.count()).select_from(q.subquery())).scalar() or 0
    apps = db.execute(q.order_by(LeaveApplication.applied_at.desc(), LeaveApplication.id.desc())
                      .offset((page - 1) * limit).limit(limit)).scalars().all()
    counts = dict(db.execute(select(LeaveApplication.status, func.count()).group_by(LeaveApplication.status)).all())
    return envelope(data=svc.app_rows(db, list(apps), user),
                    meta={"page": page, "limit": limit, "total": int(total),
                          "counts": {k: int(v) for k, v in counts.items()}})


def _decide_as_hr(db: Session, user, app_id: int, approve: bool, note: str | None):
    app = _app_or_404(db, app_id)
    msg = svc.decide(db, app, user, "hr", approve, note)
    db.commit()
    return envelope(data=svc.app_rows(db, [app], user)[0], message=msg)


@router.post("/hr/requests/{app_id}/approve")
def hr_approve(app_id: int, body: DecideIn, db: Session = Depends(get_crm_db),
               user: CurrentUser = Depends(HR_WRITE)):
    return _decide_as_hr(db, user, app_id, True, body.note)


@router.post("/hr/requests/{app_id}/reject")
def hr_reject(app_id: int, body: DecideIn, db: Session = Depends(get_crm_db),
              user: CurrentUser = Depends(HR_WRITE)):
    return _decide_as_hr(db, user, app_id, False, body.note)


@router.get("/hr/on-leave")
def hr_on_leave(day: date | None = None, days: int = 14, db: Session = Depends(get_crm_db),
                user: CurrentUser = Depends(HR_READ)):
    day = day or svc._today()
    days = max(1, min(days, 92))
    rows = svc.on_leave(db, day, None, until=day + timedelta(days=days - 1))
    today_rows = [r for r in rows if r["from_date"] <= day.isoformat() <= r["to_date"]]
    return envelope(data=rows, meta={"day": day.isoformat(), "today": len(today_rows)})


@router.get("/hr/history")
def hr_history(year: int | None = None, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(HR_READ)):
    """Everyone's leave of one year, people who have left included — HR, and RMG / GM (or any
    role) given the Leave Applications tab. A Team Lead reads their own people on /team/history."""
    from services.leave_history import history
    rows, meta = history(db, year)
    return envelope(data=rows, meta=meta)


# ------------------------------------------------------------------ HR: policies

class RuleIn(BaseModel):
    leave_type_id: int | None = None
    leave_type_name: str | None = None
    unlimited: bool = False
    credit_frequency: str = "monthly"
    credit_amount: float | None = 0
    max_per_month: float | None = None
    max_balance: float | None = None
    year_end: str = "lapse"
    carry_max: float | None = None
    is_paid: bool = True
    allow_half_day: bool = True
    note: str | None = None


class TargetIn(BaseModel):
    kind: str
    value: str | int | None = ""


class PolicyIn(BaseModel):
    name: str
    description: str | None = None
    targets: list[TargetIn] = Field(default_factory=list)
    is_default: bool = False
    approval_mode: str = "any"
    count_weekends: bool = False
    effective_from: date | None = None
    is_active: bool = True
    rules: list[RuleIn] = Field(default_factory=list)


def _policies_payload(db: Session) -> list[dict]:
    pols = svc.all_policies(db)
    active = [p for p in pols if p.is_active]
    labels = svc.target_labels(db)
    covered: dict[int, int] = {}
    for emp in db.execute(select(Employee).where(Employee.is_active.is_(True))).scalars():
        p = svc.policy_for(db, emp, None, active)
        if p is not None:
            covered[p.id] = covered.get(p.id, 0) + 1
    used = dict(db.execute(select(LeaveApplication.company_policy_id, func.count())
                           .where(LeaveApplication.company_policy_id.is_not(None))
                           .group_by(LeaveApplication.company_policy_id)).all())
    out = []
    for p in pols:
        row = svc.policy_out(db, p, covered=covered.get(p.id, 0), labels=labels)
        row["requests"] = int(used.get(p.id, 0))
        out.append(row)
    return out


@router.get("/hr/policies")
def list_policies(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(HR_READ)):
    return envelope(data=_policies_payload(db))


@router.get("/hr/meta")
def policy_meta(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(HR_READ)):
    designations = [{"id": d.id, "name": d.name} for d in db.execute(select(Designation).order_by(Designation.name)).scalars()]
    departments = [{"id": d.id, "name": d.name} for d in db.execute(select(Department).order_by(Department.name)).scalars()]
    types = [{"id": t.id, "name": t.name} for t in db.execute(select(LeavePolicyType).order_by(LeavePolicyType.name)).scalars()]
    emps = [{"id": e.id, "name": svc.name_of(e), "code": e.employee_code}
            for e in db.execute(select(Employee).where(Employee.is_active.is_(True))
                                .order_by(Employee.first_name)).scalars()]
    return envelope(data={
        "leave_types": types, "designations": designations, "departments": departments, "employees": emps,
        "employment_types": [{"value": "Full_Time", "label": "Full-Time"}, {"value": "Part_Time", "label": "Part-Time"},
                             {"value": "Contract", "label": "Contract / Consultant"}, {"value": "Intern", "label": "Intern"}],
        "target_kinds": [{"value": k, "label": rules.TARGET_LABELS[k]} for k in rules.TARGET_KINDS],
        "credit_frequencies": list(rules.CREDIT_FREQUENCIES), "year_end_rules": list(rules.YEAR_END_RULES),
        "approval_modes": list(rules.APPROVAL_MODES),
    })


@router.post("/hr/policies")
def create_policy(body: PolicyIn, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(HR_WRITE)):
    p = svc.save_policy(db, user, body.model_dump())
    db.commit()
    return envelope(data=svc.policy_out(db, p, labels=svc.target_labels(db)), message=f"Policy \"{p.name}\" saved")


@router.put("/hr/policies/{policy_id}")
def update_policy(policy_id: int, body: PolicyIn, db: Session = Depends(get_crm_db),
                  user: CurrentUser = Depends(HR_WRITE)):
    p = db.get(CompanyLeavePolicy, policy_id)
    if p is None:
        raise HTTPException(status_code=404, detail="Policy not found")
    svc.save_policy(db, user, body.model_dump(), p)
    db.commit()
    return envelope(data=svc.policy_out(db, p, labels=svc.target_labels(db)), message=f"Policy \"{p.name}\" saved")


@router.delete("/hr/policies/{policy_id}")
def delete_policy(policy_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(HR_WRITE)):
    p = db.get(CompanyLeavePolicy, policy_id)
    if p is None:
        raise HTTPException(status_code=404, detail="Policy not found")
    used = db.execute(select(func.count()).where(LeaveApplication.company_policy_id == policy_id)).scalar() or 0
    if used:
        p.is_active = False
        db.commit()
        return envelope(data={"id": policy_id, "deactivated": True},
                        message="Leave was already taken under this policy — switched off instead of deleted")
    db.delete(p)
    db.commit()
    return envelope(data={"id": policy_id}, message="Policy deleted")


@router.get("/hr/policies/{policy_id}/people")
def policy_people(policy_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(HR_READ)):
    p = db.get(CompanyLeavePolicy, policy_id)
    if p is None:
        raise HTTPException(status_code=404, detail="Policy not found")
    people = svc.covered_employees(db, p)
    desig = {d.id: d.name for d in db.execute(select(Designation)).scalars()}
    return envelope(data=[{"id": e.id, "name": svc.name_of(e), "code": e.employee_code,
                           "designation": desig.get(e.designation_id), "employment_type": e.employment_type}
                          for e in people])


# ------------------------------------------------------------------ HR: balances

@router.get("/hr/balances")
def hr_balances(year: int | None = None, search: str | None = None, policy_id: int | None = None, limit: int = 1000,
                db: Session = Depends(get_crm_db), user: CurrentUser = Depends(HR_READ)):
    """A row a person with a balance card per leave type (`services/leave_profile.py`)."""
    from services.leave_profile import balances
    rows, meta = balances(db, year)
    db.commit()                                   # credits brought up to date
    words = (search or "").lower().split()
    rows = [r for r in rows if all(w in f"{r['name']} {r['code'] or ''}".lower() for w in words)
            and (not policy_id or (r["policy"] or {}).get("id") == policy_id)]
    return envelope(data=rows[:max(1, min(limit, 1000))], meta={**meta, "total": len(rows)})


@router.get("/hr/employees/{employee_id}")
def hr_employee_leave(employee_id: int, year: int | None = None, db: Session = Depends(get_crm_db),
                      user: CurrentUser = Depends(HR_READ)):
    """One person's leave of one year: balances, history, passbook (Balances tab and
    Employees ▸ person ▸ Leave)."""
    emp = db.get(Employee, employee_id)
    if emp is None:
        raise HTTPException(status_code=404, detail="Employee not found")
    from services.leave_profile import person
    data = person(db, emp, year)
    db.commit()                                   # credits brought up to date
    data["project_leave"] = _project_leave(db, emp)
    return envelope(data=data)


class AdjustIn(BaseModel):
    employee_id: int
    leave_type_id: int
    amount: float
    note: str = Field(min_length=5, max_length=255)
    year: int | None = None


@router.post("/hr/balances/adjust")
def adjust(body: AdjustIn, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(HR_WRITE)):
    emp = db.get(Employee, body.employee_id)
    if emp is None:
        raise HTTPException(status_code=404, detail="Employee not found")
    if db.get(LeavePolicyType, body.leave_type_id) is None:
        raise HTTPException(status_code=400, detail="Unknown leave type")
    row = svc.adjust_balance(db, user, emp, body.leave_type_id, body.amount, body.note, body.year)
    db.commit()
    return envelope(data={"balance": float(row.balance or 0)},
                    message=f"Balance changed by {body.amount:+g} day(s)")


@router.post("/hr/credit-now")
def credit_now(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(HR_WRITE)):
    res = svc.run_credit_job(db)
    return envelope(data=res, message=f"{res['credits']} credit(s) for {res['employees']} employee(s)")
