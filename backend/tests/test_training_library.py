"""Training library — OneDrive courses, module tests, assigned training (3 Dec 2026).

Run:  cd backend && python -m pytest tests/test_training_library.py -q
"""
from __future__ import annotations

import json
from datetime import date, timedelta

import pytest
from fastapi import HTTPException

from crm_deps import CurrentUser
from models import Employee
from models.training_library import TrainingCourse, TrainingModule
from services import ms_graph
from services import training_assessments as tests
from services import training_learning as learning
from services import training_library as lib
from tests.test_customer_receipts import db  # noqa: F401 — fixture

RMG = CurrentUser(id=5, username="rmg", full_name="Riya RMG", roles={"RMG"})

QS = [{"q": "What does a pointer hold?", "options": ["An address", "A value", "A type"], "correct": 0,
       "why": "A pointer holds an address."},
      {"q": "Which keyword makes a variable read-only?", "options": ["static", "const", "volatile"], "correct": 1},
      {"q": "What is sizeof(char)?", "options": ["1", "2", "4"], "correct": 0}]


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setenv("AUTH_SECRET", "x" * 48)


def test_folder_names_kinds_and_signed_links():
    assert lib.module_folder("01 - Basics of C") == (1, "Basics of C")
    assert lib.module_folder("2) Pointers") == (2, "Pointers")
    assert lib.module_folder("Intro") == (None, "Intro")
    assert lib.file_kind("deck.PPTX") == "slides" and lib.file_kind("talk.mp4") == "video"
    assert lib.file_kind("noext", "application/pdf") == "pdf"
    url = lib.file_url(7, "abc", now=1000)
    exp, sig = url.split("exp=")[1].split("&sig=")
    assert lib.verify(7, "abc", exp, sig, now=1000)
    assert not lib.verify(8, "abc", exp, sig, now=1000)                 # another module
    assert not lib.verify(7, "abc", exp, sig, now=1000 + lib.SIGNED_TTL_S + lib.SIGNED_STEP_S + 1)   # expired


def test_questions_are_checked_parsed_and_scored():
    clean = tests.clean_questions(QS)
    assert len(clean) == 3 and all(q["id"] for q in clean)
    with pytest.raises(ValueError, match="pick the right answer"):
        tests.clean_questions([{"q": "Hello there?", "options": ["a", "b"], "correct": 5}])
    parsed = tests.parse_ai(json.dumps({"questions": QS + [{"q": "bad", "options": ["x"]}]}))
    assert len(parsed) == 3                                               # the bad one dropped
    assert "correct" not in tests.public_questions(clean)[0]
    res = tests.score(clean, {clean[0]["id"]: 0, clean[1]["id"]: 0}, 60)
    assert (res["correct"], res["total"], res["passed"]) == (1, 3, False) and res["score"] == 33.33


def test_unlock_order_follows_the_rule():
    rows = [{"id": 1, "status": "done", "passed": False}, {"id": 2, "status": "locked"}]
    assert learning.next_to_open(rows, require_pass=False) == 2
    assert learning.next_to_open(rows, require_pass=True) is None
    assert learning.next_to_open([{"id": 1, "status": "open"}, {"id": 2, "status": "locked"}], False) is None


def test_sync_reads_the_onedrive_tree(db, monkeypatch):  # noqa: F811
    tree = {
        "root": [{"id": "c1", "name": "Embedded C", "folder": True}, {"id": "x", "name": "readme.txt", "folder": False}],
        "c1": [{"id": "m2", "name": "02 - Pointers", "folder": True}, {"id": "m1", "name": "01 - Basics", "folder": True}],
        "m1": [{"id": "f1", "name": "basics.pdf", "folder": False, "size": 10, "mime": "application/pdf"}],
        "m2": [{"id": "f2", "name": "pointers.mp4", "folder": False, "size": 99, "mime": "video/mp4"},
               {"id": "s1", "name": "Extra", "folder": True}],
        "s1": [{"id": "f3", "name": "notes.docx", "folder": False}],
    }
    monkeypatch.setattr(lib, "onedrive_settings", lambda: {"owner": "p@karnex.in", "folder": "T", "link": ""})
    monkeypatch.setattr(ms_graph, "root_folder", lambda **k: {"drive_id": "d", "item_id": "root", "name": "T"})
    monkeypatch.setattr(ms_graph, "children", lambda d, i: [dict(x) for x in tree.get(i, [])])
    out = lib.sync_library(db, RMG)
    assert (out["courses"], out["modules"], out["files"]) == (1, 2, 3)
    course = db.query(TrainingCourse).one()
    mods = db.query(TrainingModule).order_by(TrainingModule.position).all()
    assert course.title == "Embedded C" and [m.title for m in mods] == ["Basics", "Pointers"]
    assert {f["name"] for f in mods[1].files} == {"pointers.mp4", "Extra/notes.docx"}
    first_id = mods[0].id
    tree["c1"] = [tree["c1"][1]]                                          # Pointers removed in OneDrive
    tree["m1"][0]["name"] = "basics-v2.pdf"
    lib.sync_library(db, RMG)
    db.expire_all()
    assert db.get(TrainingModule, first_id).files[0]["name"] == "basics-v2.pdf"   # same module kept
    assert db.query(TrainingModule).filter_by(title="Pointers").one().active is False


def _course(db):
    c = lib.create_course(db, RMG, title="Embedded C")
    m1 = lib.add_module(db, c, title="Basics")
    m2 = lib.add_module(db, c, title="Pointers")
    tests.save(db, m1, questions=QS, pass_mark=60)
    return c, m1, m2


def test_assign_learn_test_and_the_next_module_opens(db):  # noqa: F811
    c, m1, m2 = _course(db)
    emp = Employee(first_name="Avinash", last_name="Mali", email="avinash@karnex.in", is_active=True)
    db.add(emp); db.commit()
    a = learning.assign(db, RMG, emp, c, due_date=date.today() + timedelta(days=14))
    rows = learning.for_employee(db, emp.id, employee_view=True)
    mods = rows[0]["modules"]
    assert [m["status"] for m in mods] == ["open", "locked"]
    assert mods[0]["files"] == [] and mods[1]["files"] == []             # no files in these modules
    assert mods[0]["has_test"] is False                                   # draft — not given yet
    with pytest.raises(HTTPException, match="already has every module"):
        learning.assign(db, RMG, emp, c)
    with pytest.raises(HTTPException):
        learning.start_test(db, emp, mods[0]["id"])
    tests.approve(db, m1, RMG)
    with pytest.raises(HTTPException, match="Finish the module"):
        learning.open_module(db, emp, mods[1]["id"])
    started = learning.start_test(db, emp, mods[0]["id"])
    assert "correct" not in started["questions"][0]
    res = learning.submit_test(db, emp, started["attempt_id"], {})       # a fail still opens the next (rule)
    assert res["passed"] is False and res["next_module"] == "Pointers"
    rows = learning.for_employee(db, emp.id, employee_view=True)
    assert [m["status"] for m in rows[0]["modules"]] == ["done", "open"]
    learning.complete_module(db, emp, rows[0]["modules"][1]["id"])       # no test on module 2
    assert learning.for_employee(db, emp.id, employee_view=False)[0]["status"] == "Completed"
    again = learning.assign(db, RMG, emp, c)                             # a finished course can be given again
    assert again.id != a.id


def test_require_pass_keeps_the_next_module_locked(db):  # noqa: F811
    c, m1, _ = _course(db)
    tests.approve(db, m1, RMG)
    emp = Employee(first_name="A", last_name="B", email="ab@karnex.in", is_active=True)
    db.add(emp); db.commit()
    learning.assign(db, RMG, emp, c, require_pass=True)
    pid = learning.for_employee(db, emp.id, employee_view=True)[0]["modules"][0]["id"]
    t = learning.start_test(db, emp, pid)
    learning.submit_test(db, emp, t["attempt_id"], {})
    assert [m["status"] for m in learning.for_employee(db, emp.id, employee_view=True)[0]["modules"]] == ["open", "locked"]
    t = learning.start_test(db, emp, pid)
    q = {x["id"]: (0 if x["q"].startswith(("What does", "What is")) else 1) for x in t["questions"]}
    assert learning.submit_test(db, emp, t["attempt_id"], q)["passed"] is True
    assert [m["status"] for m in learning.for_employee(db, emp.id, employee_view=True)[0]["modules"]] == ["done", "open"]


def test_someone_elses_module_is_not_found(db):  # noqa: F811
    c, *_ = _course(db)
    a_emp = Employee(first_name="A", last_name="A", email="a@karnex.in", is_active=True)
    b_emp = Employee(first_name="B", last_name="B", email="b@karnex.in", is_active=True)
    db.add_all([a_emp, b_emp]); db.commit()
    learning.assign(db, RMG, a_emp, c)
    pid = learning.for_employee(db, a_emp.id, employee_view=True)[0]["modules"][0]["id"]
    with pytest.raises(HTTPException) as err:
        learning.open_module(db, b_emp, pid)
    assert err.value.status_code == 404


def _video(key, name):
    return {"key": key, "name": name, "kind": "video", "source": "upload", "mime": "video/mp4", "size": 1}


def _can_course(db):
    """CAN with three day videos (named so a plain sort would put DAY10 before DAY2) and CAN-TP."""
    c = lib.create_course(db, RMG, title="Embedded C")
    can = lib.add_module(db, c, title="CAN")
    can.files = [_video("k10", "CAN DAY10.mp4"), _video("k1", "CAN DAY1.mp4"), _video("k2", "CAN DAY2.mp4")]
    tp = lib.add_module(db, c, title="CAN-TP")
    tp.files = [_video("t1", "CANTP DAY1.mp4")]
    db.commit()
    for key in ("k1", "k2", "k10"):
        tests.save(db, can, questions=QS, pass_mark=60, file_key=key)
        tests.approve(db, can, RMG, key)
    return c, can, tp


def test_natural_file_order():
    assert [f["name"] for f in lib.ordered_files([{"name": "DAY10"}, {"name": "DAY2"}, {"name": "DAY1"}])] == \
        ["DAY1", "DAY2", "DAY10"]
    assert learning.file_statuses([{"status": "done"}, {"status": "locked"}, {"status": "open"}],
                                  unlocked=True, require_pass=False) == ["done", "open", "locked"]
    assert learning.file_statuses([{"status": "done", "passed": False}, {"status": "locked"}],
                                  unlocked=True, require_pass=True) == ["open", "locked"]


def test_files_open_one_by_one_and_the_next_module_waits_for_all(db):  # noqa: F811
    c, can, tp = _can_course(db)
    emp = Employee(first_name="Avinash", last_name="Mali", email="avm@karnex.in", is_active=True)
    db.add(emp); db.commit()
    learning.assign(db, RMG, emp, c)
    mod = learning.for_employee(db, emp.id, employee_view=True)[0]["modules"]
    files = mod[0]["files"]
    assert [f["name"] for f in files] == ["CAN DAY1.mp4", "CAN DAY2.mp4", "CAN DAY10.mp4"]
    assert [f["status"] for f in files] == ["open", "locked", "locked"]
    assert "url" in files[0] and "url" not in files[1] and "url" not in files[2]   # a locked file has no link
    assert mod[1]["status"] == "locked" and "url" not in mod[1]["files"][0]
    pid = mod[0]["id"]
    with pytest.raises(HTTPException, match="Finish the file before"):
        learning.start_test(db, emp, pid, "k2")
    with pytest.raises(HTTPException, match="has a test"):
        learning.complete_file(db, emp, pid, "k1")                        # a file with a test needs the test
    for key, nxt in (("k1", "CAN DAY2.mp4"), ("k2", "CAN DAY10.mp4")):
        t = learning.start_test(db, emp, pid, key)
        res = learning.submit_test(db, emp, t["attempt_id"], {})         # a fail still opens the next (rule)
        assert res["next_file"] == nxt and res["module_done"] is False
        mod = learning.for_employee(db, emp.id, employee_view=True)[0]["modules"]
        assert mod[1]["status"] == "locked"                              # CAN-TP waits for every CAN file
    t = learning.start_test(db, emp, pid, "k10")
    res = learning.submit_test(db, emp, t["attempt_id"], {})
    assert res["module_done"] is False and res["module_test_waiting"] is True   # 3 files → a module test
    tests.save(db, can, questions=QS, pass_mark=60)
    tests.approve(db, can, RMG)
    t = learning.start_test(db, emp, pid)
    res = learning.submit_test(db, emp, t["attempt_id"], {})
    assert res["module_done"] is True and res["next_module"] == "CAN-TP"
    mod = learning.for_employee(db, emp.id, employee_view=True)[0]["modules"]
    assert [m["status"] for m in mod] == ["done", "open"] and mod[0]["files_done"] == 3
    out = learning.complete_file(db, emp, mod[1]["id"], "t1")            # no test yet → waits, nothing moves
    assert out["test_waiting"] is True and out["course_done"] is False
    f1 = learning.for_employee(db, emp.id, employee_view=True)[0]["modules"][1]["files"][0]
    assert f1["status"] == "open" and f1["test_waiting"] is True and f1["label"] == "Test being prepared"
    tests.save(db, tp, questions=QS, pass_mark=60, file_key="t1")
    tests.approve(db, tp, RMG, "t1")
    assert learning.tell_test_ready(db, tp, "t1") == 1
    t = learning.start_test(db, emp, mod[1]["id"], "t1")
    out = learning.submit_test(db, emp, t["attempt_id"], {})
    assert out["course_done"] is True


def test_progress_from_the_old_rule_relocks(db):  # noqa: F811
    c, can, tp = _can_course(db)
    emp = Employee(first_name="Old", last_name="Rule", email="old@karnex.in", is_active=True)
    db.add(emp); db.commit()
    learning.assign(db, RMG, emp, c)
    from models.training_library import TrainingProgress
    rows = db.query(TrainingProgress).order_by(TrainingProgress.position).all()
    rows[0].status, rows[1].status = "done", "open"                       # what the 3 Dec rule left behind
    db.commit()
    mod = learning.for_employee(db, emp.id, employee_view=True)[0]["modules"]
    assert [m["status"] for m in mod] == ["open", "locked"]
    assert [f["status"] for f in mod[0]["files"]] == ["open", "locked", "locked"]


def test_graph_is_explicit_about_missing_setup(monkeypatch):
    for k in ms_graph.ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    assert not ms_graph.configured() and ms_graph.missing_env() == list(ms_graph.ENV_KEYS)
    with pytest.raises(ms_graph.GraphError, match="not connected"):
        ms_graph.token()
    assert ms_graph.share_id("https://x/y").startswith("u!")


def test_text_from_office_files():
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("ppt/slides/slide2.xml", "<p><a:t>Second</a:t></p>")
        z.writestr("ppt/slides/slide1.xml", "<p><a:t>Hello</a:t><a:t>CAN</a:t></p>")
    assert lib.text_from_bytes("deck.pptx", buf.getvalue()) == "[Slide 1] Hello CAN\n[Slide 2] Second"


# ------------------------------------------------------------------ the module test (6 Dec 2026)
def _ai_q(n, tag):
    return [{"q": f"{tag} question {i}?", "options": ["a", "b", "c", "d"], "correct": 0, "why": "w"}
            for i in range(n)]


def test_module_test_writes_five_new_questions_per_file(db, monkeypatch):  # noqa: F811
    c, can, tp = _can_course(db)
    seen = []

    def fake(system, prompt, model):
        seen.append(prompt)
        name = prompt.split("File: ")[1].split("\n")[0]
        # the AI repeats one already-asked question — it must be dropped
        return [{"q": QS[0]["q"], "options": QS[0]["options"], "correct": 0}] + _ai_q(5, name)

    monkeypatch.setattr(tests, "_ai_questions", fake)
    import openai_client
    monkeypatch.setattr(openai_client, "openai_key_configured", lambda *_: True)
    assert tests.ready_for_auto_draft(db, can) is True
    assert tests.module_test_required(tp.files) is False
    a = tests.draft(db, can, user=RMG)                                    # no file_key → the module test
    assert len(a.questions) == 15 and a.status == "draft"
    assert [s["name"] for s in tests.sources_summary(a.questions)] == ["CAN DAY1.mp4", "CAN DAY2.mp4", "CAN DAY10.mp4"]
    assert all(s["count"] == 5 for s in tests.sources_summary(a.questions))
    assert all(QS[0]["q"] not in q["q"] for q in a.questions)
    assert "ALREADY ASKED" in seen[0] and QS[1]["q"] in seen[0]          # the file's own test is shown as "asked"
    assert tests.ready_for_auto_draft(db, can) is False
    tests.save(db, can, questions=a.questions, pass_mark=60)            # 15 > nothing, < 80: fine
    assert tests.get_for(db, can.id).questions[0]["src"] == "CAN DAY1.mp4"


def test_the_next_module_waits_for_the_module_test(db):  # noqa: F811
    c, can, tp = _can_course(db)
    emp = Employee(first_name="Wait", last_name="Here", email="wait@karnex.in", is_active=True)
    db.add(emp); db.commit()
    learning.assign(db, RMG, emp, c)
    pid = learning.for_employee(db, emp.id, employee_view=True)[0]["modules"][0]["id"]
    for key in ("k1", "k2", "k10"):
        t = learning.start_test(db, emp, pid, key)
        res = learning.submit_test(db, emp, t["attempt_id"], {})
    assert res["module_done"] is False and res["module_test_waiting"] is True
    mod = learning.for_employee(db, emp.id, employee_view=True)[0]["modules"]
    assert mod[0]["final_waiting"] is True and mod[0]["label"] == "Waiting for the module test"
    assert mod[1]["status"] == "locked"
    with pytest.raises(HTTPException, match="being prepared"):
        learning.start_test(db, emp, pid)
    qs = [{**q, "src": "CAN DAY1.mp4", "src_key": "k1"} for q in QS]
    tests.save(db, can, questions=qs, pass_mark=60)
    tests.approve(db, can, RMG)
    t = learning.start_test(db, emp, pid)
    assert "src" not in t["questions"][0]                                 # the employee sees the question only
    res = learning.submit_test(db, emp, t["attempt_id"], {})
    assert res["module_done"] is True and res["next_module"] == "CAN-TP"


def test_a_module_finished_before_its_test_existed_stays_done(db):  # noqa: F811
    from datetime import datetime, timezone
    from models.training_library import TrainingFileProgress, TrainingProgress
    c, can, tp = _can_course(db)
    emp = Employee(first_name="Early", last_name="Bird", email="early@karnex.in", is_active=True)
    db.add(emp); db.commit()
    learning.assign(db, RMG, emp, c)
    p = db.query(TrainingProgress).order_by(TrainingProgress.position).first()
    for r in db.query(TrainingFileProgress).filter_by(progress_id=p.id).all():
        r.status, r.done_at = "done", datetime.now(timezone.utc)
    p.status, p.done_at = "done", datetime.now(timezone.utc)
    db.commit()
    mod = learning.for_employee(db, emp.id, employee_view=True)[0]["modules"]
    assert [m["status"] for m in mod] == ["done", "open"]
    assert learning.grandfathered(status="done", done_at=p.done_at, files_done=True, attempts=0,
                                  final_approved_at=None) is True


def test_results_list_every_test_question_by_question(db):  # noqa: F811
    c, m1, _ = _course(db)
    tests.approve(db, m1, RMG)
    emp = Employee(first_name="R", last_name="S", email="rs@karnex.in", is_active=True)
    db.add(emp); db.commit()
    learning.assign(db, RMG, emp, c, require_pass=True)
    pid = learning.for_employee(db, emp.id, employee_view=True)[0]["modules"][0]["id"]
    assert learning.test_results(db, emp.id) == {"tests": [], "summary": learning.results_summary([])}
    t = learning.start_test(db, emp, pid)
    first = t["questions"][0]["id"]
    learning.submit_test(db, emp, t["attempt_id"], {first: 3})            # one picked wrong, the rest blank
    t = learning.start_test(db, emp, pid)
    q = {x["id"]: (0 if x["q"].startswith(("What does", "What is")) else 1) for x in t["questions"]}
    learning.submit_test(db, emp, t["attempt_id"], q)
    out = learning.test_results(db, emp.id)
    assert [x["attempt"] for x in out["tests"]] == [2, 1]                  # newest first
    newest, oldest = out["tests"]
    assert newest["passed"] is True and newest["score"] == 100 and newest["attempts"] == 2
    assert newest["course"] == "Embedded C" and newest["module"] == "Basics" and newest["kind"] == "module"
    assert oldest["passed"] is False and oldest["correct"] == 0
    r0 = next(r for r in oldest["questions"] if r["id"] == first)
    assert r0["picked"] == 3 and r0["ok"] is False and r0["options"] and "correct" in r0
    assert out["summary"]["tests"] == 2 and out["summary"]["passed"] == 1 and out["summary"]["best"] == 100


def test_video_audio_is_cut_into_small_mono_pieces():
    from services import training_media_text as media
    cmd = media.audio_command("ffmpeg", "in.mp4", "part%03d.mp3")
    assert cmd[0] == "ffmpeg" and "-vn" in cmd and cmd[cmd.index("-ac") + 1] == "1"
    assert cmd[cmd.index("-segment_time") + 1] == str(media.SEGMENT_S) and cmd[-1] == "part%03d.mp3"
    assert media.is_media({"kind": "video"}) and not media.is_media({"kind": "pdf"})


def test_modules_can_open_all_at_once(db):  # noqa: F811
    """0183 (24 Dec 2026): the person who gives the training decides whether the modules open in order."""
    c, can, tp = _can_course(db)
    emp = Employee(first_name="Devesh", last_name="K", email="dk@karnex.in", is_active=True)
    db.add(emp); db.commit()
    a = learning.assign(db, RMG, emp, c, in_order=False)
    row = learning.for_employee(db, emp.id, employee_view=True)[0]
    assert row["in_order"] is False
    assert [m["status"] for m in row["modules"]] == ["open", "open"]           # CAN-TP open before CAN is done
    assert [f["status"] for f in row["modules"][0]["files"]] == ["open", "locked", "locked"]   # files still in order
    assert "url" in row["modules"][1]["files"][0]
    learning.update(db, a, in_order=True)                                       # turned back on: CAN-TP waits again
    assert [m["status"] for m in learning.for_employee(db, emp.id, employee_view=True)[0]["modules"]] == ["open", "locked"]
    learning.update(db, a, in_order=False)
    assert learning.for_employee(db, emp.id, employee_view=True)[0]["modules"][1]["status"] == "open"
