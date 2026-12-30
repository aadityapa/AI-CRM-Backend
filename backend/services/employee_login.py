"""An employee's Status and their Orbit login are one switch (30 Dec 2026, user ask).

HR sets a person Inactive on the Employees record (or the daily job does, the day
after the last working day) and their Orbit login is switched off in the same save:
no second visit to Access Control. Everywhere the status changes calls
`status_changed`: the Employees page, the exit date, the Excel upload, the daily
`employee_separations` job and a re-hire.

The rules:

* WHOSE login: linked to the record (`employees.user_id`), or signing in with its
  official / personal email. A login another employee record is linked to, or that
  another ACTIVE record of the same person uses (re-hired on a new record), is
  never touched.
* A login holding Admin / CEO is switched off only when an Admin / CEO made the
  change, never the last one and never your own. Otherwise it stays on and the
  Admins are told.
* Set Active again → only a login THIS switch turned off comes back (HR undoing a
  mistake). One an Admin deactivated by hand stays off.

Every change is on the login's History (Access Control ▸ Audit log). Nothing here
commits: the caller does, so an Excel preview changes nothing.
"""
from __future__ import annotations

import logging

import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.orm import Session

from models import Employee

logger = logging.getLogger("karnex.crm.employee_login")

#: `user_access_log.subject_type` of a change made here — how "turned off by HR" is known later.
BY_STATUS = "employee"
ADMIN_LEFT_EVENT = "employee.admin_login_left_on"


def _clean(v) -> str:
    return str(v or "").strip().lower()


def _mails(*values) -> set[str]:
    return {m for m in map(_clean, values) if "@" in m}


def _employees(db: Session) -> list:
    return db.execute(select(Employee.id, Employee.user_id, Employee.email, Employee.personal_email, Employee.is_active)).all()


def _logins(db: Session) -> list[dict]:
    """Every application login (candidates' interview accounts are left out)."""
    return [{"id": int(r["id"]), "username": r["username"], "active": bool(r["is_active"]), "mails": _mails(r["email"], r["username"])}
            for r in db.execute(sa.text("SELECT id, username, email, COALESCE(is_active, TRUE) AS is_active "
                                        "FROM registration_data WHERE LOWER(role) = 'hr' "
                                        "OR id IN (SELECT user_id FROM user_roles) "
                                        "OR id IN (SELECT user_id FROM user_custom_roles) "
                                        "OR id IN (SELECT user_id FROM employees WHERE user_id IS NOT NULL)")).mappings()]


def owners(logins: list[dict], employees: list) -> dict[int, list]:
    """PURE. login id → the employee rows that are this person. A linked record wins;
    without one, every record carrying the login's email."""
    linked: dict[int, list] = {}
    by_mail: dict[str, list] = {}
    for e in employees:
        if e.user_id:
            linked.setdefault(int(e.user_id), []).append(e)
        for m in _mails(e.email, e.personal_email):
            by_mail.setdefault(m, []).append(e)
    out = {}
    for u in logins:
        mine = {e.id: e for e in linked.get(u["id"], [])}
        same_mail = {e.id: e for m in u["mails"] for e in by_mail.get(m, [])}
        # Linked to a record: a second record with the same email still counts as the person
        # (re-hired), but a record linked to somebody else's login does not.
        mine.update({i: e for i, e in same_mail.items() if not e.user_id or int(e.user_id) == u["id"]})
        out[u["id"]] = list(mine.values())
    return out


def logins_of(db: Session, emp: Employee) -> list[dict]:
    """This person's logins; `shared` = another ACTIVE employee record uses it too."""
    db.flush()
    logins, people = _logins(db), _employees(db)
    own = owners(logins, people)
    return [{**u, "shared": any(e.is_active and e.id != emp.id for e in own[u["id"]])}
            for u in logins if any(e.id == emp.id for e in own[u["id"]])]


def login_state(db: Session, emp: Employee) -> dict | None:
    """What the Employees page prints: `{username, active}` or None without a login."""
    mine = sorted(logins_of(db, emp), key=lambda u: (not u["active"], u["id"]))
    return {"username": mine[0]["username"], "active": mine[0]["active"]} if mine else None


def _name(emp: Employee) -> str:
    return " ".join(x for x in (emp.first_name, emp.last_name) if x) or emp.email or f"#{emp.id}"


def _set(db: Session, user_id: int, active: bool) -> None:
    db.execute(sa.text("UPDATE registration_data SET is_active = :a WHERE id = :i"), {"a": active, "i": user_id})


def _tell_admins(db: Session, emp: Employee, username: str) -> None:
    from services.notify import notify_roles
    try:
        with db.begin_nested():
            notify_roles(db, ["Admin", "CEO"], f"Switch off the Orbit login of {_name(emp)}?",
                         f"{_name(emp)} is Inactive on Employees, but the login {username} holds Admin / CEO, so it was "
                         "left on. An Admin can deactivate it in Access Control ▸ Users ▸ Manage.",
                         "/admin/?view=crm&p=users", event=ADMIN_LEFT_EVENT,
                         dedupe_prefix=f"admin_login_left:{emp.id}")
    except Exception:  # noqa: BLE001
        logger.warning("could not tell the Admins about login %s", username, exc_info=True)


def switch_off(db: Session, emp: Employee, actor=None, *, reason: str = "") -> dict:
    """Turn the person's logins off. `{"off": [usernames], "left_on": [(username, why)]}`."""
    from services import access_audit as audit
    from services.requirement_assignments import release_user
    from services.users_admin import active_admin_ids

    off, left_on = [], []
    actor_id = getattr(actor, "id", None)
    why = reason or "Set Inactive on the Employees record"
    for u in logins_of(db, emp):
        if not u["active"]:
            continue
        if u["shared"]:
            left_on.append((u["username"], "another active employee record uses it"))
            continue
        if actor_id is not None and int(actor_id) == u["id"]:
            left_on.append((u["username"], "you cannot switch off your own login"))
            continue
        admins = active_admin_ids(db)
        if u["id"] in admins and (not getattr(actor, "is_admin", False) or len(admins) <= 1):
            left_on.append((u["username"], "it holds Admin / CEO — an Admin has to do it"))
            _tell_admins(db, emp, u["username"])
            continue
        before = {**audit.snapshot(db, u["id"]), "portal_access": bool(emp.portal_access)}
        _set(db, u["id"], False)
        try:
            with db.begin_nested():               # off every sourcing team, like Deactivate does
                release_user(db, u["id"], why, actor_id)
        except Exception:  # noqa: BLE001 — the login must still go off
            logger.warning("login %s: sourcing teams not released", u["id"], exc_info=True)
        audit.record(db, actor=actor, action="user.deactivated", target_user_id=u["id"], before=before,
                     after=audit.snapshot(db, u["id"]), reason=why, subject_type=BY_STATUS, subject_id=emp.id,
                     subject_name=_name(emp), summary="Login switched off — Inactive on Employees", commit=False)
        off.append(u["username"])
    if not left_on:
        emp.portal_access = False
    return {"off": off, "left_on": left_on}


def switch_on(db: Session, emp: Employee, actor=None) -> list[str]:
    """Active again: bring back only what `switch_off` turned off. Returns the usernames."""
    from models import UserAccessLog
    from services import access_audit as audit

    on = []
    for u in logins_of(db, emp):
        if u["active"]:
            continue
        last = db.execute(select(UserAccessLog).where(
            UserAccessLog.target_user_id == u["id"], UserAccessLog.action.in_(("user.deactivated", "user.activated")),
        ).order_by(UserAccessLog.id.desc()).limit(1)).scalar_one_or_none()
        if last is None or last.action != "user.deactivated" or last.subject_type != BY_STATUS:
            continue
        before = audit.snapshot(db, u["id"])
        if {"Admin", "CEO"} & set(before.get("roles") or []) and not getattr(actor, "is_admin", False):
            continue
        _set(db, u["id"], True)
        if (last.before or {}).get("portal_access"):
            emp.portal_access = True
        audit.record(db, actor=actor, action="user.activated", target_user_id=u["id"], before=before,
                     after=audit.snapshot(db, u["id"]), subject_type=BY_STATUS, subject_id=emp.id,
                     subject_name=_name(emp), summary="Login switched back on — Active again on Employees", commit=False)
        on.append(u["username"])
    return on


def status_changed(db: Session, emp: Employee, was_active: bool, actor=None, *, reason: str = "") -> str:
    """Call after `emp.is_active` was set, before the commit. Returns the words for the
    reply ("" when the status did not change or there is no login). A failure here never
    loses HR's save: it is logged and said in the words."""
    if bool(was_active) == bool(emp.is_active):
        return ""
    try:
        with db.begin_nested():
            if emp.is_active:
                on = switch_on(db, emp, actor)
                return f"Orbit login {', '.join(on)} is on again" if on else ""
            r = switch_off(db, emp, actor, reason=reason)
    except Exception:  # noqa: BLE001
        logger.exception("employee %s: Orbit login not changed with the status", emp.id)
        return "their Orbit login could not be changed — check it in Access Control ▸ Users"
    words = [f"Orbit login {', '.join(r['off'])} switched off"] if r["off"] else []
    return "; ".join(words + [f"login {name} left on ({why})" for name, why in r["left_on"]])


# ------------------------------------------------------------------ people who left before 30 Dec 2026

def left_logins(db: Session) -> dict[int, int]:
    """Logins that still work although every employee record of the person is Inactive.
    login id → employee id."""
    logins = [u for u in _logins(db) if u["active"]]
    own = owners(logins, _employees(db))
    return {u["id"]: own[u["id"]][0].id for u in logins if own[u["id"]] and not any(e.is_active for e in own[u["id"]])}


def switch_off_left(db: Session, user_ids: list[int], actor) -> dict:
    """Access Control ▸ Users ▸ "Left Karnex": switch the picked logins off in one go."""
    left, off, left_on = left_logins(db), [], []
    for uid in dict.fromkeys(int(i) for i in user_ids):
        emp = db.get(Employee, left[uid]) if uid in left else None
        if emp is None:
            continue
        r = switch_off(db, emp, actor, reason="Left Karnex (Inactive on Employees)")
        off += r["off"]; left_on += r["left_on"]
    return {"off": off, "left_on": left_on}
