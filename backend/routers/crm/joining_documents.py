"""Joining documents — HR only (26 Nov 2026). See `services/joining_documents.py`.

The checklist (Admin / CEO change it; HR reads it):
  GET    /api/joining-document-types
  POST   /api/joining-document-types                {group, name, description?, required}
  PUT    /api/joining-document-types/{id}           any of the above + is_active, sort_order
  DELETE /api/joining-document-types/{id}           deleted, or hidden when someone gave it
  POST   /api/joining-document-types/reorder        {ids: [...]}
One employee (HR, Admin / CEO):
  GET    /api/employees/{id}/joining-documents
  POST   /api/employees/{id}/joining-documents/{type_id}/files       multipart `files`
  DELETE /api/employees/{id}/joining-documents/{type_id}/files/{name}
  PUT    /api/employees/{id}/joining-documents/{type_id}             {mark: verified|not_applicable|null, note?}
  GET    /api/joining-document-files/{employee_id}/{name}            the file itself (never /api/crm-files)
"""
from __future__ import annotations

import mimetypes

from fastapi import APIRouter, Depends, File, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from crm_deps import CurrentUser, any_crm_role, get_crm_db
from schemas.common import envelope
from services import joining_documents as svc
from services.crm_common import INLINE_SAFE_EXTENSIONS
from services.employees import get_employee_or_404

router = APIRouter(tags=["CRM: Joining documents"])


class TypeIn(BaseModel):
    group: str = Field(max_length=80)
    name: str = Field(max_length=160)
    description: str | None = Field(default=None, max_length=400)
    required: bool = True


class TypeUpdate(BaseModel):
    group: str | None = Field(default=None, max_length=80)
    name: str | None = Field(default=None, max_length=160)
    description: str | None = Field(default=None, max_length=400)
    required: bool | None = None
    is_active: bool | None = None
    sort_order: int | None = None


class ReorderIn(BaseModel):
    ids: list[int] = Field(default_factory=list, max_length=500)


class MarkIn(BaseModel):
    mark: str | None = None
    note: str | None = Field(default=None, max_length=svc.MAX_NOTE)


def _see(user: CurrentUser = Depends(any_crm_role)) -> CurrentUser:
    svc.ensure_may_see(user)
    return user


def _manage(user: CurrentUser = Depends(any_crm_role)) -> CurrentUser:
    svc.ensure_may_manage(user)
    return user


# ------------------------------------------------------------------ the checklist

@router.get("/api/joining-document-types")
def list_types(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(_see)):
    rows = svc.types_payload(db)
    db.commit()
    return envelope(data=rows, meta={"can_manage": svc.may_manage(user),
                                     "groups": sorted({r["group"] for r in rows})})


@router.post("/api/joining-document-types/reorder")
def reorder_types(body: ReorderIn, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(_manage)):
    svc.reorder(db, body.ids)
    db.commit()
    return envelope(data=svc.types_payload(db), message="Order saved")


@router.post("/api/joining-document-types")
def create_type(body: TypeIn, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(_manage)):
    t = svc.create_type(db, user, group=body.group, name=body.name, description=body.description,
                        required=body.required)
    db.commit()
    return envelope(data=svc.type_out(t), message=f"“{t.name}” added — it now shows on every employee")


@router.put("/api/joining-document-types/{type_id}")
def update_type(type_id: int, body: TypeUpdate, db: Session = Depends(get_crm_db),
                user: CurrentUser = Depends(_manage)):
    t = svc.update_type(db, type_id, **body.model_dump(exclude_unset=True))
    db.commit()
    return envelope(data=svc.type_out(t), message="Saved")


@router.delete("/api/joining-document-types/{type_id}")
def delete_type(type_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(_manage)):
    how = svc.delete_type(db, type_id)
    db.commit()
    return envelope(data={"id": type_id, "result": how},
                    message="Removed from the list" if how == "deleted"
                    else "Hidden from the list — people who already gave it keep their files")


# ------------------------------------------------------------------ one employee

def _payload(db: Session, emp, user) -> dict:
    out = svc.checklist(db, emp)
    out["can_manage"] = svc.may_manage(user)
    return out


@router.get("/api/employees/{employee_id}/joining-documents")
def employee_documents(employee_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(_see)):
    emp = get_employee_or_404(db, employee_id)
    out = _payload(db, emp, user)
    db.commit()
    return envelope(data=out)


@router.post("/api/employees/{employee_id}/joining-documents/{type_id}/files")
def upload_files(employee_id: int, type_id: int, files: list[UploadFile] = File(...),
                 db: Session = Depends(get_crm_db), user: CurrentUser = Depends(_see)):
    emp = get_employee_or_404(db, employee_id)
    svc.add_files(db, emp, type_id, files, user)
    db.commit()
    n = len(files)
    return envelope(data=_payload(db, emp, user), message=f"{n} file{'s' if n != 1 else ''} uploaded")


@router.delete("/api/employees/{employee_id}/joining-documents/{type_id}/files/{name}")
def delete_file(employee_id: int, type_id: int, name: str, db: Session = Depends(get_crm_db),
                user: CurrentUser = Depends(_see)):
    emp = get_employee_or_404(db, employee_id)
    svc.remove_file(db, emp, type_id, name)
    db.commit()
    return envelope(data=_payload(db, emp, user), message="File removed")


@router.put("/api/employees/{employee_id}/joining-documents/{type_id}")
def mark_document(employee_id: int, type_id: int, body: MarkIn, db: Session = Depends(get_crm_db),
                  user: CurrentUser = Depends(_see)):
    emp = get_employee_or_404(db, employee_id)
    svc.set_mark(db, emp, type_id, body.mark or None, body.note, user)
    db.commit()
    words = {"verified": "Marked verified", "not_applicable": "Marked not needed"}.get(body.mark or "", "Mark cleared")
    return envelope(data=_payload(db, emp, user), message=words)


@router.get("/api/joining-document-files/{employee_id}/{name}")
def get_file(employee_id: int, name: str, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(_see)):
    path, original = svc.file_path(db, employee_id, name)
    ext = path.suffix.lower()
    media = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    inline = ext in INLINE_SAFE_EXTENSIONS
    return FileResponse(path, media_type=media, filename=original,
                        content_disposition_type="inline" if inline else "attachment",
                        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})
