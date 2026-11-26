"""Bench & Deployed — RMG / GM / CEO (23 Nov 2026). See `services/bench_desk.py`.

`GET /api/bench?view=bench|deployed&search=&skill=&bucket=&flag=` · `GET /api/bench/{id}` ·
tasks `POST /api/bench/{id}/tasks` · `PUT|DELETE /api/bench/tasks/{task_id}` ·
resume `GET|PUT /api/bench/{id}/resume` · `GET /api/bench/{id}/resume.docx|.pdf`.
Groups (24 Nov 2026): `GET|POST /api/bench/groups` · `PUT|DELETE /api/bench/groups/{id}` ·
`POST /api/bench/move {employee_ids, group_id|null, note}` (null = back on the bench pool).

Gate: the `bench` tab — RMG by role, a template / custom role granting it, or
whoever screens as RMG (the GM custom role, `screener_or`); Admin / CEO always.
Literal routes (`/tasks/{id}`) are declared before `/{employee_id}`.
"""
from __future__ import annotations

from datetime import date
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from crm_deps import CurrentUser, gated_read, gated_write, get_crm_db, get_current_user, screener_or
from schemas.common import envelope
from services import bench_desk as svc
from services import employee_resume as resume

router = APIRouter(prefix="/api/bench", tags=["CRM: Bench & Deployed"])

TAB = "bench"
BENCH_READ = screener_or(gated_read(TAB, "RMG"))
BENCH_WRITE = screener_or(gated_write(TAB, "RMG"))


def _or_employees(gate, mode: str):
    """Groups are also managed from the Employees list (26 Nov 2026, user ask:
    "a Management group in the deployment dropdown so the bench count is
    right") — HR, or a role with the Employees tab at `mode`, files people
    there too. Everyone the bench gate admits is unchanged."""
    other = (gated_write if mode == "edit" else gated_read)("employees", "HR")

    def dep(user: CurrentUser = Depends(get_current_user), db: Session = Depends(get_crm_db)) -> CurrentUser:
        try:
            return gate(user, db)
        except HTTPException as exc:
            if exc.status_code != 403:
                raise
            return other(user, db)
    return dep


GROUP_READ = _or_employees(BENCH_READ, "view")
GROUP_WRITE = _or_employees(BENCH_WRITE, "edit")

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


class TaskIn(BaseModel):
    title: str = Field(max_length=200)
    details: str | None = Field(default=None, max_length=4000)
    priority: str = "Medium"
    due_date: date | None = None


class TaskUpdate(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    details: str | None = Field(default=None, max_length=4000)
    priority: str | None = None
    due_date: date | None = None
    status: str | None = None
    progress_note: str | None = Field(default=None, max_length=4000)


class GroupIn(BaseModel):
    name: str = Field(max_length=80)
    description: str | None = Field(default=None, max_length=300)
    color: str = "slate"
    counts_as_bench: bool = False


class GroupUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    description: str | None = Field(default=None, max_length=300)
    color: str | None = None
    counts_as_bench: bool | None = None


class MoveIn(BaseModel):
    employee_ids: list[int] = Field(default_factory=list)
    group_id: int | None = None
    note: str | None = Field(default=None, max_length=500)


class ResumeIn(BaseModel):
    data: dict
    note: str | None = Field(default=None, max_length=300)


def file_response(content: bytes, name: str, ext: str, media: str) -> Response:
    fname = f"{resume.file_stem(name)}.{ext}"
    ascii_name = fname.encode("ascii", "ignore").decode() or f"Resume.{ext}"
    return Response(content=content, media_type=media, headers={
        "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(fname)}"})


@router.get("")
def bench_list(view: str = Query("bench"), search: str = Query(""), skill: str = Query(""),
               bucket: str = Query(""), flag: str = Query(""), group_id: int | None = Query(None),
               db: Session = Depends(get_crm_db), user: CurrentUser = Depends(BENCH_READ)):
    data = svc.people(db, view, search=search, skill=skill, bucket=bucket, flag=flag, group_id=group_id)
    db.commit()  # the seeded groups on a fresh database
    return envelope(data=data["rows"], meta={"counts": data["counts"], "skills": data["skills"],
                                             "today": data["today"], "view": view,
                                             "buckets": list(svc.BENCH_BUCKETS), "groups": data["groups"],
                                             "suggestions": data["suggestions"],
                                             "colors": list(svc.GROUP_COLORS)})


@router.get("/groups")
def bench_groups(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(GROUP_READ)):
    rows = svc.groups_list(db)
    db.commit()
    return envelope(data=rows, meta={"colors": list(svc.GROUP_COLORS)})


@router.post("/groups")
def bench_create_group(payload: GroupIn, db: Session = Depends(get_crm_db),
                       user: CurrentUser = Depends(GROUP_WRITE)):
    g = svc.create_group(db, user, **payload.model_dump())
    db.commit()
    return envelope(data=svc.group_out(g), message=f"Group “{g.name}” created")


@router.put("/groups/{group_id}")
def bench_update_group(group_id: int, payload: GroupUpdate, db: Session = Depends(get_crm_db),
                       user: CurrentUser = Depends(GROUP_WRITE)):
    g = svc.update_group(db, group_id, **payload.model_dump(exclude_unset=True))
    db.commit()
    return envelope(data=svc.group_out(g), message="Group updated")


@router.delete("/groups/{group_id}")
def bench_delete_group(group_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(GROUP_WRITE)):
    n = svc.delete_group(db, group_id)
    db.commit()
    return envelope(data={"id": group_id, "returned": n},
                    message="Group deleted" + (f" — {n} back on the bench pool" if n else ""))


@router.post("/move")
def bench_move(payload: MoveIn, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(GROUP_WRITE)):
    out = svc.move_people(db, payload.employee_ids, payload.group_id, user, payload.note)
    db.commit()
    return envelope(data=out, message=out["message"])


# ---------------------------------------------------------------- insights (25 Nov 2026)

from services import bench_insights as insights_svc  # noqa: E402


class ShareResumeIn(BaseModel):
    user_ids: list[int] = Field(default_factory=list)
    requirement_id: int | None = None
    note: str | None = Field(default=None, max_length=1000)


@router.get("/insights")
def bench_insights(rolloff_days: int = Query(60), db: Session = Depends(get_crm_db),
                   user: CurrentUser = Depends(BENCH_READ)):
    """Bench cost a day, 30+ days, upcoming roll-offs matched to positions, skill gap."""
    return envelope(insights_svc.insights(db, rolloff_days=rolloff_days))


@router.get("/sales-people")
def bench_sales_people(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(BENCH_READ)):
    return envelope(insights_svc.sales_people(db))


@router.post("/{employee_id}/share-resume")
def bench_share_resume(employee_id: int, body: ShareResumeIn, request: Request, db: Session = Depends(get_crm_db),
                       user: CurrentUser = Depends(BENCH_WRITE)):
    out = insights_svc.share_resume(db, employee_id, user, user_ids=body.user_ids,
                                    requirement_id=body.requirement_id, note=body.note, request=request)
    db.commit()
    return envelope(out, message=f"Resume sent to {out['sent']} Sales person(s)")


@router.put("/tasks/{task_id}")
def bench_update_task(task_id: int, payload: TaskUpdate, db: Session = Depends(get_crm_db),
                      user: CurrentUser = Depends(BENCH_WRITE)):
    t = svc.update_task(db, task_id, user, **payload.model_dump(exclude_unset=True))
    db.commit()
    return envelope(data=svc.task_out(t), message="Task updated")


@router.delete("/tasks/{task_id}")
def bench_delete_task(task_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(BENCH_WRITE)):
    svc.delete_task(db, task_id)
    db.commit()
    return envelope(data=None, message="Task deleted")


@router.get("/{employee_id}")
def bench_person(employee_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(BENCH_READ)):
    return envelope(data=svc.person(db, employee_id))


@router.post("/{employee_id}/tasks")
def bench_add_task(employee_id: int, payload: TaskIn, db: Session = Depends(get_crm_db),
                   user: CurrentUser = Depends(BENCH_WRITE)):
    t = svc.create_task(db, employee_id, user, title=payload.title, details=payload.details,
                        priority=payload.priority, due_date=payload.due_date)
    db.commit()
    return envelope(data=svc.task_out(t), message="Task assigned")


@router.get("/{employee_id}/resume")
def bench_resume(employee_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(BENCH_READ)):
    return envelope(data=resume.load(db, svc._employee(db, employee_id)))


@router.put("/{employee_id}/resume")
def bench_save_resume(employee_id: int, payload: ResumeIn, db: Session = Depends(get_crm_db),
                      user: CurrentUser = Depends(BENCH_WRITE)):
    emp = svc._employee(db, employee_id)
    resume.save(db, emp, payload.data, user, payload.note)
    db.commit()
    return envelope(data=resume.load(db, emp), message="Resume saved")


@router.get("/{employee_id}/resume.docx")
def bench_resume_docx(employee_id: int, db: Session = Depends(get_crm_db),
                      user: CurrentUser = Depends(BENCH_READ)):
    data = resume.load(db, svc._employee(db, employee_id))["data"]
    return file_response(resume.render_docx(data), data.get("name"), "docx", DOCX)


@router.get("/{employee_id}/resume.pdf")
def bench_resume_pdf(employee_id: int, db: Session = Depends(get_crm_db),
                     user: CurrentUser = Depends(BENCH_READ)):
    data = resume.load(db, svc._employee(db, employee_id))["data"]
    return file_response(resume.render_pdf(data), data.get("name"), "pdf", "application/pdf")
