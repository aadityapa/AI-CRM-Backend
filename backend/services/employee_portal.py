"""The employee's own portal — My Workspace (25 Nov 2026).

User ask: "design a Dashboard for Employee — nothing about billing, just about
him; if he completed any AI interview all reports in his login; show all
opportunities, just name & JD, rest hidden, with an Apply option; the resume he
creates himself; whatever else is useful for an employee login".

What this module adds to `routers/crm/my_workspace.py` (tasks, daily log and
the resume live in `services/bench_desk` / `services/employee_resume`):

* ``open_roles``   — every live, approved position TA sources today: the TITLE,
                     the JD (customer name replaced by "our client") and its
                     skills — nothing else (no customer, location, budget, rate,
                     headcount). Each carries how well the person's skills cover
                     it and whether they already applied.
* ``apply``        — the employee applies with their Karnex resume: a PDF of it is
                     stored, a resume row lands on the position, the candidacy is
                     created at Sourcing through the careers door
                     (`careers.land_candidacy`, via "employee" — already
                     interested, marked Internal) and the position's TAs are told.
* ``applications`` — where each of their applications stands, in plain words
                     (the phase only — never the customer or a decision note).
* ``interviews`` / ``interview_report`` — every AI interview they took: AI L1s
                     on their candidacies and training practice / re-interviews.
                     The report is for learning: scores, strengths, what to
                     improve, each question with their answer and what was
                     missed. The hiring recommendation is NOT shown.
* ``training``     — their training plans (skills, target date, progress).

Every reader takes the Employees row the login IS (`my_workspace._me`) — a
person never reads anyone else's data. Billing never appears here.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from models import (AiInterviewLink, Candidate, CandidateProfile, Employee, Requirement,
                    RequirementActivityLog, Resume)

log = logging.getLogger("karnex.crm.employee_portal")

#: Where the employee's applications came from (Applied Candidates' Source).
PORTAL = "Internal — Employee"
CHANNEL = "My Workspace"
#: A resume this complete is "ready to apply" (same bar as the Bench desk).
RESUME_READY_PCT = 70
#: Fit bands the cards print.
GOOD_FIT = 60
SOME_FIT = 35

SKILL_WORDS = {
    "not_tested": "Not asked",
    "weak": "Needs work",
    "thin": "Only one question",
    "mixed": "Mixed answers",
    "shown": "Strong",
}


def _iso(v) -> str | None:
    if v is None:
        return None
    try:
        return v.isoformat()
    except Exception:  # noqa: BLE001
        return str(v)


def _num(v):
    try:
        return round(float(v), 1) if v is not None else None
    except (TypeError, ValueError):
        return None


def employee_name(emp: Employee) -> str:
    return " ".join(x for x in (emp.first_name, emp.last_name) if x) or f"Employee #{emp.id}"


def candidate_id_for(db: Session, emp: Employee) -> int | None:
    """The candidate record behind the employee (the profile they joined from,
    else a candidate with their official / personal email)."""
    from services.training_plans import _candidate_for_employee
    return _candidate_for_employee(db, emp)


# ---------------------------------------------------------------- skills

def person_skills(emp: Employee, resume_data: dict | None) -> list[str]:
    """Their skills: the Employees record + every item on their Karnex resume
    (comma-separated per group), each once. PURE."""
    out: list[str] = []
    seen: set[str] = set()

    def add(name: str) -> None:
        n = " ".join(str(name or "").split()).strip(" .;")
        if n and n.lower() not in seen and len(n) <= 80:
            seen.add(n.lower())
            out.append(n)

    for s in (emp.skills or []):
        if isinstance(s, str):
            add(s)
    for group in ((resume_data or {}).get("skills") or []):
        if isinstance(group, dict):
            for bit in str(group.get("items") or "").replace(";", ",").split(","):
                add(bit)
    return out


def fit_band(score) -> str:
    """good · some · low · unknown (no skills on the position). PURE."""
    if score is None:
        return "unknown"
    if score >= GOOD_FIT:
        return "good"
    if score >= SOME_FIT:
        return "some"
    return "low"


# ---------------------------------------------------------------- applications

def _status_words(status: dict | None, pipeline: str) -> dict:
    """The employee's view of a candidacy: phase only, in plain words. PURE."""
    st = status or {}
    group = st.get("group") or ""
    key = st.get("key") or ""
    stage = ((st.get("stage") or {}).get("label")) or pipeline.replace("_", " ")
    if pipeline == "Joined" or key == "joined":
        return {"state": "joined", "label": "Joined", "stage": stage}
    if pipeline == "Self_Withdrawn" or key == "self_withdrawn":
        return {"state": "withdrawn", "label": "Withdrawn", "stage": stage}
    if group == "closed" or pipeline.endswith("Rejected") or pipeline == "Rejected":
        return {"state": "closed", "label": "Not taken forward", "stage": stage}
    if group == "parked":
        return {"state": "on_hold", "label": "On hold", "stage": stage}
    return {"state": "in_progress", "label": f"In progress · {stage}", "stage": stage}


def applications(db: Session, emp: Employee) -> list[dict]:
    """Every candidacy of the person's candidate record, newest first."""
    cid = candidate_id_for(db, emp)
    if not cid:
        return []
    rows = db.execute(
        select(CandidateProfile).where(CandidateProfile.candidate_id == cid)
        .order_by(CandidateProfile.id.desc())).scalars().all()
    if not rows:
        return []
    try:
        from services.candidate_status import statuses_for
        statuses = statuses_for(db, rows)
    except Exception:  # noqa: BLE001 — a label must never blank the list
        statuses = {}
    titles = _titles_by_opportunity(db, [p.opportunity_id for p in rows])
    out = []
    for p in rows:
        pipe = getattr(p.pipeline_status, "value", p.pipeline_status) or ""
        out.append({
            "profile_id": p.id, "opportunity_id": p.opportunity_id,
            "title": titles.get(p.opportunity_id) or "Position",
            "applied_on": _iso(p.applied_on or (p.created_at.date() if p.created_at else None)),
            **_status_words(statuses.get(p.id), pipe),
        })
    return out


def _titles_by_opportunity(db: Session, opp_ids) -> dict[int, str]:
    ids = sorted({i for i in opp_ids if i})
    if not ids:
        return {}
    out: dict[int, str] = {}
    for oid, title in db.execute(
            select(Requirement.opportunity_id, Requirement.title)
            .where(Requirement.opportunity_id.in_(ids)).order_by(Requirement.id)).all():
        if title:
            out[oid] = title.strip()        # the latest requirement wins (ordered by id)
    return out


# ---------------------------------------------------------------- open roles

def jd_files_for(db: Session, req_ids: list[int], opp_ids: list[int]) -> dict[tuple[str, int], list[dict]]:
    """The JD files an employee may read on each position (27 Nov 2026, user ask:
    "when they click Read the job description show the JD file added by RMG or
    the customer"): RMG's `rmg_jd` attachments keyed by requirement id, the
    customer's `customer_jd` attachments keyed by opportunity id — the same
    files the ATS and the panel read. Two queries for the whole page. The file
    name and url only (served by /api/crm-files, open to every CRM role)."""
    from models import OpportunityAttachment, RequirementAttachment

    out: dict[tuple[str, int], list[dict]] = {}
    rids = sorted({i for i in req_ids if i})
    oids = sorted({i for i in opp_ids if i})
    if rids:
        for a in db.execute(
                select(RequirementAttachment)
                .where(RequirementAttachment.requirement_id.in_(rids), RequirementAttachment.kind == "rmg_jd")
                .order_by(RequirementAttachment.id.desc())).scalars().all():
            if a.file_url:
                out.setdefault(("req", a.requirement_id), []).append(
                    {"name": a.file_name or "JD", "url": a.file_url, "by": "RMG"})
    if oids:
        for a in db.execute(
                select(OpportunityAttachment)
                .where(OpportunityAttachment.opportunity_id.in_(oids), OpportunityAttachment.kind == "customer_jd")
                .order_by(OpportunityAttachment.id.desc())).scalars().all():
            if a.file_url:
                out.setdefault(("opp", a.opportunity_id), []).append(
                    {"name": a.file_name or "JD", "url": a.file_url, "by": "Customer"})
    return out


def open_roles(db: Session, emp: Employee, resume_data: dict | None = None) -> dict:
    """Every live position — title + JD + skills only — with the person's fit and
    whether they applied. Best fit first, then newest."""
    from services import careers
    from services.position_match import match

    rows = careers._live_rows(db, include_hidden=True)
    items = careers._positions(db, rows, full=True)
    mine = {a["opportunity_id"]: a for a in applications(db, emp)}
    by_req = {r.id: r for r, _ in rows}
    try:
        files = jd_files_for(db, [r.id for r, _ in rows], [r.opportunity_id for r, _ in rows])
    except Exception:  # noqa: BLE001 — a file list must never blank the page
        log.warning("employee portal: JD files read failed", exc_info=True)
        files = {}
    skills = person_skills(emp, resume_data)
    exp = float(emp.experience_years) if emp.experience_years is not None else None
    out = []
    for it in items:
        req = by_req.get(it["id"])
        opp_id = req.opportunity_id if req else None
        m = match(skills, {"skills": it.get("skills") or []}, exp)
        applied = mine.get(opp_id)
        out.append({
            "id": it["id"],
            # The deal id lets an old opportunity link open the right card on the
            # employee's Opportunities page (26 Nov 2026). Nothing else of the deal.
            "opportunity_id": opp_id,
            "title": it["title"] or "Open position",
            "code": it.get("code"),
            "jd": it.get("jd") or "",
            "skills": it.get("skills") or [],
            "posted": it.get("posted"),
            # 27 Nov 2026 (user ask): where the role is, how it works and the band —
            # the careers page's own facts; still no customer, budget or rate.
            "location": it.get("location") or "",
            "cities": [c for c in (it.get("cities") or []) if c and c != "Other"],
            "work_mode": it.get("work_mode") or "",
            "experience": it.get("experience") or "",
            "experience_min": it.get("experience_min"),
            "experience_max": it.get("experience_max"),
            "openings": it.get("openings"),
            "jd_files": (files.get(("req", it["id"])) or []) + (files.get(("opp", opp_id)) or []),
            "fit": {"score": m.get("score"), "band": fit_band(m.get("score")),
                    "matched": m.get("matched") or [], "missing": m.get("missing") or []},
            "applied": ({"label": applied["label"], "state": applied["state"],
                         "applied_on": applied["applied_on"]} if applied else None),
        })
    out.sort(key=lambda r: r["posted"] or "", reverse=True)          # newest first …
    out.sort(key=lambda r: (r["applied"] is not None,                 # … within: not applied, best fit
                            -(r["fit"]["score"] if r["fit"]["score"] is not None else -1)))
    return {"roles": out, "your_skills": skills,
            "counts": {"open": len(out), "good_fit": sum(1 for r in out if r["fit"]["band"] == "good"),
                       "applied": sum(1 for r in out if r["applied"])}}


def _save_pdf(data: bytes) -> tuple[str, str, int]:
    import hashlib

    from services.crm_common import CRM_UPLOAD_DIR
    target = CRM_UPLOAD_DIR / "employee_applications"
    target.mkdir(parents=True, exist_ok=True)
    name = f"{uuid.uuid4().hex}.pdf"
    (target / name).write_bytes(data)
    return f"/api/crm-files/employee_applications/{name}", hashlib.sha256(data).hexdigest(), len(data)


def apply(db: Session, emp: Employee, user, requirement_id: int, note: str | None = None) -> dict:
    """The employee applies to one open position with their Karnex resume.

    409 when the position is no longer open or they already applied to it. The
    candidacy lands at Sourcing, already interested, marked Internal; the
    position's TAs (else every TA) are told. Commits."""
    from services import careers
    from services import employee_resume as resume

    req = db.get(Requirement, requirement_id)
    live = {r.id for r, _ in careers._live_rows(db, include_hidden=True)}
    if req is None or req.id not in live:
        raise HTTPException(status_code=409, detail="This position is no longer open.")
    cid = candidate_id_for(db, emp)
    if cid and db.execute(select(CandidateProfile.id).where(
            CandidateProfile.candidate_id == cid,
            CandidateProfile.opportunity_id == req.opportunity_id)).scalar():
        raise HTTPException(status_code=409, detail="You have already applied to this position.")

    loaded = resume.load(db, emp)
    data = loaded["data"]
    name = (data.get("name") or employee_name(emp)).strip()
    email = (emp.email or emp.personal_email or data.get("email") or "").strip()
    phone = (emp.phone or data.get("phone") or "").strip()
    try:
        pdf = resume.render_pdf(data)
    except Exception:  # noqa: BLE001
        log.exception("employee portal: resume PDF failed for employee %s", emp.id)
        raise HTTPException(status_code=500, detail="Could not prepare your resume — open My resume and save it, then try again.")
    url, sha, size = _save_pdf(pdf)
    clean_note = " ".join(str(note or "").split())[:1000]
    details = {"source_channel": CHANNEL, "employee_id": emp.id, "employee_code": emp.employee_code,
               "current_location": emp.work_location or None, "note": clean_note or None,
               "resume_version": "Karnex resume"}
    exp = _num(emp.experience_years)
    row = Resume(
        requirement_id=req.id, candidate_name=name, email=email or None, phone=phone or None,
        source_portal=PORTAL, applicant_experience=(f"{exp:g}" if exp is not None else None),
        application_details={k: v for k, v in details.items() if v not in (None, "")},
        resume_file_url=url, file_sha256=sha, file_size=size,
    )
    if cid:
        row.candidate_id = cid
    db.add(row)
    db.flush()
    profile, how = careers.land_candidacy(db, row, req, row.application_details or {}, "employee", CHANNEL)
    if profile is not None:
        try:
            with db.begin_nested():
                profile.candidate_type = "Internal"
        except Exception:  # noqa: BLE001
            log.warning("employee portal: could not mark profile %s internal", profile.id, exc_info=True)
    try:
        from services.crm_common import log_activity
        with db.begin_nested():
            log_activity(db, RequirementActivityLog, "requirement_id", req.id, getattr(user, "id", None),
                         "RESUME_UPLOADED", f"Internal employee {name} ({emp.employee_code or 'no Emp ID'}) "
                         "applied from My Workspace" + (f" — {clean_note}" if clean_note else ""))
    except Exception:  # noqa: BLE001
        log.warning("employee portal: requirement log failed", exc_info=True)
    db.commit()
    careers.notify_tas(db, req, row, name, via="employee", channel=CHANNEL)
    return {"applied": profile is not None, "how": how, "profile_id": getattr(profile, "id", None),
            "title": (req.title or "").strip(),
            "resume_ready": loaded["completeness"]["percent"] >= RESUME_READY_PCT}


# ---------------------------------------------------------------- AI interviews
# 11 Dec 2026: an employee's AI interviews may sit under ANY of their mailboxes
# (official · personal · login) and on more than one candidate record, and an
# interview run from the Interview Platform (HR Setup) has no Orbit AI L1 link
# at all — Bini Viswanath had 11 such interviews and saw none. Every reader
# below works from all of them.

def _real_email(v) -> str | None:
    e = str(v or "").strip().lower()
    if not e or "@" not in e:
        return None
    if e.endswith("@import.karnex.in") or "noemail.karnex.local" in e:
        return None
    return e


def person_emails(emp: Employee, login_email: str | None = None) -> list[str]:
    """Every mailbox the person is known by (official · personal · login). PURE."""
    out: list[str] = []
    for v in (emp.email, emp.personal_email, login_email):
        e = _real_email(v)
        if e and e not in out:
            out.append(e)
    return out


def candidate_ids_for(db: Session, emp: Employee, emails: list[str]) -> list[int]:
    """Every candidate record behind the person: the one they joined from plus
    every candidate whose email is one of theirs."""
    ids: list[int] = []
    first = candidate_id_for(db, emp)
    if first:
        ids.append(int(first))
    if emails:
        try:
            from sqlalchemy import func
            for (cid,) in db.execute(select(Candidate.id).where(func.lower(func.trim(Candidate.email)).in_(emails))):
                if cid and int(cid) not in ids:
                    ids.append(int(cid))
        except Exception:  # noqa: BLE001
            log.warning("employee portal: candidate lookup by email failed", exc_info=True)
    return ids


def _ai_links(db: Session, cids: list[int]) -> list[AiInterviewLink]:
    if not cids:
        return []
    return db.execute(select(AiInterviewLink).where(AiInterviewLink.candidate_id.in_(cids))
                      .order_by(AiInterviewLink.created_at.desc())).scalars().all()


def _training_interviews(db: Session, emp: Employee, cids: list[int]):
    from sqlalchemy import or_

    from models.training import TrainingInterview, TrainingPlan
    conds = [TrainingPlan.employee_id == emp.id]
    if cids:
        conds.append(TrainingPlan.candidate_id.in_(cids))
    return db.execute(
        select(TrainingInterview, TrainingPlan.title)
        .join(TrainingPlan, TrainingPlan.id == TrainingInterview.plan_id)
        .where(or_(*conds)).order_by(TrainingInterview.created_at.desc())).all()


def _platform_records(emails: list[str], covered: set[str]) -> list[dict]:
    """Interview records under the person's emails that no AI L1 link and no
    training interview already lists (run from the Interview Platform)."""
    if not emails:
        return []
    try:
        from auth_db import default_db_target, interview_records_by_emails
        rows = interview_records_by_emails(default_db_target(), emails)
    except Exception:  # noqa: BLE001
        log.warning("employee portal: interview record read failed", exc_info=True)
        return []
    return [r for r in rows if r.get("id") and r["id"] not in covered]


def _record_scores(record_ids: list[str]) -> dict[str, dict]:
    ids = [r for r in record_ids if r]
    if not ids:
        return {}
    try:
        from auth_db import default_db_target, interview_record_scores
        from services.ai_interview_summary import summarize_interview_record
        raw = interview_record_scores(default_db_target(), ids)
        return {rid: summarize_interview_record(rec) for rid, rec in raw.items()}
    except Exception:  # noqa: BLE001
        log.warning("employee portal: interview score read failed", exc_info=True)
        return {}


def interviews(db: Session, emp: Employee, login_email: str | None = None) -> list[dict]:
    """Every AI interview the person took or has been invited to, newest first."""
    emails = person_emails(emp, login_email)
    cids = candidate_ids_for(db, emp, emails)
    links = _ai_links(db, cids)
    try:
        from services.training_plans import sync_interviews
        trows = _training_interviews(db, emp, cids)
        if sync_interviews(db, [iv for iv, _ in trows]):
            db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        trows = []
    covered = {str(x) for x in ([l.interview_record_id for l in links]
                                + [iv.interview_record_id for iv, _ in trows]) if x}
    platform = _platform_records(emails, covered)
    scores = _record_scores([l.interview_record_id for l in links] + [iv.interview_record_id for iv, _ in trows]
                            + [r["id"] for r in platform])
    titles = {}
    req_ids = {l.requirement_id for l in links if l.requirement_id}
    if req_ids:
        titles = dict(db.execute(select(Requirement.id, Requirement.title)
                                 .where(Requirement.id.in_(req_ids))).all())
    opp_titles = _titles_by_opportunity(db, [l.opportunity_id for l in links])
    out: list[dict] = []
    for l in links:
        s = scores.get(l.interview_record_id or "") or {}
        done = bool(l.completed_at or l.interview_record_id)
        out.append({
            "kind": "ai_l1", "id": l.id, "kind_label": "AI L1 interview",
            "title": (titles.get(l.requirement_id) or opp_titles.get(l.opportunity_id) or "Position").strip(),
            "status": ("not_attempted" if l.not_attempted else "completed" if done else "invited"),
            "voided": l.voided_at is not None,
            "when": _iso(l.completed_at or l.created_at),
            "overall": s.get("overall_score_percent", _num(l.overall_score_percent)),
            "technical": s.get("technical_score_percent"),
            "communication": s.get("communication_score_percent"),
            "has_report": bool(l.interview_record_id),
        })
    for iv, plan_title in trows:
        s = scores.get(iv.interview_record_id or "") or {}
        state = {"Completed": "completed", "Not_attempted": "not_attempted",
                 "Cancelled": "cancelled"}.get(iv.status, "invited")
        out.append({
            "kind": "training", "id": iv.id,
            "kind_label": "Practice interview" if iv.kind == "practice" else "Training re-interview",
            "title": plan_title or iv.template_title or "Training",
            "status": state, "voided": False,
            "when": _iso(iv.completed_at) or iv.scheduled_at or _iso(iv.created_at),
            "scheduled_at": iv.scheduled_at,
            "overall": s.get("overall_score_percent", _num(iv.overall_score)),
            "technical": s.get("technical_score_percent", _num(iv.technical_score)),
            "communication": s.get("communication_score_percent", _num(iv.communication_score)),
            "skills": list(iv.skills or []),
            "has_report": bool(iv.interview_record_id),
        })
    for r in platform:
        s = scores.get(r["id"]) or {}
        out.append({
            "kind": "platform", "id": r["id"], "kind_label": "AI interview",
            "title": (r.get("job_title") or "AI interview").strip(),
            "status": ("not_attempted" if s.get("not_attempted") else
                       "completed" if (r.get("has_report") or r.get("submitted")) else "invited"),
            "voided": False,
            "when": r.get("updated_at_ist") or r.get("created_at_ist"),
            "overall": s.get("overall_score_percent"),
            "technical": s.get("technical_score_percent"),
            "communication": s.get("communication_score_percent"),
            "has_report": bool(r.get("has_report")),
        })
    out.sort(key=lambda r: r["when"] or "", reverse=True)
    return out


def learning_report(record: dict | None) -> dict:
    """The employee's own report from an interview record. PURE.

    Scores, the AI's summary, strengths, what to improve, per-skill scores and
    every question with the answer, the score and what was missed. The hiring
    recommendation / fitment and model names are left out on purpose."""
    from services.ai_interview_summary import evidence_report, summarize_interview_record
    s = summarize_interview_record(record)
    ev = evidence_report(record)
    keep = ("available", "terminated", "not_attempted", "overall_score_percent", "technical_score_percent",
            "communication_score_percent", "problem_solving_score_percent", "summary", "strengths",
            "improvements", "skills", "questions", "job_title", "completed_at_ist")
    out = {k: s.get(k) for k in keep}
    out["question_list"] = [
        {k: q.get(k) for k in ("number", "question", "answer", "answered", "score_percent", "band",
                               "skill", "got_right", "missed", "expected")}
        for q in ev.get("questions") or [] if not q.get("excluded")]
    out["skill_check"] = [
        {"skill": x["skill"], "avg_score_percent": x["avg_score_percent"], "status": x["status"],
         "label": SKILL_WORDS.get(x["status"], x["status"]), "questions": len(x["questions"])}
        for x in ev.get("skills") or []]
    return out


def interview_report(db: Session, emp: Employee, kind: str, item_id, login_email: str | None = None) -> dict:
    """One report — only for an interview that is this person's (404 otherwise)."""
    emails = person_emails(emp, login_email)
    cids = candidate_ids_for(db, emp, emails)
    rid = None
    head: dict = {}
    if kind in ("ai_l1", "training"):
        try:
            item_id = int(item_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=404, detail="Interview not found")
    if kind == "ai_l1":
        link = db.get(AiInterviewLink, item_id)
        if link is None or link.candidate_id not in cids:
            raise HTTPException(status_code=404, detail="Interview not found")
        rid = link.interview_record_id
        head = {"kind_label": "AI L1 interview", "voided": link.voided_at is not None,
                "when": _iso(link.completed_at or link.created_at)}
    elif kind == "training":
        rows = [(iv, t) for iv, t in _training_interviews(db, emp, cids) if iv.id == item_id]
        if not rows:
            raise HTTPException(status_code=404, detail="Interview not found")
        iv, title = rows[0]
        rid = iv.interview_record_id
        head = {"kind_label": "Practice interview" if iv.kind == "practice" else "Training re-interview",
                "voided": False, "when": _iso(iv.completed_at) or iv.scheduled_at, "plan": title}
    elif kind == "platform":
        rec = next((r for r in _platform_records(emails, set()) if r["id"] == str(item_id)), None)
        if rec is None:
            raise HTTPException(status_code=404, detail="Interview not found")
        rid = rec["id"]
        head = {"kind_label": "AI interview", "voided": False,
                "when": rec.get("updated_at_ist") or rec.get("created_at_ist")}
    else:
        raise HTTPException(status_code=400, detail="kind must be ai_l1, training or platform")
    if not rid:
        return {**head, "available": False, "message": "The report is not ready yet."}
    try:
        from auth_db import default_db_target, get_interview_record_payload
        record = get_interview_record_payload(default_db_target(), rid)
    except Exception:  # noqa: BLE001
        log.warning("employee portal: report read failed for %s", rid, exc_info=True)
        record = None
    if not record:
        return {**head, "available": False, "message": "The report is not ready yet."}
    return {**head, **learning_report(record)}


# ---------------------------------------------------------------- training

TRAINING_KEYS = ("id", "title", "status", "status_label", "skills", "target_date", "days_left", "trainer_name",
                 "notes", "baseline", "after", "uplift", "latest_score", "tasks_total", "tasks_done",
                 "tasks_percent", "open", "created_at", "closed_at", "outcome_note")


def training(db: Session, emp: Employee) -> list[dict]:
    """The person's training plans, without the internal bits (subject paths,
    invite tokens, requirement ids)."""
    try:
        from services.training_plans import list_plans
        rows = list_plans(db, employee_id=emp.id)["rows"]
    except Exception:  # noqa: BLE001
        log.warning("employee portal: training read failed", exc_info=True)
        return []
    out = []
    for r in rows:
        item = {k: r.get(k) for k in TRAINING_KEYS}
        sch = r.get("scheduled")
        item["scheduled"] = ({"kind_label": sch.get("kind_label"), "scheduled_at": sch.get("scheduled_at")}
                             if sch else None)
        out.append(item)
    return out


# ---------------------------------------------------------------- home

def overview(db: Session, emp: Employee, person: dict, resume_info: dict,
             login_email: str | None = None) -> dict:
    """The figures the home page opens with."""
    tasks = person.get("tasks") or []
    open_tasks = [t for t in tasks if t.get("status") in ("Open", "In_Progress")]
    try:
        roles = open_roles(db, emp, None)
    except Exception:  # noqa: BLE001
        log.warning("employee portal: open roles failed", exc_info=True)
        roles = {"roles": [], "counts": {"open": 0, "good_fit": 0, "applied": 0}}
    apps = applications(db, emp)
    ivs = interviews(db, emp, login_email)
    return {
        "tasks_open": len(open_tasks),
        "tasks_overdue": sum(1 for t in open_tasks if t.get("overdue")),
        "logged_today": bool(person.get("logged_today")),
        "resume_percent": resume_info.get("percent"),
        "roles_open": roles["counts"]["open"],
        "roles_good_fit": roles["counts"]["good_fit"],
        "applications_live": sum(1 for a in apps if a["state"] in ("in_progress", "on_hold")),
        "interviews_done": sum(1 for i in ivs if i["status"] == "completed"),
        "interviews_upcoming": sum(1 for i in ivs if i["status"] == "invited"),
        "best_score": max((i["overall"] for i in ivs if i.get("overall") is not None), default=None),
        "top_roles": [{k: r[k] for k in ("id", "title", "fit")} for r in roles["roles"]
                      if not r["applied"] and r["fit"]["band"] == "good"][:3],
        "as_of": datetime.now(timezone.utc).isoformat(),
    }
