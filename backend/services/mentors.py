"""Mentors, weekly check-ins and the "ready for a project" meter (11 Dec 2026).

* A trainee / intern (anyone, really) gets ONE mentor at a time — a senior employee.
  HR, RMG / GM or the person's reporting manager assigns it; changing the mentor ends
  the old link (kept for history).
* Each week the mentor (or the reporting manager) writes a short check-in: a 1–5
  rating, what went well, what to improve, the goal for next week. One per person per
  week (Monday); writing again the same week replaces it. The trainee sees it on Home.
  Friday reminder job `mentor_checkin_reminders` nudges a mentor who has not written.
* `readiness(db, emp)` turns courses, training tests, AI interviews, skills, resume and
  the mentor's rating into one 0–100 meter (`readiness_rules.score`) with what is left.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from models import Employee, EmployeeMentor, MentorCheckin
from services import readiness_rules

log = logging.getLogger("karnex.mentors")

RATING_WORDS = {1: "Needs a lot of help", 2: "Below where they should be", 3: "On track",
                4: "Doing well", 5: "Excellent"}


def _today() -> date:
    from services.bench_desk import today_ist
    return today_ist()


def week_start(d: date) -> date:
    """Monday of the week holding `d`. PURE."""
    return d - timedelta(days=d.weekday())


def _name(emp: Employee | None) -> str:
    if emp is None:
        return ""
    return " ".join(p for p in (emp.first_name, emp.last_name) if p) or emp.email


# ------------------------------------------------------------------ who may do what

def my_employee(db: Session, user) -> Employee | None:
    from services.panel_interviews import my_employee_ids
    ids = my_employee_ids(db, user)
    return db.get(Employee, ids[0]) if ids else None


def is_in_my_team(db: Session, user, emp: Employee) -> bool:
    me = my_employee(db, user)
    if me is None:
        return False
    from services.employee_team import team_ids
    try:
        return emp.id in team_ids(db, me)
    except Exception:  # noqa: BLE001
        return emp.reporting_manager_id == me.id


def may_manage(db: Session, user, emp: Employee) -> bool:
    """Assign / change a mentor: Admin / CEO, HR, RMG (or whoever screens as RMG, the
    GM), or the person's reporting manager."""
    if getattr(user, "is_admin", False) or user.has_any("HR", "RMG"):
        return True
    try:
        from services.action_permissions import screens_as_rmg
        if screens_as_rmg(db, user):
            return True
    except Exception:  # noqa: BLE001
        pass
    return is_in_my_team(db, user, emp)


def may_write_checkin(db: Session, user, emp: Employee) -> bool:
    """The current mentor, the reporting manager, or someone who may manage mentors."""
    link = current(db, emp.id)
    me = my_employee(db, user)
    if link is not None and me is not None and link.mentor_employee_id == me.id:
        return True
    return may_manage(db, user, emp)


# ------------------------------------------------------------------ links

def current(db: Session, employee_id: int) -> EmployeeMentor | None:
    try:
        return db.execute(select(EmployeeMentor).where(
            EmployeeMentor.employee_id == employee_id, EmployeeMentor.ended_at.is_(None))
            .order_by(EmployeeMentor.id.desc())).scalars().first()
    except Exception:  # noqa: BLE001 - a database before 0176
        return None


def assign(db: Session, user, emp: Employee, mentor: Employee, note: str | None = None) -> EmployeeMentor:
    if mentor.id == emp.id:
        raise HTTPException(status_code=400, detail="A person cannot be their own mentor.")
    if not mentor.is_active:
        raise HTTPException(status_code=400, detail="Pick an active employee as the mentor.")
    old = current(db, emp.id)
    if old is not None and old.mentor_employee_id == mentor.id:
        raise HTTPException(status_code=409, detail=f"{_name(mentor)} is already the mentor.")
    today = _today()
    if old is not None:
        old.ended_at = today
    link = EmployeeMentor(employee_id=emp.id, mentor_employee_id=mentor.id, note=(note or "").strip() or None,
                          assigned_by=getattr(user, "id", None),
                          assigned_by_name=(getattr(user, "full_name", "") or getattr(user, "username", ""))[:160],
                          started_at=today)
    db.add(link)
    db.flush()
    _tell_assigned(db, emp, mentor, user)
    return link


def end(db: Session, emp: Employee) -> None:
    link = current(db, emp.id)
    if link is None:
        raise HTTPException(status_code=404, detail="No mentor to remove.")
    link.ended_at = _today()


def _tell_assigned(db: Session, emp: Employee, mentor: Employee, actor) -> None:
    from services.notify import notify_employee
    try:
        with db.begin_nested():
            notify_employee(db, mentor, f"You are now {_name(emp)}'s mentor",
                            f"Please meet {_name(emp)} each week and write a short check-in "
                            f"(rating + what to improve) on My mentees.", "my-mentees",
                            actor=actor, event="mentor.assigned",
                            dedupe_key=f"mentor.assigned:{emp.id}:{mentor.id}:{_today()}")
            notify_employee(db, emp, f"Your mentor is {_name(mentor)}",
                            f"{_name(mentor)} will guide you and write a short check-in every week. "
                            f"You will see it on your Home page.", "", actor=actor, event="mentor.assigned",
                            dedupe_key=f"mentor.you:{emp.id}:{mentor.id}:{_today()}")
    except Exception:  # noqa: BLE001
        log.exception("mentor notice failed")


# ------------------------------------------------------------------ check-ins

def save_checkin(db: Session, user, emp: Employee, *, rating: int, went_well: str | None,
                 to_improve: str | None, next_goal: str | None, week: date | None = None) -> MentorCheckin:
    if not (1 <= int(rating) <= 5):
        raise HTTPException(status_code=400, detail="Rating must be 1 to 5.")
    texts = [(t or "").strip() for t in (went_well, to_improve, next_goal)]
    if sum(len(t) for t in texts) < 10:
        raise HTTPException(status_code=400, detail="Write a few words — what went well or what to improve.")
    wk = week_start(week or _today())
    if wk > week_start(_today()):
        raise HTTPException(status_code=400, detail="A check-in is for this week or a week gone by.")
    link = current(db, emp.id)
    row = db.execute(select(MentorCheckin).where(MentorCheckin.employee_id == emp.id,
                                                 MentorCheckin.week_start == wk)).scalars().first()
    if row is None:
        row = MentorCheckin(employee_id=emp.id, week_start=wk)
        db.add(row)
    row.mentor_employee_id = link.mentor_employee_id if link else None
    row.rating = int(rating)
    row.went_well, row.to_improve, row.next_goal = (t or None for t in texts)
    row.written_by = getattr(user, "id", None)
    row.written_by_name = (getattr(user, "full_name", "") or getattr(user, "username", ""))[:160]
    row.updated_at = datetime.now(timezone.utc)
    db.flush()
    from services.notify import notify_employee
    try:
        with db.begin_nested():
            notify_employee(db, emp, "Your weekly check-in is in",
                            f"{row.written_by_name or 'Your mentor'} rated your week {row.rating} of 5 "
                            f"({RATING_WORDS[row.rating]}). Open Home to read it.", "",
                            actor=user, event="mentor.checkin",
                            dedupe_key=f"mentor.checkin:{emp.id}:{wk.isoformat()}")
    except Exception:  # noqa: BLE001
        log.exception("check-in notice failed")
    return row


def checkin_out(c: MentorCheckin, names: dict[int, str] | None = None) -> dict:
    return {"id": c.id, "week_start": c.week_start.isoformat(), "rating": c.rating,
            "rating_words": RATING_WORDS.get(c.rating, ""), "went_well": c.went_well,
            "to_improve": c.to_improve, "next_goal": c.next_goal,
            "mentor_employee_id": c.mentor_employee_id,
            "mentor_name": (names or {}).get(c.mentor_employee_id) if c.mentor_employee_id else None,
            "written_by_name": c.written_by_name,
            "updated_at": c.updated_at.isoformat() if c.updated_at else None}


def checkins(db: Session, employee_id: int, limit: int = 12) -> list[dict]:
    try:
        rows = db.execute(select(MentorCheckin).where(MentorCheckin.employee_id == employee_id)
                          .order_by(MentorCheckin.week_start.desc()).limit(limit)).scalars().all()
    except Exception:  # noqa: BLE001
        return []
    ids = {r.mentor_employee_id for r in rows if r.mentor_employee_id}
    names = {e.id: _name(e) for e in db.execute(select(Employee).where(Employee.id.in_(ids))).scalars()} if ids else {}
    return [checkin_out(r, names) for r in rows]


def card(db: Session, emp: Employee) -> dict:
    """The mentor block for a person's page: who, since when, this week written or not,
    the last few check-ins."""
    link = current(db, emp.id)
    mentor = db.get(Employee, link.mentor_employee_id) if link else None
    items = checkins(db, emp.id, 8)
    wk = week_start(_today()).isoformat()
    return {
        "mentor": ({"id": mentor.id, "name": _name(mentor), "email": mentor.email,
                    "since": link.started_at.isoformat() if link and link.started_at else None,
                    "note": link.note, "assigned_by_name": link.assigned_by_name} if mentor else None),
        "this_week_done": bool(items and items[0]["week_start"] == wk),
        "week_start": wk, "checkins": items,
        "average": (round(sum(c["rating"] for c in items[:4]) / len(items[:4]), 1) if items else None),
    }


def mentees(db: Session, mentor: Employee) -> list[dict]:
    try:
        links = db.execute(select(EmployeeMentor).where(
            EmployeeMentor.mentor_employee_id == mentor.id, EmployeeMentor.ended_at.is_(None))).scalars().all()
    except Exception:  # noqa: BLE001
        return []
    out = []
    wk = week_start(_today())
    for link in links:
        emp = db.get(Employee, link.employee_id)
        if emp is None or not emp.is_active:
            continue
        items = checkins(db, emp.id, 4)
        out.append({"id": emp.id, "name": _name(emp), "code": emp.employee_code, "since": link.started_at.isoformat(),
                    "this_week_done": bool(items and items[0]["week_start"] == wk.isoformat()),
                    "last": items[0] if items else None, "readiness": readiness(db, emp, brief=True)})
    out.sort(key=lambda r: (r["this_week_done"], r["name"]))
    return out


def run_checkin_reminders(db: Session, today: date | None = None) -> dict:
    """Friday onwards: tell each mentor who has not written this week's check-in."""
    today = today or _today()
    if today.weekday() < 4:
        return {"reminded": 0, "skipped": "not Friday yet"}
    wk = week_start(today)
    from services.notify import notify_employee
    reminded = 0
    by_mentor: dict[int, list[str]] = {}
    for link in db.execute(select(EmployeeMentor).where(EmployeeMentor.ended_at.is_(None))).scalars():
        done = db.execute(select(MentorCheckin.id).where(MentorCheckin.employee_id == link.employee_id,
                                                         MentorCheckin.week_start == wk)).first()
        if done:
            continue
        emp = db.get(Employee, link.employee_id)
        if emp is not None and emp.is_active:
            by_mentor.setdefault(link.mentor_employee_id, []).append(_name(emp))
    for mentor_id, names in by_mentor.items():
        mentor = db.get(Employee, mentor_id)
        if mentor is None or not mentor.is_active:
            continue
        try:
            with db.begin_nested():
                notify_employee(db, mentor, "Weekly check-in due",
                                f"Please write this week's check-in for {', '.join(names)}.", "my-mentees",
                                event="mentor.checkin_due",
                                dedupe_key=f"mentor.checkin_due:{mentor_id}:{wk.isoformat()}")
                reminded += 1
        except Exception:  # noqa: BLE001
            log.exception("check-in reminder failed")
    db.commit()
    return {"reminded": reminded}


# ------------------------------------------------------------------ the readiness meter

def readiness_facts(db: Session, emp: Employee, login_email: str | None = None) -> dict:
    facts: dict = {}
    try:
        from services.training_learning import for_employee, test_results
        courses = for_employee(db, emp.id, employee_view=True)
        if courses:
            facts["courses_total"] = len(courses)
            facts["courses_percent"] = sum(float(c.get("percent") or 0) for c in courses) / len(courses)
        summ = (test_results(db, emp.id) or {}).get("summary") or {}
        facts["tests_taken"] = int(summ.get("tests") or 0)
        facts["tests_average"] = summ.get("average")
    except Exception:  # noqa: BLE001
        log.exception("readiness: training facts failed for %s", emp.id)
    try:
        from services.employee_portal import interviews
        done = [i for i in interviews(db, emp, login_email)
                if i.get("status") == "completed" and not i.get("voided") and i.get("overall") is not None]
        facts["interviews_done"] = len(done)
        facts["interview_best"] = max((float(i["overall"]) for i in done), default=None)
    except Exception:  # noqa: BLE001
        log.exception("readiness: interview facts failed for %s", emp.id)
    resume_data = None
    try:
        from services import employee_resume
        loaded = employee_resume.load(db, emp)
        resume_data = loaded.get("data")
        facts["resume_percent"] = (loaded.get("completeness") or {}).get("percent")
    except Exception:  # noqa: BLE001
        log.exception("readiness: resume failed for %s", emp.id)
    try:
        from services.employee_portal import person_skills
        facts["skills_count"] = len(person_skills(emp, resume_data))
    except Exception:  # noqa: BLE001
        facts["skills_count"] = len([s for s in (emp.skills or []) if s]) if isinstance(emp.skills, list) else 0
    link = current(db, emp.id)
    facts["has_mentor"] = link is not None
    recent = checkins(db, emp.id, 4)
    facts["mentor_rating"] = (sum(c["rating"] for c in recent) / len(recent)) if recent else None
    return facts


def readiness(db: Session, emp: Employee, login_email: str | None = None, *, brief: bool = False) -> dict:
    out = readiness_rules.score(readiness_facts(db, emp, login_email))
    if brief:
        return {"total": out["total"], "level": out["level"]}
    return out
