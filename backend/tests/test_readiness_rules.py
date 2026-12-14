"""The "ready for a project" meter (services/readiness_rules.py, 11 Dec 2026)."""
from services import readiness_rules as r


def test_nothing_done_is_getting_started():
    out = r.score({})
    assert out["total"] == 0 and out["level"]["key"] == "starting"
    assert len(out["next_steps"]) == 3
    assert sum(p["weight"] for p in out["parts"]) == 100


def test_a_ready_trainee():
    out = r.score({"courses_total": 2, "courses_percent": 100, "tests_taken": 6, "tests_average": 85,
                   "interviews_done": 1, "interview_best": 78, "skills_count": 6, "resume_percent": 100,
                   "mentor_rating": 4, "has_mentor": True})
    assert out["level"]["key"] == "ready" and out["total"] >= 75
    mentor = next(p for p in out["parts"] if p["key"] == "mentor")
    assert mentor["percent"] == 80


def test_almost_there_names_the_biggest_gain_first():
    out = r.score({"courses_total": 1, "courses_percent": 100, "tests_taken": 3, "tests_average": 90,
                   "skills_count": 5, "resume_percent": 100, "has_mentor": True, "mentor_rating": 5})
    assert out["level"]["key"] == "almost"
    assert "AI interview" in out["next_steps"][0]
