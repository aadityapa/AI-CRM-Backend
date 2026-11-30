"""Refer a friend — an employee brings a candidate in from My Workspace (27 Nov 2026).

* With a position picked: a resume row lands on it, the candidacy is created at
  Sourcing through the careers door (`careers.land_candidacy`, via "referral" —
  already interested), the position's TAs are told.
* Without one: a Candidate record with the CV (Candidates / Talent Pool); every
  TA is told.
* The employee sees their referrals with a plain-words status (the phase only —
  never the customer, a round verdict or a decision note).
* Candidates list / Applied Candidates read "Referral · <employee name>".
"""
from __future__ import annotations

import logging
import re
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from models import Candidate, CandidateProfile, Employee, Requirement, RequirementActivityLog, Resume
from models.employee_portal import EmployeeReferral

log = logging.getLogger("karnex.crm.employee_referrals")

PORTAL = "Employee referral"
CHANNEL = "Referral"
VIA = "referral"
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PHONE_RE = re.compile(r"^\+?[\d\s\-()]{7,20}$")


def clean_person(name: str, email: str, phone: str) -> tuple[str, str, str]:
    """Name ≥ 2 characters, a real email, a plausible phone (PURE; 400 otherwise)."""
    name, email, phone = (name or "").strip(), (email or "").strip().lower(), (phone or "").strip()
    if len(name) < 2:
        raise HTTPException(status_code=400, detail="Enter your friend's full name.")
    if not _EMAIL_RE.match(email):
        raise HTTPException(status_code=400, detail="Enter a valid email address for your friend.")
    if phone and not _PHONE_RE.match(phone):
        raise HTTPException(status_code=400, detail="Enter a valid mobile number (or leave it blank).")
    return name, email, phone


def employee_label(emp: Employee) -> str:
    name = " ".join(x for x in (emp.first_name, emp.last_name) if x) or f"Employee #{emp.id}"
    return f"Referral · {name}" + (f" ({emp.employee_code})" if emp.employee_code else "")


def refer(db: Session, emp: Employee, user, *, name: str, email: str, phone: str, note: str,
          requirement_id: int | None, file_url: str | None, file_sha256: str | None,
          file_size: int | None, experience: str = "", current_location: str = "") -> dict:
    """Record one referral. Commits. Returns the serialized referral."""
    from services import careers
    from services.slot_booking import find_or_create_candidate_from_resume

    name, email, phone = clean_person(name, email, phone)
    if email == (emp.email or "").strip().lower() or (emp.personal_email and email == emp.personal_email.strip().lower()):
        raise HTTPException(status_code=400, detail="That is your own email — apply from Open positions instead.")
    clean_note = " ".join(str(note or "").split())[:1000]
    req = None
    if requirement_id:
        req = db.get(Requirement, requirement_id)
        live = {r.id for r, _ in careers._live_rows(db, include_hidden=True)}
        if req is None or req.id not in live:
            raise HTTPException(status_code=409, detail="That position is no longer open — pick another or none.")

    details = {"source_channel": CHANNEL, "referred_by_employee_id": emp.id,
               "referred_by": employee_label(emp), "note": clean_note or None,
               "current_location": (current_location or "").strip() or None}
    details = {k: v for k, v in details.items() if v not in (None, "")}

    profile = None
    resume = None
    if req is not None:
        if not file_url:
            raise HTTPException(status_code=400, detail="Attach your friend's resume (PDF or Word) to refer them to a position.")
        resume = Resume(requirement_id=req.id, candidate_name=name, email=email, phone=phone or None,
                        source_portal=PORTAL, applicant_experience=(experience or "").strip() or None,
                        application_details=details, resume_file_url=file_url,
                        file_sha256=file_sha256, file_size=file_size)
        db.add(resume)
        db.flush()
        profile, _how = careers.land_candidacy(db, resume, req, details, VIA, CHANNEL)
        cand = db.get(Candidate, resume.candidate_id) if resume.candidate_id else None
        if cand is None:
            db.rollback()
            raise HTTPException(status_code=500, detail="We could not save the referral — please try again.")
    else:
        shim = SimpleNamespace(id=None, email=email, candidate_name=name, phone=phone or None,
                               resume_file_url=file_url, application_details=details,
                               applicant_experience=(experience or "").strip() or None)
        try:
            with db.begin_nested():
                cand = find_or_create_candidate_from_resume(db, shim)
        except Exception:  # noqa: BLE001
            log.exception("referral: candidate record failed")
            db.rollback()
            raise HTTPException(status_code=500, detail="We could not save the referral — please try again.")

    if not cand.created_by_id and not (cand.created_by_name or "").strip():
        cand.created_by_name = employee_label(emp)[:255]

    dup = db.execute(select(EmployeeReferral).where(
        EmployeeReferral.employee_id == emp.id, EmployeeReferral.candidate_id == cand.id,
        EmployeeReferral.requirement_id == (req.id if req else None))).scalars().first()
    if dup is not None:
        db.rollback()
        raise HTTPException(status_code=409, detail="You already referred this person"
                            + (" to this position." if req else "."))
    ref = EmployeeReferral(employee_id=emp.id, candidate_id=cand.id, requirement_id=req.id if req else None,
                           profile_id=getattr(profile, "id", None), resume_id=getattr(resume, "id", None),
                           friend_name=name, friend_email=email, friend_phone=phone or None,
                           note=clean_note or None)
    db.add(ref)
    if req is not None:
        try:
            from services.crm_common import log_activity
            with db.begin_nested():
                log_activity(db, RequirementActivityLog, "requirement_id", req.id, getattr(user, "id", None),
                             "RESUME_UPLOADED", f"{name} referred by {employee_label(emp)} from My Workspace"
                             + (f" — {clean_note}" if clean_note else ""))
        except Exception:  # noqa: BLE001
            log.warning("referral: requirement log failed", exc_info=True)
    db.commit()
    _notify(db, emp, cand, req, resume, name, clean_note)
    return serialize(db, ref)


def _notify(db: Session, emp: Employee, cand: Candidate, req, resume, name: str, note: str) -> None:
    try:
        from urllib.parse import quote

        from services.notify import notify_role, notify_user
        who = employee_label(emp).replace("Referral · ", "")
        if req is not None:
            from models import Opportunity, RequirementTaAssignment
            opp = db.get(Opportunity, req.opportunity_id)
            label = f"{getattr(opp, 'opp_id', '') or req.req_number} — {req.title}".strip(" —")
            title = f"Employee referral: {name} for {label}"
            msg = (f"{who} referred {name} to {label} from My Workspace. They are already interested and "
                   "wait in Applied Candidates at Sourcing — check the details and send them for Technical "
                   "Screening." + (f" Note from {who}: {note}" if note else ""))
            q = quote((getattr(resume, "email", None) or name).strip())
            link = f"/admin/?view=crm&p=requirements/{req.id}&tab=resumes&q={q}"
            ta_ids = db.execute(select(RequirementTaAssignment.user_id)
                                .where(RequirementTaAssignment.requirement_id == req.id)).scalars().all()
            if ta_ids:
                for uid in dict.fromkeys(ta_ids):
                    notify_user(db, uid, title, msg, link, event="employee.referral",
                                dedupe_key=f"referral:{cand.id}:{req.id}:{uid}",
                                related_type="requirement", related_id=req.id)
            else:
                notify_role(db, "TA", title, msg, link, event="employee.referral",
                            dedupe_prefix=f"referral:{cand.id}:{req.id}",
                            related_type="requirement", related_id=req.id)
        else:
            notify_role(db, "TA", f"Employee referral: {name}",
                        f"{who} referred {name} from My Workspace without picking a position. Open Candidates "
                        "(or Talent Pool search) to see the resume and apply them to a position."
                        + (f" Note from {who}: {note}" if note else ""),
                        f"/admin/?view=crm&p=candidates/{cand.id}", event="employee.referral",
                        dedupe_prefix=f"referral:{cand.id}:0", related_type="candidate", related_id=cand.id)
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        log.warning("referral: notice failed", exc_info=True)


def _status_words(db: Session, ref: EmployeeReferral) -> dict:
    """The employee's view: phase only (PURE over the derived status)."""
    if not ref.profile_id:
        return {"state": "pool", "label": "In the Talent Pool", "stage": "Candidates"}
    profile = db.get(CandidateProfile, ref.profile_id)
    if profile is None:
        return {"state": "pool", "label": "In the Talent Pool", "stage": "Candidates"}
    from services.employee_portal import _status_words as words
    try:
        from services.candidate_status import statuses_for
        st = statuses_for(db, [profile]).get(profile.id)
    except Exception:  # noqa: BLE001
        st = None
    pipe = getattr(profile.pipeline_status, "value", profile.pipeline_status) or ""
    return words(st, pipe)


def serialize(db: Session, ref: EmployeeReferral) -> dict:
    title = None
    if ref.requirement_id:
        title = db.execute(select(Requirement.title).where(Requirement.id == ref.requirement_id)).scalar()
    return {
        "id": ref.id, "friend_name": ref.friend_name, "friend_email": ref.friend_email,
        "friend_phone": ref.friend_phone, "note": ref.note,
        "requirement_id": ref.requirement_id, "title": (title or "").strip() or None,
        "referred_on": ref.created_at.isoformat() if ref.created_at else None,
        **_status_words(db, ref),
    }


def list_referrals(db: Session, emp: Employee) -> list[dict]:
    rows = db.execute(select(EmployeeReferral).where(EmployeeReferral.employee_id == emp.id)
                      .order_by(EmployeeReferral.id.desc())).scalars().all()
    return [serialize(db, r) for r in rows]


def referral_counts(db: Session, emp: Employee) -> dict:
    rows = list_referrals(db, emp)
    return {"total": len(rows),
            "live": sum(1 for r in rows if r["state"] in ("in_progress", "on_hold")),
            "joined": sum(1 for r in rows if r["state"] == "joined")}


def referred_by(db: Session, candidate_ids) -> dict[int, str]:
    """candidate id → "Referral · <employee>" (one query) for the TA screens."""
    ids = sorted({i for i in candidate_ids if i})
    if not ids:
        return {}
    rows = db.execute(
        select(EmployeeReferral.candidate_id, Employee.first_name, Employee.last_name, Employee.employee_code)
        .join(Employee, Employee.id == EmployeeReferral.employee_id)
        .where(EmployeeReferral.candidate_id.in_(ids))).all()
    out: dict[int, str] = {}
    for cid, first, last, code in rows:
        name = " ".join(x for x in (first, last) if x)
        out.setdefault(cid, f"Referral · {name}" + (f" ({code})" if code else ""))
    return out
