"""Joining documents (26 Nov 2026) — see `models/joining_documents.py`.

Who: HR by role, and Admin / CEO (they keep the checklist). A role grant never
widens it — the papers hold Aadhaar, PAN and salary slips. Everyone else gets
404-free silence: the employee page simply has no tab for them, and every
route answers 403.

A document's state (`state_of`, PURE):
  * "verified"        — HR checked the papers;
  * "not_applicable"  — HR marked it not needed for this person (a fresher has
                        no last-company letters, not everyone has a PG degree);
  * "received"        — files are uploaded, not yet checked;
  * "missing"         — nothing yet (required or optional, see `required`).
"""
from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException, UploadFile
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from models import Employee
from models.joining_documents import EmployeeJoiningDocument, JoiningDocumentType
from services.crm_common import CRM_UPLOAD_DIR, read_upload_capped, safe_upload_extension

log = logging.getLogger("karnex.crm.joining_documents")

FOLDER = "joining_documents"
STATES = ("missing", "received", "verified", "not_applicable")
MARKS = ("verified", "not_applicable")
MAX_FILES_PER_DOCUMENT = 10
MAX_NOTE = 500
FILE_NAME_RE = re.compile(r"^[0-9a-f]{32}\.[a-z0-9]{1,9}$")

#: The list HR asked for (user's order). The migration seeds a frozen copy.
DEFAULT_TYPES = (
    ("Previous employment", "Last Company Appointment / Appraisal Letter", None, True, 10),
    ("Previous employment", "Last Appraisal & Last 3 months' salary slips", None, True, 20),
    ("Previous employment", "Last Company Experience Letter", None, True, 30),
    ("Education", "Post Graduation Degree & Marksheets", "Only if they hold a post-graduate degree", False, 40),
    ("Education", "Graduation Degree & Marksheets", None, True, 50),
    ("Education", "10th / Secondary Certificates", None, True, 60),
    ("Education", "12th / Higher Secondary Certificates", None, True, 70),
    ("Identity Document Collection", "Aadhaar Card", None, True, 80),
    ("Identity Document Collection", "PAN Card", None, True, 90),
    ("Identity Document Collection", "Photograph", "A recent passport-size photograph", True, 100),
)


# ------------------------------------------------------------------ who

def may_see(user) -> bool:
    """HR by role, or Admin / CEO. PURE."""
    roles = set(getattr(user, "roles", None) or ())
    return bool(roles & {"HR", "Admin", "CEO"})


def may_manage(user) -> bool:
    """Who keeps the checklist itself — Admin / CEO. PURE."""
    return bool(set(getattr(user, "roles", None) or ()) & {"Admin", "CEO"})


def ensure_may_see(user) -> None:
    if not may_see(user):
        raise HTTPException(status_code=403, detail="Joining documents are open to HR only")


def ensure_may_manage(user) -> None:
    if not may_manage(user):
        raise HTTPException(status_code=403, detail="Only Admin / CEO change the joining documents list")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(v):
    return v.isoformat() if v else None


def _by(user) -> str | None:
    return getattr(user, "full_name", None) or getattr(user, "username", None)


# ------------------------------------------------------------------ the checklist

def ensure_seeded(db: Session) -> None:
    """Seed the default list when the table is empty (a fresh box / a test DB). Never raises."""
    try:
        with db.begin_nested():
            if db.execute(select(func.count(JoiningDocumentType.id))).scalar():
                return
            now = _now()
            for g, n, d, r, o in DEFAULT_TYPES:
                db.add(JoiningDocumentType(group_name=g, name=n, description=d, required=r, sort_order=o,
                                           created_by_name="System", created_at=now, updated_at=now))
            db.flush()
    except Exception:  # noqa: BLE001
        log.debug("joining document seed skipped", exc_info=True)


def type_out(t: JoiningDocumentType, uploads: int = 0) -> dict:
    return {"id": t.id, "group": t.group_name, "name": t.name, "description": t.description,
            "required": bool(t.required), "sort_order": t.sort_order, "is_active": bool(t.is_active),
            "employees_with_files": uploads}


def list_types(db: Session, include_inactive: bool = False) -> list[JoiningDocumentType]:
    ensure_seeded(db)
    stmt = select(JoiningDocumentType)
    if not include_inactive:
        stmt = stmt.where(JoiningDocumentType.is_active.is_(True))
    return list(db.execute(stmt.order_by(JoiningDocumentType.sort_order, JoiningDocumentType.id)).scalars().all())


def types_payload(db: Session) -> list[dict]:
    rows = list_types(db, include_inactive=True)
    used = dict(db.execute(select(EmployeeJoiningDocument.document_type_id, func.count())
                           .group_by(EmployeeJoiningDocument.document_type_id)).all())
    return [type_out(t, int(used.get(t.id, 0))) for t in rows]


def _clean_text(raw, field: str, limit: int, required: bool = False) -> str | None:
    v = " ".join(str(raw or "").split())[:limit]
    if required and not v:
        raise HTTPException(status_code=400, detail=f"Give the {field}")
    return v or None


def _clash(db: Session, group: str, name: str, skip_id: int | None = None) -> bool:
    stmt = select(JoiningDocumentType.id).where(func.lower(JoiningDocumentType.group_name) == group.lower(),
                                                func.lower(JoiningDocumentType.name) == name.lower())
    if skip_id:
        stmt = stmt.where(JoiningDocumentType.id != skip_id)
    return db.execute(stmt).first() is not None


def create_type(db: Session, user, *, group: str, name: str, description: str | None = None,
                required: bool = True) -> JoiningDocumentType:
    g = _clean_text(group, "group", 80, True)
    n = _clean_text(name, "document name", 160, True)
    if _clash(db, g, n):
        raise HTTPException(status_code=409, detail=f"“{n}” is already in {g}")
    top = db.execute(select(func.max(JoiningDocumentType.sort_order))).scalar() or 0
    now = _now()
    t = JoiningDocumentType(group_name=g, name=n, description=_clean_text(description, "hint", 400),
                            required=bool(required), sort_order=int(top) + 10, is_active=True,
                            created_by_name=_by(user), created_at=now, updated_at=now)
    db.add(t)
    db.flush()
    return t


def update_type(db: Session, type_id: int, **changes) -> JoiningDocumentType:
    t = db.get(JoiningDocumentType, type_id)
    if t is None:
        raise HTTPException(status_code=404, detail="Document not found")
    g = _clean_text(changes["group"], "group", 80, True) if changes.get("group") is not None else t.group_name
    n = _clean_text(changes["name"], "document name", 160, True) if changes.get("name") is not None else t.name
    if (g, n) != (t.group_name, t.name) and _clash(db, g, n, t.id):
        raise HTTPException(status_code=409, detail=f"“{n}” is already in {g}")
    t.group_name, t.name = g, n
    if "description" in changes:
        t.description = _clean_text(changes["description"], "hint", 400)
    for k in ("required", "is_active"):
        if changes.get(k) is not None:
            setattr(t, k, bool(changes[k]))
    if changes.get("sort_order") is not None:
        t.sort_order = int(changes["sort_order"])
    t.updated_at = _now()
    db.flush()
    return t


def delete_type(db: Session, type_id: int) -> str:
    """Delete a document nobody has uploaded; one with files is switched off
    instead (the papers stay on the people who gave them). → "deleted" | "hidden"."""
    t = db.get(JoiningDocumentType, type_id)
    if t is None:
        raise HTTPException(status_code=404, detail="Document not found")
    used = db.execute(select(func.count(EmployeeJoiningDocument.id))
                      .where(EmployeeJoiningDocument.document_type_id == t.id)).scalar() or 0
    if used:
        t.is_active = False
        t.updated_at = _now()
        db.flush()
        return "hidden"
    db.delete(t)
    db.flush()
    return "deleted"


def reorder(db: Session, ids: list[int]) -> None:
    rows = {t.id: t for t in list_types(db, include_inactive=True)}
    for i, tid in enumerate(ids):
        if tid in rows:
            rows[tid].sort_order = (i + 1) * 10
    db.flush()


# ------------------------------------------------------------------ one employee

def state_of(files: list | None, mark: str | None) -> str:
    """PURE — see the module note."""
    if mark in MARKS:
        return mark
    return "received" if files else "missing"


def summarise(items: list[dict]) -> dict:
    """Counts for the tab header. "done" = verified, not applicable, or (for an
    optional one) nothing needed. PURE."""
    required = [i for i in items if i["required"]]
    req_done = sum(1 for i in required if i["state"] in ("received", "verified", "not_applicable"))
    return {
        "total": len(items),
        "required": len(required),
        "required_done": req_done,
        "received": sum(1 for i in items if i["state"] == "received"),
        "verified": sum(1 for i in items if i["state"] == "verified"),
        "not_applicable": sum(1 for i in items if i["state"] == "not_applicable"),
        "missing_required": [i["name"] for i in required if i["state"] == "missing"],
        "percent": round(100 * req_done / len(required)) if required else 100,
    }


def file_url(employee_id: int, name: str) -> str:
    return f"/api/joining-document-files/{employee_id}/{name}"


def _row_map(db: Session, employee_id: int) -> dict[int, EmployeeJoiningDocument]:
    return {r.document_type_id: r for r in db.execute(
        select(EmployeeJoiningDocument).where(EmployeeJoiningDocument.employee_id == employee_id)).scalars().all()}


def checklist(db: Session, employee: Employee) -> dict:
    types = list_types(db, include_inactive=True)
    rows = _row_map(db, employee.id)
    items, groups = [], {}
    for t in types:
        r = rows.get(t.id)
        files = list((r.files if r else None) or [])
        if not t.is_active and not files and not (r and r.status):
            continue                      # a hidden document nobody gave
        item = {
            "type_id": t.id, "group": t.group_name, "name": t.name, "description": t.description,
            "required": bool(t.required), "hidden_from_list": not t.is_active,
            "state": state_of(files, r.status if r else None),
            "files": [{**f, "url": file_url(employee.id, f["name"])} for f in files],
            "note": r.note if r else None,
            "checked_by_name": r.checked_by_name if r else None,
            "checked_at": _iso(r.checked_at) if r else None,
            "updated_at": _iso(r.updated_at) if r else None,
        }
        items.append(item)
        groups.setdefault(t.group_name, []).append(item)
    return {"employee_id": employee.id,
            "groups": [{"name": g, "items": its} for g, its in groups.items()],
            "summary": summarise(items), "can_manage": False,
            "max_files": MAX_FILES_PER_DOCUMENT}


def _type_or_404(db: Session, type_id: int) -> JoiningDocumentType:
    t = db.get(JoiningDocumentType, type_id)
    if t is None:
        raise HTTPException(status_code=404, detail="Document not found")
    return t


def _row(db: Session, employee_id: int, type_id: int) -> EmployeeJoiningDocument:
    r = db.execute(select(EmployeeJoiningDocument).where(
        EmployeeJoiningDocument.employee_id == employee_id,
        EmployeeJoiningDocument.document_type_id == type_id)).scalar_one_or_none()
    if r is None:
        r = EmployeeJoiningDocument(employee_id=employee_id, document_type_id=type_id, files=[],
                                    updated_at=_now())
        db.add(r)
        db.flush()
    return r


def _folder(employee_id: int) -> Path:
    return CRM_UPLOAD_DIR / FOLDER / str(int(employee_id))


def add_files(db: Session, employee: Employee, type_id: int, uploads: list[UploadFile], user) -> EmployeeJoiningDocument:
    t = _type_or_404(db, type_id)
    if not t.is_active:
        raise HTTPException(status_code=400, detail="This document is no longer on the list")
    uploads = [u for u in uploads if u is not None and getattr(u, "filename", None)]
    if not uploads:
        raise HTTPException(status_code=400, detail="Choose a file to upload")
    r = _row(db, employee.id, t.id)
    files = list(r.files or [])
    if len(files) + len(uploads) > MAX_FILES_PER_DOCUMENT:
        raise HTTPException(status_code=400,
                            detail=f"At most {MAX_FILES_PER_DOCUMENT} files per document — remove one first")
    folder = _folder(employee.id)
    folder.mkdir(parents=True, exist_ok=True)
    now = _now()
    for up in uploads:
        ext = safe_upload_extension(up.filename)
        data = read_upload_capped(up)
        name = f"{uuid.uuid4().hex}{ext}"
        (folder / name).write_bytes(data)
        files.append({"name": name, "original": Path(up.filename or name).name[:200], "size": len(data),
                      "uploaded_by_name": _by(user), "uploaded_at": now.isoformat()})
    r.files = files            # reassign — JSON is not tracked in place
    if r.status == "not_applicable":
        r.status = None        # papers arrived after all
    r.updated_at = now
    db.flush()
    return r


def remove_file(db: Session, employee: Employee, type_id: int, name: str) -> EmployeeJoiningDocument:
    if not FILE_NAME_RE.match(name or ""):
        raise HTTPException(status_code=404, detail="File not found")
    r = db.execute(select(EmployeeJoiningDocument).where(
        EmployeeJoiningDocument.employee_id == employee.id,
        EmployeeJoiningDocument.document_type_id == type_id)).scalar_one_or_none()
    files = list((r.files if r else None) or [])
    keep = [f for f in files if f.get("name") != name]
    if r is None or len(keep) == len(files):
        raise HTTPException(status_code=404, detail="File not found")
    r.files = keep
    if not keep and r.status == "verified":
        r.status = None        # nothing left to have verified
    r.updated_at = _now()
    db.flush()
    try:
        (_folder(employee.id) / name).unlink(missing_ok=True)
    except OSError:
        log.warning("could not delete joining document file %s", name, exc_info=True)
    return r


def set_mark(db: Session, employee: Employee, type_id: int, mark: str | None, note: str | None, user) -> EmployeeJoiningDocument:
    """mark = "verified" | "not_applicable" | None (back to what the files say)."""
    _type_or_404(db, type_id)
    if mark not in (None, *MARKS):
        raise HTTPException(status_code=400, detail="mark must be verified, not_applicable or empty")
    r = _row(db, employee.id, type_id)
    if mark == "verified" and not r.files:
        raise HTTPException(status_code=400, detail="Upload the document before marking it verified")
    r.status = mark
    if note is not None:
        r.note = _clean_text(note, "note", MAX_NOTE)
    r.checked_by_name = _by(user) if mark else None
    r.checked_at = _now() if mark else None
    r.updated_at = _now()
    db.flush()
    return r


def file_path(db: Session, employee_id: int, name: str) -> tuple[Path, str]:
    """The stored file + its original name, only when it is on this employee's list."""
    if not FILE_NAME_RE.match(name or ""):
        raise HTTPException(status_code=404, detail="File not found")
    for r in _row_map(db, employee_id).values():
        for f in (r.files or []):
            if f.get("name") == name:
                path = _folder(employee_id) / name
                if path.is_file():
                    return path, f.get("original") or name
    raise HTTPException(status_code=404, detail="File not found")


def counts_for(db: Session, employee_ids: list[int]) -> dict[int, dict]:
    """employee id → {required, required_done} — for a list badge. Two queries."""
    if not employee_ids:
        return {}
    types = [t for t in list_types(db) if t.required]
    out = {i: {"required": len(types), "required_done": 0} for i in employee_ids}
    req_ids = {t.id for t in types}
    for r in db.execute(select(EmployeeJoiningDocument).where(
            EmployeeJoiningDocument.employee_id.in_(employee_ids),
            EmployeeJoiningDocument.document_type_id.in_(req_ids or {-1}))).scalars().all():
        if state_of(r.files, r.status) != "missing":
            out[r.employee_id]["required_done"] += 1
    return out
