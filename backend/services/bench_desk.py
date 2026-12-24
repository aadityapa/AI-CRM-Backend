"""Bench & Deployed — RMG / GM / CEO track every person with their whole history (23 Nov 2026).

User ask: "RMG & GM track bench people with all their previous history; one tab
with two tabs, Bench & Deployed; each person's history, resume, skills and the
daily tasks RMG gives; every employee logs in to add their daily activity and
prepare their resume; RMG, GM and CEO see all details".

Who is on the bench is NOT stored: it is `project_closure.deployment_by_employee`
(no live assignment today = Bench) — the same rule the Employees list, the CEO
People tab and HR's desk use, so the screens can never disagree.

* `people(db, view, …)`   — the Bench or Deployed list, one row per ACTIVE
                            employee (not past their last working day), with
                            bench since / days, current projects, skills, the
                            resume's completeness, open / overdue tasks and
                            the latest daily activity. Batched (≈ 8 queries).
* `person(db, id)`        — one person: everything above + every assignment,
                            the bench periods between them (`bench_periods`,
                            PURE), education, previous companies, tasks and the
                            last 60 days of activity.
* tasks                   — `create_task` / `update_task` / `delete_task`
                            (RMG / GM) and `employee_update_task` (the person
                            moves it Open → In progress → Done with a note).
* daily activity          — `save_activity` (one entry per person per day,
                            today or up to `ACTIVITY_BACK_DAYS` back, never the
                            future) and `activity_for`.

* groups (24 Nov 2026)    — RMG / GM file a person under a `BenchGroup`
                            ("Management & leadership", "Internal staff", …).
                            A group that does not count as bench takes its
                            members OFF the Bench tab and onto Groups; nobody
                            is deleted, "Put back on bench" undoes it.
                            `suggest_group_key` (PURE) proposes management /
                            internal staff from the designation + department.

Callers commit. Notifications are best-effort in a savepoint.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from models import (
    BenchGroup, BenchGroupMember, Customer, Department, Designation, Employee, EmployeeDailyActivity,
    EmployeeEducation, EmployeeExperienceDetail, EmployeeResume, EmployeeTask, Project, ProjectEmployee,
)
from services import employee_resume
from services.project_closure import BENCH, DEPLOYED, deployment_by_employee

log = logging.getLogger("karnex.crm.bench")

VIEWS = ("bench", "deployed", "groups")
GROUP_COLORS = ("slate", "purple", "sky", "rose", "amber", "emerald", "teal", "indigo", "orange", "pink")
#: The groups migration 0158 seeds (key → name, …); `ensure_seeded` re-creates
#: them on a database that has none (tests, a fresh box).
SEEDED_GROUPS = (
    ("management", "Management & leadership",
     "Directors, CXOs and managers — not part of the billable bench.", "purple", False, 10),
    ("internal", "Internal staff",
     "HR, Finance, Admin, TA and other internal roles — not deployed at customers.", "sky", False, 20),
    ("not_deployable", "Not deployable now",
     "On long leave, serving notice or otherwise not available to deploy.", "rose", False, 30),
    ("trainees", "Trainees / upskilling",
     "Still on the bench, but learning before the first deployment.", "amber", True, 40),
)
MAX_MOVE = 500
TASK_STATUSES = ("Open", "In_Progress", "Done", "Cancelled")
EMPLOYEE_STATUSES = ("Open", "In_Progress", "Done")     # the person cannot cancel a task
PRIORITIES = ("High", "Medium", "Low")
ACTIVITY_BACK_DAYS = 7
ACTIVITY_DAYS_SHOWN = 60
SUMMARY_MIN = 10
RESUME_READY_PCT = 100
#: bench-days buckets for the filter: key → (min, max)
BENCH_BUCKETS = {"0_15": (0, 15), "16_30": (16, 30), "31_60": (31, 60), "60_plus": (61, None)}


def today_ist() -> date:
    try:
        from services.ist import now_ist
        return now_ist().date()
    except Exception:  # noqa: BLE001
        return date.today()


# ------------------------------------------------------------------ pure

def karnex_start(emp) -> date | None:
    """The day the person started with Karnex: the earlier of the trainee
    joined date (trainees, 0175) and the full-time date of joining. Bench is
    counted from here (9 Dec 2026)."""
    dates = [d for d in (getattr(emp, "trainee_joined_date", None), emp.date_of_joining) if d]
    return min(dates) if dates else None


def bench_periods(joined: date | None, assignments: list[tuple[date | None, date | None]],
                  today: date) -> list[dict]:
    """The stretches with NO assignment, oldest first: {start, end (None = still
    on the bench), days}. Assignments are (start, end); a missing start counts
    from joining, a missing end runs on. A person never placed has one period
    from joining. PURE."""
    spans = []
    for s, e in assignments:
        s = s or joined
        if s is None:
            continue
        spans.append((s, e))
    spans.sort(key=lambda x: x[0])
    merged: list[list] = []
    for s, e in spans:
        if merged and (merged[-1][1] is None or s <= merged[-1][1] + timedelta(days=1)):
            if merged[-1][1] is not None and (e is None or e > merged[-1][1]):
                merged[-1][1] = e
            continue
        merged.append([s, e])
    out: list[dict] = []
    cursor = joined
    for s, e in merged:
        if cursor is not None and s > cursor:
            end = s - timedelta(days=1)
            out.append({"start": cursor, "end": end, "days": (end - cursor).days + 1})
        if e is None:
            cursor = None
            break
        # Never move the cursor back before joining (a project that ended before
        # Karnex — e.g. one the person recorded themselves — must not open a
        # "bench" period before they joined).
        nxt = e + timedelta(days=1)
        cursor = nxt if cursor is None or nxt > cursor else cursor
    if cursor is not None and cursor <= today:
        out.append({"start": cursor, "end": None, "days": (today - cursor).days + 1})
    elif not merged and joined and joined <= today:
        out = [{"start": joined, "end": None, "days": (today - joined).days + 1}]
    return out


def bench_bucket(days: int | None) -> str | None:
    if days is None:
        return None
    for key, (lo, hi) in BENCH_BUCKETS.items():
        if days >= lo and (hi is None or days <= hi):
            return key
    return None


import re as _re

_MGMT = _re.compile(
    r"\b(ceo|cto|cfo|coo|cxo|chro|cio|founder|co-founder|chairman|president|vice president|vp|director|"
    r"chief (executive|technology|technical|financial|finance|operating|operations|people|business|revenue|"
    r"marketing|information|human)[a-z ]*officer|head of|general manager|business head|delivery head|"
    r"practice head|managing partner|partner)\b")
_INTERNAL = _re.compile(
    r"\b(hr|human resources?|people (ops|operations)|talent acquisition|recruit(er|ment|ing)|payroll|"
    r"finance|account(s|ant|ing)|admin|administration|office (manager|assistant|admin)|front office|"
    r"receptionist|legal|compliance|it support|facilities|operations executive|business development|"
    r"bde|sales executive|marketing)\b")


def suggest_group_key(designation: str | None, department: str | None) -> str | None:
    """Which seeded group a person most likely belongs to — "management",
    "internal" or None (a billable engineer). Department wins over designation
    for internal staff (an "Engineer" in the HR department is HR). A hint
    only: RMG / GM confirm it. PURE."""
    des = " ".join(str(designation or "").lower().replace("&", " ").split())
    dep = " ".join(str(department or "").lower().replace("&", " ").split())
    if _MGMT.search(des) or dep in ("management", "leadership", "board"):
        return "management"
    if (dep and _INTERNAL.search(dep)) or _INTERNAL.search(des):
        return "internal"
    return None


def _name(emp) -> str:
    return " ".join(x for x in (emp.first_name, emp.middle_name, emp.last_name) if x) or emp.email


def _iso(v):
    return v.isoformat() if v else None


def _by(user) -> str | None:
    return getattr(user, "full_name", None) or getattr(user, "username", None)


# ------------------------------------------------------------------ loaders

def _active_employees(db: Session, today: date, ids: list[int] | None = None) -> list[Employee]:
    stmt = select(Employee).where(Employee.is_active.is_(True),
                                  (Employee.last_working_day.is_(None)) | (Employee.last_working_day >= today))
    if ids is not None:
        stmt = stmt.where(Employee.id.in_(ids or [-1]))
    return list(db.execute(stmt.order_by(Employee.first_name, Employee.id)).scalars().all())


def _assignments(db: Session, ids: list[int]) -> dict[int, list[dict]]:
    out: dict[int, list[dict]] = defaultdict(list)
    if not ids:
        return out
    rows = db.execute(
        select(ProjectEmployee, Project.name, Project.end_date, Customer.name)
        .join(Project, Project.id == ProjectEmployee.project_id)
        .outerjoin(Customer, Customer.id == Project.customer_id)
        .where(ProjectEmployee.employee_id.in_(ids))
        .order_by(ProjectEmployee.onboarding_date.desc().nullslast(), ProjectEmployee.id.desc())
    ).all()
    for pe, pname, pend, cname in rows:
        end = pe.exit_date
        if pend and (end is None or pend < end):
            end = pend
        if end is None and (pe.is_exit or not pe.is_active):
            # Exited / switched off with no date on record: it is over — end it
            # at its planned release, else the day it started (never "running").
            end = pe.release_date or pe.onboarding_date or pe.billing_date
        out[pe.employee_id].append({
            "pe_id": pe.id, "project_id": pe.project_id, "project": pname, "customer": cname,
            "role": pe.role_title, "start": pe.onboarding_date or pe.billing_date, "end": end,
            "release_date": pe.release_date, "billing_rate": float(pe.billing_rate or 0),
            "billing_unit": getattr(pe.billing_unit, "value", pe.billing_unit),
            "exited": bool(pe.is_exit), "active": bool(pe.is_active),
            "exit_date": pe.exit_date,   # as recorded (RMG Productivity's "today" rule)
        })
    return out


def _own_projects(db: Session, ids: list[int]) -> dict[int, list[dict]]:
    """28 Nov 2026 — the projects the person recorded themselves in My Workspace ▸
    My history (`employee_career_entries`, kind "project", with a start date).

    Reported: Avinash added "Harman_Project, Apr 2021 – Dec 2025" and still read
    "5.6 years on the bench" — the bench was worked out from Karnex project
    assignments only. These entries now count as time NOT on the bench (they
    are shown as "Recorded by <name>" so RMG can tell them from Karnex
    assignments). A running one ("I am still on this") has no end. Jobs,
    education and certificates never count. Savepointed: a DB before 0165
    has no table and simply reads as none."""
    out: dict[int, list[dict]] = defaultdict(list)
    if not ids:
        return out
    try:
        from models.employee_portal import EmployeeCareerEntry as E
        with db.begin_nested():
            rows = db.execute(select(E).where(E.employee_id.in_(ids), E.kind == "project",
                                              E.start_date.is_not(None))
                              .order_by(E.start_date.desc(), E.id.desc())).scalars().all()
    except Exception:  # noqa: BLE001
        log.debug("own project entries unavailable", exc_info=True)
        return out
    for r in rows:
        end = None if r.is_current else (r.end_date or r.start_date)
        out[r.employee_id].append({
            "entry_id": r.id, "title": r.title, "organisation": r.organisation, "role": r.role,
            "location": r.location, "start": r.start_date, "end": end, "current": bool(r.is_current),
            "skills": [s for s in (r.skills or []) if isinstance(s, str)],
            "added_by": r.added_by_name,
        })
    return out


def own_spans(own: list[dict] | None) -> list[tuple[date | None, date | None]]:
    return [(o["start"], o["end"]) for o in (own or [])]


def _designations(db: Session, emps: list[Employee]) -> tuple[dict, dict]:
    dids = {e.designation_id for e in emps if e.designation_id}
    deps = {e.department_id for e in emps if e.department_id}
    dn = dict(db.execute(select(Designation.id, Designation.name).where(Designation.id.in_(dids or [-1]))).all())
    pn = dict(db.execute(select(Department.id, Department.name).where(Department.id.in_(deps or [-1]))).all())
    return dn, pn


def _task_counts(db: Session, ids: list[int], today: date) -> dict[int, dict]:
    out = {i: {"open": 0, "overdue": 0} for i in ids}
    if not ids:
        return out
    for eid, due, n in db.execute(
            select(EmployeeTask.employee_id, EmployeeTask.due_date, func.count())
            .where(EmployeeTask.employee_id.in_(ids), EmployeeTask.status.in_(("Open", "In_Progress")))
            .group_by(EmployeeTask.employee_id, EmployeeTask.due_date)).all():
        out[eid]["open"] += n
        if due and due < today:
            out[eid]["overdue"] += n
    return out


def _last_activity(db: Session, ids: list[int]) -> dict[int, date]:
    if not ids:
        return {}
    return dict(db.execute(select(EmployeeDailyActivity.employee_id, func.max(EmployeeDailyActivity.activity_date))
                           .where(EmployeeDailyActivity.employee_id.in_(ids))
                           .group_by(EmployeeDailyActivity.employee_id)).all())


def _resumes(db: Session, ids: list[int]) -> dict[int, dict]:
    out = {}
    if not ids:
        return out
    for eid, data, upd in db.execute(select(EmployeeResume.employee_id, EmployeeResume.data, EmployeeResume.updated_at)
                                     .where(EmployeeResume.employee_id.in_(ids))).all():
        c = employee_resume.completeness(data or {})
        out[eid] = {"percent": c["percent"], "missing": c["missing"], "updated_at": _iso(upd)}
    return out


def ensure_seeded(db: Session) -> None:
    """Create the four seeded groups when the table has none (a fresh box or a
    test database). Never raises."""
    try:
        with db.begin_nested():
            if db.execute(select(func.count(BenchGroup.id))).scalar():
                return
            now = datetime.now(timezone.utc)
            for key, name, desc, color, counts, order in SEEDED_GROUPS:
                db.add(BenchGroup(key=key, name=name, description=desc, color=color, counts_as_bench=counts,
                                  sort_order=order, created_by_name="System", created_at=now, updated_at=now))
            db.flush()
    except Exception:  # noqa: BLE001
        log.debug("bench group seed skipped", exc_info=True)


def group_out(g: BenchGroup, members: int = 0) -> dict:
    return {"id": g.id, "key": g.key, "name": g.name, "description": g.description, "color": g.color,
            "counts_as_bench": bool(g.counts_as_bench), "sort_order": g.sort_order, "members": members,
            "system": bool(g.key), "created_by_name": g.created_by_name}


def groups_list(db: Session) -> list[dict]:
    ensure_seeded(db)
    counts = dict(db.execute(select(BenchGroupMember.group_id, func.count())
                             .group_by(BenchGroupMember.group_id)).all())
    rows = db.execute(select(BenchGroup).order_by(BenchGroup.sort_order, BenchGroup.name)).scalars().all()
    return [group_out(g, int(counts.get(g.id, 0))) for g in rows]


def memberships(db: Session, ids: list[int]) -> dict[int, dict]:
    """employee id → {id, name, color, counts_as_bench, note, set_by_name, set_at}. One query."""
    if not ids:
        return {}
    out = {}
    for m, g in db.execute(select(BenchGroupMember, BenchGroup).join(BenchGroup, BenchGroup.id == BenchGroupMember.group_id)
                           .where(BenchGroupMember.employee_id.in_(ids))).all():
        out[m.employee_id] = {"id": g.id, "key": g.key, "name": g.name, "color": g.color,
                              "counts_as_bench": bool(g.counts_as_bench), "note": m.note,
                              "set_by_name": m.set_by_name, "set_at": _iso(m.set_at)}
    return out


def bench_suggestions(db: Session, today: date | None = None, cap: int = 100) -> list[dict]:
    """Active people on the bench, in no group, whose designation / department
    reads like management or internal staff (`suggest_group_key`) — what keeps
    the Employees list's "On the bench" count high until someone files them
    (26 Nov 2026). [{id, name, designation, department, suggested_group}]."""
    today = today or today_ist()
    emps = _active_employees(db, today)
    if not emps:
        return []
    ids = [e.id for e in emps]
    dep = deployment_by_employee(db, ids, today)
    grouped = set(db.execute(select(BenchGroupMember.employee_id)
                             .where(BenchGroupMember.employee_id.in_(ids))).scalars().all())
    dn, pn = _designations(db, emps)
    out = []
    for e in emps:
        if e.id in grouped or dep.get(e.id, {}).get("status", BENCH) != BENCH:
            continue
        des, dpt = dn.get(e.designation_id), pn.get(e.department_id)
        key = suggest_group_key(des, dpt)
        if key:
            out.append({"id": e.id, "name": _name(e), "designation": des, "department": dpt,
                        "suggested_group": key, "bench_days": None})
    out.sort(key=lambda r: r["name"].lower())
    return out[:cap]


def _clean_group(name, color) -> None:
    if name is not None and len(str(name).strip()) < 3:
        raise HTTPException(status_code=400, detail="Give the group a name (3 characters or more)")
    if color is not None and color not in GROUP_COLORS:
        raise HTTPException(status_code=400, detail=f"Colour must be one of {', '.join(GROUP_COLORS)}")


def _name_taken(db: Session, name: str, skip_id: int | None = None) -> bool:
    stmt = select(BenchGroup.id).where(func.lower(BenchGroup.name) == name.strip().lower())
    if skip_id:
        stmt = stmt.where(BenchGroup.id != skip_id)
    return db.execute(stmt).first() is not None


def create_group(db: Session, user, *, name: str, description: str | None = None, color: str = "slate",
                 counts_as_bench: bool = False) -> BenchGroup:
    _clean_group(name, color)
    if _name_taken(db, name):
        raise HTTPException(status_code=409, detail=f"A group called “{name.strip()}” already exists")
    now = datetime.now(timezone.utc)
    top = db.execute(select(func.max(BenchGroup.sort_order))).scalar() or 0
    g = BenchGroup(name=name.strip()[:80], description=(description or "").strip()[:300] or None, color=color,
                   counts_as_bench=bool(counts_as_bench), sort_order=int(top) + 10,
                   created_by=getattr(user, "id", None), created_by_name=_by(user), created_at=now, updated_at=now)
    db.add(g)
    db.flush()
    return g


def update_group(db: Session, group_id: int, **changes) -> BenchGroup:
    g = db.get(BenchGroup, group_id)
    if g is None:
        raise HTTPException(status_code=404, detail="Group not found")
    _clean_group(changes.get("name"), changes.get("color"))
    if changes.get("name") and _name_taken(db, changes["name"], g.id):
        raise HTTPException(status_code=409, detail=f"A group called “{changes['name'].strip()}” already exists")
    for k in ("name", "description", "color", "counts_as_bench"):
        if k in changes and changes[k] is not None:
            v = changes[k]
            setattr(g, k, v.strip() if isinstance(v, str) else v)
    if "description" in changes and not (changes["description"] or "").strip():
        g.description = None
    g.updated_at = datetime.now(timezone.utc)
    return g


def delete_group(db: Session, group_id: int) -> int:
    """Delete a group; its members go back to the bench pool. Returns how many."""
    g = db.get(BenchGroup, group_id)
    if g is None:
        raise HTTPException(status_code=404, detail="Group not found")
    n = db.execute(select(func.count()).select_from(BenchGroupMember)
                   .where(BenchGroupMember.group_id == g.id)).scalar() or 0
    db.execute(sa.delete(BenchGroupMember).where(BenchGroupMember.group_id == g.id))
    db.delete(g)
    db.flush()
    return int(n)


def move_people(db: Session, employee_ids: list[int], group_id: int | None, user, note: str | None = None) -> dict:
    """File people under a group (`group_id`) or put them back on the bench pool
    (None). Unknown / inactive people are skipped and named. Caller commits."""
    ids = list(dict.fromkeys(int(i) for i in (employee_ids or [])))[:MAX_MOVE]
    if not ids:
        raise HTTPException(status_code=400, detail="Pick at least one person")
    g = None
    if group_id is not None:
        g = db.get(BenchGroup, group_id)
        if g is None:
            raise HTTPException(status_code=404, detail="Group not found")
    found = {e.id: e for e in db.execute(select(Employee).where(Employee.id.in_(ids))).scalars().all()}
    current = {m.employee_id: m for m in db.execute(select(BenchGroupMember)
                                                    .where(BenchGroupMember.employee_id.in_(ids))).scalars().all()}
    now = datetime.now(timezone.utc)
    moved, skipped = 0, []
    for eid in ids:
        if eid not in found:
            skipped.append(eid)
            continue
        m = current.get(eid)
        if g is None:
            if m is not None:
                db.delete(m)
                moved += 1
            continue
        if m is None:
            m = BenchGroupMember(employee_id=eid, group_id=g.id)
            db.add(m)
        m.group_id = g.id
        m.note = (note or "").strip()[:500] or None
        m.set_by, m.set_by_name, m.set_at = getattr(user, "id", None), _by(user), now
        moved += 1
    db.flush()
    where = g.name if g else "the bench pool"
    return {"moved": moved, "skipped": skipped, "group": group_out(g) if g else None,
            "message": f"{moved} {'person' if moved == 1 else 'people'} moved to {where}"
                       + (f" · {len(skipped)} not found" if skipped else "")}


def login_ids(db: Session, emps: list[Employee]) -> dict[int, int]:
    """employee id → the login that IS them (`user_id`, else the official
    mailbox in `registration_data`). One query. Never raises."""
    out = {e.id: int(e.user_id) for e in emps if e.user_id}
    by_mail = {str(e.email or "").strip().lower(): e.id for e in emps if not e.user_id and e.email}
    if not by_mail:
        return out
    try:
        with db.begin_nested():
            rows = db.execute(sa.text("SELECT id, lower(email) FROM registration_data WHERE lower(email) IN :m")
                              .bindparams(sa.bindparam("m", expanding=True)), {"m": list(by_mail)}).all()
        for uid, mail in rows:
            if mail in by_mail:
                out.setdefault(by_mail[mail], int(uid))
    except Exception:  # noqa: BLE001
        log.debug("login lookup failed", exc_info=True)
    return out


# ------------------------------------------------------------------ rows

def _row(emp: Employee, dep: dict, assigns: list[dict], dn: dict, pn: dict, tasks: dict,
         last_act: date | None, resume: dict | None, login: int | None, today: date,
         group: dict | None = None, own: list[dict] | None = None) -> dict:
    own = own or []
    periods = bench_periods(karnex_start(emp),
                            [(a["start"], a["end"]) for a in assigns] + own_spans(own), today)
    current = periods[-1] if periods and periods[-1]["end"] is None else None
    on_bench = dep.get("status") == BENCH
    # The bench runs from the end of the last project — Karnex's or one the
    # person recorded (28 Nov 2026); a running recorded project = not on the bench.
    bench_since = current["start"] if (on_bench and current) else None
    bench_days = (today - bench_since).days + 1 if bench_since else None
    live = [a for a in assigns if a["active"] and not a["exited"] and (a["end"] is None or a["end"] >= today)]
    last = next((a for a in assigns if a["end"] and a["end"] < today), None)
    own_live = [o for o in own if o["end"] is None or o["end"] >= today]
    own_last = max((o for o in own if o["end"] and o["end"] < today), key=lambda o: o["end"], default=None)
    return {
        "id": emp.id, "name": _name(emp), "employee_code": emp.employee_code,
        "email": emp.email, "phone": emp.phone,
        "designation": dn.get(emp.designation_id) or emp.role_title,
        "department": pn.get(emp.department_id),
        "experience_years": float(emp.experience_years) if emp.experience_years is not None else None,
        "skills": [s for s in (emp.skills or []) if isinstance(s, str)],
        "work_location": emp.work_location, "date_of_joining": _iso(emp.date_of_joining),
        "trainee_joined_date": _iso(getattr(emp, "trainee_joined_date", None)),
        "karnex_start": _iso(karnex_start(emp)),
        "employment_type": emp.employment_type, "profile_type": getattr(emp.profile_type, "value", emp.profile_type),
        "status": DEPLOYED if not on_bench else BENCH,
        "bench_since": _iso(bench_since), "bench_days": bench_days, "bench_bucket": bench_bucket(bench_days),
        "bench_spells": len(periods), "total_bench_days": sum(p["days"] for p in periods),
        "projects_count": len({a["project_id"] for a in assigns}),
        "current": [{"project_id": a["project_id"], "project": a["project"], "customer": a["customer"],
                     "since": _iso(a["start"]), "release_date": _iso(a["release_date"]), "role": a["role"]}
                    for a in live],
        "last_project": ({"project_id": last["project_id"], "project": last["project"], "customer": last["customer"],
                          "ended": _iso(last["end"])} if last else None),
        # 28 Nov 2026: projects the person recorded themselves (My history).
        "own_projects_count": len(own),
        "own_current": [{"entry_id": o["entry_id"], "project": o["title"], "customer": o["organisation"],
                         "since": _iso(o["start"]), "until": _iso(o["end"])} for o in own_live],
        "own_last_project": ({"entry_id": own_last["entry_id"], "project": own_last["title"],
                              "customer": own_last["organisation"], "ended": _iso(own_last["end"])}
                             if own_last else None),
        "tasks_open": tasks.get("open", 0), "tasks_overdue": tasks.get("overdue", 0),
        "last_activity": _iso(last_act), "logged_today": bool(last_act and last_act >= today),
        "resume_percent": resume["percent"] if resume else None,
        "resume_missing": resume["missing"] if resume else None,
        "resume_updated_at": resume["updated_at"] if resume else None,
        "cv_url": emp.cv_url, "has_login": bool(login),
        "group": group,
        "suggested_group": None if group else suggest_group_key(
            dn.get(emp.designation_id) or emp.role_title, pn.get(emp.department_id)),
    }


def _in_pool(r: dict) -> bool:
    """On the Bench tab: on the bench and not filed under a group that leaves the pool."""
    return r["status"] == BENCH and (r["group"] is None or r["group"]["counts_as_bench"])


def people(db: Session, view: str = "bench", *, search: str = "", skill: str = "", bucket: str = "",
           flag: str = "", group_id: int | None = None, today: date | None = None) -> dict:
    """{rows, counts, groups, suggestions} for the Bench, Deployed or Groups
    list. Filters run in Python over the active book (hundreds of people),
    counts over everyone. Bench = on the bench and not in a group that leaves
    the pool; Groups = everyone filed under a group (`group_id` narrows)."""
    if view not in VIEWS:
        raise HTTPException(status_code=400, detail=f"view must be one of {', '.join(VIEWS)}")
    today = today or today_ist()
    emps = _active_employees(db, today)
    ids = [e.id for e in emps]
    dep = deployment_by_employee(db, ids, today)
    assigns = _assignments(db, ids)
    dn, pn = _designations(db, emps)
    tasks = _task_counts(db, ids, today)
    acts = _last_activity(db, ids)
    resumes = _resumes(db, ids)
    logins = login_ids(db, emps)
    groups = memberships(db, ids)
    own = _own_projects(db, ids)
    rows = [_row(e, dep.get(e.id, {}), assigns.get(e.id, []), dn, pn, tasks.get(e.id, {}), acts.get(e.id),
                 resumes.get(e.id), logins.get(e.id), today, groups.get(e.id), own.get(e.id)) for e in emps]
    training = _training_for(db, ids)
    for r in rows:
        r["training"] = training.get(r["id"])
    bench = [r for r in rows if _in_pool(r)]
    deployed = [r for r in rows if r["status"] == DEPLOYED]
    grouped = [r for r in rows if r["group"] is not None]
    suggestions = [{"id": r["id"], "name": r["name"], "designation": r["designation"],
                    "department": r["department"], "suggested_group": r["suggested_group"],
                    "bench_days": r["bench_days"]}
                   for r in bench if r["group"] is None and r["suggested_group"]]
    counts = {
        "bench": len(bench), "deployed": len(deployed), "grouped": len(grouped),
        "out_of_pool": sum(1 for r in grouped if r["status"] == BENCH and not r["group"]["counts_as_bench"]),
        "suggested": len(suggestions),
        "bench_not_logged_today": sum(1 for r in bench if not r["logged_today"]),
        "resume_incomplete": sum(1 for r in rows if (r["resume_percent"] or 0) < RESUME_READY_PCT),
        "tasks_overdue": sum(1 for r in rows if r["tasks_overdue"]),
        "no_login": sum(1 for r in rows if not r["has_login"]),
        "bench_over_30": sum(1 for r in bench if (r["bench_days"] or 0) > 30),
    }
    pick = bench if view == "bench" else deployed if view == "deployed" else grouped
    if view == "groups" and group_id:
        pick = [r for r in pick if r["group"]["id"] == group_id]
    q = " ".join(str(search or "").lower().split())
    if q:
        pick = [r for r in pick if all(w in " ".join(str(x or "") for x in (
            r["name"], r["employee_code"], r["email"], r["designation"], r["department"], r["work_location"],
            " ".join(r["skills"]), " ".join(c["project"] or "" for c in r["current"]),
            " ".join(c["customer"] or "" for c in r["current"]))).lower() for w in q.split())]
    if skill:
        s = skill.strip().lower()
        pick = [r for r in pick if any(s == k.strip().lower() or s in k.strip().lower() for k in r["skills"])]
    if bucket:
        if bucket not in BENCH_BUCKETS:
            raise HTTPException(status_code=400, detail="Unknown bench-days bucket")
        pick = [r for r in pick if r["bench_bucket"] == bucket]
    if flag:
        tests = {"not_logged_today": lambda r: not r["logged_today"],
                 "resume_incomplete": lambda r: (r["resume_percent"] or 0) < RESUME_READY_PCT,
                 "tasks_overdue": lambda r: r["tasks_overdue"] > 0,
                 "no_login": lambda r: not r["has_login"],
                 "releasing_30": lambda r: any(c["release_date"] and c["release_date"] <= _iso(today + timedelta(days=30))
                                               for c in r["current"])}
        if flag not in tests:
            raise HTTPException(status_code=400, detail="Unknown filter")
        pick = [r for r in pick if tests[flag](r)]
    if view == "bench":
        pick.sort(key=lambda r: (-(r["bench_days"] or 0), r["name"].lower()))
    elif view == "groups":
        pick.sort(key=lambda r: (r["group"]["name"].lower(), r["name"].lower()))
    else:
        pick.sort(key=lambda r: (min((c["release_date"] or "9999") for c in r["current"]) if r["current"] else "9999",
                                 r["name"].lower()))
    source = bench if view == "bench" else deployed if view == "deployed" else grouped
    skills = sorted({k for r in source for k in r["skills"]}, key=str.lower)
    return {"rows": pick, "counts": counts, "skills": skills, "today": _iso(today),
            "groups": groups_list(db), "suggestions": suggestions[:100]}


def _employee(db: Session, employee_id: int) -> Employee:
    emp = db.get(Employee, employee_id)
    if emp is None:
        raise HTTPException(status_code=404, detail="Employee not found")
    return emp


def person(db: Session, employee_id: int, today: date | None = None) -> dict:
    """Everything about one person for the detail page."""
    today = today or today_ist()
    emp = _employee(db, employee_id)
    dep = deployment_by_employee(db, [emp.id], today)
    assigns = _assignments(db, [emp.id]).get(emp.id, [])
    dn, pn = _designations(db, [emp])
    own = _own_projects(db, [emp.id]).get(emp.id, [])
    row = _row(emp, dep.get(emp.id, {}), assigns, dn, pn, _task_counts(db, [emp.id], today).get(emp.id, {}),
               _last_activity(db, [emp.id]).get(emp.id), _resumes(db, [emp.id]).get(emp.id),
               login_ids(db, [emp]).get(emp.id), today, memberships(db, [emp.id]).get(emp.id), own)
    periods = bench_periods(karnex_start(emp),
                            [(a["start"], a["end"]) for a in assigns] + own_spans(own), today)
    timeline = [{"kind": "project", "start": _iso(a["start"]), "end": _iso(a["end"]),
                 "project_id": a["project_id"], "project": a["project"], "customer": a["customer"],
                 "role": a["role"], "release_date": _iso(a["release_date"]),
                 "billing_rate": a["billing_rate"], "billing_unit": a["billing_unit"],
                 "days": ((a["end"] or today) - a["start"]).days + 1 if a["start"] else None,
                 "live": a["active"] and not a["exited"] and (a["end"] is None or a["end"] >= today)}
                for a in assigns]
    joined = karnex_start(emp)
    timeline += [{"kind": "own_project", "start": _iso(o["start"]), "end": _iso(o["end"]),
                  "entry_id": o["entry_id"], "project": o["title"], "customer": o["organisation"],
                  "role": o["role"], "location": o["location"], "skills": o["skills"],
                  "recorded_by": o["added_by"],
                  # before joining Karnex = earlier experience, not Karnex time
                  "before_karnex": bool(joined and o["end"] and o["end"] < joined),
                  "days": ((o["end"] or today) - o["start"]).days + 1,
                  "live": o["end"] is None or o["end"] >= today}
                 for o in own]
    timeline += [{"kind": "bench", "start": _iso(p["start"]), "end": _iso(p["end"]), "days": p["days"]}
                 for p in periods]
    timeline.sort(key=lambda t: t["start"] or "", reverse=True)
    education = db.execute(select(EmployeeEducation).where(EmployeeEducation.employee_id == emp.id)
                           .order_by(EmployeeEducation.end_date.desc().nullslast())).scalars().all()
    experience = db.execute(select(EmployeeExperienceDetail).where(EmployeeExperienceDetail.employee_id == emp.id)
                            .order_by(EmployeeExperienceDetail.date_of_joining.desc().nullslast())).scalars().all()
    return {
        **row,
        "timeline": timeline,
        "education": [{"course": e.course, "specialization": e.branch_specialization, "university": e.university,
                       "start": _iso(e.start_date), "end": _iso(e.end_date)} for e in education],
        "previous_companies": [{"company": x.company_name, "title": x.job_title, "current": bool(x.currently_working),
                                "from": _iso(x.date_of_joining), "to": _iso(x.date_of_relieving)} for x in experience],
        "tasks": tasks_for(db, emp.id),
        "activity": activity_for(db, emp.id, today - timedelta(days=ACTIVITY_DAYS_SHOWN), today),
        "training": _training_for(db, [emp.id]).get(emp.id),
    }


def _training_for(db: Session, ids: list[int]) -> dict[int, dict]:
    try:
        from services.training_plans import plans_by_employee
        return plans_by_employee(db, ids)
    except Exception:  # noqa: BLE001 — training is extra
        return {}


# ------------------------------------------------------------------ tasks

def task_out(t: EmployeeTask, today: date | None = None) -> dict:
    today = today or today_ist()
    return {"id": t.id, "employee_id": t.employee_id, "title": t.title, "details": t.details,
            "priority": t.priority, "due_date": _iso(t.due_date), "status": t.status,
            "progress_note": t.progress_note, "assigned_by_name": t.assigned_by_name,
            "updated_by_name": t.updated_by_name, "created_at": _iso(t.created_at),
            "updated_at": _iso(t.updated_at), "done_at": _iso(t.done_at),
            "overdue": bool(t.due_date and t.due_date < today and t.status in ("Open", "In_Progress")),
            "training_plan_id": getattr(t, "training_plan_id", None), "skill": getattr(t, "skill", None)}


def tasks_for(db: Session, employee_id: int) -> list[dict]:
    order = sa.case((EmployeeTask.status == "In_Progress", 0), (EmployeeTask.status == "Open", 1),
                    (EmployeeTask.status == "Done", 2), else_=3)
    rows = db.execute(select(EmployeeTask).where(EmployeeTask.employee_id == employee_id)
                      .order_by(order, EmployeeTask.due_date.asc().nullslast(), EmployeeTask.id.desc())).scalars().all()
    today = today_ist()
    return [task_out(t, today) for t in rows]


def _clean_task(title, priority, status=None, statuses=TASK_STATUSES) -> None:
    if title is not None and len(str(title).strip()) < 3:
        raise HTTPException(status_code=400, detail="Give the task a title (3 characters or more)")
    if priority is not None and priority not in PRIORITIES:
        raise HTTPException(status_code=400, detail=f"Priority must be one of {', '.join(PRIORITIES)}")
    if status is not None and status not in statuses:
        raise HTTPException(status_code=400, detail=f"Status must be one of {', '.join(statuses)}")


def create_task(db: Session, employee_id: int, user, *, title: str, details: str | None = None,
                priority: str = "Medium", due_date: date | None = None) -> EmployeeTask:
    emp = _employee(db, employee_id)
    _clean_task(title, priority)
    now = datetime.now(timezone.utc)
    t = EmployeeTask(employee_id=emp.id, title=str(title).strip()[:200], details=(details or "").strip() or None,
                     priority=priority, due_date=due_date, status="Open", assigned_by=getattr(user, "id", None),
                     assigned_by_name=_by(user), updated_by_name=_by(user), created_at=now, updated_at=now)
    db.add(t)
    db.flush()
    _tell_employee(db, emp, t, user)
    return t


def update_task(db: Session, task_id: int, user, **changes) -> EmployeeTask:
    t = db.get(EmployeeTask, task_id)
    if t is None:
        raise HTTPException(status_code=404, detail="Task not found")
    _clean_task(changes.get("title"), changes.get("priority"), changes.get("status"))
    for k in ("title", "details", "priority", "due_date", "status", "progress_note"):
        if k in changes:
            setattr(t, k, (changes[k].strip() if isinstance(changes[k], str) else changes[k]) or
                    (None if k in ("details", "progress_note", "due_date") else getattr(t, k)))
    _stamp(t, user)
    return t


def employee_update_task(db: Session, task_id: int, employee_ids: list[int], user, *, status: str | None,
                         progress_note: str | None) -> EmployeeTask:
    t = db.get(EmployeeTask, task_id)
    if t is None or t.employee_id not in employee_ids:
        raise HTTPException(status_code=404, detail="Task not found")
    if t.status == "Cancelled":
        raise HTTPException(status_code=409, detail="RMG cancelled this task")
    _clean_task(None, None, status, EMPLOYEE_STATUSES)
    if status:
        t.status = status
    if progress_note is not None:
        t.progress_note = progress_note.strip()[:4000] or None
    _stamp(t, user)
    return t


def _stamp(t: EmployeeTask, user) -> None:
    now = datetime.now(timezone.utc)
    t.updated_at, t.updated_by_name = now, _by(user)
    if t.status == "Done" and t.done_at is None:
        t.done_at = now
    elif t.status != "Done":
        t.done_at = None


def delete_task(db: Session, task_id: int) -> None:
    t = db.get(EmployeeTask, task_id)
    if t is None:
        raise HTTPException(status_code=404, detail="Task not found")
    db.delete(t)


def _tell_employee(db: Session, emp: Employee, task: EmployeeTask, user) -> None:
    try:
        from services.notify import notify_user
        uid = login_ids(db, [emp]).get(emp.id)
        if not uid or uid == getattr(user, "id", None):
            return
        due = f" · due {task.due_date.strftime('%d %b %Y')}" if task.due_date else ""
        with db.begin_nested():
            notify_user(db, uid, f"New task from {_by(user) or 'RMG'}: {task.title}",
                        f"{task.priority} priority{due}. {task.details or ''}".strip(),
                        "/admin/?view=crm&p=my-workspace&tab=tasks", event="employee.task_assigned",
                        actor=getattr(user, "id", None), dedupe_key=f"emp_task:{task.id}",
                        related_type="employee_task", related_id=task.id)
    except Exception:  # noqa: BLE001 — a notice never undoes the task
        log.warning("task notice failed", exc_info=True)


# ------------------------------------------------------------------ daily activity

def activity_out(a: EmployeeDailyActivity) -> dict:
    return {"id": a.id, "date": _iso(a.activity_date), "hours": float(a.hours) if a.hours is not None else None,
            "summary": a.summary, "task_ids": list(a.task_ids or []), "written_by_name": a.written_by_name,
            "updated_at": _iso(a.updated_at)}


def activity_for(db: Session, employee_id: int, start: date, end: date) -> list[dict]:
    rows = db.execute(select(EmployeeDailyActivity)
                      .where(EmployeeDailyActivity.employee_id == employee_id,
                             EmployeeDailyActivity.activity_date >= start,
                             EmployeeDailyActivity.activity_date <= end)
                      .order_by(EmployeeDailyActivity.activity_date.desc())).scalars().all()
    return [activity_out(a) for a in rows]


def save_activity(db: Session, employee_id: int, user, *, day: date, summary: str, hours: float | None = None,
                  task_ids: list[int] | None = None, today: date | None = None) -> EmployeeDailyActivity:
    """Write (or rewrite) the person's entry for `day`. Caller commits."""
    today = today or today_ist()
    if day > today:
        raise HTTPException(status_code=400, detail="You cannot log a day that has not happened yet")
    if day < today - timedelta(days=ACTIVITY_BACK_DAYS):
        raise HTTPException(status_code=400,
                            detail=f"Entries can be added or changed for the last {ACTIVITY_BACK_DAYS} days only")
    text = str(summary or "").strip()
    if len(text) < SUMMARY_MIN:
        raise HTTPException(status_code=400, detail=f"Say what you did ({SUMMARY_MIN} characters or more)")
    if hours is not None and not (0 <= float(hours) <= 24):
        raise HTTPException(status_code=400, detail="Hours must be between 0 and 24")
    mine = set(db.execute(select(EmployeeTask.id).where(EmployeeTask.employee_id == employee_id)).scalars().all())
    tids = [int(t) for t in (task_ids or []) if int(t) in mine][:20]
    now = datetime.now(timezone.utc)
    row = db.execute(select(EmployeeDailyActivity).where(EmployeeDailyActivity.employee_id == employee_id,
                                                         EmployeeDailyActivity.activity_date == day)
                     ).scalar_one_or_none()
    if row is None:
        row = EmployeeDailyActivity(employee_id=employee_id, activity_date=day, created_at=now)
        db.add(row)
    row.summary, row.hours, row.task_ids = text[:6000], hours, tids
    row.written_by, row.written_by_name, row.updated_at = getattr(user, "id", None), _by(user), now
    db.flush()
    return row
