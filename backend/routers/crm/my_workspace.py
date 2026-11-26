"""My Workspace — every employee's own login (23 Nov 2026).

The person logs their daily activity, moves the tasks RMG gave them, and keeps
their resume in the company format. Admin creates the login in Access Control ▸
Users and ticks the seeded **Employee** role (0157), which grants only this tab;
the login IS the Employees record whose `user_id` is the login, else whose
official mailbox is the login's email (`panel_interviews.my_employee_ids`).

`GET /api/my-workspace` · `PUT /api/my-workspace/activity/{day}` ·
`PUT /api/my-workspace/tasks/{task_id}` · `GET|PUT /api/my-workspace/resume` ·
`GET /api/my-workspace/resume.docx|.pdf`.
25 Nov 2026 — the employee portal: `GET /home` · `GET /opportunities` · `POST /opportunities/{id}/apply`
· `GET /applications` · `GET /interviews` · `GET /interviews/{kind}/{id}` · `GET /training`.

Gate: the `my-workspace` tab with no role names — an untemplated login of any CRM
role passes; WHAT they see is only their own record (404 otherwise).
"""
from __future__ import annotations

from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from crm_deps import CurrentUser, gated_read, gated_write, get_crm_db
from models import Employee
from routers.crm.bench import DOCX, ResumeIn, file_response
from schemas.common import envelope
from services import bench_desk as svc
from services import employee_portal as portal
from services import employee_resume as resume
from services.panel_interviews import my_employee_ids

router = APIRouter(prefix="/api/my-workspace", tags=["CRM: My Workspace (employee)"])

TAB = "my-workspace"
READ = gated_read(TAB)
WRITE = gated_write(TAB)
NOT_LINKED = ("Your login is not linked to an Employees record yet — ask HR to add your official "
              "email to your Employees record (or link the login there).")


class ActivityIn(BaseModel):
    summary: str = Field(max_length=6000)
    hours: float | None = None
    task_ids: list[int] = []


class MyTaskIn(BaseModel):
    status: str | None = None
    progress_note: str | None = Field(default=None, max_length=4000)


def _me(db: Session, user) -> Employee:
    ids = my_employee_ids(db, user)
    if not ids:
        raise HTTPException(status_code=404, detail=NOT_LINKED)
    emps = [db.get(Employee, i) for i in ids]
    linked = [e for e in emps if e and e.user_id == getattr(user, "id", None)]
    return (linked or [e for e in emps if e])[0]


#: Never in the person's own view: billing, and the desk's internal filing.
PRIVATE_KEYS = ("group", "suggested_group", "has_login")


def _private(row: dict) -> dict:
    """The person's own view never carries billing rates (25 Nov 2026: nor the
    RMG desk's internal groups)."""
    out = {k: v for k, v in row.items() if k not in PRIVATE_KEYS}
    out["timeline"] = [{k: v for k, v in t.items() if k not in ("billing_rate", "billing_unit")}
                       for t in row.get("timeline", [])]
    return out


@router.get("")
def my_workspace(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    try:
        emp = _me(db, user)
    except HTTPException as exc:
        if exc.status_code == 404:
            return envelope(data=None, meta={"linked": False, "message": NOT_LINKED})
        raise
    today = svc.today_ist()
    person = _private(svc.person(db, emp.id, today))
    r = resume.load(db, emp)
    person["resume"] = {"percent": r["completeness"]["percent"], "missing": r["completeness"]["missing"],
                        "saved": r["saved"], "updated_at": r["updated_at"]}
    return envelope(data=person, meta={"linked": True, "today": today.isoformat(),
                                       "back_days": svc.ACTIVITY_BACK_DAYS,
                                       "earliest": (today - timedelta(days=svc.ACTIVITY_BACK_DAYS)).isoformat()})


@router.put("/activity/{day}")
def my_activity(day: date, payload: ActivityIn, db: Session = Depends(get_crm_db),
                user: CurrentUser = Depends(WRITE)):
    emp = _me(db, user)
    row = svc.save_activity(db, emp.id, user, day=day, summary=payload.summary, hours=payload.hours,
                            task_ids=payload.task_ids)
    db.commit()
    return envelope(data=svc.activity_out(row), message="Saved — thank you")


@router.put("/tasks/{task_id}")
def my_task(task_id: int, payload: MyTaskIn, db: Session = Depends(get_crm_db),
            user: CurrentUser = Depends(WRITE)):
    emp = _me(db, user)
    t = svc.employee_update_task(db, task_id, [emp.id], user, status=payload.status,
                                 progress_note=payload.progress_note)
    db.commit()
    return envelope(data=svc.task_out(t), message="Task updated")


# ---------------------------------------------------- 25 Nov 2026: the employee portal
# Home figures · open positions (title + JD only) + Apply · my applications ·
# my AI interview reports · my training. services/employee_portal.py.

class ApplyIn(BaseModel):
    note: str | None = Field(default=None, max_length=1000)


@router.get("/home")
def my_home(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    emp = _me(db, user)
    today = svc.today_ist()
    person = svc.person(db, emp.id, today)
    r = resume.load(db, emp)
    return envelope(data=portal.overview(db, emp, person, {"percent": r["completeness"]["percent"]}))


@router.get("/opportunities")
def my_opportunities(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    emp = _me(db, user)
    r = resume.load(db, emp)
    # resume_percent (26 Nov 2026): the employee's Opportunities page shows the
    # same list outside My Workspace and needs the "finish your resume" figure.
    return envelope(data=portal.open_roles(db, emp, r["data"]),
                    meta={"resume_ready_pct": portal.RESUME_READY_PCT,
                          "resume_percent": r["completeness"]["percent"]})


@router.post("/opportunities/{requirement_id}/apply")
def my_apply(requirement_id: int, payload: ApplyIn, db: Session = Depends(get_crm_db),
             user: CurrentUser = Depends(WRITE)):
    emp = _me(db, user)
    out = portal.apply(db, emp, user, requirement_id, payload.note)
    return envelope(data=out, message=f"Applied to {out['title'] or 'the position'} — TA will be in touch")


@router.get("/applications")
def my_applications(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    return envelope(data=portal.applications(db, _me(db, user)))


@router.get("/interviews")
def my_interviews(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    return envelope(data=portal.interviews(db, _me(db, user)))


@router.get("/interviews/{kind}/{item_id}")
def my_interview_report(kind: str, item_id: int, db: Session = Depends(get_crm_db),
                        user: CurrentUser = Depends(READ)):
    return envelope(data=portal.interview_report(db, _me(db, user), kind, item_id))


@router.get("/training")
def my_training(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    return envelope(data=portal.training(db, _me(db, user)))


@router.get("/resume")
def my_resume(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    return envelope(data=resume.load(db, _me(db, user)))


@router.put("/resume")
def my_save_resume(payload: ResumeIn, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(WRITE)):
    emp = _me(db, user)
    resume.save(db, emp, payload.data, user, payload.note)
    db.commit()
    return envelope(data=resume.load(db, emp), message="Resume saved")


@router.get("/resume.docx")
def my_resume_docx(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    data = resume.load(db, _me(db, user))["data"]
    return file_response(resume.render_docx(data), data.get("name"), "docx", DOCX)


@router.get("/resume.pdf")
def my_resume_pdf(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    data = resume.load(db, _me(db, user))["data"]
    return file_response(resume.render_pdf(data), data.get("name"), "pdf", "application/pdf")
