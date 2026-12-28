"""Reports ▸ RMG Productivity (24 Dec 2026).

User ask: the RMG's "Monthly Status & Progress Report" sheet, counted by Orbit,
"make sure data come correctly not any single mistake". Pinned: positions count
OPENINGS and past months replay the log; every figure equals the list behind it;
a test login never screens; typed figures are added and shown apart; months
before the history are None, never 0; only RMG / Admin / CEO.

Run:  cd backend && python -m pytest tests/test_rmg_productivity.py -q
"""
from __future__ import annotations

import inspect
import io
from datetime import date, datetime, timezone

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from tests.test_screening_desk import _position  # noqa: F401 — SQLite shims too

from crm_deps import CurrentUser
from models import (Candidate, CandidateProfile, CandidateProfileActivityLog, Customer, Employee, InterviewEvent,
                    OfferHistory, OfferStatus, PipelineStatus, POProjectAllocation, Project, PurchaseOrder, ProjectEmployee, Requirement,
                    RequirementActivityLog, RequirementPositionRequest, RequirementStatus, Role, RoleName, UserRole)
from models.base import Base, users_table_stub
from services import rmg_productivity as rp

AMIT, RAJU, TESTER, TA, ADMIN = 1, 2, 3, 4, 5
TODAY = date(2026, 12, 24)
NOW = datetime(2026, 12, 24, 9, tzinfo=timezone.utc)
NAMES = {AMIT: "Amit Yadav", RAJU: "Raju Gaikwad", TESTER: "Test RMG", TA: "Tara TA", ADMIN: "Asha Admin"}
amit = CurrentUser(id=AMIT, username="amit", full_name="Amit Yadav", roles={"RMG"})
admin = CurrentUser(id=ADMIN, username="admin", full_name="Asha Admin", roles={"Admin"})


@pytest.fixture()
def db(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    s = Session(bind=engine, future=True)
    for uid in NAMES:
        s.execute(users_table_stub.insert().values(id=uid))
    rmg = Role(name=RoleName.RMG)
    s.add(rmg)
    s.flush()
    s.add_all([UserRole(user_id=AMIT, role_id=rmg.id), UserRole(user_id=TESTER, role_id=rmg.id)])
    s.commit()
    monkeypatch.setattr(rp, "_users", lambda _db: {i: {"name": n, "email": f"{n.split()[0].lower()}@karnex.in"}
                                                   for i, n in NAMES.items()})
    yield s
    s.close()


def at(m, d, h=6):
    return datetime(2026, m, d, h, tzinfo=timezone.utc)


def pos(db, created, heads=1, status=RequirementStatus.IN_PROGRESS, customer="HARMAN", reviewer=AMIT):
    r = _position(db, customer=customer, status=status)
    r.no_of_positions, r.created_at, r.engineering_reviewed_by = heads, created, reviewer
    db.flush()
    return r


def rlog(db, r, action, comment, when):
    db.add(RequirementActivityLog(requirement_id=r.id, user_id=AMIT, action_type=action, comment=comment, timestamp=when))


def cand(db, r, name, **extra):
    c = Candidate(first_name=name, last_name="K", email=f"{name.lower()}@mail.com")
    db.add(c)
    db.flush()
    p = CandidateProfile(candidate_id=c.id, opportunity_id=r.opportunity_id, pipeline_status=PipelineStatus.SOURCING, **extra)
    db.add(p)
    db.flush()
    return p


def plog(db, p, uid, action, comment, when):
    db.add(CandidateProfileActivityLog(profile_id=p.id, user_id=uid, action_type=action, comment=comment, timestamp=when))


def screen(db, p, uid, when, verdict="Shortlisted", note="ok"):
    p.rmg_screening_status, p.rmg_screening_by, p.rmg_screening_at, p.rmg_screening_note = verdict, uid, when, note
    plog(db, p, uid, "RMG_SCREENING", f"RMG screening: {verdict} by {NAMES[uid]} — {note}", when)


def rep(db, month="2026-11", person=None, user=admin):
    db.commit()
    return rp.report(db, month, person, user, today=TODAY, now=NOW)


def m(r, key):
    return next(x for x in r["metrics"] if x["key"] == key)


# ------------------------------------------------------------------ pure

def test_months_and_the_financial_year():
    x = rp.M.parse("2026-02", TODAY)
    assert x.fy_start.key == "2025-04" and x.last == date(2026, 2, 28) and x.shift(-2).key == "2025-12"
    for bad in ("2026-13", "nov", "2027-01"):
        with pytest.raises(HTTPException):
            rp.M.parse(bad, TODAY)
    assert rp.day_of(datetime(2026, 10, 31, 19, 0, tzinfo=timezone.utc)) == date(2026, 11, 1)  # 00:30 IST


def test_a_log_row_reads_into_before_and_after():
    es = rp.event_states
    assert es("OPPORTUNITY_STAGE", "Opportunity moved to Closed Lost — sourcing status In Progress → Cancelled: lost") == ("open", "cancelled")
    assert es("CANCELLED", "Cancelled (was On_Hold)") == ("held", "cancelled")
    assert es("RESUMED", "Sourcing resumed (In_Progress)") == ("held", "open")
    assert es("PRIORITY", "High") is None
    ev = [(date(2026, 11, 5), "open", "held"), (date(2026, 12, 2), "held", "open")]
    born = date(2026, 9, 1)
    assert rp.state_at(born, "open", ev, date(2026, 10, 31)) == "open"
    assert rp.state_at(born, "open", ev, date(2026, 11, 30)) == "held"
    assert rp.state_at(born, "open", ev, date(2026, 12, 24)) == "open"
    assert rp.state_at(born, "open", ev, date(2026, 8, 31)) is None
    assert rp.openings_at(5, [(date(2026, 11, 10), 2)], date(2026, 11, 9)) == 2
    assert rp.openings_at(5, [(date(2026, 11, 10), 2)], date(2026, 11, 10)) == 5


def test_reasons_are_read_from_what_was_written():
    assert rp.reason_of("Expected CTC too high") == "Budget / CTC"
    assert rp.reason_of("90 days notice") == "Notice period / availability"
    assert rp.reason_of("No AUTOSAR skills") == "Skills do not match"
    assert rp.reason_of("") == "No reason written" and rp.reason_of("see mail") == "Other"


# ------------------------------------------------------------------ positions

def test_positions_count_openings_and_past_months_do_not_change(db):
    first = pos(db, at(9, 8), 1)
    rlog(db, first, "CREATED", "Created", at(9, 8))
    a = pos(db, at(11, 3), 4)                                                   # new, open
    b = pos(db, at(10, 1), 3, RequirementStatus.IN_PROGRESS)                    # held in Nov, resumed in Dec
    rlog(db, b, "ON_HOLD", "Sourcing put on hold: budget", at(11, 20))
    rlog(db, b, "RESUMED", "Sourcing resumed (In_Progress)", at(12, 2))
    c = pos(db, at(10, 1), 2, RequirementStatus.CLOSED)
    rlog(db, c, "CLOSED", "Closed (was In_Progress)", at(11, 12))
    d = pos(db, at(11, 4), 6)                                                   # headcount raised 5 → 6 in December
    db.add(RequirementPositionRequest(requirement_id=d.id, from_positions=5, to_positions=6, status="Approved",
                                      reason="customer asked", requested_by=AMIT, decided_at=at(12, 5)))
    w = pos(db, at(11, 5), 7, RequirementStatus.PENDING_ENGINEERING_REVIEW)
    j = cand(db, a, "Joe", karnex_onboarding_date=date(2026, 11, 25))
    j.pipeline_status = PipelineStatus.JOINED
    plog(db, j, TA, "STATUS_CHANGE", "Preboarding -> Joined: done", at(11, 25))
    r = rep(db)
    assert m(r, "new_positions")["value"] == 4 + 5 + 7 and m(r, "new_positions")["sub"] == "in 3 positions"
    assert m(r, "closed")["value"] == 2
    assert m(r, "held")["value"] == 3 and m(r, "held")["to_date"] == 3
    assert m(r, "open_end")["value"] == 1 + (4 - 1) + 5
    assert "7 more waiting for RMG approval" in m(r, "open_end")["sub"]
    assert m(r, "days_to_fill")["value"] == 22.0
    dec = rep(db, "2026-12")
    assert m(dec, "held")["value"] == 0 and m(dec, "held")["previous"] == 3
    assert m(dec, "open_end")["value"] == 1 + 3 + 3 + 6
    assert w.id


def test_before_the_history_the_figure_is_not_available_never_zero(db):
    r1 = pos(db, at(3, 1), 2)
    rlog(db, r1, "CREATED", "Created", at(9, 8))
    aug, sep = rep(db, "2026-08"), rep(db, "2026-09")
    assert m(aug, "open_end")["value"] is None and m(aug, "closed")["available"] is False
    assert m(sep, "open_end")["value"] == 2 and m(sep, "closed")["value"] == 0
    assert m(aug, "new_positions")["value"] is None and m(aug, "screened")["value"] is None
    assert m(aug, "bench")["value"] == 0                                         # employees need no log
    assert m(sep, "closed")["from"] == "2026-09-08" and m(sep, "closed")["change"] is None
    assert rp.details(db, "closed", "2026-08", None, today=TODAY, now=NOW)["rows"] == []


# ------------------------------------------------------------------ candidates

def _funnel(db):
    r = pos(db, at(11, 1), 2)
    rlog(db, r, "CREATED", "x", at(9, 8))
    a, b, c, d, e = (cand(db, r, n) for n in ("Anil", "Bala", "Chitra", "Deepa", "Esha"))
    screen(db, a, AMIT, at(11, 3)); screen(db, b, RAJU, at(11, 4)); screen(db, d, TESTER, at(11, 4))
    screen(db, c, AMIT, at(11, 5), "Rejected", "Expected CTC too high")
    # Screened twice in the month and re-applied later: ONE, and the log keeps it.
    screen(db, e, AMIT, at(11, 5)); screen(db, e, AMIT, at(11, 6))
    e.rmg_screening_status = e.rmg_screening_by = e.rmg_screening_at = None
    a.customer_submission_date = b.customer_submission_date = date(2026, 11, 8)
    plog(db, a, TA, "STATUS_CHANGE", "Customer_Screening -> Customer_Interview: ok", at(11, 10))
    plog(db, a, TA, "STATUS_CHANGE", "L2_Feedback -> Shortlisted: selected", at(11, 18))
    plog(db, a, TA, "STATUS_CHANGE", "L2_Feedback -> Shortlisted: again", at(11, 19))
    plog(db, a, TA, "STATUS_CHANGE", "Preboarding -> Rejected: took another offer", at(11, 28))
    plog(db, b, TA, "STATUS_CHANGE", "Customer_Screening -> Customer_Screen_Rejected: skills not matching", at(11, 12))
    plog(db, e, TA, "STATUS_CHANGE", "Sourcing -> Rejected: TA's own", at(11, 20))
    db.add(OfferHistory(profile_id=a.id, offer_date=date(2026, 11, 20), ctc=1, status=OfferStatus.ACCEPTED))
    db.add(OfferHistory(profile_id=b.id, offer_date=date(2026, 11, 20), ctc=1, status=OfferStatus.PENDING))
    db.add_all([
        InterviewEvent(profile_id=a.id, kind="L1_Interview", scheduled_at=at(11, 5), status="Completed", result="Hire", interviewer="Amit Yadav"),
        InterviewEvent(profile_id=b.id, kind="L2_F2F", scheduled_at=at(11, 6), status="Scheduled", interviewer="Raju  Gaikwad"),
        InterviewEvent(profile_id=b.id, kind="L1_Interview", scheduled_at=at(11, 6), status="No Show", interviewer="Raju Gaikwad"),
        InterviewEvent(profile_id=a.id, kind="Customer_Interview", scheduled_at=at(11, 15), status="Completed", result="Hire"),
        InterviewEvent(profile_id=a.id, kind="Customer_L2", scheduled_at=at(12, 30), status="Scheduled"),
    ])
    return r, a, b, c, d, e


def test_the_funnel_and_who_did_it(db):
    _funnel(db)
    r = rep(db)
    got = {k: m(r, k)["value"] for k in ("screened", "interviews", "submitted", "shortlisted", "customer_interviews",
                                         "selected", "offers", "dropouts", "rejected", "worked_on")}
    assert got == {"screened": 4, "interviews": 2, "submitted": 2, "shortlisted": 1, "customer_interviews": 1,
                   "selected": 1, "offers": 1, "dropouts": 1, "rejected": 3, "worked_on": 2}
    assert m(r, "interviews")["sub"] == "1 without feedback"
    assert m(r, "days_to_submit")["value"] == 7.0
    assert [p["name"] for p in r["people"]] == ["Amit Yadav", "Raju Gaikwad"]        # Test RMG is nobody
    assert [p["is_rmg"] for p in r["people"]] == [True, False]
    mine = rep(db, person=AMIT)
    assert m(mine, "screened")["value"] == 3 and m(mine, "submitted")["value"] == 1 and m(mine, "interviews")["value"] == 1
    assert m(mine, "deployed")["sub"].startswith("whole team")
    reasons = {x["reason"]: x["count"] for x in r["reasons"]["items"]}
    assert reasons == {"Budget / CTC": 1, "Skills do not match": 1, "Candidate not interested": 1}
    assert r["reasons"]["sides"] == {"RMG": 1, "Customer": 1, "HR": 1}
    ratio = {x["key"]: x["value"] for x in r["ratios"]}
    assert ratio == {"shortlist_rate": 50.0, "selection_rate": 50.0, "joining_rate": 0.0}


def test_every_figure_equals_the_list_behind_it(db):
    _funnel(db)
    rp.save_entry(db, amit, "2026-11", None, {"shortlisted": 25, "visits": 2}, {}, today=TODAY)
    r = rep(db)
    for person in (None, AMIT, RAJU):
        page = rep(db, person=person)
        for x in page["metrics"]:
            for scope, want in (("month", x["value"]), ("previous", x["previous"]), ("to_date", x["to_date"])):
                d = rp.details(db, x["key"], "2026-11", person, scope, today=TODAY, now=NOW)
                assert d["total"] == want, (x["key"], scope, person)
                if x["rule"] != "avg" and want is not None:
                    assert sum(i["n"] for i in d["rows"]) + sum(a["n"] for a in d["added"]) == want, x["key"]
    row = rp.details(db, "screened", "2026-11", None, today=TODAY, now=NOW)["rows"][0]
    assert row["title"].endswith(" K") and row["path"].startswith("profiles/") and row["by"] and row["customer"] == "HARMAN"
    assert r["trend"][-1]["screened"] == m(r, "screened")["value"] and len(r["trend"]) == 12


# ------------------------------------------------------------------ resources

def test_bench_and_deployed_on_a_past_day_and_today(db):
    from services import bench_desk
    pos(db, at(9, 8))
    cust = Customer(name="VISTEON"); db.add(cust); db.flush()
    p1, p2 = Project(customer_id=cust.id, name="IVI"), Project(customer_id=cust.id, name="ABS", end_date=date(2027, 1, 31))
    db.add_all([p1, p2]); db.flush()
    def emp(n, joined, **k):
        e = Employee(first_name=n, email=f"{n}@karnex.in", employee_code=n, date_of_joining=joined, **k)
        db.add(e); db.flush(); return e
    a, b = emp("A", date(2025, 1, 1)), emp("B", date(2025, 1, 1))
    c = emp("C", date(2026, 12, 1))                                              # joined after November
    gone = emp("G", date(2025, 1, 1), last_working_day=date(2026, 12, 10), is_active=False)
    left = emp("L", date(2025, 1, 1), last_working_day=date(2026, 11, 14), is_active=False)
    db.add_all([
        ProjectEmployee(project_id=p1.id, employee_id=a.id, billing_rate=1, onboarding_date=date(2025, 2, 1), exit_date=date(2026, 12, 5), is_exit=True, is_active=False),
        ProjectEmployee(project_id=p2.id, employee_id=b.id, billing_rate=1, onboarding_date=date(2026, 12, 10)),
    ])
    nov, dec = rep(db), rep(db, "2026-12")
    v = lambda r, k: m(r, k)["value"]
    assert (v(nov, "deployed"), v(nov, "bench"), v(nov, "bench_long"), v(nov, "exits")) == (1, 2, 2, 1)
    assert (v(dec, "deployed"), v(dec, "bench"), v(dec, "bench_long"), v(dec, "exits")) == (1, 2, 0, 1)
    assert v(dec, "ending") == 1 and v(nov, "ending") == 1
    # A project whose purchase order ends is named beside the count, not in it.
    po = PurchaseOrder(po_number="PO1", customer_id=cust.id, end_date=date(2027, 1, 15), total_value=1, balance_value=1)
    db.add(po); db.flush()
    db.add_all([POProjectAllocation(po_id=po.id, project_id=p1.id, allocated_amount=1),
                ProjectEmployee(project_id=p1.id, employee_id=c.id, billing_rate=1, onboarding_date=date(2026, 12, 20))])
    dec = rep(db, "2026-12")
    assert v(dec, "deployed") == 2 and v(dec, "ending") == 1
    assert m(dec, "ending")["sub"] == "1 more where only the purchase order ends"
    counts = bench_desk.people(db, "bench", today=TODAY)["counts"]
    assert (counts["deployed"], counts["bench"]) == (v(dec, "deployed"), v(dec, "bench"))
    assert c.id and gone.id and left.id


# ------------------------------------------------------------------ typed figures

def test_typed_figures_are_added_and_shown_apart(db):
    _funnel(db)
    assert m(rep(db), "visits")["value"] is None and m(rep(db), "visits")["sub"] == "Not added yet"
    rp.save_entry(db, amit, "2026-11", None, {"shortlisted": 25, "visits": 0, "interviews": None}, {"plan": " Hire 5 "}, today=TODAY)
    r = rep(db)
    s = m(r, "shortlisted")
    assert s["value"] == 26 and s["in_orbit"] == 1 and s["added"] == [{"user_id": AMIT, "name": "Amit Yadav", "n": 25}]
    assert m(r, "visits")["value"] == 0                                          # typed zero is a zero
    assert r["entries"][0]["notes"] == {"plan": "Hire 5"} and "interviews" not in r["entries"][0]["numbers"]
    assert m(rep(db, person=RAJU), "shortlisted")["value"] == 0                   # Amit's own, not Raju's
    # Saving again replaces; nothing piles up.
    rp.save_entry(db, amit, "2026-11", None, {"shortlisted": 3}, {}, today=TODAY)
    assert m(rep(db), "shortlisted")["value"] == 4 and m(rep(db), "visits")["value"] is None
    assert db.execute(sa.text("select count(*) from user_table_preferences")).scalar() == 1


def test_who_may_type_what(db):
    ok = dict(today=TODAY)
    with pytest.raises(HTTPException) as e:
        rp.save_entry(db, amit, "2026-11", RAJU, {"visits": 1}, {}, **ok)
    assert e.value.status_code == 403
    for numbers in ({"screened": 5}, {"visits": -1}, {"visits": True}, {"visits": 100000}):
        with pytest.raises(HTTPException) as e:
            rp.save_entry(db, amit, "2026-11", None, numbers, {}, **ok)
        assert e.value.status_code == 400
    with pytest.raises(HTTPException):
        rp.save_entry(db, admin, "2026-11", None, {"visits": 1}, {}, **ok)       # Admin must name the RMG person
    rp.save_entry(db, admin, "2026-11", AMIT, {"visits": 1}, {}, **ok)
    assert m(rep(db), "visits")["value"] == 1
    assert rep(db, user=amit)["can_add_for"] == [AMIT] and AMIT in rep(db)["can_add_for"]


# ------------------------------------------------------------------ gate + Excel

def test_only_rmg_admin_and_ceo(db):
    from routers.crm import reports
    gate = reports.RMG_PRODUCTIVITY
    for role in ("RMG", "Admin", "CEO"):
        gate(user=CurrentUser(id=1, username="u", full_name="U", roles={role}))
    for role in ("GM", "TA", "Sales", "Sales_Head", "HR", "Finance"):
        with pytest.raises(HTTPException) as e:
            gate(user=CurrentUser(id=1, username="u", full_name="U", roles={role}))
        assert e.value.status_code == 403
    src = inspect.getsource(reports)
    # five for RMG + Admin / CEO; the two "names" routes are Admin / CEO only (tested below)
    assert src.count("Depends(RMG_PRODUCTIVITY)") == 5 == src.count('"/rmg-productivity') - 2


def test_the_excel_has_the_sheet_s_rows_and_the_same_figures(db):
    from openpyxl import load_workbook
    _funnel(db)
    rp.save_entry(db, amit, "2026-11", None, {"shortlisted": 25}, {"plan": "=1+1"}, today=TODAY)
    db.commit()
    book = rp.build(db, rp.M.parse("2026-11", TODAY), today=TODAY, now=NOW)
    wb = load_workbook(io.BytesIO(rp.workbook(book, None)))
    assert wb.sheetnames == ["Dashboard", "Monthly Data", "Person by person", "How it is counted"]
    rows = {r[0].value: [c.value for c in r] for r in wb["Dashboard"].iter_rows(max_col=6)}
    page = rep(db)
    for x in page["metrics"]:
        assert rows[x["label"]][1] == ("—" if x["value"] is None else x["value"]), x["key"]
    assert "1 in Orbit + 25 added by Amit Yadav" in rows["Profiles shortlisted by customer"][5]
    assert not str(rows["Plan for next month"][1]).startswith("=")
    assert len(wb["Dashboard"]._charts) == 1
    assert wb["Monthly Data"].max_column == 13


# ------------------------------------------------------------------ 24 Dec, check before the deploy

def test_one_offer_is_counted_once_even_when_hr_types_the_ctc_next_month(db):
    r = pos(db, at(10, 1))
    p = cand(db, r, "Ravi", hr_offered_at=at(12, 3))
    screen(db, p, AMIT, at(10, 5))
    db.add(OfferHistory(profile_id=p.id, ctc=900000, offer_date=date(2026, 11, 20), status=OfferStatus.ACCEPTED))
    only_hr = cand(db, r, "Sita", hr_offered_at=at(12, 4))
    screen(db, only_hr, AMIT, at(10, 6))
    assert m(rep(db), "offers")["value"] == 1
    december = m(rep(db, "2026-12"), "offers")
    assert (december["value"], december["to_date"]) == (1, 2)     # Ravi in Nov, Sita in Dec


def test_a_person_can_be_opened_in_every_month(db):
    r = pos(db, at(9, 1))
    screen(db, cand(db, r, "Old"), AMIT, at(9, 5))
    screen(db, cand(db, r, "New"), RAJU, at(12, 5))               # Raju: not RMG, first screened in December
    assert m(rep(db, "2026-12", RAJU), "screened")["value"] == 1
    assert m(rep(db, "2026-11", RAJU), "screened")["value"] == 0  # was 404


def test_a_note_starting_with_a_dash_prints_as_typed_and_never_as_a_formula(db):
    import openpyxl
    r = pos(db, at(9, 1))
    screen(db, cand(db, r, "Old"), AMIT, at(9, 5))
    rp.save_entry(db, amit, "2026-11", None, {}, {"plan": "- close 5 positions", "support": "=1+1"}, today=TODAY)
    db.commit()
    ws = openpyxl.load_workbook(io.BytesIO(rp.workbook(rp.build(db, rp.M(2026, 11), today=TODAY, now=NOW), AMIT)))["Dashboard"]
    cells = {c.value: c.data_type for row in ws.iter_rows() for c in row if c.value is not None}
    assert cells["- close 5 positions"] == "s" and "f" not in cells.values()


def test_an_approved_offer_counts_before_the_person_joins(db):
    """Orbit keeps the offer row Pending until the joining, so the approval is what counts."""
    r = pos(db, at(9, 1))
    for name, sent_back in (("Ravi", False), ("Sita", True)):
        p = cand(db, r, name)
        screen(db, p, AMIT, at(9, 5))
        db.add(OfferHistory(profile_id=p.id, ctc=900000, offer_date=date(2026, 10, 30), status=OfferStatus.PENDING))
        plog(db, p, ADMIN, "STATUS_CHANGE", "Customer_Approval -> Shortlisted: rate too high" if sent_back
             else "Customer_Approval -> HR_Screening: ok", at(11, 3))
    x = rep(db)
    assert m(x, "offers")["value"] == 1 and m(rep(db, "2026-10"), "offers")["value"] == 0
    joined = next(q for q in x["ratios"] if q["key"] == "joining_rate")
    assert joined["value"] == 0.0 and joined["of"] == [0, 1]


# ------------------------------------------------------------------ Admin chooses the names

def _names(db):
    return rp.names_page(db, today=TODAY, now=NOW)


def test_admin_takes_a_name_out_and_the_work_stays_in_the_total(db):
    r = pos(db, at(11, 1))
    for i, uid in enumerate((AMIT, RAJU, RAJU)):
        screen(db, cand(db, r, f"C{i}"), uid, at(11, 5))
    before = rep(db)
    assert {p["user_id"] for p in before["people"]} == {AMIT, RAJU} and before["can_manage_names"] is True
    assert rep(db, user=amit)["can_manage_names"] is False
    rp.save_names(db, admin, [RAJU], [])
    after = rep(db)
    assert [p["user_id"] for p in after["people"]] == [AMIT]
    assert m(after, "screened")["value"] == m(before, "screened")["value"] == 3   # the team figure does not move
    with pytest.raises(HTTPException) as e:
        rep(db, person=RAJU)
    assert e.value.status_code == 404
    row = next(p for p in _names(db)["people"] if p["user_id"] == RAJU)
    assert row["shown"] is False and row["automatic"] and row["screened"] == 2    # still there to put back
    rp.save_names(db, admin, [], [])
    assert {p["user_id"] for p in rep(db)["people"]} == {AMIT, RAJU}


def test_admin_puts_a_name_in_and_test_logins_are_never_offered(db):
    page = _names(db)
    assert [p["user_id"] for p in page["people"]] == [AMIT]
    assert {o["user_id"] for o in page["others"]} == {RAJU, TA, ADMIN}            # not the Test login
    rp.save_names(db, admin, [], [TA])
    tara = next(p for p in rep(db)["people"] if p["user_id"] == TA)
    assert tara["put_in"] is True and tara["is_rmg"] is False
    assert TA not in {o["user_id"] for o in _names(db)["others"]}


def test_names_are_checked_logged_and_admin_only(db):
    for hidden, added in (([999], []), ([AMIT], [AMIT])):
        with pytest.raises(HTTPException) as e:
            rp.save_names(db, admin, hidden, added)
        assert e.value.status_code == 400
    rp.save_names(db, admin, [RAJU], [TA])
    from models import UserAccessLog
    log = db.execute(sa.select(UserAccessLog)).scalars().all()
    assert [x.action for x in log] == ["settings.rmg_names"]
    assert "Raju Gaikwad" in log[0].summary and "Tara TA" in log[0].summary
    rp.save_names(db, admin, [RAJU], [TA])                                        # nothing changed, nothing logged
    assert len(db.execute(sa.select(UserAccessLog)).scalars().all()) == 1
    from routers.crm import reports
    src = inspect.getsource(reports)
    for name in ("def rmg_productivity_names", "def rmg_productivity_save_names"):
        assert "Depends(role_required())" in src[src.index(name):][:300]
