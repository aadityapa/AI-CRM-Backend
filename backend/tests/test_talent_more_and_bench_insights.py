"""Talent Pool round 3 + Bench insights (25 Nov 2026)."""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from tests.test_ta_decision import db  # noqa: F401
from crm_deps import CurrentUser
from models import Candidate, CandidateOutreach
from models.training import CandidateMerge
from services import bench_insights as bi
from services import talent_more as tm

TA = CurrentUser(id=7, username="ta", full_name="Tara TA", roles={"TA"})


def test_pure_keys_and_message():
    assert tm.phone_key("+91 98765-43210") == "9876543210"
    assert tm.phone_key("12345") is None and tm.phone_key("0000000000") is None
    assert tm.name_key("Asha", "Rao") == "asharao" and tm.name_key("Al", "") is None
    subj, text = tm.reengage_message("Asha Rao", [{"title": "BSW Engineer", "experience_min": 3, "experience_max": 6}],
                                     "https://x/careers?job=1")
    assert subj == "New opening for you: BSW Engineer" and "Hi Asha" in text and "3–6 yrs" in text
    now = datetime(2026, 11, 25, tzinfo=timezone.utc)
    st = tm.freshness_state(now - timedelta(days=200), None, now - timedelta(days=10), True, now)
    assert st["cv_stale"] and not st["facts_stale"]
    st = tm.freshness_state(now - timedelta(days=5), now - timedelta(days=100), now - timedelta(days=300), True, now)
    assert not st["cv_stale"] and st["facts_stale"]


def test_bench_pure_bits(monkeypatch):
    monkeypatch.setenv("AUTH_SECRET", "t" * 48)
    assert bi.per_day(365000) == 1000.0 and bi.per_day(None) is None and bi.per_day(0) is None
    tok = bi.share_token(42)
    assert bi.verify_token(tok) == 42
    assert bi.verify_token(tok.replace(".", "x", 1)) is None
    eid, exp, sig = tok.split(".")
    assert bi.verify_token(f"{eid}.{exp}.{'0' * 40}") is None
    assert bi.verify_token(tok, now=time.time() + 30 * 86400) is None     # expired


def test_merge_moves_linked_rows_and_fills_blanks(db):  # noqa: F811
    keep = Candidate(first_name="Asha", last_name="Rao", email="asha@x.com", phone="9876543210")
    drop = Candidate(first_name="Asha", last_name="Rao", email="asha.rao@y.com", phone="+91 98765 43210",
                     city="Pune")
    db.add_all([keep, drop])
    db.flush()
    db.add(CandidateOutreach(candidate_id=drop.id, channel="Call", note="Spoke", user_id=1))
    db.flush()
    groups = tm.duplicates(db)["groups"]
    assert groups and groups[0]["why"] == "Same phone number" and len(groups[0]["members"]) == 2
    with pytest.raises(HTTPException):
        tm.merge(db, keep.id, drop.id, TA, "")
    kid, did = keep.id, drop.id
    out = tm.merge(db, kid, did, TA, "Same phone, same person")
    assert out["moved"].get("candidate_outreach", 0) >= 1 and "city" in out["filled"]
    db.flush()
    assert db.get(Candidate, did) is None
    assert db.get(Candidate, kid).city == "Pune"
    assert db.query(CandidateMerge).filter_by(kept_candidate_id=kid).count() == 1
    assert db.query(CandidateOutreach).filter_by(candidate_id=kid).count() >= 1


def test_confirm_details_stamps_and_converts_lakhs(db):  # noqa: F811
    c = Candidate(first_name="Bala", email="bala@x.com")
    db.add(c)
    db.flush()
    tm.confirm_details(db, c.id, TA, notice_period="30 days", expected_ctc=12.5)
    assert c.details_confirmed_at is not None and float(c.expected_ctc) == 1250000.0
    assert c.notice_period == "30 days"


def test_the_screens_answer_on_a_small_book(db):  # noqa: F811
    from models import Employee
    db.add(Employee(first_name="Chitra", email="chitra@karnex.in", employee_code="K3",
                    date_of_joining=date(2026, 9, 1), skills=["CAPL"], current_ctc=730000))
    db.add(Candidate(first_name="Old", last_name="Record", email="old@x.com", cv_url="/api/crm-files/x.pdf"))
    db.flush()
    out = bi.insights(db, today=date(2026, 11, 25))
    assert out["cost"]["people"] == 1 and out["cost"]["per_day"] == 2000.0 and out["over_30"]
    assert tm.ready_to_place(db)["rows"] == []
    f = tm.freshness(db, now=datetime(2027, 6, 1, tzinfo=timezone.utc))
    assert f["meta"]["counts"]["any"] >= 1
