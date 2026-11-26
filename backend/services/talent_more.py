"""Talent Pool, round 3 (25 Nov 2026): Ready to place · re-engagement email ·
freshness · duplicate merge.

* **Ready to place** — `ready_to_place`: Interview readiness says Ready (cleared a
  round with us, or passed a training re-interview), nothing live now, and an open
  position fits their skills (`position_match`). One click applies them (the
  candidate page's multi-apply).
* **Re-engagement email** — `reengage`: "new roles matching your skills" to a
  group the TA ticked. Opted-out candidates are refused by the mail guard
  (`candidate.reengagement` is a sourcing event); one mail per candidate per
  position (or per week without one).
* **Freshness** — `freshness`: CV older than `CV_STALE_DAYS`, or notice / CTC /
  location not confirmed for `FACTS_STALE_DAYS` (`candidates.details_confirmed_at`,
  stamped by `confirm_details` after a call). A weekly digest per owner
  (`run_freshness_digest`).
* **Duplicates** — `duplicates`: the same phone (last 10 digits), or the same name
  in the same city. `merge` moves every row that points at the dropped record to the
  kept one (every FK to `candidates.id`, discovered from the metadata — so a new
  table is covered too), fills the kept record's blanks, deletes the dropped one and
  writes `candidate_merges`. Refused when both applied to the same opportunity.
"""
from __future__ import annotations

import logging
import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from models import Candidate, CandidateOutreach, CandidateProfile, CandidateResume, Resume
from models.training import CandidateMerge

log = logging.getLogger("karnex.talent.more")

CV_STALE_DAYS = 180
FACTS_STALE_DAYS = 90
FRESH_PAGE_MAX = 100
MAX_REENGAGE = 200
MIN_MERGE_REASON = 5
REENGAGE_EVENT = "candidate.reengagement"

_DIGITS = re.compile(r"\D+")


def _now():
    return datetime.now(timezone.utc)


def _iso(v):
    return v.isoformat() if v is not None else None


def _name(c) -> str:
    return " ".join(x for x in (c.first_name, c.last_name) if x) or f"Candidate #{c.id}"


def _real_email(e: str | None) -> str | None:
    e = (e or "").strip().lower()
    if not e or "@" not in e or e.endswith(".local") or "@import.karnex.in" in e:
        return None
    return e


# ------------------------------------------------------------------ pure keys

def phone_key(phone) -> str | None:
    """PURE: the last 10 digits of a phone, or None (too short / all the same)."""
    d = _DIGITS.sub("", str(phone or ""))
    if len(d) < 10:
        return None
    d = d[-10:]
    return None if len(set(d)) <= 2 else d


def name_key(first, last) -> str | None:
    """PURE: lower-case letters of the full name, or None (too short)."""
    k = re.sub(r"[^a-z]", "", f"{first or ''}{last or ''}".lower())
    return k if len(k) >= 5 else None


# ------------------------------------------------------------------ ready to place

def ready_to_place(db: Session, *, search: str = "", limit: int = 60) -> dict:
    from services.candidate_readiness import ReadinessFilters, readiness
    from services.position_match import best_positions, open_positions
    from services.talent_pool import pool_visible_clause, synonym_map

    rows, _meta = readiness(db, ReadinessFilters(verdict="ready", q=search or None, limit=100, page=1))
    hidden = set()
    if rows:
        ids = [r["candidate_id"] for r in rows]
        visible = set(db.execute(select(Candidate.id).where(Candidate.id.in_(ids), pool_visible_clause())).scalars())
        hidden = set(ids) - visible
    positions = open_positions(db)
    syn = synonym_map(db)
    out, busy, no_fit = [], 0, 0
    for r in rows:
        if r["candidate_id"] in hidden:
            continue
        apps = r.get("applications") or []
        if any(not a.get("closed") and not a.get("joined") for a in apps) or any(a.get("joined") for a in apps):
            busy += 1
            continue
        skills = list({*(r.get("skills") or []), *(s.get("skill") for s in r.get("skill_ratings") or [] if s.get("skill"))})
        applied = set(db.execute(select(CandidateProfile.opportunity_id)
                                 .where(CandidateProfile.candidate_id == r["candidate_id"])).scalars())
        fits = best_positions(skills, positions, experience=r.get("experience_years"), synonyms=syn,
                              top=3, skip_opportunity_ids=applied)
        if not fits:
            no_fit += 1
        out.append({**{k: r.get(k) for k in (
            "candidate_id", "name", "email", "phone", "city", "experience_years", "notice_period", "notice_bucket",
            "last_working_day", "current_ctc_lakh", "expected_ctc_lakh", "cv_url", "skills", "why", "ai_best",
            "communication", "technical_best", "training", "last_interview")}, "positions": fits})
    out.sort(key=lambda x: (not x["positions"], -((x["positions"][0]["score"] or 0) if x["positions"] else 0),
                            -(x.get("ai_best") or 0)))
    return {"rows": out[:limit], "meta": {"total": len(out), "with_fit": sum(1 for x in out if x["positions"]),
                                         "in_process": busy, "no_fit": no_fit, "open_positions": len(positions)}}


# ------------------------------------------------------------------ re-engagement

def _careers_base(request) -> str:
    from services.invite_links import resolve_invite_base
    return resolve_invite_base(request) or ""


def reengage_message(name: str, positions: list[dict], careers_url: str, signature: str = "") -> tuple[str, str]:
    """PURE: (subject, text). Never names a customer."""
    first = (name or "there").split()[0]
    if len(positions) == 1:
        subject = f"New opening for you: {positions[0]['title']}"
    else:
        subject = "New roles matching your skills at Karnex"
    lines = [f"Hi {first},", "",
             "We spoke with you about roles in the past, and new openings have come up that match your skills:", ""]
    for p in positions[:5]:
        exp = ""
        if p.get("experience_min") is not None or p.get("experience_max") is not None:
            lo, hi = p.get("experience_min"), p.get("experience_max")
            exp = f" · {lo:g}–{hi:g} yrs" if lo is not None and hi is not None else ""
        lines.append(f"  • {p['title']}{exp}")
    if not positions:
        lines.append("  • Several positions in embedded, automotive and Android engineering")
    lines += ["", "If you are open to a change, just reply to this email with:",
              "  1. Are you interested? (Yes / No)", "  2. Your current and expected CTC",
              "  3. Your notice period or last working day", "  4. Your current and preferred location", ""]
    if careers_url:
        lines += [f"You can also see every open role here: {careers_url}", ""]
    lines += ["Not looking right now? No problem — the link at the bottom of this mail takes you off our list.", "",
              signature or "Karnex Recruitment Team"]
    return subject, "\n".join(lines)


def reengage(db: Session, user, candidate_ids, *, requirement_id: int | None = None, note: str | None = None,
             request=None) -> dict:
    from services.candidate_comms import send_candidate_email
    from services.position_match import best_positions, open_positions
    from services.talent_pool import synonym_map

    ids = list(dict.fromkeys(int(i) for i in candidate_ids or [] if i))[:MAX_REENGAGE]
    if not ids:
        raise HTTPException(status_code=400, detail="Tick at least one candidate")
    positions = open_positions(db)
    chosen = [p for p in positions if p["requirement_id"] == requirement_id] if requirement_id else []
    if requirement_id and not chosen:
        raise HTTPException(status_code=400, detail="That position is not open for sourcing")
    base = _careers_base(request)
    syn = synonym_map(db)
    sig = ""
    try:
        from services.interview_invite_email import sender_details
        d = sender_details(db, user)
        sig = "\n".join(x for x in (d.get("name"), d.get("designation"), d.get("company"), d.get("phone")) if x)
    except Exception:  # noqa: BLE001
        pass
    week = date.today().isocalendar()
    cands = {c.id: c for c in db.execute(select(Candidate).where(Candidate.id.in_(ids))).scalars()}
    from models import CandidateSkill, Skill
    skills: dict[int, list[str]] = defaultdict(list)
    for cid, nm in db.execute(select(CandidateSkill.candidate_id, Skill.name).join(Skill, Skill.id == CandidateSkill.skill_id)
                              .where(CandidateSkill.candidate_id.in_(ids))).all():
        skills[cid].append(nm)
    sent, skipped = 0, []
    for cid in ids:
        c = cands.get(cid)
        if c is None:
            skipped.append({"candidate_id": cid, "reason": "not found"})
            continue
        to = _real_email(c.email)
        if not to:
            skipped.append({"candidate_id": cid, "name": _name(c), "reason": "no usable email"})
            continue
        if c.pool_opt_out_at is not None:
            skipped.append({"candidate_id": cid, "name": _name(c), "reason": "opted out of the pool"})
            continue
        picks = chosen or best_positions(skills.get(cid, []) + ([c.technical_domain] if c.technical_domain else []),
                                         positions, experience=float(c.experience_years) if c.experience_years else None,
                                         synonyms=syn, top=3)
        full = [next(p for p in positions if p["requirement_id"] == x["requirement_id"]) for x in picks]
        url = f"{base}/careers" + (f"?job={full[0]['requirement_id']}&src=email" if len(full) == 1 else "?src=email") \
            if base else ""
        subject, text = reengage_message(_name(c), full, url, sig)
        key = f"reengage:{cid}:{requirement_id or f'{week[0]}w{week[1]}'}"
        res = send_candidate_email(to, subject, text, None, db=db, event=REENGAGE_EVENT, to_name=_name(c),
                                   candidate_id=cid, dedupe_key=key)
        if res.get("error") == "opted_out":
            skipped.append({"candidate_id": cid, "name": _name(c), "reason": "opted out of the pool"})
            continue
        if not (res.get("sent") or res.get("queued")):
            skipped.append({"candidate_id": cid, "name": _name(c), "reason": res.get("error") or "not sent"})
            continue
        sent += 1
        try:
            with db.begin_nested():
                db.add(CandidateOutreach(candidate_id=cid, requirement_id=requirement_id, channel="Email",
                                         note=(note or "").strip() or f"Re-engagement email: {subject}",
                                         outcome="Re-engagement email sent", user_id=getattr(user, "id", None)))
        except Exception:  # noqa: BLE001 — the note is a record, the mail already went
            log.warning("re-engagement note failed", exc_info=True)
    return {"sent": sent, "skipped": skipped}


# ------------------------------------------------------------------ freshness

def _latest_cv(db: Session, ids: list[int]) -> dict[int, datetime]:
    out: dict[int, datetime] = {}
    for model in (Resume, CandidateResume):
        try:
            with db.begin_nested():
                for cid, at in db.execute(select(model.candidate_id, func.max(model.created_at))
                                          .where(model.candidate_id.in_(ids)).group_by(model.candidate_id)).all():
                    if cid and at and (cid not in out or at > out[cid]):
                        out[int(cid)] = at
        except Exception:  # noqa: BLE001
            continue
    return out


def _aware(v):
    if v is None:
        return None
    return v if v.tzinfo else v.replace(tzinfo=timezone.utc)


def freshness_state(cv_at, confirmed_at, created_at, has_cv: bool, now: datetime) -> dict:
    """PURE: {cv_stale, facts_stale, cv_days, facts_days}."""
    cv = _aware(cv_at) or (_aware(created_at) if has_cv else None)
    facts = _aware(confirmed_at) or _aware(created_at)
    cv_days = (now - cv).days if cv else None
    facts_days = (now - facts).days if facts else None
    return {"cv_stale": cv_days is None or cv_days > CV_STALE_DAYS,
            "facts_stale": facts_days is None or facts_days > FACTS_STALE_DAYS,
            "cv_days": cv_days, "facts_days": facts_days, "no_cv": not has_cv and cv_at is None}


def _stale(db: Session, *, owner_id: int | None = None, search: str = "", now: datetime | None = None):
    """Every record in the pool that needs a call, with the counts."""
    from services.talent_pool import pool_visible_clause
    now = now or _now()
    q = select(Candidate).where(pool_visible_clause())
    if owner_id:
        q = q.where(Candidate.created_by_id == owner_id)
    for w in " ".join((search or "").lower().split()).split():
        like = f"%{w}%"
        q = q.where(sa.or_(func.lower(Candidate.first_name).like(like), func.lower(Candidate.last_name).like(like),
                           func.lower(Candidate.email).like(like), Candidate.phone.like(like),
                           func.lower(Candidate.city).like(like)))
    cands = db.execute(q.limit(5000)).scalars().all()
    cv = _latest_cv(db, [c.id for c in cands])
    rows = []
    counts = {"cv": 0, "facts": 0, "both": 0, "any": 0}
    for c in cands:
        st = freshness_state(cv.get(c.id), getattr(c, "details_confirmed_at", None), c.created_at,
                             bool(c.cv_url), now)
        if not (st["cv_stale"] or st["facts_stale"]):
            continue
        counts["any"] += 1
        counts["cv"] += int(st["cv_stale"])
        counts["facts"] += int(st["facts_stale"])
        counts["both"] += int(st["cv_stale"] and st["facts_stale"])
        rows.append({"candidate_id": c.id, "name": _name(c), "email": _real_email(c.email), "phone": c.phone,
                     "city": c.city, "preferred_locations": c.preferred_locations, "notice_period": c.notice_period,
                     "current_ctc": float(c.current_ctc) if c.current_ctc is not None else None,
                     "expected_ctc": float(c.expected_ctc) if c.expected_ctc is not None else None,
                     "experience_years": float(c.experience_years) if c.experience_years is not None else None,
                     "cv_url": c.cv_url, "owner": c.created_by_name, "owner_id": c.created_by_id,
                     "confirmed_at": _iso(getattr(c, "details_confirmed_at", None)),
                     "cv_at": _iso(cv.get(c.id)), **st})
    rows.sort(key=lambda r: (-(r["facts_days"] or 99999), -(r["cv_days"] or 99999)))
    return rows, counts


def freshness(db: Session, *, scope: str = "any", owner_id: int | None = None, search: str = "",
              page: int = 1, limit: int = 25, now: datetime | None = None) -> dict:
    if scope not in ("any", "cv", "facts", "both"):
        raise HTTPException(status_code=400, detail="scope must be any, cv, facts or both")
    rows, counts = _stale(db, owner_id=owner_id, search=search, now=now)
    keep = {"any": lambda r: True, "cv": lambda r: r["cv_stale"], "facts": lambda r: r["facts_stale"],
            "both": lambda r: r["cv_stale"] and r["facts_stale"]}[scope]
    rows = [r for r in rows if keep(r)]
    limit = max(1, min(int(limit or 25), FRESH_PAGE_MAX))
    page = max(1, int(page or 1))
    return {"rows": rows[(page - 1) * limit: page * limit],
            "meta": {"total": len(rows), "page": page, "limit": limit, "counts": counts,
                     "cv_stale_days": CV_STALE_DAYS, "facts_stale_days": FACTS_STALE_DAYS}}


def confirm_details(db: Session, candidate_id: int, user, *, notice_period: str | None = None,
                    current_ctc: float | None = None, expected_ctc: float | None = None,
                    city: str | None = None, preferred_locations: str | None = None,
                    note: str | None = None) -> Candidate:
    """TA called and checked: stamp the facts as confirmed and write what changed."""
    c = db.get(Candidate, candidate_id)
    if c is None:
        raise HTTPException(status_code=404, detail="Candidate not found")
    from decimal import Decimal
    changed = []
    for col, val in (("notice_period", notice_period), ("city", city), ("preferred_locations", preferred_locations)):
        if val is not None and str(val).strip() and str(val).strip() != (getattr(c, col) or ""):
            setattr(c, col, str(val).strip()[:500])
            changed.append(col.replace("_", " "))
    for col, val in (("current_ctc", current_ctc), ("expected_ctc", expected_ctc)):
        if val is not None and val > 0:
            rupees = Decimal(str(val * 100000 if val < 1000 else val))
            if c.__dict__.get(col) != rupees:
                setattr(c, col, rupees)
                changed.append(col.replace("_", " ").replace("ctc", "CTC"))
    c.details_confirmed_at, c.details_confirmed_by = _now(), getattr(user, "id", None)
    text = "Details confirmed on a call" + (f" — updated {', '.join(changed)}" if changed else " — nothing changed")
    if note and note.strip():
        text += f". {note.strip()}"
    try:
        with db.begin_nested():
            db.add(CandidateOutreach(candidate_id=c.id, channel="Call", note=text[:4000],
                                     outcome="Details confirmed", user_id=getattr(user, "id", None)))
    except Exception:  # noqa: BLE001
        log.warning("confirm note failed", exc_info=True)
    return c


def run_freshness_digest(db: Session, now: datetime | None = None) -> dict:
    """Weekly (deduped per owner + ISO week): tell each owner how many of their
    candidates need a call."""
    from services.notify import notify_user
    rows, counts = _stale(db, now=now)
    by_owner: dict[int, int] = defaultdict(int)
    for r in rows:
        if r["owner_id"]:
            by_owner[int(r["owner_id"])] += 1
    week = (now or _now()).isocalendar()
    told = 0
    for uid, n in by_owner.items():
        try:
            with db.begin_nested():
                notify_user(db, uid, f"{n} of your candidates need a quick call",
                            f"CV older than {CV_STALE_DAYS // 30} months, or notice / CTC not confirmed for "
                            f"{FACTS_STALE_DAYS} days. Confirm them so the pool stays usable.",
                            "/admin/?view=crm&p=talent-pool&tab=fresh", event="talent_pool.freshness",
                            dedupe_key=f"freshness:{uid}:{week[0]}w{week[1]}")
            told += 1
        except Exception:  # noqa: BLE001
            continue
    db.commit()
    return {"owners": told, "stale": counts["any"]}


# ------------------------------------------------------------------ duplicates

def duplicates(db: Session, *, limit: int = 50) -> dict:
    """Groups of records that look like one person."""
    rows = db.execute(select(Candidate.id, Candidate.first_name, Candidate.last_name, Candidate.email,
                             Candidate.phone, Candidate.city, Candidate.experience_years, Candidate.created_at,
                             Candidate.cv_url)).all()
    by_phone: dict[str, list] = defaultdict(list)
    by_name: dict[tuple, list] = defaultdict(list)
    for r in rows:
        pk = phone_key(r.phone)
        if pk:
            by_phone[pk].append(r)
        nk = name_key(r.first_name, r.last_name)
        if nk and r.city:
            by_name[(nk, r.city.strip().lower())].append(r)
    groups, seen = [], set()
    for key, members in list(by_phone.items()):
        if len(members) > 1:
            ids = tuple(sorted(m.id for m in members))
            seen.add(ids)
            groups.append(("phone", key, members))
    for key, members in by_name.items():
        if len(members) > 1:
            ids = tuple(sorted(m.id for m in members))
            if ids not in seen and not any(set(ids) <= set(s) for s in seen):
                groups.append(("name_city", key, members))
    all_ids = [m.id for _, _, ms in groups for m in ms]
    apps = defaultdict(int)
    if all_ids:
        for cid, n in db.execute(select(CandidateProfile.candidate_id, func.count())
                                 .where(CandidateProfile.candidate_id.in_(all_ids))
                                 .group_by(CandidateProfile.candidate_id)).all():
            apps[cid] = int(n)
    out = []
    for why, key, members in groups:
        ms = sorted(members, key=lambda m: (-apps[m.id], m.created_at or datetime.min, m.id))
        out.append({"key": f"{why}:{key if isinstance(key, str) else '|'.join(key)}",
                    "why": "Same phone number" if why == "phone" else "Same name in the same city",
                    "strength": "strong" if why == "phone" else "possible",
                    "members": [{"candidate_id": m.id, "name": " ".join(x for x in (m.first_name, m.last_name) if x),
                                 "email": _real_email(m.email), "phone": m.phone, "city": m.city,
                                 "experience_years": float(m.experience_years) if m.experience_years is not None else None,
                                 "added_at": _iso(m.created_at), "applications": apps[m.id],
                                 "has_cv": bool(m.cv_url)} for m in ms]})
    out.sort(key=lambda g: (g["strength"] != "strong", -len(g["members"])))
    return {"groups": out[:limit], "meta": {"total": len(out),
                                            "strong": sum(1 for g in out if g["strength"] == "strong")}}


def _plain(v):
    from decimal import Decimal
    if hasattr(v, "isoformat"):
        return v.isoformat()
    if isinstance(v, Decimal):
        return float(v)
    if hasattr(v, "value"):
        return v.value
    return v


def _fk_columns():
    from models.base import Base
    for table in Base.metadata.sorted_tables:
        for col in table.columns:
            for fk in col.foreign_keys:
                if fk.column.table.name == "candidates" and fk.column.name == "id":
                    yield table, col


def _unique_sets(table, col) -> list[list[str]]:
    sets = []
    for c in table.constraints:
        if isinstance(c, sa.UniqueConstraint) and col.name in [x.name for x in c.columns]:
            sets.append([x.name for x in c.columns])
    for ix in table.indexes:
        if ix.unique and col.name in [x.name for x in ix.columns]:
            sets.append([x.name for x in ix.columns])
    if col.unique:
        sets.append([col.name])
    return sets


def merge(db: Session, keep_id: int, drop_id: int, user, reason: str | None = None) -> dict:
    if keep_id == drop_id:
        raise HTTPException(status_code=400, detail="Pick two different records")
    keep, drop = db.get(Candidate, keep_id), db.get(Candidate, drop_id)
    if keep is None or drop is None:
        raise HTTPException(status_code=404, detail="Candidate not found")
    if len((reason or "").strip()) < MIN_MERGE_REASON:
        raise HTTPException(status_code=400, detail="Say why they are the same person (5 characters or more)")
    both = set(db.execute(select(CandidateProfile.opportunity_id).where(CandidateProfile.candidate_id == keep_id)).scalars()) & \
        set(db.execute(select(CandidateProfile.opportunity_id).where(CandidateProfile.candidate_id == drop_id)).scalars())
    if both:
        from models import Opportunity
        codes = ", ".join(str(x) for x in db.execute(select(Opportunity.opp_id).where(Opportunity.id.in_(both))).scalars())
        raise HTTPException(status_code=409, detail=f"Both records applied to the same opportunity ({codes}) — "
                                                    "close one of those candidacies first")
    snapshot = {c.name: _plain(getattr(drop, c.key, None)) for c in Candidate.__table__.columns}
    filled = []
    for c in Candidate.__table__.columns:
        if c.name in ("id", "email", "created_at", "updated_at") or c.name.startswith("pool_"):
            continue
        attr = c.key
        kv, dv = getattr(keep, attr, None), getattr(drop, attr, None)
        if (kv is None or kv == "") and dv not in (None, ""):
            setattr(keep, attr, dv)
            filled.append(c.name)
    db.flush()
    moved = {}
    for table, col in _fk_columns():
        try:
            with db.begin_nested():
                for uset in _unique_sets(table, col):
                    others = [n for n in uset if n != col.name]
                    if not others:
                        if db.execute(select(func.count()).select_from(table).where(table.c[col.name] == keep_id)).scalar():
                            db.execute(sa.delete(table).where(table.c[col.name] == drop_id))
                        continue
                    kept_vals = select(*[table.c[o] for o in others]).where(table.c[col.name] == keep_id)
                    db.execute(sa.delete(table).where(table.c[col.name] == drop_id,
                                                      sa.tuple_(*[table.c[o] for o in others]).in_(kept_vals)))
                res = db.execute(sa.update(table).where(table.c[col.name] == drop_id).values({col.name: keep_id}))
                if res.rowcount:
                    moved[table.name] = moved.get(table.name, 0) + int(res.rowcount)
        except Exception as exc:  # noqa: BLE001
            log.warning("merge: could not move %s.%s: %s", table.name, col.name, exc)
            raise HTTPException(status_code=409, detail=f"Could not move the {table.name.replace('_', ' ')} "
                                                        f"of the duplicate: {exc}") from exc
    db.expire_all()
    db.execute(sa.delete(Candidate.__table__).where(Candidate.__table__.c.id == drop_id))
    db.add(CandidateMerge(kept_candidate_id=keep_id, dropped_candidate_id=drop_id, dropped_snapshot=snapshot,
                          moved=moved, reason=(reason or "").strip()[:500], merged_by=getattr(user, "id", None),
                          merged_by_name=getattr(user, "full_name", None) or getattr(user, "username", None)))
    try:
        with db.begin_nested():
            db.add(CandidateOutreach(candidate_id=keep_id, channel="Other",
                                     note=f"Merged duplicate record #{drop_id} ({snapshot.get('first_name') or ''} "
                                          f"{snapshot.get('last_name') or ''}, {snapshot.get('email') or 'no email'}) "
                                          f"into this one. {reason.strip()}"[:4000],
                                     outcome="Duplicate merged", user_id=getattr(user, "id", None)))
    except Exception:  # noqa: BLE001
        pass
    try:
        from services.talent_pool import refresh_index
        refresh_index(db, [keep_id])
    except Exception:  # noqa: BLE001
        pass
    return {"kept": keep_id, "dropped": drop_id, "moved": moved, "filled": filled}
