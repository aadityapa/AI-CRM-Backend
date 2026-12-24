"""Training library — courses from OneDrive, module tests, who learns what (3 Dec 2026).
Services: `training_library` (folder → courses / modules / files), `training_assessments`
(AI draft → RMG approves), `training_learning` (assign, progress), `ms_graph` (OneDrive).

    GET    /api/training-library/status                    OneDrive connected? settings, last sync
    PUT    /api/training-library/settings                  {owner?, folder?, link?}
    POST   /api/training-library/sync                      read the OneDrive folder now
    GET    /api/training-library/courses                   ?include_inactive=
    POST   /api/training-library/courses                   a hand-made course {title, description}
    PUT    /api/training-library/courses/{id}
    DELETE /api/training-library/courses/{id}
    POST   /api/training-library/courses/{id}/modules      {title, position?}
    GET    /api/training-library/modules/{id}              files (signed), the test in full
    PUT    /api/training-library/modules/{id}              {key_points, description, minutes, title?, position?}
    DELETE /api/training-library/modules/{id}
    POST   /api/training-library/modules/{id}/files        multipart file (hand-made courses)
    DELETE /api/training-library/modules/{id}/files/{key}
    POST   /api/training-library/modules/{id}/test/draft   {count} — the AI drafts (a module test over
                                                    several files: 5 new questions per file)
    PUT    /api/training-library/modules/{id}/test         {questions, pass_mark}
    POST   /api/training-library/modules/{id}/test/approve
    POST   /api/training-library/modules/{id}/test/unapprove
    DELETE /api/training-library/modules/{id}/test
    GET    /api/training-library/catalogue                 courses + modules for the assign dialog
    GET    /api/training-library/assignments               ?employee_id=
    GET    /api/training-library/results                   ?employee_id= — every test, question by question
    POST   /api/training-library/assignments               {employee_id, course_id, module_ids?, due_date?, …}
                                                            module_ids in the order the trainee learns them
    PUT    /api/training-library/assignments/{id}/order    {ids: progress ids} — reorder a training given
    PUT    /api/training-library/courses/{id}/order        {ids: module ids} — the course's default order
    DELETE /api/training-library/courses/{id}/order        back to the OneDrive folder order
    PUT    /api/training-library/assignments/{id}
    DELETE /api/training-library/assignments/{id}          cancel

    GET    /api/training-files/{module_id}/{key}           ?exp=&sig= — the file (Range for video)
    GET    /api/training-files/{module_id}/{key}/preview   ?exp=&sig= — 302 to the Office viewer

Gate: the Bench & Deployed tab (RMG by role, a grant, or whoever screens as RMG — the
GM); Admin / CEO always. The file routes need no login — the signature is the proof
(the listing that hands it out is gated).
"""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from crm_deps import CurrentUser, gated_read, gated_write, get_crm_db, screener_or
from models import Employee
from models.training_library import TrainingAssignment
from schemas.common import envelope
from services import ms_graph
from services import training_assessments as tests
from services import training_learning as learning
from services import training_library as lib

router = APIRouter(prefix="/api/training-library", tags=["CRM: Training library"])
files_router = APIRouter(prefix="/api/training-files", tags=["CRM: Training files"])

READ = screener_or(gated_read("bench", "RMG"))
WRITE = screener_or(gated_write("bench", "RMG"))


class SettingsIn(BaseModel):
    owner: str | None = Field(default=None, max_length=255)
    folder: str | None = Field(default=None, max_length=255)
    link: str | None = Field(default=None, max_length=255)


class CourseIn(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    description: str | None = Field(default=None, max_length=4000)


class ModuleIn(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    position: int | None = None
    description: str | None = Field(default=None, max_length=4000)
    key_points: str | None = Field(default=None, max_length=12000)
    minutes: int | None = None


class DraftIn(BaseModel):
    count: int = tests.DEFAULT_QUESTIONS
    key_points: str | None = Field(default=None, max_length=12000)


class TestIn(BaseModel):
    questions: list[dict] = Field(default_factory=list)
    pass_mark: int | None = None
    key_points: str | None = Field(default=None, max_length=12000)


class KeyPointsIn(BaseModel):
    key_points: str | None = Field(default=None, max_length=12000)


class AssignIn(BaseModel):
    employee_id: int
    course_id: int
    module_ids: list[int] | None = None
    due_date: date | None = None
    note: str | None = Field(default=None, max_length=2000)
    require_pass: bool = False
    #: 0183: FALSE = every module open at once.
    in_order: bool = True


class OrderIn(BaseModel):
    """The new order: module ids (a course) or progress row ids (a training given)."""
    ids: list[int] = Field(min_length=1, max_length=200)


class AssignUpdate(BaseModel):
    due_date: date | None = None
    note: str | None = Field(default=None, max_length=2000)
    require_pass: bool | None = None
    in_order: bool | None = None


def _graph_call(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except ms_graph.NotFound as exc:
        # The item changed in OneDrive since the last sync — read the folder again now.
        lib.sync_soon(force=True)
        raise HTTPException(status_code=404, detail="This file was changed or moved in OneDrive. Orbit is "
                            "refreshing the list — close the module and open it again in a minute.") from exc
    except ms_graph.GraphError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


def _module_full(db: Session, module_id: int) -> dict:
    m = lib.module_or_404(db, module_id)
    tests_of = lib.assessments_by_module(db, [m.id]).get(m.id) or {}
    out = lib.module_out(m, tests_of, signed=True)
    out["test"] = tests.full_out(tests_of.get(None))                    # the module's final test
    out["module_test_required"] = tests.module_test_required(m.files)
    out["module_test_per_file"] = tests.PER_FILE
    out["module_test_sources"] = tests.sources_summary((tests_of.get(None).questions if tests_of.get(None) else []))
    out["file_tests"] = {k: tests.full_out(a) for k, a in tests_of.items() if k}
    c = lib.course_or_404(db, m.course_id)
    out["course"] = {"id": c.id, "title": c.title, "source": c.source}
    return out


def _fk(file_key: str | None) -> str | None:
    return (file_key or "").strip() or None


# ------------------------------------------------------------------ OneDrive
@router.get("/status")
def get_status(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    return envelope(data=lib.status(db))


@router.put("/settings")
def put_settings(body: SettingsIn, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(WRITE)):
    lib.save_settings(db, owner=body.owner, folder=body.folder, link=body.link)
    return envelope(data=lib.status(db), message="OneDrive folder saved")


@router.post("/sync")
def sync(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(WRITE)):
    out = _graph_call(lib.sync_library, db, user)
    msg = (f"Read {out['courses']} course(s), {out['modules']} module(s), {out['files']} file(s) from "
           f"\"{out['folder']}\"")
    if out["new_courses"] or out["new_modules"]:
        msg += f" — new: {out['new_courses']} course(s), {out['new_modules']} module(s)"
    return envelope(data={**out, "status": lib.status(db)}, message=msg)


# ------------------------------------------------------------------ library
@router.get("/courses")
def list_courses(include_inactive: bool = False, db: Session = Depends(get_crm_db),
                 user: CurrentUser = Depends(READ)):
    lib.sync_soon()                       # OneDrive changes show within a couple of minutes
    return envelope(data=lib.library(db, include_inactive=include_inactive))


@router.post("/courses")
def create_course(body: CourseIn, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(WRITE)):
    c = lib.create_course(db, user, title=body.title or "", description=body.description)
    return envelope(data={"id": c.id}, message=f"Course \"{c.title}\" created — add its modules")


@router.put("/courses/{course_id}")
def update_course(course_id: int, body: CourseIn, db: Session = Depends(get_crm_db),
                  user: CurrentUser = Depends(WRITE)):
    lib.update_course(db, lib.course_or_404(db, course_id), title=body.title, description=body.description)
    return envelope(data={"id": course_id}, message="Course saved")


@router.delete("/courses/{course_id}")
def delete_course(course_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(WRITE)):
    lib.delete_course(db, lib.course_or_404(db, course_id))
    return envelope(data=None, message="Course deleted")


@router.put("/courses/{course_id}/order")
def set_course_order(course_id: int, body: OrderIn, db: Session = Depends(get_crm_db),
                     user: CurrentUser = Depends(WRITE)):
    """The course's default order (21 Dec 2026). New trainings start from it; a OneDrive
    sync keeps it. Trainees already learning keep their own order."""
    c = lib.course_or_404(db, course_id)
    mods = lib.set_course_order(db, c, body.ids, user=user)
    return envelope(data={"order": [m.title for m in mods]},
                    message=f"{c.title}: module order saved. New trainings start in this order.")


@router.delete("/courses/{course_id}/order")
def reset_course_order(course_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(WRITE)):
    c = lib.course_or_404(db, course_id)
    lib.reset_course_order(db, c)
    return envelope(data=None, message=f"{c.title}: back to the OneDrive folder order.")


@router.post("/courses/{course_id}/modules")
def add_module(course_id: int, body: ModuleIn, db: Session = Depends(get_crm_db),
               user: CurrentUser = Depends(WRITE)):
    m = lib.add_module(db, lib.course_or_404(db, course_id), title=body.title or "", position=body.position)
    return envelope(data=_module_full(db, m.id), message="Module added")


@router.get("/modules/{module_id}")
def get_module(module_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    return envelope(data=_module_full(db, module_id))


@router.put("/modules/{module_id}")
def update_module(module_id: int, body: ModuleIn, db: Session = Depends(get_crm_db),
                  user: CurrentUser = Depends(WRITE)):
    lib.update_module(db, lib.module_or_404(db, module_id), **body.model_dump())
    return envelope(data=_module_full(db, module_id), message="Module saved")


@router.delete("/modules/{module_id}")
def delete_module(module_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(WRITE)):
    lib.delete_module(db, lib.module_or_404(db, module_id))
    return envelope(data=None, message="Module deleted")


@router.post("/modules/{module_id}/files")
def upload_file(module_id: int, file: UploadFile = File(...), db: Session = Depends(get_crm_db),
                user: CurrentUser = Depends(WRITE)):
    lib.upload_file(db, lib.module_or_404(db, module_id), file)
    return envelope(data=_module_full(db, module_id), message="File added")


@router.delete("/modules/{module_id}/files/{key}")
def remove_file(module_id: int, key: str, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(WRITE)):
    lib.remove_file(db, lib.module_or_404(db, module_id), key)
    return envelope(data=_module_full(db, module_id), message="File removed")


# ------------------------------------------------------------------ tests: one per file + the module's final test
# `?file_key=` names the file; without it the route is the module's final test (taken after every file).
@router.put("/modules/{module_id}/key-points")
def save_file_key_points(module_id: int, body: KeyPointsIn, file_key: str = Query(...),
                         db: Session = Depends(get_crm_db), user: CurrentUser = Depends(WRITE)):
    tests.save_key_points(db, lib.module_or_404(db, module_id), file_key, body.key_points)
    return envelope(data=_module_full(db, module_id), message="Key points saved")


@router.post("/modules/{module_id}/test/draft")
def draft_test(module_id: int, body: DraftIn, file_key: str | None = None, db: Session = Depends(get_crm_db),
               user: CurrentUser = Depends(WRITE)):
    m = lib.module_or_404(db, module_id)
    a = tests.draft(db, m, count=body.count, user=user, file_key=_fk(file_key),
                    key_points=body.key_points)
    skipped = getattr(a, "skipped", None) or []
    note = (f" · nothing to write from for {', '.join(skipped[:4])}{'…' if len(skipped) > 4 else ''} "
            "(approve its test or type its key points, then draft again)") if skipped else ""
    what = "the module test" if not _fk(file_key) and tests.module_test_required(m.files) else "the test"
    return envelope(data=_module_full(db, module_id),
                    message=f"The AI drafted {len(a.questions)} questions for {what} — check them and approve{note}")


@router.put("/modules/{module_id}/test")
def save_test(module_id: int, body: TestIn, file_key: str | None = None, db: Session = Depends(get_crm_db),
              user: CurrentUser = Depends(WRITE)):
    tests.save(db, lib.module_or_404(db, module_id), questions=body.questions, pass_mark=body.pass_mark,
               file_key=_fk(file_key), key_points=body.key_points)
    return envelope(data=_module_full(db, module_id), message="Test saved as a draft — approve it to use it")


@router.post("/modules/{module_id}/test/approve")
def approve_test(module_id: int, file_key: str | None = None, db: Session = Depends(get_crm_db),
                 user: CurrentUser = Depends(WRITE)):
    m = lib.module_or_404(db, module_id)
    tests.approve(db, m, user, _fk(file_key))
    msg = "Test approved — employees take it now"
    if _fk(file_key):
        told = learning.tell_test_ready(db, m, _fk(file_key))
        if told:
            msg += f" · {told} employee(s) waiting on this file were told"
    if _fk(file_key) and tests.ready_for_auto_draft(db, m):
        tests.auto_draft_in_background(m.id)              # every file test approved → the module test
        msg += f" · every file test of this module is approved, so the AI is now writing the module test " \
               f"({tests.PER_FILE} questions per file) — it appears here to approve"
    return envelope(data=_module_full(db, module_id), message=msg)


@router.post("/modules/{module_id}/test/unapprove")
def unapprove_test(module_id: int, file_key: str | None = None, db: Session = Depends(get_crm_db),
                   user: CurrentUser = Depends(WRITE)):
    tests.unapprove(db, lib.module_or_404(db, module_id), _fk(file_key))
    return envelope(data=_module_full(db, module_id), message="Test back to draft")


@router.delete("/modules/{module_id}/test")
def delete_test(module_id: int, file_key: str | None = None, db: Session = Depends(get_crm_db),
                user: CurrentUser = Depends(WRITE)):
    tests.remove(db, lib.module_or_404(db, module_id), _fk(file_key))
    return envelope(data=_module_full(db, module_id), message="Test removed")


# ------------------------------------------------------------------ assignments
@router.get("/catalogue")
def catalogue(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    return envelope(data=learning.catalogue(db))


@router.get("/learners")
def learners(search: str = "", state: str = "", course_id: int | None = None,
             db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    """Everyone who was given training: each course's progress and their test scores, one row
    a person (Bench & Deployed ▸ Training plans, 10 Dec 2026). Opening a person shows the detail."""
    out = learning.learners_overview(db, search=search, state=state, course_id=course_id)
    return envelope(data=out["rows"], meta={k: out[k] for k in ("counts", "summary", "courses")})


class RemindIn(BaseModel):
    assignment_id: int | None = None
    note: str | None = Field(default=None, max_length=500)


@router.post("/learners/{employee_id}/remind")
def remind_learner(employee_id: int, body: RemindIn, db: Session = Depends(get_crm_db),
                   user: CurrentUser = Depends(READ)):
    """Nudge the person to continue their course(s) — bell, and email when employee mail is on."""
    emp = db.get(Employee, employee_id)
    if emp is None:
        raise HTTPException(status_code=404, detail="Employee not found")
    out = learning.remind(db, emp, actor_name=user.full_name or user.username or "RMG",
                          assignment_id=body.assignment_id, note=body.note or "")
    return envelope(data=out, message=out["message"])


@router.get("/assignments")
def list_assignments(employee_id: int = Query(...), db: Session = Depends(get_crm_db),
                     user: CurrentUser = Depends(READ)):
    rows = learning.for_employee(db, employee_id, employee_view=False)
    att = learning.attempts_for(db, [m["id"] for r in rows for m in r["modules"]])
    for r in rows:
        for m in r["modules"]:
            m["history"] = att.get(m["id"], [])
    return envelope(data=rows, meta={"summary": learning.summary(rows)})


@router.get("/results")
def test_results(employee_id: int = Query(...), db: Session = Depends(get_crm_db), user: CurrentUser = Depends(READ)):
    """Every test the employee took — each question, their answer, the right one, the score."""
    if not db.get(Employee, employee_id):
        raise HTTPException(status_code=404, detail="Employee not found")
    out = learning.test_results(db, employee_id)
    return envelope(data=out["tests"], meta={"summary": out["summary"]})


@router.post("/assignments")
def assign(body: AssignIn, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(WRITE)):
    emp = db.get(Employee, body.employee_id)
    if not emp:
        raise HTTPException(status_code=404, detail="Employee not found")
    a = learning.assign(db, user, emp, lib.course_or_404(db, body.course_id), module_ids=body.module_ids,
                        due_date=body.due_date, note=body.note, require_pass=body.require_pass, assigned_as="rmg",
                        in_order=body.in_order)
    return envelope(data={"id": a.id}, message=f"{a.title} given to {learning._name(emp)}")


def _assignment(db: Session, assignment_id: int) -> TrainingAssignment:
    a = db.get(TrainingAssignment, assignment_id)
    if not a:
        raise HTTPException(status_code=404, detail="Training not found")
    return a


@router.put("/assignments/{assignment_id}")
def update_assignment(assignment_id: int, body: AssignUpdate, db: Session = Depends(get_crm_db),
                      user: CurrentUser = Depends(WRITE)):
    learning.update(db, _assignment(db, assignment_id), **body.model_dump(exclude_unset=True))
    return envelope(data={"id": assignment_id}, message="Training updated")


@router.put("/assignments/{assignment_id}/order")
def reorder_assignment(assignment_id: int, body: OrderIn, db: Session = Depends(get_crm_db),
                       user: CurrentUser = Depends(WRITE)):
    """Change the module order of a training already given (21 Dec 2026). `ids` are its
    progress rows; modules the trainee has started stay where they are."""
    out = learning.reorder(db, _assignment(db, assignment_id), body.ids, user=user)
    return envelope(data=out, message=_order_message(out))


def _order_message(out: dict) -> str:
    if not out["changed"]:
        return "The order is the same as before."
    msg = "New order saved — the trainee is told."
    if out["kept_in_place"]:
        msg += f" Already started, so kept in place: {', '.join(out['kept_in_place'])}."
    return msg


@router.delete("/assignments/{assignment_id}")
def cancel_assignment(assignment_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(WRITE)):
    learning.cancel(db, _assignment(db, assignment_id))
    return envelope(data=None, message="Training cancelled")


# ------------------------------------------------------------------ the files themselves
def _checked(db: Session, module_id: int, key: str, exp: str, sig: str) -> dict:
    if not lib.verify(module_id, key, exp, sig):
        raise HTTPException(status_code=403, detail="This file link has expired — reopen the module.")
    return lib.find_file(lib.module_or_404(db, module_id), key)


@files_router.get("/{module_id}/{key}/preview")
def preview(module_id: int, key: str, exp: str = "", sig: str = "", db: Session = Depends(get_crm_db)):
    f = _checked(db, module_id, key, exp, sig)
    if f.get("source") != "onedrive":
        raise HTTPException(status_code=400, detail="Only OneDrive files have a viewer.")
    return RedirectResponse(_graph_call(ms_graph.preview_url, f["drive_id"], f["item_id"]), status_code=302)


@files_router.get("/{module_id}/{key}/pdf")
def pdf(module_id: int, key: str, exp: str = "", sig: str = "", db: Session = Depends(get_crm_db)):
    """An Office file as a PDF OneDrive makes (cached per version) — the same on a phone."""
    f = _checked(db, module_id, key, exp, sig)
    if not lib.pdf_convertible(f):
        raise HTTPException(status_code=400, detail="This file cannot be shown as a PDF.")
    path = _graph_call(lib.pdf_for, f)
    from urllib.parse import quote as _q
    name = (f.get("name") or "file").rsplit(".", 1)[0] + ".pdf"
    return FileResponse(path, media_type="application/pdf",
                        headers={"Content-Disposition": f"inline; filename*=UTF-8''{_q(name)}",
                                 "Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"})


@files_router.get("/{module_id}/{key}")
def get_file(module_id: int, key: str, request: Request, exp: str = "", sig: str = "", download: int = 0,
             db: Session = Depends(get_crm_db)):
    f = _checked(db, module_id, key, exp, sig)
    disposition = "attachment" if download else "inline"
    from urllib.parse import quote
    cd = f"{disposition}; filename*=UTF-8''{quote(f.get('name') or 'file')}"
    if f.get("source") == "local":
        from services.crm_common import resolve_crm_file
        path = resolve_crm_file((f.get("url") or "").replace("/api/crm-files/", "", 1))
        if not path:
            raise HTTPException(status_code=404, detail="File not found on the server")
        return FileResponse(path, media_type=f.get("mime") or None,
                            headers={"Content-Disposition": cd, "Cache-Control": "private, max-age=300",
                                     "X-Content-Type-Options": "nosniff"})
    url = _graph_call(ms_graph.download_url, f["drive_id"], f["item_id"])
    import httpx
    headers = {}
    if request.headers.get("range"):
        headers["Range"] = request.headers["range"]
    client = httpx.Client(timeout=60, follow_redirects=True)
    upstream = client.send(client.build_request("GET", url, headers=headers), stream=True)
    if upstream.status_code == 404:
        upstream.close(); client.close()
        lib.sync_soon(force=True)
        raise HTTPException(status_code=404, detail="This file was changed or moved in OneDrive. Orbit is "
                            "refreshing the list — open the module again in a minute.")
    if upstream.status_code >= 400:
        upstream.close(); client.close()
        raise HTTPException(status_code=502, detail=f"OneDrive could not send the file ({upstream.status_code}).")
    out_headers = {"Content-Disposition": cd, "Cache-Control": "private, max-age=300",
                   "X-Content-Type-Options": "nosniff", "Accept-Ranges": "bytes"}
    for h in ("content-length", "content-range"):
        if upstream.headers.get(h):
            out_headers[h.title()] = upstream.headers[h]

    def body():
        try:
            yield from upstream.iter_bytes(256 * 1024)
        finally:
            upstream.close(); client.close()

    return StreamingResponse(body(), status_code=upstream.status_code,
                             media_type=f.get("mime") or upstream.headers.get("content-type"), headers=out_headers)
