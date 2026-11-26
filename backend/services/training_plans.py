"""Approach → train → re-interview (25 Nov 2026).

User asks: "Interview readiness — approach, train, re-interview", and "if RMG
wants to take a bench employee's AI interview based on his training plan they can
take it from there only".

The loop:

1. **Approach** — RMG / GM open a plan for a person: a bench / deployed employee
   (Bench & Deployed) or a candidate (Interview readiness, a "Trainable" row). The
   plan names the skills to train (level now → target, the weak skills prefill it),
   a target date and the trainer; the person's best AI score so far is kept as the
   BASELINE.
2. **Train** — for an employee, one task per skill is added to their My Workspace
   (ordinary `employee_tasks` with `training_plan_id` + `skill`); they move each to
   Done and log daily activity. Progress = training tasks done.
3. **Practice** (optional) — an AI interview on the plan's skills, shown as
   practice: it never decides the plan.
4. **Re-interview** — an AI interview on the plan's skills, scheduled from the
   plan (template picked by RMG, the plan's skills asked). Its result decides:
   overall ≥ `PASS_SCORE` and communication ≥ `COMM_OK` (when scored) → **Passed**
   (ready to place; matching positions suggested), else **Not yet** (keep
   training, schedule another). RMG / GM can always close it by hand.
5. **Close the loop** — before → after on every plan; success rate per skill and
   per trainer (`analytics`); Interview readiness reads a passed plan as Ready.

Interviews are scheduled the way the CRM's AI L1 is (`auth_db.create_interview_
schedule`, owner "karnex-crm", the template's own settings via
`ai_interview_bridge.template_cfg`) but with NO candidacy: they are tracked in
`training_interviews` and their score is read back lazily from the interview
report on every read (`sync_interviews`) — no hook in the report path.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from models import AiInterviewLink, Candidate, CandidateProfile, Employee, EmployeeTask, Requirement
from models.training import TrainingInterview, TrainingPlan

log = logging.getLogger("karnex.training")

STATUSES = ("Active", "Interview_due", "Passed", "Not_yet", "Closed")
OPEN_STATUSES = ("Active", "Interview_due", "Not_yet")
STATUS_LABELS = {"Active": "Training", "Interview_due": "Re-interview scheduled", "Passed": "Passed — ready",
                 "Not_yet": "Not yet — keep training", "Closed": "Closed"}
KINDS = ("practice", "re_interview")
OUTCOMES = {"passed": "Passed", "not_yet": "Not_yet", "closed": "Closed"}
SOURCES = ("readiness", "bench", "skill_gap", "manual")
PASS_SCORE = 70.0
COMM_OK = 60.0
MAX_SKILLS = 15
DEFAULT_TARGET = 4
MIN_NOTE = 5


def _now():
    return datetime.now(timezone.utc)


def _iso(v):
    return v.isoformat() if v is not None else None


def _num(v):
    return float(v) if v is not None else None


def _by(user) -> str | None:
    return (getattr(user, "full_name", None) or getattr(user, "username", None) or None) if user else None


# ------------------------------------------------------------------ pure rules

def clean_skills(raw) -> list[dict]:
    """PURE: [{name, current, target}] — names unique (case-insensitive), levels
    1–5 (current may be blank), at most `MAX_SKILLS`."""
    out, seen = [], set()
    for item in raw or []:
        if isinstance(item, str):
            item = {"name": item}
        if not isinstance(item, dict):
            continue
        name = " ".join(str(item.get("name") or "").split())[:120]
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())

        def lvl(v, default):
            try:
                n = int(v)
            except (TypeError, ValueError):
                return default
            return min(max(n, 1), 5)

        cur = lvl(item.get("current"), None)
        tgt = lvl(item.get("target"), DEFAULT_TARGET)
        if cur is not None and tgt < cur:
            tgt = cur
        out.append({"name": name, "current": cur, "target": tgt})
        if len(out) >= MAX_SKILLS:
            break
    return out


def passed(overall, communication) -> bool:
    """PURE: does a re-interview score clear the bar?"""
    if overall is None:
        return False
    if float(overall) < PASS_SCORE:
        return False
    return communication is None or float(communication) >= COMM_OK


def uplift(baseline, after) -> float | None:
    """PURE: points gained (after − before), or None."""
    if baseline is None or after is None:
        return None
    return round(float(after) - float(baseline), 1)


def rate(passed_n: int, decided_n: int) -> int | None:
    return round(passed_n * 100 / decided_n) if decided_n else None


# ------------------------------------------------------------------ subject

def _candidate_for_employee(db: Session, emp: Employee) -> int | None:
    """The candidate record behind an employee: the profile they joined from, else
    a candidate with their official / personal email."""
    try:
        if emp.candidate_profile_id:
            cid = db.execute(select(CandidateProfile.candidate_id)
                             .where(CandidateProfile.id == emp.candidate_profile_id)).scalar()
            if cid:
                return int(cid)
        mails = [m.lower() for m in (emp.email, emp.personal_email) if m]
        if mails:
            cid = db.execute(select(Candidate.id).where(sa.func.lower(Candidate.email).in_(mails))
                             .order_by(Candidate.id.desc()).limit(1)).scalar()
            return int(cid) if cid else None
    except Exception:  # noqa: BLE001
        return None
    return None


def _subjects(db: Session, plans: list[TrainingPlan]) -> dict[int, dict]:
    eids = {p.employee_id for p in plans if p.employee_id}
    cids = {p.candidate_id for p in plans if p.candidate_id}
    emps = {e.id: e for e in db.execute(select(Employee).where(Employee.id.in_(eids))).scalars()} if eids else {}
    cands = {c.id: c for c in db.execute(select(Candidate).where(Candidate.id.in_(cids))).scalars()} if cids else {}
    out = {}
    for p in plans:
        if p.employee_id and p.employee_id in emps:
            e = emps[p.employee_id]
            out[p.id] = {"kind": "employee", "employee_id": e.id, "candidate_id": p.candidate_id,
                         "name": " ".join(x for x in (e.first_name, e.last_name) if x) or f"Employee #{e.id}",
                         "code": e.employee_code, "email": e.email, "phone": e.phone,
                         "skills": [s for s in (e.skills or []) if isinstance(s, str)],
                         "experience": _num(e.experience_years), "path": f"bench/{e.id}"}
        elif p.candidate_id and p.candidate_id in cands:
            c = cands[p.candidate_id]
            out[p.id] = {"kind": "candidate", "employee_id": None, "candidate_id": c.id,
                         "name": " ".join(x for x in (c.first_name, c.last_name) if x) or f"Candidate #{c.id}",
                         "code": None, "email": c.email, "phone": c.phone, "skills": [],
                         "experience": _num(c.experience_years), "path": f"candidates/{c.id}"}
        else:
            out[p.id] = {"kind": "unknown", "employee_id": p.employee_id, "candidate_id": p.candidate_id,
                         "name": "Removed record", "code": None, "email": None, "phone": None, "skills": [],
                         "experience": None, "path": None}
    return out


def _baseline(db: Session, candidate_id: int | None) -> tuple[Decimal | None, str | None]:
    """The best finished AI L1 score of a candidate before training."""
    if not candidate_id:
        return None, None
    try:
        row = db.execute(
            select(AiInterviewLink.overall_score_percent, AiInterviewLink.completed_at)
            .where(AiInterviewLink.candidate_id == candidate_id,
                   AiInterviewLink.overall_score_percent.isnot(None),
                   AiInterviewLink.voided_at.is_(None))
            .order_by(AiInterviewLink.overall_score_percent.desc()).limit(1)).first()
    except Exception:  # noqa: BLE001
        return None, None
    if not row:
        return None, None
    when = row[1].strftime("%d %b %Y") if row[1] else ""
    return Decimal(str(row[0])), f"Best AI L1 before training{(' · ' + when) if when else ''}"


# ------------------------------------------------------------------ plans

def _plan(db: Session, plan_id: int) -> TrainingPlan:
    p = db.get(TrainingPlan, plan_id)
    if p is None:
        raise HTTPException(status_code=404, detail="Training plan not found")
    return p


def open_plan_for(db: Session, *, employee_id: int | None = None, candidate_id: int | None = None) -> TrainingPlan | None:
    q = select(TrainingPlan).where(TrainingPlan.status.in_(OPEN_STATUSES))
    if employee_id:
        q = q.where(TrainingPlan.employee_id == employee_id)
    elif candidate_id:
        q = q.where(TrainingPlan.candidate_id == candidate_id, TrainingPlan.employee_id.is_(None))
    else:
        return None
    return db.execute(q.order_by(TrainingPlan.id.desc()).limit(1)).scalar()


def create_plan(db: Session, user, *, employee_id: int | None = None, candidate_id: int | None = None,
                title: str | None = None, skills=None, target_date: date | None = None,
                trainer_user_id: int | None = None, requirement_id: int | None = None,
                source: str = "manual", notes: str | None = None, add_tasks: bool = True) -> TrainingPlan:
    if not employee_id and not candidate_id:
        raise HTTPException(status_code=400, detail="Pick the employee or the candidate to train")
    emp = db.get(Employee, employee_id) if employee_id else None
    if employee_id and emp is None:
        raise HTTPException(status_code=404, detail="Employee not found")
    if candidate_id and db.get(Candidate, candidate_id) is None:
        raise HTTPException(status_code=404, detail="Candidate not found")
    cleaned = clean_skills(skills)
    if not cleaned:
        raise HTTPException(status_code=400, detail="Add at least one skill to train")
    if source not in SOURCES:
        source = "manual"
    if requirement_id and db.get(Requirement, requirement_id) is None:
        raise HTTPException(status_code=400, detail="That position does not exist")
    existing = open_plan_for(db, employee_id=employee_id, candidate_id=None if employee_id else candidate_id)
    if existing:
        raise HTTPException(status_code=409, detail=f"An open training plan already exists for this person: "
                                                    f"“{existing.title}” (#{existing.id}) — open it or close it first")
    if emp is not None and not candidate_id:
        candidate_id = _candidate_for_employee(db, emp)
    base, base_label = _baseline(db, candidate_id)
    trainer_name = None
    if trainer_user_id:
        from services.revenue_report import _user_names
        trainer_name = _user_names(db, {trainer_user_id}).get(int(trainer_user_id))
    else:
        trainer_user_id, trainer_name = getattr(user, "id", None), _by(user)
    now = _now()
    auto_title = "Training: " + ", ".join(s["name"] for s in cleaned[:3]) + (" …" if len(cleaned) > 3 else "")
    p = TrainingPlan(employee_id=employee_id, candidate_id=candidate_id,
                     title=(title or "").strip()[:200] or auto_title[:200], skills=cleaned,
                     target_date=target_date, status="Active", requirement_id=requirement_id,
                     trainer_user_id=trainer_user_id, trainer_name=trainer_name, source=source,
                     notes=(notes or "").strip() or None, baseline_score=base, baseline_label=base_label,
                     created_by=getattr(user, "id", None), created_by_name=_by(user), created_at=now, updated_at=now)
    db.add(p)
    db.flush()
    if add_tasks and employee_id:
        add_training_tasks(db, p, user)
    return p


def update_plan(db: Session, plan: TrainingPlan, user, **changes) -> TrainingPlan:
    if "skills" in changes and changes["skills"] is not None:
        cleaned = clean_skills(changes["skills"])
        if not cleaned:
            raise HTTPException(status_code=400, detail="A plan needs at least one skill")
        plan.skills = cleaned
    if changes.get("title"):
        plan.title = str(changes["title"]).strip()[:200]
    if "target_date" in changes:
        plan.target_date = changes["target_date"]
    if "notes" in changes:
        plan.notes = (changes["notes"] or "").strip() or None
    if "requirement_id" in changes:
        plan.requirement_id = changes["requirement_id"] or None
    if changes.get("trainer_user_id"):
        from services.revenue_report import _user_names
        plan.trainer_user_id = int(changes["trainer_user_id"])
        plan.trainer_name = _user_names(db, {plan.trainer_user_id}).get(plan.trainer_user_id)
    plan.updated_at = _now()
    return plan


def add_training_tasks(db: Session, plan: TrainingPlan, user, skills: list[str] | None = None) -> int:
    """One task per plan skill that has none yet (employee plans only)."""
    if not plan.employee_id:
        raise HTTPException(status_code=409, detail="Tasks go to an employee's My Workspace — this plan is for a "
                                                    "candidate. Share the skills with them instead.")
    from services import bench_desk
    have = {(t or "").lower() for t in db.execute(
        select(EmployeeTask.skill).where(EmployeeTask.training_plan_id == plan.id)).scalars()}
    wanted = [s for s in plan.skills or [] if (not skills or s["name"] in skills) and s["name"].lower() not in have]
    for s in wanted:
        lvl = f" — reach level {s['target']}/5" if s.get("target") else ""
        t = bench_desk.create_task(
            db, plan.employee_id, user, title=f"Train: {s['name']}{lvl}"[:200],
            details=f"Part of the training plan “{plan.title}”. Mark it Done when you can explain and apply "
                    f"{s['name']} confidently — an AI re-interview on these skills follows.",
            priority="High", due_date=plan.target_date)
        t.training_plan_id, t.skill = plan.id, s["name"]
    return len(wanted)


def close_plan(db: Session, plan: TrainingPlan, user, outcome: str, note: str | None = None) -> TrainingPlan:
    if outcome not in OUTCOMES:
        raise HTTPException(status_code=400, detail="Outcome must be passed, not_yet or closed")
    if outcome != "passed" and len((note or "").strip()) < MIN_NOTE:
        raise HTTPException(status_code=400, detail="Say why (5 characters or more)")
    plan.status = OUTCOMES[outcome]
    plan.outcome_note = (note or "").strip() or plan.outcome_note
    if outcome in ("passed", "closed"):
        plan.closed_at, plan.closed_by_name = _now(), _by(user)
    plan.updated_at = _now()
    return plan


def reopen_plan(db: Session, plan: TrainingPlan, user) -> TrainingPlan:
    if plan.status in ("Active", "Interview_due"):
        return plan
    other = open_plan_for(db, employee_id=plan.employee_id,
                          candidate_id=None if plan.employee_id else plan.candidate_id)
    if other and other.id != plan.id:
        raise HTTPException(status_code=409, detail=f"“{other.title}” is already open for this person")
    plan.status, plan.closed_at, plan.closed_by_name, plan.updated_at = "Active", None, None, _now()
    return plan


# ------------------------------------------------------------------ interviews

def interview_out(iv: TrainingInterview) -> dict:
    return {"id": iv.id, "plan_id": iv.plan_id, "kind": iv.kind,
            "kind_label": "Practice" if iv.kind == "practice" else "Re-interview",
            "status": iv.status, "template_job_id": iv.template_job_id, "template_title": iv.template_title,
            "skills": list(iv.skills or []), "email": iv.email, "scheduled_at": iv.scheduled_at,
            "overall": _num(iv.overall_score), "technical": _num(iv.technical_score),
            "communication": _num(iv.communication_score), "recommendation": iv.recommendation,
            "passed": passed(iv.overall_score, iv.communication_score) if iv.status == "Completed" else None,
            "interview_record_id": iv.interview_record_id, "invite_token": iv.invite_token,
            "created_by_name": iv.created_by_name, "created_at": _iso(iv.created_at),
            "completed_at": _iso(iv.completed_at)}


def _record_scores(record_ids: list[str]) -> dict[str, dict]:
    if not record_ids:
        return {}
    try:
        from auth_db import default_db_target, interview_record_scores
        from services.ai_interview_summary import summarize_interview_record
        raw = interview_record_scores(default_db_target(), record_ids)
    except Exception:  # noqa: BLE001
        return {}
    out = {}
    for rid, rec in raw.items():
        try:
            out[rid] = summarize_interview_record(rec)
        except Exception:  # noqa: BLE001
            continue
    return out


def sync_interviews(db: Session, interviews: list[TrainingInterview]) -> int:
    """Read back the score of every Scheduled training interview whose report now
    exists. Returns how many moved. Never raises."""
    waiting = [iv for iv in interviews if iv.status == "Scheduled" and iv.invite_token]
    if not waiting:
        return 0
    try:
        from auth_db import default_db_target, interview_ids_by_invite
        ids = interview_ids_by_invite(default_db_target(), [iv.invite_token for iv in waiting])
    except Exception:  # noqa: BLE001
        return 0
    scores = _record_scores([ids[iv.invite_token] for iv in waiting if iv.invite_token in ids])
    moved = 0
    for iv in waiting:
        rid = ids.get(iv.invite_token)
        s = scores.get(rid) if rid else None
        if not s or s.get("overall_score_percent") is None and not s.get("not_attempted"):
            continue
        try:
            with db.begin_nested():
                iv.interview_record_id = rid
                iv.completed_at = _now()
                if s.get("not_attempted"):
                    iv.status = "Not_attempted"
                else:
                    iv.status = "Completed"
                    iv.overall_score = Decimal(str(round(float(s["overall_score_percent"]), 2)))
                    for col, key in (("technical_score", "technical_score_percent"),
                                     ("communication_score", "communication_score_percent")):
                        v = s.get(key)
                        setattr(iv, col, Decimal(str(round(float(v), 2))) if v is not None else None)
                    iv.recommendation = (s.get("recommendation") or "")[:80] or None
                _after_result(db, iv)
            moved += 1
        except Exception:  # noqa: BLE001
            log.warning("training interview sync failed for %s", iv.id, exc_info=True)
    return moved


def _after_result(db: Session, iv: TrainingInterview) -> None:
    plan = db.get(TrainingPlan, iv.plan_id)
    if plan is None or iv.kind != "re_interview" or plan.status in ("Closed", "Passed"):
        return
    if iv.status == "Completed":
        ok = passed(iv.overall_score, iv.communication_score)
        plan.status = "Passed" if ok else "Not_yet"
        if ok:
            plan.closed_at = _now()
            plan.closed_by_name = "AI re-interview"
    else:
        plan.status = "Active"
    plan.updated_at = _now()
    _tell_trainer(db, plan, iv)


def _tell_trainer(db: Session, plan: TrainingPlan, iv: TrainingInterview) -> None:
    uid = plan.trainer_user_id or plan.created_by
    if not uid:
        return
    try:
        from services.notify import notify_user
        name = _subjects(db, [plan]).get(plan.id, {}).get("name", "The trainee")
        if iv.status == "Completed":
            verdict = "passed" if plan.status == "Passed" else "did not pass yet"
            title = f"{name} {verdict} the training re-interview ({_num(iv.overall_score):.0f}%)"
        else:
            title = f"{name} did not attempt the training re-interview"
        with db.begin_nested():
            notify_user(db, int(uid), title, plan.title, f"/admin/?view=crm&p=training/{plan.id}",
                        event="training.result", dedupe_key=f"training_result:{iv.id}",
                        related_type="training_plan", related_id=plan.id)
    except Exception:  # noqa: BLE001 — a notice never undoes the result
        log.warning("training result notice failed", exc_info=True)


def schedule_interview(db: Session, plan: TrainingPlan, user, *, kind: str, template_job_id: str,
                       skills: list[str] | None = None, scheduled_at: str | None = None,
                       email: str | None = None, send_email: bool = True, request=None) -> dict:
    """Schedule an AI interview on the plan's skills. Returns {interview, invite_url, mailed}."""
    if kind not in KINDS:
        raise HTTPException(status_code=400, detail="kind must be practice or re_interview")
    if plan.status == "Closed":
        raise HTTPException(status_code=409, detail="This plan is closed — reopen it to interview again")
    if kind == "re_interview" and db.execute(
            select(sa.func.count()).select_from(TrainingInterview)
            .where(TrainingInterview.plan_id == plan.id, TrainingInterview.kind == "re_interview",
                   TrainingInterview.status == "Scheduled")).scalar():
        raise HTTPException(status_code=409, detail="A re-interview is already scheduled — cancel it first")
    job_id = (template_job_id or "").strip()
    if not job_id:
        raise HTTPException(status_code=400, detail="Pick the interview template")
    from auth_db import create_interview_schedule, get_job_template
    from services.ai_interview_bridge import _legacy_db_target, _pack_notes, template_cfg
    tpl = get_job_template(_legacy_db_target(), job_id) or {}
    if not tpl:
        raise HTTPException(status_code=400, detail="That interview template no longer exists")
    plan_skills = [s["name"] for s in plan.skills or []]
    ask = [s for s in (skills or plan_skills) if isinstance(s, str) and s.strip()][:15] or plan_skills
    subject = _subjects(db, [plan])[plan.id]
    to = (email or subject.get("email") or "").strip().lower()
    from services.resume_parse import clean_email
    to = clean_email(to) or ""
    if not to or to.endswith(".local") or "@import.karnex.in" in to:
        raise HTTPException(status_code=400, detail="No usable email for this person — type one")
    from services.invite_links import resolve_invite_base
    base = resolve_invite_base(request)
    if not base:
        raise HTTPException(status_code=400, detail="Cannot build the interview link: set Settings ▸ Email ▸ "
                                                    "Public base URL to the address candidates open.")
    from services.ist import now_ist_stamp
    when = (scheduled_at or "").strip().replace("T", " ")[:16] or now_ist_stamp()
    from config import APP_NAME
    label = "practice interview" if kind == "practice" else "re-interview"
    notes = _pack_notes(f"{APP_NAME} training {label} — {plan.title}", template_cfg(job_id, ask))
    try:
        sched = create_interview_schedule(_legacy_db_target(), hr_username="karnex-crm",
                                          candidate_name=subject["name"], candidate_email=to,
                                          scheduled_at_local=when, provider="karnex-link", meeting_link="",
                                          notes=notes)
    except Exception as exc:  # noqa: BLE001
        log.error("training interview scheduling failed for plan %s: %s", plan.id, exc)
        raise HTTPException(status_code=502, detail=f"Could not schedule the interview: {exc}") from exc
    iv = TrainingInterview(plan_id=plan.id, kind=kind, invite_token=sched["invite_token"],
                           schedule_id=str(sched.get("id") or ""), template_job_id=job_id,
                           template_title=str(tpl.get("jobTitle") or tpl.get("job_title") or "")[:255] or None,
                           skills=ask, email=to, scheduled_at=when, status="Scheduled",
                           created_by=getattr(user, "id", None), created_by_name=_by(user), created_at=_now())
    db.add(iv)
    if kind == "re_interview":
        plan.status = "Interview_due"
    plan.updated_at = _now()
    db.flush()
    invite_url = f"{base}/?invite={sched['invite_token']}"
    mailed = False
    if send_email:
        try:
            from services.candidate_comms import send_candidate_email
            from services.interview_invite_email import build_ai_interview_invite
            msg = build_ai_interview_invite(db, user, candidate_name=subject["name"],
                                            position=f"{plan.title} ({'practice' if kind == 'practice' else 're-interview'})",
                                            level="Training", scheduled_at_raw=when, invite_url=invite_url,
                                            access_key=sched.get("access_key", ""))
            res = send_candidate_email(to, msg["subject"], msg["text"], msg.get("html"), db=db,
                                       event="training.interview_invite", to_name=subject["name"],
                                       candidate_id=subject.get("candidate_id"),
                                       dedupe_key=f"training_invite:{iv.id}")
            mailed = bool(res.get("sent") or res.get("queued"))
        except Exception:  # noqa: BLE001 — the link is shown; the mail is a convenience
            log.warning("training invite mail failed", exc_info=True)
    return {"interview": interview_out(iv), "invite_url": invite_url,
            "access_key": sched.get("access_key", ""), "mailed": mailed}


def cancel_interview(db: Session, plan: TrainingPlan, interview_id: int) -> TrainingInterview:
    iv = db.get(TrainingInterview, interview_id)
    if iv is None or iv.plan_id != plan.id:
        raise HTTPException(status_code=404, detail="Interview not found")
    if iv.status != "Scheduled":
        raise HTTPException(status_code=409, detail="Only a scheduled interview can be cancelled")
    iv.status = "Cancelled"
    if iv.kind == "re_interview" and plan.status == "Interview_due":
        plan.status = "Active"
    try:
        from auth_db import default_db_target, delete_interview_schedule_by_token
        if iv.invite_token:
            delete_interview_schedule_by_token(default_db_target(), iv.invite_token)
    except Exception:  # noqa: BLE001 — the CRM side is what matters
        log.warning("could not remove the cancelled training schedule", exc_info=True)
    return iv


# ------------------------------------------------------------------ read

def _task_progress(db: Session, plan_ids: list[int]) -> dict[int, dict]:
    if not plan_ids:
        return {}
    out: dict[int, dict] = defaultdict(lambda: {"total": 0, "done": 0, "by_skill": {}})
    for pid, skill, status in db.execute(
            select(EmployeeTask.training_plan_id, EmployeeTask.skill, EmployeeTask.status)
            .where(EmployeeTask.training_plan_id.in_(plan_ids), EmployeeTask.status != "Cancelled")).all():
        o = out[pid]
        o["total"] += 1
        o["done"] += 1 if status == "Done" else 0
        if skill:
            o["by_skill"][skill] = status
    return out


def _activity_days(db: Session, plans: list[TrainingPlan]) -> dict[int, int]:
    from models import EmployeeDailyActivity
    out = {}
    for p in plans:
        if not p.employee_id:
            continue
        try:
            out[p.id] = int(db.execute(select(sa.func.count()).select_from(EmployeeDailyActivity).where(
                EmployeeDailyActivity.employee_id == p.employee_id,
                EmployeeDailyActivity.activity_date >= (p.created_at.date() if p.created_at else date.min))).scalar() or 0)
        except Exception:  # noqa: BLE001
            out[p.id] = 0
    return out


def _interviews(db: Session, plan_ids: list[int]) -> dict[int, list[TrainingInterview]]:
    if not plan_ids:
        return {}
    rows = db.execute(select(TrainingInterview).where(TrainingInterview.plan_id.in_(plan_ids))
                      .order_by(TrainingInterview.id.desc())).scalars().all()
    by: dict[int, list] = defaultdict(list)
    for r in rows:
        by[r.plan_id].append(r)
    return by


def plan_out(p: TrainingPlan, subject: dict, tasks: dict, ivs: list[TrainingInterview], act_days: int | None,
             today: date | None = None) -> dict:
    today = today or date.today()
    latest_re = next((i for i in ivs if i.kind == "re_interview" and i.status == "Completed"), None)
    latest_any = next((i for i in ivs if i.status == "Completed"), None)
    after = latest_re.overall_score if latest_re else None
    pct = round(tasks["done"] * 100 / tasks["total"]) if tasks and tasks.get("total") else None
    return {
        "id": p.id, "title": p.title, "status": p.status, "status_label": STATUS_LABELS.get(p.status, p.status),
        "subject": subject, "skills": [{**s, "task": (tasks or {}).get("by_skill", {}).get(s["name"])}
                                       for s in (p.skills or [])],
        "target_date": _iso(p.target_date),
        "days_left": (p.target_date - today).days if p.target_date else None,
        "requirement_id": p.requirement_id, "trainer_user_id": p.trainer_user_id, "trainer_name": p.trainer_name,
        "source": p.source, "notes": p.notes, "outcome_note": p.outcome_note,
        "baseline": _num(p.baseline_score), "baseline_label": p.baseline_label,
        "after": _num(after), "uplift": uplift(p.baseline_score, after),
        "latest_score": _num(latest_any.overall_score) if latest_any else None,
        "tasks_total": (tasks or {}).get("total", 0), "tasks_done": (tasks or {}).get("done", 0),
        "tasks_percent": pct, "activity_days": act_days,
        "interviews": [interview_out(i) for i in ivs],
        "scheduled": next((interview_out(i) for i in ivs if i.status == "Scheduled"), None),
        "created_by_name": p.created_by_name, "created_at": _iso(p.created_at),
        "updated_at": _iso(p.updated_at), "closed_at": _iso(p.closed_at), "closed_by_name": p.closed_by_name,
        "open": p.status in OPEN_STATUSES,
    }


def _serialize(db: Session, plans: list[TrainingPlan], *, sync: bool = True) -> list[dict]:
    ids = [p.id for p in plans]
    ivs = _interviews(db, ids)
    if sync:
        moved = sync_interviews(db, [i for lst in ivs.values() for i in lst])
        if moved:
            db.commit()
    subj = _subjects(db, plans)
    tasks = _task_progress(db, ids)
    acts = _activity_days(db, plans) if len(plans) <= 60 else {}
    return [plan_out(p, subj[p.id], tasks.get(p.id) or {}, ivs.get(p.id, []), acts.get(p.id)) for p in plans]


def list_plans(db: Session, *, status: str = "", employee_id: int | None = None, candidate_id: int | None = None,
               trainer_user_id: int | None = None, search: str = "") -> dict:
    q = select(TrainingPlan)
    if status == "open":
        q = q.where(TrainingPlan.status.in_(OPEN_STATUSES))
    elif status:
        if status not in STATUSES:
            raise HTTPException(status_code=400, detail="Unknown status")
        q = q.where(TrainingPlan.status == status)
    if employee_id:
        q = q.where(TrainingPlan.employee_id == employee_id)
    if candidate_id:
        q = q.where(TrainingPlan.candidate_id == candidate_id)
    if trainer_user_id:
        q = q.where(TrainingPlan.trainer_user_id == trainer_user_id)
    plans = db.execute(q.order_by(TrainingPlan.updated_at.desc(), TrainingPlan.id.desc()).limit(500)).scalars().all()
    rows = _serialize(db, plans)
    words = " ".join((search or "").lower().split()).split()
    if words:
        rows = [r for r in rows if all(w in " ".join(str(x or "") for x in (
            r["title"], r["subject"]["name"], r["subject"].get("code"), r["trainer_name"],
            " ".join(s["name"] for s in r["skills"]))).lower() for w in words)]
    counts = {s: 0 for s in STATUSES}
    for (st, n) in db.execute(select(TrainingPlan.status, sa.func.count()).group_by(TrainingPlan.status)).all():
        counts[st] = int(n)
    return {"rows": rows, "counts": counts}


def plan_detail(db: Session, plan_id: int) -> dict:
    p = _plan(db, plan_id)
    out = _serialize(db, [p])[0]
    if p.employee_id:
        from services import bench_desk
        out["tasks"] = [t for t in bench_desk.tasks_for(db, p.employee_id)
                        if t["id"] in {tid for tid in db.execute(select(EmployeeTask.id).where(
                            EmployeeTask.training_plan_id == p.id)).scalars()}]
    else:
        out["tasks"] = []
    out["positions"] = positions_for(db, p, out["subject"]) if p.status == "Passed" or out["after"] is not None else []
    return out


def positions_for(db: Session, plan: TrainingPlan, subject: dict | None = None) -> list[dict]:
    from services.position_match import best_positions, open_positions
    from services.talent_pool import synonym_map
    subject = subject or _subjects(db, [plan])[plan.id]
    skills = list({*(s["name"] for s in plan.skills or []), *(subject.get("skills") or [])})
    skip = ()
    if plan.candidate_id:
        skip = tuple(db.execute(select(CandidateProfile.opportunity_id)
                                .where(CandidateProfile.candidate_id == plan.candidate_id)).scalars())
    return best_positions(skills, open_positions(db), experience=subject.get("experience"),
                          synonyms=synonym_map(db), top=5, skip_opportunity_ids=skip)


def plans_by_candidate(db: Session, candidate_ids) -> dict[int, dict]:
    """candidate id → its latest plan (status, scores) — Interview readiness."""
    ids = [int(i) for i in candidate_ids or [] if i]
    if not ids:
        return {}
    try:
        with db.begin_nested():
            plans = db.execute(select(TrainingPlan).where(TrainingPlan.candidate_id.in_(ids))
                               .order_by(TrainingPlan.id.desc())).scalars().all()
    except Exception:  # noqa: BLE001 — a DB before 0160
        return {}
    latest: dict[int, TrainingPlan] = {}
    for p in plans:
        latest.setdefault(p.candidate_id, p)
    ivs = _interviews(db, [p.id for p in latest.values()])
    out = {}
    for cid, p in latest.items():
        done = next((i for i in ivs.get(p.id, []) if i.kind == "re_interview" and i.status == "Completed"), None)
        out[cid] = {"plan_id": p.id, "status": p.status, "status_label": STATUS_LABELS.get(p.status, p.status),
                    "title": p.title, "after": _num(done.overall_score) if done else None,
                    "completed_at": _iso(done.completed_at) if done else None}
    return out


def plans_by_employee(db: Session, employee_ids) -> dict[int, dict]:
    ids = [int(i) for i in employee_ids or [] if i]
    if not ids:
        return {}
    try:
        with db.begin_nested():
            rows = db.execute(select(TrainingPlan.employee_id, TrainingPlan.id, TrainingPlan.status, TrainingPlan.title)
                              .where(TrainingPlan.employee_id.in_(ids)).order_by(TrainingPlan.id.desc())).all()
    except Exception:  # noqa: BLE001
        return {}
    out = {}
    for eid, pid, st, title in rows:
        out.setdefault(eid, {"plan_id": pid, "status": st, "status_label": STATUS_LABELS.get(st, st), "title": title})
    return out


def analytics(db: Session) -> dict:
    """Success rate per skill and per trainer, average uplift, counts."""
    plans = db.execute(select(TrainingPlan)).scalars().all()
    ivs = _interviews(db, [p.id for p in plans])
    by_skill: dict[str, dict] = defaultdict(lambda: {"plans": 0, "decided": 0, "passed": 0})
    by_trainer: dict[str, dict] = defaultdict(lambda: {"plans": 0, "decided": 0, "passed": 0, "uplift": []})
    ups = []
    for p in plans:
        decided = p.status in ("Passed", "Not_yet")
        ok = p.status == "Passed"
        done = next((i for i in ivs.get(p.id, []) if i.kind == "re_interview" and i.status == "Completed"), None)
        up = uplift(p.baseline_score, done.overall_score if done else None)
        if up is not None:
            ups.append(up)
        for s in p.skills or []:
            d = by_skill[s["name"]]
            d["plans"] += 1
            d["decided"] += 1 if decided else 0
            d["passed"] += 1 if ok else 0
        t = by_trainer[p.trainer_name or "Not set"]
        t["plans"] += 1
        t["decided"] += 1 if decided else 0
        t["passed"] += 1 if ok else 0
        if up is not None:
            t["uplift"].append(up)

    def rows(d, extra=False):
        out = []
        for k, v in d.items():
            r = {"name": k, "plans": v["plans"], "decided": v["decided"], "passed": v["passed"],
                 "rate": rate(v["passed"], v["decided"])}
            if extra:
                r["avg_uplift"] = round(sum(v["uplift"]) / len(v["uplift"]), 1) if v["uplift"] else None
            out.append(r)
        return sorted(out, key=lambda r: (-r["plans"], r["name"].lower()))

    counts = {s: sum(1 for p in plans if p.status == s) for s in STATUSES}
    decided = counts["Passed"] + counts["Not_yet"]
    return {"counts": counts, "total": len(plans), "success_rate": rate(counts["Passed"], decided),
            "avg_uplift": round(sum(ups) / len(ups), 1) if ups else None,
            "by_skill": rows(by_skill)[:30], "by_trainer": rows(by_trainer, True),
            "pass_score": PASS_SCORE, "communication_ok": COMM_OK}


def templates(db_target=None) -> list[dict]:
    """Active interview templates the plan can use (archived ones left out)."""
    try:
        from auth_db import default_db_target, list_job_templates
        from services.template_archive import annotate
        jobs = annotate(list_job_templates(db_target or default_db_target()) or [])
    except Exception:  # noqa: BLE001
        return []
    out = []
    for j in jobs:
        if j.get("archived"):
            continue
        out.append({"job_id": j.get("jobId"), "title": j.get("jobTitle") or j.get("jobId"),
                    "skills": list(dict.fromkeys([*(j.get("requiredSkills") or []), *(j.get("optionalSkills") or [])]))[:12],
                    "question_type": j.get("questionType") or j.get("question_type"),
                    "num_q": j.get("numQ"), "timing_mode": j.get("timingMode"),
                    "time_limit_sec": j.get("timeLimitSec")})
    return out


def suggest_template(templates_list: list[dict], skills: list[str]) -> str | None:
    """PURE: the template whose skills overlap the plan's most."""
    want = {s.lower() for s in skills or []}
    best, score = None, 0
    for t in templates_list:
        have = {s.lower() for s in t.get("skills") or []}
        n = len(want & have)
        if n > score:
            best, score = t["job_id"], n
    return best
