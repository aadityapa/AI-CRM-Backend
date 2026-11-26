"""Talent Pool groups — named shortlists RMG / TA build from the pool (24 Nov 2026).

User ask (screenshot of the Talent Pool): "create a skill or a group so we can
identify that this candidate is good for this position, with all required
details for RMG, and apply directly to any position from here".

A group is a shared shortlist: a name, the skills it is about (must / nice)
and, optionally, the position it is for. Creating a group for a position copies
the position's skills. Its page shows every member as a Talent Pool card scored
against the group's skills (`member_cards`, the pool's own `_details`, so the
evidence chips are the same) and — when the group has a position — how each
member fits THAT position (`position_fit`: the deterministic ATS score of their
main CV, experience band, budget, and whether they are already applied), so RMG
sees "who is good for this position" side by side and applies from there.

Nothing here applies anyone: the page posts to the candidate page's multi-apply
(the Apply button's own path). Callers commit.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from models import (
    Candidate, CandidateProfile, CandidateSkill, Customer, Location, Opportunity, Requirement, Skill,
    TalentGroup, TalentGroupMember,
)

log = logging.getLogger("karnex.crm.talent_groups")

COLORS = ("teal", "sky", "indigo", "purple", "emerald", "amber", "rose", "slate", "orange", "pink")
MAX_SKILLS = 15
MAX_ADD = 200
FIT_MEMBERS = 60          # members scored against the position on one page load
GOOD_FIT_PCT = 60


def _by(user) -> str | None:
    return getattr(user, "full_name", None) or getattr(user, "username", None)


def _iso(v):
    return v.isoformat() if v is not None else None


def _f(v):
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ pure

def clean_skills(raw) -> list[dict]:
    """[{name, must}] — trimmed, de-duplicated by name (case-insensitive), at
    most `MAX_SKILLS`. Accepts plain strings too (= must-have). PURE."""
    out: list[dict] = []
    seen: set[str] = set()
    for item in raw or []:
        if isinstance(item, str):
            name, must = item, True
        elif isinstance(item, dict):
            name, must = item.get("name"), bool(item.get("must", True))
        else:
            continue
        name = " ".join(str(name or "").split())[:120]
        key = name.lower()
        if not name or key in seen:
            continue
        seen.add(key)
        out.append({"name": name, "must": must})
    return out[:MAX_SKILLS]


def coverage(matched: list[dict], must: list[str], nice: list[str]) -> dict:
    """How much of the group's skill list a person holds, must-haves counting
    double: {score, must, must_total, nice, nice_total, missing_must}. PURE."""
    got = {str(m.get("skill") or "").lower() for m in matched}
    must_hit = sum(1 for s in must if s.lower() in got)
    nice_hit = sum(1 for s in nice if s.lower() in got)
    total = 2 * len(must) + len(nice)
    return {"score": round(100.0 * (2 * must_hit + nice_hit) / total, 1) if total else None,
            "must": must_hit, "must_total": len(must), "nice": nice_hit, "nice_total": len(nice),
            "missing_must": [s for s in must if s.lower() not in got]}


# ------------------------------------------------------------------ positions

def _positions(db: Session, req_ids: list[int]) -> dict[int, dict]:
    ids = [i for i in set(req_ids) if i]
    if not ids:
        return {}
    from services.requirements import SOURCING_STATUSES
    live = {getattr(s, "value", s) for s in SOURCING_STATUSES}
    out = {}
    for req, opp, customer, city in db.execute(
        select(Requirement, Opportunity, Customer.name, Location.city)
        .outerjoin(Opportunity, Opportunity.id == Requirement.opportunity_id)
        .outerjoin(Customer, Customer.id == Opportunity.customer_id)
        .outerjoin(Location, Location.id == Requirement.location_id)
        .where(Requirement.id.in_(ids))
    ).all():
        status = getattr(req.status, "value", req.status)
        stage = getattr(getattr(opp, "pipeline_stage", None), "value", getattr(opp, "pipeline_stage", None))
        out[req.id] = {
            "requirement_id": req.id, "req_number": req.req_number, "title": req.title,
            "opportunity_id": req.opportunity_id, "opp_id": getattr(opp, "opp_id", None),
            "customer_name": customer, "location": city, "status": status,
            "experience_min": _f(req.experience_min), "experience_max": _f(req.experience_max),
            "budget_ctc_max": _f(req.budget_ctc_max),
            "open": status in live and stage in ("New", "Active"),
        }
    return out


def _position_skills(db: Session, req_id: int) -> list[dict]:
    from services.candidate_resumes import _skills_by_requirement
    mandatory, optional = _skills_by_requirement(db, [req_id]).get(req_id, ([], []))
    return clean_skills([{"name": n, "must": True} for n in mandatory] + [{"name": n, "must": False} for n in optional])


# ------------------------------------------------------------------ groups

def serialize(g: TalentGroup, members: int = 0, position: dict | None = None) -> dict:
    skills = clean_skills(g.skills)
    return {"id": g.id, "name": g.name, "description": g.description, "color": g.color,
            "requirement_id": g.requirement_id, "position": position, "skills": skills,
            "members": members, "created_by": g.created_by, "created_by_name": g.created_by_name,
            "created_at": _iso(g.created_at), "updated_at": _iso(g.updated_at)}


def list_groups(db: Session) -> list[dict]:
    counts = dict(db.execute(select(TalentGroupMember.group_id, func.count())
                             .group_by(TalentGroupMember.group_id)).all())
    groups = db.execute(select(TalentGroup).order_by(TalentGroup.updated_at.desc(), TalentGroup.id.desc())
                        ).scalars().all()
    pos = _positions(db, [g.requirement_id for g in groups])
    return [serialize(g, int(counts.get(g.id, 0)), pos.get(g.requirement_id)) for g in groups]


def get_group(db: Session, group_id: int) -> TalentGroup:
    g = db.get(TalentGroup, group_id)
    if g is None:
        raise HTTPException(status_code=404, detail="Group not found")
    return g


def _check(db: Session, name, color, requirement_id, skip_id: int | None = None) -> None:
    if name is not None:
        if len(str(name).strip()) < 3:
            raise HTTPException(status_code=400, detail="Give the group a name (3 characters or more)")
        stmt = select(TalentGroup.id).where(func.lower(TalentGroup.name) == str(name).strip().lower())
        if skip_id:
            stmt = stmt.where(TalentGroup.id != skip_id)
        if db.execute(stmt).first():
            raise HTTPException(status_code=409, detail=f"A group called “{str(name).strip()}” already exists")
    if color is not None and color not in COLORS:
        raise HTTPException(status_code=400, detail=f"Colour must be one of {', '.join(COLORS)}")
    if requirement_id and db.get(Requirement, requirement_id) is None:
        raise HTTPException(status_code=404, detail="Position not found")


def create_group(db: Session, user, *, name: str, description: str | None = None, color: str = "teal",
                 requirement_id: int | None = None, skills=None) -> TalentGroup:
    _check(db, name, color, requirement_id)
    sk = clean_skills(skills)
    if not sk and requirement_id:
        sk = _position_skills(db, requirement_id)
    now = datetime.now(timezone.utc)
    g = TalentGroup(name=name.strip()[:120], description=(description or "").strip() or None, color=color,
                    requirement_id=requirement_id or None, skills=sk, created_by=getattr(user, "id", None),
                    created_by_name=_by(user), created_at=now, updated_at=now)
    db.add(g)
    db.flush()
    return g


def update_group(db: Session, g: TalentGroup, **changes) -> TalentGroup:
    _check(db, changes.get("name"), changes.get("color"), changes.get("requirement_id"), g.id)
    if changes.get("name"):
        g.name = changes["name"].strip()[:120]
    if "description" in changes:
        g.description = (changes["description"] or "").strip() or None
    if changes.get("color"):
        g.color = changes["color"]
    if "requirement_id" in changes:
        g.requirement_id = changes["requirement_id"] or None
    if "skills" in changes and changes["skills"] is not None:
        g.skills = clean_skills(changes["skills"])
    elif "requirement_id" in changes and changes["requirement_id"] and not clean_skills(g.skills):
        g.skills = _position_skills(db, changes["requirement_id"])
    g.updated_at = datetime.now(timezone.utc)
    return g


def may_delete(g: TalentGroup, user, curator: bool) -> bool:
    return curator or bool(getattr(user, "is_admin", False)) or g.created_by == getattr(user, "id", None)


def add_members(db: Session, g: TalentGroup, candidate_ids, user, note: str | None = None) -> dict:
    ids = list(dict.fromkeys(int(i) for i in (candidate_ids or []) if i))[:MAX_ADD]
    if not ids:
        raise HTTPException(status_code=400, detail="Pick at least one candidate")
    known = set(db.execute(select(Candidate.id).where(Candidate.id.in_(ids))).scalars().all())
    already = set(db.execute(select(TalentGroupMember.candidate_id)
                             .where(TalentGroupMember.group_id == g.id,
                                    TalentGroupMember.candidate_id.in_(ids))).scalars().all())
    now = datetime.now(timezone.utc)
    added = 0
    for cid in ids:
        if cid not in known or cid in already:
            continue
        db.add(TalentGroupMember(group_id=g.id, candidate_id=cid, note=(note or "").strip()[:500] or None,
                                 added_by=getattr(user, "id", None), added_by_name=_by(user), added_at=now))
        added += 1
    g.updated_at = now
    db.flush()
    parts = [f"{added} added to “{g.name}”"]
    if already:
        parts.append(f"{len(already)} already in it")
    if len(ids) - len(known):
        parts.append(f"{len(ids) - len(known)} not found")
    return {"added": added, "already": len(already), "message": " · ".join(parts)}


def remove_member(db: Session, g: TalentGroup, candidate_id: int) -> bool:
    res = db.execute(sa.delete(TalentGroupMember).where(TalentGroupMember.group_id == g.id,
                                                        TalentGroupMember.candidate_id == candidate_id))
    g.updated_at = datetime.now(timezone.utc)
    return bool(res.rowcount)


def groups_of(db: Session, candidate_ids) -> dict[int, list[dict]]:
    """candidate id → the groups they are in [{id, name, color}] — the chips on
    every Talent Pool card. One query; never raises."""
    ids = [int(i) for i in set(candidate_ids or []) if i]
    if not ids:
        return {}
    out: dict[int, list[dict]] = {}
    try:
        with db.begin_nested():
            for cid, gid, name, color in db.execute(
                select(TalentGroupMember.candidate_id, TalentGroup.id, TalentGroup.name, TalentGroup.color)
                .join(TalentGroup, TalentGroup.id == TalentGroupMember.group_id)
                .where(TalentGroupMember.candidate_id.in_(ids))
                .order_by(TalentGroup.name)
            ).all():
                out.setdefault(int(cid), []).append({"id": gid, "name": name, "color": color})
    except Exception:  # noqa: BLE001 — a card never fails over its chips
        log.debug("talent group chips failed", exc_info=True)
    return out


def attach_groups(db: Session, rows: list[dict]) -> list[dict]:
    chips = groups_of(db, [r.get("candidate_id") for r in rows])
    for r in rows:
        r["groups"] = chips.get(r.get("candidate_id"), []) if r.get("candidate_id") else []
    return rows


# ------------------------------------------------------------------ the group page

def member_cards(db: Session, candidate_ids: list[int], must: list[str], nice: list[str]) -> list[dict]:
    """Talent Pool cards for these candidates, scored against the group's skills
    — the pool's own availability rule and `_details`."""
    from services import talent_pool as tp

    if not candidate_ids:
        return []
    employees = tp._active_employees(db)
    index = tp._employee_index(db, employees)
    syn = tp.synonym_map(db)
    facts = tp._profile_facts(db, candidate_ids)
    touch = tp._last_touch(db, candidate_ids)
    emails = dict(db.execute(select(Candidate.id, Candidate.email).where(Candidate.id.in_(candidate_ids))).all())
    entries = []
    for cid in candidate_ids:
        fact = facts.get(cid) or {"live": False, "joined": False, "profile_ids": []}
        emp = tp._employee_for(emails.get(cid), fact["profile_ids"], index)
        entries.append({"kind": "candidate", "id": cid, "employee_id": emp.id if emp else None,
                        "availability": tp.availability_for(live=fact["live"], joined=fact["joined"],
                                                            employee_status=tp._employee_status(emp, index)),
                        "score": None, "proven": 0, "last_touch": touch.get(cid)})
    rows = tp._details(db, entries, must=must, nice=nice, index=index, employees=employees, synonyms=syn)
    for r in rows:
        cov = coverage(r["matched"], must, nice)
        r["score"] = cov["score"]
        r["coverage"] = cov
        r["proven"] = sum(1 for m in r["matched"] if m.get("proven"))
    return rows


def position_fit(db: Session, candidate_ids: list[int], position: dict) -> dict[int, dict]:
    """How each candidate fits the group's position: the deterministic ATS score
    of their best resume version, experience band, budget and an existing
    application. The first `FIT_MEMBERS` only; never raises per candidate."""
    from services import candidate_resumes as lib
    from services.candidate_status import statuses_for

    req = db.get(Requirement, position["requirement_id"])
    if req is None:
        return {}
    mandatory, optional = lib._skills_by_requirement(db, [req.id]).get(req.id, ([], []))
    jd_text, _ = lib._jd_for(db, req)
    applied: dict[int, dict] = {}
    if req.opportunity_id:
        profiles = list(db.execute(select(CandidateProfile).where(
            CandidateProfile.opportunity_id == req.opportunity_id,
            CandidateProfile.candidate_id.in_(candidate_ids or [-1]))).scalars())
        st = statuses_for(db, profiles) if profiles else {}
        for p in profiles:
            s = st.get(int(p.id)) or {}
            applied[int(p.candidate_id)] = {"profile_id": p.id, "status": s.get("label"), "tone": s.get("tone"),
                                            "applied_by": p.ta_owner_name}
    out: dict[int, dict] = {}
    cands = {c.id: c for c in db.execute(select(Candidate).where(Candidate.id.in_(candidate_ids or [-1]))).scalars()}
    for cid in candidate_ids[:FIT_MEMBERS]:
        cand = cands.get(cid)
        if cand is None:
            continue
        best = None
        try:
            with db.begin_nested():
                versions = lib.sync_library(db, cand)
                for v in versions:
                    text = lib.version_text(db, v)
                    if not text:
                        continue
                    s = lib.score_version(text, mandatory=mandatory, optional=optional,
                                          exp_min=req.experience_min, exp_max=req.experience_max,
                                          city=position.get("location"), jd_text=jd_text,
                                          weights=getattr(req, "ats_weights", None), facts=lib._facts(cand))
                    if s and (best is None or s["score"] > best["score"]):
                        best = {**s, "resume_id": v.id, "label": v.label or v.original_filename or "Resume"}
        except Exception:  # noqa: BLE001 — one unreadable CV never blanks the page
            log.debug("fit scoring failed for candidate %s", cid, exc_info=True)
        yrs = _f(cand.experience_years)
        lo, hi = position.get("experience_min"), position.get("experience_max")
        exp_fit = None
        if yrs is not None and (lo is not None or hi is not None):
            exp_fit = (lo is None or yrs >= lo) and (hi is None or yrs <= hi)
        expected, budget = _f(cand.expected_ctc), position.get("budget_ctc_max")
        out[cid] = {
            "scorable": best is not None,
            "score": best["score"] if best else None,
            "good_fit": bool(best and best["score"] >= GOOD_FIT_PCT),
            "skills_matched": (best or {}).get("skills_matched", []),
            "skills_missing": (best or {}).get("skills_missing", []),
            "resume_id": (best or {}).get("resume_id"), "resume_label": (best or {}).get("label"),
            "experience_fit": exp_fit,
            "over_budget": expected is not None and budget is not None and expected > budget,
            "applied": applied.get(cid),
        }
    return out


def group_detail(db: Session, g: TalentGroup) -> dict:
    members = db.execute(select(TalentGroupMember).where(TalentGroupMember.group_id == g.id)
                         .order_by(TalentGroupMember.added_at.desc(), TalentGroupMember.id.desc())).scalars().all()
    ids = [m.candidate_id for m in members]
    skills = clean_skills(g.skills)
    must = [s["name"] for s in skills if s["must"]]
    nice = [s["name"] for s in skills if not s["must"]]
    position = _positions(db, [g.requirement_id]).get(g.requirement_id) if g.requirement_id else None
    cards = {r["candidate_id"]: r for r in member_cards(db, ids, must, nice)}
    fit = position_fit(db, ids, position) if position else {}
    rows = []
    for m in members:
        r = cards.get(m.candidate_id)
        if r is None:
            continue
        r["member"] = {"note": m.note, "added_by_name": m.added_by_name, "added_at": _iso(m.added_at)}
        r["fit"] = fit.get(m.candidate_id)
        rows.append(r)
    attach_groups(db, rows)
    rows.sort(key=lambda r: (-((r.get("fit") or {}).get("score") or -1), -(r.get("score") or -1)))
    summary = {
        "members": len(rows),
        "available": sum(1 for r in rows if r["availability"] in ("available", "bench")),
        "all_must": sum(1 for r in rows if r["coverage"]["must_total"] and not r["coverage"]["missing_must"]),
        "good_fit": sum(1 for r in rows if (r.get("fit") or {}).get("good_fit")),
        "applied": sum(1 for r in rows if (r.get("fit") or {}).get("applied")),
    }
    return {"group": serialize(g, len(rows), position), "rows": rows, "summary": summary,
            "fit_members": FIT_MEMBERS, "good_fit_pct": GOOD_FIT_PCT}


# ------------------------------------------------------------------ skill tags

def tag_skill(db: Session, candidate_id: int, name: str, category: str | None = None) -> dict:
    """Put a skill on the candidate's record — the master skill is found by name
    (case-insensitive) or CREATED, so a skill the master list lacks can be
    added from the pool. Refreshes the candidate's index rows. Caller commits."""
    clean = " ".join(str(name or "").split())[:120]
    if len(clean) < 1:
        raise HTTPException(status_code=400, detail="Type the skill")
    if db.get(Candidate, candidate_id) is None:
        raise HTTPException(status_code=404, detail="Candidate not found")
    skill = db.execute(select(Skill).where(func.lower(Skill.name) == clean.lower())).scalars().first()
    created = False
    if skill is None:
        skill = Skill(name=clean, category=(category or "").strip()[:120] or None, is_active=True)
        db.add(skill)
        db.flush()
        created = True
    exists = db.execute(select(CandidateSkill.id).where(CandidateSkill.candidate_id == candidate_id,
                                                        CandidateSkill.skill_id == skill.id)).first()
    if not exists:
        db.add(CandidateSkill(candidate_id=candidate_id, skill_id=skill.id))
        db.flush()
    try:
        from services import talent_pool as tp
        with db.begin_nested():
            tp.refresh_index(db, [candidate_id])
    except Exception:  # noqa: BLE001 — the daily rebuild catches it
        log.debug("index refresh after a skill tag failed", exc_info=True)
    return {"skill": skill.name, "skill_id": skill.id, "created_master": created, "already": bool(exists)}
