"""Who learns what — training given to an employee, file by file (3 Dec 2026; per-file
rule 4 Dec 2026).

* RMG / GM (Bench & Deployed) or the employee's Report Manager (My Team — their own
  people only) give a course, or some of its modules, with a due date: `assign`.
  Giving the same course again adds the modules not yet given.
* Inside a module the employee works through the files IN ORDER (natural name order:
  "DAY2" before "DAY10"). Only the first file is open; each next file opens when the
  one before is DONE — its test submitted (pass OR fail, user rule "for now";
  `require_pass` on the assignment makes only a pass count). EVERY file ends with its
  test (7 Dec 2026, user rule — "Mark as done" is gone, and the test is there at once):
  giving a course starts writing every file's test (a video is transcribed first,
  `training_media_text`) and approves it automatically; a file reached before its test
  is ready reads "test being prepared" for the minute or two it takes, then the
  employee is told. Files already marked done stay done. A locked file is listed without a link.
* A module is DONE when every file is done and, if the module also has a final test
  (`file_key` NULL), that test was taken; a module with no files is done by its final
  test or "Mark complete". Done → the next module opens. All done → Completed.
* A module with 2+ files ALSO ends with its module test (6 Dec 2026, user rule — 5 AI
  questions per file, `training_assessments.draft_module_test`). Until RMG approves it
  the module waits after the last file ("Waiting for the module test") and the next
  module stays locked; the person who gave the training is told. A module finished
  before its module test existed stays finished (`grandfathered`).
* `reconcile` re-derives every status from those rules on each read and after each
  action — so progress made under the earlier per-module rule (3 Dec) re-locks: a
  module whose files were never finished opens again at its first file and the modules
  after it lock (the user's report, 4 Dec 2026). Nothing is deleted.
* ORDER (21 Dec 2026, user ask): the modules are learned in the order of
  `training_progress.position`, set per trainee. `assign` keeps the order the modules
  were picked in (the Give training dialog sends them in the order Admin / RMG set);
  `reorder` changes a training already given — modules the trainee has started (or
  finished) stay where they are, only the ones not started move. The course's own
  default order is `training_library.set_course_order`.
* Every submitted test tells RMG and the employee's Report Manager, nobody else
  (`done_recipients`, event `training.module_done`, 28 Dec 2026); the employee is told
  when training is given (`training.assigned`). Notices never fail the action.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from models import Employee
from models.training_library import (
    TrainingAssessment, TrainingAssignment, TrainingAttempt, TrainingCourse, TrainingFileProgress, TrainingModule,
    TrainingProgress,
)
from services import training_assessments as tests
from services.training_library import assessments_by_module, files_out, is_approved, ordered_files

log = logging.getLogger("karnex.training.learning")

ASSIGNED_EVENT = "training.assigned"
DONE_EVENT = "training.module_done"
MAX_NOTE = 2000


def _now():
    return datetime.now(timezone.utc)


def _iso(v):
    return v.isoformat() if v else None


def _num(v):
    return float(v) if isinstance(v, Decimal) else v


def _name(e: Employee | None) -> str:
    if not e:
        return ""
    return " ".join(x for x in (e.first_name, e.last_name) if x) or f"Employee #{e.id}"


# ------------------------------------------------------------------ pure
def next_to_open(rows: list[dict], require_pass: bool) -> int | None:
    """Rows in order [{id, status, passed}] → the id that should open now (or None)."""
    for r in rows:
        if r["status"] == "done":
            if require_pass and r.get("passed") is False:
                return None
            continue
        return r["id"] if r["status"] == "locked" else None
    return None


def counts_as_done(require_pass: bool, passed: bool) -> bool:
    return passed or not require_pass


def satisfied(status: str, passed, require_pass: bool) -> bool:
    """A file / module counts as finished: done, and passed when a pass is required."""
    return status == "done" and not (require_pass and passed is False)


def file_statuses(rows: list[dict], *, unlocked: bool, require_pass: bool) -> list[str]:
    """Files in order [{status, passed}] → their statuses under the one-by-one rule:
    finished files stay done, the first unfinished one is open (when the module is
    reached), every later unfinished one is locked."""
    out, opened = [], False
    for r in rows:
        if satisfied(r["status"], r.get("passed"), require_pass):
            out.append("done")
        elif unlocked and not opened:
            out.append("open")
            opened = True
        else:
            out.append("locked")
    return out


def module_finished(*, files_done: bool, has_files: bool, final_test: bool, final_taken: bool,
                    final_passed, manual_done: bool, require_pass: bool, final_required: bool = False,
                    grandfathered: bool = False) -> bool:
    if grandfathered:
        return True
    if final_test:
        return files_done and final_taken and not (require_pass and not final_passed)
    if final_required:
        return False                                    # waits for RMG to approve the module test
    if has_files:
        return files_done
    return manual_done


def _utc(v):
    if v is None:
        return None
    return v if v.tzinfo else v.replace(tzinfo=timezone.utc)


def grandfathered(*, status: str, done_at, files_done: bool, attempts: int, final_approved_at) -> bool:
    """A module marked done before its (required) module test existed stays done."""
    if status != "done" or done_at is None or not files_done or attempts:
        return False
    return final_approved_at is None or _utc(final_approved_at) > _utc(done_at)


def file_label(f: dict) -> str:
    if f["status"] == "locked":
        return "Locked"
    if f["status"] == "open":
        if f.get("attempts"):
            return "Retake the test"
        return "Watch / read, then take the test" if f.get("has_test") else "Test being prepared"
    if f.get("attempts"):
        return f"Done · {f.get('last_score') or 0:.0f}%" + (" · passed" if f.get("passed") else "")
    return "Done"


def progress_label(p: dict) -> str:
    if p["status"] == "locked":
        return "Locked"
    total = p.get("files_total") or 0
    if p["status"] == "open":
        if total and p.get("files_done", 0) < total:
            return f"{p.get('files_done', 0)} of {total} files done"
        if p.get("final_test"):
            return "Retake the module test" if p.get("attempts") else "Module test to take"
        if p.get("final_waiting"):
            return "Waiting for the module test"
        return "In progress" if p.get("opened_at") else "Ready to start"
    if p.get("final_test") and p.get("attempts"):
        return f"Done · {p.get('last_score') or 0:.0f}%" + (" · passed" if p.get("passed") else "")
    return "Done"


# ------------------------------------------------------------------ order (21 Dec 2026)
def order_modules(mods: list, module_ids: list[int] | None) -> list:
    """PURE. The modules in the order they were picked (`module_ids`), each once; no
    list = the course order. Ids not in `mods` are dropped (the caller checks them)."""
    if not module_ids:
        return list(mods)
    by_id = {m.id: m for m in mods}
    out, seen = [], set()
    for i in module_ids:
        i = int(i)
        if i in by_id and i not in seen:
            out.append(by_id[i])
            seen.add(i)
    return out


def plan_reorder(rows: list[dict], wanted: list[int]) -> tuple[list[int], list[int]]:
    """PURE. `rows` = the training's modules in today's order, each {"id", "started"};
    `wanted` = every id once, in the new order. Started (or finished) modules keep their
    places at the front, in today's order; the others follow in the wanted order.
    Returns (new order of ids, ids of started modules the caller tried to move)."""
    ids = [int(r["id"]) for r in rows]
    wanted = [int(i) for i in wanted]
    if len(set(wanted)) != len(wanted) or set(wanted) != set(ids):
        raise ValueError("List every module of this training once, in the new order.")
    started = [int(r["id"]) for r in rows if r.get("started")]
    rest = [i for i in wanted if i not in set(started)]
    order = started + rest
    moved = [i for k, i in enumerate(started) if wanted.index(i) != k]
    return order, moved


def started(p: TrainingProgress, files_of: dict) -> bool:
    """Has the trainee begun this module (opened it, taken a test, or finished it)?"""
    if p.status == "done" or p.opened_at or (p.attempts or 0) > 0:
        return True
    return any(r.opened_at or (r.attempts or 0) > 0 or r.status == "done" for r in (files_of or {}).values())


def reorder(db: Session, a: TrainingAssignment, progress_ids: list[int], *, user=None) -> dict:
    if a.status == "Cancelled":
        raise HTTPException(status_code=409, detail="This training was cancelled.")
    rows = _progress_rows(db, a.id)
    frows = _file_rows(db, [p.id for p in rows])
    try:
        order, moved = plan_reorder([{"id": p.id, "started": started(p, frows.get(p.id))} for p in rows],
                                    progress_ids)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    by_id = {p.id: p for p in rows}
    changed = [p.id for p in rows] != order
    for pos, pid in enumerate(order, start=1):
        by_id[pid].position = pos
    db.flush()
    reconcile(db, a, rows=[by_id[i] for i in order], frows=frows)
    db.commit()
    mods = {m.id: m for m in db.execute(select(TrainingModule).where(
        TrainingModule.id.in_({p.module_id for p in rows}))).scalars()}
    names = [mods[by_id[i].module_id].title for i in moved if by_id[i].module_id in mods]
    if changed:
        emp = db.get(Employee, a.employee_id)
        if emp:
            _tell_reordered(db, emp, a, user)
    return {"changed": changed, "kept_in_place": names,
            "order": [mods[by_id[i].module_id].title for i in order if by_id[i].module_id in mods]}


def _tell_reordered(db: Session, emp: Employee, a: TrainingAssignment, user) -> None:
    try:
        with db.begin_nested():
            from services.notify import notify_employee
            who = getattr(user, "full_name", None) or getattr(user, "username", None) or a.assigned_by_name or "RMG"
            notify_employee(db, emp, f"New module order: {a.title}",
                            f"{who} changed the order of the modules in {a.title}. Open My Workspace ▸ Training "
                            "to see what comes next.",
                            "/admin/?view=crm&p=my-workspace&tab=training", event=ASSIGNED_EVENT,
                            dedupe_key=f"training_order:{a.id}:{int(_now().timestamp()) // 60}")
        db.commit()
    except Exception:  # noqa: BLE001
        log.info("training: order notice failed", exc_info=True)


# ------------------------------------------------------------------ assign
def assign(db: Session, user, emp: Employee, course: TrainingCourse, *, module_ids: list[int] | None = None,
           due_date: date | None = None, module_due: dict | None = None, note: str | None = None,
           require_pass: bool = False, assigned_as: str = "rmg", in_order: bool = True) -> TrainingAssignment:
    if not course.active:
        raise HTTPException(status_code=400, detail="That course is switched off.")
    mods = list(db.execute(select(TrainingModule)
                           .where(TrainingModule.course_id == course.id, TrainingModule.active.is_(True))
                           .order_by(TrainingModule.position, TrainingModule.id)).scalars())
    if module_ids:
        wanted = {int(i) for i in module_ids}
        unknown = wanted - {m.id for m in mods}
        if unknown:
            raise HTTPException(status_code=400, detail="Some modules are not in this course.")
        mods = order_modules(mods, module_ids)          # the order they were picked in
    if not mods:
        raise HTTPException(status_code=400, detail="This course has no modules yet.")
    if due_date and due_date < date.today():
        raise HTTPException(status_code=400, detail="The due date is in the past.")
    note = (note or "").strip()[:MAX_NOTE] or None
    a = db.execute(select(TrainingAssignment).where(
        TrainingAssignment.employee_id == emp.id, TrainingAssignment.course_id == course.id,
        TrainingAssignment.status == "Active")).scalar()
    if a is None:
        a = TrainingAssignment(employee_id=emp.id, course_id=course.id, title=course.title, due_date=due_date,
                               note=note, require_pass=bool(require_pass), in_order=bool(in_order),
                               assigned_by=getattr(user, "id", None),
                               assigned_by_name=getattr(user, "full_name", None) or getattr(user, "username", None),
                               assigned_as=assigned_as)
        db.add(a); db.flush()
        have: set[int] = set()
        last_pos = 0
    else:
        if due_date:
            a.due_date = due_date
        if note:
            a.note = note
        a.require_pass = bool(require_pass)
        a.in_order = bool(in_order)
        existing = list(db.execute(select(TrainingProgress).where(TrainingProgress.assignment_id == a.id)).scalars())
        have = {p.module_id for p in existing}
        last_pos = max((p.position for p in existing), default=0)
    added = 0
    for m in mods:
        if m.id in have:
            continue
        last_pos += 1
        due = (module_due or {}).get(m.id) or (module_due or {}).get(str(m.id))
        db.add(TrainingProgress(assignment_id=a.id, module_id=m.id, position=last_pos,
                                due_date=due or None, status="locked"))
        added += 1
    if not added and have:
        raise HTTPException(status_code=409, detail=f"{_name(emp)} already has every module you picked.")
    db.flush()
    reconcile(db, a)
    db.commit()
    _tell_assigned(db, emp, a, added)
    try:                         # every file's test is written now, before the employee gets there
        tests.prepare_module_tests_in_background([m.id for m in mods if m.id not in have])
    except Exception:  # noqa: BLE001
        log.info("training: preparing tests failed to start", exc_info=True)
    return a


def _progress_rows(db: Session, assignment_id: int) -> list[TrainingProgress]:
    return list(db.execute(select(TrainingProgress).where(TrainingProgress.assignment_id == assignment_id)
                           .order_by(TrainingProgress.position, TrainingProgress.id)).scalars())


def _file_rows(db: Session, progress_ids: list[int]) -> dict[int, dict[str, TrainingFileProgress]]:
    out: dict[int, dict[str, TrainingFileProgress]] = {}
    if not progress_ids:
        return out
    for r in db.execute(select(TrainingFileProgress).where(TrainingFileProgress.progress_id.in_(progress_ids))).scalars():
        out.setdefault(r.progress_id, {})[r.file_key] = r
    return out


def reconcile(db: Session, a: TrainingAssignment, *, rows: list[TrainingProgress] | None = None,
              mods: dict | None = None, asmts: dict | None = None, frows: dict | None = None) -> None:
    """Re-derive every module and file status of one assignment from the rules (see the
    module docstring). Creates missing file rows. Flushes, never commits."""
    rows = rows if rows is not None else _progress_rows(db, a.id)
    if not rows:
        return
    if mods is None:
        mods = {m.id: m for m in db.execute(select(TrainingModule).where(
            TrainingModule.id.in_({p.module_id for p in rows}))).scalars()}
    if asmts is None:
        asmts = assessments_by_module(db, mods.keys())
    if frows is None:
        frows = _file_rows(db, [p.id for p in rows])
    rp = bool(a.require_pass)
    in_order = getattr(a, "in_order", True) is not False   # 0183: FALSE = every module open at once
    unlocked = True
    counted = finished = 0
    for p in rows:
        m = mods.get(p.module_id)
        if m is None or not m.active:
            continue                                    # a module gone from OneDrive never blocks
        counted += 1
        keys = [f["key"] for f in ordered_files(m.files)]
        have = frows.setdefault(p.id, {})
        for k in keys:
            if k not in have:
                r = TrainingFileProgress(progress_id=p.id, file_key=k, status="locked", attempts=0)
                db.add(r)
                have[k] = r
        files = [have[k] for k in keys]
        statuses = file_statuses([{"status": r.status, "passed": r.passed} for r in files],
                                 unlocked=unlocked, require_pass=rp)
        for r, st in zip(files, statuses):
            if r.status != st:
                r.status = st
            if st == "done" and r.done_at is None:
                r.done_at = _now()
            if st != "done" and r.done_at is not None:
                r.done_at = None
        if not unlocked:
            if not satisfied(p.status, p.passed, rp):
                p.status = "locked"
            else:
                finished += 1
            continue
        final_a = (asmts.get(m.id) or {}).get(None)
        final = is_approved(final_a)
        files_done = all(s == "done" for s in statuses)
        old = grandfathered(status=p.status, done_at=p.done_at, files_done=files_done and bool(keys),
                            attempts=p.attempts or 0, final_approved_at=final_a.approved_at if final else None)
        done = module_finished(files_done=files_done, has_files=bool(keys),
                               final_test=final, final_taken=bool(p.attempts), final_passed=p.passed,
                               manual_done=p.status == "done" and p.done_at is not None, require_pass=rp,
                               final_required=tests.module_test_required(keys), grandfathered=old)
        if done:
            p.status = "done"
            p.done_at = p.done_at or _now()
            finished += 1
        else:
            p.status = "open"
            p.done_at = None
            if in_order:
                unlocked = False
    db.flush()
    if counted and finished == counted:
        if a.status == "Active":
            a.status, a.completed_at = "Completed", a.completed_at or _now()
    elif a.status == "Completed":
        a.status, a.completed_at = "Active", None


def cancel(db: Session, a: TrainingAssignment) -> None:
    a.status = "Cancelled"
    db.commit()


def update(db: Session, a: TrainingAssignment, *, due_date=None, note=None, require_pass=None,
           in_order=None) -> None:
    if due_date is not None:
        a.due_date = due_date or None
    if note is not None:
        a.note = note.strip()[:MAX_NOTE] or None
    if require_pass is not None:
        a.require_pass = bool(require_pass)
    if in_order is not None:
        a.in_order = bool(in_order)
    reconcile(db, a)
    db.commit()


def _tell_assigned(db: Session, emp: Employee, a: TrainingAssignment, added: int) -> None:
    try:
        with db.begin_nested():
            from services.notify import notify_employee
            due = f" Due {a.due_date.strftime('%d %b %Y')}." if a.due_date else ""
            notify_employee(db, emp, f"New training: {a.title}",
                            f"{a.assigned_by_name or 'RMG'} gave you {added} module(s) of {a.title}.{due} "
                            "Open My Workspace ▸ Training to start.",
                            "/admin/?view=crm&p=my-workspace&tab=training", event=ASSIGNED_EVENT,
                            dedupe_key=f"training_assigned:{a.id}:{added}")
        db.commit()
    except Exception:  # noqa: BLE001
        log.info("training: assigned notice failed", exc_info=True)


def done_recipients(db: Session, emp: Employee) -> tuple[dict[int, str], list[str]]:
    """Who hears that `emp` finished a training test — ({login id: link}, extra addresses).

    User rule (28 Dec 2026): ONLY the person's Reporting Manager and RMG. Whoever gave the
    training is no longer told for having given it, and an Admin / CEO login that also holds
    the RMG role is left out (they are told only when they ARE the Reporting Manager).
    Admin edits the RMG side, or switches the notice off, in Email flows.
    """
    from services.notify import _user_ids_in_role, resolve_route
    from services.panel_interviews import panel_user_ids
    from services.users_admin import active_admin_ids

    roles, extras, enabled = resolve_route(db, DONE_EVENT, ["RMG"])
    if not enabled:
        return {}, []
    bench = f"/admin/?view=crm&p=bench/{emp.id}&sec=training"
    admins = active_admin_ids(db)
    out = {int(u): bench for r in roles for u in _user_ids_in_role(db, r) if int(u) not in admins}
    for uid in panel_user_ids(db, emp.reporting_manager_id):
        # A manager who is not RMG / Admin has no Bench page — their own My team page instead.
        out.setdefault(int(uid), bench if uid in admins
                       else f"/admin/?view=crm&p=my-team/{emp.id}&sec=training")
    return out, extras


def _tell_done(db: Session, emp: Employee, a: TrainingAssignment, module: TrainingModule, result: dict,
               what: str) -> None:
    try:
        from services.notify import _compose, _context, _queue_extras, notify_user
        to, extras = done_recipients(db, emp)
        if not to and not extras:
            return
        verdict = "passed" if result["passed"] else "did not pass"
        title = f"{_name(emp)} finished {what}"
        body = (f"{_name(emp)} scored {result['score']:.0f}% ({result['correct']}/{result['total']}) "
                f"on the {what} test ({module.title}, {a.title}) and {verdict}.")
        key = f"training_done:{a.id}:{module.id}:{what}:{result['score']}"
        with db.begin_nested():
            for uid, link in to.items():
                notify_user(db, uid, title, body, link, event=DONE_EVENT, dedupe_key=f"{key}:{uid}")
            if extras:
                link = f"/admin/?view=crm&p=bench/{emp.id}&sec=training"
                text, html = _compose(title, body, link)
                _queue_extras(db, extras, subject=title, text=text, html=html, event=DONE_EVENT, actor=None,
                              dedupe_prefix=key, template_context=_context(title, body, link))
        db.commit()
    except Exception:  # noqa: BLE001
        log.info("training: done notice failed", exc_info=True)


def _tell_waiting(db: Session, emp: Employee, a: TrainingAssignment, module: TrainingModule) -> None:
    """Every file done, the module test not approved yet → tell whoever gave the training
    (else every RMG) and start the AI draft when it can be written."""
    try:
        if tests.ready_for_auto_draft(db, module):
            tests.auto_draft_in_background(module.id)
    except Exception:  # noqa: BLE001
        log.info("training: auto-draft check failed", exc_info=True)
    try:
        from services.notify import notify_roles, notify_user
        title = f"{_name(emp)} is waiting for the {module.title} module test"
        body = (f"{_name(emp)} finished every file of {module.title} ({a.title}). The module test is not approved "
                "yet, so the next module stays locked — open Bench & Deployed ▸ Courses, check the AI's questions "
                "and approve the module test.")
        link = "/admin/?view=crm&p=bench&tab=courses"
        with db.begin_nested():
            if a.assigned_by:
                notify_user(db, int(a.assigned_by), title, body, link, event=DONE_EVENT,
                            dedupe_key=f"training_wait:{a.id}:{module.id}")
            else:
                notify_roles(db, ["RMG"], title, body, link, event=DONE_EVENT,
                             dedupe_prefix=f"training_wait:{a.id}:{module.id}")
        db.commit()
    except Exception:  # noqa: BLE001
        log.info("training: waiting notice failed", exc_info=True)


# ------------------------------------------------------------------ read
def _bundle(db: Session, assignments: list[TrainingAssignment]):
    ids = [a.id for a in assignments]
    progress = list(db.execute(select(TrainingProgress).where(TrainingProgress.assignment_id.in_(ids))
                               .order_by(TrainingProgress.position, TrainingProgress.id)).scalars()) if ids else []
    mids = {p.module_id for p in progress}
    mods = {m.id: m for m in db.execute(select(TrainingModule).where(TrainingModule.id.in_(mids))).scalars()} \
        if mids else {}
    asmts = assessments_by_module(db, mids)
    frows = _file_rows(db, [p.id for p in progress])
    return progress, mods, asmts, frows


def _test_facts(t: TrainingAssessment | None) -> dict:
    ok = is_approved(t)
    return {"has_test": ok, "questions": len(t.questions) if ok else 0, "pass_mark": t.pass_mark if ok else None}


def module_row(p: TrainingProgress, m: TrainingModule, tests_of: dict, files_of: dict, *, for_employee: bool,
               today: date) -> dict:
    reached = {k for k, r in files_of.items() if r.status != "locked"} if p.status != "locked" else set()
    files = []
    for f in files_out(m, signed=for_employee, only=reached):
        r = files_of.get(f["key"])
        row = {**f, **_test_facts(tests_of.get(f["key"])),
               "status": r.status if r else "locked", "opened_at": _iso(r.opened_at) if r else None,
               "done_at": _iso(r.done_at) if r else None, "attempts": r.attempts if r else 0,
               "best_score": _num(r.best_score) if r else None, "last_score": _num(r.last_score) if r else None,
               "passed": r.passed if r else None}
        if not for_employee:
            row.pop("url", None)
            row.pop("preview_url", None)
        row["test_waiting"] = bool(row["status"] == "open" and not row["has_test"])
        row["label"] = file_label(row)
        files.append(row)
    final = _test_facts(tests_of.get(None))
    required = tests.module_test_required(m.files)
    any_test = final["has_test"] or any(f["has_test"] for f in files)
    row = {
        "id": p.id, "module_id": m.id, "position": p.position, "title": m.title,
        "description": m.description, "minutes": m.minutes, "status": p.status,
        "due_date": _iso(p.due_date), "overdue": bool(p.due_date and p.due_date < today and p.status != "done"),
        "opened_at": _iso(p.opened_at), "done_at": _iso(p.done_at), "attempts": p.attempts,
        "best_score": _num(p.best_score), "last_score": _num(p.last_score), "passed": p.passed,
        # the module's own final test (after every file)
        "final_test": final["has_test"], "questions": final["questions"], "pass_mark": final["pass_mark"],
        "has_test": any_test, "tests": sum(1 for f in files if f["has_test"]) + (1 if final["has_test"] else 0),
        "file_count": len(files), "files_total": len(files),
        "files_done": sum(1 for f in files if f["status"] == "done"),
        "module_active": bool(m.active), "files": files,
        "course_position": m.position, "started": started(p, files_of),
    }
    row["final_ready"] = row["files_done"] == row["files_total"]
    row["final_required"] = required
    row["final_waiting"] = bool(required and not final["has_test"] and row["final_ready"] and p.status != "done")
    row["current_file"] = next((f["key"] for f in files if f["status"] == "open"), None)
    row["label"] = progress_label(row)
    return row


def assignment_out(a: TrainingAssignment, progress: list[TrainingProgress], mods: dict, asmts: dict,
                   frows: dict, *, for_employee: bool) -> dict:
    today = date.today()
    rows = []
    for p in progress:
        m = mods.get(p.module_id)
        if not m:
            continue
        rows.append(module_row(p, m, asmts.get(m.id) or {}, frows.get(p.id) or {},
                               for_employee=for_employee, today=today))
    done = sum(1 for r in rows if r["status"] == "done")
    course_order = sorted(rows, key=lambda r: (r["course_position"] or 0, r["module_id"]))
    custom = [r["module_id"] for r in rows] != [r["module_id"] for r in course_order]
    scored = [f["last_score"] for r in rows for f in r["files"] if f["last_score"] is not None]
    scored += [r["last_score"] for r in rows if r["last_score"] is not None and r["final_test"]]
    return {
        "id": a.id, "course_id": a.course_id, "title": a.title, "status": a.status,
        "due_date": _iso(a.due_date), "overdue": bool(a.due_date and a.due_date < today and a.status == "Active"),
        "note": a.note, "require_pass": bool(a.require_pass),
        "in_order": getattr(a, "in_order", True) is not False, "assigned_by_name": a.assigned_by_name,
        "assigned_as": a.assigned_as, "created_at": _iso(a.created_at), "completed_at": _iso(a.completed_at),
        "modules": rows, "done": done, "total": len(rows), "custom_order": custom,
        "files_done": sum(r["files_done"] for r in rows), "files_total": sum(r["files_total"] for r in rows),
        "percent": _percent(rows),
        "average_score": round(sum(scored) / len(scored), 1) if scored else None,
        "current": next((r for r in rows if r["status"] == "open"), None),
    }


def _percent(rows: list[dict]) -> int:
    """Progress counted by steps: every file, plus each module's final test."""
    def steps(r):
        return r["files_total"] + (1 if r["final_test"] or r.get("final_required") else 0) or 1
    total = sum(steps(r) for r in rows)
    done = 0
    for r in rows:
        if r["status"] == "done":
            done += steps(r)
        else:
            done += r["files_done"]
    return round(100 * done / total) if total else 0


def for_employee(db: Session, employee_id: int, *, employee_view: bool, include_cancelled: bool = False) -> list[dict]:
    q = select(TrainingAssignment).where(TrainingAssignment.employee_id == employee_id)
    if not include_cancelled:
        q = q.where(TrainingAssignment.status != "Cancelled")
    assignments = list(db.execute(q.order_by(TrainingAssignment.status, TrainingAssignment.created_at.desc())).scalars())
    progress, mods, asmts, frows = _bundle(db, assignments)
    by: dict[int, list] = {}
    for p in progress:
        by.setdefault(p.assignment_id, []).append(p)
    for a in assignments:
        if a.status != "Cancelled":
            reconcile(db, a, rows=by.get(a.id, []), mods=mods, asmts=asmts, frows=frows)
    db.commit()
    out = [assignment_out(a, by.get(a.id, []), mods, asmts, frows, for_employee=employee_view) for a in assignments]
    out.sort(key=lambda r: (r["status"] != "Active", r["due_date"] or "9999"))
    return out


def summary(rows: list[dict]) -> dict:
    active = [r for r in rows if r["status"] == "Active"]
    return {"active": len(active), "completed": sum(1 for r in rows if r["status"] == "Completed"),
            "modules_done": sum(r["done"] for r in rows), "modules_total": sum(r["total"] for r in rows),
            "overdue": sum(1 for r in active for m in r["modules"] if m["overdue"])}


def catalogue(db: Session) -> list[dict]:
    """Courses with their modules — what the assign dialog offers."""
    from services.training_library import library
    out = []
    for c in library(db):
        out.append({"id": c["id"], "title": c["title"], "description": c["description"], "source": c["source"],
                    "custom_order": bool(c.get("custom_order")), "order_set_by_name": c.get("order_set_by_name"),
                    "modules": [{"id": m["id"], "position": m["position"], "title": m["title"],
                                 "has_test": m["tests_approved"] > 0, "tests": m["tests_approved"],
                                 "file_count": m["file_count"]} for m in c["modules"]]})
    return [c for c in out if c["modules"]]


# ------------------------------------------------------------------ the employee's side
def _own(db: Session, emp: Employee, progress_id: int) -> tuple[TrainingProgress, TrainingAssignment, TrainingModule]:
    p = db.get(TrainingProgress, progress_id)
    a = db.get(TrainingAssignment, p.assignment_id) if p else None
    if not p or not a or a.employee_id != emp.id or a.status == "Cancelled":
        raise HTTPException(status_code=404, detail="Training module not found")
    m = db.get(TrainingModule, p.module_id)
    if not m:
        raise HTTPException(status_code=404, detail="Training module not found")
    reconcile(db, a)
    return p, a, m


def _unlocked(p: TrainingProgress) -> None:
    if p.status == "locked":
        raise HTTPException(status_code=409, detail="Finish the module before this one first.")


def _file_row(db: Session, p: TrainingProgress, key: str) -> TrainingFileProgress:
    r = db.execute(select(TrainingFileProgress).where(TrainingFileProgress.progress_id == p.id,
                                                      TrainingFileProgress.file_key == key)).scalar()
    if r is None:
        raise HTTPException(status_code=404, detail="File not found in this module")
    if r.status == "locked":
        raise HTTPException(status_code=409, detail="Finish the file before this one first — take its test, "
                                                    "then this one opens.")
    return r


def _row_out(db: Session, p: TrainingProgress, m: TrainingModule) -> dict:
    out = module_row(p, m, assessments_by_module(db, [m.id]).get(m.id) or {},
                     _file_rows(db, [p.id]).get(p.id) or {}, for_employee=True, today=date.today())
    out["key_points"] = None
    return out


def open_module(db: Session, emp: Employee, progress_id: int) -> dict:
    p, a, m = _own(db, emp, progress_id)
    _unlocked(p)
    if p.opened_at is None:
        p.opened_at = _now()
    db.commit()
    return _row_out(db, p, m)


def open_file(db: Session, emp: Employee, progress_id: int, key: str) -> dict:
    p, a, m = _own(db, emp, progress_id)
    _unlocked(p)
    r = _file_row(db, p, key)
    r.opened_at = r.opened_at or _now()
    p.opened_at = p.opened_at or _now()
    db.commit()
    if not is_approved(tests.get_for(db, m.id, key)):   # every open, until the test exists (a running job is skipped)
        try:                                   # no test yet → the AI starts writing it (readable files)
            tests.auto_draft_file_in_background(m.id, key)
        except Exception:  # noqa: BLE001
            log.info("training: file auto-draft failed to start", exc_info=True)
    return {"opened": True}


def complete_file(db: Session, emp: Employee, progress_id: int, key: str) -> dict:
    """"I've finished it" on a file whose test is not approved yet (7 Dec 2026: every file
    ends with its test, there is no "Mark as done"). Nothing moves: RMG / whoever gave the
    training is told and the AI drafts the file's test when it can; approving it tells the
    employee. A file with an approved test is finished by its test."""
    p, a, m = _own(db, emp, progress_id)
    _unlocked(p)
    r = _file_row(db, p, key)
    if r.status == "done":
        return {**_after(db, a, p), "test_waiting": False}
    if is_approved(tests.get_for(db, m.id, key)):
        raise HTTPException(status_code=409, detail="This file has a test — take the test to finish it.")
    r.opened_at = r.opened_at or _now()
    db.commit()
    f = next((x for x in m.files or [] if x.get("key") == key), {})
    _tell_file_waiting(db, emp, a, m, f.get("name") or key)
    return {"test_waiting": True, "file": f.get("name") or key, "next_file": None, "module_test_next": False,
            "module_test_waiting": False, "module_done": False, "next_module": None, "course_done": False}


def _tell_file_waiting(db: Session, emp: Employee, a: TrainingAssignment, module: TrainingModule,
                       file_name: str) -> None:
    """The employee finished a file whose test is not ready → write it now (a video is
    transcribed first). RMG hears only if it cannot be written automatically."""
    key = next((x.get("key") for x in module.files or [] if x.get("name") == file_name), None)
    try:
        if key:
            tests.auto_draft_file_in_background(module.id, key)
    except Exception:  # noqa: BLE001
        log.info("training: file auto-draft failed to start", exc_info=True)


def tell_test_ready(db: Session, module: TrainingModule, file_key: str | None) -> int:
    """RMG approved a file's test → tell every employee whose open file it is."""
    if not file_key:
        return 0
    rows = db.execute(select(TrainingFileProgress, TrainingProgress, TrainingAssignment)
                      .join(TrainingProgress, TrainingProgress.id == TrainingFileProgress.progress_id)
                      .join(TrainingAssignment, TrainingAssignment.id == TrainingProgress.assignment_id)
                      .where(TrainingProgress.module_id == module.id, TrainingFileProgress.file_key == file_key,
                             TrainingFileProgress.status == "open", TrainingAssignment.status == "Active")).all()
    name = next((x.get("name") for x in module.files or [] if x.get("key") == file_key), file_key)
    told = 0
    for _fr, _p, a in rows:
        try:
            emp = db.get(Employee, a.employee_id)
            if emp is None:
                continue
            told += 1
            from services.notify import notify_employee
            with db.begin_nested():
                notify_employee(db, emp, f"Your test on {name} is ready",
                                f"The test on \"{name}\" ({module.title}) is ready — open My Workspace ▸ Training "
                                "and take it; the next file opens after you submit it.",
                                "/admin/?view=crm&p=my-workspace&tab=training", event=DONE_EVENT,
                                dedupe_key=f"training_test_ready:{a.id}:{module.id}:{file_key}")
        except Exception:  # noqa: BLE001
            log.info("training: test-ready notice failed", exc_info=True)
    db.commit()
    return told


def complete_module(db: Session, emp: Employee, progress_id: int) -> dict:
    p, a, m = _own(db, emp, progress_id)
    _unlocked(p)
    if m.files:
        raise HTTPException(status_code=409, detail="Finish each file of this module — they open one by one.")
    if is_approved(tests.get_for(db, m.id)):
        raise HTTPException(status_code=409, detail="This module has a test — take the test to finish it.")
    p.status, p.done_at = "done", p.done_at or _now()
    p.opened_at = p.opened_at or _now()
    db.flush()
    reconcile(db, a)
    db.commit()
    return {"done": True}


def start_test(db: Session, emp: Employee, progress_id: int, file_key: str | None = None) -> dict:
    p, a, m = _own(db, emp, progress_id)
    _unlocked(p)
    title = m.title
    if file_key:
        r = _file_row(db, p, file_key)
        r.opened_at = r.opened_at or _now()
        title = next((f["name"] for f in (m.files or []) if f.get("key") == file_key), m.title)
    else:
        frows = _file_rows(db, [p.id]).get(p.id) or {}
        keys = [f["key"] for f in ordered_files(m.files)]
        if any(not satisfied((frows.get(k).status if frows.get(k) else "locked"),
                             frows.get(k).passed if frows.get(k) else None, a.require_pass) for k in keys):
            raise HTTPException(status_code=409, detail="Finish every file of the module first — the module "
                                                        "test comes after them.")
    t = tests.get_for(db, m.id, file_key)
    if not is_approved(t):
        if not file_key and tests.module_test_required(m.files):
            raise HTTPException(status_code=409, detail="The module test is being prepared — RMG approves it "
                                                        "soon and you will be told. The next module opens after it.")
        raise HTTPException(status_code=409, detail="There is no test here yet — mark it as done instead.")
    at = TrainingAttempt(progress_id=p.id, assessment_id=t.id, file_key=file_key or None, questions=list(t.questions))
    p.opened_at = p.opened_at or _now()
    db.add(at); db.commit()
    return {"attempt_id": at.id, "module": m.title, "title": title, "file_key": file_key or None,
            "pass_mark": t.pass_mark, "questions": tests.public_questions(at.questions)}


def _record(target, result: dict, require_pass: bool) -> None:
    target.attempts = (target.attempts or 0) + 1
    target.last_score = result["score"]
    target.best_score = max(float(target.best_score or 0), result["score"])
    target.passed = bool(target.passed) or result["passed"]
    if counts_as_done(require_pass, result["passed"]):
        target.status, target.done_at = "done", target.done_at or _now()


def _after(db: Session, a: TrainingAssignment, p: TrainingProgress) -> dict:
    """What opens next: the next file of this module, else the next module."""
    db.refresh(p)
    m = db.get(TrainingModule, p.module_id)
    frows = _file_rows(db, [p.id]).get(p.id) or {}
    nxt_file = next((f for f in ordered_files(m.files) if frows.get(f["key"]) and frows[f["key"]].status == "open"),
                    None)
    final_ok = is_approved(tests.get_for(db, m.id))
    final_next = p.status == "open" and not nxt_file and final_ok
    final_waiting = p.status == "open" and not nxt_file and not final_ok and tests.module_test_required(m.files)
    nxt_mod = None
    if p.status == "done":
        nxt = next((r for r in _progress_rows(db, a.id) if r.status == "open"), None)
        nxt_mod = db.get(TrainingModule, nxt.module_id) if nxt else None
    return {"next_file": nxt_file["name"] if nxt_file else None, "module_test_next": final_next,
            "module_test_waiting": final_waiting,
            "module_done": p.status == "done", "next_module": nxt_mod.title if nxt_mod else None,
            "course_done": a.status == "Completed"}


def submit_test(db: Session, emp: Employee, attempt_id: int, answers: dict) -> dict:
    at = db.get(TrainingAttempt, attempt_id)
    if not at:
        raise HTTPException(status_code=404, detail="Test not found")
    p, a, m = _own(db, emp, at.progress_id)
    if at.submitted_at is not None:
        raise HTTPException(status_code=409, detail="This test was already submitted — start it again to retake.")
    t = db.get(TrainingAssessment, at.assessment_id) if at.assessment_id else None
    pass_mark = t.pass_mark if t else tests.DEFAULT_PASS_MARK
    result = tests.score(at.questions, answers or {}, pass_mark)
    at.answers = {str(k): v for k, v in (answers or {}).items()}
    at.correct, at.total, at.score, at.passed = result["correct"], result["total"], result["score"], result["passed"]
    at.submitted_at = _now()
    if at.file_key:
        r = db.execute(select(TrainingFileProgress).where(TrainingFileProgress.progress_id == p.id,
                                                          TrainingFileProgress.file_key == at.file_key)).scalar()
        if r is None:
            r = TrainingFileProgress(progress_id=p.id, file_key=at.file_key, status="open", attempts=0)
            db.add(r)
        _record(r, result, a.require_pass)
        what = next((f["name"] for f in (m.files or []) if f.get("key") == at.file_key), m.title)
    else:
        p.attempts = (p.attempts or 0) + 1
        p.last_score = result["score"]
        p.best_score = max(float(p.best_score or 0), result["score"])
        p.passed = bool(p.passed) or result["passed"]
        what = f"{m.title} module"
    db.flush()
    reconcile(db, a)
    db.commit()
    _tell_done(db, emp, a, m, result, what)
    nxt = _after(db, a, p)
    if nxt["module_test_waiting"]:
        _tell_waiting(db, emp, a, m)
    return {**result, "pass_mark": pass_mark, **nxt}


def attempts_for(db: Session, progress_ids: list[int]) -> dict[int, list[dict]]:
    if not progress_ids:
        return {}
    out: dict[int, list[dict]] = {}
    for at in db.execute(select(TrainingAttempt).where(TrainingAttempt.progress_id.in_(progress_ids),
                                                       TrainingAttempt.submitted_at.isnot(None))
                         .order_by(TrainingAttempt.submitted_at.desc())).scalars():
        out.setdefault(at.progress_id, []).append({
            "id": at.id, "score": _num(at.score), "correct": at.correct, "total": at.total, "file_key": at.file_key,
            "passed": at.passed, "submitted_at": _iso(at.submitted_at)})
    return out


# ------------------------------------------------------------------ test results (6 Dec 2026)
def results_summary(tests_out: list[dict]) -> dict:
    """PURE. Totals over the tests listed (every attempt counts once)."""
    scores = [t["score"] for t in tests_out if t.get("score") is not None]
    return {
        "tests": len(tests_out),
        "passed": sum(1 for t in tests_out if t.get("passed")),
        "not_passed": sum(1 for t in tests_out if t.get("passed") is False),
        "average": round(sum(scores) / len(scores), 1) if scores else None,
        "best": max(scores) if scores else None,
        "questions": sum(t.get("total") or 0 for t in tests_out),
        "correct": sum(t.get("correct") or 0 for t in tests_out),
    }


def test_results(db: Session, employee_id: int) -> dict:
    """Every test the employee has submitted, newest first, with each question, the option they
    picked, the right option, why, and the score. For RMG / GM / Admin / CEO (Bench) and the
    Reporting Manager (My Team). The questions are the ones AS ASKED (stored on the attempt), so a
    later edit of the test never changes what is shown."""
    q = (select(TrainingAttempt, TrainingProgress, TrainingAssignment, TrainingModule)
         .join(TrainingProgress, TrainingProgress.id == TrainingAttempt.progress_id)
         .join(TrainingAssignment, TrainingAssignment.id == TrainingProgress.assignment_id)
         .join(TrainingModule, TrainingModule.id == TrainingProgress.module_id)
         .where(TrainingAssignment.employee_id == employee_id, TrainingAttempt.submitted_at.isnot(None))
         .order_by(TrainingAttempt.submitted_at.desc(), TrainingAttempt.id.desc()))
    rows = db.execute(q).all()
    marks: dict[int, int] = {}
    ids = {at.assessment_id for at, *_ in rows if at.assessment_id}
    if ids:
        for t in db.execute(select(TrainingAssessment).where(TrainingAssessment.id.in_(ids))).scalars():
            marks[t.id] = t.pass_mark
    # attempt number per (progress, file key), counted oldest first
    order: dict[tuple, list[int]] = {}
    for at, *_ in sorted(rows, key=lambda r: (r[0].submitted_at, r[0].id)):
        order.setdefault((at.progress_id, at.file_key or ""), []).append(at.id)
    out = []
    for at, p, a, m in rows:
        pass_mark = marks.get(at.assessment_id, tests.DEFAULT_PASS_MARK)
        scored = tests.score(at.questions or [], at.answers or {}, pass_mark)
        srcs = {str(x.get("id")): x.get("src") for x in (at.questions or []) if isinstance(x, dict)}
        for r in scored["rows"]:
            r["src"] = srcs.get(str(r["id"]))
        f = next((x for x in (m.files or []) if x.get("key") == at.file_key), None) if at.file_key else None
        tries = order.get((at.progress_id, at.file_key or ""), [])
        out.append({
            "id": at.id, "assignment_id": a.id, "course": a.title, "module": m.title, "module_position": p.position,
            "kind": "file" if at.file_key else "module",
            "test_name": (f or {}).get("name") or at.file_key if at.file_key else "Module test — all files",
            "file_key": at.file_key, "submitted_at": _iso(at.submitted_at), "started_at": _iso(at.started_at),
            "attempt": (tries.index(at.id) + 1) if at.id in tries else 1, "attempts": len(tries),
            "correct": at.correct if at.correct is not None else scored["correct"],
            "total": at.total if at.total is not None else scored["total"],
            "score": _num(at.score) if at.score is not None else scored["score"],
            "passed": at.passed if at.passed is not None else scored["passed"], "pass_mark": pass_mark,
            "questions": scored["rows"],
        })
    return {"tests": out, "summary": results_summary(out)}


# ------------------------------------------------------------------ learners overview (10 Dec 2026)
LEARNER_STATES = ("overdue", "in_progress", "not_started", "completed")


def learner_state(*, active: int, completed: int, overdue: bool, percent: int, tests: int) -> str:
    """PURE. One word for where a person stands across every course they were given.
    overdue  → an active course (or one of its modules) is past its due date
    completed → nothing active left and at least one course finished
    not_started → active courses, nothing done and no test taken
    in_progress → everything else."""
    if active and overdue:
        return "overdue"
    if not active:
        return "completed" if completed else "not_started"
    if percent == 0 and tests == 0:
        return "not_started"
    return "in_progress"


def learners_overview(db: Session, *, employee_ids=None, search: str = "", state: str = "",
                      course_id: int | None = None) -> dict:
    """Every person who was given training, one row each: each course with its progress and the
    module / file they are on, plus their test scores — so RMG / GM (Bench & Deployed ▸ Training
    plans) and a Reporting Manager (My Team) see everyone at once and open a person only for the
    detail. READ-ONLY: statuses are the stored ones (`reconcile` keeps them current on every read
    and action of the person), so this page never writes. `employee_ids` limits it (My Team);
    None = everyone. Batched: assignments, their progress / modules / tests / file rows, the
    employees and every submitted attempt — a fixed number of queries for the whole page."""
    from models.masters import Designation

    q = select(TrainingAssignment).where(TrainingAssignment.status != "Cancelled")
    if employee_ids is not None:
        ids = list(employee_ids)
        if not ids:
            return {"rows": [], "counts": {k: 0 for k in LEARNER_STATES} | {"all": 0},
                    "summary": {"people": 0, "tests": 0, "average": None}, "courses": []}
        q = q.where(TrainingAssignment.employee_id.in_(ids))
    assignments = list(db.execute(q.order_by(TrainingAssignment.created_at.desc())).scalars())
    progress, mods, asmts, frows = _bundle(db, assignments)
    by: dict[int, list] = {}
    for p in progress:
        by.setdefault(p.assignment_id, []).append(p)
    emp_ids = {a.employee_id for a in assignments}
    emps = {e.id: e for e in db.execute(select(Employee).where(Employee.id.in_(emp_ids))).scalars()} if emp_ids else {}
    des_ids = {e.designation_id for e in emps.values() if e.designation_id}
    desig = dict(db.execute(select(Designation.id, Designation.name).where(Designation.id.in_(des_ids))).all()) \
        if des_ids else {}

    # every submitted test of these people (scores only)
    tests_of: dict[int, list[dict]] = {}
    if assignments:
        aq = (select(TrainingAttempt.score, TrainingAttempt.passed, TrainingAttempt.submitted_at,
                     TrainingAttempt.file_key, TrainingAssignment.employee_id, TrainingAssignment.title,
                     TrainingModule.title, TrainingModule.files)
              .join(TrainingProgress, TrainingProgress.id == TrainingAttempt.progress_id)
              .join(TrainingAssignment, TrainingAssignment.id == TrainingProgress.assignment_id)
              .join(TrainingModule, TrainingModule.id == TrainingProgress.module_id)
              .where(TrainingAssignment.id.in_([a.id for a in assignments]),
                     TrainingAttempt.submitted_at.isnot(None))
              .order_by(TrainingAttempt.submitted_at.desc()))
        for score, passed, at, fkey, eid, course, module, files in db.execute(aq).all():
            name = "Module test — all files"
            if fkey:
                f = next((x for x in (files or []) if isinstance(x, dict) and x.get("key") == fkey), None)
                name = (f or {}).get("name") or fkey
            tests_of.setdefault(eid, []).append({"score": _num(score), "passed": passed, "at": _iso(at),
                                                 "test": name, "course": course, "module": module})

    per: dict[int, list[dict]] = {}
    for a in assignments:
        out = assignment_out(a, by.get(a.id, []), mods, asmts, frows, for_employee=False)
        cur = out["current"]
        cur_file = None
        if cur and cur.get("current_file"):
            cur_file = next((f for f in cur["files"] if f["key"] == cur["current_file"]), None)
        mods_brief = [_module_brief(m) for m in out["modules"]]
        per.setdefault(a.employee_id, []).append({
            "modules": mods_brief,
            "last_activity": max([x for m in mods_brief for x in [m["last_activity"]] if x], default=None),
            "id": out["id"], "course_id": out["course_id"], "title": out["title"], "status": out["status"],
            "percent": out["percent"], "done": out["done"], "total": out["total"],
            "files_done": out["files_done"], "files_total": out["files_total"],
            "due_date": out["due_date"],
            "overdue": bool(out["overdue"] or (out["status"] == "Active" and any(m["overdue"] for m in out["modules"]))),
            "average_score": out["average_score"], "assigned_by_name": out["assigned_by_name"],
            "created_at": out["created_at"], "completed_at": out["completed_at"],
            "current_module": cur["title"] if cur else None,
            "current_step": (cur_file or {}).get("name") or (cur["label"] if cur else None),
            "waiting_test": bool(cur and (cur.get("final_waiting") or (cur_file or {}).get("test_waiting"))),
        })

    term = (search or "").strip().lower()
    rows = []
    for eid, courses in per.items():
        e = emps.get(eid)
        if not e or not e.is_active:
            continue
        if course_id and not any(c["course_id"] == course_id for c in courses):
            continue
        name = _name(e)
        if term and term not in " ".join([name, e.employee_code or "", desig.get(e.designation_id, "") or "",
                                          *[c["title"] for c in courses]]).lower():
            continue
        courses.sort(key=lambda c: (c["status"] != "Active", not c["overdue"], c["due_date"] or "9999"))
        active = [c for c in courses if c["status"] == "Active"]
        completed = sum(1 for c in courses if c["status"] == "Completed")
        t = tests_of.get(eid, [])
        scores = [x["score"] for x in t if x["score"] is not None]
        pct = round(sum(c["percent"] for c in active) / len(active)) if active else (100 if completed else 0)
        overdue = any(c["overdue"] for c in active)
        st = learner_state(active=len(active), completed=completed, overdue=overdue, percent=pct, tests=len(t))
        rows.append({
            "employee_id": eid, "name": name, "employee_code": e.employee_code,
            "designation": desig.get(e.designation_id) or e.role_title,
            "state": st, "percent": pct, "active": len(active), "completed": completed, "overdue": overdue,
            "courses": courses,
            "tests": {"taken": len(t), "passed": sum(1 for x in t if x["passed"]),
                      "not_passed": sum(1 for x in t if x["passed"] is False),
                      "average": round(sum(scores) / len(scores), 1) if scores else None,
                      "best": max(scores) if scores else None,
                      "recent": t[:5]},
            "last_activity": max([x for x in [t[0]["at"] if t else None,
                                              *[c["last_activity"] or c["created_at"] for c in courses]] if x],
                                 default=None),
            "has_login": bool(e.user_id),
        })
    counts = {k: sum(1 for r in rows if r["state"] == k) for k in LEARNER_STATES}
    counts["all"] = len(rows)
    if state in LEARNER_STATES:
        rows = [r for r in rows if r["state"] == state]
    order = {"overdue": 0, "in_progress": 1, "not_started": 2, "completed": 3}
    rows.sort(key=lambda r: (order[r["state"]], -(r["percent"] or 0), r["name"].lower()))
    all_scores = [x["score"] for eid in per for x in tests_of.get(eid, []) if x["score"] is not None]
    courses_list = sorted({(c["course_id"], c["title"]) for cs in per.values() for c in cs}, key=lambda x: x[1].lower())
    return {"rows": rows, "counts": counts,
            "summary": {"people": counts["all"], "tests": len(all_scores),
                        "average": round(sum(all_scores) / len(all_scores), 1) if all_scores else None},
            "courses": [{"id": i, "title": t} for i, t in courses_list]}


def _module_brief(m: dict) -> dict:
    """What the hover card on a course shows (10 Dec 2026): each module and each file with its
    status, label and test score — no URLs, no descriptions."""
    files = [{k: f.get(k) for k in ("key", "name", "kind", "status", "label", "has_test", "test_waiting",
                                     "attempts", "last_score", "best_score", "passed", "opened_at", "done_at")}
             for f in m["files"]]
    stamps = [x for f in files for x in (f["opened_at"], f["done_at"]) if x] + \
             [x for x in (m["opened_at"], m["done_at"]) if x]
    return {k: m.get(k) for k in ("module_id", "position", "title", "status", "label", "minutes", "due_date",
                                  "overdue", "done_at", "opened_at", "files_done", "files_total", "final_test",
                                  "final_required", "final_waiting", "attempts", "last_score", "best_score",
                                  "passed", "current_file")} | {"files": files, "last_activity": max(stamps, default=None)}


REMIND_EVENT = "training.reminder"


def remind(db: Session, emp: Employee, *, actor_name: str, assignment_id: int | None = None,
           note: str = "") -> dict:
    """A nudge to the person from the overview (10 Dec 2026): bell (+ email when employee mail is
    on) naming each active course, where they are and its due date. Once a day per course."""
    q = select(TrainingAssignment).where(TrainingAssignment.employee_id == emp.id,
                                         TrainingAssignment.status == "Active")
    if assignment_id:
        q = q.where(TrainingAssignment.id == assignment_id)
    assignments = list(db.execute(q).scalars())
    if not assignments:
        raise HTTPException(status_code=409, detail=f"{_name(emp)} has no course in progress to be reminded about.")
    progress, mods, asmts, frows = _bundle(db, assignments)
    by: dict[int, list] = {}
    for p in progress:
        by.setdefault(p.assignment_id, []).append(p)
    lines = []
    for a in assignments:
        out = assignment_out(a, by.get(a.id, []), mods, asmts, frows, for_employee=False)
        cur = out["current"]
        where = ""
        if cur:
            f = next((x for x in cur["files"] if x["key"] == cur.get("current_file")), None)
            where = f" — you are on {cur['title']}" + (f" · {f['name']}" if f else "")
        due = f", due {out['due_date']}" if out["due_date"] else ""
        lines.append(f"{a.title}: {out['percent']}% done{where}{due}.")
    title = "Reminder: continue your training"
    body = (f"{actor_name} asked you to continue your training. " + " ".join(lines) +
            (f" Note: {note.strip()}" if (note or "").strip() else "") +
            " Open My Workspace ▸ Training to carry on.")
    from services.notify import notify_employee
    key = f"training_remind:{emp.id}:{assignment_id or 'all'}:{date.today().isoformat()}"
    with db.begin_nested():
        reached = notify_employee(db, emp, title, body, "/admin/?view=crm&p=my-workspace&tab=training",
                                  event=REMIND_EVENT, dedupe_key=key)
    db.commit()
    if not reached:
        raise HTTPException(status_code=409, detail=f"{_name(emp)} has no login linked and employee emails are off — "
                                                    "nothing could reach them.")
    return {"courses": len(assignments), "message": f"Reminder sent to {_name(emp)}."}
