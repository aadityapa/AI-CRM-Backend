"""Bench & Deployed ▸ Training plans — one row a person (10 Dec 2026)."""
from services.training_learning import LEARNER_STATES, learner_state


def test_where_a_person_stands():
    assert learner_state(active=1, completed=0, overdue=True, percent=40, tests=2) == "overdue"
    assert learner_state(active=1, completed=0, overdue=False, percent=0, tests=0) == "not_started"
    assert learner_state(active=1, completed=0, overdue=False, percent=0, tests=1) == "in_progress"
    assert learner_state(active=2, completed=1, overdue=False, percent=55, tests=4) == "in_progress"
    assert learner_state(active=0, completed=2, overdue=False, percent=100, tests=9) == "completed"
    assert set(LEARNER_STATES) == {"overdue", "in_progress", "not_started", "completed"}


def test_the_routes_exist():
    import inspect
    from routers.crm import learning, training_library
    assert "learners_overview" in inspect.getsource(training_library.learners)
    assert "team.team_ids" in inspect.getsource(learning.team_overview)


def test_the_hover_card_gets_each_module_and_file_without_urls():
    from services.training_learning import _module_brief
    m = {"module_id": 7, "position": 1, "title": "Android basics", "status": "open", "label": "1 of 2 files done",
         "minutes": None, "due_date": None, "overdue": False, "done_at": None, "opened_at": "2026-12-01T10:00:00",
         "files_done": 1, "files_total": 2, "final_test": False, "final_required": True, "final_waiting": False,
         "attempts": 0, "last_score": None, "best_score": None, "passed": None, "current_file": "b",
         "description": "long text",
         "files": [{"key": "a", "name": "DAY1.mp4", "kind": "video", "status": "done", "label": "Done · 80%",
                    "has_test": True, "test_waiting": False, "attempts": 1, "last_score": 80, "best_score": 80,
                    "passed": True, "opened_at": "2026-12-02T09:00:00", "done_at": "2026-12-03T11:00:00",
                    "url": "/signed"},
                   {"key": "b", "name": "DAY2.mp4", "kind": "video", "status": "open", "label": "Test being prepared",
                    "has_test": False, "test_waiting": True, "attempts": 0, "last_score": None, "best_score": None,
                    "passed": None, "opened_at": None, "done_at": None}]}
    b = _module_brief(m)
    assert "description" not in b and all("url" not in f for f in b["files"])
    assert b["last_activity"] == "2026-12-03T11:00:00"
    assert [f["name"] for f in b["files"]] == ["DAY1.mp4", "DAY2.mp4"]


def test_remind_routes_exist():
    import inspect
    from routers.crm import learning, training_library
    assert "learning.remind" in inspect.getsource(training_library.remind_learner)
    assert "team.member" in inspect.getsource(learning.remind_member)
