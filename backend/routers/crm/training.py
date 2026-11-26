"""Training plans — approach → train → re-interview (25 Nov 2026).
See `services/training_plans.py`.

    GET    /api/training/meta                         templates, trainers, statuses, analytics
    GET    /api/training/plans                        ?status=&employee_id=&candidate_id=&trainer_user_id=&search=
    POST   /api/training/plans                        {employee_id|candidate_id, skills, target_date, …}
    GET    /api/training/plans/{id}                   the plan page (tasks, interviews, before → after, positions)
    PUT    /api/training/plans/{id}
    POST   /api/training/plans/{id}/tasks             one My Workspace task per skill (employee plans)
    POST   /api/training/plans/{id}/interviews        {kind practice|re_interview, template_job_id, skills?, scheduled_at?, email?}
    DELETE /api/training/plans/{id}/interviews/{iv}   cancel a scheduled one
    POST   /api/training/plans/{id}/close             {outcome passed|not_yet|closed, note}
    POST   /api/training/plans/{id}/reopen
    GET    /api/training/analytics

Gate: the Bench & Deployed tab (RMG by role, a grant, or whoever screens as RMG —
the GM); Admin / CEO always. Literal paths come before `/plans/{id}`.
"""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from crm_deps import CurrentUser, gated_read, gated_write, get_crm_db, screener_or
from schemas.common import envelope
from services import training_plans as svc

router = APIRouter(prefix="/api/training", tags=["CRM: Training plans"])

READ = screener_or(gated_read("bench", "RMG"))
WRITE = screener_or(gated_write("bench", "RMG"))


class SkillIn(BaseModel):
    name: str = Field(max_length=120)
    current: int | None = None
    target: int | None = None


class PlanIn(BaseModel):
    employee_id: int | None = None
    candidate_id: int | None = None
    title: str | None = Field(default=None, max_length=200)
    skills: list[SkillIn] = Field(default_factory=list)
    target_date: date | None = None
    trainer_user_id: int | None = None
    requirement_id: int | None = None
    source: str = "manual"
    notes: str | None = Field(default=None, max_length=4000)
    add_tasks: bool = True


class PlanUpdate(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    skills: list[SkillIn] | None = None
    target_date: date | None = None
    trainer_user_id: int | None = None
    requirement_id: int | None = None
    notes: str | None = Field(default=None, max_length=4000)


class TasksIn(BaseModel):
    skills: list[str] | None = None


class InterviewIn(BaseModel):
    kind: str = "re_interview"
    template_job_id: str = Field(max_length=128)
    skills: list[str] | None = None
    scheduled_at: str | None = Field(default=None, max_length=32)
    email: str | None = Field(default=None, max_length=255)
    send_email: bool = True


class CloseIn(BaseModel):
    outcome: str
    note: str | None = Field(default=None, max_length=2000)


def _trainers(db: Session, user: CurrentUser) -> list[dict]:
    ids: set[int] = {int(user.id)} if getattr(user, "id", None) else set()
    try:
        from services.action_permissions import user_ids_who_may
        ids |= {int(i) for i in user_ids_who_may(db, "profile.rmg_screening")}
    except Exception:  # noqa: BLE001
        pass
    from services.revenue_report import _user_names
    names = _user_names(db, ids)
    return sorted(({"id": i, "name": names.get(i, f"User #{i}")} for i in ids), key=lambda r: r["name"].lower())


@router.get("/meta")
def meta(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    return envelope({"templates": svc.templates(), "trainers": _trainers(db, user),
                     "statuses": [{"key": k, "label": svc.STATUS_LABELS[k]} for k in svc.STATUSES],
                     "pass_score": svc.PASS_SCORE, "communication_ok": svc.COMM_OK,
                     "max_skills": svc.MAX_SKILLS})


@router.get("/analytics")
def analytics(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    return envelope(svc.analytics(db))


@router.get("/plans")
def list_plans(status: str = "", employee_id: int | None = Query(None), candidate_id: int | None = Query(None),
               trainer_user_id: int | None = Query(None), search: str = "",
               db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    out = svc.list_plans(db, status=status, employee_id=employee_id, candidate_id=candidate_id,
                         trainer_user_id=trainer_user_id, search=search)
    return envelope(out["rows"], meta={"counts": out["counts"], "total": len(out["rows"])})


@router.post("/plans")
def create_plan(body: PlanIn, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(WRITE)):
    p = svc.create_plan(db, user, employee_id=body.employee_id, candidate_id=body.candidate_id, title=body.title,
                        skills=[s.model_dump() for s in body.skills], target_date=body.target_date,
                        trainer_user_id=body.trainer_user_id, requirement_id=body.requirement_id,
                        source=body.source, notes=body.notes, add_tasks=body.add_tasks)
    db.commit()
    extra = " — a task per skill is on their My Workspace" if p.employee_id and body.add_tasks else ""
    return envelope(svc.plan_detail(db, p.id), message=f"Training plan created{extra}")


@router.get("/plans/{plan_id}")
def get_plan(plan_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    return envelope(svc.plan_detail(db, plan_id))


@router.put("/plans/{plan_id}")
def update_plan(plan_id: int, body: PlanUpdate, db: Session = Depends(get_crm_db),
                user: CurrentUser = Depends(WRITE)):
    p = svc._plan(db, plan_id)
    changes = body.model_dump(exclude_unset=True)
    if "skills" in changes and changes["skills"] is not None:
        changes["skills"] = [s for s in changes["skills"]]
    svc.update_plan(db, p, user, **changes)
    db.commit()
    return envelope(svc.plan_detail(db, plan_id), message="Plan saved")


@router.post("/plans/{plan_id}/tasks")
def add_tasks(plan_id: int, body: TasksIn, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(WRITE)):
    p = svc._plan(db, plan_id)
    n = svc.add_training_tasks(db, p, user, body.skills)
    db.commit()
    return envelope(svc.plan_detail(db, plan_id),
                    message=f"{n} task(s) added to their My Workspace" if n else "Every skill already has a task")


@router.post("/plans/{plan_id}/interviews")
def schedule_interview(plan_id: int, body: InterviewIn, request: Request, db: Session = Depends(get_crm_db),
                       user: CurrentUser = Depends(WRITE)):
    p = svc._plan(db, plan_id)
    res = svc.schedule_interview(db, p, user, kind=body.kind, template_job_id=body.template_job_id,
                                 skills=body.skills, scheduled_at=body.scheduled_at, email=body.email,
                                 send_email=body.send_email, request=request)
    db.commit()
    what = "Practice interview" if body.kind == "practice" else "Re-interview"
    mail = " and the link was emailed" if res["mailed"] else " — copy the link to them"
    return envelope({**res, "plan": svc.plan_detail(db, plan_id)}, message=f"{what} scheduled{mail}")


@router.delete("/plans/{plan_id}/interviews/{interview_id}")
def cancel_interview(plan_id: int, interview_id: int, db: Session = Depends(get_crm_db),
                     user: CurrentUser = Depends(WRITE)):
    p = svc._plan(db, plan_id)
    svc.cancel_interview(db, p, interview_id)
    db.commit()
    return envelope(svc.plan_detail(db, plan_id), message="Interview cancelled")


@router.post("/plans/{plan_id}/close")
def close_plan(plan_id: int, body: CloseIn, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(WRITE)):
    p = svc._plan(db, plan_id)
    svc.close_plan(db, p, user, body.outcome, body.note)
    db.commit()
    return envelope(svc.plan_detail(db, plan_id), message=f"Plan marked {svc.STATUS_LABELS[p.status]}")


@router.post("/plans/{plan_id}/reopen")
def reopen_plan(plan_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(WRITE)):
    p = svc._plan(db, plan_id)
    svc.reopen_plan(db, p, user)
    db.commit()
    return envelope(svc.plan_detail(db, plan_id), message="Plan reopened")
