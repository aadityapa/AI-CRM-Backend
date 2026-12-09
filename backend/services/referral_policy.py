"""The Referral Policy document (9 Dec 2026).

User ask: HR adds the Refer-a-friend policy; employees can READ it — no edit,
no download. One current document, kept on disk under
`crm_uploads/referral_policy/` (never served by `/api/crm-files`) with its
facts in `app_settings["referral.policy"]` (JSON, short). Only HR (by role) and
Admin / CEO may add, replace or remove it.

"No download" is what the screen offers: the file is served inline with
`no-store`, drawn page by page in the app (no browser PDF toolbar, no Save, no
right-click). Anyone can still photograph a screen — that cannot be prevented.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException, UploadFile
from sqlalchemy.orm import Session

from models.masters import AppSetting
from services.crm_common import CRM_UPLOAD_DIR, read_upload_capped

KEY = "referral.policy"
FOLDER = "referral_policy"
ALLOWED = {".pdf", ".docx", ".png", ".jpg", ".jpeg"}
MAX_BYTES = 15 * 1024 * 1024
MANAGE_ROLES = ("HR", "Admin", "CEO")


def may_manage(user) -> bool:
    roles = set(getattr(user, "roles", None) or [])
    return bool(roles & set(MANAGE_ROLES))


def folder() -> Path:
    return CRM_UPLOAD_DIR / FOLDER


def current(db: Session) -> dict | None:
    row = db.get(AppSetting, KEY)
    if not row or not row.value:
        return None
    try:
        data = json.loads(row.value)
    except ValueError:
        return None
    if not isinstance(data, dict) or not data.get("f"):
        return None
    return data


def public(data: dict | None) -> dict | None:
    if not data:
        return None
    return {"name": data.get("n"), "ext": data.get("e"), "size": data.get("s"),
            "uploaded_by": data.get("b"), "uploaded_at": data.get("t"), "version": data.get("v", 1)}


def file_path(data: dict) -> Path | None:
    name = str(data.get("f") or "")
    if not name or "/" in name or "\\" in name or ".." in name:
        return None
    p = folder() / name
    return p if p.is_file() else None


def save(db: Session, upload: UploadFile, user) -> dict:
    ext = Path(upload.filename or "").suffix.lower()
    if ext not in ALLOWED:
        raise HTTPException(status_code=400, detail="Add the policy as a PDF (best), Word (.docx) or an image.")
    data = read_upload_capped(upload, MAX_BYTES)
    folder().mkdir(parents=True, exist_ok=True)
    stored = f"{uuid.uuid4().hex}{ext}"
    (folder() / stored).write_bytes(data)
    old = current(db)
    name = Path(upload.filename or f"Referral policy{ext}").name
    stem = Path(name).stem[: 60] or "Referral policy"
    rec = {"f": stored, "n": f"{stem}{ext}", "e": ext.lstrip("."), "s": len(data),
           "b": (getattr(user, "full_name", None) or getattr(user, "username", None) or "HR")[:40],
           "t": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
           "v": int((old or {}).get("v", 0)) + 1}
    _write(db, json.dumps(rec, separators=(",", ":")))
    if old:
        _remove_file(old)
    return rec


def remove(db: Session) -> bool:
    old = current(db)
    if not old:
        return False
    _write(db, "")
    _remove_file(old)
    return True


def _write(db: Session, value: str) -> None:
    if len(value) > 255:
        raise HTTPException(status_code=400, detail="That file name is too long — rename it and try again.")
    row = db.get(AppSetting, KEY)
    if row is None:
        db.add(AppSetting(key=KEY, value=value, description="Refer-a-friend policy document (HR)"))
    else:
        row.value = value
    db.flush()


def _remove_file(data: dict) -> None:
    p = file_path(data)
    if p:
        try:
            p.unlink()
        except OSError:
            pass
