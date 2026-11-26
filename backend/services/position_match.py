"""Which open positions fit a person — by skills (25 Nov 2026).

ONE light matcher for the Talent Pool's "Ready to place", the Bench's upcoming
roll-offs, a passed training plan's "where to place them now" and the bench
skill-gap view. No model call, no file opened: the position's own skill list
(`requirement_skills`, mandatory counted double) against the person's skill names,
through the Talent Pool's synonym-aware `skill_matches`.

`open_positions(db)` — the LATEST requirement of every New / Active deal whose
status is in `SOURCING_STATUSES` and which still has an open head (total − joined).
`match(person_skills, position, exp)` (PURE) → score 0–100, matched, missing.
"""
from __future__ import annotations

from collections import defaultdict

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from models import Customer, Opportunity, Requirement, RequirementSkill, Skill

#: A position is shown as a fit from this score up.
FIT_MIN = 40
#: Positions shown per person.
TOP_N = 3


def _f(v):
    return float(v) if v is not None else None


def open_positions(db: Session) -> list[dict]:
    """Every position TA sources today with an open head, with its skills. Three
    queries for the whole book; never raises (an empty list on failure)."""
    from models import PipelineStage
    from services.requirements import SOURCING_STATUSES, joined_counts_for_opportunities

    try:
        latest = (select(Requirement.opportunity_id.label("oid"), func.max(Requirement.id).label("rid"))
                  .group_by(Requirement.opportunity_id).subquery("pm_latest"))
        rows = db.execute(
            select(Requirement, Opportunity.opp_id, Opportunity.title, Opportunity.customer_id, Customer.name)
            .join(latest, latest.c.rid == Requirement.id)
            .join(Opportunity, Opportunity.id == Requirement.opportunity_id)
            .outerjoin(Customer, Customer.id == Opportunity.customer_id)
            .where(Requirement.status.in_(list(SOURCING_STATUSES)),
                   Opportunity.pipeline_stage.in_([PipelineStage.NEW, PipelineStage.ACTIVE]))
        ).all()
        if not rows:
            return []
        rids = [r[0].id for r in rows]
        skills: dict[int, list[tuple[str, bool]]] = defaultdict(list)
        for rid, name, mand in db.execute(
                select(RequirementSkill.requirement_id, Skill.name, RequirementSkill.is_mandatory)
                .join(Skill, Skill.id == RequirementSkill.skill_id)
                .where(RequirementSkill.requirement_id.in_(rids))).all():
            skills[rid].append((name, bool(mand)))
        joined = joined_counts_for_opportunities(db, [r[0].opportunity_id for r in rows])
    except Exception:  # noqa: BLE001 — a helper for several screens; never break them
        return []
    out = []
    for req, opp_code, opp_title, cid, cname in rows:
        total = int(req.no_of_positions or 1)
        open_heads = max(total - int(joined.get(req.opportunity_id, 0)), 0)
        if open_heads <= 0:
            continue
        out.append({
            "requirement_id": req.id, "req_number": req.req_number, "title": req.title or opp_title,
            "opportunity_id": req.opportunity_id, "opp_id": opp_code, "customer_id": cid, "customer": cname,
            "experience_min": _f(req.experience_min), "experience_max": _f(req.experience_max),
            "open": open_heads, "total": total,
            "skills": [{"name": n, "must": m} for n, m in sorted(skills.get(req.id, []), key=lambda x: (not x[1], x[0].lower()))],
        })
    return out


def match(person_skills, position: dict, experience: float | None = None, synonyms=None) -> dict:
    """PURE: how well `person_skills` (names) cover the position's skills.
    Mandatory skills weigh double; a position with no skills scores None."""
    from services.talent_pool import skill_matches

    names = [s for s in (person_skills or []) if isinstance(s, str) and s.strip()]
    wanted = position.get("skills") or []
    if not wanted:
        return {"score": None, "matched": [], "missing": [], "missing_must": [], "exp_fit": None}
    got = earned = 0.0
    matched, missing, missing_must = [], [], []
    for s in wanted:
        w = 2.0 if s.get("must") else 1.0
        got += w
        if any(skill_matches(s["name"], n, synonyms) for n in names):
            earned += w
            matched.append(s["name"])
        else:
            missing.append(s["name"])
            if s.get("must"):
                missing_must.append(s["name"])
    lo, hi = position.get("experience_min"), position.get("experience_max")
    exp_fit = None
    if experience is not None and (lo is not None or hi is not None):
        exp_fit = (lo is None or experience >= lo - 0.5) and (hi is None or experience <= hi + 1)
    return {"score": round(earned * 100 / got) if got else None, "matched": matched, "missing": missing,
            "missing_must": missing_must, "exp_fit": exp_fit}


def best_positions(person_skills, positions: list[dict], *, experience: float | None = None,
                   synonyms=None, top: int = TOP_N, min_score: int = FIT_MIN, skip_opportunity_ids=()) -> list[dict]:
    """PURE: the top fitting positions (score ≥ `min_score`, best first)."""
    skip = set(skip_opportunity_ids or ())
    scored = []
    for p in positions:
        if p["opportunity_id"] in skip:
            continue
        m = match(person_skills, p, experience, synonyms)
        if m["score"] is None or m["score"] < min_score:
            continue
        scored.append({**{k: p[k] for k in ("requirement_id", "req_number", "title", "opportunity_id",
                                            "opp_id", "customer", "open")}, **m})
    scored.sort(key=lambda x: (-(x["score"] or 0), x["exp_fit"] is False, -(x["open"] or 0)))
    return scored[:top]
