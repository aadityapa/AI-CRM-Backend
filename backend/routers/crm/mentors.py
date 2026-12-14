"""Mentors, check-ins and the readiness meter (11 Dec 2026).

* `GET /api/my-workspace/readiness` · `GET /api/my-workspace/mentor` — the person's own.
* `GET /api/my-workspace/mentees` — the people this login mentors (+ this week's state).
* `GET /api/mentors/{employee_id}` — a person's mentor card + readiness (staff who may see them).
* `PUT /api/mentors/{employee_id}` `{mentor_employee_id, note}` · `DELETE …` — assign / end.
* `POST /api/mentors/{employee_id}/checkins` — this week's check-in (mentor, RM, HR, RMG).
* `GET /api/mentors/options` — employees who can be a mentor.
"""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from crm_deps import CurrentUser, get_crm_db, get_current_user
from models import Designation, Employee
from schemas.common import envelope
from services import mentors as svc

router = APIRouter(tags=["CRM: Mentors"])


def _employee(db: Session, employee_id: int) -> Employee:
    emp = db.get(Employee, employee_id)
    if emp is None:
        raise HTTPException(status_code=404, detail="Employee not found")
    return emp


def _may_view(db: Session, user, emp: Employee) -> bool:
    if svc.may_manage(db, user, emp):
        return True
    me = svc.my_employee(db, user)
    if me is None:
        return False
    link = svc.current(db, emp.id)
    return me.id == emp.id or (link is not None and link.mentor_employee_id == me.id)


def _me(db: Session, user) -> Employee:
    me = svc.my_employee(db, user)
    if me is None:
        raise HTTPException(status_code=404, detail="Your login is not linked to an Employees record yet.")
    return me


# ------------------------------------------------------------------ the person's own

@router.get("/api/my-workspace/readiness")
def my_readiness(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(get_current_user)):
    me = _me(db, user)
    return envelope(data=svc.readiness(db, me, getattr(user, "email", None)))


@router.get("/api/my-workspace/mentor")
def my_mentor(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(get_current_user)):
    me = _me(db, user)
    return envelope(data=svc.card(db, me))


@router.get("/api/my-workspace/mentees")
def my_mentees(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(get_current_user)):
    me = svc.my_employee(db, user)
    if me is None:
        return envelope(data=[], meta={"week_start": svc.week_start(svc._today()).isoformat()})
    return envelope(data=svc.mentees(db, me), meta={"week_start": svc.week_start(svc._today()).isoformat(),
                                                     "rating_words": svc.RATING_WORDS})


# ------------------------------------------------------------------ staff

@router.get("/api/mentors/options")
def mentor_options(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(get_current_user)):
    desig = {d.id: d.name for d in db.execute(select(Designation)).scalars()}
    rows = db.execute(select(Employee).where(Employee.is_active.is_(True)).order_by(Employee.first_name)).scalars()
    return envelope(data=[{"id": e.id, "name": svc._name(e), "code": e.employee_code,
                           "designation": desig.get(e.designation_id)} for e in rows])


@router.get("/api/mentors/{employee_id}")
def person_mentor(employee_id: int, db: Session = Depends(get_crm_db),
                  user: CurrentUser = Depends(get_current_user)):
    emp = _employee(db, employee_id)
    if not _may_view(db, user, emp):
        raise HTTPException(status_code=404, detail="Employee not found")
    data = svc.card(db, emp)
    data["readiness"] = svc.readiness(db, emp)
    data["can"] = {"manage": svc.may_manage(db, user, emp), "checkin": svc.may_write_checkin(db, user, emp)}
    data["rating_words"] = svc.RATING_WORDS
    return envelope(data=data)


class AssignIn(BaseModel):
    mentor_employee_id: int
    note: str | None = Field(default=None, max_length=500)


@router.put("/api/mentors/{employee_id}")
def assign_mentor(employee_id: int, body: AssignIn, db: Session = Depends(get_crm_db),
                  user: CurrentUser = Depends(get_current_user)):
    emp = _employee(db, employee_id)
    if not svc.may_manage(db, user, emp):
        raise HTTPException(status_code=403, detail="HR, RMG or the reporting manager assigns a mentor.")
    mentor = _employee(db, body.mentor_employee_id)
    svc.assign(db, user, emp, mentor, body.note)
    db.commit()
    return envelope(data=svc.card(db, emp), message=f"{svc._name(mentor)} is now {svc._name(emp)}'s mentor")


@router.delete("/api/mentors/{employee_id}")
def end_mentor(employee_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(get_current_user)):
    emp = _employee(db, employee_id)
    if not svc.may_manage(db, user, emp):
        raise HTTPException(status_code=403, detail="HR, RMG or the reporting manager changes the mentor.")
    svc.end(db, emp)
    db.commit()
    return envelope(data=svc.card(db, emp), message="Mentor removed")


class CheckinIn(BaseModel):
    rating: int = Field(ge=1, le=5)
    went_well: str | None = Field(default=None, max_length=2000)
    to_improve: str | None = Field(default=None, max_length=2000)
    next_goal: str | None = Field(default=None, max_length=1000)
    week: date | None = None


@router.post("/api/mentors/{employee_id}/checkins")
def write_checkin(employee_id: int, body: CheckinIn, db: Session = Depends(get_crm_db),
                  user: CurrentUser = Depends(get_current_user)):
    emp = _employee(db, employee_id)
    if not svc.may_write_checkin(db, user, emp):
        raise HTTPException(status_code=403, detail="Only the mentor, the reporting manager, HR or RMG writes it.")
    row = svc.save_checkin(db, user, emp, rating=body.rating, went_well=body.went_well,
                           to_improve=body.to_improve, next_goal=body.next_goal, week=body.week)
    db.commit()
    return envelope(data=svc.checkin_out(row), message="Check-in saved")
