"""Refer-a-friend policy document (9 Dec 2026) — HR adds, employees read.

`GET /api/referral-policy` (any CRM login: the facts + `can_manage`) ·
`GET /api/referral-policy/view` (the bytes, inline, no-store — drawn in the app,
never offered as a download) · `POST /api/referral-policy` (multipart `file`,
HR / Admin / CEO) · `DELETE /api/referral-policy` (HR / Admin / CEO).
"""
from __future__ import annotations

import mimetypes

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from crm_deps import CurrentUser, any_crm_role, get_crm_db, role_required
from schemas.common import envelope
from services import referral_policy as svc

router = APIRouter(prefix="/api/referral-policy", tags=["CRM: Referral policy"])
MANAGE = role_required("HR")


@router.get("")
def get_policy(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(any_crm_role)):
    return envelope(data=svc.public(svc.current(db)), meta={"can_manage": svc.may_manage(user),
                                                           "accepted": sorted(svc.ALLOWED),
                                                           "max_mb": svc.MAX_BYTES // (1024 * 1024)})


@router.get("/view")
def view_policy(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(any_crm_role)):
    data = svc.current(db)
    path = svc.file_path(data) if data else None
    if not path:
        raise HTTPException(status_code=404, detail="HR has not added the referral policy yet.")
    media = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return FileResponse(path, media_type=media, headers={
        "Content-Disposition": "inline",
        "Cache-Control": "no-store, private",
        "X-Content-Type-Options": "nosniff",
    })


@router.post("")
def upload_policy(file: UploadFile = File(...), db: Session = Depends(get_crm_db),
                  user: CurrentUser = Depends(MANAGE)):
    rec = svc.save(db, file, user)
    db.commit()
    verb = "updated" if rec.get("v", 1) > 1 else "added"
    return envelope(data=svc.public(rec), message=f"Referral policy {verb} — employees can read it on Refer a friend")


@router.delete("")
def delete_policy(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(MANAGE)):
    if not svc.remove(db):
        raise HTTPException(status_code=404, detail="There is no referral policy to remove.")
    db.commit()
    return envelope(data=None, message="Referral policy removed")
