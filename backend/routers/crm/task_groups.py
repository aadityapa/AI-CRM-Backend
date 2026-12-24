"""Task groups — team task management like IBM DOORS (21 Dec 2026).

Rules: `services/task_groups.py`. Every route needs a CRM login (employees
included — they are the members); a group answers 404 to anyone not in it
(Admin / CEO see all). Literal routes are declared before `/{group_id}`.

* `GET  /api/task-groups/summary` — sidebar badge: my open tasks / reviews.
* `GET  /api/task-groups/meta` · `/people?q=` · `/projects?q=`
* `GET  /api/task-groups[?all=true]` · `POST /api/task-groups`
* `GET|PUT|DELETE /api/task-groups/{id}` · `POST …/archive`
* `POST …/members` · `PUT|DELETE …/members/{user_id}`
* `GET|POST …/items` · `GET|PUT|DELETE …/items/{item_id}` · `POST …/items/{item_id}/move`
* `POST …/items/{item_id}/comments` · `DELETE …/comments/{comment_id}` · `POST …/files`
* `GET|POST …/specs` · `GET|PUT|DELETE …/specs/{spec_id}` · `POST …/specs/{spec_id}/files`
* `POST …/specs/{spec_id}/cases` · `PUT|DELETE …/specs/{spec_id}/cases/{case_id}` · `POST …/cases/{case_id}/run`
* `GET …/traceability` · `GET …/dashboard` · `GET …/activity` · `GET …/export.csv`
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from crm_deps import CurrentUser, any_crm_role, get_crm_db, not_hidden
from models.task_groups import TaskComment, TaskTestCase
from schemas.common import envelope
from services import task_groups as svc
from services.crm_common import save_upload_hashed

router = APIRouter(prefix="/api/task-groups", tags=["CRM: Task groups"],
                   # Membership opens a group; Admin / CEO can still switch the page
                   # off for one login (Users ▸ Manage ▸ Roles & tabs).
                   dependencies=[Depends(not_hidden("task-groups", any_crm_role))])


class MemberIn(BaseModel):
    user_id: int
    role: str = "Member"


class GroupIn(BaseModel):
    name: str = Field(..., max_length=200)
    description: str | None = None
    project_id: int | None = None
    color: str | None = None
    members: list[MemberIn] = []


class GroupUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    project_id: int | None = None
    color: str | None = None


class ArchiveIn(BaseModel):
    archived: bool = True


class MembersIn(BaseModel):
    members: list[MemberIn]


class RoleIn(BaseModel):
    role: str


class ItemIn(BaseModel):
    kind: str = "task"
    title: str
    description: str | None = None
    priority: str = "Medium"
    assignee_id: int | None = None
    reviewer_id: int | None = None
    due_date: str | None = None
    estimate_hours: float | None = None
    requirement_id: int | None = None
    parent_id: int | None = None


class MoveIn(BaseModel):
    to: str
    reason: str = ""
    reviewer_id: int | None = None
    blocked_by_id: int | None = None


class FileRef(BaseModel):
    url: str
    name: str = ""
    size: int | None = None


class CommentIn(BaseModel):
    body: str = ""
    mentions: list[int] = []
    files: list[FileRef] = []


class SpecIn(BaseModel):
    title: str
    description: str | None = None
    requirement_id: int | None = None
    task_id: int | None = None


class CaseIn(BaseModel):
    title: str | None = None
    steps: str | None = None
    expected: str | None = None


class RunIn(BaseModel):
    result: str
    note: str = ""


def _set(body: BaseModel) -> dict:
    return {k: getattr(body, k) for k in body.model_fields_set}


# ------------------------------------------------------------------ literal routes

@router.get("/summary")
def summary(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(any_crm_role)):
    return envelope(data=svc.summary(db, user))


@router.get("/meta")
def meta(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(any_crm_role)):
    return envelope(data={
        "roles": list(svc.ROLES), "statuses": list(svc.STATUSES), "priorities": list(svc.PRIORITIES),
        "results": list(svc.RESULTS), "permissions": {k: sorted(v) for k, v in svc.PERMISSIONS.items()},
        "coverage_words": svc.COVERAGE_WORDS, "can_create": svc.may_create(db, user),
        "is_admin": user.is_admin, "me": user.id,
    })


@router.get("/people")
def people(q: str = "", db: Session = Depends(get_crm_db), user: CurrentUser = Depends(any_crm_role)):
    return envelope(data=svc.people(db, q))


@router.get("/projects")
def projects(q: str = "", db: Session = Depends(get_crm_db), user: CurrentUser = Depends(any_crm_role)):
    return envelope(data=svc.project_options(db, q))


@router.get("")
def list_groups(all: bool = False, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(any_crm_role)):
    return envelope(data=svc.groups_for(db, user, all_groups=all),
                    meta={"can_create": svc.may_create(db, user), "is_admin": user.is_admin})


@router.post("")
def create_group(body: GroupIn, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(any_crm_role)):
    g = svc.create_group(db, user, name=body.name, description=body.description or "", project_id=body.project_id,
                         color=body.color, members=[m.model_dump() for m in body.members])
    return envelope(data={"id": g.id}, message=f"Group \"{g.name}\" created — everyone added was told.")


# ------------------------------------------------------------------ one group

@router.get("/{group_id}")
def get_group(group_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(any_crm_role)):
    g, role = svc.load_group(db, group_id, user)
    return envelope(data=svc.group_detail(db, g, role, user))


@router.put("/{group_id}")
def update_group(group_id: int, body: GroupUpdate, db: Session = Depends(get_crm_db),
                 user: CurrentUser = Depends(any_crm_role)):
    g, role = svc.load_group(db, group_id, user)
    svc.update_group(db, g, role, user, _set(body))
    return envelope(data=svc.group_detail(db, g, role, user), message="Group saved.")


@router.post("/{group_id}/archive")
def archive_group(group_id: int, body: ArchiveIn, db: Session = Depends(get_crm_db),
                  user: CurrentUser = Depends(any_crm_role)):
    g, role = svc.load_group(db, group_id, user)
    svc.set_archived(db, g, role, user, body.archived)
    return envelope(data={"archived": body.archived},
                    message="Group archived — read only now." if body.archived else "Group restored.")


@router.delete("/{group_id}")
def delete_group(group_id: int, confirm: str = "", db: Session = Depends(get_crm_db),
                 user: CurrentUser = Depends(any_crm_role)):
    g, role = svc.load_group(db, group_id, user)
    name = g.name
    svc.delete_group(db, g, role, user, confirm)
    return envelope(data=None, message=f"Group \"{name}\" deleted.")


@router.post("/{group_id}/members")
def add_members(group_id: int, body: MembersIn, db: Session = Depends(get_crm_db),
                user: CurrentUser = Depends(any_crm_role)):
    g, role = svc.load_group(db, group_id, user)
    res = svc.add_members(db, g, role, user, [m.model_dump() for m in body.members])
    words = f"{len(res['added'])} added and told." + (f" Already in: {', '.join(res['skipped'])}." if res["skipped"] else "")
    return envelope(data=res, message=words)


@router.put("/{group_id}/members/{member_user_id}")
def change_member(group_id: int, member_user_id: int, body: RoleIn, db: Session = Depends(get_crm_db),
                  user: CurrentUser = Depends(any_crm_role)):
    g, role = svc.load_group(db, group_id, user)
    svc.change_member(db, g, role, user, member_user_id, body.role)
    return envelope(data=None, message=f"Role changed to {body.role}.")


@router.delete("/{group_id}/members/{member_user_id}")
def remove_member(group_id: int, member_user_id: int, db: Session = Depends(get_crm_db),
                  user: CurrentUser = Depends(any_crm_role)):
    g, role = svc.load_group(db, group_id, user)
    svc.remove_member(db, g, role, user, member_user_id)
    return envelope(data=None, message="You left the group." if member_user_id == user.id else "Removed from the group.")


# ------------------------------------------------------------------ items

@router.get("/{group_id}/items")
def list_items(group_id: int, kind: str = "task", status: str = "", assignee: str = "", priority: str = "",
               q: str = "", db: Session = Depends(get_crm_db), user: CurrentUser = Depends(any_crm_role)):
    g, _role = svc.load_group(db, group_id, user)
    return envelope(data=svc.list_items(db, g, kind=kind, status=status, assignee=assignee, priority=priority,
                                        q=q, me_id=user.id))


@router.post("/{group_id}/items")
def create_item(group_id: int, body: ItemIn, db: Session = Depends(get_crm_db),
                user: CurrentUser = Depends(any_crm_role)):
    g, role = svc.load_group(db, group_id, user)
    it = svc.create_item(db, g, role, user, body.model_dump())
    return envelope(data=svc.item_detail(db, g, role, user, it),
                    message=f"{svc.item_code(it.kind, it.number)} added.")


@router.get("/{group_id}/items/{item_id}")
def get_item(group_id: int, item_id: int, db: Session = Depends(get_crm_db),
             user: CurrentUser = Depends(any_crm_role)):
    g, role = svc.load_group(db, group_id, user)
    return envelope(data=svc.item_detail(db, g, role, user, svc.load_item(db, g, item_id)))


@router.put("/{group_id}/items/{item_id}")
def update_item(group_id: int, item_id: int, body: ItemIn, db: Session = Depends(get_crm_db),
                user: CurrentUser = Depends(any_crm_role)):
    g, role = svc.load_group(db, group_id, user)
    it = svc.load_item(db, g, item_id)
    data = _set(body)
    data.pop("kind", None)
    svc.update_item(db, g, role, user, it, data)
    return envelope(data=svc.item_detail(db, g, role, user, it), message="Saved.")


@router.delete("/{group_id}/items/{item_id}")
def delete_item(group_id: int, item_id: int, db: Session = Depends(get_crm_db),
                user: CurrentUser = Depends(any_crm_role)):
    g, role = svc.load_group(db, group_id, user)
    svc.delete_item(db, g, role, user, svc.load_item(db, g, item_id))
    return envelope(data=None, message="Deleted.")


@router.post("/{group_id}/items/{item_id}/move")
def move_item(group_id: int, item_id: int, body: MoveIn, db: Session = Depends(get_crm_db),
              user: CurrentUser = Depends(any_crm_role)):
    g, role = svc.load_group(db, group_id, user)
    it = svc.load_item(db, g, item_id)
    svc.move(db, g, role, user, it, body.to, reason=body.reason, reviewer_id=body.reviewer_id,
             blocked_by_id=body.blocked_by_id)
    return envelope(data=svc.item_detail(db, g, role, user, it), message=f"Moved to {body.to}.")


@router.post("/{group_id}/items/{item_id}/comments")
def add_comment(group_id: int, item_id: int, body: CommentIn, db: Session = Depends(get_crm_db),
                user: CurrentUser = Depends(any_crm_role)):
    g, role = svc.load_group(db, group_id, user)
    it = svc.load_item(db, g, item_id)
    svc.add_comment(db, g, role, user, it, body.body, body.mentions, [f.model_dump() for f in body.files])
    return envelope(data=svc.item_detail(db, g, role, user, it), message="Comment added.")


@router.delete("/{group_id}/comments/{comment_id}")
def delete_comment(group_id: int, comment_id: int, db: Session = Depends(get_crm_db),
                   user: CurrentUser = Depends(any_crm_role)):
    g, role = svc.load_group(db, group_id, user)
    c = db.get(TaskComment, comment_id)
    if c is None or svc.load_item(db, g, c.item_id) is None:
        raise HTTPException(status_code=404, detail="Comment not found.")
    svc.delete_comment(db, g, role, user, c)
    return envelope(data=None, message="Comment deleted.")


@router.post("/{group_id}/files")
def upload_file(group_id: int, file: UploadFile = File(...), db: Session = Depends(get_crm_db),
                user: CurrentUser = Depends(any_crm_role)):
    _g, role = svc.load_group(db, group_id, user)
    svc.need(role, "comment", "Viewers can only read this group.")
    url, _sha, size = save_upload_hashed(file, svc.FILES_DIR)
    return envelope(data={"url": url, "name": file.filename or "file", "size": size})


# ------------------------------------------------------------------ test specifications

@router.get("/{group_id}/specs")
def list_specs(group_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(any_crm_role)):
    g, _role = svc.load_group(db, group_id, user)
    return envelope(data=svc.list_specs(db, g))


@router.post("/{group_id}/specs")
def create_spec(group_id: int, body: SpecIn, db: Session = Depends(get_crm_db),
                user: CurrentUser = Depends(any_crm_role)):
    g, role = svc.load_group(db, group_id, user)
    s = svc.create_spec(db, g, role, user, body.model_dump())
    return envelope(data=svc.spec_detail(db, g, s), message=f"{svc.code('TS', s.number)} created.")


@router.get("/{group_id}/specs/{spec_id}")
def get_spec(group_id: int, spec_id: int, db: Session = Depends(get_crm_db),
             user: CurrentUser = Depends(any_crm_role)):
    g, _role = svc.load_group(db, group_id, user)
    return envelope(data=svc.spec_detail(db, g, svc.load_spec(db, g, spec_id)))


@router.put("/{group_id}/specs/{spec_id}")
def update_spec(group_id: int, spec_id: int, body: SpecIn, db: Session = Depends(get_crm_db),
                user: CurrentUser = Depends(any_crm_role)):
    g, role = svc.load_group(db, group_id, user)
    s = svc.load_spec(db, g, spec_id)
    svc.update_spec(db, g, role, user, s, _set(body))
    return envelope(data=svc.spec_detail(db, g, s), message="Saved.")


@router.delete("/{group_id}/specs/{spec_id}")
def delete_spec(group_id: int, spec_id: int, db: Session = Depends(get_crm_db),
                user: CurrentUser = Depends(any_crm_role)):
    g, role = svc.load_group(db, group_id, user)
    svc.delete_spec(db, g, role, user, svc.load_spec(db, g, spec_id))
    return envelope(data=None, message="Test specification deleted.")


@router.post("/{group_id}/specs/{spec_id}/files")
def upload_spec_file(group_id: int, spec_id: int, file: UploadFile = File(...), note: str = Form(""),
                     db: Session = Depends(get_crm_db), user: CurrentUser = Depends(any_crm_role)):
    g, role = svc.load_group(db, group_id, user)
    s = svc.load_spec(db, g, spec_id)
    svc.need(role, "specs", "Viewers can only read this group.")
    url, _sha, size = save_upload_hashed(file, svc.FILES_DIR)
    f = svc.add_spec_file(db, g, role, user, s, url=url, name=file.filename or "document", size=size, note=note)
    return envelope(data=svc.spec_detail(db, g, s), message=f"Version {f.version} uploaded — earlier versions kept.")


def _case(db: Session, spec_id: int, case_id: int) -> TaskTestCase:
    c = db.get(TaskTestCase, case_id)
    if c is None or c.spec_id != spec_id:
        raise HTTPException(status_code=404, detail="Test case not found.")
    return c


@router.post("/{group_id}/specs/{spec_id}/cases")
def add_case(group_id: int, spec_id: int, body: CaseIn, db: Session = Depends(get_crm_db),
             user: CurrentUser = Depends(any_crm_role)):
    g, role = svc.load_group(db, group_id, user)
    s = svc.load_spec(db, g, spec_id)
    svc.save_case(db, g, role, user, s, body.model_dump())
    return envelope(data=svc.spec_detail(db, g, s), message="Test case added.")


@router.put("/{group_id}/specs/{spec_id}/cases/{case_id}")
def update_case(group_id: int, spec_id: int, case_id: int, body: CaseIn, db: Session = Depends(get_crm_db),
                user: CurrentUser = Depends(any_crm_role)):
    g, role = svc.load_group(db, group_id, user)
    s = svc.load_spec(db, g, spec_id)
    svc.save_case(db, g, role, user, s, _set(body), _case(db, s.id, case_id))
    return envelope(data=svc.spec_detail(db, g, s), message="Saved.")


@router.delete("/{group_id}/specs/{spec_id}/cases/{case_id}")
def delete_case(group_id: int, spec_id: int, case_id: int, db: Session = Depends(get_crm_db),
                user: CurrentUser = Depends(any_crm_role)):
    g, role = svc.load_group(db, group_id, user)
    s = svc.load_spec(db, g, spec_id)
    svc.delete_case(db, g, role, user, s, _case(db, s.id, case_id))
    return envelope(data=svc.spec_detail(db, g, s), message="Test case deleted.")


@router.post("/{group_id}/specs/{spec_id}/cases/{case_id}/run")
def run_case(group_id: int, spec_id: int, case_id: int, body: RunIn, db: Session = Depends(get_crm_db),
             user: CurrentUser = Depends(any_crm_role)):
    g, role = svc.load_group(db, group_id, user)
    s = svc.load_spec(db, g, spec_id)
    svc.run_case(db, g, role, user, s, _case(db, s.id, case_id), body.result, body.note)
    return envelope(data=svc.spec_detail(db, g, s), message=f"Recorded: {body.result}.")


# ------------------------------------------------------------------ views

@router.get("/{group_id}/traceability")
def traceability(group_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(any_crm_role)):
    g, _role = svc.load_group(db, group_id, user)
    return envelope(data=svc.coverage(db, g))


@router.get("/{group_id}/dashboard")
def dashboard(group_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(any_crm_role)):
    g, _role = svc.load_group(db, group_id, user)
    return envelope(data=svc.dashboard(db, g))


@router.get("/{group_id}/activity")
def activity(group_id: int, limit: int = 100, db: Session = Depends(get_crm_db),
             user: CurrentUser = Depends(any_crm_role)):
    g, _role = svc.load_group(db, group_id, user)
    return envelope(data=svc.activity(db, g, limit))


@router.get("/{group_id}/export.csv")
def export_csv(group_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(any_crm_role)):
    g, _role = svc.load_group(db, group_id, user)
    name = "".join(ch if ch.isalnum() or ch in " -_" else "_" for ch in g.name).strip() or "group"
    return Response(content=svc.export_csv(db, g), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{name} tasks.csv"'})
