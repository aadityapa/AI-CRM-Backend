"""An employee fills in their own details from My Workspace (9 Dec 2026).

User ask: RMG sees Skills · Before Karnex · Education · Contact on the Bench &
Deployed person page, but an Employee login had no way to add them. These
helpers write the SAME HR records those cards read (`employees.skills`,
`employees.phone / personal_email / based_location`, `employee_education`,
`employee_experience_details`), so whatever the person adds shows on RMG's
page, the Employees record and the resume prefill at once.

Only the caller's own record is ever touched (the router resolves it). The
official email, Emp ID, designation, CTC and every job field stay HR's.
"""
from __future__ import annotations

import re
from datetime import date

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from models import Employee
from models.hr import EmployeeEducation, EmployeeExperienceDetail

MAX_SKILLS = 40
MAX_ROWS = 20
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PHONE = re.compile(r"^[+\d][\d\s\-()]{6,19}$")


def _iso(d):
    return d.isoformat() if d else None


def clean_skills(raw) -> list[str]:
    """Trim, drop blanks and repeats (case-insensitive), keep the order. PURE."""
    out: list[str] = []
    seen: set[str] = set()
    for s in raw or []:
        name = re.sub(r"\s+", " ", str(s or "")).strip()[:60]
        if name and name.lower() not in seen:
            seen.add(name.lower())
            out.append(name)
    if len(out) > MAX_SKILLS:
        raise HTTPException(status_code=400, detail=f"Keep it to {MAX_SKILLS} skills.")
    return out


def date_problem(start: date | None, end: date | None, today: date) -> str | None:
    """PURE: the one dates rule for education and previous jobs."""
    if start and start > today:
        return "The start date cannot be in the future."
    if end and end > today:
        return "The end date cannot be in the future — leave it blank if you are still there."
    if start and end and end < start:
        return "The end date is before the start date."
    return None


def profile(db: Session, emp: Employee) -> dict:
    edu = db.execute(select(EmployeeEducation).where(EmployeeEducation.employee_id == emp.id)
                     .order_by(EmployeeEducation.end_date.desc().nullslast())).scalars().all()
    exp = db.execute(select(EmployeeExperienceDetail).where(EmployeeExperienceDetail.employee_id == emp.id)
                     .order_by(EmployeeExperienceDetail.date_of_joining.desc().nullslast())).scalars().all()
    return {
        "skills": [s for s in (emp.skills or []) if isinstance(s, str)],
        "phone": emp.phone, "personal_email": emp.personal_email, "official_email": emp.email,
        "based_location": emp.based_location,
        "education": [education_out(e) for e in edu],
        "previous_companies": [experience_out(x) for x in exp],
    }


def education_out(e: EmployeeEducation) -> dict:
    return {"id": e.id, "course": e.course, "specialization": e.branch_specialization,
            "university": e.university, "city": e.city, "start": _iso(e.start_date), "end": _iso(e.end_date)}


def experience_out(x: EmployeeExperienceDetail) -> dict:
    return {"id": x.id, "company": x.company_name, "title": x.job_title, "current": bool(x.currently_working),
            "city": x.city, "from": _iso(x.date_of_joining), "to": _iso(x.date_of_relieving)}


def update_basics(emp: Employee, fields: dict) -> list[str]:
    """Only the keys sent change; a blank clears phone / personal email / based at."""
    changed: list[str] = []
    if "skills" in fields:
        emp.skills = clean_skills(fields["skills"]); changed.append("skills")
    if "phone" in fields:
        v = (fields["phone"] or "").strip()
        if v and not _PHONE.match(v):
            raise HTTPException(status_code=400, detail="That mobile number does not look right.")
        emp.phone = v or None; changed.append("mobile")
    if "personal_email" in fields:
        v = (fields["personal_email"] or "").strip().lower()
        if v and not _EMAIL.match(v):
            raise HTTPException(status_code=400, detail="That personal email does not look right.")
        if v and v == (emp.email or "").lower():
            raise HTTPException(status_code=400, detail="That is your official email — add a personal one.")
        emp.personal_email = v or None; changed.append("personal email")
    if "based_location" in fields:
        emp.based_location = ((fields["based_location"] or "").strip()[:120]) or None; changed.append("location")
    return changed


def _count(db, model, emp_id) -> int:
    return len(db.execute(select(model.id).where(model.employee_id == emp_id)).all())


def save_education(db: Session, emp: Employee, data: dict, row_id: int | None, today: date) -> EmployeeEducation:
    course = (data.get("course") or "").strip()[:255]
    if not course:
        raise HTTPException(status_code=400, detail="Type the course or degree (e.g. B.E. Electronics).")
    p = date_problem(data.get("start"), data.get("end"), today)
    if p:
        raise HTTPException(status_code=400, detail=p)
    if row_id is None:
        if _count(db, EmployeeEducation, emp.id) >= MAX_ROWS:
            raise HTTPException(status_code=400, detail=f"Keep it to {MAX_ROWS} entries.")
        row = EmployeeEducation(employee_id=emp.id, course=course)
        db.add(row)
    else:
        row = db.get(EmployeeEducation, row_id)
        if not row or row.employee_id != emp.id:
            raise HTTPException(status_code=404, detail="Education entry not found")
        row.course = course
    row.branch_specialization = (data.get("specialization") or "").strip()[:255] or None
    row.university = (data.get("university") or "").strip()[:255] or None
    row.city = (data.get("city") or "").strip()[:120] or None
    row.start_date, row.end_date = data.get("start"), data.get("end")
    db.flush()
    return row


def save_experience(db: Session, emp: Employee, data: dict, row_id: int | None, today: date) -> EmployeeExperienceDetail:
    company = (data.get("company") or "").strip()[:255]
    if not company:
        raise HTTPException(status_code=400, detail="Type the company name.")
    current = bool(data.get("current"))
    end = None if current else data.get("to")
    p = date_problem(data.get("from"), end, today)
    if p:
        raise HTTPException(status_code=400, detail=p)
    if row_id is None:
        if _count(db, EmployeeExperienceDetail, emp.id) >= MAX_ROWS:
            raise HTTPException(status_code=400, detail=f"Keep it to {MAX_ROWS} entries.")
        row = EmployeeExperienceDetail(employee_id=emp.id, company_name=company)
        db.add(row)
    else:
        row = db.get(EmployeeExperienceDetail, row_id)
        if not row or row.employee_id != emp.id:
            raise HTTPException(status_code=404, detail="Previous company not found")
        row.company_name = company
    row.job_title = (data.get("title") or "").strip()[:255] or None
    row.city = (data.get("city") or "").strip()[:120] or None
    row.currently_working = current
    row.date_of_joining, row.date_of_relieving = data.get("from"), end
    db.flush()
    return row


def delete_row(db: Session, emp: Employee, model, row_id: int, what: str) -> None:
    row = db.get(model, row_id)
    if not row or row.employee_id != emp.id:
        raise HTTPException(status_code=404, detail=f"{what} not found")
    db.delete(row)
    db.flush()
