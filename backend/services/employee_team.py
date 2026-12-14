"""My Team — what a reporting manager sees of the people who report to them (27 Nov 2026).

User ask: "if an employee login is the reporting manager of other employees, that
Team Lead / Reporting Manager — the one already set on the Employees tab — sees
all the tracking of those employees here only, can assign them tasks and
monitor every activity."

The team is `employees.reporting_manager_id` — the HR master's own field, set on
the Employees record. A manager sees their DIRECT reports and, below them,
everyone those people manage (`level` 1, 2, …; `TEAM_DEPTH` levels at most), so
a Team Lead sees their leads' people too. Only ACTIVE employees who are not past
their last working day.

What the manager reads is the Bench & Deployed row / person of each report
with the money stripped (`my_workspace.PRIVATE_KEYS` + billing rates — the
manager is not RMG): deployment, skills, tasks, daily activity, resume
completeness, training, the person's own history. What they may DO: assign a
task, change / delete a task they or anyone gave, and read everything. Never
anyone outside the tree (404 — a team is a visibility rule, so existence never
leaks).
"""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date, timedelta

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from models import Employee, EmployeeTask
from services import bench_desk as desk

log = logging.getLogger("karnex.crm.employee_team")

#: How many levels down a manager sees (direct reports = 1).
TEAM_DEPTH = 4
#: Never in a manager's view (the RMG desk's filing + billing rates).
PRIVATE_KEYS = ("group", "suggested_group", "has_login")
RATE_KEYS = ("billing_rate", "billing_unit")


def _active(db: Session, today: date) -> list[Employee]:
    return desk._active_employees(db, today)


def team_ids(db: Session, manager: Employee, today: date | None = None) -> dict[int, int]:
    """employee id → level (1 = reports to the manager directly) for every active
    person under the manager, `TEAM_DEPTH` levels down. One query over the active
    book; cycles are ignored (a person is placed at the first level met)."""
    today = today or desk.today_ist()
    by_manager: dict[int, list[int]] = defaultdict(list)
    for e in _active(db, today):
        if e.reporting_manager_id:
            by_manager[int(e.reporting_manager_id)].append(e.id)
    out: dict[int, int] = {}
    frontier = [manager.id]
    for level in range(1, TEAM_DEPTH + 1):
        nxt: list[int] = []
        for mid in frontier:
            for eid in by_manager.get(mid, []):
                if eid != manager.id and eid not in out:
                    out[eid] = level
                    nxt.append(eid)
        if not nxt:
            break
        frontier = nxt
    return out


def is_manager(db: Session, manager: Employee) -> bool:
    """True when at least one active person reports to them (direct)."""
    today = desk.today_ist()
    return db.execute(
        select(Employee.id).where(Employee.reporting_manager_id == manager.id, Employee.is_active.is_(True),
                                  (Employee.last_working_day.is_(None)) | (Employee.last_working_day >= today))
        .limit(1)).scalar() is not None


def _strip(row: dict) -> dict:
    out = {k: v for k, v in row.items() if k not in PRIVATE_KEYS}
    if "timeline" in out:
        out["timeline"] = [{k: v for k, v in t.items() if k not in RATE_KEYS} for t in out["timeline"]]
    if "current" in out:
        out["current"] = [{k: v for k, v in c.items() if k not in RATE_KEYS} for c in out["current"]]
    return out


def team(db: Session, manager: Employee, *, search: str = "", flag: str = "", today: date | None = None) -> dict:
    """{rows, counts, managers} — the manager's people as Bench & Deployed rows
    (money stripped), each with `level` and who they report to directly."""
    today = today or desk.today_ist()
    levels = team_ids(db, manager, today)
    ids = sorted(levels)
    emps = desk._active_employees(db, today, ids) if ids else []
    rows: list[dict] = []
    if emps:
        dep = desk.deployment_by_employee(db, ids, today)
        assigns = desk._assignments(db, ids)
        dn, pn = desk._designations(db, emps)
        tasks = desk._task_counts(db, ids, today)
        acts = desk._last_activity(db, ids)
        resumes = desk._resumes(db, ids)
        logins = desk.login_ids(db, emps)
        training = desk._training_for(db, ids)
        own = desk._own_projects(db, ids)
        names = {e.id: desk_name(e) for e in emps}
        names[manager.id] = desk_name(manager)
        for e in emps:
            r = _strip(desk._row(e, dep.get(e.id, {}), assigns.get(e.id, []), dn, pn, tasks.get(e.id, {}),
                                 acts.get(e.id), resumes.get(e.id), logins.get(e.id), today, None, own.get(e.id)))
            r["training"] = training.get(e.id)
            r["level"] = levels[e.id]
            r["reports_to_id"] = e.reporting_manager_id
            r["reports_to"] = names.get(e.reporting_manager_id or -1)
            r["has_login"] = e.id in logins       # a manager needs to know who can log at all
            rows.append(r)
    counts = {
        "team": len(rows),
        "direct": sum(1 for r in rows if r["level"] == 1),
        "deployed": sum(1 for r in rows if r["status"] == desk.DEPLOYED),
        "bench": sum(1 for r in rows if r["status"] == desk.BENCH),
        "not_logged_today": sum(1 for r in rows if not r["logged_today"]),
        "tasks_open": sum(r["tasks_open"] for r in rows),
        "tasks_overdue": sum(1 for r in rows if r["tasks_overdue"]),
        "resume_incomplete": sum(1 for r in rows if (r["resume_percent"] or 0) < desk.RESUME_READY_PCT),
        "no_login": sum(1 for r in rows if not r["has_login"]),
    }
    pick = rows
    q = " ".join(str(search or "").lower().split())
    if q:
        pick = [r for r in pick if all(w in " ".join(str(x or "") for x in (
            r["name"], r["employee_code"], r["email"], r["designation"], r["department"], r["work_location"],
            " ".join(r["skills"]), " ".join(c["project"] or "" for c in r["current"]))).lower() for w in q.split())]
    if flag:
        tests = {"not_logged_today": lambda r: not r["logged_today"],
                 "tasks_overdue": lambda r: r["tasks_overdue"] > 0,
                 "resume_incomplete": lambda r: (r["resume_percent"] or 0) < desk.RESUME_READY_PCT,
                 "direct": lambda r: r["level"] == 1,
                 "bench": lambda r: r["status"] == desk.BENCH,
                 "deployed": lambda r: r["status"] == desk.DEPLOYED}
        if flag not in tests:
            raise HTTPException(status_code=400, detail="Unknown filter")
        pick = [r for r in pick if tests[flag](r)]
    pick.sort(key=lambda r: (r["level"], -(r["tasks_overdue"] or 0), r["name"].lower()))
    week = [(today - timedelta(days=i)).isoformat() for i in range(6, -1, -1)]
    return {"rows": pick, "counts": counts, "today": today.isoformat(), "week": week,
            "manager": {"id": manager.id, "name": desk_name(manager)}}


def desk_name(e: Employee) -> str:
    return " ".join(x for x in (e.first_name, e.last_name) if x) or f"Employee #{e.id}"


def member(db: Session, manager: Employee, employee_id: int) -> Employee:
    """The report, or 404 — never anyone outside the manager's tree."""
    if employee_id not in team_ids(db, manager):
        raise HTTPException(status_code=404, detail="That person is not on your team")
    return desk._employee(db, employee_id)


def login_email(db: Session, emp: Employee) -> str | None:
    """The report's own login mailbox (their Employees record → registration_data),
    so their reports are found by the same emails as on their own My AI reports
    page. Never raises."""
    if not getattr(emp, "user_id", None):
        return None
    try:
        import sqlalchemy as sa
        with db.begin_nested():
            row = db.execute(sa.text("SELECT email FROM registration_data WHERE id = :i"),
                             {"i": emp.user_id}).first()
        return (row[0] or None) if row else None
    except Exception:  # noqa: BLE001
        log.warning("my team: login email lookup failed for employee %s", emp.id, exc_info=True)
        return None


def member_detail(db: Session, manager: Employee, employee_id: int) -> dict:
    """The Bench person page's data for one report, money stripped, plus the
    person's own history entries and a 7-day log grid."""
    from services import employee_career
    emp = member(db, manager, employee_id)
    today = desk.today_ist()
    p = _strip(desk.person(db, emp.id, today))
    p["level"] = team_ids(db, manager, today).get(emp.id)
    boss = db.get(Employee, emp.reporting_manager_id) if emp.reporting_manager_id else None
    p["reports_to"] = desk_name(boss) if boss else None
    p["entries"] = employee_career.list_entries(db, emp.id)
    logged = {a["date"] for a in p.get("activity") or []}
    p["week"] = [{"date": (today - timedelta(days=i)).isoformat(),
                  "logged": (today - timedelta(days=i)).isoformat() in logged,
                  "weekend": (today - timedelta(days=i)).weekday() >= 5}
                 for i in range(6, -1, -1)]
    return p


def assign_task(db: Session, manager: Employee, employee_id: int, user, **kw):
    member(db, manager, employee_id)
    return desk.create_task(db, employee_id, user, **kw)


def change_task(db: Session, manager: Employee, task_id: int, user, **changes):
    t = db.get(EmployeeTask, task_id)
    if t is None or t.employee_id not in team_ids(db, manager):
        raise HTTPException(status_code=404, detail="Task not found")
    return desk.update_task(db, task_id, user, **changes)


def remove_task(db: Session, manager: Employee, task_id: int) -> None:
    t = db.get(EmployeeTask, task_id)
    if t is None or t.employee_id not in team_ids(db, manager):
        raise HTTPException(status_code=404, detail="Task not found")
    desk.delete_task(db, task_id)
