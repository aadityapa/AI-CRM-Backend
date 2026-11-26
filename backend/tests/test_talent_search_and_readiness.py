"""Talent Pool search like a job board, Suggested Candidates for RMG / GM and the
interview-readiness view (24 Nov 2026).

Run:  cd backend && python -m pytest tests/test_talent_search_and_readiness.py -q
"""
from __future__ import annotations

import inspect
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from tests.test_candidate_resumes import _candidate, _position, db  # noqa: F401
from models import AiInterviewLink, Candidate, CandidateProfile, InterviewEvent, PipelineStatus
from services import candidate_match as cm
from services import candidate_readiness as rd
from services import talent_pool as pool

TODAY = date(2026, 11, 24)


# ------------------------------------------------------------------ pure

def test_readiness_verdict_reads_the_interviews():
    assert rd.readiness_verdict({"tech_best": 3})[0] == "ready"
    assert rd.readiness_verdict({"ai": 78, "comm": 70})[0] == "ready"
    assert rd.readiness_verdict({"ai": 78, "comm": 40})[0] == "trainable"      # weak communication
    assert rd.readiness_verdict({"ai": 58})[0] == "trainable"
    assert rd.readiness_verdict({"tech_best": 2})[0] == "trainable"             # Leaning Hire
    assert rd.readiness_verdict({"tech_best": 0, "ai": 35})[0] == "not_ready"
    assert rd.readiness_verdict({})[0] == "no_score"
    assert rd.readiness_verdict({"joined": True, "ai": 90})[0] == "placed"
    v, why, steps = rd.readiness_verdict({"ai": 55, "weak_skills": ["AUTOSAR", "CAN"]})
    assert v == "trainable" and any("AUTOSAR" in s for s in steps) and any("AUTOSAR" in w for w in why)


def test_round_outcome_words():
    assert rd.round_outcome("No Hire") == "fail"
    assert rd.round_outcome("Leaning No") == "fail"
    assert rd.round_outcome("Strong Hire") == "pass"
    assert rd.round_outcome("Selected") == "pass"
    assert rd.round_outcome("Rejected") == "fail"
    assert rd.round_outcome("") is None


def test_interview_signal_for_suggestions():
    today = TODAY
    s = cm.interview_signal([("L2_F2F", "Hire", "solid", today - timedelta(days=200))], [], today)
    assert s["passed"] and s["best_round"]["round"] == "Technical L2" and s["recent_fail"] is None
    s = cm.interview_signal([("L1_Interview", "No Hire", "weak C", today - timedelta(days=20))], [42.0], today)
    assert not s["passed"] and s["recent_fail"]["round"] == "Technical L1"
    assert cm.interview_signal([], [75.0], today)["passed"]


# ------------------------------------------------------------------ talent pool filters

def test_pool_filters_added_days_and_ctc_ranges(db):
    old = _candidate(db)
    old.created_at = datetime.now(timezone.utc) - timedelta(days=90)
    old.current_ctc = Decimal("1200000"); old.expected_ctc = Decimal("1600000")
    new = Candidate(first_name="Neha", last_name="K", email="neha@mail.com", phone="9888888888",
                    experience_years=4, current_ctc=Decimal("600000"), expected_ctc=Decimal("900000"))
    nophone = Candidate(first_name="Ravi", email="ravi@mail.com", experience_years=4)
    db.add_all([new, nophone]); db.flush()

    def ids(**params):
        f = pool.filters_from_params({"include_employees": False, **params})
        assert pool.validate_filters(f) is None
        return {r["candidate_id"] for r in pool.search_pool(db, f)[0]}

    assert ids(added_days=15) == {new.id, nophone.id}
    assert ids(cur_ctc_min=10) == {old.id}
    assert ids(ctc_min=8, ctc_max=10) == {new.id}
    assert ids(has_phone=True) == {old.id, new.id}
    rows = pool.search_pool(db, pool.filters_from_params({"sort": "newest", "include_employees": False}))[0]
    assert rows[-1]["candidate_id"] == old.id and rows[0]["added_at"]
    f = pool.filters_from_params({"ctc_min": 20, "ctc_max": 10})
    assert "above" in pool.validate_filters(f)
    assert pool.filters_to_params(pool.filters_from_params({"added_days": "30", "has_phone": "1"})) == {
        "added_days": 30, "has_phone": True}
    assert pool.added_counts(db)["15"] == 2


# ------------------------------------------------------------------ readiness

def test_readiness_lists_who_we_interviewed_with_a_verdict(db):
    req = _position(db, "AUTOSAR Engineer", ["AUTOSAR"])
    a = _candidate(db)
    b = Candidate(first_name="Bala", last_name="S", email="bala@mail.com", experience_years=6)
    c = Candidate(first_name="Chitra", email="chitra@mail.com", experience_years=2)   # never interviewed
    db.add_all([b, c]); db.flush()
    pa = CandidateProfile(candidate_id=a.id, opportunity_id=req.opportunity_id,
                          pipeline_status=PipelineStatus.CUSTOMER_REJECTED)
    pb = CandidateProfile(candidate_id=b.id, opportunity_id=req.opportunity_id,
                          pipeline_status=PipelineStatus.RMG_REJECTED)
    db.add_all([pa, pb]); db.flush()
    now = datetime.now(timezone.utc)
    db.add_all([
        InterviewEvent(profile_id=pa.id, candidate_id=a.id, kind="L2_F2F", result="Hire", feedback="Strong in BSW",
                       status="Completed", scheduled_at=now - timedelta(days=10)),
        InterviewEvent(profile_id=pa.id, candidate_id=a.id, kind="Customer_Interview", result="Rejected",
                       feedback="Weak CAN", status="Completed", scheduled_at=now - timedelta(days=5)),
        AiInterviewLink(invite_token="tok-b", candidate_id=b.id, opportunity_id=req.opportunity_id, profile_id=pb.id,
                        overall_score_percent=Decimal("58"), result="Failed", completed_at=now - timedelta(days=3)),
    ])
    db.flush()

    rows, meta = rd.readiness(db, rd.ReadinessFilters())
    by = {r["candidate_id"]: r for r in rows}
    assert set(by) == {a.id, b.id}                                     # only people interviewed with us
    assert by[a.id]["verdict"] == "ready" and by[a.id]["customer_outcome"] == "failed"
    assert any("customer said no" in w for w in by[a.id]["why"])
    assert by[a.id]["technical_best"]["feedback"] == "Strong in BSW"
    assert by[b.id]["verdict"] == "trainable" and by[b.id]["ai_best"] == 58.0
    assert meta["counts"]["ready"] == 1 and meta["counts"]["trainable"] == 1

    assert [r["candidate_id"] for r in rd.readiness(db, rd.ReadinessFilters(verdict="trainable"))[0]] == [b.id]
    assert [r["candidate_id"] for r in rd.readiness(db, rd.ReadinessFilters(ai_min=50))[0]] == [b.id]
    assert [r["candidate_id"] for r in rd.readiness(db, rd.ReadinessFilters(technical="passed"))[0]] == [a.id]
    assert rd.readiness(db, rd.ReadinessFilters(q="bala"))[0][0]["candidate_id"] == b.id
    assert rd.validate(rd.ReadinessFilters(verdict="nope")) == "Unknown readiness"


def test_routes_and_gates():
    from routers.crm import candidate_profiles, candidates, talent_pool
    paths = [r.path for r in candidates.router.routes]
    assert paths.index("/api/candidates/readiness") < paths.index("/api/candidates/{candidate_id}")
    assert "screener_or" in inspect.getsource(candidates).split("readiness_read =")[1].split("\n")[0]
    assert "screener_or(gated_create" in inspect.getsource(candidate_profiles).split("create_profiles_gate =")[1][:60]
    assert "added_counts" in inspect.getsource(talent_pool.talent_pool_meta)
