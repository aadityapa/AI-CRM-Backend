"""Targets for the TA team, set by RMG (24 Dec 2026).

Pinned: only RMG / Admin / CEO set them, a TA sees only their own; the count is
the Recruiter Productivity report's own count; a blank unit is worked out from
the others and never becomes a fraction; past months keep the target they had;
nobody is "behind" on work a running day still has time for.

Run:  cd backend && python -m pytest tests/test_ta_targets.py -q
"""
from __future__ import annotations

from datetime import date, datetime, timezone

import pytest
import sqlalchemy as sa
from fastapi import HTTPException

from tests.test_recruiter_productivity import ADMIN, OTHER_TA, RMG, TA, _candidacy, _log, _position, db  # noqa: F401

from crm_deps import CurrentUser
from models import Notification
from models.masters import UserTablePreference
from services import reports, ta_targets as tt
from services.requirement_assignments import ta_options

rmg = CurrentUser(id=RMG, username="amit", full_name="Amit Yadav", roles={"RMG"})
ta = CurrentUser(id=TA, username="tara", full_name="Tara TA", roles={"TA"})
sales = CurrentUser(id=ADMIN, username="s", full_name="Sam", roles={"Sales"})
#: Thursday 24 Dec 2026. December has 23 weekdays.
TODAY = date(2026, 12, 24)
CAL = tt.Calendar(frozenset({date(2026, 12, 25)}))
NONE = tt.Calendar(frozenset())


def on(d, h=6, m=12):
    return datetime(2026, m, d, h, tzinfo=timezone.utc)


def row(board, uid):
    return next(r for r in board["rows"] if r["user_id"] == uid)


def cell(board, uid, key):
    return row(board, uid)["figures"][key]


def test_a_blank_unit_is_worked_out_from_the_others():
    f = tt.target_for
    week, dec = (date(2026, 12, 14), date(2026, 12, 20)), (date(2026, 12, 1), date(2026, 12, 31))
    assert f({"day": 10}, "day", TODAY, TODAY, NONE) == 10
    assert f({"day": 10}, "week", *week, NONE) == 50 and f({"day": 10}, "month", *dec, NONE) == 230
    assert f({"day": 10}, "month", *dec, CAL) == 220                     # Christmas is a holiday
    assert f({"week": 50}, "day", TODAY, TODAY, NONE) == 10 and f({"week": 50}, "week", *week, NONE) == 50
    assert f({"month": 230}, "day", TODAY, TODAY, NONE) == 10 and f({"month": 230}, "week", *week, NONE) == 50
    # 2 joinings a month is not 0.1 a day.
    assert f({"month": 2}, "day", TODAY, TODAY, NONE) is None and f({"month": 2}, "week", *week, NONE) is None
    assert f({"month": 2}, "month", *dec, NONE) == 2
    # What was typed always wins; no target on a weekend or a holiday.
    assert f({"day": 10, "week": 40, "month": 150}, "week", *week, NONE) == 40
    assert f({"day": 10}, "day", date(2026, 12, 26), date(2026, 12, 26), NONE) is None
    assert f({"day": 10}, "day", date(2026, 12, 25), date(2026, 12, 25), CAL) is None
    # A weekly target stays whole in a week with a holiday, and is shared at the month's edge.
    xmas = (date(2026, 12, 21), date(2026, 12, 27))
    assert f({"week": 50}, "week", *xmas, CAL) == 50 and f({"day": 10}, "week", *xmas, CAL) == 40
    assert f({"week": 50}, "week", date(2026, 12, 28), date(2026, 12, 31), NONE) == 40


def test_periods():
    assert tt.span("week", TODAY) == (date(2026, 12, 21), date(2026, 12, 27))
    assert tt.span("quarter", TODAY) == (date(2026, 10, 1), date(2026, 12, 31))
    assert tt.span("year", TODAY) == (date(2026, 4, 1), date(2027, 3, 31)) == tt.span("year", date(2027, 2, 1))
    parts = tt.buckets("month", *tt.span("month", TODAY))
    assert [(a.day, b.day) for a, b, _ in parts] == [(1, 6), (7, 13), (14, 20), (21, 27), (28, 31)]


def test_a_running_day_is_never_behind_and_a_finished_one_is_judged():
    p = tt.progress
    assert p(0, 10, TODAY, TODAY, TODAY, NONE)["state"] == "on_track"
    assert p(9, 10, date(2026, 12, 23), date(2026, 12, 23), TODAY, NONE)["state"] == "missed"
    assert p(10, 10, TODAY, TODAY, TODAY, NONE)["state"] == "done"
    week = (date(2026, 12, 21), date(2026, 12, 27))                      # 3 of 5 days are over
    assert p(30, 50, *week, TODAY, NONE)["state"] == "on_track"
    late = p(29, 50, *week, TODAY, NONE)
    assert late["state"] == "behind" and late["to_go"] == 21 and late["per_day"] == 11
    assert p(5, None, *week, TODAY, NONE)["state"] is None


KEY = "sent_for_screening"


def months(first, n=1, **target):
    """The same target for n months in a row."""
    out, d = [], first
    for _ in range(n):
        out.append({"month": tt.month_key(d), "targets": {KEY: target} if target else {}})
        d = tt.next_month(d)
    return out


def sent(db, req, name, *when):  # noqa: F811
    p = _candidacy(db, req, name, applied=when[0])
    for w in when:
        _log(db, p.id, TA, "SENT_FOR_SCREENING", when=w)
    return p


DEC, JAN = date(2026, 12, 1), date(2027, 1, 1)


def test_only_profiles_sent_to_rmg_have_a_target():
    assert [f["label"] for f in tt.FIGURES] == ["Sent to RMG"]
    # What an earlier version saved on other figures is ignored, not shown.
    assert tt._own_figures({"versions": [{"from": "2026-12", "targets": {"joined": {"month": 2}, KEY: {"day": 5}}}]})["versions"][0]["targets"] == {KEY: {"day": 5}}


def test_the_count_is_the_reports_own_count(db):  # noqa: F811
    req = _position(db)
    for i, d in enumerate((21, 21, 22, 24, 10)):
        sent(db, req, f"C{i}", on(d, 8), on(d, 9))                       # the second one is a resend
    db.commit()
    tt.save(db, rmg, [TA, OTHER_TA], months(DEC, day=2), today=TODAY)
    db.commit()
    for view in tt.VIEWS:
        b = tt.board(db, rmg, view, today=TODAY)
        rows, _ = reports.recruiter_productivity_report(db, date.fromisoformat(b["from"]), date.fromisoformat(b["to"]))
        same = {r["user_id"]: r for r in rows}
        for uid in (TA, OTHER_TA):
            assert cell(b, uid, KEY)["actual"] == same[uid][KEY], (view, uid)
    week = tt.board(db, rmg, "week", today=TODAY)
    c = cell(week, TA, KEY)
    assert (c["actual"], c["target"], c["state"]) == (4, 10, "behind")
    assert [p["actual"] for p in c["parts"]] == [2, 1, 0, 1, 0, 0, 0]
    assert [p["target"] for p in c["parts"]] == [2, 2, 2, 2, 2, None, None]
    assert [p["state"] for p in c["parts"]][:5] == ["done", "missed", "missed", "on_track", "ahead"]
    assert week["totals"][KEY] == {"target": 20, "actual": 4, "people": 2}
    month = tt.board(db, rmg, "month", today=TODAY)
    assert cell(month, TA, KEY)["target"] == 46 and sum(p["target"] for p in cell(month, TA, KEY)["parts"]) == 46


def test_past_months_keep_their_target_and_older_work_is_not_measured(db):  # noqa: F811
    req = _position(db)
    sent(db, req, "Oct", on(5, m=10)); sent(db, req, "Nov", on(5, m=11)); sent(db, req, "Dec", on(5))
    db.commit()
    tt.save(db, rmg, [TA], months(date(2026, 11, 1), month=10), today=date(2026, 11, 20))
    tt.save(db, rmg, [TA], months(DEC, month=40), today=TODAY)
    tt.save(db, rmg, [TA], months(JAN), today=TODAY)                     # no target from January
    db.commit()
    assert cell(tt.board(db, rmg, "month", date(2026, 11, 3), today=TODAY), TA, KEY)["target"] == 10
    assert cell(tt.board(db, rmg, "month", date(2026, 10, 3), today=TODAY), TA, KEY)["target"] is None
    q = cell(tt.board(db, rmg, "quarter", today=TODAY), TA, KEY)
    assert (q["target"], q["actual"], q["since"]) == (50, 2, "Nov 2026")  # October had no target
    assert cell(tt.board(db, rmg, "month", today=date(2027, 1, 5)), TA, KEY)["target"] is None


def plan(db, uid=TA, today=TODAY):  # noqa: F811
    return [p["targets"].get(KEY, {}).get("month") for p in row(tt.board(db, rmg, "day", today=today), uid)["plan"]]


def test_the_next_six_months_can_be_set_at_once(db):  # noqa: F811
    tt.save(db, rmg, [TA], months(DEC, month=20), today=TODAY)
    # January to June, a number of its own for each month; July is back at 20.
    six = [{"month": f"2027-{m:02d}", "targets": {KEY: {"month": 100 + 10 * m}}} for m in range(1, 7)]
    done = tt.save(db, rmg, [TA], six, until_changed=False, today=TODAY)
    assert done["message"].endswith(", for Jan – Jun 2027")
    assert plan(db) == [20, 110, 120, 130, 140, 150, 160, 20, 20, 20, 20, 20]
    b = tt.board(db, rmg, "day", today=TODAY)
    assert [m["label"] for m in b["months"]][:2] == ["Dec 2026", "Jan 2027"] and len(b["months"]) == 12
    assert cell(tt.board(db, rmg, "month", today=date(2027, 3, 9)), TA, KEY)["target"] == 130
    # Two of them changed later: the rest of the plan stays.
    tt.save(db, rmg, [TA], months(date(2027, 2, 1), 2, month=90), until_changed=False, today=TODAY)
    assert plan(db) == [20, 110, 90, 90, 140, 150, 160, 20, 20, 20, 20, 20]
    # "Until I change it" replaces everything after it.
    tt.save(db, rmg, [TA], months(date(2027, 4, 1), month=70), today=TODAY)
    assert plan(db) == [20, 110, 90, 90] + [70] * 8
    assert tt.save(db, rmg, [TA], months(date(2027, 4, 1), 3, month=70), until_changed=False, today=TODAY)["message"] == "Nothing changed"
    # A first plan with an end leaves nothing after it.
    tt.save(db, rmg, [OTHER_TA], months(JAN, 6, month=50), until_changed=False, today=TODAY)
    assert plan(db, OTHER_TA) == [None] + [50] * 6 + [None] * 5
    # A blank month inside the plan is a month without a target.
    tt.save(db, rmg, [OTHER_TA], months(date(2027, 3, 1)), until_changed=False, today=TODAY)
    assert plan(db, OTHER_TA) == [None, 50, 50, None, 50, 50, 50] + [None] * 5


def test_months_that_are_over_too_far_or_with_a_gap_are_refused():
    ok = months(JAN, 2, day=5)
    assert [m for m, _ in tt.clean_plan(ok[::-1], TODAY)] == [JAN, date(2027, 2, 1)]
    for bad in ([], months(date(2026, 11, 1), day=5), months(date(2027, 12, 1), day=5), [ok[0], ok[0]],
                [ok[0], *months(date(2027, 3, 1), day=5)], [{"month": "x"}]):
        with pytest.raises(HTTPException) as e:
            tt.clean_plan(bad, TODAY)
        assert e.value.status_code == 400


def test_who_may_set_and_who_may_see(db):  # noqa: F811
    good = months(DEC, day=5)
    for user in (ta, sales):
        with pytest.raises(HTTPException) as e:
            tt.save(db, user, [TA], good, today=TODAY)
        assert e.value.status_code == 403
    with pytest.raises(HTTPException) as e:
        tt.board(db, sales, "day", today=TODAY)
    assert e.value.status_code == 403
    assert {r["user_id"] for r in tt.board(db, rmg, "day", today=TODAY)["rows"]} == {o["id"] for o in ta_options(db)} == {TA, OTHER_TA}
    own = tt.board(db, ta, "day", today=TODAY)
    assert [r["user_id"] for r in own["rows"]] == [TA] and own["can_set"] is False and own["whole_team"] is False
    other = [{"month": "2026-12", "targets": {"applied": {"day": 1}}}]
    for ids, plan_ in (([RMG], good), ([], good), ([TA], months(DEC, day=0)), ([TA], months(DEC, day=60, week=50)),
                       ([TA], other), ([TA], months(DEC, year=9))):
        with pytest.raises(HTTPException) as e:
            tt.save(db, rmg, ids, plan_, today=TODAY)
        assert e.value.status_code == 400
    assert db.execute(sa.select(UserTablePreference)).first() is None


def test_the_tas_own_card(db):  # noqa: F811
    assert tt.mine(db, ta, today=TODAY) == {"has_targets": False, "figures": [], "coming": []}
    req = _position(db)
    sent(db, req, "A", on(24)); sent(db, req, "B", on(2))
    db.commit()
    first = tt.save(db, rmg, [TA], months(DEC, day=5), today=TODAY)
    assert first["changed"] == [TA] and first["message"].endswith("from Dec 2026")
    assert tt.save(db, rmg, [TA], months(DEC, day=5), today=TODAY)["message"] == "Nothing changed"
    tt.save(db, rmg, [TA], months(JAN, 3, day=8) + months(date(2027, 4, 1), day=9), until_changed=False, today=TODAY)
    bells = db.execute(sa.select(Notification.title, Notification.message).where(Notification.user_id == TA).order_by(Notification.id)).all()
    assert [b[0] for b in bells] == ["Your target from Dec 2026", "Your target for Jan – Apr 2027"]
    assert bells[0][1].endswith("set your target for profiles sent to RMG. 5 a day.")
    assert bells[1][1].endswith("Jan – Mar 2027: 8 a day · Apr 2027: 9 a day.")
    card = tt.mine(db, ta, today=TODAY)
    a = card["figures"][0]
    assert (a["day"]["actual"], a["day"]["target"], a["week"]["target"], a["month"]["actual"]) == (1, 5, 25, 2)
    assert card["set_by"] == "Amit Yadav"
    assert [c["label"] for c in card["coming"]] == ["Jan – Mar 2027", "Apr 2027"]


def test_the_routes_and_the_event_are_wired():
    from routers.crm import email_flows, reports as r
    assert any(e["event"] == tt.EVENT for e in email_flows.EVENTS)
    assert {"/ta-targets", "/ta-targets/mine"} <= {x.path.replace("/api/reports", "") for x in r.router.routes}
    r.TaTargetsIn(user_ids=[1], months=[{"month": "2027-01", "targets": {KEY: {"day": 5, "week": None}}}])
    from routers.crm.table_preferences import TABLE_REGISTRY
    assert tt.STORE_KEY not in TABLE_REGISTRY                               # a TA cannot write their own
