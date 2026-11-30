"""28 Nov 2026 — projects the employee recorded in My history count as time
NOT on the bench (reported: Avinash added Harman_Project Apr 2021 – Dec 2025
and still read "5.6 years on the bench")."""
from __future__ import annotations

from datetime import date

from tests.test_ta_decision import db  # noqa: F401
from models import Employee
from models.employee_portal import EmployeeCareerEntry
from services import bench_desk as bd
from services import employee_team

TODAY = date(2026, 11, 28)


def test_a_project_before_joining_never_opens_a_bench_period_before_joining():
    j = date(2025, 1, 1)
    p = bd.bench_periods(j, [(date(2020, 1, 1), date(2022, 12, 31))], TODAY)
    assert p == [{"start": j, "end": None, "days": (TODAY - j).days + 1}]


def test_recorded_projects_shorten_the_bench(db):
    mgr = Employee(first_name="Lead", email="lead@karnex.in", date_of_joining=date(2020, 1, 1))
    db.add(mgr); db.flush()
    av = Employee(first_name="Avinash", last_name="Mali", email="avinash@karnex.in",
                  date_of_joining=date(2021, 4, 19), reporting_manager_id=mgr.id)
    db.add(av); db.flush()
    before = bd.person(db, av.id, TODAY)
    assert before["bench_since"] == "2021-04-19"

    db.add_all([
        EmployeeCareerEntry(employee_id=av.id, kind="project", title="Harman_Project", organisation="Harman",
                            start_date=date(2021, 4, 1), end_date=date(2025, 12, 31), added_by_name="Avinash Mali"),
        # a job / education never counts
        EmployeeCareerEntry(employee_id=av.id, kind="employment", title="Old job",
                            start_date=date(2025, 12, 1), is_current=True),
    ])
    db.flush()
    p = bd.person(db, av.id, TODAY)
    assert p["bench_since"] == "2026-01-01"
    assert p["bench_days"] == (TODAY - date(2026, 1, 1)).days + 1
    assert p["own_projects_count"] == 1 and p["own_last_project"]["project"] == "Harman_Project"
    kinds = [(t["kind"], t["start"]) for t in p["timeline"]]
    assert ("own_project", "2021-04-01") in kinds and ("bench", "2026-01-01") in kinds
    assert ("bench", "2021-04-19") not in kinds
    own = next(t for t in p["timeline"] if t["kind"] == "own_project")
    assert own["recorded_by"] == "Avinash Mali" and not own["before_karnex"]

    # the RMG Bench list and the manager's team read the same figure
    row = next(r for r in bd.people(db, "bench", today=TODAY)["rows"] if r["id"] == av.id)
    assert row["bench_since"] == "2026-01-01"
    team = employee_team.team(db, mgr, today=TODAY)
    assert team["rows"][0]["bench_since"] == "2026-01-01"

    # still on a recorded project → no running bench
    db.add(EmployeeCareerEntry(employee_id=av.id, kind="project", title="Bosch ADAS", organisation="Bosch",
                               start_date=date(2026, 1, 5), is_current=True))
    db.flush()
    p = bd.person(db, av.id, TODAY)
    assert p["bench_days"] is None and p["own_current"][0]["project"] == "Bosch ADAS"
