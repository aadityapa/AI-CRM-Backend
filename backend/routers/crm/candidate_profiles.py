"""Candidate profiles (candidate x opportunity): pipeline, evaluations, offers, activity log.

Pipeline transitions are validated server-side in services/candidate_profiles.py
(transition map + per-stage role authority). Reads: any CRM role.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timezone

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from crm_deps import CurrentUser, PageParams, staff_crm_role, gated_create, get_crm_db, page_params, role_required, gated_write, gated_write_action, screener_or
from routers.crm.candidates import _reject_impossible_ctc
from models import (
    AiInterviewLink, Candidate, CandidateProfile, CandidateProfileActivityLog, Customer,
    CustomerStatus,
    InterviewEvent, OfferHistory, OfferStatus, Opportunity, PipelineStatus, Requirement,
    Resume,
)
from pydantic import BaseModel, Field

from schemas.candidate_profiles import (
    OfferCreate, OfferUpdate, ProfileCreate, ProfileStatusTransitionIn, ProfileUpdate,
    SkillEvaluationItem,
)
from schemas.common import envelope
from services.action_permissions import screens_as_rmg
from services.candidate_profiles import (
    allowed_next_statuses_for_user, applied_candidates_link,
    REJECTED_BUCKET, user_may_transition_from, backfill_profile_commercials, compute_hike_percent, enrich_profiles_list,
    get_profile_or_404, interview_event_to_dict, interview_events_for_profile,
    offer_to_dict, perform_transition, profile_detail, profile_to_dict,
    ta_decision as apply_ta_decision, send_for_screening, l1_verdict_recorded,
    upsert_skill_evaluations, visible_statuses_for,
    customer_slots_text, fmt_slot_ist, latest_customer_slots, stamp_technical_submission,
    apply_round_verdict,
)
from services.panel_interviews import link_round_to_employee, notify_panel_member
from services.candidate_status import (
    GROUPS, archive_clause, archive_reasons, catalogue as candidate_status_catalogue, parse_phases, parse_status_keys,
    phase_access_clause, phase_counts, profile_ids_in_phase, profile_ids_with_status,
)
from services.stage_access import allowed_stages as stages_for_login
from services.candidates import candidate_search_clause
from services.crm_common import log_activity, paginate
from services import hr_offer
from services.interview_rounds import (
    NOT_HELD_STATUSES, WRITE_ROLES as INTERVIEW_ROUND_WRITE_ROLES, ensure_may_write_round, get_round_or_404,
    options as interview_round_options_data, round_label, validate_round,
)

router = APIRouter(prefix="/api/candidate-profiles", tags=["CRM: Candidate Profiles"])
logger = logging.getLogger("karnex.crm.candidate_profiles")

create_roles = gated_write("profiles", "TA", "Sales", "RMG")
#: GM (custom role) applies from Suggested Candidates / the Talent Pool through
#: the screening approval (24 Nov 2026).
create_profiles_gate = screener_or(gated_create("profiles", "TA", "Sales", "RMG"))
evaluation_roles = gated_write("profiles", "RMG", "TA", "Sales")
#: Roles that may record an offer — on the Offers tab or alongside the status
#: change that requires one.
OFFER_WRITE_ROLES = ("Sales", "Sales_Head", "HR")
offer_roles = gated_write("profiles", *OFFER_WRITE_ROLES)
rmg_roles = gated_write_action("profile.rmg_screening", "profiles")
#: Archive / Restore (5 Oct 2026): RMG / GM and the Sales family.
#: TA joined 6 Oct 2026 — but a TA-only login archives CLOSED candidacies only
#: (rejected / withdrawn, any stage), see `archive_closed_only`.
archive_gate = screener_or(gated_write("profiles", "RMG", "Sales", "Sales_Head", "TA"))
#: Hold / release a candidacy — anyone who works the candidate (16 Oct 2026).
hold_gate = screener_or(gated_write("profiles", "TA", "RMG", "Sales", "Sales_Head", "HR"))


def archive_closed_only(db: Session, user) -> bool:
    """True for a login whose Archive is limited to closed candidacies: holds TA
    and none of RMG / Sales / Sales Head / Admin / CEO, and does not screen as RMG
    (a GM keeps the any-stage Archive)."""
    roles = set(getattr(user, "roles", None) or ())
    if getattr(user, "is_admin", False) or "TA" not in roles:
        return False
    if roles & {"RMG", "Sales", "Sales_Head"}:
        return False
    from services.action_permissions import screens_as_rmg
    try:
        return not screens_as_rmg(db, user)
    except Exception:
        return True
#: Internal candidate → Sales, skipping L1 / L2 (RMG Desk, 25 Sep 2026).
fast_track_gate = gated_write_action("profile.fast_track_internal", "profiles")
#: Interview feedback is recorded by RMG (Admin/CEO are implicit in role_required).
interview_round_roles = gated_write("profiles", *INTERVIEW_ROUND_WRITE_ROLES)


def _ta_recipients(db: Session, profile) -> list[int]:
    """The TAs who work this candidate (`services.candidate_profiles.ta_user_ids`)."""
    from services.candidate_profiles import ta_user_ids
    return ta_user_ids(db, profile)


def _notify_ta(db: Session, profile, title: str, message: str, event: str, user) -> None:
    """Tell the TAs who work this candidate (`_ta_recipients`; else every TA).
    Best-effort — a notification must never cost the action that triggered it."""
    from services.notify import notify_role, notify_user
    link = applied_candidates_link(db, profile)
    try:
        with db.begin_nested():
            recipients = [uid for uid in _ta_recipients(db, profile) if uid != getattr(user, "id", None)]
            if recipients:
                for uid in recipients:
                    notify_user(db, uid, title, message, link, event=event, actor=user,
                                related_type="candidate", related_id=profile.candidate_id)
            elif not profile.ta_owner_id:
                notify_role(db, "TA", title, message, link, exclude_user_id=getattr(user, "id", None),
                            event=event, actor=user,
                            related_type="candidate", related_id=profile.candidate_id)
    except Exception:
        logger.warning("TA notification %s failed for profile %s", event, profile.id, exc_info=True)


def _candidate_name(db: Session, profile) -> str:
    candidate = db.get(Candidate, profile.candidate_id)
    return (" ".join(x for x in (getattr(candidate, "first_name", None),
                                  getattr(candidate, "last_name", None)) if x)
            or f"Candidate #{profile.candidate_id}")


def _status_val(status) -> str:
    return status.value if hasattr(status, "value") else str(status)



#: Multi-level sort: ?sort=customer:asc,pipeline_status:desc,expected_ctc:desc
#: Keys map to a SQL expression; anything not listed here cannot be ordered on
#: (the computed columns — CTC-slab budget, latest interview — have no column).
#: Latest AI L1 score for a profile, as a correlated scalar subquery.
#:
#: The score lives on ai_interview_links, one row per session, so it cannot be
#: a plain column reference — a profile can have several sessions and only the
#: most recent one is the answer. Ordering matches services.candidate_profiles
#: .latest_ai_interviews(): completed first, then newest, so a finished
#: interview always outranks a later-scheduled one that has not happened.
#:
#: This exists because the directory sorts by score by default. Without it the
#: sort key was silently dropped by _parse_sort and the table claimed an order
#: it did not have.
_LATEST_AI_SCORE = (
    select(AiInterviewLink.overall_score_percent)
    .where(AiInterviewLink.profile_id == CandidateProfile.id)
    .order_by(
        AiInterviewLink.completed_at.desc().nullslast(),
        AiInterviewLink.id.desc(),
    )
    .limit(1)
    .correlate(CandidateProfile)
    .scalar_subquery()
)

#: The ATS score the list shows — the latest resume on any of the profile's
#: opportunity's requirements (same rule as enrich_profiles_list), as a
#: correlated scalar so it can sort and filter server-side (25 Sep 2026).
_LATEST_ATS_SCORE = (
    select(Resume.ats_score)
    .join(Requirement, Requirement.id == Resume.requirement_id)
    .where(Requirement.opportunity_id == CandidateProfile.opportunity_id,
           Resume.candidate_id == CandidateProfile.candidate_id)
    .order_by(Resume.id.desc())
    .limit(1)
    .correlate(CandidateProfile)
    .scalar_subquery()
)

#: The moment anything last happened to the candidacy (29 Sep 2026, user ask:
#: "latest change first on top"). Every stage move, screening call, round
#: verdict and note writes an activity row, so its newest timestamp IS the
#: latest change; a profile with no row yet falls back to its own updated_at.
_LAST_ACTIVITY = sa.func.coalesce(
    select(sa.func.max(CandidateProfileActivityLog.timestamp))
    .where(CandidateProfileActivityLog.profile_id == CandidateProfile.id)
    .correlate(CandidateProfile)
    .scalar_subquery(),
    CandidateProfile.updated_at,
    CandidateProfile.created_at,
)

_SORTABLE = {
    "last_activity": (_LAST_ACTIVITY,),
    "candidate_name": (Candidate.first_name, Candidate.last_name),
    "email": (Candidate.email,),
    "experience_years": (Candidate.experience_years,),
    "notice_period": (Candidate.notice_period,),
    "ai_interview": (_LATEST_AI_SCORE,),
    "ats_score": (_LATEST_ATS_SCORE,),
    "opportunity": (Opportunity.title,),
    "customer": (Customer.name,),
    "pipeline_status": (CandidateProfile.pipeline_status,),
    "current_ctc": (CandidateProfile.current_ctc,),
    "expected_ctc": (CandidateProfile.expected_ctc,),
    "hike_percent": (CandidateProfile.hike_percent,),
    "ctc_approval_amount": (CandidateProfile.ctc_approval_amount,),
    "customer_submission_date": (CandidateProfile.customer_submission_date,),
    "customer_onboarding_date": (CandidateProfile.customer_onboarding_date,),
    "karnex_onboarding_date": (CandidateProfile.karnex_onboarding_date,),
    "ta_owner_name": (CandidateProfile.ta_owner_name,),
    "applied_on": (CandidateProfile.applied_on,),
    "created_at": (CandidateProfile.created_at,),
}
#: Sort keys needing a join, so it is added once and only when used.
_SORT_NEEDS_CANDIDATE = {"candidate_name", "email", "experience_years", "notice_period"}
_SORT_NEEDS_OPPORTUNITY = {"opportunity", "customer"}
MAX_SORT_LEVELS = 4


def _parse_sort(raw: str | None) -> list[tuple[str, bool]]:
    """"customer:asc,expected_ctc:desc" -> [("customer", False), ("expected_ctc", True)].

    Unknown keys are ignored rather than rejected: a saved layout referencing a
    column that has since been removed should degrade, not 400.
    """
    out: list[tuple[str, bool]] = []
    seen: set[str] = set()
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        key, _, direction = part.partition(":")
        key = key.strip()
        if key in _SORTABLE and key not in seen:
            seen.add(key)
            out.append((key, direction.strip().lower() == "desc"))
        if len(out) >= MAX_SORT_LEVELS:
            break
    return out


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------

def _id_csv(raw, field: str) -> list[int]:
    try:
        return [int(x) for x in str(raw).split(",") if x.strip()]
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{field} must be an id or a comma-separated list of ids")


def _not_hidden_clause():
    """Profiles the directory lists: not hidden — EXCEPT a joiner (21 Oct 2026,
    user report "two joined, the Joined chip shows one"). Closing a deal as Won
    hides its candidate profiles (`opportunities._set_profiles_hidden`), and the
    person who joined was hidden with them; a joining is a fact, so it always
    stays on the directory."""
    return sa.or_(CandidateProfile.is_hidden.is_(False),
                  CandidateProfile.pipeline_status == PipelineStatus.JOINED)


def _apply_bucket(stmt, bucket: str | None):
    """`?bucket=` on the directory + its export: `active` (in pipeline),
    `joined` and `rejected` (closed) leave out what is in Archive; `archive`
    lists only it (archived by hand, or parked by its deal's hold —
    `archive_clause`).

    ⚠️ 13 Oct 2026 (user report): a JOINED candidate is no longer "in
    pipeline" — the candidacy is finished, the person works for the customer.
    `active` now leaves Joined out and `joined` lists only them (the Joined
    chip); before, a new joiner sat at the top of every recruiter's live list."""
    if not bucket:
        return stmt
    bucket = bucket.strip().lower()
    rejected_enums = [PipelineStatus(v) for v in sorted(REJECTED_BUCKET)]
    if bucket == "archive":
        return stmt.where(archive_clause())
    if bucket == "rejected":
        stmt = stmt.where(CandidateProfile.pipeline_status.in_(rejected_enums))
    elif bucket == "joined":
        stmt = stmt.where(CandidateProfile.pipeline_status == PipelineStatus.JOINED)
    elif bucket == "active":
        stmt = stmt.where(CandidateProfile.pipeline_status.not_in(
            [*rejected_enums, PipelineStatus.JOINED]))
    else:
        raise HTTPException(status_code=400,
                            detail="bucket must be 'active', 'joined', 'rejected' or 'archive'")
    return stmt.where(sa.not_(archive_clause()))


def _narrow_by_status(db: Session, stmt, status_key: str | None, phase: str | None = None):
    """Apply the `?status_key=` (derived candidate status) and `?phase=` (the
    stage it sits in — Sourcing … Onboarding, Closed) filters, both CSV.

    Runs AFTER every other filter and the visibility scope, and BEFORE
    ordering/pagination, so the page, the count and the sort stay exact.
    """
    try:
        keys = parse_status_keys(status_key) if (status_key or "").strip() else []
        phases = parse_phases(phase)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if keys:
        ids = profile_ids_with_status(db, stmt, keys)
        stmt = stmt.where(CandidateProfile.id.in_(ids)) if ids else stmt.where(sa.false())
    if phases:
        ids = profile_ids_in_phase(db, stmt, phases)
        stmt = stmt.where(CandidateProfile.id.in_(ids)) if ids else stmt.where(sa.false())
    return stmt


def _narrow_to_stages(db: Session, stmt, user: CurrentUser):
    """Role-wise candidate stages (13 Oct 2026, Access Control ▸ Roles): a
    login sees only the candidates in the stages its roles carry — Sales from
    Sales Screening on by default (`services/stage_access`). Applied to the
    filtered query BEFORE the bucket, the stage chips' counts and pagination,
    so every number on the page agrees with the rows."""
    clause = phase_access_clause(db, stmt, stages_for_login(db, user))
    return stmt if clause is None else stmt.where(clause)


def _readable_profile(db: Session, profile_id: int, user: CurrentUser):
    """get_profile_or_404 + the Hiring Manager scope (404 outside their positions)."""
    from services import hiring_managers
    profile = get_profile_or_404(db, profile_id)
    hiring_managers.ensure_profile(db, user, profile)
    return profile


def _narrow_to_hm(db: Session, stmt, user: CurrentUser):
    """A Hiring Manager lists only the candidates of the positions they are on
    (22 Oct 2026, services/hiring_managers)."""
    from services import hiring_managers
    return stmt.where(hiring_managers.profile_clause(db, user)) if hiring_managers.hm_scoped(user, db) else stmt


@router.get("")
def list_profiles(pp: PageParams = Depends(page_params),
                  pipeline_status: str | None = None,
                  #: The derived candidate status (services/candidate_status.py), CSV.
                  status_key: str | None = None,
                  #: The stage it sits in (services/candidate_status.STAGES keys), CSV.
                  phase: str | None = None,
                  #: Adds `meta.phase_counts` — the Candidate Profiles stage strip.
                  with_phase_counts: bool = False,
                  opportunity_id: str | None = None,
                  candidate_id: int | None = None,
                  ta_owner_id: str | None = None,
                  customer_id: int | None = None,
                  bucket: str | None = None,
                  source: str | None = None,
                  include_hidden: bool = False,
                  sort: str | None = None,
                  # Per-column header filters (Aug 2026) — every one narrows the
                  # SERVER query, so they cover the whole dataset, not the page.
                  ai_min: float | None = None,
                  ai_max: float | None = None,
                  ats_min: float | None = None,
                  ats_max: float | None = None,
                  exp_min: float | None = None,
                  exp_max: float | None = None,
                  notice: str | None = None,
                  applied_from: date | None = None,
                  applied_to: date | None = None,
                  submitted_by: str | None = None,
                  #: Each row carries the moves THIS login may make (`allowed_next_statuses`)
                  #: and the pending terms (`offer`) — the opportunity's Applicants tab acts
                  #: from the list (8 Oct 2026, user ask), exactly like the profile page.
                  with_actions: bool = False,
                  db: Session = Depends(get_crm_db),
                  user: CurrentUser = Depends(staff_crm_role)):
    stmt = select(CandidateProfile)
    joined_candidate = False
    if pp.search:
        # Search candidate name / email / phone without N+1 (join once for the filter).
        # Full-name aware: "anand kumar" matches first_name + last_name together.
        stmt = stmt.join(Candidate, Candidate.id == CandidateProfile.candidate_id)
        joined_candidate = True
        stmt = stmt.where(candidate_search_clause(pp.search))
    # Candidate-column filters share ONE join with search.
    if exp_min is not None or exp_max is not None or (notice and notice.strip()):
        if not joined_candidate:
            stmt = stmt.join(Candidate, Candidate.id == CandidateProfile.candidate_id)
            joined_candidate = True
        if exp_min is not None:
            stmt = stmt.where(Candidate.experience_years >= exp_min)
        if exp_max is not None:
            stmt = stmt.where(Candidate.experience_years <= exp_max)
        if notice and notice.strip():
            stmt = stmt.where(Candidate.notice_period.ilike(f"%{notice.strip()}%"))
    if ai_min is not None:
        stmt = stmt.where(_LATEST_AI_SCORE >= ai_min)
    if ai_max is not None:
        stmt = stmt.where(_LATEST_AI_SCORE <= ai_max)
    if ats_min is not None:
        stmt = stmt.where(_LATEST_ATS_SCORE >= ats_min)
    if ats_max is not None:
        stmt = stmt.where(_LATEST_ATS_SCORE <= ats_max)
    if applied_from is not None:
        stmt = stmt.where(sa.func.date(sa.func.coalesce(CandidateProfile.applied_on, CandidateProfile.created_at)) >= applied_from)
    if applied_to is not None:
        stmt = stmt.where(sa.func.date(sa.func.coalesce(CandidateProfile.applied_on, CandidateProfile.created_at)) <= applied_to)
    if submitted_by and submitted_by.strip():
        stmt = stmt.where(CandidateProfile.created_by_name.ilike(f"%{submitted_by.strip()}%"))
    if pipeline_status:
        # Accepts one status or a comma-separated set, so a reviewer can watch
        # several stages at once ("everything waiting on me") rather than
        # paging through them one at a time.
        valid = {m.value for m in PipelineStatus}
        wanted = [s.strip() for s in pipeline_status.split(",") if s.strip()]
        unknown = [s for s in wanted if s not in valid]
        if unknown:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown pipeline_status {', '.join(repr(u) for u in unknown)}. "
                       f"Valid values: {', '.join(sorted(valid))}",
            )
        if wanted:
            stmt = stmt.where(
                CandidateProfile.pipeline_status.in_([PipelineStatus(s) for s in wanted])
            )
    if opportunity_id is not None and str(opportunity_id).strip():
        # One id or a comma-separated set (Aug 2026) — the profiles directory
        # lets a recruiter watch several roles at once.
        try:
            opp_ids = [int(x) for x in str(opportunity_id).split(",") if x.strip()]
        except ValueError:
            raise HTTPException(status_code=400, detail="opportunity_id must be an id or a comma-separated list of ids")
        if opp_ids:
            stmt = stmt.where(CandidateProfile.opportunity_id.in_(opp_ids))
    if candidate_id is not None:
        stmt = stmt.where(CandidateProfile.candidate_id == candidate_id)
    if ta_owner_id is not None and str(ta_owner_id).strip():
        # "Show only the applicants I submitted" — one id or a CSV (merged accounts).
        stmt = stmt.where(CandidateProfile.ta_owner_id.in_(_id_csv(ta_owner_id, "ta_owner_id")))
    if customer_id is not None:
        stmt = stmt.where(CandidateProfile.opportunity_id.in_(
            select(Opportunity.id).where(Opportunity.customer_id == customer_id)))
    if source:
        # e.g. ?source=zoho_import to show only imported rows.
        stmt = stmt.where(CandidateProfile.source == source.strip())
    if not include_hidden:
        # is_hidden is NOT NULL with a false default, so this never drops rows
        # that predate the column.
        stmt = stmt.where(_not_hidden_clause())
    stmt = _narrow_to_stages(db, stmt, user)
    stmt = _narrow_to_hm(db, stmt, user)
    # The stage strip counts every stage, Closed included, whatever the bucket.
    pre_bucket = stmt
    stmt = _apply_bucket(stmt, bucket)

    # Scope the list to the stages a role actually owns. Sales previously saw
    # every profile from Sourcing onward, including candidates still being
    # screened by TA and RMG — so the list was mostly other people's in-progress
    # work and the genuinely actionable rows were buried.
    visible = visible_statuses_for(user)
    if visible is not None:
        stmt = stmt.where(
            CandidateProfile.pipeline_status.in_([PipelineStatus(v) for v in sorted(visible)])
        )
    # The stage strip's counts (29 Sep 2026): every other filter applies, the
    # stage itself does not — each chip says what clicking it would list.
    counts = None
    if with_phase_counts:
        cstmt = pre_bucket
        if visible is not None:
            cstmt = cstmt.where(
                CandidateProfile.pipeline_status.in_([PipelineStatus(v) for v in sorted(visible)]))
        cstmt = _narrow_by_status(db, cstmt, status_key, None)
        # Stage chips count what is NOT archived; "archive" counts the rest.
        counts = phase_counts(db, cstmt.where(sa.not_(archive_clause())))
        counts["archive"] = db.execute(
            cstmt.where(archive_clause()).with_only_columns(sa.func.count(CandidateProfile.id))
            .order_by(None)).scalar() or 0
    stmt = _narrow_by_status(db, stmt, status_key, phase)
    # ---- ordering -------------------------------------------------------
    levels = _parse_sort(sort)
    if levels:
        keys = {k for k, _ in levels}
        # Join only what the chosen sort keys actually need. `search` may have
        # joined Candidate already, so guard against joining it twice.
        if keys & _SORT_NEEDS_CANDIDATE and not joined_candidate:
            stmt = stmt.outerjoin(Candidate, Candidate.id == CandidateProfile.candidate_id)
        if keys & _SORT_NEEDS_OPPORTUNITY:
            stmt = stmt.outerjoin(Opportunity, Opportunity.id == CandidateProfile.opportunity_id)
            if "customer" in keys:
                stmt = stmt.outerjoin(Customer, Customer.id == Opportunity.customer_id)
        clauses = []
        for key, desc in levels:
            for col in _SORTABLE[key]:
                clauses.append(col.desc().nullslast() if desc else col.asc().nullslast())
        # Stable tiebreak so pagination never repeats or drops a row.
        stmt = stmt.order_by(*clauses, CandidateProfile.id.desc())
    else:
        stmt = stmt.order_by(
            CandidateProfile.id.asc() if pp.sort_dir == "asc" else CandidateProfile.id.desc()
        )
    items, meta = paginate(db, stmt, pp.page, pp.limit)
    if counts is not None:
        meta = {**meta, "phase_counts": counts}
    rows = enrich_profiles_list(db, items)
    reasons = archive_reasons(db, [r.get("id") for r in rows])
    from services.candidate_profiles import holds_for
    held = holds_for(db, [r.get("id") for r in rows])
    for r in rows:
        r["archived"] = reasons.get(r.get("id"))   # "manual" | "hold" | None
        r["hold"] = held.get(r.get("id"))
    if with_actions and items:
        from services.work_desk import pending_offers
        offers = pending_offers(db, [p.id for p in items])
        by_id = {p.id: p for p in items}
        for r in rows:
            p = by_id.get(r.get("id"))
            if p is None:
                continue
            r["allowed_next_statuses"] = allowed_next_statuses_for_user(p.pipeline_status, user, p, db)
            r["offer"] = offers.get(p.id)
    return envelope(data=rows, meta=meta)


# NOTE (route order): these literal routes MUST stay above GET /{profile_id},
# or FastAPI binds profile_id="ta-owners"/"export"/"status-options" and 404s them.

@router.get("/status-options")
def candidate_status_options(user: CurrentUser = Depends(staff_crm_role)):
    """The candidate-status catalogue (groups + statuses in flow order) — the
    ONE vocabulary behind every Status column, badge, filter and export."""
    return envelope(candidate_status_catalogue())


@router.get("/customers")
def profile_customer_options(db: Session = Depends(get_crm_db),
                             user: CurrentUser = Depends(staff_crm_role)):
    """Customers that have at least one profile — the directory's Customer filter."""
    rows = db.execute(
        select(Customer.id, Customer.name)
        .where(Customer.status == CustomerStatus.ACTIVE,          # 22 Oct 2026: active only
               Customer.id.in_(
            select(Opportunity.customer_id).join(
                CandidateProfile, CandidateProfile.opportunity_id == Opportunity.id)))
        .order_by(Customer.name)
    ).all()
    return envelope([{"id": r[0], "name": r[1]} for r in rows])


@router.get("/ta-owners")
def ta_owner_options(db: Session = Depends(get_crm_db),
                     user: CurrentUser = Depends(staff_crm_role)):
    """Distinct TA owners for the profiles-list filter dropdown (Aug 2026).

    Sourced from the profiles themselves rather than /api/users (admin-only),
    so any CRM role can populate the filter.
    """
    rows = db.execute(
        select(CandidateProfile.ta_owner_id, CandidateProfile.ta_owner_name)
        .where(CandidateProfile.ta_owner_id.isnot(None))
        .distinct()
    ).all()
    # Merged by NAME (11 Sep 2026, user report of duplicates): the same
    # recruiter can own two user accounts (re-created login, import stamp),
    # so one entry carries every id as a CSV and the filter matches all.
    by_name: dict[str, dict] = {}
    for uid, name in rows:
        label = (name or "").strip() or f"user:{uid}"
        entry = by_name.setdefault(label.lower(), {"ids": set(), "name": label})
        entry["ids"].add(uid)
    return envelope(data=sorted(
        ({"id": ",".join(str(i) for i in sorted(e["ids"])), "name": e["name"]} for e in by_name.values()),
        key=lambda r: r["name"].lower(),
    ))


_EXPORT_COLUMNS: list[tuple[str, str]] = [
    ("candidate_name", "Candidate"), ("email", "Email"), ("phone", "Phone"),
    ("opportunity_opp_id", "Opportunity"), ("opportunity_title", "Role"),
    # The derived candidate status — the same words the Status column shows.
    ("stage_label", "Stage"), ("status_label", "Status"), ("status_group", "Status Group"),
    ("ai_overall_score_percent", "AI Score %"), ("ai_result", "AI Result"), ("ats_score", "ATS Score"),
    ("experience_years", "Exp (yrs)"), ("notice_period", "Notice"),
    ("current_ctc", "Current CTC"), ("expected_ctc", "Expected CTC"),
    ("approved_ctc", "Approved CTC"), ("ta_owner_name", "TA Owner"),
    ("created_by_name", "Submitted By"), ("applied_on", "Applied On"),
]
_EXPORT_FORMATS = ("csv", "tsv", "json", "xml", "html", "xlsx", "pdf")


@router.get("/export")
def export_profiles(format: str = "csv",
                    pipeline_status: str | None = None,
                    status_key: str | None = None,
                    phase: str | None = None,
                    opportunity_id: str | None = None,
                    ta_owner_id: str | None = None,
                    customer_id: int | None = None,
                    bucket: str | None = None,
                    search: str | None = None,
                    ai_min: float | None = None,
                    ai_max: float | None = None,
                    ats_min: float | None = None,
                    ats_max: float | None = None,
                    exp_min: float | None = None,
                    exp_max: float | None = None,
                    notice: str | None = None,
                    applied_from: date | None = None,
                    applied_to: date | None = None,
                    submitted_by: str | None = None,
                    db: Session = Depends(get_crm_db),
                    user: CurrentUser = Depends(staff_crm_role)):
    """Export the (filtered) profiles list — CSV/TSV/JSON/XML/HTML/XLSX/PDF.

    Mirrors list_profiles' filters; capped at 5000 rows so an unfiltered export
    of a huge dataset cannot exhaust memory. Same role-visibility scoping as
    the list, so nobody exports rows they cannot see.
    """
    from fastapi import Response

    fmt = (format or "csv").strip().lower()
    if fmt not in _EXPORT_FORMATS:
        raise HTTPException(status_code=400,
                            detail=f"format must be one of: {', '.join(_EXPORT_FORMATS)}")

    stmt = select(CandidateProfile)
    joined_candidate = False
    if search and search.strip():
        stmt = stmt.join(Candidate, Candidate.id == CandidateProfile.candidate_id)
        joined_candidate = True
        stmt = stmt.where(candidate_search_clause(search.strip()))
    if exp_min is not None or exp_max is not None or (notice and notice.strip()):
        if not joined_candidate:
            stmt = stmt.join(Candidate, Candidate.id == CandidateProfile.candidate_id)
            joined_candidate = True
        if exp_min is not None:
            stmt = stmt.where(Candidate.experience_years >= exp_min)
        if exp_max is not None:
            stmt = stmt.where(Candidate.experience_years <= exp_max)
        if notice and notice.strip():
            stmt = stmt.where(Candidate.notice_period.ilike(f"%{notice.strip()}%"))
    if ai_min is not None:
        stmt = stmt.where(_LATEST_AI_SCORE >= ai_min)
    if ai_max is not None:
        stmt = stmt.where(_LATEST_AI_SCORE <= ai_max)
    if ats_min is not None:
        stmt = stmt.where(_LATEST_ATS_SCORE >= ats_min)
    if ats_max is not None:
        stmt = stmt.where(_LATEST_ATS_SCORE <= ats_max)
    if applied_from is not None:
        stmt = stmt.where(sa.func.date(sa.func.coalesce(CandidateProfile.applied_on, CandidateProfile.created_at)) >= applied_from)
    if applied_to is not None:
        stmt = stmt.where(sa.func.date(sa.func.coalesce(CandidateProfile.applied_on, CandidateProfile.created_at)) <= applied_to)
    if submitted_by and submitted_by.strip():
        stmt = stmt.where(CandidateProfile.created_by_name.ilike(f"%{submitted_by.strip()}%"))
    if pipeline_status:
        valid = {m.value for m in PipelineStatus}
        wanted = [s.strip() for s in pipeline_status.split(",") if s.strip() and s.strip() in valid]
        if wanted:
            stmt = stmt.where(CandidateProfile.pipeline_status.in_([PipelineStatus(s) for s in wanted]))
    if opportunity_id is not None and str(opportunity_id).strip():
        try:
            opp_ids = [int(x) for x in str(opportunity_id).split(",") if x.strip()]
        except ValueError:
            raise HTTPException(status_code=400, detail="opportunity_id must be an id or a comma-separated list of ids")
        if opp_ids:
            stmt = stmt.where(CandidateProfile.opportunity_id.in_(opp_ids))
    if ta_owner_id is not None and str(ta_owner_id).strip():
        stmt = stmt.where(CandidateProfile.ta_owner_id.in_(_id_csv(ta_owner_id, "ta_owner_id")))
    if customer_id is not None:
        stmt = stmt.where(CandidateProfile.opportunity_id.in_(
            select(Opportunity.id).where(Opportunity.customer_id == customer_id)))
    stmt = stmt.where(_not_hidden_clause())
    stmt = _narrow_to_stages(db, stmt, user)
    stmt = _narrow_to_hm(db, stmt, user)
    stmt = _apply_bucket(stmt, bucket)
    visible = visible_statuses_for(user)
    if visible is not None:
        stmt = stmt.where(
            CandidateProfile.pipeline_status.in_([PipelineStatus(v) for v in sorted(visible)]))
    stmt = _narrow_by_status(db, stmt, status_key, phase)
    stmt = stmt.order_by(CandidateProfile.id.desc()).limit(5000)

    items = db.execute(stmt).scalars().all()
    data = enrich_profiles_list(db, items)
    group_labels = dict(GROUPS)
    for row in data:
        status = row.get("candidate_status") or {}
        row["stage_label"] = (status.get("stage") or {}).get("label")
        row["status_label"] = status.get("label")
        row["status_group"] = group_labels.get(status.get("group") or "")
    rows = [[("" if r.get(k) is None else r.get(k)) for k, _ in _EXPORT_COLUMNS] for r in data]
    headers = [label for _, label in _EXPORT_COLUMNS]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M")
    fname = f"candidate_profiles_{stamp}.{fmt}"
    disp = {"Content-Disposition": f'attachment; filename="{fname}"'}

    if fmt in ("csv", "tsv"):
        import csv as _csv
        import io as _io
        buf = _io.StringIO()
        w = _csv.writer(buf, delimiter="," if fmt == "csv" else "\t")
        w.writerow(headers)
        w.writerows(rows)
        media = "text/csv" if fmt == "csv" else "text/tab-separated-values"
        return Response(buf.getvalue(), media_type=media, headers=disp)

    if fmt == "json":
        import json as _json
        payload = [dict(zip([k for k, _ in _EXPORT_COLUMNS], row)) for row in rows]
        return Response(_json.dumps(payload, indent=2, default=str),
                        media_type="application/json", headers=disp)

    if fmt == "xml":
        from xml.sax.saxutils import escape as _esc
        parts = ['<?xml version="1.0" encoding="UTF-8"?>', "<candidate_profiles>"]
        for row in rows:
            parts.append("  <profile>")
            for (key, _), value in zip(_EXPORT_COLUMNS, row):
                parts.append(f"    <{key}>{_esc(str(value))}</{key}>")
            parts.append("  </profile>")
        parts.append("</candidate_profiles>")
        return Response("\n".join(parts), media_type="application/xml", headers=disp)

    if fmt == "html":
        from xml.sax.saxutils import escape as _esc
        head = "".join(f"<th>{_esc(h)}</th>" for h in headers)
        body = "".join(
            "<tr>" + "".join(f"<td>{_esc(str(v))}</td>" for v in row) + "</tr>" for row in rows)
        html = (
            "<!DOCTYPE html><html><head><meta charset='utf-8'>"
            "<title>Candidate Profiles</title>"
            "<style>body{font-family:Segoe UI,Arial,sans-serif;margin:24px}"
            "h1{font-size:18px}table{border-collapse:collapse;width:100%;font-size:12px}"
            "th,td{border:1px solid #cbd5e1;padding:6px 8px;text-align:left}"
            "th{background:#f1f5f9}tr:nth-child(even){background:#f8fafc}</style></head>"
            f"<body><h1>Candidate Profiles ({len(rows)})</h1>"
            f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></body></html>"
        )
        return Response(html, media_type="text/html", headers=disp)

    if fmt == "xlsx":
        import io as _io
        from openpyxl import Workbook
        from openpyxl.styles import Font
        wb = Workbook()
        ws = wb.active
        ws.title = "Candidate Profiles"
        ws.append(headers)
        for c in ws[1]:
            c.font = Font(bold=True)
        for row in rows:
            ws.append([str(v) if not isinstance(v, (int, float)) else v for v in row])
        buf = _io.BytesIO()
        wb.save(buf)
        return Response(
            buf.getvalue(),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers=disp)

    # pdf — landscape table, trimmed to the columns that fit a page.
    import io as _io
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet
    pdf_cols = [0, 3, 4, 5, 6, 8, 10, 15, 17]  # the columns that fit landscape A4
    p_headers = [headers[i] for i in pdf_cols]
    p_rows = [[str(row[i])[:40] for i in pdf_cols] for row in rows]
    buf = _io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4),
                            leftMargin=10 * mm, rightMargin=10 * mm,
                            topMargin=12 * mm, bottomMargin=12 * mm)
    styles = getSampleStyleSheet()
    tbl = Table([p_headers] + p_rows, repeatRows=1)
    tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e40af")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTSIZE", (0, 0), (-1, -1), 7),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fafc")]),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))
    doc.build([Paragraph(f"Candidate Profiles ({len(rows)})", styles["Heading2"]),
               Spacer(1, 4 * mm), tbl])
    return Response(buf.getvalue(), media_type="application/pdf", headers=disp)


@router.post("")
def create_profile(payload: ProfileCreate,
                   db: Session = Depends(get_crm_db),
                   user: CurrentUser = Depends(create_profiles_gate)):
    profile, missing = create_profile_core(db, payload, user)
    db.commit()
    db.refresh(profile)
    msg = "Candidate profile created"
    if missing:
        msg += f" — please add the {' and '.join(missing)}"
    return envelope(data=profile_to_dict(profile), message=msg)


def create_profile_core(db: Session, payload: ProfileCreate, user: CurrentUser,
                        *, resume_version=None) -> tuple[CandidateProfile, list[str]]:
    """Apply a candidate to an opportunity — every rule of the Apply button, no
    commit. Shared by `POST /api/candidate-profiles` and the multi-apply of
    the resume library (9 Oct 2026), so the two can never disagree.
    `resume_version` (a `CandidateResume`) is the resume TA chose for this
    position: the application's resume row is built from it and the ATS scores
    THAT version. Raises HTTPException exactly as the route does."""
    if not db.get(Candidate, payload.candidate_id):
        raise HTTPException(status_code=404, detail="Candidate not found")
    if not db.get(Opportunity, payload.opportunity_id):
        raise HTTPException(status_code=404, detail="Opportunity not found")
    # A recruiter-only TA puts candidates forward on SOURCING deals only
    # (29 Sep 2026, user report): a deal still waiting for the Sales Head or
    # RMG, parked or closed has nothing to apply to yet.
    from services.requirements import recruiter_only, sourcing_opportunity_clause
    if recruiter_only(user) and not db.execute(
            select(Opportunity.id).where(Opportunity.id == payload.opportunity_id,
                                         sourcing_opportunity_clause())).first():
        raise HTTPException(
            status_code=400,
            detail="This opportunity is not open for sourcing yet — it is waiting for "
                   "Sales Head / RMG approval, on hold or closed. Apply once it is in sourcing.")
    duplicate = db.execute(
        select(CandidateProfile).where(
            CandidateProfile.candidate_id == payload.candidate_id,
            CandidateProfile.opportunity_id == payload.opportunity_id)
    ).scalars().first()
    if duplicate:
        # Structured 409 (user decision, 25 Aug 2026): another TA hitting this
        # must see WHO already applied the candidate and get a link — a bare
        # "already exists" left them re-typing the same person repeatedly.
        cand = db.get(Candidate, payload.candidate_id)
        cname = " ".join(p for p in (getattr(cand, "first_name", None),
                                     getattr(cand, "last_name", None)) if p)
        raise HTTPException(status_code=409, detail={
            "message": (f"{cname or 'This candidate'} was already applied to this opportunity"
                        + (f" by {duplicate.ta_owner_name}" if duplicate.ta_owner_name else "")
                        + "."),
            "duplicate_profile": {
                "profile_id": duplicate.id,
                "candidate_name": cname,
                "applied_by": duplicate.ta_owner_name,
                "applied_on": duplicate.applied_on.isoformat() if duplicate.applied_on else None,
                "pipeline_status": getattr(duplicate.pipeline_status, "value",
                                           duplicate.pipeline_status),
            },
        })
    values = payload.model_dump(exclude_unset=True)
    values.pop("commercial_approved", None)
    notes = (values.pop("notes", None) or "").strip()
    from services.internal_candidates import clean_type
    values["candidate_type"] = clean_type(values.pop("candidate_type", None))
    _reject_impossible_ctc(values)
    profile = CandidateProfile(**values)
    if payload.commercial_approved is not None:
        profile.commercial_approved = payload.commercial_approved
    profile.hike_percent = compute_hike_percent(payload.current_ctc, payload.expected_ctc)
    # Attribute the application to the TA acting now, so the Applicants list and
    # the TA dashboard can show "who added this candidate". Imports set
    # ta_owner_id explicitly, so we only stamp when it isn't already set.
    if profile.ta_owner_id is None:
        profile.ta_owner_id = user.id
        profile.ta_owner_name = user.full_name or user.username
    if getattr(profile, "applied_on", None) is None:
        profile.applied_on = datetime.now(timezone.utc)
    if getattr(profile, "source", None) is None:
        profile.source = "app"
    # RMG screening gate: an RMG (or Admin / a GM) creating the profile IS the
    # screening — shortlisted on the spot. Anyone else's profile waits at
    # Sourcing until TA sends it for Technical Screening (28 Sep 2026).
    from services.candidate_profiles import RMG_SCREENING_SHORTLISTED, rmg_gate_enabled
    if rmg_gate_enabled() and screens_as_rmg(db, user):
        profile.rmg_screening_status = RMG_SCREENING_SHORTLISTED
        profile.rmg_screening_by = user.id
        profile.rmg_screening_at = datetime.now(timezone.utc)
        stamp_technical_submission(profile)
    db.add(profile)
    db.flush()
    log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                 "CREATED",
                 f"Candidate profile created (status Sourcing) by {user.full_name or user.username}")
    if resume_version is not None:
        from services.candidate_resumes import attach_version_to_profile
        attach_version_to_profile(db, profile, resume_version, user)
    # ATS runs by itself, as on an upload (28 Sep 2026) — best-effort, never
    # fails the apply (`services/resumes.auto_score_profile`).
    from services.resumes import auto_score_profile
    auto_score_profile(db, profile, user.id)
    if notes:
        log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                     "NOTE", notes)
    # Candidate Location / Preferred Location blank → remind the TA who added it (29 Sep 2026).
    from services.slot_booking import remind_missing_location
    missing = remind_missing_location(db, profile, user.id)
    return profile, missing


@router.get("/{profile_id}")
def get_profile(profile_id: int,
                db: Session = Depends(get_crm_db),
                user: CurrentUser = Depends(staff_crm_role)):
    profile = _readable_profile(db, profile_id, user)
    # Pre-fill commercials from Candidate (TA) + opportunity CTC slab (Sales) when
    # still empty, so RMG sees them without re-keying. Only touches NULL fields.
    changed = backfill_profile_commercials(db, profile)
    # Self-heal: profiles whose AI L1 RMG / GM SELECTED (18 Nov 2026 — the AI's
    # own "Passed" is only a suggestion and moves nobody) but which are still
    # parked in Technical_Screening — advance them to RMG_Review on open so the
    # L2 / Submit-to-Sales actions appear.
    if _status_val(profile.pipeline_status) == PipelineStatus.TECHNICAL_SCREENING.value:
        from models import AiInterviewLink
        passed = db.execute(
            select(AiInterviewLink.id).where(
                AiInterviewLink.profile_id == profile.id,
                AiInterviewLink.hr_decision == "selected",
                AiInterviewLink.voided_at.is_(None),
            ).limit(1)
        ).first()
        if passed:
            profile.pipeline_status = PipelineStatus.RMG_REVIEW
            log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                         "STATUS_CHANGE",
                         "Technical_Screening -> RMG_Review: AI L1 selected by RMG / GM — "
                         "forwarded for RMG review")
            changed = True
    if changed:
        db.commit()
        db.refresh(profile)
    data = profile_detail(db, profile, user)
    # Internal candidate (an existing Karnex employee) + whether the L1/L2
    # fast-track to Sales applies — the button renders from these alone.
    from services.screening_desk import direct_to_sales_block, fast_track_block, internal_employee_for
    internal = internal_employee_for(db, profile)
    data["internal_employee"] = internal
    data["fast_track_block"] = fast_track_block(profile, internal)
    data["direct_to_sales_block"] = direct_to_sales_block(profile)
    # Internal / External (4 Nov 2026): what it is and why (chosen · email · employee).
    from services.internal_candidates import resolve as resolve_type
    try:
        with db.begin_nested():
            data["candidate_kind"] = resolve_type(db, profile)
    except Exception:  # noqa: BLE001 — a lookup failure never blanks the page
        data["candidate_kind"] = None
    # The Hiring Manager's two gates (22 Oct 2026) — None when the deal has no HM.
    from services import hiring_managers
    data["hiring_manager"] = hiring_managers.payload(db, profile)
    # HR's offered CTC (0116) — present for HR / Admin / CEO ONLY; every other
    # login never sees the key, so the tab cannot render for them.
    if hr_offer.may_see(user):
        from services.revenue_report import _user_names
        by = getattr(profile, "hr_offered_by", None)
        data["hr_offer"] = hr_offer.payload(db, profile, _user_names(db, {by}) if by else None)
    return envelope(data=data)


class HrOfferIn(BaseModel):
    """HR's offered CTC — annual RUPEES (the UI converts from Lac)."""
    offered_ctc: float = Field(..., gt=0)
    note: str | None = Field(default=None, max_length=hr_offer.MAX_NOTE)


@router.put("/{profile_id}/hr-offer")
def set_hr_offer(profile_id: int, payload: HrOfferIn,
                 db: Session = Depends(get_crm_db),
                 user: CurrentUser = Depends(role_required("HR"))):
    """Record the CTC HR offers at Pre-Onboarding (30 Sep 2026, user rule).

    HR by role (Admin/CEO implicit) — a template grant never opens this; the
    stage window and the figure are checked in `services.hr_offer.set_offer`.
    """
    profile = get_profile_or_404(db, profile_id)
    hr_offer.set_offer(db, profile, payload.offered_ctc, payload.note, user)
    db.commit()
    db.refresh(profile)
    from services.revenue_report import _user_names
    return envelope(data=hr_offer.payload(db, profile, _user_names(db, {user.id})),
                    message="Offered CTC recorded")


#: The internal, human interview ladder RMG runs with the candidate.
#:
#: L1 here is the MANUAL alternative to the AI L1 (1 Sep 2026, user decision):
#: when RMG decides a machine screen is not the right read on someone, the same
#: rounds run with a person on the call — manual L1, then L2 — before the
#: candidate is submitted to Sales and meets the customer. One spec table so a
#: round can never be half-added (scheduled under one name, logged under
#: another, emailed as a third).
MANUAL_ROUNDS: dict[str, dict[str, str]] = {
    "L1": {
        "kind": "L1_Interview",          # services/interview_rounds.ROUNDS
        "label": "L1",
        "owner_role": "RMG",             # who takes the call / who is told
        "stage": PipelineStatus.RMG_REVIEW.value,   # the round belongs to this stage
        "activity": "L1_FACE_TO_FACE",
        "request_activity": "L1_REQUESTED",
        "template_key": "candidate.l1_manual_invite",
        "requested_event": "candidate.l1_requested",
        "scheduled_event": "candidate.l1_scheduled",
        "invite_event": "candidate.l1_manual_invite",
    },
    "L2": {
        "kind": "L2_F2F",
        "label": "L2",
        "owner_role": "RMG",
        "stage": PipelineStatus.RMG_REVIEW.value,
        "activity": "L2_FACE_TO_FACE",
        "request_activity": "L2_REQUESTED",
        "template_key": "candidate.l2_invite",
        "requested_event": "candidate.l2_requested",
        "scheduled_event": "candidate.l2_scheduled",
        "invite_event": "candidate.l2_invite",
    },
    # HR's own round (2 Sep 2026): after Sales Head approves, TA schedules the
    # HR interview and HR records the verdict, then moves to Pre Onboarding.
    "HR": {
        "kind": "HR_Interview",
        "label": "HR",
        "owner_role": "HR",
        "stage": PipelineStatus.HR_SCREENING.value,
        "activity": "HR_FACE_TO_FACE",
        "request_activity": "HR_REQUESTED",
        "template_key": "candidate.hr_invite",
        "requested_event": "candidate.hr_requested",
        "scheduled_event": "candidate.hr_scheduled",
        "invite_event": "candidate.hr_invite",
    },
}


def manual_round_spec(value: str | None) -> dict[str, str]:
    """Round spec for "L1" / "L2" / "HR". Defaults to L2 — the only round that
    existed before the manual path, so old clients keep working unchanged."""
    spec = MANUAL_ROUNDS.get((value or "L2").strip().upper())
    if spec is None:
        raise HTTPException(status_code=400, detail="round must be 'L1', 'L2' or 'HR'")
    return spec


class L2FaceToFaceIn(BaseModel):
    """Schedules an internal face-to-face round (e.g. a Teams call)."""
    scheduled_at: str | None = Field(default=None, max_length=64)   # free-form date/time
    meeting_link: str | None = Field(default=None, max_length=1024)  # Teams/Meet URL
    note: str | None = Field(default=None, max_length=1000)
    #: Who from RMG takes the call. Blank = derive it (28 Aug 2026): the RMG
    #: scheduling, or — when TA schedules on their behalf — the RMG who asked.
    #: The round card and the candidate's invite both name them.
    interviewer: str | None = Field(default=None, max_length=200)
    #: The panel member as an Employees row (7 Oct 2026) — links the round to
    #: their login, so it shows on THEIR My Interviews page. The name is still
    #: accepted alone (older clients) and matched to the one employee of that name.
    employee_id: int | None = None
    #: "L1" (the manual replacement for the AI round) or "L2". Default keeps
    #: every pre-1-Sep-2026 caller on the L2 behaviour they were written for.
    round: str | None = Field(default="L2", max_length=4)


class RmgScreeningIn(BaseModel):
    """RMG's screening decision on a fresh applicant (25 Aug 2026)."""
    decision: str = Field(pattern="^(Shortlisted|Rejected)$")
    note: str | None = Field(default=None, max_length=1000)


class SkipAiL1In(BaseModel):
    note: str | None = None
    #: Ask TA to arrange a MANUAL L1 straight away (1 Sep 2026, user flow).
    #: False = skip the AI round and review the CV alone before deciding.
    request_manual_l1: bool = True


class SendForScreeningIn(BaseModel):
    profile_ids: list[int] = Field(min_length=1, max_length=200)
    note: str | None = Field(default=None, max_length=1000)


@router.post("/send-for-screening")
def send_many_for_screening(payload: SendForScreeningIn,
                            db: Session = Depends(get_crm_db),
                            user: CurrentUser = Depends(gated_write("profiles", "TA"))):
    """TA sends several applicants for Technical Screening at once (a bulk ZIP
    lands at Sourcing). One summary notice to everyone who may screen; each
    refused row says why."""
    profiles = db.execute(select(CandidateProfile).where(
        CandidateProfile.id.in_(set(payload.profile_ids)))).scalars().all()
    sent, refused = send_for_screening(db, list(profiles), user, payload.note)
    db.commit()
    from services.candidate_profiles import SCREENING_SCORE_INLINE
    if len(sent) > SCREENING_SCORE_INLINE:
        from services.resumes import score_profiles_in_background
        score_profiles_in_background([p.id for p in sent], user.id)
    return envelope({"sent": [p.id for p in sent], "refused": refused},
                    message=f"{len(sent)} sent for Technical Screening"
                            + (f", {len(refused)} skipped" if refused else ""))


class HoldIn(BaseModel):
    action: str = Field(pattern="^(hold|release)$")
    side: str | None = Field(default=None, max_length=16)
    reason: str | None = Field(default=None, max_length=1000)


@router.post("/{profile_id}/hold")
def hold_candidate(profile_id: int, payload: HoldIn,
                   db: Session = Depends(get_crm_db),
                   user: CurrentUser = Depends(hold_gate)):
    """Put a candidate on hold with a reason — or release them (16 Oct 2026).
    TA, RMG / GM, Sales and HR may; `side` says whose hold it is (TA · RMG ·
    Sales · Customer · HR). The stage never moves; the status reads
    "On Hold – <side>" until released. The TAs who work the candidate hear."""
    from services.candidate_profiles import set_candidate_hold

    profile = get_profile_or_404(db, profile_id)
    message = set_candidate_hold(db, profile, payload.action, payload.side, payload.reason, user)
    name = _candidate_name(db, profile)
    who = user.full_name or user.username
    if payload.action == "hold":
        _notify_ta(db, profile, f"On hold: {name}",
                   f"{who} put {name} on hold ({payload.side or 'see reason'}): {(payload.reason or '').strip()}",
                   "profile.candidate_held", user)
    else:
        _notify_ta(db, profile, f"Hold released: {name}", f"{who} released the hold on {name}.",
                   "profile.candidate_held", user)
    db.commit()
    return envelope({"profile_id": profile.id}, message=message)


class OpeningEmailManyIn(BaseModel):
    profile_ids: list[int] = Field(min_length=1, max_length=200)
    resend: bool = False


@router.post("/opening-email")
def send_many_opening_emails(payload: OpeningEmailManyIn,
                             db: Session = Depends(get_crm_db),
                             user: CurrentUser = Depends(gated_write("profiles", "TA"))):
    """TA emails several Sourcing applicants about the opening at once (16 Oct
    2026 — the mail is manual only; no upload sends it). Declared before every
    `/{profile_id}/…` POST. Each skipped row says why."""
    from services.opening_interest import send_opening_mails

    profiles = db.execute(select(CandidateProfile).where(
        CandidateProfile.id.in_(set(payload.profile_ids)))).scalars().all()
    sent, skipped = send_opening_mails(db, list(profiles), user, resend=payload.resend)
    db.commit()
    return envelope({"sent": sent, "skipped": skipped},
                    message=f"{len(sent)} opening email(s) sent"
                            + (f", {len(skipped)} skipped" if skipped else ""))


@router.post("/{profile_id}/skip-ai-l1")
def skip_ai_l1(
    profile_id: int,
    payload: SkipAiL1In,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(rmg_roles),
):
    """RMG chooses the MANUAL interview route instead of the AI L1.

    The AI round is optional (user decision, 28 Aug 2026): some candidates are
    known quantities, some roles are better judged face to face, and waiting
    for a machine interview that nobody wants only stalls the pipeline. This
    moves the profile to RMG Review — the same stage a passed AI L1 reaches.

    With `request_manual_l1` (the default, and what the "Go manual" button
    sends) the TA owner is asked in the same breath to arrange a human L1, so
    the candidate never lands in RMG Review with nobody knowing whose move it
    is. The rest of the ladder is unchanged: L1 → L2 → submit to Sales →
    customer rounds.
    """
    from services.candidate_profiles import hand_off_to_rmg_review

    profile = get_profile_or_404(db, profile_id)
    note = (payload.note or "").strip()
    reason = "AI L1 skipped by RMG — manual interview route" + (f" — {note}" if note else "")
    moved = hand_off_to_rmg_review(db, profile, user, reason)
    already_here = moved is None
    cname = _candidate_name(db, profile)

    # Asking for the manual L1 is the same request TA already knows how to
    # answer for an L2 — logged under the round's own activity type so the
    # scheduler can name the RMG who asked, and so "L1 requested" is checkable.
    if payload.request_manual_l1:
        log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                     MANUAL_ROUNDS["L1"]["request_activity"],
                     "RMG requested a MANUAL L1 round instead of the AI interview"
                     + (f" — note: {note}" if note else ""))
        _notify_ta(db, profile, f"Schedule manual L1: {cname}",
                   f"RMG / GM chose a MANUAL L1 for {cname}. Agree a time with the candidate and "
                   "press Schedule L1 on the Applied Candidates row (date/time + meeting link)."
                   + (f" Note: {note}" if note else ""),
                   MANUAL_ROUNDS["L1"]["requested_event"], user)
    else:
        _notify_ta(db, profile, f"AI L1 skipped: {cname}",
                   f"RMG will review {cname} directly" + (f" — {note}" if note else "")
                   + ". No AI interview is needed for this candidate.",
                   "profile.ai_l1_skipped", user)
    db.commit()
    db.refresh(profile)
    if already_here and not payload.request_manual_l1:
        return envelope(data=profile_to_dict(profile),
                        message="This candidate is already with RMG for review")
    return envelope(
        data=profile_to_dict(profile),
        message=("Manual route chosen — TA notified to schedule the L1 interview"
                 if payload.request_manual_l1
                 else "AI L1 skipped — the candidate is now with RMG for review"),
    )


class AiL1DecisionIn(BaseModel):
    """RMG / GM's call on a FINISHED (or parked) AI L1 (7 Oct 2026, user ask)."""
    decision: str = Field(pattern="^(proceed|hold|release|reject)$")
    note: str | None = Field(default=None, max_length=1000)


#: The AI L1 result words that count as a pass — a recruiter's "Selected" override included.
AI_L1_PASSED = ("Passed", "Selected")


def latest_ai_link(db: Session, profile: CandidateProfile) -> AiInterviewLink | None:
    return db.execute(
        select(AiInterviewLink).where(AiInterviewLink.profile_id == profile.id)
        .order_by(AiInterviewLink.created_at.desc(), AiInterviewLink.id.desc())
    ).scalars().first()


@router.post("/{profile_id}/ai-l1-decision")
def ai_l1_decision(
    profile_id: int,
    payload: AiL1DecisionIn,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(rmg_roles),
):
    """What happens AFTER the AI L1 — the screener's call, from the row (7 Oct 2026).

    Reported with screenshots: a candidate whose AI L1 FAILED (or whom a recruiter
    put ON HOLD from the report page) sat at Technical Interview with no button
    for RMG / GM — the ladder only opened for a pass. The AI verdict is advice,
    not the decision:

    * ``proceed`` — the screener overrides the AI (``hr_decision = selected``, the
      AI's own verdict is kept beside it) and the candidate moves to RMG Review,
      where the L2 / Submit to Sales / Reject buttons live. A reason of at least
      5 characters is required when the AI said Failed — it is the only record of
      why a failed interview was overruled.
    * ``hold`` — parks the candidate (``hr_decision = on_hold``); the row reads
      "On Hold" until released or decided.
    * ``release`` — clears the hold; the AI's verdict stands again.
    * ``reject`` (23 Oct 2026, user ask) — ``hr_decision = rejected`` and the
      candidacy CLOSES as RMG Rejected, so TA's row offers Archive / Re-apply
      instead of Reschedule. A reason (≥ 5) is required.

    The manual-L1 and Direct-to-Sales alternatives keep their own routes
    (``skip-ai-l1``, ``direct-to-sales``).
    """
    from services.admin_corrections import close_on_ai_rejection
    from services.candidate_profiles import hand_off_to_rmg_review

    profile = get_profile_or_404(db, profile_id)
    link = latest_ai_link(db, profile)
    if link is None:
        raise HTTPException(status_code=409, detail="This candidate has no AI L1 interview yet.")
    note = (payload.note or "").strip()
    stage = getattr(profile.pipeline_status, "value", profile.pipeline_status)
    ai_said = link.result or "Pending"
    who = user.full_name or user.username
    score = f" at {link.overall_score_percent}%" if link.overall_score_percent is not None else ""

    if payload.decision == "proceed":
        if stage not in (PipelineStatus.SOURCING.value, PipelineStatus.TECHNICAL_SCREENING.value):
            raise HTTPException(status_code=409,
                                detail=f"The candidate is already at {stage.replace('_', ' ')}.")
        if ai_said == "Pending":
            raise HTTPException(status_code=409,
                                detail="The AI L1 has not finished yet — wait for the result, or "
                                       "choose the manual L1 / Direct to Sales instead.")
        if ai_said not in AI_L1_PASSED and len(note) < 5:
            raise HTTPException(status_code=400,
                                detail="Say why the AI result is being overruled (at least 5 characters).")
        if link.hr_decision != "selected":
            link.hr_decision = "selected"
            link.hr_decision_by = who[:255]
            link.hr_decision_at = datetime.now(timezone.utc)
            log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                         "AI_INTERVIEW_DECISION",
                         f"Interview marked Selected by {who} — AI suggested {ai_said}{score}"
                         + (f" — {note}" if note else ""))
        hand_off_to_rmg_review(db, profile, user,
                               f"AI L1 {ai_said.lower()} — RMG / GM decided to proceed"
                               + (f" — {note}" if note else ""))
        db.commit()
        db.refresh(profile)
        return envelope(data=profile_to_dict(profile),
                        message="Proceeding — the candidate is with RMG for review: request the L2 "
                                "or submit to Sales from the row")

    if payload.decision == "reject":
        if stage not in (PipelineStatus.SOURCING.value, PipelineStatus.TECHNICAL_SCREENING.value,
                         PipelineStatus.RMG_REVIEW.value):
            raise HTTPException(status_code=409,
                                detail=f"The candidate is already at {stage.replace('_', ' ')}.")
        if ai_said == "Pending":
            raise HTTPException(status_code=409,
                                detail="The AI L1 has not finished yet — wait for the result.")
        if len(note) < 5:
            raise HTTPException(status_code=400,
                                detail="Say why the candidate is rejected (at least 5 characters).")
        if link.hr_decision != "rejected":
            link.hr_decision = "rejected"
            link.hr_decision_by = who[:255]
            link.hr_decision_at = datetime.now(timezone.utc)
            log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                         "AI_INTERVIEW_DECISION",
                         f"Interview marked Rejected by {who} — AI suggested {ai_said}{score} — {note}")
        close_on_ai_rejection(db, profile, user, note)
        db.commit()
        db.refresh(profile)
        return envelope(data=profile_to_dict(profile),
                        message="Rejected — the candidacy is closed; TA can archive the row")

    wanted = "on_hold" if payload.decision == "hold" else None
    if link.hr_decision != wanted:
        link.hr_decision = wanted
        link.hr_decision_by = who[:255] if wanted else None
        link.hr_decision_at = datetime.now(timezone.utc) if wanted else None
        log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                     "AI_INTERVIEW_DECISION",
                     (f"Interview put On Hold by {who} — AI verdict was {ai_said}{score}"
                      if wanted else
                      f"AI interview hold released by {who} (AI verdict stands: {ai_said}{score})")
                     + (f" — {note}" if note else ""))
    db.commit()
    db.refresh(profile)
    return envelope(data=profile_to_dict(profile),
                    message=("Candidate put on hold — decide later from this row"
                             if wanted else "Hold released — the AI verdict stands"))


class AdminCorrectionIn(BaseModel):
    """Admin / CEO undoing a wrong call (23 Oct 2026, user ask)."""
    target_status: str | None = Field(default=None, max_length=40)
    #: "" / "none" = not sent; else Pending / Shortlisted / Rejected; null = leave it.
    screening: str | None = Field(default=None, max_length=20)
    clear_ai_decision: bool = False
    restore: bool = False
    note: str = Field(min_length=1, max_length=1000)


@router.get("/{profile_id}/admin-correction")
def admin_correction_options(profile_id: int, db: Session = Depends(get_crm_db),
                             user: CurrentUser = Depends(role_required())):
    """Where the candidacy is and the last moves — for the correction dialog."""
    from services.admin_corrections import correction_options
    return envelope(data=correction_options(db, get_profile_or_404(db, profile_id)))


@router.post("/{profile_id}/admin-correction")
def admin_correction(profile_id: int, payload: AdminCorrectionIn,
                     db: Session = Depends(get_crm_db),
                     user: CurrentUser = Depends(role_required())):
    """Admin / CEO only (`role_required()`, never template-widenable): put a
    candidacy on any stage, reset the RMG screening, clear an AI L1 decision or
    restore an archived row — with a reason (≥ 10), logged as ADMIN_CORRECTION.
    A wrong round verdict is corrected on the round itself (Admin may edit every
    round); changing a "No Hire" reopens the candidacy by itself."""
    from services.admin_corrections import admin_correct
    profile = get_profile_or_404(db, profile_id)
    done = admin_correct(db, profile, user, target_status=payload.target_status or None,
                         screening=payload.screening, clear_ai_decision=payload.clear_ai_decision,
                         restore=payload.restore, note=payload.note)
    db.commit()
    db.refresh(profile)
    return envelope(data=profile_to_dict(profile), message="Corrected — " + "; ".join(done))


@router.post("/{profile_id}/rmg-screening")
def rmg_screening_decision(
    profile_id: int,
    payload: RmgScreeningIn,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(rmg_roles),
):
    """RMG clears (or rejects) a TA-applied candidate for the AI L1 interview.

    Shortlisted → the TA owner is notified (bell + email) to proceed: contact
    the candidate, agree an AI L1 slot, send the invitation link. Rejected →
    a note of at least 5 characters is required and the TA is told why.
    Separate from the pipeline: this is the screening gate, not a stage move.
    """
    from services.candidate_profiles import (
        RMG_SCREENING_REJECTED, RMG_SCREENING_SHORTLISTED,
    )

    profile = get_profile_or_404(db, profile_id)
    note = (payload.note or "").strip()
    if payload.decision == RMG_SCREENING_REJECTED and len(note) < 5:
        raise HTTPException(status_code=400,
                            detail="A rejection note of at least 5 characters is required")
    profile.rmg_screening_status = payload.decision
    profile.rmg_screening_note = note or None
    profile.rmg_screening_by = user.id
    profile.rmg_screening_at = datetime.now(timezone.utc)
    stamp_technical_submission(profile)

    candidate = db.get(Candidate, profile.candidate_id)
    cname = " ".join(p for p in (getattr(candidate, "first_name", None),
                                 getattr(candidate, "last_name", None)) if p) or f"#{profile.candidate_id}"
    opp = db.get(Opportunity, profile.opportunity_id)
    opp_label = f"{getattr(opp, 'opp_id', '')} — {getattr(opp, 'title', '')}".strip(" —")
    shortlisted = payload.decision == RMG_SCREENING_SHORTLISTED
    log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                 "RMG_SCREENING",
                 (f"RMG screening: {payload.decision} by {user.full_name or user.username}"
                  + (f" — {note}" if note else "")))

    # Tell the TA who applied this candidate (else every TA). A shortlist is
    # followed by RMG / GM choosing the route (AI or manual L1) — TA's own
    # "schedule" notice comes with that choice, so this one only informs.
    _notify_ta(db, profile,
               f"RMG shortlisted: {cname}" if shortlisted else f"RMG rejected: {cname}",
               (f"{cname} on {opp_label} — cleared at Technical Screening. RMG / GM will choose "
                "the AI or manual L1 next; you will be told which to schedule.")
               if shortlisted else
               (f"{cname} on {opp_label} — rejected at Technical Screening"
                + (f": {note}" if note else "") + "."),
               "profile.rmg_screening_decided", user)
    db.commit()
    db.refresh(profile)
    return envelope(data=profile_to_dict(profile),
                    message=("Candidate shortlisted — now choose the AI or manual L1"
                             if shortlisted else "Candidate rejected at screening — TA notified"))


class TaDecisionIn(BaseModel):
    decision: str = Field(
        pattern="^(screen|hold|release|reject|withdraw|reapply|interested|not_interested)$")
    note: str | None = Field(default=None, max_length=1000)


@router.post("/{profile_id}/ta-decision")
def ta_decision(profile_id: int, payload: TaDecisionIn,
                db: Session = Depends(get_crm_db),
                user: CurrentUser = Depends(gated_write("profiles", "TA"))):
    """TA's buttons on an Applied Candidates row: Technical Screening · Hold ·
    Release · Reject · Self Withdraw · Re-apply (`services/candidate_profiles.ta_decision`)."""
    profile = get_profile_or_404(db, profile_id)
    message = apply_ta_decision(db, profile, payload.decision, payload.note, user)
    db.commit()
    db.refresh(profile)
    return envelope(data=profile_to_dict(profile), message=message)


class OpeningEmailIn(BaseModel):
    resend: bool = False


@router.post("/{profile_id}/opening-email")
def send_opening_email(profile_id: int, payload: OpeningEmailIn,
                       db: Session = Depends(get_crm_db),
                       user: CurrentUser = Depends(gated_write("profiles", "TA"))):
    """Send (or re-send) the "we have an opening — are you interested?" email
    for one candidacy (1 Oct 2026). A bulk upload sends it on its own; this is
    for a single upload, a held duplicate applied later, or after TA corrected
    a wrong address. Closed candidacies and unusable addresses are refused."""
    from services.opening_interest import send_opening_mail

    profile = get_profile_or_404(db, profile_id)
    stage = getattr(profile.pipeline_status, "value", profile.pipeline_status)
    if stage in REJECTED_BUCKET:
        raise HTTPException(status_code=409, detail="This candidacy is closed — re-apply it first.")
    req = db.execute(select(Requirement).where(
        Requirement.opportunity_id == profile.opportunity_id
    ).order_by(Requirement.id.desc()).limit(1)).scalar_one_or_none()
    if req is None:
        raise HTTPException(status_code=409, detail="This opportunity has no position to describe yet.")
    cand = db.get(Candidate, profile.candidate_id)
    res = send_opening_mail(db, profile, cand, req, user, resend=payload.resend)
    if res["status"] == "no_email":
        raise HTTPException(status_code=400,
                            detail="No usable email for this candidate — correct it with Edit, then send.")
    if res["status"] == "already_sent":
        raise HTTPException(status_code=409, detail="The opening email was already sent — use Resend.")
    if res["status"] == "already_interested":
        raise HTTPException(status_code=409, detail="This candidate applied themselves and is already "
                            "interested — no opening email needed. Send them for Technical Screening.")
    if res["status"] == "opted_out":
        raise HTTPException(status_code=409, detail="This candidate asked to leave the talent pool — "
                                                    "no opening emails. Call them instead.")
    if res["status"] != "sent":
        raise HTTPException(status_code=503,
                            detail="The email could not be queued — email may be switched off in Settings.")
    db.commit()
    return envelope(data=res, message=f"Opening email {'re-sent' if payload.resend else 'sent'} to {res['email']}")


class RequestAiL1In(BaseModel):
    note: str | None = Field(default=None, max_length=1000)


@router.post("/{profile_id}/request-ai-l1")
def request_ai_l1(profile_id: int, payload: RequestAiL1In,
                  db: Session = Depends(get_crm_db),
                  user: CurrentUser = Depends(rmg_roles)):
    """RMG / GM choose the AI route after a shortlist (28 Sep 2026, user flow):
    TA is told to schedule the AI L1 and gets the "Schedule AI L1" button.
    The manual route is `skip-ai-l1`. Logged as `AI_L1_REQUESTED` — the status
    reads "AI L1 – Yet to Schedule" until the link exists."""
    from services.candidate_profiles import (
        RMG_SCREENING_SHORTLISTED, TA_DECISION_STAGES, rmg_gate_enabled,
    )
    from services.resumes import AI_L1_REQUESTED

    profile = get_profile_or_404(db, profile_id)
    if rmg_gate_enabled() and profile.rmg_screening_status != RMG_SCREENING_SHORTLISTED:
        raise HTTPException(status_code=409, detail="Shortlist the candidate first.")
    if _status_val(profile.pipeline_status) not in TA_DECISION_STAGES:
        raise HTTPException(status_code=409,
                            detail="The interview route is chosen before the technical interview.")
    if db.execute(select(AiInterviewLink.id).where(AiInterviewLink.profile_id == profile.id)
                  .limit(1)).first() is not None:
        raise HTTPException(status_code=409, detail="An AI interview already exists for this candidate.")
    note = (payload.note or "").strip()
    log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                 AI_L1_REQUESTED, "AI L1 chosen by " + (user.full_name or user.username or "RMG")
                 + (f" — note: {note}" if note else ""))
    cname = _candidate_name(db, profile)
    _notify_ta(db, profile, f"Schedule AI L1: {cname}",
               f"RMG / GM chose the AI L1 interview for {cname}. Agree a time with the candidate "
               "and press Schedule AI L1 on the Applied Candidates row."
               + (f" Note: {note}" if note else ""),
               "profile.ai_l1_requested", user)
    db.commit()
    return envelope(data=profile_to_dict(profile),
                    message="AI L1 chosen — TA notified to schedule it")


@router.get("/{profile_id}/handover-note")
def get_handover_note(profile_id: int,
                      db: Session = Depends(get_crm_db),
                      user: CurrentUser = Depends(rmg_roles)):
    """The default recommendation RMG / GM send to Sales (28 Sep 2026, user
    ask: "the message should come from the interviews"). Built from the
    recorded rounds, the AI L1, the skill evaluation and the candidate's
    facts (`services/handover_note.py`); the dialog lets them edit it."""
    from services.handover_note import handover_note, sales_readiness
    profile = get_profile_or_404(db, profile_id)
    return envelope(data={"note": handover_note(db, profile),
                          # What Sales needs, so RMG / GM verify before submitting (29 Sep 2026).
                          "checks": sales_readiness(db, profile)})


class SalesDetailsIn(BaseModel):
    """Only the fields the Submit-to-Sales checklist can fill (CTCs in Lac)."""
    current_ctc: float | None = Field(default=None, ge=0, le=500)
    expected_ctc: float | None = Field(default=None, ge=0, le=500)
    total_experience_years: float | None = Field(default=None, ge=0, le=60)
    notice_period: str | None = Field(default=None, max_length=60)
    city: str | None = Field(default=None, max_length=120)
    preferred_locations: str | None = Field(default=None, max_length=500)
    phone: str | None = Field(default=None, max_length=32)


@router.patch("/{profile_id}/sales-details")
def patch_sales_details(profile_id: int, payload: SalesDetailsIn,
                        db: Session = Depends(get_crm_db),
                        user: CurrentUser = Depends(rmg_roles)):
    """Fill what Sales needs from the Submit-to-Sales dialog (29 Sep 2026) —
    whoever may take the screening decision, only the whitelisted fields,
    only the keys sent. Returns the refreshed checklist."""
    from services.handover_note import apply_sales_details, sales_readiness
    profile = get_profile_or_404(db, profile_id)
    changed = apply_sales_details(db, profile, payload.model_dump(exclude_unset=True))
    if changed:
        log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                     "SALES_DETAILS", "Filled before submitting to Sales: " + ", ".join(changed))
    db.commit()
    return envelope(data={"changed": changed, "checks": sales_readiness(db, profile)},
                    message="Details saved" if changed else "Nothing changed")


class FastTrackIn(BaseModel):
    note: str = Field(min_length=1, max_length=1000)


@router.post("/{profile_id}/fast-track-to-sales")
def fast_track_to_sales(
    profile_id: int,
    payload: FastTrackIn,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(fast_track_gate),
):
    """Send an INTERNAL candidate straight to Sales for customer screening (25 Sep 2026).

    An existing Karnex employee has already been vetted by us, so RMG / GM may
    skip the L1 and L2 rounds: Sourcing / Technical Screening / RMG Review →
    Sales Screening in one step, reason required. Sales is told as for any
    hand-off, and the TA who applied them is told no interview is needed.
    Rules live in services.screening_desk.fast_track_internal.
    """
    from services.screening_desk import fast_track_internal

    profile = get_profile_or_404(db, profile_id)
    employee = fast_track_internal(db, profile, payload.note, user)
    db.commit()
    db.refresh(profile)
    who = employee.get("employee_code") or employee.get("name") or "internal candidate"
    return envelope(data=profile_to_dict(profile),
                    message=f"Sent to Sales for customer screening ({who}) — L1 and L2 skipped")


class CandidateTypeIn(BaseModel):
    candidate_type: str | None = Field(default=None, max_length=16)


@router.put("/{profile_id}/candidate-type")
def set_candidate_type(
    profile_id: int,
    payload: CandidateTypeIn,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(hold_gate),
):
    """Internal / External (4 Nov 2026). Blank = let the email / employee record
    decide. An internal candidate skips HR Discussion / HR Round after the Sales
    Head's approval and goes straight to Pre-Onboarding."""
    from services.internal_candidates import clean_type, resolve

    profile = get_profile_or_404(db, profile_id)
    before = getattr(profile, "candidate_type", None)
    profile.candidate_type = clean_type(payload.candidate_type)
    if profile.candidate_type != before:
        log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                     "CANDIDATE_TYPE",
                     f"Candidate type: {before or 'auto'} -> {profile.candidate_type or 'auto'}")
    db.commit()
    db.refresh(profile)
    kind = resolve(db, profile)
    return envelope(data={"candidate_type": profile.candidate_type, "candidate_kind": kind},
                    message=f"Marked as an {kind['type'].lower()} candidate")


@router.post("/{profile_id}/direct-to-sales")
def direct_to_sales_route(
    profile_id: int,
    payload: FastTrackIn,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(rmg_roles),
):
    """RMG / GM send a strong match straight to Sales for the customer round,
    skipping the technical L1 / L2 (30 Sep 2026, user ask). Reason mandatory
    (≥ 10 chars); allowed from Sourcing / Technical Screening / RMG Review only.
    Same gate as the screening decision (`profile.rmg_screening`). Rules live in
    services.screening_desk.direct_to_sales."""
    from services.screening_desk import direct_to_sales

    profile = get_profile_or_404(db, profile_id)
    direct_to_sales(db, profile, payload.note, user)
    db.commit()
    db.refresh(profile)
    return envelope(data=profile_to_dict(profile),
                    message="Sent to Sales for the customer round — L1 and L2 skipped")


class ArchiveIn(BaseModel):
    archived: bool = True


@router.post("/{profile_id}/archive")
def archive_applied_candidate(
    profile_id: int,
    payload: ArchiveIn,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(archive_gate),
):
    """RMG / GM / Sales move a candidate to Archive (`archived: false` restores).
    Any stage since 5 Oct 2026; a deal on hold parks its candidates on its own."""
    from services.candidate_profiles import set_applied_archive

    from services.candidate_profiles import REJECTED_BUCKET

    profile = get_profile_or_404(db, profile_id)
    stage = getattr(profile.pipeline_status, "value", profile.pipeline_status)
    rejected = (stage in {getattr(s, "value", s) for s in REJECTED_BUCKET}
                or (profile.rmg_screening_status or "") == "Rejected")
    if archive_closed_only(db, user) and not rejected:
        raise HTTPException(status_code=403,
                            detail="TA can archive only a rejected or withdrawn candidate.")
    changed = set_applied_archive(db, profile, payload.archived, user)
    db.commit()
    return envelope(data={"profile_id": profile.id, "archived": payload.archived, "changed": changed},
                    message=("Moved to Archive" if payload.archived else "Restored to Applied Candidates")
                    if changed else "Nothing to change")


class L2RequestIn(BaseModel):
    note: str | None = Field(default=None, max_length=500)
    #: "L1" (the manual round that replaces the AI screen) or "L2".
    round: str | None = Field(default="L2", max_length=4)


@router.post("/{profile_id}/l2-request")
def request_l2_face_to_face(
    profile_id: int,
    payload: L2RequestIn,
    db: Session = Depends(get_crm_db),
    # RMG asks for L1/L2; HR asks for the HR round (3 Sep 2026). The owner
    # check below keeps each role on the round that is theirs.
    user: CurrentUser = Depends(gated_write("profiles", "RMG", "HR")),
):
    """The round's OWNER asks TA to arrange a human interview round (27 Aug 2026).

    The flow the team actually runs: RMG (or HR, for the HR round) decides a
    round is wanted and TELLS TA — TA coordinates the time with the candidate
    and enters the schedule; the owner is informed once it is set. `round` is
    "L1" for the manual round that stands in for the AI screen, "L2" for the
    round that follows it, or "HR" for HR's own round after Sales Head's
    approval (HR reviews the candidate's details first, then requests)."""
    spec = manual_round_spec(payload.round)
    rl = spec["label"]
    profile = get_profile_or_404(db, profile_id)
    if not getattr(user, "is_admin", False) and spec["owner_role"] not in (user.roles or set()) \
            and not (spec["owner_role"] == "RMG" and screens_as_rmg(db, user)):
        raise HTTPException(status_code=403,
                            detail=f"Only {spec['owner_role']} can request the {rl} round.")
    if _status_val(profile.pipeline_status) != spec["stage"]:
        raise HTTPException(
            status_code=400,
            detail=f"An {rl} round can be requested only while the profile is in "
                   f"{spec['stage'].replace('_', ' ')}")
    # The L2 follows the L1's verdict (28 Sep 2026, user flow): RMG / GM record
    # the L1 feedback first, then decide whether an L2 is needed.
    if spec["kind"] == MANUAL_ROUNDS["L2"]["kind"] and not l1_verdict_recorded(db, profile.id):
        raise HTTPException(status_code=400,
                            detail="Record the L1 feedback first — the L2 is requested after the L1 verdict.")
    owner = spec["owner_role"]
    note = (payload.note or "").strip()
    log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                 spec["request_activity"],
                 f"{owner} requested a face-to-face {rl} round"
                 + (f" — note: {note}" if note else ""))
    cname = _candidate_name(db, profile)
    _notify_ta(db, profile, f"Schedule {rl} round: {cname}",
               f"{owner} wants a face-to-face {rl} with {cname}. Agree a time with the candidate "
               f"and press Schedule {rl} on the Applied Candidates row (date/time + meeting link)."
               + (f" Note: {note}" if note else ""),
               spec["requested_event"], user)
    db.commit()
    return envelope({"requested": True, "round": rl},
                    message=f"TA notified — they will schedule the {rl} with the candidate")


def _derive_l2_interviewer(db: Session, profile, user: CurrentUser,
                           request_activity: str = "L2_REQUESTED",
                           owner_role: str = "RMG") -> str:
    """The panel member taking the call, when the form did not name one.

    The owning role (RMG for L1/L2, HR for the HR round) scheduling it →
    themselves. TA scheduling per a request → whoever asked (latest request
    row for this round), looked up in the legacy users table.
    """
    roles = user.roles or set()
    if owner_role in roles or (owner_role == "RMG" and screens_as_rmg(db, user)):
        return (getattr(user, "full_name", "") or getattr(user, "username", "") or "").strip()[:200]
    try:
        req_row = db.execute(
            select(CandidateProfileActivityLog)
            .where(CandidateProfileActivityLog.profile_id == profile.id,
                   CandidateProfileActivityLog.action_type == request_activity)
            .order_by(CandidateProfileActivityLog.id.desc())
        ).scalars().first()
        if req_row is not None and req_row.user_id:
            from services.requirements import usernames_for
            who = usernames_for(db, [req_row.user_id]).get(req_row.user_id) or {}
            return (who.get("full_name") or who.get("username") or "").strip()[:200]
    except Exception:
        pass
    return ""


@router.post("/{profile_id}/l2-face-to-face")
def schedule_l2_face_to_face(
    profile_id: int,
    payload: L2FaceToFaceIn,
    db: Session = Depends(get_crm_db),
    # HR joins the gate for the HR round (2 Sep 2026); the spec's stage check
    # keeps each role on the round that is actually theirs.
    user: CurrentUser = Depends(gated_write("profiles", "TA", "RMG", "HR")),
):
    """Record an internal face-to-face round (candidate + RMG on a Teams call).

    `round` picks L1 (the manual replacement for the AI screen) or L2. The
    profile stays in RMG_Review while the rounds happen; RMG decides after the
    ladder (submit to Sales / reject). Logs the round, notifies TA to
    coordinate, and best-effort emails the candidate the invite."""
    spec = manual_round_spec(payload.round)
    rl = spec["label"]
    owner = spec["owner_role"]
    profile = get_profile_or_404(db, profile_id)
    # The HR round may also be (re)booked once the profile is already at HR
    # Interviewing (3 Sep 2026) — a reschedule must not be refused.
    allowed_stages = {spec["stage"]}
    if spec["kind"] == "HR_Interview":
        allowed_stages.add(PipelineStatus.HR_INTERVIEWING.value)
    if _status_val(profile.pipeline_status) not in allowed_stages:
        raise HTTPException(
            status_code=400,
            detail=f"The {rl} round can be scheduled only while the profile is in "
                   f"{spec['stage'].replace('_', ' ')}")
    when_raw = (payload.scheduled_at or "").strip()
    # Human, zone-labelled time for every message (14 Sep 2026): the raw
    # datetime-local string ("2026-09-15T11:00") left the candidate — and any
    # mail client's auto-detected event — to guess the zone. It is IST.
    when = _fmt_slot_ist(when_raw) if when_raw else ""
    link = (payload.meeting_link or "").strip()
    note = (payload.note or "").strip()
    # WHO the candidate is meeting. Named explicitly, else derived: the RMG
    # scheduling it, or the RMG who requested it when TA is arranging.
    interviewer = " ".join((payload.interviewer or "").split())[:200]
    if not interviewer:
        interviewer = _derive_l2_interviewer(db, profile, user, spec["request_activity"], owner)

    # Structured event → powers the interview calendar + the .ics invite.
    from datetime import datetime as _dt
    from models import InterviewEvent
    event_dt = None
    if when:
        try:
            # datetime-local "YYYY-MM-DDTHH:MM" is IST — store it as such, not
            # as UTC (2 Sep 2026: rounds showed 5h30 late and missed the calendar).
            from services.interview_rounds import read_as_ist
            event_dt = read_as_ist(_dt.fromisoformat(when_raw))
        except ValueError:
            event_dt = None
    event = InterviewEvent(
        profile_id=profile.id,
        candidate_id=profile.candidate_id,
        kind=spec["kind"],
        scheduled_at=event_dt,
        raw_when=when_raw or None,
        meeting_link=link or None,
        note=note or None,
        interviewer=interviewer or None,
        interview_category="Internal",
        user_role=owner,
        status="Scheduled",
        created_by=user.id,
    )
    # Link the round to the panel member's employee row (7 Oct 2026): the
    # picked id, else the one employee of the typed / derived name. The
    # display name then follows the employee record.
    link_round_to_employee(db, event, payload.employee_id, interviewer)
    interviewer = event.interviewer or interviewer
    db.add(event)
    db.flush()
    notify_panel_member(db, profile, event, user)

    scheduled_by = "TA" if ("TA" in (user.roles or set()) and owner not in (user.roles or set())) else owner
    parts = [f"{rl} face-to-face round scheduled by {scheduled_by}"]
    if interviewer:
        parts.append(f"interviewer: {interviewer}")
    if when:
        parts.append(f"when: {when}")
    if link:
        parts.append(f"meeting: {link}")
    if note:
        parts.append(f"note: {note}")
    log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                 spec["activity"], " — ".join(parts))

    candidate = db.get(Candidate, profile.candidate_id)
    cname = (f"{candidate.first_name} {candidate.last_name or ''}".strip()
             if candidate else f"Candidate #{profile.candidate_id}")
    from services.notify import notify_role, notify_user
    _sched_title = f"{rl} face-to-face scheduled: {cname}"
    _sched_body = " — ".join(parts[1:]) or f"Face-to-face {rl} round scheduled."
    _sched_link = applied_candidates_link(db, profile)
    if scheduled_by == "TA":
        # TA scheduled per the owner's request → inform whoever asked (latest
        # request entry for this round), falling back to the owning role.
        req_row = db.execute(
            select(CandidateProfileActivityLog)
            .where(CandidateProfileActivityLog.profile_id == profile.id,
                   CandidateProfileActivityLog.action_type == spec["request_activity"])
            .order_by(CandidateProfileActivityLog.id.desc())
        ).scalars().first()
        if req_row is not None:
            notify_user(db, req_row.user_id, _sched_title, _sched_body, _sched_link,
                        event=spec["scheduled_event"], actor=user,
                        related_type="candidate", related_id=profile.candidate_id)
        else:
            notify_role(db, owner, _sched_title, _sched_body, _sched_link,
                        exclude_user_id=user.id, event=spec["scheduled_event"], actor=user)
    else:
        # The owner scheduled directly (still allowed) → TA coordinates, as before.
        notify_role(db, "TA", _sched_title, _sched_body, _sched_link,
                    exclude_user_id=user.id, event=spec["scheduled_event"], actor=user)

    # Best-effort email to the candidate with the call details + calendar invite.
    email_sent = False
    if candidate is not None and (candidate.email or "").strip() and "@noemail" not in candidate.email:
        try:
            from services.candidate_comms import (
                build_ics_invite, candidate_template_override, internal_round_invite_message,
                send_candidate_email,
            )
            team = "HR" if owner == "HR" else "engineering"
            # Built-in wording lives in candidate_comms so Settings → Email
            # Drafts can show exactly what goes out (3 Sep 2026).
            l2_subject, body = internal_round_invite_message(
                cname, rl, team, interviewer, when, link, note)
            # Admin-authored draft (Settings → Email Drafts) wins when set.
            l2_subject, body, _ = candidate_template_override(
                db, spec["template_key"], l2_subject, body,
                {"candidate": cname, "round": rl, "team": team,
                 "interviewer": interviewer or "", "when": when or "",
                 "link": link or "", "note": note or ""})
            attachments = None
            if event_dt is not None:
                ics = build_ics_invite(
                    summary=f"{rl} Interview — {cname}",
                    starts_at=event_dt,
                    description=(note or f"{rl} interview round with the "
                                 f"{'HR' if owner == 'HR' else 'engineering'} team."),
                    location=link or "",
                    uid=f"karnex-{rl.lower()}-{profile.id}",
                )
                attachments = [("interview-invite.ics", ics.encode("utf-8"), "text/calendar")]
            res = send_candidate_email(candidate.email, l2_subject, body, actor=user,
                                       attachments=attachments)
            email_sent = bool(res.get("sent"))
            # Inline send (the .ics can't ride the text-only outbox) — record
            # it so the candidate's Emails-tab thread includes the L2 round.
            from services.email_outbox import record_inline_email
            record_inline_email(
                db, to_email=candidate.email, to_name=cname,
                subject=l2_subject, body_text=body,
                event=spec["invite_event"], actor=user,
                related_type="candidate", related_id=profile.candidate_id,
                sent=email_sent, error=None if email_sent else str(res.get("error") or "send_failed"),
            )
        except Exception:
            email_sent = False

    # Outlook calendar invites for the INTERVIEW SIDE (27 Aug 2026): the TA who
    # scheduled, the RMG who requested (or will conduct) and the TA owner each
    # get the .ics by email, so the round lands in their own calendars — not
    # only the in-app Interview Calendar (which reads the InterviewEvent row).
    if event_dt is not None:
        try:
            from services.candidate_comms import build_ics_invite, send_candidate_email
            recipient_ids: set[int] = {user.id}
            req_row = db.execute(
                select(CandidateProfileActivityLog)
                .where(CandidateProfileActivityLog.profile_id == profile.id,
                       CandidateProfileActivityLog.action_type == spec["request_activity"])
                .order_by(CandidateProfileActivityLog.id.desc())
            ).scalars().first()
            if req_row is not None:
                recipient_ids.add(req_row.user_id)
            if profile.ta_owner_id:
                recipient_ids.add(profile.ta_owner_id)
            ics = build_ics_invite(
                f"{rl} face-to-face — {cname}", event_dt,
                description=(note or f"Face-to-face {rl} round with {cname}."),
                location=link or "", uid=f"karnex-{rl.lower()}-{profile.id}")
            staff_body = (
                f"{rl} face-to-face round scheduled with {cname}.\n"
                + (f"When: {when}\n" if when else "")
                + (f"Meeting link: {link}\n" if link else "")
                + (f"\n{note}\n" if note else "")
                + "\nThe calendar invite is attached.\n")
            rows = db.execute(
                sa.text("SELECT id, email FROM registration_data WHERE id IN :ids")
                .bindparams(sa.bindparam("ids", expanding=True)),
                {"ids": list(recipient_ids)},
            ).all()
            for _uid, em in rows:
                if (em or "").strip():
                    send_candidate_email(em, f"{rl} scheduled: {cname}", staff_body, actor=user,
                                         attachments=[("invite.ics", ics.encode(), "text/calendar")])
        except Exception:
            pass  # calendar mail is a convenience; the round is already recorded

    moved = None
    if spec["kind"] == "HR_Interview":
        # Booking the HR round IS the move to HR Interviewing (3 Sep 2026).
        from services.candidate_profiles import advance_on_hr_round_scheduled
        moved = advance_on_hr_round_scheduled(db, profile, user, when)

    db.commit()
    return envelope(
        data={"profile_id": profile.id, "round": rl, "email_sent": email_sent,
              "pipeline_status": _status_val(profile.pipeline_status)},
        message=f"{rl} face-to-face recorded"
                + (" — candidate emailed" if email_sent else "")
                + (f" — status moved to {moved.replace('_', ' ')}" if moved else ""),
    )


#: What HR may change on a profile, and WHEN (2 Sep 2026, user request).
#:
#: HR owns the onboarding paperwork — the confirmed CTCs, the references, the
#: two onboarding dates, the verified experience and the relocation answer —
#: and confirms it with the candidate at Pre Onboarding. Outside that stage
#: the profile is another team's (TA/Sales/RMG), so HR stays read-only; and
#: even inside it HR never touches the approval figure, which is Sales Head's.
HR_EDIT_STATUSES = frozenset({PipelineStatus.HR_SCREENING.value, PipelineStatus.HR_INTERVIEWING.value,
                              PipelineStatus.PREBOARDING.value})
HR_EDITABLE_FIELDS = frozenset({
    "current_ctc", "expected_ctc", "offer_letter_reference", "employee_ref",
    "customer_onboarding_date", "karnex_onboarding_date",
    "total_experience_years", "relocation_applicable", "official_email",
    "department_id", "designation_id",
})
_PROFILE_OWNER_ROLES = {"TA", "Sales", "RMG"}


def enforce_hr_edit_window(profile, user: CurrentUser, updates: dict) -> None:
    """403 when an HR-only user edits outside their window or their fields.

    Only HR-ONLY users are constrained: someone who is also TA/Sales/RMG (or
    Admin/CEO, who never reach here) keeps that role's full rights.
    """
    roles = set(user.roles or ())
    if getattr(user, "is_admin", False) or "HR" not in roles or roles & _PROFILE_OWNER_ROLES:
        return
    stage = _status_val(profile.pipeline_status)
    if stage not in HR_EDIT_STATUSES:
        raise HTTPException(
            status_code=403,
            detail="HR can edit these details once the candidate reaches HR Discussion / Pre-Onboarding "
                   f"(currently {stage.replace('_', ' ')}).")
    outside = sorted(set(updates) - HR_EDITABLE_FIELDS)
    if outside:
        raise HTTPException(
            status_code=403,
            detail=f"HR cannot change: {', '.join(outside)}. "
                   "The approval amount is Sales Head's decision.")


#: The "Onboarding & employee record" block (6 Oct 2026, user rule): filled after the
#: Sales Head approval, at Pre-Onboarding, by HR or Admin / CEO only — it becomes the
#: Employees record at Joined. Relocation lives in Locations and is not part of it.
ONBOARDING_RECORD_FIELDS = frozenset({
    "employee_ref", "offer_letter_reference", "official_email", "total_experience_years",
    "department_id", "designation_id", "karnex_onboarding_date", "customer_onboarding_date",
})
ONBOARDING_RECORD_STAGE = PipelineStatus.PREBOARDING.value


def _same_value(old, new) -> bool:
    if old is None or new is None:
        return old is None and new is None
    try:
        return float(old) == float(new)
    except (TypeError, ValueError):
        pass
    as_text = lambda v: v.isoformat() if hasattr(v, "isoformat") else str(v).strip()  # noqa: E731
    return as_text(old) == as_text(new)


def enforce_onboarding_record_owner(profile, user: CurrentUser, updates: dict) -> None:
    """403 when anyone but HR / Admin / CEO changes the onboarding record, or when
    it is changed outside Pre-Onboarding. A field sent with its stored value is not
    a change (an older client re-posting the form must not fail)."""
    changed = sorted(f for f in ONBOARDING_RECORD_FIELDS & set(updates)
                     if not _same_value(getattr(profile, f, None), updates[f]))
    if not changed:
        return
    if not (getattr(user, "is_admin", False) or "HR" in set(user.roles or ())):
        raise HTTPException(status_code=403,
                            detail="Only HR or Admin / CEO fill the onboarding & employee record.")
    stage = _status_val(profile.pipeline_status)
    if stage != ONBOARDING_RECORD_STAGE:
        raise HTTPException(
            status_code=403,
            detail="The onboarding & employee record is filled at Pre-Onboarding, after the Sales Head "
                   f"approval (currently {stage.replace('_', ' ')}).")


@router.put("/{profile_id}")
def update_profile(profile_id: int, payload: ProfileUpdate,
                   db: Session = Depends(get_crm_db),
                   user: CurrentUser = Depends(gated_write("profiles", "TA", "Sales", "RMG", "HR"))):
    profile = get_profile_or_404(db, profile_id)
    updates = payload.model_dump(exclude_unset=True)
    enforce_hr_edit_window(profile, user, updates)
    enforce_onboarding_record_owner(profile, user, updates)
    # Field-level template enforcement — the API twin of the greyed inputs.
    from services.access_templates import reject_view_only_fields
    reject_view_only_fields(db, user.id, set(user.roles), "profiles", updates, {
        "current_ctc": "current_ctc",
        "expected_ctc": "expected_ctc",
        "ctc_approval_amount": "approved_ctc",
        "commercial_approved": "approved_ctc",
        # Everything in the Workflow block rides ONE field grant, `workflow`
        # (3 Sep 2026) — Admin/CEO decide per template which logins see the
        # block, and a template that hides it must hide every field in it.
        "offer_letter_reference": "workflow",
        "employee_ref": "workflow",
        "customer_onboarding_date": "workflow",
        "karnex_onboarding_date": "workflow",
        "total_experience_years": "workflow",
        "relocation_applicable": "workflow",
        "official_email": "workflow",
        "department_id": "workflow",
        "designation_id": "workflow",
    })
    _reject_impossible_ctc(updates)
    for field, value in updates.items():
        setattr(profile, field, value)
    if "current_ctc" in updates or "expected_ctc" in updates:
        profile.hike_percent = compute_hike_percent(profile.current_ctc, profile.expected_ctc)
    log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                 "UPDATED", f"Profile fields updated: {', '.join(sorted(updates)) or 'none'}")
    db.commit()
    db.refresh(profile)
    return envelope(data=profile_to_dict(profile), message="Candidate profile updated")


@router.delete("/{profile_id}")
def delete_profile(profile_id: int,
                   db: Session = Depends(get_crm_db),
                   user: CurrentUser = Depends(create_roles)):
    from models import AiInterviewLink, Employee, InterviewEvent
    from services.crm_common import commit_or_conflict

    profile = get_profile_or_404(db, profile_id)
    # Cascade AI interview links owned by this profile.
    for link in db.execute(
        select(AiInterviewLink).where(AiInterviewLink.profile_id == profile.id)
    ).scalars().all():
        db.delete(link)
    # Interview rounds (L2 face-to-face, customer interviews) have a NOT NULL
    # profile_id with no DB cascade — delete them or the profile delete fails.
    for ev in db.execute(
        select(InterviewEvent).where(InterviewEvent.profile_id == profile.id)
    ).scalars().all():
        db.delete(ev)
    db.flush()
    for emp in db.execute(
        select(Employee).where(Employee.candidate_profile_id == profile.id)
    ).scalars().all():
        emp.candidate_profile_id = None
    db.delete(profile)
    commit_or_conflict(db, "Cannot delete: candidate profile is still referenced by other records.")
    return envelope(message="Candidate profile deleted")


# ---------------------------------------------------------------------------
# Pipeline status transition
# ---------------------------------------------------------------------------

@router.post("/{profile_id}/status-transition")
def status_transition(profile_id: int, payload: ProfileStatusTransitionIn,
                      db: Session = Depends(get_crm_db),
                      user: CurrentUser = Depends(staff_crm_role)):
    profile = get_profile_or_404(db, profile_id)

    # Moving to Customer Approved requires an offer, so the offer can be
    # supplied with the move. Doing it here rather than making the user visit
    # the Offers tab first keeps both writes in ONE transaction: a rejected
    # transition rolls the offer back, instead of leaving an orphaned offer
    # attached to a profile that never advanced.
    created_offer = None
    if payload.offer is not None:
        if payload.new_status != PipelineStatus.CUSTOMER_APPROVAL.value:
            raise HTTPException(
                status_code=400,
                detail="An offer can only be attached when moving to Customer Approved.",
            )
        _require_offer_authority(user)
        created_offer = OfferHistory(profile_id=profile.id, status=OfferStatus.PENDING,
                                     **payload.offer.model_dump())
        db.add(created_offer)
        db.flush()  # so the entry-requirement check below sees it
        log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                     "OFFER_CREATED",
                     f"Offer #{created_offer.id} created with the status change "
                     f"(CTC {payload.offer.ctc}, offered {payload.offer.offer_date.isoformat()})")

    old_status = perform_transition(db, profile, payload.new_status, payload.comment, user)
    notice_asked = False
    if payload.ask_notice_period and payload.new_status == PipelineStatus.SALES_SCREENING.value:
        notice_asked = _ask_ta_for_notice_period(db, profile, user)
    proposed_kind = None
    if payload.new_status in _CUSTOMER_STAGE_ROUND_KIND:
        proposed_kind = _propose_customer_slots(
            db, profile, payload.new_status, payload.schedule, (payload.comment or "").strip(), user)
    db.commit()
    db.refresh(profile)
    message = f"Status changed: {old_status} -> {payload.new_status}"
    if created_offer is not None:
        message = "Offer recorded and sent to Sales Head for approval"
    elif notice_asked:
        message = "Submitted to Sales — TA asked to collect the notice period"
    elif proposed_kind is not None:
        message = (f"Status changed — TA has been asked to schedule the {round_label(proposed_kind)}"
                   + (" and has the customer's slots" if payload.schedule is not None
                      and payload.schedule.all_slots() else ""))
    return envelope(data=profile_to_dict(profile), message=message)


#: Moving INTO these stages can carry the customer's slots (2 Sep 2026): the
#: stage says which customer round is being lined up next — at Customer
#: Interviewing the L1, after the L1 verdict the L2.
_CUSTOMER_STAGE_ROUND_KIND: dict[str, str] = {
    PipelineStatus.CUSTOMER_INTERVIEW.value: "Customer_Interview",
    PipelineStatus.L1_FEEDBACK.value: "Customer_L2",
    PipelineStatus.L2_FEEDBACK.value: "Customer_L2",
}


#: One formatter / text shape for every slot, shared with the parser that
#: hands the slots back to TA's scheduling form (services/candidate_profiles).
_fmt_slot_ist = fmt_slot_ist


def _propose_customer_slots(db: Session, profile, new_status: str, sched,
                            comment: str, user: CurrentUser) -> str | None:
    """Sales passes the customer's slots to TA — nothing is booked here.

    29 Sep 2026, user flow: Sales moves the candidate to Customer Interviewing
    and MAY add the slots the customer offered; TA asks the candidate which one
    suits, then schedules the round on the Applied Candidates row (Schedule
    Customer L1 / L2) — which invites the candidate and moves the status to
    "Customer L1 – Scheduled". Until then it reads "Yet to Schedule". (Until
    today the first slot was booked outright and the candidate mailed before
    anyone had asked whether they could make it.)

    Logged as `CUSTOMER_SLOTS_PROPOSED` (the slots travel with the profile —
    TA's Schedule form offers them back as one-click picks, `latest_customer_slots`)
    and sent to the TAs who work the candidate (`_ta_recipients`).

    ⚠️ TA is told on EVERY move into a customer-round stage, slots or not
    (29 Sep 2026, user report: Sales moved a candidate to "Customer L2
    Interview" and TA heard nothing) — without slots the notice says the round
    is TA's to book and to agree the time with Sales. Returns the round kind."""
    from services.candidate_profiles import CUSTOMER_SLOTS_PROPOSED, customer_slots_comment
    kind = _CUSTOMER_STAGE_ROUND_KIND[new_status]
    cname = _candidate_name(db, profile)
    if sched is not None and sched.all_slots():
        slots = customer_slots_text(sched)
        log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                     CUSTOMER_SLOTS_PROPOSED, customer_slots_comment(kind, sched, comment))
        body = (f"The customer offered these slots for the {round_label(kind)} with {cname}:\n{slots}\n"
                "Ask the candidate which one suits, then press Schedule on the Applied Candidates row — "
                "the slots are listed in that form; pick one and the candidate is sent the link.")
    else:
        booked = db.execute(
            select(InterviewEvent.id).where(
                InterviewEvent.profile_id == profile.id, InterviewEvent.kind == kind,
                sa.func.coalesce(InterviewEvent.status, "").notin_(NOT_HELD_STATUSES)).limit(1)
        ).first()
        if booked:
            return None  # already booked — nothing for TA to do
        body = (f"Sales moved {cname} on to the {round_label(kind)}. No customer slots were shared yet — "
                "agree the time with Sales and the candidate, then press Schedule on the Applied "
                "Candidates row (it is also on My Tasks ▸ Customer interviews)."
                + (f"\nSales' note: {comment}" if comment else ""))
    _notify_ta(db, profile, f"Schedule {round_label(kind)}: {cname}", body,
               "candidate.customer_slots_proposed", user)
    return kind


def _ask_ta_for_notice_period(db: Session, profile, user: CurrentUser) -> bool:
    """Tell the TA owner (else the TA role) to collect the candidate's notice
    period, now that RMG has cleared them for Sales (2 Sep 2026). Logged on
    the profile so the ask is visible next to the hand-off it rode on.
    Best-effort: the hand-off must never fail because a notification did."""
    try:
        from services.notify import notify_role, notify_user
        candidate = db.get(Candidate, profile.candidate_id)
        cname = (f"{candidate.first_name} {candidate.last_name or ''}".strip()
                 if candidate else f"Candidate #{profile.candidate_id}")
        known = (getattr(candidate, "notice_period", None) or "").strip() if candidate else ""
        log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                     "NOTICE_PERIOD_REQUESTED",
                     "RMG asked TA to collect the candidate's notice period"
                     + (f" (currently on record: {known})" if known else ""))
        title = f"Collect notice period: {cname}"
        body = (f"RMG has submitted {cname} to Sales. Please confirm the candidate's notice "
                "period with them and update it on the candidate record"
                + (f" (currently recorded as '{known}')." if known else " — nothing is on record yet."))
        link = applied_candidates_link(db, profile)
        if profile.ta_owner_id:
            notify_user(db, profile.ta_owner_id, title, body, link,
                        event="candidate.notice_period_requested", actor=user,
                        related_type="candidate", related_id=profile.candidate_id)
        else:
            notify_role(db, "TA", title, body, link, exclude_user_id=user.id,
                        event="candidate.notice_period_requested", actor=user,
                        related_type="candidate", related_id=profile.candidate_id)
        return True
    except Exception:
        return False


def _require_offer_authority(user: CurrentUser) -> None:
    """Attaching an offer needs the same role as creating one on the Offers tab."""
    if getattr(user, "is_admin", False):
        return
    if not (set(getattr(user, "roles", []) or []) & set(OFFER_WRITE_ROLES)):
        raise HTTPException(
            status_code=403,
            detail=f"Recording an offer requires one of: {', '.join(OFFER_WRITE_ROLES)}",
        )


# ---------------------------------------------------------------------------
# Activity log
# ---------------------------------------------------------------------------

@router.get("/{profile_id}/activity-log")
def activity_log(profile_id: int,
                 db: Session = Depends(get_crm_db),
                 user: CurrentUser = Depends(staff_crm_role)):
    _readable_profile(db, profile_id, user)
    rows = db.execute(
        sa.text(
            "SELECT l.id, l.user_id, r.username, l.action_type, l.comment, l.timestamp "
            "FROM candidate_profile_activity_log l "
            "LEFT JOIN registration_data r ON r.id = l.user_id "
            "WHERE l.profile_id = :pid "
            "ORDER BY l.timestamp ASC, l.id ASC"
        ),
        {"pid": profile_id},
    ).mappings().all()
    data = [
        {
            "id": row["id"],
            "user_id": row["user_id"],
            "username": row["username"],
            "action_type": row["action_type"],
            "comment": row["comment"],
            "timestamp": row["timestamp"].isoformat() if row["timestamp"] is not None else None,
        }
        for row in rows
    ]
    return envelope(data=data)


# ---------------------------------------------------------------------------
# Skill evaluations
# ---------------------------------------------------------------------------

@router.post("/{profile_id}/skill-evaluation")
def skill_evaluation(profile_id: int, payload: list[SkillEvaluationItem],
                     db: Session = Depends(get_crm_db),
                     user: CurrentUser = Depends(evaluation_roles)):
    profile = get_profile_or_404(db, profile_id)
    if not payload:
        raise HTTPException(status_code=400, detail="At least one skill evaluation item is required")
    count = upsert_skill_evaluations(db, profile, payload, user)
    db.commit()
    return envelope(data=profile_detail(db, profile, user)["skill_evaluations"],
                    message=f"Skill evaluation saved for {count} skill(s)")


# ---------------------------------------------------------------------------
# The Sales → Sales Head approval gate (2 Sep 2026, user flow)
#
#   customer shortlists  →  Sales submits the RATE + CUSTOMER ONBOARDING DATE
#   →  "Pending Sales Head Approval"  →  Sales Head approves (→ Preboarding,
#   HR notified) / sends the terms back to Sales / rejects.
#
# Both halves existed as pieces (an offer attached to a generic status change;
# a banner for Sales Head) but no one screen offered the step by name, so the
# gate was skipped in practice. These two endpoints ARE the step, and every
# surface that lists a candidate calls them.
# ---------------------------------------------------------------------------

#: Annualisation for the rate units Sales may quote (2 Sep 2026). Hourly uses
#: the CRM's standard billable month — 8 h × 22 working days — over 12 months.
RATE_UNIT_TO_ANNUAL: dict[str, float] = {
    "Hourly": 8 * 22 * 12,   # 2,112 billable hours a year
    "Monthly": 12,
    "Yearly": 1,
}


def annualise_rate(value: float, unit: str) -> float:
    """The annual rupee CTC every downstream calculation reads, from the
    rate as Sales typed it."""
    factor = RATE_UNIT_TO_ANNUAL.get(unit)
    if factor is None:
        raise HTTPException(status_code=400,
                            detail="rate_unit must be Hourly, Monthly or Yearly")
    return round(float(value) * factor, 2)


class SubmitForApprovalIn(BaseModel):
    """Sales' proposal: what the candidate will be paid, and when the customer
    takes them. The offer row and the profile's onboarding date are written
    together, in the transaction that moves the stage.

    The rate is ONE field with a unit (Hourly / Monthly / Yearly, 2 Sep 2026);
    `ctc` — the annualised rupee figure — is derived from it. Older callers
    that send `ctc` alone are still accepted (treated as Yearly)."""
    rate_value: float | None = Field(default=None, gt=0)
    rate_unit: str | None = Field(default=None, pattern="^(Hourly|Monthly|Yearly)$")
    #: Annual CTC in RUPEES. Optional when rate_value/rate_unit are given.
    ctc: float | None = Field(default=None, gt=0)
    customer_onboarding_date: date
    offer_date: date | None = None
    expiry_date: date | None = None
    note: str | None = Field(default=None, max_length=1000)

    def annual_ctc(self) -> float:
        if self.rate_value is not None:
            return annualise_rate(self.rate_value, self.rate_unit or "Yearly")
        if self.ctc is not None:
            return float(self.ctc)
        raise HTTPException(status_code=400, detail="Enter the candidate's rate")


class SalesHeadDecisionIn(BaseModel):
    decision: str = Field(pattern="^(approve|send_back|reject)$")
    comment: str = Field(min_length=5, max_length=1000)
    #: Sales Head may correct the terms while approving — the offer row and
    #: the onboarding date are updated before the move, so what HR receives
    #: is what was signed off, not what was proposed.
    ctc: float | None = Field(default=None, gt=0)
    #: Or the correction in the unit Sales quoted (2 Sep 2026): ₹1,200 hourly
    #: stays ₹1,200 hourly on Sales Head's screen, not "25.34 L".
    rate_value: float | None = Field(default=None, gt=0)
    rate_unit: str | None = Field(default=None, pattern="^(Hourly|Monthly|Yearly)$")
    customer_onboarding_date: date | None = None


def _latest_pending_offer(db: Session, profile) -> OfferHistory | None:
    return db.execute(
        select(OfferHistory)
        .where(OfferHistory.profile_id == profile.id,
               OfferHistory.status == OfferStatus.PENDING)
        .order_by(OfferHistory.id.desc())
    ).scalars().first()


def _approval_submitter_id(db: Session, profile) -> int | None:
    """The Sales user who submitted the terms — the person a decision goes back to."""
    row = db.execute(
        select(CandidateProfileActivityLog)
        .where(CandidateProfileActivityLog.profile_id == profile.id,
               CandidateProfileActivityLog.action_type == "SUBMITTED_FOR_APPROVAL")
        .order_by(CandidateProfileActivityLog.id.desc())
    ).scalars().first()
    return row.user_id if row is not None else None


@router.post("/{profile_id}/submit-for-approval")
def submit_for_approval(profile_id: int, payload: SubmitForApprovalIn,
                        db: Session = Depends(get_crm_db),
                        user: CurrentUser = Depends(offer_roles)):
    """Sales proposes the candidate's rate + customer onboarding date and hands
    the profile to Sales Head. Allowed from Shortlisted (the customer's yes)."""
    profile = get_profile_or_404(db, profile_id)
    here = _status_val(profile.pipeline_status)
    if here != PipelineStatus.SHORTLISTED.value:
        raise HTTPException(
            status_code=400,
            detail=("Submit for approval once the customer has shortlisted the candidate "
                    f"(currently {here.replace('_', ' ')})."))

    offer = _latest_pending_offer(db, profile)
    if offer is None:
        offer = OfferHistory(profile_id=profile.id, status=OfferStatus.PENDING,
                             offer_date=payload.offer_date or date.today())
        db.add(offer)
    elif payload.offer_date is not None:
        offer.offer_date = payload.offer_date
    # A resubmission after "send back" reuses the pending row — one offer, its
    # terms corrected, not a trail of superseded rows the Offers tab must explain.
    annual = payload.annual_ctc()
    offer.ctc = annual
    offer.rate_value = payload.rate_value if payload.rate_value is not None else annual
    offer.rate_unit = payload.rate_unit or "Yearly"
    offer.joining_date = payload.customer_onboarding_date
    if payload.expiry_date is not None:
        offer.expiry_date = payload.expiry_date
    profile.customer_onboarding_date = payload.customer_onboarding_date
    db.flush()

    note = (payload.note or "").strip()
    rate_text = f"₹{float(offer.rate_value):,.0f} {offer.rate_unit.lower()}"
    if offer.rate_unit != "Yearly":
        rate_text += f" (≈ ₹{annual:,.0f} a year)"
    log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                 "SUBMITTED_FOR_APPROVAL",
                 f"Submitted to Sales Head — rate {rate_text}, customer onboarding "
                 f"{payload.customer_onboarding_date.isoformat()}"
                 + (f" — {note}" if note else ""))
    comment = note or "Offer terms submitted for Sales Head approval"
    # perform_transition: Sales owns Shortlisted; the entry requirement (an
    # offer on record) is satisfied by the row flushed above; Sales Head is
    # notified by the stage-arrival route.
    perform_transition(db, profile, PipelineStatus.CUSTOMER_APPROVAL.value, comment, user)
    # Everyone who carried the candidate hears the terms went up (2 Sep 2026):
    # TA, RMG and HR are told, not asked — the decision is Sales Head's.
    try:
        from services.notify import notify_roles
        candidate = db.get(Candidate, profile.candidate_id)
        cname = (f"{candidate.first_name} {candidate.last_name or ''}".strip()
                 if candidate else f"Candidate #{profile.candidate_id}")
        notify_roles(db, ["TA", "RMG", "HR"],
                     f"Submitted for Sales Head approval: {cname}",
                     f"Sales submitted {cname}'s terms — rate {rate_text}, customer onboarding "
                     f"{payload.customer_onboarding_date.isoformat()}. Sales Head will approve "
                     "or send them back.",
                     f"/admin/?view=crm&p=profiles/{profile.id}",
                     exclude_user_id=user.id, actor=user, event="candidate.offer_submitted",
                     related_type="candidate", related_id=profile.candidate_id)
    except Exception:
        pass
    db.commit()
    db.refresh(profile)
    return envelope(data=profile_to_dict(profile),
                    message="Sent to Sales Head for approval — they have been notified")


class HmDecisionIn(BaseModel):
    decision: str = Field(pattern="^(approve|reject)$")
    note: str | None = Field(default=None, max_length=2000)


def _hm_decide(db: Session, profile_id: int, kind: str, payload: HmDecisionIn, user: CurrentUser):
    from services import hiring_managers
    profile = _readable_profile(db, profile_id, user)
    message = hiring_managers.decide(db, profile, kind, payload.decision, payload.note, user)
    db.commit()
    db.refresh(profile)
    data = profile_to_dict(profile)
    data["hiring_manager"] = hiring_managers.payload(db, profile)
    return envelope(data=data, message=message)


# 5 Nov 2026 (user decision): the Hiring Manager's candidate review and final
# sign-off approvals are REMOVED — the routes `/hm-review` and `/hm-signoff` and
# the actions `profile.hm_review` / `profile.hm_signoff` are gone, and no stage
# waits for them (`hiring_managers.HM_CANDIDATE_GATES = False`). The HM still
# confirms the JD (`requirement.hm_approve`).


@router.post("/{profile_id}/sales-head-decision")
def sales_head_decision(profile_id: int, payload: SalesHeadDecisionIn,
                        db: Session = Depends(get_crm_db),
                        user: CurrentUser = Depends(gated_write_action("profile.sales_head_decision", "profiles"))):
    """Sales Head approves the terms (→ HR Discussion), sends them back to Sales
    (→ Shortlisted) or rejects the candidate. The submitting Sales user is told
    either way — a decision nobody hears about is not a decision."""
    profile = get_profile_or_404(db, profile_id)
    if _status_val(profile.pipeline_status) != PipelineStatus.CUSTOMER_APPROVAL.value:
        raise HTTPException(status_code=400,
                            detail="This candidate is not awaiting Sales Head approval")
    offer = _latest_pending_offer(db, profile)
    if payload.decision == "approve":
        if (payload.ctc is not None or payload.rate_value is not None
                or payload.customer_onboarding_date is not None):
            if offer is None:
                raise HTTPException(status_code=400, detail="No pending offer to correct")
            changes = []
            # A correction in the quoted unit wins over a bare annual figure.
            new_unit = payload.rate_unit or offer.rate_unit or "Yearly"
            new_value = payload.rate_value
            if new_value is None and payload.ctc is not None:
                new_unit, new_value = "Yearly", payload.ctc
            if new_value is not None:
                new_annual = annualise_rate(new_value, new_unit)
                if float(offer.ctc or 0) != new_annual or (offer.rate_unit or "Yearly") != new_unit:
                    old_text = (f"₹{float(offer.rate_value or offer.ctc or 0):,.0f} "
                                f"{(offer.rate_unit or 'Yearly').lower()}")
                    changes.append(f"rate {old_text} → ₹{new_value:,.0f} {new_unit.lower()}")
                    offer.ctc = new_annual
                    offer.rate_unit = new_unit
                    offer.rate_value = new_value
            if (payload.customer_onboarding_date is not None
                    and offer.joining_date != payload.customer_onboarding_date):
                changes.append(f"customer onboarding {offer.joining_date} → "
                               f"{payload.customer_onboarding_date}")
                offer.joining_date = payload.customer_onboarding_date
                profile.customer_onboarding_date = payload.customer_onboarding_date
            if changes:
                log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                             "OFFER_CORRECTED", "Sales Head corrected the terms: " + "; ".join(changes))
        # Approval hands the candidate to HR (HR Screening, 2 Sep 2026). Since
        # 3 Sep 2026 HR reviews the details first and asks TA for the round
        # themselves (POST /{id}/hr-round-request) — no automatic request here.
        target = PipelineStatus.HR_SCREENING.value
        title = "Offer approved by Sales Head"
        # An INTERNAL candidate (an existing Karnex employee) skips HR Discussion and
        # the HR round (4 Nov 2026, user decision): straight to Pre-Onboarding, with the
        # onboarding record filled from the Employees tab.
        from services.internal_candidates import is_internal, prefill_onboarding
        internal = is_internal(db, profile)
        if internal:
            target = PipelineStatus.PREBOARDING.value
            title = "Offer approved by Sales Head — internal employee, onboarding next"
            filled = prefill_onboarding(db, profile)
            if filled:
                log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                             "ONBOARDING_PREFILLED",
                             "Internal employee — onboarding details taken from the Employees "
                             "record: " + ", ".join(f.replace("_", " ") for f in filled))
    elif payload.decision == "send_back":
        target = PipelineStatus.SHORTLISTED.value
        title = "Offer sent back — redo the terms"
        # Read by candidate_status (29 Sep 2026): the profile reads "Terms Sent
        # Back" until Sales resubmits, not a fresh "Customer Shortlisted".
        from services.candidate_status import TERMS_SENT_BACK
        log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                     TERMS_SENT_BACK, f"Sales Head sent the terms back: {payload.comment.strip()}")
    else:
        target = PipelineStatus.CUSTOMER_REJECTED.value
        title = "Candidate rejected by Sales Head"

    perform_transition(db, profile, target, payload.comment, user)

    # Tell the Sales person who submitted (fall back to the whole Sales role).
    try:
        from services.notify import notify_role, notify_user
        candidate = db.get(Candidate, profile.candidate_id)
        cname = (f"{candidate.first_name} {candidate.last_name or ''}".strip()
                 if candidate else f"Candidate #{profile.candidate_id}")
        link = f"/admin/?view=crm&p=profiles/{profile.id}"
        body = f"{cname}: {payload.comment}"
        event = f"candidate.offer_{payload.decision}"
        submitter = _approval_submitter_id(db, profile)
        if submitter and submitter != user.id:
            notify_user(db, submitter, f"{title}: {cname}", body, link, event=event,
                        actor=user, related_type="candidate", related_id=profile.candidate_id)
        else:
            notify_role(db, "Sales", f"{title}: {cname}", body, link, exclude_user_id=user.id,
                        event=event, actor=user,
                        related_type="candidate", related_id=profile.candidate_id)
        if payload.decision == "approve" and target == PipelineStatus.PREBOARDING.value:
            from services.notify import notify_roles
            notify_roles(db, ["HR"],
                         f"Internal employee approved — Pre-Onboarding: {cname}",
                         f"Sales Head approved {cname}'s terms. {cname} is an existing Karnex "
                         "employee, so HR Discussion and the HR round are skipped: the onboarding "
                         "record is filled from the Employees tab — check it and mark Joined.",
                         link, exclude_user_id=user.id, actor=user,
                         event="candidate.hr_screening",
                         related_type="candidate", related_id=profile.candidate_id)
        elif payload.decision == "approve":
            # Approval is the hand-off to HR Screening (2 Sep 2026): TA is asked
            # to schedule the HR round, RMG and HR are told the candidate is
            # theirs next. HR also hears through the stage-arrival route; the
            # bell dedupes per person, so nobody is told twice.
            from services.notify import notify_roles
            notify_roles(db, ["TA", "RMG", "HR"],
                         f"Approved — HR Discussion next: {cname}",
                         f"Sales Head approved {cname}'s terms. The candidate is in HR "
                         "Discussion: HR reviews the details and requests the HR round; TA "
                         "then books it with the candidate; HR records Hire / Not Recommend.",
                         link, exclude_user_id=user.id, actor=user,
                         event="candidate.hr_screening",
                         related_type="candidate", related_id=profile.candidate_id)
    except Exception:
        pass  # the decision is recorded either way
    db.commit()
    db.refresh(profile)
    return envelope(data=profile_to_dict(profile), message={
        "approve": "Approved — moved to HR Discussion; HR will review and request the HR round",
        "send_back": "Sent back to Sales to redo the terms",
        "reject": "Candidate rejected — Sales notified",
    }[payload.decision])


# ---------------------------------------------------------------------------
# The Pre-Onboarding budget hold (3 Sep 2026, user flow)
#
# After the HR round the profile is at Preboarding and HR re-checks the CTCs
# and the customer onboarding date. In budget → HR completes onboarding and
# marks Joined (no approval needed). Not in budget / date mismatch → HR
# corrects the Expected CTC / date, writes what is wrong and FLAGS it; Sales
# Head and the Sales person who submitted the terms are told. Sales talks to
# the customer and REPLIES (optionally with revised terms); HR is told and
# decides. A parallel flag — the stage never moves.
# ---------------------------------------------------------------------------

class BudgetFlagIn(BaseModel):
    note: str = Field(min_length=5, max_length=2000)
    #: Corrected figures, in RUPEES (the UI converts from Lac).
    expected_ctc: float | None = None
    current_ctc: float | None = None
    customer_onboarding_date: date | None = None


class BudgetResolveIn(BaseModel):
    note: str = Field(min_length=5, max_length=2000)
    #: Revised terms agreed with the customer, if any — same shape Sales Head
    #: uses to correct an offer.
    rate_value: float | None = None
    rate_unit: str | None = Field(default=None, pattern="^(Hourly|Monthly|Yearly)$")
    customer_onboarding_date: date | None = None


def _budget_actor_name(user: CurrentUser) -> str:
    return (getattr(user, "full_name", "") or getattr(user, "username", "") or "").strip()


@router.post("/{profile_id}/budget-flag")
def flag_out_of_budget(profile_id: int, payload: BudgetFlagIn,
                       db: Session = Depends(get_crm_db),
                       user: CurrentUser = Depends(gated_write("profiles", "HR"))):
    """HR: the candidate is out of budget / the joining date does not fit.

    Saves HR's corrected figures on the profile, marks the budget hold and
    tells Sales Head + the submitting Sales person. Allowed at Pre-Onboarding
    (and at HR Interviewing, when the verdict already said Not Recommend).
    """
    from services.candidate_profiles import BUDGET_OUT
    profile = get_profile_or_404(db, profile_id)
    status = _status_val(profile.pipeline_status)
    if status not in (PipelineStatus.PREBOARDING.value, PipelineStatus.HR_INTERVIEWING.value):
        raise HTTPException(status_code=400,
                            detail="The budget check happens at Pre-Onboarding — this candidate is at "
                                   f"{status.replace('_', ' ')}.")
    if not getattr(user, "is_admin", False) and "HR" not in (user.roles or set()):
        raise HTTPException(status_code=403, detail="Only HR raises the budget flag.")

    changes: list[str] = []
    updates = {k: v for k, v in {
        "expected_ctc": payload.expected_ctc, "current_ctc": payload.current_ctc,
    }.items() if v is not None}
    if updates:
        _reject_impossible_ctc(updates)
    for field, value in updates.items():
        before = getattr(profile, field)
        if float(before or 0) != float(value):
            changes.append(f"{field.replace('_', ' ')} ₹{float(before or 0):,.0f} → ₹{float(value):,.0f}")
            setattr(profile, field, value)
    if "current_ctc" in updates or "expected_ctc" in updates:
        profile.hike_percent = compute_hike_percent(profile.current_ctc, profile.expected_ctc)
    if (payload.customer_onboarding_date is not None
            and profile.customer_onboarding_date != payload.customer_onboarding_date):
        changes.append(f"customer onboarding {profile.customer_onboarding_date} → "
                       f"{payload.customer_onboarding_date}")
        profile.customer_onboarding_date = payload.customer_onboarding_date

    note = payload.note.strip()
    profile.budget_status = BUDGET_OUT
    profile.budget_note = note
    profile.budget_flagged_by = user.id
    profile.budget_flagged_at = datetime.now(timezone.utc)
    profile.budget_resolution_note = None
    profile.budget_resolved_by = None
    profile.budget_resolved_at = None
    log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                 "BUDGET_FLAGGED",
                 "HR flagged OUT OF BUDGET: " + note
                 + (f" — {'; '.join(changes)}" if changes else ""))

    # Sales Head + the Sales Manager (29 Sep 2026, user flow) + the Sales person
    # who submitted the terms.
    try:
        from services.notify import notify_role, notify_roles, notify_user
        candidate = db.get(Candidate, profile.candidate_id)
        cname = (f"{candidate.first_name} {candidate.last_name or ''}".strip()
                 if candidate else f"Candidate #{profile.candidate_id}")
        link = f"/admin/?view=crm&p=profiles/{profile.id}"
        offer = _latest_pending_offer(db, profile)
        rows = [
            ("Expected CTC (annual)", f"₹{float(profile.expected_ctc or 0):,.0f}"),
            ("Current CTC (annual)", f"₹{float(profile.current_ctc or 0):,.0f}"),
            ("Approved rate", (f"₹{float(offer.rate_value or offer.ctc or 0):,.0f} "
                               f"{(offer.rate_unit or 'Yearly').lower()}") if offer else "—"),
            ("Customer onboarding", str(profile.customer_onboarding_date or "—")),
            ("HR", _budget_actor_name(user)),
        ]
        title = f"Out of budget — {cname}"
        message = (f"HR checked {cname} at Pre-Onboarding and the terms do not fit: {note} "
                   "Please discuss with the customer and reply to HR from the candidate's profile.")
        submitter = _approval_submitter_id(db, profile)
        notify_roles(db, ["Sales_Head", "Sales Manager"], title, message, link, exclude_user_id=user.id,
                     event="candidate.out_of_budget", actor=user, rows=rows,
                     related_type="candidate", related_id=profile.candidate_id)
        if submitter and submitter != user.id:
            notify_user(db, submitter, title, message, link, event="candidate.out_of_budget",
                        actor=user, rows=rows,
                        related_type="candidate", related_id=profile.candidate_id)
        else:
            notify_role(db, "Sales", title, message, link, exclude_user_id=user.id,
                        event="candidate.out_of_budget", actor=user, rows=rows,
                        related_type="candidate", related_id=profile.candidate_id)
    except Exception:
        pass  # the flag is recorded either way
    db.commit()
    db.refresh(profile)
    return envelope(data=profile_to_dict(profile),
                    message="Flagged out of budget — Sales Head, the Sales Manager and the Sales person notified")


@router.post("/{profile_id}/budget-resolve")
def resolve_budget(profile_id: int, payload: BudgetResolveIn,
                   db: Session = Depends(get_crm_db),
                   user: CurrentUser = Depends(gated_write_action("profile.budget_resolve", "profiles"))):
    """Sales / Sales Head reply to HR's budget flag after talking to the customer.

    Optionally revises the approved terms (rate + unit, onboarding date) on
    the pending offer — the same correction Sales Head may make at approval —
    then tells HR, who decides: Joined if it fits, otherwise leave it.
    """
    from services.candidate_profiles import BUDGET_OUT, BUDGET_RESOLVED, BUDGET_CONCERN
    profile = get_profile_or_404(db, profile_id)
    if profile.budget_status not in (BUDGET_OUT, BUDGET_CONCERN):
        raise HTTPException(status_code=400,
                            detail="HR has not raised a budget flag on this candidate.")
    # Who may reply is the APPROVAL's decision (`profile.budget_resolve`,
    # user_may — the gate's own rule): Sales / Sales Head by default, and a Sales
    # Manager whose role or template holds it (29 Sep 2026 — a hard-coded
    # Sales / Sales Head role check here refused them).
    from services.action_permissions import user_may
    if not user_may(db, user, "profile.budget_resolve"):
        raise HTTPException(status_code=403, detail="Only Sales / Sales Head reply to the budget flag.")

    changes: list[str] = []
    offer = _latest_pending_offer(db, profile)
    if payload.rate_value is not None:
        if offer is None:
            raise HTTPException(status_code=400, detail="No pending offer to revise")
        new_unit = payload.rate_unit or offer.rate_unit or "Yearly"
        new_annual = annualise_rate(payload.rate_value, new_unit)
        old_text = (f"₹{float(offer.rate_value or offer.ctc or 0):,.0f} "
                    f"{(offer.rate_unit or 'Yearly').lower()}")
        changes.append(f"rate {old_text} → ₹{payload.rate_value:,.0f} {new_unit.lower()}")
        offer.ctc = new_annual
        offer.rate_unit = new_unit
        offer.rate_value = payload.rate_value
    if payload.customer_onboarding_date is not None:
        if offer is not None and offer.joining_date != payload.customer_onboarding_date:
            offer.joining_date = payload.customer_onboarding_date
        if profile.customer_onboarding_date != payload.customer_onboarding_date:
            changes.append(f"customer onboarding {profile.customer_onboarding_date} → "
                           f"{payload.customer_onboarding_date}")
            profile.customer_onboarding_date = payload.customer_onboarding_date

    note = payload.note.strip()
    profile.budget_status = BUDGET_RESOLVED
    profile.budget_resolution_note = note
    profile.budget_resolved_by = user.id
    profile.budget_resolved_at = datetime.now(timezone.utc)
    log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                 "BUDGET_RESOLVED",
                 f"Sales replied to the budget flag: {note}"
                 + (f" — {'; '.join(changes)}" if changes else ""))

    try:
        from services.notify import notify_role, notify_user
        candidate = db.get(Candidate, profile.candidate_id)
        cname = (f"{candidate.first_name} {candidate.last_name or ''}".strip()
                 if candidate else f"Candidate #{profile.candidate_id}")
        link = f"/admin/?view=crm&p=profiles/{profile.id}"
        rows = ([("Revised terms", "; ".join(changes))] if changes else []) + [
            ("Sales", _budget_actor_name(user)),
        ]
        title = f"Budget reply from Sales — {cname}"
        message = (f"{_budget_actor_name(user)} replied to your budget flag on {cname}: {note} "
                   "If the terms now fit, complete onboarding and mark Joined; otherwise leave the "
                   "candidate as is.")
        if profile.budget_flagged_by and profile.budget_flagged_by != user.id:
            notify_user(db, profile.budget_flagged_by, title, message, link,
                        event="candidate.budget_resolved", actor=user, rows=rows,
                        related_type="candidate", related_id=profile.candidate_id)
        notify_role(db, "HR", title, message, link,
                    exclude_user_id=profile.budget_flagged_by or user.id,
                    event="candidate.budget_resolved", actor=user, rows=rows,
                    related_type="candidate", related_id=profile.candidate_id)
    except Exception:
        pass
    db.commit()
    db.refresh(profile)
    return envelope(data=profile_to_dict(profile), message="Reply sent — HR notified")


# ---------------------------------------------------------------------------
# Offers
# ---------------------------------------------------------------------------

@router.post("/{profile_id}/offer")
def create_offer(profile_id: int, payload: OfferCreate,
                 db: Session = Depends(get_crm_db),
                 user: CurrentUser = Depends(offer_roles)):
    profile = get_profile_or_404(db, profile_id)
    # Offer CTC is typed into a "(Lac)" field too — same 10^5 trap.
    _reject_impossible_ctc(payload.model_dump())
    offer = OfferHistory(profile_id=profile.id, status=OfferStatus.PENDING,
                         **payload.model_dump())
    db.add(offer)
    db.flush()
    log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                 "OFFER_CREATED",
                 f"Offer #{offer.id} created (CTC {payload.ctc}, date {payload.offer_date.isoformat()})")
    db.commit()
    db.refresh(offer)
    return envelope(data=offer_to_dict(offer), message="Offer created")


@router.put("/{profile_id}/offer/{offer_id}")
def update_offer(profile_id: int, offer_id: int, payload: OfferUpdate,
                 db: Session = Depends(get_crm_db),
                 user: CurrentUser = Depends(offer_roles)):
    profile = get_profile_or_404(db, profile_id)
    offer = db.get(OfferHistory, offer_id)
    if not offer or offer.profile_id != profile.id:
        raise HTTPException(status_code=404, detail="Offer not found for this profile")
    updates = payload.model_dump(exclude_unset=True)
    new_status = updates.pop("status", None)
    if new_status is not None:
        valid = {m.value for m in OfferStatus}
        if new_status not in valid:
            raise HTTPException(status_code=400,
                                detail=f"Unknown offer status '{new_status}'. "
                                       f"Valid values: {', '.join(sorted(valid))}")
        offer.status = OfferStatus(new_status)
        if new_status == OfferStatus.ACCEPTED.value and "acceptance_date" not in updates \
                and offer.acceptance_date is None:
            offer.acceptance_date = date.today()
    for field, value in updates.items():
        setattr(offer, field, value)
    changed = sorted(list(updates) + (["status"] if new_status is not None else []))
    log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                 "OFFER_UPDATED", f"Offer #{offer.id} updated: {', '.join(changed) or 'none'}")
    db.commit()
    db.refresh(offer)
    return envelope(data=offer_to_dict(offer), message="Offer updated")


class OfferLetterIn(BaseModel):
    """HR's edits to the generated letter (4 Sep 2026). `fields` overrides
    individual facts; `paragraphs` replaces the body wholesale. Send `reset`
    to go back to the default letter."""
    fields: dict[str, str] | None = None
    paragraphs: list[str] | None = None
    reset: bool = False


def _offer_or_404(db: Session, profile, offer_id: int):
    offer = db.get(OfferHistory, offer_id)
    if not offer or offer.profile_id != profile.id:
        raise HTTPException(status_code=404, detail="Offer not found for this profile")
    return offer


def _letter_payload(db, profile, offer, user) -> dict:
    from services.offer_letter import (
        EDITABLE_FIELDS, build_offer_letter_context, effective_letter, offer_letter_facts,
        offer_letter_paragraphs,
    )
    base = build_offer_letter_context(db, profile, offer, user)
    overrides = getattr(offer, "letter_overrides", None) or None
    ctx, paragraphs = effective_letter(base, overrides)
    return {
        "context": ctx,
        "default_context": base,
        "paragraphs": paragraphs,
        "facts": offer_letter_facts(ctx),
        "default_paragraphs": offer_letter_paragraphs(ctx),
        "editable_fields": list(EDITABLE_FIELDS),
        "overrides": overrides,
        "has_edits": bool(overrides),
    }


@router.get("/{profile_id}/offer/{offer_id}/letter")
def view_offer_letter(profile_id: int, offer_id: int,
                      db: Session = Depends(get_crm_db),
                      user: CurrentUser = Depends(offer_roles)):
    """The letter as data — what the editor shows and what the PDF / Word
    will say, with HR's saved edits applied."""
    profile = get_profile_or_404(db, profile_id)
    offer = _offer_or_404(db, profile, offer_id)
    return envelope(data=_letter_payload(db, profile, offer, user))


@router.put("/{profile_id}/offer/{offer_id}/letter")
def save_offer_letter(profile_id: int, offer_id: int, payload: OfferLetterIn,
                      db: Session = Depends(get_crm_db),
                      user: CurrentUser = Depends(offer_roles)):
    """Save HR's edits on the offer row; the next download uses them."""
    from services.offer_letter import clean_overrides

    profile = get_profile_or_404(db, profile_id)
    offer = _offer_or_404(db, profile, offer_id)
    if payload.reset:
        offer.letter_overrides = None
        note = f"Offer #{offer.id} letter reset to the default wording"
    else:
        offer.letter_overrides = clean_overrides({"fields": payload.fields, "paragraphs": payload.paragraphs})
        note = f"Offer #{offer.id} letter edited"
    log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                 "OFFER_LETTER_EDITED", note)
    db.commit()
    db.refresh(offer)
    return envelope(data=_letter_payload(db, profile, offer, user), message="Offer letter saved")


@router.get("/{profile_id}/offer/{offer_id}/letter.{fmt}")
def download_offer_letter(profile_id: int, offer_id: int, fmt: str,
                          db: Session = Depends(get_crm_db),
                          user: CurrentUser = Depends(offer_roles)):
    """The formatted offer letter (4 Sep 2026, user request) — `letter.pdf`
    or `letter.docx`, built from the profile, offer, candidate, opportunity and
    org settings on file. Nothing is stored; regenerate after any edit."""
    from fastapi.responses import Response

    from services.offer_letter import (
        build_offer_letter_context, effective_letter, offer_letter_filename,
        render_offer_letter_docx, render_offer_letter_pdf,
    )

    fmt = (fmt or "").lower()
    if fmt not in ("pdf", "docx"):
        raise HTTPException(status_code=400, detail="Format must be pdf or docx")
    profile = get_profile_or_404(db, profile_id)
    offer = _offer_or_404(db, profile, offer_id)
    ctx, paragraphs = effective_letter(build_offer_letter_context(db, profile, offer, user),
                                       getattr(offer, "letter_overrides", None))
    if fmt == "pdf":
        body, media = render_offer_letter_pdf(ctx, paragraphs), "application/pdf"
    else:
        body = render_offer_letter_docx(ctx, paragraphs)
        media = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                 "OFFER_LETTER_DOWNLOADED", f"Offer #{offer.id} letter downloaded as {fmt.upper()}")
    db.commit()
    return Response(content=body, media_type=media, headers={
        "Content-Disposition": f'attachment; filename="{offer_letter_filename(ctx, fmt)}"',
        "X-Content-Type-Options": "nosniff",
    })


@router.get("/{profile_id}/offer-history")
def offer_history(profile_id: int,
                  db: Session = Depends(get_crm_db),
                  user: CurrentUser = Depends(staff_crm_role)):
    profile = _readable_profile(db, profile_id, user)
    return envelope(data=[offer_to_dict(o) for o in profile.offers])


# --------------------------------------------------------------------------
# Interview rounds — RMG records feedback for every round on this application.
# Vocabulary and validation live in services/interview_rounds.py so the form's
# dropdowns and the server's checks come from one place.
# --------------------------------------------------------------------------

class InterviewRoundIn(BaseModel):
    kind: str = Field(description="Interview Round, e.g. L1_Interview")
    interview_category: str | None = None      # Internal / External
    employee_id: int | None = None             # panel member from the Employees tab
    interviewer: str | None = None             # free text for external panellists
    duration_minutes: int | None = None
    status: str | None = None
    scheduled_at: datetime | None = None       # Interview Date/Time From
    result: str | None = None
    feedback: str | None = None                # Overall Feedback
    user_role: str | None = None
    meeting_link: str | None = None
    stage: str | None = None
    mode: str | None = None


class InterviewRoundUpdate(BaseModel):
    kind: str | None = None
    interview_category: str | None = None
    employee_id: int | None = None
    interviewer: str | None = None
    duration_minutes: int | None = None
    status: str | None = None
    scheduled_at: datetime | None = None
    result: str | None = None
    feedback: str | None = None
    user_role: str | None = None
    meeting_link: str | None = None
    stage: str | None = None
    mode: str | None = None


@router.get("/{profile_id}/interview-rounds/options")
def interview_round_options(profile_id: int,
                            db: Session = Depends(get_crm_db),
                            user: CurrentUser = Depends(staff_crm_role)):
    """Dropdown values + the active employee list for the feedback form.

    Served from the router rather than the Employees tab so the picker does not
    depend on that tab's access template.
    """
    _readable_profile(db, profile_id, user)
    # Pass the user so the round list is narrowed to what they may actually
    # save — offering a choice the save would reject is a trap, not a form.
    data = interview_round_options_data(db, user)
    # The customer's slots Sales passed on (29 Sep 2026): TA's Schedule form
    # lists them as one-click picks, so a slot is never re-typed by hand.
    data["customer_slots"] = latest_customer_slots(db, [profile_id]).get(profile_id)
    return envelope(data=data)


@router.get("/{profile_id}/interview-rounds")
def list_interview_rounds(profile_id: int,
                          db: Session = Depends(get_crm_db),
                          user: CurrentUser = Depends(staff_crm_role)):
    profile = _readable_profile(db, profile_id, user)
    return envelope(data=interview_events_for_profile(db, profile.id))


def _email_candidate_round_invite(db: Session, profile: CandidateProfile,
                                  event: InterviewEvent, user: CurrentUser) -> None:
    """Send the candidate the details of a round that was just SCHEDULED.

    Mirrors the L2 face-to-face path: plain-text body + .ics, wording
    overridable from Settings → Email Drafts (event `candidate.round_invite`),
    recorded on the candidate's Emails thread. Best-effort — a mail failure
    never fails the round.
    """
    try:
        if not event.scheduled_at or not (event.meeting_link or "").strip():
            return  # nothing to invite anyone TO yet
        candidate = db.get(Candidate, profile.candidate_id)
        email = (getattr(candidate, "email", None) or "").strip()
        if not email or "@noemail" in email or "@import.karnex.in" in email:
            return
        from services.candidate_comms import (
            build_ics_invite, candidate_template_override, customer_round_invite_message,
            send_candidate_email,
        )
        from services.email_outbox import record_inline_email
        from services.interview_rounds import round_label

        cname = " ".join(p for p in (candidate.first_name, candidate.last_name) if p) or "Candidate"
        label = round_label(event.kind)
        # Show the time in IST — the zone the TA typed it in.
        try:
            from services.ist import to_ist
            when_txt = to_ist(event.scheduled_at).strftime("%d %b %Y, %I:%M %p IST")
        except Exception:
            when_txt = event.raw_when or str(event.scheduled_at)
        link = event.meeting_link.strip()
        subject, body = customer_round_invite_message(cname, label, when_txt, link, event.note)
        subject, body, _ = candidate_template_override(
            db, "candidate.round_invite", subject, body,
            {"candidate": cname, "round": label, "when": when_txt, "link": link,
             "interviewer": event.interviewer or "", "note": event.note or ""})
        ics = build_ics_invite(summary=f"{label} — {cname}", starts_at=event.scheduled_at,
                               description=event.note or f"{label} with Karnex.",
                               location=link, uid=f"karnex-round-{event.id}")
        res = send_candidate_email(email, subject, body, actor=user,
                                   attachments=[("interview-invite.ics", ics.encode("utf-8"), "text/calendar")])
        sent = bool(res.get("sent"))
        record_inline_email(
            db, to_email=email, to_name=cname, subject=subject, body_text=body,
            event="candidate.round_invite", actor=user,
            related_type="candidate", related_id=profile.candidate_id,
            sent=sent, error=None if sent else str(res.get("error") or "send_failed"),
        )
    except Exception:
        logger.warning("round invite email failed for profile %s", getattr(profile, "id", "?"),
                       exc_info=True)


@router.post("/{profile_id}/interview-rounds")
def create_interview_round(profile_id: int, payload: InterviewRoundIn,
                           db: Session = Depends(get_crm_db),
                           user: CurrentUser = Depends(interview_round_roles)):
    profile = get_profile_or_404(db, profile_id)
    values = validate_round(db, payload)
    # The endpoint gate only says "may write SOME round". Which round is decided
    # here: RMG owns the technical ladder, Sales owns the customer conversation.
    ensure_may_write_round(user, values.get("kind"), db)
    _ensure_hr_verdict_is_hrs(user, values.get("kind"), values)
    from services.interview_rounds import require_customer_meeting_link
    require_customer_meeting_link(values)
    event = InterviewEvent(profile_id=profile.id, candidate_id=profile.candidate_id,
                           created_by=user.id, **values)
    # The panel member's login (7 Oct 2026): an older client sends the name
    # only — link it to the ONE employee of that name so the round reaches
    # their My Interviews page.
    if not event.employee_id:
        link_round_to_employee(db, event, None, event.interviewer)
    db.add(event)
    db.flush()
    log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                 "INTERVIEW_ROUND_ADDED",
                 f"{round_label(event.kind)} recorded"
                 f"{f' — {event.result}' if event.result else ''}"
                 f"{f' (interviewer: {event.interviewer})' if event.interviewer else ''}")
    # SAVING CUSTOMER FEEDBACK *IS* THE STATUS CHANGE (user decision, 27 Aug
    # 2026). Only once a verdict exists — a round merely SCHEDULED (link
    # recorded, interview still to happen) must not move the pipeline.
    # `apply_round_verdict` is the ONE verdict path (results to review, HR's
    # stage end, "No Hire" closes, the customer ladder advances).
    moved = apply_round_verdict(db, profile, event, user, None)
    if not event.result:
        # A SCHEDULED round (no verdict yet) with a time and a link is an
        # invitation — the candidate must receive it (2 Sep 2026 bug report:
        # customer L1/L2 links were recorded here and never reached anyone).
        # Best-effort, .ics attached, logged to the candidate's Emails thread.
        _email_candidate_round_invite(db, profile, event, user)
        # And tell the panel's own team a round is on the calendar (2 Sep 2026):
        # TA schedules every round, so the people who actually take it — RMG,
        # HR or Sales for the customer's — hear it was booked and can record
        # the outcome afterwards. Nothing to the scheduler themselves.
        _notify_round_owner_scheduled(db, profile, event, user)
        if event.kind == "HR_Interview":
            # Booking the HR round IS the move to HR Interviewing (3 Sep 2026).
            from services.candidate_profiles import advance_on_hr_round_scheduled
            moved = advance_on_hr_round_scheduled(
                db, profile, user,
                event.raw_when or (event.scheduled_at.isoformat() if event.scheduled_at else ""))
    db.commit()
    db.refresh(event)
    return envelope(
        data={**interview_event_to_dict(event), "pipeline_status": _status_val(profile.pipeline_status)},
        message=("Round scheduled — the candidate has been invited" if not event.result
                 else "Interview feedback saved")
                + (f" — status moved to {moved.replace('_', ' ')}" if moved else ""),
    )


def _ensure_hr_verdict_is_hrs(user: CurrentUser, kind: str | None, values: dict) -> None:
    """TA may SCHEDULE the HR round, but its verdict is HR's alone (2 Sep 2026,
    user decision). A result or feedback on an HR_Interview from anyone but
    HR (Admin/CEO aside) is refused."""
    if kind != "HR_Interview" or getattr(user, "is_admin", False):
        return
    if not (values.get("result") or values.get("feedback")):
        return
    if "HR" not in (user.roles or set()):
        raise HTTPException(status_code=403,
                            detail="Only HR records the HR round's feedback. TA schedules it.")


#: Whose round each kind is — the team told when TA books it.
_ROUND_OWNER_ROLE: dict[str, str] = {
    "L1_Interview": "RMG", "L2_F2F": "RMG", "L3_Interview": "RMG", "L4_Interview": "RMG",
    "HR_Interview": "HR",
    "Customer_Interview": "Sales", "Customer_L2": "Sales",
}


def _notify_round_owner_scheduled(db: Session, profile, event, user: CurrentUser) -> None:
    # The panel member themselves, when the round names an employee with a
    # login (7 Oct 2026) — whatever role booked it.
    notify_panel_member(db, profile, event, user)
    owner = _ROUND_OWNER_ROLE.get(event.kind or "")
    if not owner or owner in (user.roles or set()):
        return
    try:
        from services.notify import notify_role
        candidate = db.get(Candidate, profile.candidate_id)
        cname = (f"{candidate.first_name} {candidate.last_name or ''}".strip()
                 if candidate else f"Candidate #{profile.candidate_id}")
        from services.ist import to_ist
        when = _fmt_slot_ist(event.raw_when) if event.raw_when else (
            to_ist(event.scheduled_at).strftime("%d %b %Y, %I:%M %p IST") if event.scheduled_at else "")
        notify_role(
            db, owner,
            f"{round_label(event.kind)} scheduled: {cname}",
            f"{round_label(event.kind)} with {cname}"
            + (f" on {when}" if when else "")
            + (f" — interviewer {event.interviewer}" if event.interviewer else "")
            + ". Record the outcome on the candidate's Interviews tab afterwards.",
            applied_candidates_link(db, profile),
            exclude_user_id=user.id, actor=user, event="candidate.round_scheduled",
            related_type="candidate", related_id=profile.candidate_id,
        )
    except Exception:
        pass


@router.put("/{profile_id}/interview-rounds/{event_id}")
def update_interview_round(profile_id: int, event_id: int, payload: InterviewRoundUpdate,
                           db: Session = Depends(get_crm_db),
                           user: CurrentUser = Depends(interview_round_roles)):
    profile = get_profile_or_404(db, profile_id)
    event = get_round_or_404(db, profile.id, event_id)
    values = validate_round(db, payload, partial=True, kind_hint=event.kind)
    # Check the round as it stands AND as it would become, so an edit cannot be
    # used to convert someone else's round into one you own, or yours into theirs.
    ensure_may_write_round(user, event.kind, db)
    if values.get("kind") and values["kind"] != event.kind:
        ensure_may_write_round(user, values["kind"], db)
    _ensure_hr_verdict_is_hrs(user, values.get("kind") or event.kind, values)
    had_link = bool((event.meeting_link or "").strip())
    previous_result = event.result
    previous_employee = event.employee_id
    for field, value in values.items():
        setattr(event, field, value)
    if "interviewer" in values and "employee_id" not in values:
        # A typed name (older client) — link the ONE employee of that name.
        link_round_to_employee(db, event, None, event.interviewer)
    # A new or changed verdict → "Results to review" + tell the screeners,
    # then the pipeline move it proves — the ONE verdict path.
    log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                 "INTERVIEW_ROUND_UPDATED",
                 f"{round_label(event.kind)} updated: {', '.join(sorted(values)) or 'none'}")
    # The meeting link arrived AFTER the slot was booked (7 Sep 2026: Sales
    # books the customer's slot, TA adds the link later) — that is the moment
    # the candidate can actually be invited, so send the invite now.
    if (not had_link and (event.meeting_link or "").strip() and not event.result
            and event.scheduled_at is not None):
        _email_candidate_round_invite(db, profile, event, user)
        _notify_round_owner_scheduled(db, profile, event, user)
    elif event.employee_id and event.employee_id != previous_employee and not event.result:
        # The panel changed on a round still to happen — the new person hears.
        notify_panel_member(db, profile, event, user)
    moved = apply_round_verdict(db, profile, event, user, previous_result)
    db.commit()
    db.refresh(event)
    return envelope(
        data={**interview_event_to_dict(event), "pipeline_status": _status_val(profile.pipeline_status)},
        message="Interview feedback updated"
                + (f" — status moved to {moved.replace('_', ' ')}" if moved else ""),
    )


@router.delete("/{profile_id}/interview-rounds/{event_id}")
def delete_interview_round(profile_id: int, event_id: int,
                           db: Session = Depends(get_crm_db),
                           user: CurrentUser = Depends(interview_round_roles)):
    profile = get_profile_or_404(db, profile_id)
    event = get_round_or_404(db, profile.id, event_id)
    ensure_may_write_round(user, event.kind, db)
    label = round_label(event.kind)
    db.delete(event)
    log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                 "INTERVIEW_ROUND_DELETED", f"{label} removed")
    db.commit()
    return envelope(data={"id": event_id}, message="Interview round removed")


# --------------------------------------------------------------------------
# Workflow actions surfaced as buttons on the Candidate Profiles page.
# Each one does the real pipeline work rather than just stamping a field.
# --------------------------------------------------------------------------

class SubmitToCustomerIn(BaseModel):
    #: Defaults to today when omitted.
    submitted_on: date | None = None
    comment: str | None = None


@router.post("/{profile_id}/submit-to-customer")
def submit_to_customer(profile_id: int, payload: SubmitToCustomerIn | None = None,
                       db: Session = Depends(get_crm_db),
                       user: CurrentUser = Depends(role_required("Sales", "Sales_Head"))):
    """Record that this candidate was submitted to the customer.

    Stamps `customer_submission_date` and, when the profile is at Sales Screening
    AND this user has authority over that stage, advances it to Customer
    Screening — the move this action represents. Authority is checked BEFORE
    anything is written, so the date and the stage always agree.
    """
    body = payload or SubmitToCustomerIn()
    profile = get_profile_or_404(db, profile_id)
    when = body.submitted_on or date.today()

    if profile.customer_submission_date and not body.submitted_on:
        raise HTTPException(
            status_code=409,
            detail=f"Already submitted to the customer on {profile.customer_submission_date}. "
                   f"Send submitted_on to change the date.",
        )

    at_sales_screening = (
        _status_val(profile.pipeline_status) == PipelineStatus.SALES_SCREENING.value
    )
    move = at_sales_screening and user_may_transition_from(profile.pipeline_status, user)

    profile.customer_submission_date = when
    log_activity(db, CandidateProfileActivityLog, "profile_id", profile.id, user.id,
                 "SUBMITTED_TO_CUSTOMER",
                 (body.comment or "").strip() or f"Submitted to the customer on {when}")
    if move:
        perform_transition(db, profile, PipelineStatus.CUSTOMER_SCREENING.value,
                           f"Submitted to the customer on {when}", user)

    db.commit()
    db.refresh(profile)
    return envelope(
        data=profile_detail(db, profile, user),
        message=f"Submitted to the customer on {when}"
                + (" — moved to Customer Screening" if move else ""),
    )
