"""A bench person's resume, shared by RMG with Sales (25 Nov 2026).

`GET /api/public/resume/{token}.docx|.pdf` — no login: the token is signed with
AUTH_SECRET and expires (`services/bench_insights.share_token`, 14 days), so the
link in the Sales email opens straight away and can be forwarded to the customer.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from crm_deps import get_crm_db
from models import Employee
from routers.crm.bench import DOCX, file_response
from services import bench_insights
from services import employee_resume as resume

router = APIRouter(prefix="/api/public/resume", tags=["Public: shared resume"])


def _data(db: Session, token: str) -> dict:
    eid = bench_insights.verify_token(token)
    emp = db.get(Employee, eid) if eid else None
    if emp is None:
        raise HTTPException(status_code=404, detail="This resume link has expired — ask RMG to share it again")
    return resume.load(db, emp)["data"]


@router.get("/{token}.docx")
def shared_resume_docx(token: str, db: Session = Depends(get_crm_db)):
    data = _data(db, token)
    return file_response(resume.render_docx(data), data.get("name"), "docx", DOCX)


@router.get("/{token}.pdf")
def shared_resume_pdf(token: str, db: Session = Depends(get_crm_db)):
    data = _data(db, token)
    return file_response(resume.render_pdf(data), data.get("name"), "pdf", "application/pdf")
