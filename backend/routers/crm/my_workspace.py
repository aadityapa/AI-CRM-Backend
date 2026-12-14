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

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from crm_deps import CurrentUser, gated_read, gated_write, get_crm_db
from models import Employee
from routers.crm.bench import DOCX, ResumeIn, TaskIn, TaskUpdate, file_response
from schemas.common import envelope
from services import bench_desk as svc
from services import employee_portal as portal
from services import employee_resume as resume
from services.panel_interviews import link_login, my_employee_ids

router = APIRouter(prefix="/api/my-workspace", tags=["CRM: My Workspace (employee)"])

TAB = "my-workspace"
READ = gated_read(TAB)
WRITE = gated_write(TAB)
NOT_LINKED = ("Your login is not linked to an Employees record yet. Ask HR / Admin to open Access Control ▸ "
              "Users ▸ Manage ▸ \"Employees record\" and link (or create) your record — or to put this "
              "login's email on your Employees record.")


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
    emp = (linked or [e for e in emps if e])[0]
    # A match by email becomes a link by id (27 Nov 2026) — committed on its own so
    # a read-only request still records it and a later failure never undoes it.
    if not linked and link_login(db, emp, user):
        try:
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
    return emp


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
    from services import employee_team
    return envelope(data=person, meta={"linked": True, "today": today.isoformat(),
                                       "back_days": svc.ACTIVITY_BACK_DAYS,
                                       "earliest": (today - timedelta(days=svc.ACTIVITY_BACK_DAYS)).isoformat(),
                                       # 27 Nov 2026: a reporting manager gets My Team.
                                       "is_manager": employee_team.is_manager(db, emp)})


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
    return envelope(data=portal.overview(db, emp, person, {"percent": r["completeness"]["percent"]},
                                         login_email=user.email))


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
    return envelope(data=portal.interviews(db, _me(db, user), login_email=user.email))


@router.get("/interviews/{kind}/{item_id}")
def my_interview_report(kind: str, item_id: str, db: Session = Depends(get_crm_db),
                        user: CurrentUser = Depends(READ)):
    return envelope(data=portal.interview_report(db, _me(db, user), kind, item_id, login_email=user.email))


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


# ---------------------------------------------------- 27 Nov 2026: my own history + refer a friend
# services/employee_career.py · services/employee_referrals.py

class CareerEntryIn(BaseModel):
    kind: str = "project"
    title: str = Field(max_length=200)
    organisation: str | None = Field(default=None, max_length=200)
    role: str | None = Field(default=None, max_length=160)
    location: str | None = Field(default=None, max_length=120)
    start_date: str | None = None
    end_date: str | None = None
    is_current: bool = False
    description: str | None = Field(default=None, max_length=4000)
    skills: list[str] | str | None = None


class CareerEntryPatch(BaseModel):
    kind: str | None = None
    title: str | None = Field(default=None, max_length=200)
    organisation: str | None = Field(default=None, max_length=200)
    role: str | None = Field(default=None, max_length=160)
    location: str | None = Field(default=None, max_length=120)
    start_date: str | None = None
    end_date: str | None = None
    is_current: bool | None = None
    description: str | None = Field(default=None, max_length=4000)
    skills: list[str] | str | None = None


@router.get("/history")
def my_history(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    """Karnex project history (system-made, read-only here) + the entries the
    person wrote about themselves (`entries`, editable)."""
    from services import employee_career
    emp = _me(db, user)
    person = _private(svc.person(db, emp.id, svc.today_ist()))
    return envelope(data={"timeline": person.get("timeline") or [],
                          "entries": employee_career.list_entries(db, emp.id),
                          "kinds": [{"key": k, "label": v} for k, v in employee_career.KIND_LABELS.items()]},
                    meta={"max_entries": employee_career.MAX_ENTRIES})


@router.post("/history")
def my_history_add(payload: CareerEntryIn, db: Session = Depends(get_crm_db),
                   user: CurrentUser = Depends(WRITE)):
    from services import employee_career
    emp = _me(db, user)
    row = employee_career.create_entry(db, emp.id, payload.model_dump(), user)
    db.commit()
    return envelope(data=employee_career.serialize(row), message="Added to your history")


@router.put("/history/{entry_id}")
def my_history_edit(entry_id: int, payload: CareerEntryPatch, db: Session = Depends(get_crm_db),
                    user: CurrentUser = Depends(WRITE)):
    from services import employee_career
    emp = _me(db, user)
    row = employee_career.get_entry(db, entry_id, employee_id=emp.id)
    employee_career.update_entry(db, row, payload.model_dump(exclude_unset=True), user)
    db.commit()
    return envelope(data=employee_career.serialize(row), message="Saved")


@router.delete("/history/{entry_id}")
def my_history_delete(entry_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(WRITE)):
    from services import employee_career
    emp = _me(db, user)
    row = employee_career.get_entry(db, entry_id, employee_id=emp.id)
    employee_career.delete_entry(db, row)
    db.commit()
    return envelope(data={"id": entry_id}, message="Removed")


@router.get("/referrals")
def my_referrals(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    from services import employee_referrals
    emp = _me(db, user)
    rows = employee_referrals.list_referrals(db, emp)
    roles = portal.open_roles(db, emp, None)["roles"]
    return envelope(data=rows, meta={"counts": employee_referrals.referral_counts(db, emp),
                                     "positions": [{"id": r["id"], "title": r["title"], "location": r["location"],
                                                    "experience": r["experience"]} for r in roles]})


@router.post("/referrals")
def my_refer(
    friend_name: str = Form(..., max_length=200),
    friend_email: str = Form(..., max_length=255),
    friend_phone: str = Form("", max_length=32),
    requirement_id: int | None = Form(None),
    note: str = Form("", max_length=1000),
    experience: str = Form("", max_length=64),
    current_location: str = Form("", max_length=120),
    file: UploadFile | None = File(None),
    db: Session = Depends(get_crm_db), user: CurrentUser = Depends(WRITE),
):
    from services import careers, employee_referrals
    from services.crm_common import save_upload_hashed
    emp = _me(db, user)
    url = sha = None
    size = None
    if file is not None and (file.filename or "").strip():
        filename = (file.filename or "").lower()
        if not any(filename.endswith(ext) for ext in careers.ALLOWED_EXT):
            raise HTTPException(status_code=400, detail="The resume must be a PDF or Word file.")
        url, sha, size = save_upload_hashed(file, "resumes")
        if int(size or 0) > careers.MAX_RESUME_BYTES:
            raise HTTPException(status_code=400, detail="The resume is larger than 10 MB.")
    out = employee_referrals.refer(db, emp, user, name=friend_name, email=friend_email, phone=friend_phone,
                                   note=note, requirement_id=requirement_id or None, file_url=url,
                                   file_sha256=sha, file_size=size, experience=experience,
                                   current_location=current_location)
    return envelope(data=out, message=f"Thank you — {out['friend_name']} is with TA now")


# ---------------------------------------------------- 27 Nov 2026: My Team (reporting managers)
# services/employee_team.py — the people whose Employees record names this
# person as reporting manager (and their people): their tracking, tasks, log.


@router.get("/team")
def my_team(search: str = "", flag: str = "", db: Session = Depends(get_crm_db),
            user: CurrentUser = Depends(READ)):
    from services import employee_team
    emp = _me(db, user)
    return envelope(data=employee_team.team(db, emp, search=search, flag=flag))


@router.get("/team/{employee_id}")
def my_team_member(employee_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    from services import employee_team
    emp = _me(db, user)
    return envelope(data=employee_team.member_detail(db, emp, employee_id))


# 14 Dec 2026: a reporting manager sees everything their people see of
# themselves — AI interview reports (question by question), applications and
# skill training plans. Same readers as the person's own pages; 404 outside the team.
@router.get("/team/{employee_id}/interviews")
def my_team_member_interviews(employee_id: int, db: Session = Depends(get_crm_db),
                              user: CurrentUser = Depends(READ)):
    from services import employee_team
    member = employee_team.member(db, _me(db, user), employee_id)
    return envelope(data=portal.interviews(db, member, login_email=employee_team.login_email(db, member)))


@router.get("/team/{employee_id}/interviews/{kind}/{item_id}")
def my_team_member_interview_report(employee_id: int, kind: str, item_id: str,
                                    db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    from services import employee_team
    member = employee_team.member(db, _me(db, user), employee_id)
    return envelope(data=portal.interview_report(db, member, kind, item_id,
                                                 login_email=employee_team.login_email(db, member)))


@router.get("/team/{employee_id}/applications")
def my_team_member_applications(employee_id: int, db: Session = Depends(get_crm_db),
                                user: CurrentUser = Depends(READ)):
    from services import employee_team
    return envelope(data=portal.applications(db, employee_team.member(db, _me(db, user), employee_id)))


@router.get("/team/{employee_id}/training")
def my_team_member_training(employee_id: int, db: Session = Depends(get_crm_db),
                            user: CurrentUser = Depends(READ)):
    from services import employee_team
    return envelope(data=portal.training(db, employee_team.member(db, _me(db, user), employee_id)))


@router.get("/team/{employee_id}/resume")
def my_team_member_resume(employee_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    from services import employee_team
    emp = _me(db, user)
    member = employee_team.member(db, emp, employee_id)
    return envelope(data=resume.load(db, member))


@router.get("/team/{employee_id}/resume.docx")
def my_team_member_resume_docx(employee_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    from services import employee_team
    data = resume.load(db, employee_team.member(db, _me(db, user), employee_id))["data"]
    return file_response(resume.render_docx(data), data.get("name"), "docx", DOCX)


@router.get("/team/{employee_id}/resume.pdf")
def my_team_member_resume_pdf(employee_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    from services import employee_team
    data = resume.load(db, employee_team.member(db, _me(db, user), employee_id))["data"]
    return file_response(resume.render_pdf(data), data.get("name"), "pdf", "application/pdf")


@router.post("/team/{employee_id}/tasks")
def my_team_assign(employee_id: int, payload: TaskIn, db: Session = Depends(get_crm_db),
                   user: CurrentUser = Depends(WRITE)):
    from services import employee_team
    emp = _me(db, user)
    t = employee_team.assign_task(db, emp, employee_id, user, title=payload.title, details=payload.details,
                                  priority=payload.priority, due_date=payload.due_date)
    db.commit()
    return envelope(data=svc.task_out(t), message="Task assigned")


@router.put("/team/tasks/{task_id}")
def my_team_task_edit(task_id: int, payload: TaskUpdate, db: Session = Depends(get_crm_db),
                      user: CurrentUser = Depends(WRITE)):
    from services import employee_team
    emp = _me(db, user)
    t = employee_team.change_task(db, emp, task_id, user, **payload.model_dump(exclude_unset=True))
    db.commit()
    return envelope(data=svc.task_out(t), message="Task updated")


@router.delete("/team/tasks/{task_id}")
def my_team_task_delete(task_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(WRITE)):
    from services import employee_team
    emp = _me(db, user)
    employee_team.remove_task(db, emp, task_id)
    db.commit()
    return envelope(data={"id": task_id}, message="Task removed")


# ---------------------------------------------------- 9 Dec 2026: My details
# The person adds their own skills, contact, education and previous companies —
# the same HR records RMG's Bench & Deployed page reads
# (services/employee_self_profile.py).
from services import employee_self_profile as selfp  # noqa: E402


class BasicsIn(BaseModel):
    skills: list[str] | None = None
    phone: str | None = Field(default=None, max_length=32)
    personal_email: str | None = Field(default=None, max_length=255)
    based_location: str | None = Field(default=None, max_length=120)


class EducationIn(BaseModel):
    course: str = Field(max_length=255)
    specialization: str | None = Field(default=None, max_length=255)
    university: str | None = Field(default=None, max_length=255)
    city: str | None = Field(default=None, max_length=120)
    start: date | None = None
    end: date | None = None


class ExperienceIn(BaseModel):
    company: str = Field(max_length=255)
    title: str | None = Field(default=None, max_length=255)
    city: str | None = Field(default=None, max_length=120)
    current: bool = False
    # "from" is a Python keyword — the JSON key stays "from".
    start: date | None = Field(default=None, alias="from")
    end: date | None = Field(default=None, alias="to")

    model_config = {"populate_by_name": True}

    def as_data(self) -> dict:
        return {"company": self.company, "title": self.title, "city": self.city,
                "current": self.current, "from": self.start, "to": self.end}


@router.get("/profile")
def my_profile(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    return envelope(data=selfp.profile(db, _me(db, user)))


@router.put("/profile")
def my_profile_save(payload: BasicsIn, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(WRITE)):
    emp = _me(db, user)
    changed = selfp.update_basics(emp, payload.model_dump(exclude_unset=True))
    db.commit()
    return envelope(data=selfp.profile(db, emp),
                    message=("Saved — " + ", ".join(changed) + " updated") if changed else "Nothing changed")


@router.post("/profile/education")
def my_education_add(payload: EducationIn, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(WRITE)):
    emp = _me(db, user)
    selfp.save_education(db, emp, payload.model_dump(), None, svc.today_ist())
    db.commit()
    return envelope(data=selfp.profile(db, emp), message="Education added")


@router.put("/profile/education/{row_id}")
def my_education_edit(row_id: int, payload: EducationIn, db: Session = Depends(get_crm_db),
                      user: CurrentUser = Depends(WRITE)):
    emp = _me(db, user)
    selfp.save_education(db, emp, payload.model_dump(), row_id, svc.today_ist())
    db.commit()
    return envelope(data=selfp.profile(db, emp), message="Education updated")


@router.delete("/profile/education/{row_id}")
def my_education_delete(row_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(WRITE)):
    from models.hr import EmployeeEducation
    emp = _me(db, user)
    selfp.delete_row(db, emp, EmployeeEducation, row_id, "Education entry")
    db.commit()
    return envelope(data=selfp.profile(db, emp), message="Education removed")


@router.post("/profile/experience")
def my_experience_add(payload: ExperienceIn, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(WRITE)):
    emp = _me(db, user)
    selfp.save_experience(db, emp, payload.as_data(), None, svc.today_ist())
    db.commit()
    return envelope(data=selfp.profile(db, emp), message="Previous company added")


@router.put("/profile/experience/{row_id}")
def my_experience_edit(row_id: int, payload: ExperienceIn, db: Session = Depends(get_crm_db),
                       user: CurrentUser = Depends(WRITE)):
    emp = _me(db, user)
    selfp.save_experience(db, emp, payload.as_data(), row_id, svc.today_ist())
    db.commit()
    return envelope(data=selfp.profile(db, emp), message="Previous company updated")


@router.delete("/profile/experience/{row_id}")
def my_experience_delete(row_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(WRITE)):
    from models.hr import EmployeeExperienceDetail
    emp = _me(db, user)
    selfp.delete_row(db, emp, EmployeeExperienceDetail, row_id, "Previous company")
    db.commit()
    return envelope(data=selfp.profile(db, emp), message="Previous company removed")
