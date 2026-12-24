"""The employee's training and the Report Manager's view (3 Dec 2026).
See `services/training_learning.py`. Every route answers for the caller's own
Employees record (My Workspace login); the team routes only for people under the
caller (`employee_team.member` — 404 otherwise).

    GET  /api/my-workspace/learning                          my courses, module by module
    POST /api/my-workspace/learning/progress/{id}/open       I opened the module (files signed)
    POST /api/my-workspace/learning/progress/{id}/complete   a module with no files and no test
    POST /api/my-workspace/learning/progress/{id}/files/{key}/open      I opened this file
    POST /api/my-workspace/learning/progress/{id}/files/{key}/complete  "I've finished it" on a file
                                                             whose test is not ready → RMG told (nothing moves)
    GET  /api/my-workspace/learning/results                  my own tests, question by question
    POST /api/my-workspace/learning/progress/{id}/test[?file_key=]      start a file's test (or the
                                                             module's final test) → questions (no answers)
    POST /api/my-workspace/learning/attempts/{id}            {answers: {question id: option}} → result
    GET  /api/my-workspace/learning/catalogue                courses to give (managers only)
    GET  /api/my-workspace/learning/team-overview            my team, one row a person (10 Dec 2026)
    POST /api/my-workspace/learning/team/{employee_id}/remind  nudge them to continue (10 Dec 2026)
    GET  /api/my-workspace/learning/team/{employee_id}       a team member's training
    POST /api/my-workspace/learning/team/{employee_id}       give them a course / modules
    GET  /api/my-workspace/learning/team/{employee_id}/results  their tests, question by question
    DELETE /api/my-workspace/learning/team/assignments/{id}  cancel what I gave
    PUT    /api/my-workspace/learning/team/assignments/{id}/order  {ids} reorder what I gave
"""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from crm_deps import CurrentUser, gated_read, gated_write, get_crm_db
from models.training_library import TrainingAssignment
from routers.crm.my_workspace import _me
from schemas.common import envelope
from services import employee_team as team
from services import training_learning as learning
from services import training_library as lib

router = APIRouter(prefix="/api/my-workspace/learning", tags=["CRM: My Workspace — training"])

READ = gated_read("my-workspace")
WRITE = gated_write("my-workspace")


class AttemptIn(BaseModel):
    answers: dict[str, int | None] = Field(default_factory=dict)


class TeamAssignIn(BaseModel):
    course_id: int
    module_ids: list[int] | None = None
    due_date: date | None = None
    note: str | None = Field(default=None, max_length=2000)
    require_pass: bool = False
    in_order: bool = True


class TeamUpdateIn(BaseModel):
    """0183: open the modules in order (TRUE) or all at once (FALSE)."""
    in_order: bool


def _manager(db: Session, user):
    me = _me(db, user)
    if not team.is_manager(db, me):
        raise HTTPException(status_code=403, detail="Only a reporting manager gives training from My Team.")
    return me


@router.get("")
def my_learning(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    me = _me(db, user)
    from services import training_library as _lib
    _lib.sync_soon()                      # pick up files added / replaced in OneDrive
    rows = learning.for_employee(db, me.id, employee_view=True)
    return envelope(data=rows, meta={"summary": learning.summary(rows)})


@router.get("/results")
def my_results(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    """My own submitted tests, question by question (7 Dec 2026)."""
    out = learning.test_results(db, _me(db, user).id)
    return envelope(data=out["tests"], meta={"summary": out["summary"]})


@router.post("/progress/{progress_id}/open")
def open_module(progress_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    from services import training_library as _lib
    _lib.sync_soon()
    return envelope(data=learning.open_module(db, _me(db, user), progress_id))


@router.post("/progress/{progress_id}/complete")
def complete(progress_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(WRITE)):
    learning.complete_module(db, _me(db, user), progress_id)
    return envelope(data=None, message="Module done — the next one is open")


@router.post("/progress/{progress_id}/files/{key}/open")
def open_file(progress_id: int, key: str, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    return envelope(data=learning.open_file(db, _me(db, user), progress_id, key))


@router.post("/progress/{progress_id}/files/{key}/complete")
def complete_file(progress_id: int, key: str, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(WRITE)):
    out = learning.complete_file(db, _me(db, user), progress_id, key)
    return envelope(data=out, message=_next_words(out))


@router.post("/progress/{progress_id}/test")
def start_test(progress_id: int, file_key: str | None = None, db: Session = Depends(get_crm_db),
               user: CurrentUser = Depends(WRITE)):
    return envelope(data=learning.start_test(db, _me(db, user), progress_id, (file_key or "").strip() or None))


def _next_words(out: dict) -> str:
    if out.get("test_waiting"):
        return f"Your test on \"{out.get('file')}\" is being written now — it opens here in a minute or two"
    if out.get("course_done"):
        return "Course complete — well done"
    if out.get("next_file"):
        return f"Done — \"{out['next_file']}\" is open now"
    if out.get("module_test_next"):
        return "Every file done — the module test is open now"
    if out.get("next_module"):
        return f"Module done — \"{out['next_module']}\" is open now"
    return "Saved"


@router.post("/attempts/{attempt_id}")
def submit(attempt_id: int, body: AttemptIn, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(WRITE)):
    out = learning.submit_test(db, _me(db, user), attempt_id, body.answers)
    return envelope(data=out, message=f"You scored {out['score']:.0f}% · {_next_words(out)}")


@router.get("/catalogue")
def catalogue(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    _manager(db, user)
    return envelope(data=learning.catalogue(db))


@router.get("/team-overview")
def team_overview(search: str = "", state: str = "", course_id: int | None = None,
                  db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    """My Team ▸ Training: the same one-row-a-person overview, for my own people only."""
    me = _me(db, user)
    ids = team.team_ids(db, me)
    out = learning.learners_overview(db, employee_ids=set(ids), search=search, state=state, course_id=course_id)
    return envelope(data=out["rows"], meta={k: out[k] for k in ("counts", "summary", "courses")})


class RemindIn(BaseModel):
    assignment_id: int | None = None
    note: str | None = Field(default=None, max_length=500)


@router.post("/team/{employee_id}/remind")
def remind_member(employee_id: int, body: RemindIn, db: Session = Depends(get_crm_db),
                  user: CurrentUser = Depends(READ)):
    """Nudge one of my people to continue their course(s)."""
    me = _me(db, user)
    emp = team.member(db, me, employee_id)
    out = learning.remind(db, emp, actor_name=user.full_name or user.username or "Your manager",
                          assignment_id=body.assignment_id, note=body.note or "")
    return envelope(data=out, message=out["message"])


@router.get("/team/{employee_id}")
def member_training(employee_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    me = _me(db, user)
    team.member(db, me, employee_id)
    rows = learning.for_employee(db, employee_id, employee_view=False)
    att = learning.attempts_for(db, [m["id"] for r in rows for m in r["modules"]])
    for r in rows:
        for m in r["modules"]:
            m["history"] = att.get(m["id"], [])
    return envelope(data=rows, meta={"summary": learning.summary(rows), "my_user_id": user.id})


@router.get("/team/{employee_id}/results")
def member_results(employee_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    """A team member's tests, question by question (the Reporting Manager)."""
    me = _me(db, user)
    team.member(db, me, employee_id)
    out = learning.test_results(db, employee_id)
    return envelope(data=out["tests"], meta={"summary": out["summary"]})


@router.post("/team/{employee_id}")
def give_training(employee_id: int, body: TeamAssignIn, db: Session = Depends(get_crm_db),
                  user: CurrentUser = Depends(WRITE)):
    me = _manager(db, user)
    emp = team.member(db, me, employee_id)
    a = learning.assign(db, user, emp, lib.course_or_404(db, body.course_id), module_ids=body.module_ids,
                        due_date=body.due_date, note=body.note, require_pass=body.require_pass,
                        assigned_as="manager", in_order=body.in_order)
    return envelope(data={"id": a.id}, message=f"{a.title} given to {learning._name(emp)}")


class TeamOrderIn(BaseModel):
    ids: list[int]


@router.put("/team/assignments/{assignment_id}/order")
def reorder(assignment_id: int, body: TeamOrderIn, db: Session = Depends(get_crm_db),
            user: CurrentUser = Depends(WRITE)):
    """A manager changes the module order of training they gave their own person (21 Dec 2026)."""
    me = _manager(db, user)
    a = db.get(TrainingAssignment, assignment_id)
    if not a:
        raise HTTPException(status_code=404, detail="Training not found")
    team.member(db, me, a.employee_id)
    if a.assigned_by != user.id:
        raise HTTPException(status_code=403, detail="Only the person who gave this training (or RMG) can change its order.")
    out = learning.reorder(db, a, body.ids[:200], user=user)
    msg = "The order is the same as before." if not out["changed"] else "New order saved — they are told."
    if out["changed"] and out["kept_in_place"]:
        msg += f" Already started, so kept in place: {', '.join(out['kept_in_place'])}."
    return envelope(data=out, message=msg)


@router.put("/team/assignments/{assignment_id}")
def change(assignment_id: int, body: TeamUpdateIn, db: Session = Depends(get_crm_db),
           user: CurrentUser = Depends(WRITE)):
    """A manager decides whether the modules of training they gave open in order (24 Dec 2026)."""
    me = _manager(db, user)
    a = db.get(TrainingAssignment, assignment_id)
    if not a:
        raise HTTPException(status_code=404, detail="Training not found")
    team.member(db, me, a.employee_id)
    if a.assigned_by != user.id:
        raise HTTPException(status_code=403, detail="Only the person who gave this training (or RMG) can change it.")
    learning.update(db, a, in_order=body.in_order)
    return envelope(data={"id": a.id}, message=("Modules now open one after another." if body.in_order
                                                 else "Every module is open now — they can take them in any order."))


@router.delete("/team/assignments/{assignment_id}")
def cancel(assignment_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(WRITE)):
    me = _manager(db, user)
    a = db.get(TrainingAssignment, assignment_id)
    if not a:
        raise HTTPException(status_code=404, detail="Training not found")
    team.member(db, me, a.employee_id)
    if a.assigned_by != user.id:
        raise HTTPException(status_code=403, detail="Only the person who gave this training (or RMG) can cancel it.")
    learning.cancel(db, a)
    return envelope(data=None, message="Training cancelled")
