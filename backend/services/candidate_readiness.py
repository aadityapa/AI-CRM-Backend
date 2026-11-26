"""Interview readiness — "who have we interviewed, and is it worth approaching
or training them?" (24 Nov 2026, Candidates ▸ Interview readiness).

Read-only over data the application already keeps — no table, no column:

* AI L1 links (`ai_interview_links`, finished and not voided) and, for their
  scores, a slim subset of the interview report (`auth_db.interview_record_scores`
  → `ai_interview_summary.summarize_interview_record`, the SAME numbers the
  profile's AI card prints: overall · technical · communication).
* Rounds held with us (`interview_events` with a verdict): Technical L1–L4,
  Customer L1 / L2, HR — result, feedback, interviewer, when.
* Skill ratings from the evaluation grid (`skill_evaluations`), including the
  skills rated BELOW the level the position asked for — what to train on.
* Every candidacy (`candidate_profiles`): how far they got and how it ended.

`readiness_verdict` (PURE) turns those facts into ONE word a TA / RMG can act on:

* **ready**      — cleared a technical round (Hire / Strong Hire) or the AI L1 at
  ≥ `AI_READY` with communication ≥ `COMM_OK`: approach for new positions.
* **trainable**  — a near miss: AI `AI_NEAR`–`AI_READY`, a "Leaning Hire", passed
  internally but the customer said no, or good communication with a technical
  gap: call to the office, train on the weak skills, re-interview, then line up
  a customer round.
* **not_ready**  — technical "No Hire" / "Leaning No" and the AI below `AI_NEAR`.
* **placed**     — joined with us already.
* **no_score**   — interviewed, but nothing scored (not attempted, no verdict yet).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from models import (
    AiInterviewLink, Candidate, CandidateProfile, CandidateSkill, Customer, InterviewEvent,
    Opportunity, Skill, SkillEvaluation,
)

AI_READY = 70.0
AI_NEAR = 50.0
COMM_OK = 60.0
SCOPE_CAP = 3000
PAGE_MAX = 100

TECH_KINDS = {"L1_Interview": "Technical L1", "L2_F2F": "Technical L2",
              "L3_Interview": "Technical L3", "L4_Interview": "Technical L4"}
CUSTOMER_KINDS = {"Customer_Interview": "Customer L1", "Customer_L2": "Customer L2"}
HR_KINDS = {"HR_Interview": "HR round"}
ROUND_LABELS = {**TECH_KINDS, **CUSTOMER_KINDS, **HR_KINDS}
RANK = {"Strong Hire": 4, "Hire": 3, "Leaning Hire": 2, "Leaning No": 1, "No Hire": 0}
PASS_WORDS = ("hire", "select", "pass", "shortlist", "go ahead", "approved")
FAIL_WORDS = ("no hire", "reject", "fail", "not select", "drop", "not recommend", "leaning no")

VERDICTS = {
    "ready": "Ready — approach for new positions",
    "trainable": "Trainable — call to office, train, re-interview",
    "not_ready": "Not ready now",
    "placed": "Already joined with us",
    "no_score": "Interviewed — nothing scored yet",
}
VERDICT_ORDER = ("ready", "trainable", "not_ready", "no_score", "placed")
SORTS = ("best", "ai", "communication", "recent", "experience")
ROUND_FILTERS = ("passed", "leaning", "failed", "any", "none")
LAKH = Decimal("100000")


def round_outcome(result: str | None) -> str | None:
    """"pass" · "fail" · None (no verdict / unreadable). PURE."""
    r = (result or "").strip().lower()
    if not r:
        return None
    if r in ("leaning no",) or any(w in r for w in FAIL_WORDS):
        return "fail"
    if any(w in r for w in PASS_WORDS):
        return "pass"
    return None


def readiness_verdict(f: dict) -> tuple[str, list[str], list[str]]:
    """PURE. `f` keys: joined · ai (best overall %) · comm (best communication %)
    · tech_best (RANK value or None) · tech_fail_only · customer_failed_after_pass ·
    weak_skills (list). Returns (verdict, why — lines, next steps — lines)."""
    ai, comm, tech = f.get("ai"), f.get("comm"), f.get("tech_best")
    weak = f.get("weak_skills") or []
    why: list[str] = []
    steps: list[str] = []
    if ai is not None:
        why.append(f"AI L1 {ai:.0f}%" + (f" · communication {comm:.0f}%" if comm is not None else ""))
    elif comm is not None:
        why.append(f"Communication {comm:.0f}%")
    if f.get("tech_best_label"):
        why.append(f"Best technical round: {f['tech_best_label']}")
    if f.get("customer_failed_after_pass"):
        why.append("Cleared our rounds, the customer said no")
    if weak:
        why.append("Rated below the level asked on: " + ", ".join(weak[:4]))

    if f.get("joined"):
        return "placed", why or ["Joined through Karnex"], ["Check the Employees record before approaching"]

    tech_pass = tech is not None and tech >= 3
    ai_ready = ai is not None and ai >= AI_READY and (comm is None or comm >= COMM_OK)
    if tech_pass or ai_ready:
        steps.append("Approach for open positions that match their skills")
        if f.get("customer_failed_after_pass"):
            steps.append("Ask the customer's feedback and brief them before the next customer round")
        if weak:
            steps.append("Brush up: " + ", ".join(weak[:3]))
        return "ready", why, steps

    if ai is not None and ai >= AI_READY and comm is not None and comm < COMM_OK and tech != 0:
        steps.append("Technically ready — work on communication (mock customer calls)")
        steps.append("Re-check communication, then line up a customer round")
        return "trainable", why, steps

    near_ai = ai is not None and AI_NEAR <= ai < AI_READY
    leaning = tech == 2
    good_comm_gap = comm is not None and comm >= COMM_OK and (ai is None or ai >= 40)
    if near_ai or leaning or f.get("customer_failed_after_pass") or (good_comm_gap and tech != 0):
        steps.append("Invite to the office for a few days of training")
        steps.append("Train on: " + (", ".join(weak[:4]) if weak else "the skills the interview found weak"))
        steps.append("Re-interview (AI L1 or Technical L1), then line up a customer round")
        return "trainable", why, steps

    if ai is None and tech is None:
        return "no_score", why or ["No scored interview yet"], ["Schedule an AI L1 to get a score"]
    steps.append("Keep in the Talent Pool; revisit after 6 months or with new experience")
    return "not_ready", why, steps


@dataclass
class ReadinessFilters:
    q: str | None = None
    skill: str | None = None
    verdict: str | None = None              # VERDICTS key
    ai_min: float | None = None
    comm_min: float | None = None
    technical: str | None = None            # ROUND_FILTERS — best technical round
    customer: str | None = None             # ROUND_FILTERS — customer rounds
    interviewed_days: int | None = None     # last interview within N days
    exp_min: float | None = None
    exp_max: float | None = None
    location: str | None = None
    notice: str | None = None               # screening_desk.notice_bucket keys
    ctc_max_lakh: float | None = None       # expected CTC up to
    sort: str = "best"
    page: int = 1
    limit: int = 25


def validate(f: ReadinessFilters) -> str | None:
    if f.verdict and f.verdict not in VERDICTS:
        return "Unknown readiness"
    if f.sort not in SORTS:
        return "Unknown sort"
    for v in (f.technical, f.customer):
        if v and v not in ROUND_FILTERS:
            return "Unknown round filter"
    if f.exp_min is not None and f.exp_max is not None and f.exp_min > f.exp_max:
        return "Minimum experience is above the maximum"
    if f.interviewed_days is not None and not (1 <= f.interviewed_days <= 3650):
        return "Interviewed within must be 1–3650 days"
    return None


def _iso(v) -> str | None:
    if v is None:
        return None
    return v.isoformat() if hasattr(v, "isoformat") else str(v)


def _as_dt(v) -> datetime | None:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day, tzinfo=timezone.utc)
    return None


def _money_lakh(v) -> float | None:
    if v is None:
        return None
    try:
        return round(float(Decimal(v) / LAKH), 2)
    except Exception:  # noqa: BLE001
        return None


def _scope_ids(db: Session) -> list[int]:
    """Every candidate with a finished AI L1 or a round verdict, newest first."""
    ai = (select(AiInterviewLink.candidate_id.label("cid"),
                 func.max(AiInterviewLink.completed_at).label("at"))
          .where(AiInterviewLink.completed_at.is_not(None), AiInterviewLink.voided_at.is_(None))
          .group_by(AiInterviewLink.candidate_id))
    rounds = (select(CandidateProfile.candidate_id.label("cid"),
                     func.max(func.coalesce(InterviewEvent.scheduled_at, InterviewEvent.created_at)).label("at"))
              .join(CandidateProfile, CandidateProfile.id == InterviewEvent.profile_id)
              .where(InterviewEvent.result.is_not(None), func.length(func.trim(InterviewEvent.result)) > 0,
                     InterviewEvent.kind.in_(list(ROUND_LABELS)))
              .group_by(CandidateProfile.candidate_id))
    both = sa.union_all(ai, rounds).subquery()
    rows = db.execute(
        select(both.c.cid, func.max(both.c.at).label("at")).group_by(both.c.cid)
        .order_by(func.max(both.c.at).desc().nulls_last()).limit(SCOPE_CAP)
    ).all()
    return [r.cid for r in rows if r.cid is not None]


def _candidates(db: Session, ids: list[int], f: ReadinessFilters) -> dict[int, Candidate]:
    if not ids:
        return {}
    stmt = select(Candidate).where(Candidate.id.in_(ids))
    if f.q:
        t = f"%{f.q.strip()}%"
        full = func.coalesce(Candidate.first_name, "") + " " + func.coalesce(Candidate.last_name, "")
        stmt = stmt.where(or_(full.ilike(t), Candidate.email.ilike(t), Candidate.phone.ilike(t),
                              Candidate.technical_domain.ilike(t)))
    if f.skill:
        t = f"%{f.skill.strip()}%"
        stmt = stmt.where(or_(
            Candidate.id.in_(select(CandidateSkill.candidate_id).join(Skill, Skill.id == CandidateSkill.skill_id)
                             .where(Skill.name.ilike(t))),
            Candidate.technical_domain.ilike(t), Candidate.roles.ilike(t)))
    if f.exp_min is not None:
        stmt = stmt.where(Candidate.experience_years >= Decimal(str(f.exp_min)))
    if f.exp_max is not None:
        stmt = stmt.where(Candidate.experience_years <= Decimal(str(f.exp_max)))
    if f.location:
        t = f"%{f.location.strip()}%"
        stmt = stmt.where(or_(Candidate.city.ilike(t), Candidate.preferred_locations.ilike(t)))
    if f.ctc_max_lakh is not None:
        stmt = stmt.where(Candidate.expected_ctc.is_not(None),
                          Candidate.expected_ctc <= Decimal(str(f.ctc_max_lakh)) * LAKH)
    return {c.id: c for c in db.execute(stmt).scalars()}


def _record_scores(record_ids: list[str]) -> dict[str, dict]:
    if not record_ids:
        return {}
    try:
        from auth_db import default_db_target, interview_record_scores
        from services.ai_interview_summary import summarize_interview_record
        raw = interview_record_scores(default_db_target(), record_ids)
    except Exception:  # noqa: BLE001 — scores are extra; the link's own % still shows
        return {}
    out: dict[str, dict] = {}
    for rid, rec in raw.items():
        try:
            s = summarize_interview_record(rec)
        except Exception:  # noqa: BLE001
            continue
        out[rid] = {k: s.get(k) for k in ("overall_score_percent", "technical_score_percent",
                                          "communication_score_percent", "recommendation", "summary")}
    return out


def _facts(db: Session, cands: dict[int, Candidate]) -> dict[int, dict]:
    from services.candidate_profiles import REJECTED_BUCKET
    from services.candidate_status import stage_label
    from services.interview_rounds import NOT_HELD_STATUSES

    ids = list(cands)
    facts: dict[int, dict] = {i: {"ai": [], "rounds": [], "profiles": [], "skills": [], "weak": []} for i in ids}
    if not ids:
        return facts
    prof_cand: dict[int, int] = {}
    opp_ids: set[int] = set()
    for pid, cid, oid, status in db.execute(
        select(CandidateProfile.id, CandidateProfile.candidate_id, CandidateProfile.opportunity_id,
               CandidateProfile.pipeline_status).where(CandidateProfile.candidate_id.in_(ids))
    ):
        prof_cand[pid] = cid
        value = getattr(status, "value", status)
        facts[cid]["profiles"].append({"profile_id": pid, "opportunity_id": oid, "status": value,
                                       "stage_label": stage_label(value),
                                       "closed": value in REJECTED_BUCKET, "joined": value == "Joined"})
        if oid:
            opp_ids.add(oid)

    links = db.execute(
        select(AiInterviewLink).where(AiInterviewLink.candidate_id.in_(ids),
                                      AiInterviewLink.completed_at.is_not(None),
                                      AiInterviewLink.voided_at.is_(None))
        .order_by(AiInterviewLink.completed_at.desc())
    ).scalars().all()
    for ln in links:
        if ln.opportunity_id:
            opp_ids.add(ln.opportunity_id)
    scores = _record_scores([ln.interview_record_id for ln in links if ln.interview_record_id])

    for pid, kind, result, feedback, interviewer, when, created, status in db.execute(
        select(InterviewEvent.profile_id, InterviewEvent.kind, InterviewEvent.result, InterviewEvent.feedback,
               InterviewEvent.interviewer, InterviewEvent.scheduled_at, InterviewEvent.created_at,
               InterviewEvent.status)
        .where(InterviewEvent.profile_id.in_(list(prof_cand) or [-1]), InterviewEvent.kind.in_(list(ROUND_LABELS)))
    ):
        if (status or "") in NOT_HELD_STATUSES or not (result or "").strip():
            continue
        cid = prof_cand.get(pid)
        if cid is None:
            continue
        opp = next((p["opportunity_id"] for p in facts[cid]["profiles"] if p["profile_id"] == pid), None)
        facts[cid]["rounds"].append({
            "kind": kind, "label": ROUND_LABELS.get(kind, kind), "result": result.strip(),
            "outcome": round_outcome(result), "feedback": (feedback or "").strip()[:400] or None,
            "interviewer": interviewer, "when": _iso(when or created), "_at": _as_dt(when or created),
            "opportunity_id": opp,
        })

    opps: dict[int, tuple[str, str, str | None]] = {}
    if opp_ids:
        for oid, code, title, cname in db.execute(
            select(Opportunity.id, Opportunity.opp_id, Opportunity.title, Customer.name)
            .join(Customer, Customer.id == Opportunity.customer_id, isouter=True)
            .where(Opportunity.id.in_(opp_ids))
        ):
            opps[oid] = (code, title, cname)

    def opp_view(oid):
        o = opps.get(oid)
        return {"opportunity_id": oid, "opp_id": o[0], "title": o[1], "customer": o[2]} if o else None

    for ln in links:
        sc = scores.get(str(ln.interview_record_id or "")) or {}
        overall = sc.get("overall_score_percent")
        if overall is None and ln.overall_score_percent is not None:
            overall = float(ln.overall_score_percent)
        facts[ln.candidate_id]["ai"].append({
            "link_id": ln.id, "profile_id": ln.profile_id, "score": overall,
            "technical": sc.get("technical_score_percent"), "communication": sc.get("communication_score_percent"),
            "recommendation": sc.get("recommendation"), "summary": sc.get("summary"),
            "decision": ln.effective_result, "not_attempted": bool(ln.not_attempted),
            "when": _iso(ln.completed_at), "_at": _as_dt(ln.completed_at), "position": opp_view(ln.opportunity_id),
        })
    for cid in ids:
        for r in facts[cid]["rounds"]:
            r["position"] = opp_view(r.pop("opportunity_id"))
        for p in facts[cid]["profiles"]:
            p["position"] = opp_view(p["opportunity_id"])

    for pid, name, req, rated in db.execute(
        select(SkillEvaluation.profile_id, Skill.name, SkillEvaluation.required_level, SkillEvaluation.reviewer_rated)
        .join(Skill, Skill.id == SkillEvaluation.skill_id)
        .where(SkillEvaluation.profile_id.in_(list(prof_cand) or [-1]), SkillEvaluation.reviewer_rated.is_not(None))
    ):
        cid = prof_cand.get(pid)
        if cid is None:
            continue
        facts[cid]["skills"].append({"skill": name, "rated": rated, "required": req})
        if req and rated < req and name not in facts[cid]["weak"]:
            facts[cid]["weak"].append(name)

    for cid, name in db.execute(
        select(CandidateSkill.candidate_id, Skill.name).join(Skill, Skill.id == CandidateSkill.skill_id)
        .where(CandidateSkill.candidate_id.in_(ids))
    ):
        facts[cid].setdefault("skill_names", []).append(name)
    return facts


def build_row(c: Candidate, fx: dict, today: date) -> dict:
    from services.screening_desk import notice_bucket

    ai_rows = [a for a in fx["ai"] if not a["not_attempted"]]
    scored = [a for a in ai_rows if a["score"] is not None]
    best_ai = max(scored, key=lambda a: a["score"]) if scored else None
    comms = [a["communication"] for a in ai_rows if a["communication"] is not None]
    tech = [r for r in fx["rounds"] if r["kind"] in TECH_KINDS]
    tech_ranked = [r for r in tech if r["result"] in RANK]
    tech_best = max(tech_ranked, key=lambda r: RANK[r["result"]]) if tech_ranked else None
    cust = [r for r in fx["rounds"] if r["kind"] in CUSTOMER_KINDS]
    internal_pass = (tech_best is not None and RANK[tech_best["result"]] >= 3) or \
        (best_ai is not None and best_ai["score"] >= AI_READY)
    cust_failed = any(r["outcome"] == "fail" for r in cust)
    cust_passed = any(r["outcome"] == "pass" for r in cust)
    joined = any(p["joined"] for p in fx["profiles"])
    verdict, why, steps = readiness_verdict({
        "joined": joined, "ai": best_ai["score"] if best_ai else None,
        "comm": max(comms) if comms else None,
        "tech_best": RANK[tech_best["result"]] if tech_best else None,
        "tech_best_label": f"{tech_best['label']} — {tech_best['result']}" if tech_best else None,
        "customer_failed_after_pass": internal_pass and cust_failed and not cust_passed,
        "weak_skills": fx["weak"],
    })
    moments = [x["_at"] for x in fx["ai"] + fx["rounds"] if x.get("_at")]
    last = max(moments) if moments else None
    for x in fx["ai"] + fx["rounds"]:
        x.pop("_at", None)
    timeline = sorted(
        [{"type": "ai", **a} for a in fx["ai"]] + [{"type": "round", **r} for r in fx["rounds"]],
        key=lambda x: x.get("when") or "", reverse=True)
    name = " ".join(p for p in (c.first_name, c.last_name) if p) or f"Candidate #{c.id}"
    return {
        "candidate_id": c.id, "name": name, "email": c.email, "phone": c.phone, "city": c.city,
        "preferred_locations": c.preferred_locations,
        "experience_years": float(c.experience_years) if c.experience_years is not None else None,
        "notice_period": c.notice_period, "notice_bucket": notice_bucket(c.notice_period),
        "last_working_day": _iso(c.last_working_day),
        "current_ctc_lakh": _money_lakh(c.current_ctc), "expected_ctc_lakh": _money_lakh(c.expected_ctc),
        "technical_domain": c.technical_domain, "cv_url": c.cv_url,
        "skills": sorted(set(fx.get("skill_names", [])))[:12],
        "verdict": verdict, "verdict_label": VERDICTS[verdict], "why": why, "next_steps": steps,
        "ai_best": best_ai["score"] if best_ai else None,
        "ai_technical": best_ai["technical"] if best_ai else None,
        "communication": max(comms) if comms else None,
        "ai_count": len(fx["ai"]), "ai_not_attempted": sum(1 for a in fx["ai"] if a["not_attempted"]),
        "technical_best": {"label": tech_best["label"], "result": tech_best["result"],
                           "feedback": tech_best["feedback"]} if tech_best else None,
        "technical_outcome": ("passed" if tech_best and RANK[tech_best["result"]] >= 3
                              else "leaning" if tech_best and RANK[tech_best["result"]] == 2
                              else "failed" if tech else "none"),
        "customer_outcome": ("passed" if cust_passed else "failed" if cust_failed else "none"),
        "rounds_count": len(fx["rounds"]),
        "weak_skills": fx["weak"], "skill_ratings": fx["skills"][:20],
        "applications": [{k: p[k] for k in ("profile_id", "stage_label", "status", "closed", "joined", "position")}
                         for p in fx["profiles"]][:10],
        "timeline": timeline[:20],
        "last_interview": last.isoformat() if last else None,
        "last_interview_days": (today - last.date()).days if last else None,
        "added_at": _iso(c.created_at),
    }


def _keep(row: dict, f: ReadinessFilters) -> bool:
    if f.ai_min is not None and (row["ai_best"] is None or row["ai_best"] < f.ai_min):
        return False
    if f.comm_min is not None and (row["communication"] is None or row["communication"] < f.comm_min):
        return False
    for want, got in ((f.technical, row["technical_outcome"]), (f.customer, row["customer_outcome"])):
        if want and want != "any" and want != got:
            return False
        if want == "any" and got == "none":
            return False
    if f.interviewed_days and (row["last_interview_days"] is None or row["last_interview_days"] > f.interviewed_days):
        return False
    if f.notice and row["notice_bucket"] != f.notice:
        return False
    return True


def _attach_training(db: Session, rows: list[dict]) -> None:
    """Close the loop (25 Nov 2026): each row carries its latest training plan; a
    PASSED training re-interview after the last interview reads as Ready."""
    try:
        from services.training_plans import plans_by_candidate
        plans = plans_by_candidate(db, [r["candidate_id"] for r in rows])
    except Exception:  # noqa: BLE001 — training is extra
        plans = {}
    for r in rows:
        t = plans.get(r["candidate_id"])
        r["training"] = t
        if t and t["status"] == "Passed" and r["verdict"] in ("trainable", "not_ready", "no_score"):
            r["verdict"], r["verdict_label"] = "ready", VERDICTS["ready"]
            score = f" ({t['after']:.0f}%)" if t.get("after") is not None else ""
            r["why"] = [f"Passed the training re-interview{score} — “{t['title']}”", *r["why"]]
            r["next_steps"] = ["Apply them to a matching position", "Line up the customer round"]


def readiness(db: Session, f: ReadinessFilters, *, today: date | None = None) -> tuple[list[dict], dict]:
    today = today or date.today()
    ids = _scope_ids(db)
    cands = _candidates(db, ids, f)
    facts = _facts(db, cands)
    rows = [build_row(c, facts[c.id], today) for c in cands.values()]
    _attach_training(db, rows)
    rows = [r for r in rows if _keep(r, f)]
    counts = {k: 0 for k in VERDICT_ORDER}
    for r in rows:
        counts[r["verdict"]] += 1
    if f.verdict:
        rows = [r for r in rows if r["verdict"] == f.verdict]

    def neg(v):
        return -(v if v is not None else -1)

    if f.sort == "ai":
        rows.sort(key=lambda r: (neg(r["ai_best"]), r["name"].lower()))
    elif f.sort == "communication":
        rows.sort(key=lambda r: (neg(r["communication"]), r["name"].lower()))
    elif f.sort == "recent":
        rows.sort(key=lambda r: (r["last_interview_days"] if r["last_interview_days"] is not None else 99999))
    elif f.sort == "experience":
        rows.sort(key=lambda r: neg(r["experience_years"]))
    else:
        order = {k: i for i, k in enumerate(VERDICT_ORDER)}
        rows.sort(key=lambda r: (order[r["verdict"]], neg(r["ai_best"]), neg(r["communication"])))
    limit = max(1, min(int(f.limit or 25), PAGE_MAX))
    page = max(1, int(f.page or 1))
    total = len(rows)
    meta = {"total": total, "page": page, "limit": limit, "counts": counts, "scanned": len(ids),
            "truncated": len(ids) >= SCOPE_CAP,
            "verdicts": [{"key": k, "label": VERDICTS[k]} for k in VERDICT_ORDER],
            "thresholds": {"ai_ready": AI_READY, "ai_near": AI_NEAR, "communication_ok": COMM_OK}}
    return rows[(page - 1) * limit: page * limit], meta
