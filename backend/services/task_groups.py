"""Task groups — team task management like IBM DOORS (21 Dec 2026).

User ask (a Team Lead's requirement): "create a group, add teammates and managers;
every task has a status — Not Started · In Progress · Blocked · Code Review ·
Completed; comments; test specification documents". The demo the user approved:
design canvas "Task groups — demo".

RULES (the docstring is the contract; the UI mirrors `move_problem` / `can`):

* WHO CREATES a group (`may_create`): Admin / CEO; RMG and Sales Head by role; a GM
  (whoever screens as RMG); a custom role whose name says Lead or Manager (Team Lead,
  Sales Manager, Hiring Manager…); a reporting manager (their Employees record has
  people under it); or any role Admin ticks "Task groups" at Create in Access Control
  ▸ Roles & permissions. Employees / trainees / interviewers are only ADDED.
* A group is PRIVATE: only its members see it (404 for anyone else). Admin / CEO see
  every group and act with the Owner's rights ("Admin").
* ROLES (`ROLES`): Owner (made it — people, settings, archive / delete) · Manager
  (people, every task) · Reviewer (approves Code Review, creates and assigns tasks) ·
  Member (works the tasks given to them, may add their own) · Viewer (reads only).
  The last Owner cannot be removed or demoted.
* STATUS (`move_problem`): Blocked asks WHY (≥ 5 characters) and may name the task it
  waits on; Code Review asks for a REVIEWER; Completed comes after the review — a
  Reviewer completes from Code Review, an Owner / Manager may complete directly, a
  Member never; sending a task back from Code Review asks what to change. A Member
  moves only tasks given to them (or tasks they made that nobody has). Requirements
  have no status of their own — their coverage is worked out (`coverage`).
* CODES: TASK-001, REQ-001, TS-001 per group; TC-01 per test specification.
* TEST SPECS: a document with versions (every upload kept), linked to a requirement
  and / or a task; its test cases carry the last result (Pass · Fail · Blocked · Not
  run) and every run is kept (`task_test_runs`).
* TELLS (bell + email, each person only once a minute for the same thing): added to a
  group · a task given to you · review asked of you · the review decided · mentioned
  in a comment · your task blocked (to Owners / Managers) · blocked over
  `BLOCKED_ALERT_DAYS` days (daily job `task_groups_blocked`).
"""
from __future__ import annotations

import csv
import io
import logging
import re
from datetime import date, datetime, timezone

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from models.base import USERS_TABLE
from models.task_groups import (
    TaskActivity, TaskComment, TaskGroup, TaskGroupMember, TaskItem, TaskTestCase, TaskTestRun, TaskTestSpec,
    TaskTestSpecFile,
)

log = logging.getLogger("karnex.crm.task_groups")

ROLES = ("Owner", "Manager", "Reviewer", "Member", "Viewer")
STATUSES = ("Not Started", "In Progress", "Blocked", "Code Review", "Completed")
OPEN_STATUSES = ("Not Started", "In Progress", "Blocked", "Code Review")
PRIORITIES = ("Low", "Medium", "High", "Critical")
RESULTS = ("Pass", "Fail", "Blocked", "Not run")
KINDS = ("task", "requirement")
LEADS = {"Owner", "Manager", "Admin"}
REVIEWERS = LEADS | {"Reviewer"}
MIN_REASON = 5
BLOCKED_ALERT_DAYS = 2
MAX_MEMBERS = 200
FILES_DIR = "task_groups"
FILE_PREFIX = f"/api/crm-files/{FILES_DIR}/"
MAX_COMMENT_FILES = 10

#: What each role may do — the ONE table the server checks and the UI prints.
PERMISSIONS: dict[str, set[str]] = {
    "manage_people": LEADS,
    "edit_group": LEADS,
    "archive": {"Owner", "Admin"},
    "create_task": REVIEWERS | {"Member"},
    "assign_others": REVIEWERS,
    "edit_any_task": LEADS,
    "requirements": REVIEWERS,
    "review": REVIEWERS,
    "comment": REVIEWERS | {"Member"},
    "specs": REVIEWERS | {"Member"},
    "run_tests": REVIEWERS | {"Member"},
    "delete_item": LEADS,
}


# ------------------------------------------------------------------ pure helpers

def can(role: str | None, action: str) -> bool:
    return bool(role) and role in PERMISSIONS.get(action, set())


def can_map(role: str | None) -> dict[str, bool]:
    return {k: can(role, k) for k in PERMISSIONS}


def code(prefix: str, n: int | None, width: int = 3) -> str:
    return f"{prefix}-{int(n or 0):0{width}d}"


def item_code(kind: str, n: int) -> str:
    return code("REQ" if kind == "requirement" else "TASK", n)


def clean_text(v, limit: int) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()[:limit]


def owns_task(item: dict, me_id: int) -> bool:
    """A task is 'theirs' when it is given to them, or they made it and nobody has it."""
    return item.get("assignee_id") == me_id or (item.get("assignee_id") is None and item.get("created_by") == me_id)


def move_problem(role: str | None, me_id: int, item: dict, to: str, *, reason: str = "",
                 reviewer_id: int | None = None) -> str | None:
    """Why this status move is refused, in words; None when it is fine. PURE."""
    if not role or role == "Viewer":
        return "Viewers can only read this group."
    if item.get("kind") == "requirement":
        return "A requirement has no status of its own — move its tasks."
    if to not in STATUSES:
        return f"Unknown status. Use one of: {', '.join(STATUSES)}."
    now = item.get("status")
    if to == now:
        return f"It is already {to}."
    if role == "Member" and not owns_task(item, me_id):
        return "You can move only the tasks given to you."
    reason = (reason or "").strip()
    if to == "Blocked" and len(reason) < MIN_REASON:
        return "Say why it is blocked (at least 5 characters) — the Owner and Managers are told."
    if to == "Code Review" and not (reviewer_id or item.get("reviewer_id")):
        return "Pick a reviewer for the Code Review."
    if to == "Completed":
        if role in LEADS:
            return None
        if role == "Reviewer" and now == "Code Review":
            return None
        if role == "Reviewer":
            return "A Reviewer completes a task from Code Review."
        return "Completed comes after the review — send it to Code Review."
    if now == "Code Review" and to in ("In Progress", "Not Started") and not owns_task(item, me_id) \
            and len(reason) < MIN_REASON:
        return "Say what to change before sending it back (at least 5 characters)."
    return None


def coverage_state(task_states: list[str], results: list[str]) -> str:
    """One requirement's traceability state. PURE.

    no_task · no_test · failing · not_run · in_progress · covered."""
    if not task_states:
        return "no_task"
    if not results:
        return "no_test"
    if "Fail" in results or "Blocked" in results:
        return "failing"
    if "Not run" in results:
        return "not_run"
    if any(s != "Completed" for s in task_states):
        return "in_progress"
    return "covered"


COVERAGE_WORDS = {
    "no_task": "No task yet", "no_test": "No test yet", "failing": "A test fails",
    "not_run": "Tests not run", "in_progress": "Work in progress", "covered": "Done and tested",
}


def task_counts(items: list[dict], today: date) -> dict:
    """Counts per status, overdue, blocked. PURE."""
    out = {s: 0 for s in STATUSES}
    overdue = 0
    for it in items:
        out[it["status"]] = out.get(it["status"], 0) + 1
        due = it.get("due_date")
        if due and it["status"] != "Completed" and str(due) < today.isoformat():
            overdue += 1
    total = len(items)
    done = out.get("Completed", 0)
    return {"by_status": out, "total": total, "open": total - done, "done": done,
            "overdue": overdue, "blocked": out.get("Blocked", 0),
            "done_pct": round(done * 100 / total) if total else 0}


def _iso(v):
    return v.isoformat() if v is not None else None


def _now():
    return datetime.now(timezone.utc)


def _today() -> date:
    try:
        from services.ist import IST
        return datetime.now(IST).date()
    except Exception:  # noqa: BLE001
        return date.today()


# ------------------------------------------------------------------ people

def user_names(db: Session, ids) -> dict[int, str]:
    from services.revenue_report import _user_names
    return _user_names(db, set(ids))


def _employee_facts(db: Session, user_ids) -> dict[int, dict]:
    """Designation + department of each login's Employees record (cosmetic)."""
    ids = sorted({int(i) for i in user_ids if i})
    if not ids:
        return {}
    try:
        from models import Department, Designation, Employee
        with db.begin_nested():
            rows = db.execute(
                select(Employee.user_id, Designation.name, Department.name)
                .outerjoin(Designation, Designation.id == Employee.designation_id)
                .outerjoin(Department, Department.id == Employee.department_id)
                .where(Employee.user_id.in_(ids))).all()
        return {int(r[0]): {"designation": r[1], "department": r[2]} for r in rows}
    except Exception:  # noqa: BLE001
        return {}


def people(db: Session, q: str = "", limit: int = 30) -> list[dict]:
    """Active logins to add to a group — name, email, designation."""
    q = clean_text(q, 80)
    try:
        sql = f"SELECT id, full_name, email, is_active FROM {USERS_TABLE}"
        params: dict = {}
        if q:
            sql += " WHERE LOWER(COALESCE(full_name,'')) LIKE :q OR LOWER(COALESCE(email,'')) LIKE :q"
            params["q"] = f"%{q.lower()}%"
        sql += " ORDER BY full_name LIMIT 300"
        with db.begin_nested():
            rows = db.execute(sa.text(sql), params).all()
    except Exception:  # noqa: BLE001
        return []
    out = []
    for r in rows:
        active = r[3] is None or str(r[3]).strip().lower() not in ("0", "false", "f", "no")
        if not active or not (r[1] or "").strip():
            continue
        out.append({"id": int(r[0]), "name": r[1], "email": r[2]})
        if len(out) >= limit:
            break
    facts = _employee_facts(db, [p["id"] for p in out])
    for p in out:
        p.update(facts.get(p["id"], {"designation": None, "department": None}))
    return out


def may_create(db: Session, user) -> bool:
    if user.is_admin:
        return True
    roles = set(getattr(user, "held_roles", None) or user.roles)
    if roles & {"RMG", "Sales_Head"}:
        return True
    if any(re.search(r"\b(lead|manager)\b", r, re.IGNORECASE) for r in roles):
        return True
    try:
        from crm_deps import page_granted
        if page_granted(db, user, "task-groups", "create"):
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        from services.action_permissions import screens_as_rmg
        if screens_as_rmg(db, user):
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        from services.employee_team import is_manager
        from services.panel_interviews import my_employee_ids
        from models import Employee
        for eid in my_employee_ids(db, user)[:1]:
            emp = db.get(Employee, eid)
            if emp is not None and is_manager(db, emp):
                return True
    except Exception:  # noqa: BLE001
        log.debug("reporting-manager check failed", exc_info=True)
    return False


# ------------------------------------------------------------------ loading

def member_role(db: Session, group_id: int, user_id: int) -> str | None:
    return db.execute(select(TaskGroupMember.role).where(
        TaskGroupMember.group_id == group_id, TaskGroupMember.user_id == user_id)).scalar()


def load_group(db: Session, group_id: int, user) -> tuple[TaskGroup, str]:
    g = db.get(TaskGroup, group_id)
    role = member_role(db, group_id, user.id) if g is not None else None
    if g is not None and role is None and user.is_admin:
        role = "Admin"
    if g is None or role is None:
        raise HTTPException(status_code=404, detail="Task group not found — or you are not in it.")
    return g, role


def need(role: str, action: str, words: str) -> None:
    if not can(role, action):
        raise HTTPException(status_code=403, detail=words)


def load_item(db: Session, group: TaskGroup, item_id: int) -> TaskItem:
    it = db.get(TaskItem, item_id)
    if it is None or it.group_id != group.id:
        raise HTTPException(status_code=404, detail="Task not found in this group.")
    return it


def load_spec(db: Session, group: TaskGroup, spec_id: int) -> TaskTestSpec:
    s = db.get(TaskTestSpec, spec_id)
    if s is None or s.group_id != group.id:
        raise HTTPException(status_code=404, detail="Test specification not found in this group.")
    return s


def _member_ids(db: Session, group_id: int) -> set[int]:
    return set(db.execute(select(TaskGroupMember.user_id).where(TaskGroupMember.group_id == group_id)).scalars())


def _lead_ids(db: Session, group_id: int) -> set[int]:
    return set(db.execute(select(TaskGroupMember.user_id).where(
        TaskGroupMember.group_id == group_id, TaskGroupMember.role.in_(("Owner", "Manager")))).scalars())


def _check_member(db: Session, group: TaskGroup, user_id, words: str) -> int | None:
    if user_id in (None, "", 0):
        return None
    uid = int(user_id)
    if uid not in _member_ids(db, group.id):
        raise HTTPException(status_code=400, detail=words)
    return uid


# ------------------------------------------------------------------ log + tell

def _log(db: Session, group: TaskGroup, user, action: str, detail: str = "", *, item=None, spec=None) -> None:
    db.add(TaskActivity(group_id=group.id, item_id=getattr(item, "id", None), spec_id=getattr(spec, "id", None),
                        user_id=getattr(user, "id", None), user_name=getattr(user, "full_name", None) or getattr(user, "username", None),
                        action=action, detail=(detail or "")[:2000]))


def link_for(group_id: int, item_id: int | None = None, spec_id: int | None = None) -> str:
    q = f"&item={item_id}" if item_id else (f"&spec={spec_id}" if spec_id else "")
    return f"/admin/?view=crm&p=task-groups/{group_id}{q}"


def _tell(db: Session, user_ids, actor, title: str, message: str, link: str, event: str, key: str) -> int:
    from services.notify import notify_user
    sent = 0
    minute = _now().strftime("%Y%m%d%H%M")
    for uid in sorted({int(u) for u in user_ids if u}):
        if actor is not None and uid == actor.id:
            continue
        try:
            with db.begin_nested():
                notify_user(db, uid, title, message, link, event=event,
                            dedupe_key=f"{event}:{key}:{uid}:{minute}")
                sent += 1
        except Exception:  # noqa: BLE001 — a notice never undoes the change
            log.exception("task group notice failed")
    return sent


def _who(user) -> str:
    return getattr(user, "full_name", None) or getattr(user, "username", None) or "Someone"


# ------------------------------------------------------------------ serialize

def serialize_member(m: TaskGroupMember, facts: dict | None = None) -> dict:
    f = (facts or {}).get(m.user_id, {})
    return {"user_id": m.user_id, "name": m.user_name or f"User #{m.user_id}", "role": m.role,
            "designation": f.get("designation"), "added_by_name": m.added_by_name, "added_at": _iso(m.added_at)}


def serialize_item(it: TaskItem, names: dict | None = None, *, codes: dict | None = None) -> dict:
    names = names or {}
    codes = codes or {}
    return {
        "id": it.id, "kind": it.kind, "code": item_code(it.kind, it.number), "number": it.number,
        "title": it.title, "description": it.description, "status": it.status if it.kind == "task" else None,
        "priority": it.priority, "assignee_id": it.assignee_id, "assignee_name": names.get(it.assignee_id),
        "reviewer_id": it.reviewer_id, "reviewer_name": names.get(it.reviewer_id),
        "due_date": _iso(it.due_date),
        "estimate_hours": float(it.estimate_hours) if it.estimate_hours is not None else None,
        "blocked_reason": it.blocked_reason, "blocked_by_id": it.blocked_by_id,
        "blocked_by_code": codes.get(it.blocked_by_id), "blocked_since": _iso(it.blocked_since),
        "requirement_id": it.requirement_id, "requirement_code": codes.get(it.requirement_id),
        "parent_id": it.parent_id, "parent_code": codes.get(it.parent_id),
        "review_note": it.review_note, "completed_at": _iso(it.completed_at),
        "created_by": it.created_by, "created_by_name": it.created_by_name,
        "created_at": _iso(it.created_at), "updated_at": _iso(it.updated_at),
    }


def _codes(db: Session, group_id: int) -> dict[int, str]:
    rows = db.execute(select(TaskItem.id, TaskItem.kind, TaskItem.number).where(TaskItem.group_id == group_id)).all()
    return {int(r[0]): item_code(r[1], r[2]) for r in rows}


def _items(db: Session, group_id: int, kind: str | None = None) -> list[TaskItem]:
    stmt = select(TaskItem).where(TaskItem.group_id == group_id)
    if kind:
        stmt = stmt.where(TaskItem.kind == kind)
    return list(db.execute(stmt.order_by(TaskItem.kind, TaskItem.number)).scalars())


def _names_for_items(db: Session, items) -> dict[int, str]:
    ids = set()
    for it in items:
        ids.update({it.assignee_id, it.reviewer_id})
    return user_names(db, {i for i in ids if i})


# ------------------------------------------------------------------ groups

def groups_for(db: Session, user, *, all_groups: bool = False) -> list[dict]:
    """The login's groups (Admin / CEO: every group with `all_groups`), with their counts."""
    if all_groups and user.is_admin:
        gids = list(db.execute(select(TaskGroup.id)).scalars())
        roles = dict(db.execute(select(TaskGroupMember.group_id, TaskGroupMember.role).where(
            TaskGroupMember.user_id == user.id)).all())
    else:
        roles = dict(db.execute(select(TaskGroupMember.group_id, TaskGroupMember.role).where(
            TaskGroupMember.user_id == user.id)).all())
        gids = list(roles)
    if not gids:
        return []
    groups = list(db.execute(select(TaskGroup).where(TaskGroup.id.in_(gids))).scalars())
    members = db.execute(select(TaskGroupMember.group_id, TaskGroupMember.user_id, TaskGroupMember.user_name,
                                TaskGroupMember.role).where(TaskGroupMember.group_id.in_(gids))).all()
    by_group: dict[int, list] = {}
    for gid, uid, name, role in members:
        by_group.setdefault(gid, []).append({"user_id": uid, "name": name, "role": role})
    stats = db.execute(select(TaskItem.group_id, TaskItem.status, TaskItem.assignee_id, TaskItem.reviewer_id,
                              TaskItem.due_date).where(TaskItem.group_id.in_(gids), TaskItem.kind == "task")).all()
    today = _today().isoformat()
    agg: dict[int, dict] = {g: {"total": 0, "open": 0, "blocked": 0, "review": 0, "overdue": 0,
                                "mine_open": 0, "review_mine": 0} for g in gids}
    for gid, st, aid, rid, due in stats:
        a = agg[gid]
        a["total"] += 1
        if st != "Completed":
            a["open"] += 1
            if due and due.isoformat() < today:
                a["overdue"] += 1
            if aid == user.id:
                a["mine_open"] += 1
        if st == "Blocked":
            a["blocked"] += 1
        if st == "Code Review":
            a["review"] += 1
            if rid == user.id:
                a["review_mine"] += 1
    proj = _project_names(db, {g.project_id for g in groups if g.project_id})
    out = []
    for g in groups:
        out.append({
            "id": g.id, "name": g.name, "description": g.description, "color": g.color,
            "project_id": g.project_id, "project_name": proj.get(g.project_id),
            "archived": g.archived_at is not None, "my_role": roles.get(g.id) or ("Admin" if user.is_admin else None),
            "members": sorted(by_group.get(g.id, []), key=lambda m: (ROLES.index(m["role"]) if m["role"] in ROLES else 9,
                                                                    (m["name"] or "").lower())),
            "counts": agg[g.id], "created_by_name": g.created_by_name,
            "created_at": _iso(g.created_at), "updated_at": _iso(g.updated_at),
        })
    out.sort(key=lambda r: (r["archived"], -(r["counts"]["mine_open"] + r["counts"]["review_mine"]),
                            r["name"].lower()))
    return out


def _project_names(db: Session, ids) -> dict[int, str]:
    ids = {int(i) for i in ids if i}
    if not ids:
        return {}
    try:
        from models import Project
        with db.begin_nested():
            return dict(db.execute(select(Project.id, Project.name).where(Project.id.in_(ids))).all())
    except Exception:  # noqa: BLE001
        return {}


def project_options(db: Session, q: str = "") -> list[dict]:
    try:
        from models import Project
        stmt = select(Project.id, Project.name).order_by(Project.name).limit(50)
        if q:
            stmt = stmt.where(Project.name.ilike(f"%{clean_text(q, 60)}%"))
        with db.begin_nested():
            return [{"id": r[0], "name": r[1]} for r in db.execute(stmt).all()]
    except Exception:  # noqa: BLE001
        return []


def group_detail(db: Session, g: TaskGroup, role: str, user) -> dict:
    ms = list(db.execute(select(TaskGroupMember).where(TaskGroupMember.group_id == g.id)).scalars())
    facts = _employee_facts(db, [m.user_id for m in ms])
    ms.sort(key=lambda m: (ROLES.index(m.role) if m.role in ROLES else 9, (m.user_name or "").lower()))
    tasks = [serialize_item(t) for t in _items(db, g.id, "task")]
    return {
        "id": g.id, "name": g.name, "description": g.description, "color": g.color,
        "project_id": g.project_id, "project_name": _project_names(db, {g.project_id}).get(g.project_id),
        "archived": g.archived_at is not None, "archived_at": _iso(g.archived_at),
        "created_by_name": g.created_by_name, "created_at": _iso(g.created_at),
        "members": [serialize_member(m, facts) for m in ms],
        "my_role": role, "me": user.id, "can": can_map(role),
        "counts": task_counts(tasks, _today()),
    }


def create_group(db: Session, user, *, name: str, description: str = "", project_id=None, color=None,
                 members=None) -> TaskGroup:
    if not may_create(db, user):
        raise HTTPException(status_code=403, detail="Your role cannot create a task group. Ask a Team Lead, RMG or Admin.")
    name = clean_text(name, 160)
    if len(name) < 3:
        raise HTTPException(status_code=400, detail="Give the group a name (at least 3 characters).")
    g = TaskGroup(name=name, description=(description or "").strip()[:4000] or None,
                  project_id=int(project_id) if project_id else None, color=clean_text(color, 16) or None,
                  created_by=user.id, created_by_name=_who(user))
    db.add(g)
    db.flush()
    db.add(TaskGroupMember(group_id=g.id, user_id=user.id, user_name=_who(user), role="Owner",
                           added_by=user.id, added_by_name=_who(user)))
    db.flush()
    _log(db, g, user, "GROUP_CREATED", f"{_who(user)} created the group")
    add_members(db, g, "Owner", user, members or [], commit=False)
    db.commit()
    return g


def update_group(db: Session, g: TaskGroup, role: str, user, data: dict) -> None:
    need(role, "edit_group", "Only the Owner or a Manager can change the group.")
    changed = []
    if "name" in data and data["name"] is not None:
        name = clean_text(data["name"], 160)
        if len(name) < 3:
            raise HTTPException(status_code=400, detail="Give the group a name (at least 3 characters).")
        if name != g.name:
            changed.append(f"name → {name}")
            g.name = name
    if "description" in data:
        g.description = (data.get("description") or "").strip()[:4000] or None
    if "project_id" in data:
        g.project_id = int(data["project_id"]) if data.get("project_id") else None
    if "color" in data:
        g.color = clean_text(data.get("color"), 16) or None
    g.updated_at = _now()
    _log(db, g, user, "GROUP_EDITED", "; ".join(changed) or "details changed")
    db.commit()


def set_archived(db: Session, g: TaskGroup, role: str, user, archived: bool) -> None:
    need(role, "archive", "Only the Owner can archive the group.")
    g.archived_at = _now() if archived else None
    _log(db, g, user, "GROUP_ARCHIVED" if archived else "GROUP_RESTORED", "")
    db.commit()


def delete_group(db: Session, g: TaskGroup, role: str, user, confirm: str) -> None:
    need(role, "archive", "Only the Owner can delete the group.")
    if clean_text(confirm, 160).lower() != g.name.strip().lower():
        raise HTTPException(status_code=400, detail="Type the group's name to delete it — everything in it goes.")
    db.delete(g)
    db.commit()


# ------------------------------------------------------------------ members

def add_members(db: Session, g: TaskGroup, role: str, user, rows, *, commit: bool = True) -> dict:
    need(role, "manage_people", "Only the Owner or a Manager can add people.")
    have = {m.user_id: m for m in db.execute(select(TaskGroupMember).where(TaskGroupMember.group_id == g.id)).scalars()}
    wanted: list[tuple[int, str]] = []
    for r in rows or []:
        uid = int(r.get("user_id") or 0)
        rr = r.get("role") or "Member"
        if not uid:
            continue
        if rr not in ROLES:
            raise HTTPException(status_code=400, detail=f"Unknown role {rr}. Use one of: {', '.join(ROLES)}.")
        if rr == "Owner" and role not in ("Owner", "Admin"):
            raise HTTPException(status_code=403, detail="Only the Owner can add another Owner.")
        wanted.append((uid, rr))
    if len(have) + len(wanted) > MAX_MEMBERS:
        raise HTTPException(status_code=400, detail=f"A group holds at most {MAX_MEMBERS} people.")
    names = user_names(db, {u for u, _ in wanted})
    added, skipped = [], []
    for uid, rr in wanted:
        if uid in have:
            skipped.append(names.get(uid) or f"User #{uid}")
            continue
        if uid not in names:
            skipped.append(f"User #{uid} (no such login)")
            continue
        m = TaskGroupMember(group_id=g.id, user_id=uid, user_name=names[uid], role=rr,
                            added_by=user.id, added_by_name=_who(user))
        db.add(m)
        have[uid] = m
        added.append((uid, names[uid], rr))
    db.flush()
    for uid, nm, rr in added:
        _log(db, g, user, "MEMBER_ADDED", f"{nm} added as {rr}")
        _tell(db, [uid], user, f"You were added to {g.name}",
              f"{_who(user)} added you to the task group \"{g.name}\" as {rr}.",
              link_for(g.id), "task_group.member_added", f"g{g.id}")
    if commit:
        db.commit()
    return {"added": [n for _, n, _ in added], "skipped": skipped}


def change_member(db: Session, g: TaskGroup, role: str, user, member_user_id: int, new_role: str) -> None:
    need(role, "manage_people", "Only the Owner or a Manager can change roles.")
    if new_role not in ROLES:
        raise HTTPException(status_code=400, detail=f"Unknown role. Use one of: {', '.join(ROLES)}.")
    m = db.execute(select(TaskGroupMember).where(TaskGroupMember.group_id == g.id,
                                                 TaskGroupMember.user_id == member_user_id)).scalar()
    if m is None:
        raise HTTPException(status_code=404, detail="That person is not in this group.")
    if (m.role == "Owner" or new_role == "Owner") and role not in ("Owner", "Admin"):
        raise HTTPException(status_code=403, detail="Only the Owner can make or change an Owner.")
    if m.role == "Owner" and new_role != "Owner" and _owner_count(db, g.id) <= 1:
        raise HTTPException(status_code=409, detail="The group needs an Owner — make someone else Owner first.")
    old = m.role
    m.role = new_role
    _log(db, g, user, "MEMBER_ROLE", f"{m.user_name}: {old} → {new_role}")
    db.commit()


def _owner_count(db: Session, gid: int) -> int:
    return int(db.execute(select(func.count()).select_from(TaskGroupMember).where(
        TaskGroupMember.group_id == gid, TaskGroupMember.role == "Owner")).scalar() or 0)


def remove_member(db: Session, g: TaskGroup, role: str, user, member_user_id: int) -> None:
    m = db.execute(select(TaskGroupMember).where(TaskGroupMember.group_id == g.id,
                                                 TaskGroupMember.user_id == member_user_id)).scalar()
    if m is None:
        raise HTTPException(status_code=404, detail="That person is not in this group.")
    leaving = member_user_id == user.id
    if not leaving:
        need(role, "manage_people", "Only the Owner or a Manager can remove people.")
        if m.role == "Owner" and role not in ("Owner", "Admin"):
            raise HTTPException(status_code=403, detail="Only the Owner can remove an Owner.")
    if m.role == "Owner" and _owner_count(db, g.id) <= 1:
        raise HTTPException(status_code=409, detail="The group needs an Owner — make someone else Owner first.")
    db.delete(m)
    _log(db, g, user, "MEMBER_LEFT" if leaving else "MEMBER_REMOVED", m.user_name or f"User #{m.user_id}")
    db.commit()


# ------------------------------------------------------------------ items

def list_items(db: Session, g: TaskGroup, *, kind: str = "task", status: str = "", assignee: str = "",
               priority: str = "", q: str = "", me_id: int | None = None) -> list[dict]:
    stmt = select(TaskItem).where(TaskItem.group_id == g.id, TaskItem.kind == (kind if kind in KINDS else "task"))
    if status:
        sts = [s for s in status.split(",") if s in STATUSES]
        if sts:
            stmt = stmt.where(TaskItem.status.in_(sts))
    if assignee == "me" and me_id:
        stmt = stmt.where(TaskItem.assignee_id == me_id)
    elif assignee == "none":
        stmt = stmt.where(TaskItem.assignee_id.is_(None))
    elif assignee.isdigit():
        stmt = stmt.where(TaskItem.assignee_id == int(assignee))
    if priority in PRIORITIES:
        stmt = stmt.where(TaskItem.priority == priority)
    q = clean_text(q, 80)
    if q:
        like = f"%{q}%"
        num = re.sub(r"\D", "", q)
        cond = TaskItem.title.ilike(like) | TaskItem.description.ilike(like)
        if num:
            cond = cond | (TaskItem.number == int(num))
        stmt = stmt.where(cond)
    items = list(db.execute(stmt.order_by(TaskItem.number)).scalars())
    names = _names_for_items(db, items)
    codes = _codes(db, g.id)
    comments = dict(db.execute(select(TaskComment.item_id, func.count()).where(
        TaskComment.item_id.in_([i.id for i in items] or [0])).group_by(TaskComment.item_id)).all())
    out = []
    for it in items:
        row = serialize_item(it, names, codes=codes)
        row["comments"] = int(comments.get(it.id, 0))
        out.append(row)
    if kind == "requirement":
        cov = {r["id"]: r for r in coverage(db, g)["rows"]}
        for row in out:
            c = cov.get(row["id"]) or {}
            row["coverage"] = c.get("state")
            row["coverage_words"] = c.get("words")
            row["tasks"] = len(c.get("tasks") or [])
            row["specs"] = len(c.get("specs") or [])
    return out


def _parse_due(v):
    if v in (None, ""):
        return None
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Due date must be a date (YYYY-MM-DD).") from exc


def _check_link(db: Session, g: TaskGroup, item_id, kind: str | None, words: str) -> int | None:
    if item_id in (None, "", 0):
        return None
    it = db.get(TaskItem, int(item_id))
    if it is None or it.group_id != g.id or (kind and it.kind != kind):
        raise HTTPException(status_code=400, detail=words)
    return it.id


def create_item(db: Session, g: TaskGroup, role: str, user, data: dict) -> TaskItem:
    if g.archived_at is not None:
        raise HTTPException(status_code=409, detail="This group is archived — restore it to add work.")
    kind = data.get("kind") or "task"
    if kind not in KINDS:
        raise HTTPException(status_code=400, detail="Kind is task or requirement.")
    need(role, "requirements" if kind == "requirement" else "create_task",
         "Your role in this group cannot add requirements." if kind == "requirement"
         else "Viewers can only read this group.")
    title = clean_text(data.get("title"), 240)
    if len(title) < 3:
        raise HTTPException(status_code=400, detail="Give it a title (at least 3 characters).")
    pr = data.get("priority") or "Medium"
    if pr not in PRIORITIES:
        raise HTTPException(status_code=400, detail=f"Priority is one of: {', '.join(PRIORITIES)}.")
    assignee = _check_member(db, g, data.get("assignee_id"), "Give the task to someone in this group.")
    if kind == "task" and assignee and assignee != user.id and not can(role, "assign_others"):
        raise HTTPException(status_code=403, detail="As a Member you can give a task only to yourself.")
    reviewer = _check_member(db, g, data.get("reviewer_id"), "The reviewer must be in this group.")
    g.task_seq = (g.task_seq or 0) + (1 if kind == "task" else 0)
    g.req_seq = (g.req_seq or 0) + (1 if kind == "requirement" else 0)
    it = TaskItem(group_id=g.id, kind=kind, number=g.task_seq if kind == "task" else g.req_seq, title=title,
                  description=(data.get("description") or "").strip()[:20000] or None,
                  status="Not Started" if kind == "task" else "Open", priority=pr,
                  assignee_id=assignee if kind == "task" else None, reviewer_id=reviewer if kind == "task" else None,
                  due_date=_parse_due(data.get("due_date")),
                  estimate_hours=data.get("estimate_hours") or None,
                  requirement_id=_check_link(db, g, data.get("requirement_id"), "requirement",
                                             "Link a requirement of this group.") if kind == "task" else None,
                  parent_id=_check_link(db, g, data.get("parent_id"), None, "The parent must be in this group."),
                  created_by=user.id, created_by_name=_who(user))
    db.add(it)
    db.flush()
    _log(db, g, user, "ITEM_CREATED", f"{item_code(kind, it.number)} {title}", item=it)
    if kind == "task" and assignee:
        _tell(db, [assignee], user, f"Task for you: {item_code(kind, it.number)}",
              f"{_who(user)} gave you \"{title}\" in {g.name}"
              + (f", due {it.due_date.isoformat()}." if it.due_date else "."),
              link_for(g.id, it.id), "task_group.task_assigned", f"i{it.id}")
    db.commit()
    return it


_EDITABLE = ("title", "description", "priority", "assignee_id", "reviewer_id", "due_date", "estimate_hours",
             "requirement_id", "parent_id")


def update_item(db: Session, g: TaskGroup, role: str, user, it: TaskItem, data: dict) -> None:
    if role == "Viewer":
        raise HTTPException(status_code=403, detail="Viewers can only read this group.")
    own = owns_task({"assignee_id": it.assignee_id, "created_by": it.created_by}, user.id)
    if it.kind == "requirement":
        need(role, "requirements", "Your role in this group cannot change requirements.")
    elif not can(role, "edit_any_task") and not (role == "Reviewer") and not own:
        raise HTTPException(status_code=403, detail="You can change only the tasks given to you.")
    changes = []
    if "title" in data and data["title"] is not None:
        t = clean_text(data["title"], 240)
        if len(t) < 3:
            raise HTTPException(status_code=400, detail="Give it a title (at least 3 characters).")
        if t != it.title:
            changes.append("title")
            it.title = t
    if "description" in data:
        it.description = (data.get("description") or "").strip()[:20000] or None
        changes.append("description")
    if "priority" in data and data["priority"]:
        if data["priority"] not in PRIORITIES:
            raise HTTPException(status_code=400, detail=f"Priority is one of: {', '.join(PRIORITIES)}.")
        if data["priority"] != it.priority:
            changes.append(f"priority {it.priority} → {data['priority']}")
            it.priority = data["priority"]
    if "due_date" in data:
        it.due_date = _parse_due(data.get("due_date"))
        changes.append("due date")
    if "estimate_hours" in data:
        it.estimate_hours = data.get("estimate_hours") or None
    if it.kind == "task" and "requirement_id" in data:
        it.requirement_id = _check_link(db, g, data.get("requirement_id"), "requirement", "Link a requirement of this group.")
        changes.append("requirement link")
    if "parent_id" in data:
        pid = _check_link(db, g, data.get("parent_id"), None, "The parent must be in this group.")
        if pid == it.id:
            raise HTTPException(status_code=400, detail="A task cannot be its own parent.")
        it.parent_id = pid
    if it.kind == "task" and "assignee_id" in data:
        new = _check_member(db, g, data.get("assignee_id"), "Give the task to someone in this group.")
        if new != it.assignee_id:
            if new and new != user.id and not can(role, "assign_others"):
                raise HTTPException(status_code=403, detail="As a Member you can give a task only to yourself.")
            changes.append("assignee")
            it.assignee_id = new
            if new:
                _tell(db, [new], user, f"Task for you: {item_code(it.kind, it.number)}",
                      f"{_who(user)} gave you \"{it.title}\" in {g.name}.", link_for(g.id, it.id),
                      "task_group.task_assigned", f"i{it.id}")
    if it.kind == "task" and "reviewer_id" in data:
        it.reviewer_id = _check_member(db, g, data.get("reviewer_id"), "The reviewer must be in this group.")
        changes.append("reviewer")
    it.updated_at = _now()
    _log(db, g, user, "ITEM_EDITED", ", ".join(dict.fromkeys(changes)) or "edited", item=it)
    db.commit()


def move(db: Session, g: TaskGroup, role: str, user, it: TaskItem, to: str, *, reason: str = "",
         reviewer_id=None, blocked_by_id=None) -> None:
    if g.archived_at is not None:
        raise HTTPException(status_code=409, detail="This group is archived.")
    rid = _check_member(db, g, reviewer_id, "The reviewer must be in this group.") if reviewer_id else None
    snap = {"kind": it.kind, "status": it.status, "assignee_id": it.assignee_id, "created_by": it.created_by,
            "reviewer_id": it.reviewer_id}
    problem = move_problem(role, user.id, snap, to, reason=reason, reviewer_id=rid)
    if problem:
        raise HTTPException(status_code=400 if role not in ("Viewer", "Member") or "only" not in problem else 403,
                            detail=problem)
    old = it.status
    reason = (reason or "").strip()[:2000]
    code_ = item_code(it.kind, it.number)
    it.status = to
    it.updated_at = _now()
    if to == "Blocked":
        it.blocked_reason = reason
        it.blocked_since = _now()
        it.blocked_by_id = _check_link(db, g, blocked_by_id, "task", "The blocking task must be in this group.")
    else:
        it.blocked_reason = None
        it.blocked_since = None
        it.blocked_by_id = None
    if to == "Code Review":
        if rid:
            it.reviewer_id = rid
        it.review_note = None
    if to == "Completed":
        it.completed_at = _now()
        if old == "Code Review":
            it.review_note = reason or None
    else:
        it.completed_at = None
    if old == "Code Review" and to in ("In Progress", "Not Started") and reason:
        it.review_note = reason
    _log(db, g, user, "STATUS", f"{old} → {to}" + (f": {reason}" if reason else ""), item=it)
    if reason:
        db.add(TaskComment(item_id=it.id, user_id=user.id, user_name=_who(user),
                           body=f"[{old} → {to}] {reason}"))
    who = _who(user)
    if to == "Code Review" and it.reviewer_id:
        _tell(db, [it.reviewer_id], user, f"Review asked: {code_}",
              f"{who} sent \"{it.title}\" ({g.name}) to Code Review — your review is needed.",
              link_for(g.id, it.id), "task_group.review_requested", f"r{it.id}")
    if old == "Code Review" and to != "Code Review" and it.assignee_id:
        words = "approved and completed" if to == "Completed" else f"sent back to {to}"
        _tell(db, [it.assignee_id], user, f"Review: {code_} {words}",
              f"{who} {words} \"{it.title}\"." + (f" Note: {reason}" if reason else ""),
              link_for(g.id, it.id), "task_group.review_decided", f"d{it.id}")
    if to == "Blocked":
        _tell(db, _lead_ids(db, g.id) | ({it.assignee_id} if it.assignee_id else set()), user,
              f"Blocked: {code_}", f"{who}: \"{it.title}\" is blocked — {reason}",
              link_for(g.id, it.id), "task_group.task_blocked", f"b{it.id}")
    db.commit()


def delete_item(db: Session, g: TaskGroup, role: str, user, it: TaskItem) -> None:
    own_new = it.created_by == user.id and (it.kind == "requirement" or it.status == "Not Started")
    if not can(role, "delete_item") and not (own_new and role != "Viewer"):
        raise HTTPException(status_code=403, detail="Only the Owner or a Manager can delete this.")
    _log(db, g, user, "ITEM_DELETED", f"{item_code(it.kind, it.number)} {it.title}")
    db.delete(it)
    db.commit()


# ------------------------------------------------------------------ comments + files

def clean_files(files) -> list[dict]:
    out = []
    for f in (files or [])[:MAX_COMMENT_FILES]:
        url = str((f or {}).get("url") or "")
        if not url.startswith(FILE_PREFIX) or ".." in url:
            raise HTTPException(status_code=400, detail="Attach files through the upload button.")
        out.append({"url": url, "name": clean_text(f.get("name"), 200) or "file",
                    "size": int(f.get("size") or 0) or None})
    return out


def add_comment(db: Session, g: TaskGroup, role: str, user, it: TaskItem, body: str, mentions=None,
                files=None) -> TaskComment:
    need(role, "comment", "Viewers can only read this group.")
    body = (body or "").strip()[:8000]
    files = clean_files(files)
    if not body and not files:
        raise HTTPException(status_code=400, detail="Write something or attach a file.")
    members = _member_ids(db, g.id)
    ment = sorted({int(m) for m in (mentions or []) if int(m) in members and int(m) != user.id})
    c = TaskComment(item_id=it.id, user_id=user.id, user_name=_who(user), body=body or "(file)",
                    mentions=ment or None, files=files or None)
    db.add(c)
    it.updated_at = _now()
    db.flush()
    _log(db, g, user, "COMMENT", body[:200] or "file attached", item=it)
    code_ = item_code(it.kind, it.number)
    if ment:
        _tell(db, ment, user, f"{_who(user)} mentioned you on {code_}", body[:300],
              link_for(g.id, it.id), "task_group.mentioned", f"c{c.id}")
    others = {it.assignee_id, it.reviewer_id} - set(ment) - {None}
    if others:
        _tell(db, others, user, f"New comment on {code_}", f"{_who(user)}: {body[:300]}",
              link_for(g.id, it.id), "task_group.commented", f"c{c.id}")
    db.commit()
    return c


def delete_comment(db: Session, g: TaskGroup, role: str, user, c: TaskComment) -> None:
    if c.user_id != user.id and not can(role, "edit_any_task"):
        raise HTTPException(status_code=403, detail="You can delete only your own comments.")
    db.delete(c)
    db.commit()


def serialize_comment(c: TaskComment, names: dict) -> dict:
    return {"id": c.id, "user_id": c.user_id, "user_name": c.user_name, "body": c.body,
            "mentions": [{"id": m, "name": names.get(m)} for m in (c.mentions or [])],
            "files": c.files or [], "created_at": _iso(c.created_at)}


def item_detail(db: Session, g: TaskGroup, role: str, user, it: TaskItem) -> dict:
    codes = _codes(db, g.id)
    names = _names_for_items(db, [it])
    out = serialize_item(it, names, codes=codes)
    comments = list(db.execute(select(TaskComment).where(TaskComment.item_id == it.id)
                               .order_by(TaskComment.created_at, TaskComment.id)).scalars())
    mnames = user_names(db, {m for c in comments for m in (c.mentions or [])})
    out["comments"] = [serialize_comment(c, mnames) for c in comments]
    out["activity"] = [{"action": a.action, "detail": a.detail, "user_name": a.user_name, "at": _iso(a.created_at)}
                       for a in db.execute(select(TaskActivity).where(TaskActivity.item_id == it.id)
                                           .order_by(TaskActivity.created_at.desc(), TaskActivity.id.desc())
                                           .limit(60)).scalars()]
    # links
    subs = list(db.execute(select(TaskItem).where(TaskItem.parent_id == it.id).order_by(TaskItem.number)).scalars())
    out["subtasks"] = [{"id": s.id, "code": item_code(s.kind, s.number), "title": s.title, "status": s.status}
                       for s in subs]
    waiting = list(db.execute(select(TaskItem).where(TaskItem.blocked_by_id == it.id)).scalars())
    out["blocks"] = [{"id": s.id, "code": item_code(s.kind, s.number), "title": s.title, "status": s.status}
                     for s in waiting]
    if it.kind == "requirement":
        tasks = list(db.execute(select(TaskItem).where(TaskItem.requirement_id == it.id).order_by(TaskItem.number)).scalars())
        out["tasks"] = [{"id": t.id, "code": item_code(t.kind, t.number), "title": t.title, "status": t.status}
                        for t in tasks]
        spec_where = TaskTestSpec.requirement_id == it.id
    else:
        spec_where = (TaskTestSpec.task_id == it.id) | (
            (TaskTestSpec.requirement_id == it.requirement_id) if it.requirement_id else sa.false())
    specs = list(db.execute(select(TaskTestSpec).where(TaskTestSpec.group_id == g.id, spec_where)
                            .order_by(TaskTestSpec.number)).scalars())
    out["specs"] = [spec_brief(db, s) for s in specs]
    snap = {"kind": it.kind, "status": it.status, "assignee_id": it.assignee_id, "created_by": it.created_by,
            "reviewer_id": it.reviewer_id}
    out["moves"] = {s: move_problem(role, user.id, snap, s, reason="xxxxx", reviewer_id=it.reviewer_id or 1)
                    for s in STATUSES} if it.kind == "task" else {}
    own = owns_task(snap, user.id)
    out["can_edit"] = role != "Viewer" and (can(role, "edit_any_task") or role == "Reviewer" or own) \
        if it.kind == "task" else can(role, "requirements")
    out["can_delete"] = can(role, "delete_item") or (it.created_by == user.id and role != "Viewer"
                                                     and (it.kind == "requirement" or it.status == "Not Started"))
    return out


# ------------------------------------------------------------------ test specs

def spec_brief(db: Session, s: TaskTestSpec) -> dict:
    cases = list(db.execute(select(TaskTestCase.last_result).where(TaskTestCase.spec_id == s.id)).scalars())
    counts = {r: cases.count(r) for r in RESULTS}
    f = db.execute(select(TaskTestSpecFile).where(TaskTestSpecFile.spec_id == s.id)
                   .order_by(TaskTestSpecFile.version.desc()).limit(1)).scalar()
    return {"id": s.id, "code": code("TS", s.number), "title": s.title, "version": s.version,
            "requirement_id": s.requirement_id, "task_id": s.task_id,
            "file": serialize_file(f) if f else None, "cases": len(cases), "results": counts,
            "updated_at": _iso(s.updated_at)}


def serialize_file(f: TaskTestSpecFile) -> dict:
    return {"id": f.id, "version": f.version, "name": f.name, "url": f.url, "size": f.size, "note": f.note,
            "uploaded_by_name": f.uploaded_by_name, "uploaded_at": _iso(f.uploaded_at)}


def serialize_case(c: TaskTestCase) -> dict:
    return {"id": c.id, "code": code("TC", c.number, 2), "number": c.number, "title": c.title, "steps": c.steps,
            "expected": c.expected, "last_result": c.last_result, "last_note": c.last_note,
            "last_run_at": _iso(c.last_run_at), "last_run_by_name": c.last_run_by_name}


def list_specs(db: Session, g: TaskGroup) -> list[dict]:
    codes = _codes(db, g.id)
    out = []
    for s in db.execute(select(TaskTestSpec).where(TaskTestSpec.group_id == g.id).order_by(TaskTestSpec.number)).scalars():
        b = spec_brief(db, s)
        b["requirement_code"] = codes.get(s.requirement_id)
        b["task_code"] = codes.get(s.task_id)
        b["created_by_name"] = s.created_by_name
        out.append(b)
    return out


def spec_detail(db: Session, g: TaskGroup, s: TaskTestSpec) -> dict:
    codes = _codes(db, g.id)
    out = spec_brief(db, s)
    out.update({"description": s.description, "requirement_code": codes.get(s.requirement_id),
                "task_code": codes.get(s.task_id), "created_by_name": s.created_by_name,
                "created_at": _iso(s.created_at)})
    out["files"] = [serialize_file(f) for f in db.execute(
        select(TaskTestSpecFile).where(TaskTestSpecFile.spec_id == s.id).order_by(TaskTestSpecFile.version.desc())).scalars()]
    cases = list(db.execute(select(TaskTestCase).where(TaskTestCase.spec_id == s.id).order_by(TaskTestCase.number)).scalars())
    out["case_rows"] = [serialize_case(c) for c in cases]
    runs = db.execute(select(TaskTestRun).where(TaskTestRun.case_id.in_([c.id for c in cases] or [0]))
                      .order_by(TaskTestRun.run_at.desc()).limit(100)).scalars()
    cmap = {c.id: code("TC", c.number, 2) for c in cases}
    out["runs"] = [{"case": cmap.get(r.case_id), "result": r.result, "note": r.note, "by": r.run_by_name,
                    "at": _iso(r.run_at)} for r in runs]
    return out


def create_spec(db: Session, g: TaskGroup, role: str, user, data: dict) -> TaskTestSpec:
    need(role, "specs", "Viewers can only read this group.")
    title = clean_text(data.get("title"), 240)
    if len(title) < 3:
        raise HTTPException(status_code=400, detail="Give the test specification a title (at least 3 characters).")
    g.spec_seq = (g.spec_seq or 0) + 1
    s = TaskTestSpec(group_id=g.id, number=g.spec_seq, title=title,
                     description=(data.get("description") or "").strip()[:8000] or None,
                     requirement_id=_check_link(db, g, data.get("requirement_id"), "requirement",
                                                "Link a requirement of this group."),
                     task_id=_check_link(db, g, data.get("task_id"), "task", "Link a task of this group."),
                     created_by=user.id, created_by_name=_who(user))
    db.add(s)
    db.flush()
    _log(db, g, user, "SPEC_CREATED", f"{code('TS', s.number)} {title}", spec=s)
    db.commit()
    return s


def update_spec(db: Session, g: TaskGroup, role: str, user, s: TaskTestSpec, data: dict) -> None:
    need(role, "specs", "Viewers can only read this group.")
    if "title" in data and data["title"] is not None:
        t = clean_text(data["title"], 240)
        if len(t) < 3:
            raise HTTPException(status_code=400, detail="Give it a title (at least 3 characters).")
        s.title = t
    if "description" in data:
        s.description = (data.get("description") or "").strip()[:8000] or None
    if "requirement_id" in data:
        s.requirement_id = _check_link(db, g, data.get("requirement_id"), "requirement", "Link a requirement of this group.")
    if "task_id" in data:
        s.task_id = _check_link(db, g, data.get("task_id"), "task", "Link a task of this group.")
    s.updated_at = _now()
    _log(db, g, user, "SPEC_EDITED", code("TS", s.number), spec=s)
    db.commit()


def delete_spec(db: Session, g: TaskGroup, role: str, user, s: TaskTestSpec) -> None:
    if not can(role, "delete_item") and s.created_by != user.id:
        raise HTTPException(status_code=403, detail="Only the Owner, a Manager or who made it can delete it.")
    _log(db, g, user, "SPEC_DELETED", f"{code('TS', s.number)} {s.title}")
    db.delete(s)
    db.commit()


def add_spec_file(db: Session, g: TaskGroup, role: str, user, s: TaskTestSpec, *, url: str, name: str,
                  size: int | None, note: str = "") -> TaskTestSpecFile:
    need(role, "specs", "Viewers can only read this group.")
    s.version = (s.version or 0) + 1
    f = TaskTestSpecFile(spec_id=s.id, version=s.version, name=clean_text(name, 240) or "document", url=url,
                         size=size, note=(note or "").strip()[:1000] or None, uploaded_by=user.id,
                         uploaded_by_name=_who(user))
    db.add(f)
    s.updated_at = _now()
    db.flush()
    _log(db, g, user, "SPEC_FILE", f"{code('TS', s.number)} v{s.version}: {f.name}", spec=s)
    db.commit()
    return f


def save_case(db: Session, g: TaskGroup, role: str, user, s: TaskTestSpec, data: dict,
              case: TaskTestCase | None = None) -> TaskTestCase:
    need(role, "specs", "Viewers can only read this group.")
    title = clean_text(data.get("title"), 240) if (case is None or "title" in data) else case.title
    if len(title or "") < 3:
        raise HTTPException(status_code=400, detail="Give the test case a title (at least 3 characters).")
    if case is None:
        n = int(db.execute(select(func.max(TaskTestCase.number)).where(TaskTestCase.spec_id == s.id)).scalar() or 0) + 1
        case = TaskTestCase(spec_id=s.id, number=n, title=title)
        db.add(case)
    case.title = title
    if "steps" in data:
        case.steps = (data.get("steps") or "").strip()[:8000] or None
    if "expected" in data:
        case.expected = (data.get("expected") or "").strip()[:4000] or None
    s.updated_at = _now()
    db.flush()
    _log(db, g, user, "CASE_SAVED", f"{code('TS', s.number)} {code('TC', case.number, 2)} {title}", spec=s)
    db.commit()
    return case


def delete_case(db: Session, g: TaskGroup, role: str, user, s: TaskTestSpec, case: TaskTestCase) -> None:
    need(role, "specs", "Viewers can only read this group.")
    _log(db, g, user, "CASE_DELETED", f"{code('TS', s.number)} {code('TC', case.number, 2)}", spec=s)
    db.delete(case)
    db.commit()


def run_case(db: Session, g: TaskGroup, role: str, user, s: TaskTestSpec, case: TaskTestCase, result: str,
             note: str = "") -> None:
    need(role, "run_tests", "Viewers can only read this group.")
    if result not in RESULTS:
        raise HTTPException(status_code=400, detail=f"Result is one of: {', '.join(RESULTS)}.")
    note = (note or "").strip()[:2000]
    if result in ("Fail", "Blocked") and len(note) < MIN_REASON:
        raise HTTPException(status_code=400, detail="Say what failed (at least 5 characters).")
    case.last_result = result
    case.last_note = note or None
    case.last_run_at = _now()
    case.last_run_by_name = _who(user)
    db.add(TaskTestRun(case_id=case.id, result=result, note=note or None, run_by=user.id, run_by_name=_who(user)))
    s.updated_at = _now()
    _log(db, g, user, "TEST_RUN", f"{code('TS', s.number)} {code('TC', case.number, 2)}: {result}"
         + (f" — {note}" if note else ""), spec=s)
    if result == "Fail" and s.task_id:
        t = db.get(TaskItem, s.task_id)
        if t is not None and t.assignee_id:
            _tell(db, [t.assignee_id], user, f"Test failed: {code('TC', case.number, 2)} ({code('TS', s.number)})",
                  f"{_who(user)}: {case.title} failed — {note}", link_for(g.id, spec_id=s.id),
                  "task_group.test_failed", f"t{case.id}")
    db.commit()


# ------------------------------------------------------------------ traceability + dashboard

def coverage(db: Session, g: TaskGroup) -> dict:
    reqs = _items(db, g.id, "requirement")
    tasks = _items(db, g.id, "task")
    specs = list(db.execute(select(TaskTestSpec).where(TaskTestSpec.group_id == g.id)).scalars())
    cases = db.execute(select(TaskTestCase.spec_id, TaskTestCase.last_result).where(
        TaskTestCase.spec_id.in_([s.id for s in specs] or [0]))).all()
    by_spec: dict[int, list[str]] = {}
    for sid, res in cases:
        by_spec.setdefault(sid, []).append(res)
    task_by_id = {t.id: t for t in tasks}
    rows = []
    counts = {k: 0 for k in COVERAGE_WORDS}
    for r in reqs:
        rt = [t for t in tasks if t.requirement_id == r.id]
        rs = [s for s in specs if s.requirement_id == r.id or (s.task_id and s.task_id in {t.id for t in rt})]
        results = [res for s in rs for res in by_spec.get(s.id, [])]
        state = coverage_state([t.status for t in rt], results)
        counts[state] += 1
        rows.append({
            "id": r.id, "code": item_code("requirement", r.number), "title": r.title, "priority": r.priority,
            "state": state, "words": COVERAGE_WORDS[state],
            "tasks": [{"id": t.id, "code": item_code("task", t.number), "title": t.title, "status": t.status}
                      for t in rt],
            "specs": [{"id": s.id, "code": code("TS", s.number), "title": s.title,
                       "results": {x: by_spec.get(s.id, []).count(x) for x in RESULTS}} for s in rs],
        })
    loose = [{"id": t.id, "code": item_code("task", t.number), "title": t.title, "status": t.status}
             for t in tasks if not t.requirement_id]
    del task_by_id
    total = len(rows)
    return {"rows": rows, "counts": counts, "total": total, "tasks_without_requirement": loose,
            "covered_pct": round(counts["covered"] * 100 / total) if total else 0}


def dashboard(db: Session, g: TaskGroup) -> dict:
    tasks = _items(db, g.id, "task")
    rows = [serialize_item(t) for t in tasks]
    today = _today()
    counts = task_counts(rows, today)
    names = user_names(db, {t.assignee_id for t in tasks if t.assignee_id})
    per: dict = {}
    for t in tasks:
        k = t.assignee_id or 0
        p = per.setdefault(k, {"user_id": t.assignee_id, "name": names.get(t.assignee_id) or "Not given",
                               **{s: 0 for s in STATUSES}, "overdue": 0})
        p[t.status] = p.get(t.status, 0) + 1
        if t.due_date and t.status != "Completed" and t.due_date < today:
            p["overdue"] += 1
    codes = _codes(db, g.id)
    blocked = [{**serialize_item(t, names, codes=codes),
                "blocked_days": (today - t.blocked_since.date()).days if t.blocked_since else 0}
               for t in tasks if t.status == "Blocked"]
    blocked.sort(key=lambda r: -r["blocked_days"])
    overdue = [serialize_item(t, names, codes=codes) for t in tasks
               if t.due_date and t.status != "Completed" and t.due_date < today]
    overdue.sort(key=lambda r: r["due_date"])
    specs = list(db.execute(select(TaskTestSpec.id).where(TaskTestSpec.group_id == g.id)).scalars())
    results = list(db.execute(select(TaskTestCase.last_result).where(TaskTestCase.spec_id.in_(specs or [0]))).scalars())
    tests = {r: results.count(r) for r in RESULTS}
    ran = tests["Pass"] + tests["Fail"] + tests["Blocked"]
    return {"counts": counts, "people": sorted(per.values(), key=lambda p: p["name"].lower()),
            "blocked": blocked, "overdue": overdue, "tests": tests, "tests_total": len(results),
            "pass_pct": round(tests["Pass"] * 100 / ran) if ran else None,
            "coverage": {k: v for k, v in coverage(db, g).items() if k != "rows"}}


def activity(db: Session, g: TaskGroup, limit: int = 100) -> list[dict]:
    codes = _codes(db, g.id)
    rows = db.execute(select(TaskActivity).where(TaskActivity.group_id == g.id)
                      .order_by(TaskActivity.created_at.desc(), TaskActivity.id.desc()).limit(min(limit, 300))).scalars()
    return [{"action": a.action, "detail": a.detail, "user_name": a.user_name, "at": _iso(a.created_at),
             "item_id": a.item_id, "item_code": codes.get(a.item_id), "spec_id": a.spec_id} for a in rows]


def export_csv(db: Session, g: TaskGroup) -> str:
    items = _items(db, g.id)
    names = _names_for_items(db, items)
    codes = _codes(db, g.id)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Code", "Kind", "Title", "Status", "Priority", "Assignee", "Reviewer", "Due", "Requirement",
                "Blocked reason", "Created by", "Created", "Completed"])

    def safe(v):
        s = "" if v is None else str(v)
        return "'" + s if s[:1] in ("=", "+", "-", "@") else s
    for it in items:
        w.writerow([safe(x) for x in (
            item_code(it.kind, it.number), it.kind, it.title, it.status if it.kind == "task" else "", it.priority,
            names.get(it.assignee_id, ""), names.get(it.reviewer_id, ""), _iso(it.due_date) or "",
            codes.get(it.requirement_id, ""), it.blocked_reason or "", it.created_by_name or "",
            (_iso(it.created_at) or "")[:10], (_iso(it.completed_at) or "")[:10])])
    return buf.getvalue()


def summary(db: Session, user) -> dict:
    """The sidebar badge: my open tasks and reviews waiting on me across my groups."""
    gids = list(db.execute(select(TaskGroupMember.group_id).where(TaskGroupMember.user_id == user.id)).scalars())
    if not gids:
        return {"groups": 0, "open_mine": 0, "review_mine": 0, "blocked_mine": 0, "can_create": may_create(db, user)}
    rows = db.execute(select(TaskItem.status, TaskItem.assignee_id, TaskItem.reviewer_id).join(
        TaskGroup, TaskGroup.id == TaskItem.group_id).where(
        TaskItem.group_id.in_(gids), TaskItem.kind == "task", TaskGroup.archived_at.is_(None),
        TaskItem.status != "Completed")).all()
    return {"groups": len(gids),
            "open_mine": sum(1 for s, a, _ in rows if a == user.id),
            "review_mine": sum(1 for s, _, r in rows if s == "Code Review" and r == user.id),
            "blocked_mine": sum(1 for s, a, _ in rows if s == "Blocked" and a == user.id),
            "can_create": may_create(db, user)}


def run_blocked_alerts(db: Session, today: date | None = None) -> dict:
    """Daily: tasks blocked over BLOCKED_ALERT_DAYS days → the group's Owners / Managers."""
    today = today or _today()
    told = 0
    rows = list(db.execute(select(TaskItem).join(TaskGroup, TaskGroup.id == TaskItem.group_id).where(
        TaskItem.status == "Blocked", TaskItem.blocked_since.is_not(None), TaskGroup.archived_at.is_(None))).scalars())
    for t in rows:
        days = (today - t.blocked_since.date()).days
        if days < BLOCKED_ALERT_DAYS:
            continue
        g = db.get(TaskGroup, t.group_id)
        from services.notify import notify_user
        for uid in _lead_ids(db, t.group_id):
            try:
                with db.begin_nested():
                    notify_user(db, uid, f"Blocked {days} days: {item_code('task', t.number)}",
                                f"\"{t.title}\" in {g.name} has been blocked for {days} days — {t.blocked_reason or ''}",
                                link_for(t.group_id, t.id), event="task_group.blocked_long",
                                dedupe_key=f"task_group.blocked_long:{t.id}:{uid}:{today.isoformat()}")
                    told += 1
            except Exception:  # noqa: BLE001
                log.exception("blocked alert failed")
    db.commit()
    return {"told": told}
