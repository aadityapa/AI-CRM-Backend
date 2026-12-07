"""Module tests — AI drafts, RMG approves, the employee takes it (3 Dec 2026).

* `draft(db, module, by=)` — ONE GPT-5.5 call over the module's readable text
  (`training_library.module_text`: RMG's key points + PDF / Word / PowerPoint / text
  files) → multiple-choice questions, saved as a DRAFT. Never approves itself.
* RMG edits the questions (`save`) and approves (`approve`); only an APPROVED test is
  given to employees. Editing an approved test sends it back to draft.
* `public_questions` is what the employee sees (no answers, no explanations);
  `score` marks a submission; both PURE.
* The MODULE TEST (6 Dec 2026, user rule): a module with `MODULE_TEST_MIN_FILES` (2) or
  more files must end with one test over every file — `draft_module_test` asks the AI
  for `PER_FILE` (5) NEW questions per file (one call per file, in parallel), never
  repeating that file's own test, each question tagged with the file it comes from
  (`src`, `src_key`). The material is the file's text, RMG's key points for it and what
  its own test covers (so a video with an approved test can be asked about). It is
  drafted by itself once every file test is approved (`ready_for_auto_draft`, called
  by the approve route) and RMG approves it like any other test.
"""
from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy.orm import Session

from models.training_library import TrainingAssessment, TrainingModule

log = logging.getLogger("karnex.training.tests")

CALL_TYPE = "training_assessment"
MIN_QUESTIONS, MAX_QUESTIONS, DEFAULT_QUESTIONS = 3, 30, 10
PER_FILE = 5                       # questions per file in the module test
MODULE_TEST_MIN_FILES = 2          # a module with this many files needs a module test
MODULE_TEST_MAX = 80               # a module test holds up to this many questions
DRAFT_WORKERS = 4
MIN_OPTIONS, MAX_OPTIONS = 2, 6
DEFAULT_PASS_MARK = 60
MIN_TEXT = 200


def _now():
    return datetime.now(timezone.utc)


def _qid() -> str:
    return uuid.uuid4().hex[:10]


def _clip(v, n):
    return re.sub(r"\s+", " ", str(v or "")).strip()[:n]


# ------------------------------------------------------------------ pure
def clean_questions(raw, *, strict: bool = True, max_questions: int = MAX_QUESTIONS) -> list[dict]:
    """Validate questions (typed by RMG or parsed from the AI). `strict` refuses a bad
    one with a plain reason; otherwise bad ones are dropped."""
    out: list[dict] = []
    seen: set[str] = set()
    for i, q in enumerate(raw or [], start=1):
        if not isinstance(q, dict):
            if strict:
                raise ValueError(f"Question {i} is not readable.")
            continue
        text = _clip(q.get("q") or q.get("question"), 600)
        options = [_clip(o, 300) for o in (q.get("options") or []) if _clip(o, 300)]
        try:
            correct = int(q.get("correct"))
        except (TypeError, ValueError):
            correct = -1
        problem = None
        if len(text) < 5:
            problem = f"Question {i} needs its text."
        elif not (MIN_OPTIONS <= len(options) <= MAX_OPTIONS):
            problem = f"Question {i} needs {MIN_OPTIONS}–{MAX_OPTIONS} answer options."
        elif len({o.lower() for o in options}) != len(options):
            problem = f"Question {i} has the same option twice."
        elif not 0 <= correct < len(options):
            problem = f"Question {i}: pick the right answer."
        elif text.lower() in seen:
            problem = f"Question {i} repeats another question."
        if problem:
            if strict:
                raise ValueError(problem)
            continue
        seen.add(text.lower())
        row = {"id": _clip(q.get("id"), 20) or _qid(), "q": text, "options": options,
               "correct": correct, "why": _clip(q.get("why") or q.get("explanation"), 600) or None}
        if _clip(q.get("src"), 300):                    # module test: the file the question comes from
            row["src"] = _clip(q.get("src"), 300)
            row["src_key"] = _clip(q.get("src_key"), 120) or None
        out.append(row)
    if len(out) > max_questions:
        if strict:
            raise ValueError(f"A test holds at most {max_questions} questions.")
        out = out[:max_questions]
    return out


def module_test_required(files: list | None) -> bool:
    """A module with several files ends with one test over all of them (user rule)."""
    return len(files or []) >= MODULE_TEST_MIN_FILES


def max_for(file_key: str | None, files: list | None) -> int:
    return MODULE_TEST_MAX if not file_key and module_test_required(files) else MAX_QUESTIONS


def tag_questions(questions: list[dict], name: str, key: str) -> list[dict]:
    return [{**q, "src": name, "src_key": key} for q in questions]


def drop_repeats(questions: list[dict], avoid: list[str]) -> list[dict]:
    """Leave out a question that repeats one the employee already answered."""
    seen = {_norm(a) for a in avoid if a}
    out = []
    for q in questions:
        k = _norm(q["q"])
        if k in seen:
            continue
        seen.add(k)
        out.append(q)
    return out


def _norm(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(t or "").lower()).strip()


def sources_summary(questions: list[dict]) -> list[dict]:
    """[{name, key, count}] in the order the files first appear."""
    out: dict[str, dict] = {}
    for q in questions or []:
        if q.get("src"):
            row = out.setdefault(q.get("src_key") or q["src"], {"name": q["src"], "key": q.get("src_key"), "count": 0})
            row["count"] += 1
    return list(out.values())


def parse_ai(raw: str) -> list[dict]:
    """The model's JSON → clean questions (bad ones dropped)."""
    try:
        body = json.loads(raw)
    except (TypeError, ValueError):
        m = re.search(r"\{.*\}", raw or "", re.S)
        try:
            body = json.loads(m.group(0)) if m else {}
        except ValueError:
            body = {}
    items = body.get("questions") if isinstance(body, dict) else body
    return clean_questions(items if isinstance(items, list) else [], strict=False)


def public_questions(questions: list[dict]) -> list[dict]:
    return [{"id": q["id"], "q": q["q"], "options": list(q["options"])} for q in questions or []]


def score(questions: list[dict], answers: dict, pass_mark: int) -> dict:
    """answers = {question id: option index}. Unanswered = wrong."""
    rows, correct = [], 0
    for q in questions or []:
        picked = answers.get(q["id"]) if isinstance(answers, dict) else None
        try:
            picked = int(picked) if picked is not None else None
        except (TypeError, ValueError):
            picked = None
        ok = picked == q["correct"]
        correct += 1 if ok else 0
        rows.append({"id": q["id"], "q": q["q"], "options": q["options"], "picked": picked,
                     "correct": q["correct"], "ok": ok, "why": q.get("why")})
    total = len(rows)
    pct = round(100.0 * correct / total, 2) if total else 0.0
    return {"correct": correct, "total": total, "score": pct, "passed": pct >= pass_mark, "rows": rows}


def build_prompt(module_title: str, course_title: str, text: str, count: int) -> tuple[str, str]:
    system = (
        "You write fair multiple-choice tests for engineers who just studied a training module. "
        "Ask ONLY about what the material teaches — never outside knowledge, never trivia like file names "
        "or slide numbers. Mix recall and understanding (what happens if…, which is correct…). "
        "Each question has 4 options, exactly one correct, plausible wrong options, no 'all of the above'. "
        "Give a one-sentence explanation of the right answer. Reply with JSON only: "
        '{"questions":[{"q":"…","options":["…","…","…","…"],"correct":0,"why":"…"}]}'
    )
    user = (f"Course: {course_title}\nModule: {module_title}\nWrite {count} questions.\n\n"
            f"MATERIAL:\n{text}")
    return system, user


def build_module_prompt(module_title: str, course_title: str, file_name: str, text: str, count: int,
                        avoid: list[str]) -> tuple[str, str]:
    system = (
        "You write the END-OF-MODULE test for engineers who finished every file of a training module. "
        "Now write questions on ONE of those files. Ask ONLY about what the material teaches — never outside "
        "knowledge, never trivia like file names. Prefer understanding and applying (what happens if…, which is "
        "correct…, why…) over plain recall. Each question has 4 options, exactly one correct, plausible wrong "
        "options, no 'all of the above'. The questions must be NEW — do not repeat or reword the questions "
        "listed under ALREADY ASKED. Give a one-sentence explanation of the right answer. Reply with JSON only: "
        '{"questions":[{"q":"…","options":["…","…","…","…"],"correct":0,"why":"…"}]}'
    )
    asked = "\n".join(f"- {a}" for a in avoid[:40]) or "(none)"
    user = (f"Course: {course_title}\nModule: {module_title}\nFile: {file_name}\nWrite {count} questions.\n\n"
            f"ALREADY ASKED (do not repeat):\n{asked}\n\nMATERIAL:\n{text}")
    return system, user


# ------------------------------------------------------------------ db
def _check_file(module: TrainingModule, file_key: str | None) -> dict | None:
    if not file_key:
        return None
    from services.training_library import find_file
    return find_file(module, file_key)


def get_for(db: Session, module_id: int, file_key: str | None = None) -> TrainingAssessment | None:
    """The module's final test (`file_key` None) or one file's test."""
    from sqlalchemy import select
    q = select(TrainingAssessment).where(TrainingAssessment.module_id == module_id)
    q = q.where(TrainingAssessment.file_key == file_key) if file_key else q.where(TrainingAssessment.file_key.is_(None))
    return db.execute(q).scalar()


def full_out(a: TrainingAssessment | None) -> dict | None:
    if a is None:
        return None
    return {"id": a.id, "module_id": a.module_id, "file_key": a.file_key, "key_points": a.key_points,
            "status": a.status, "questions": a.questions or [],
            "pass_mark": a.pass_mark, "drafted_by": a.drafted_by, "model": a.model,
            "drafted_at": a.drafted_at.isoformat() if a.drafted_at else None,
            "approved_by_name": a.approved_by_name,
            "approved_at": a.approved_at.isoformat() if a.approved_at else None}


def _by(user) -> str | None:
    return getattr(user, "full_name", None) or getattr(user, "username", None)


def save_key_points(db: Session, module: TrainingModule, file_key: str, key_points: str | None) -> TrainingAssessment:
    """RMG's notes on one file (a video has no text) — kept on that file's test row."""
    _check_file(module, file_key)
    a = get_for(db, module.id, file_key)
    if a is None:
        a = TrainingAssessment(module_id=module.id, file_key=file_key, questions=[], drafted_by="manual")
        db.add(a)
    a.key_points = (key_points or "").strip()[:12000] or None
    a.updated_at = _now()
    db.commit()
    return a


def draft(db: Session, module: TrainingModule, *, count: int = DEFAULT_QUESTIONS, user=None,
          file_key: str | None = None, key_points: str | None = None) -> TrainingAssessment:
    """Ask the AI for a draft. Replaces an earlier DRAFT; refuses over an approved test
    unless RMG first sends it back to draft. With `file_key` the test is that file's,
    written from the file's text and RMG's key points for it."""
    from services.training_library import file_text, module_text
    from models.training_library import TrainingCourse

    if not file_key and module_test_required(module.files):
        return draft_module_test(db, module, user=user)
    f = _check_file(module, file_key)
    count = max(MIN_QUESTIONS, min(MAX_QUESTIONS, int(count or DEFAULT_QUESTIONS)))
    existing = get_for(db, module.id, file_key)
    if existing is not None and existing.status == "approved":
        raise HTTPException(status_code=409, detail="This test is approved. Edit it, or click \"Back to draft\" "
                                                    "first to let the AI write a new one.")
    if f is not None and key_points is not None:
        existing = save_key_points(db, module, file_key, key_points)
    try:
        if f is not None:
            text, _used = file_text(module, file_key, existing.key_points if existing else None)
        else:
            text, _used = module_text(module)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"Could not read the files: {exc}") from exc
    if len(text.strip()) < MIN_TEXT:
        if f is not None:
            raise HTTPException(status_code=400, detail=f"There is not enough to write a test on \"{f['name']}\" "
                                                        "(a video cannot be read). Type its key points first — "
                                                        "what the video teaches — and the AI writes the test "
                                                        "from them.")
        raise HTTPException(status_code=400, detail="There is not enough readable text in this module (videos and "
                                                    "scans cannot be read). Type the module's key points first — "
                                                    "the AI writes the test from them.")
    from openai_client import openai_key_configured
    if not openai_key_configured("eval"):
        raise HTTPException(status_code=503, detail="The AI service is not configured on this server.")
    from ai import _client, _db_target, tracked_chat_completion
    from services import ai_models

    course = db.get(TrainingCourse, module.course_id)
    title = f"{module.title} — {f['name']}" if f is not None else module.title
    system, prompt = build_prompt(title, course.title if course else "", text, count)
    model = ai_models.workhorse_model("TRAINING_TEST_MODEL")
    try:
        res = tracked_chat_completion(
            _client("eval"), model=model, response_format={"type": "json_object"},
            messages=[{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            temperature=0.4, call_type=CALL_TYPE, db_target=_db_target(),
        )
        questions = parse_ai((res.choices[0].message.content or "").strip())
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        log.warning("training: AI draft failed", exc_info=True)
        raise HTTPException(status_code=502, detail=f"The AI could not draft the test ({type(exc).__name__}). "
                                                    "Try again.") from exc
    if not questions:
        raise HTTPException(status_code=502, detail="The AI did not return usable questions — try again.")
    a = existing or TrainingAssessment(module_id=module.id, file_key=file_key or None, questions=[])
    a.questions, a.status, a.drafted_by, a.model = questions, "draft", "ai", model
    a.drafted_at, a.updated_at = _now(), _now()
    a.approved_by = a.approved_by_name = a.approved_at = None
    if existing is None:
        a.pass_mark = DEFAULT_PASS_MARK
        db.add(a)
    elif a.pass_mark is None:
        a.pass_mark = DEFAULT_PASS_MARK
    db.commit()
    return a


def save(db: Session, module: TrainingModule, *, questions, pass_mark: int | None = None,
         file_key: str | None = None, key_points: str | None = None) -> TrainingAssessment:
    _check_file(module, file_key)
    try:
        clean = clean_questions(questions, max_questions=max_for(file_key, module.files))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    a = get_for(db, module.id, file_key)
    if a is None:
        a = TrainingAssessment(module_id=module.id, file_key=file_key or None, questions=[],
                               drafted_by="manual", drafted_at=_now())
        db.add(a)
    if key_points is not None and file_key:
        a.key_points = key_points.strip()[:12000] or None
    a.questions = clean
    if pass_mark is not None:
        if not 0 <= int(pass_mark) <= 100:
            raise HTTPException(status_code=400, detail="The pass mark is a percentage, 0–100.")
        a.pass_mark = int(pass_mark)
    a.status = "draft"                                  # an edit always needs approving again
    a.approved_by = a.approved_by_name = a.approved_at = None
    a.updated_at = _now()
    db.commit()
    return a


def approve(db: Session, module: TrainingModule, user, file_key: str | None = None) -> TrainingAssessment:
    a = get_for(db, module.id, file_key)
    if a is None or not a.questions:
        raise HTTPException(status_code=400, detail="There is no test to approve yet.")
    if len(a.questions) < MIN_QUESTIONS:
        raise HTTPException(status_code=400, detail=f"A test needs at least {MIN_QUESTIONS} questions.")
    a.status, a.approved_by, a.approved_by_name, a.approved_at = "approved", getattr(user, "id", None), _by(user), _now()
    a.updated_at = _now()
    db.commit()
    return a


def unapprove(db: Session, module: TrainingModule, file_key: str | None = None) -> TrainingAssessment:
    a = get_for(db, module.id, file_key)
    if a is None:
        raise HTTPException(status_code=404, detail="No test here yet.")
    a.status = "draft"
    a.approved_by = a.approved_by_name = a.approved_at = None
    a.updated_at = _now()
    db.commit()
    return a


def remove(db: Session, module: TrainingModule, file_key: str | None = None) -> None:
    """Remove the questions. A file's key points stay (the row keeps them)."""
    a = get_for(db, module.id, file_key)
    if a is None:
        return
    if file_key and a.key_points:
        a.questions, a.status = [], "draft"
        a.approved_by = a.approved_by_name = a.approved_at = None
        a.updated_at = _now()
    else:
        db.delete(a)
    db.commit()


# ------------------------------------------------------------------ the module test (6 Dec 2026)
def file_material(module: TrainingModule, f: dict, file_test: TrainingAssessment | None) -> tuple[str, list[str]]:
    """What the AI writes one file's module-test questions from, and the questions the
    employee already answered on that file (never repeated)."""
    from services.training_library import file_text

    text, _used = file_text(module, f["key"], file_test.key_points if file_test else None)
    asked = [q.get("q") for q in (file_test.questions if file_test else None) or [] if q.get("q")]
    if file_test and file_test.questions:
        covers = "\n".join(f"- {q['q']} — {q['options'][q['correct']]}"
                           + (f" ({q['why']})" if q.get("why") else "")
                           for q in file_test.questions if q.get("options"))
        text = (text + "\n\n" if text else "") + f"WHAT THIS FILE TEACHES (from its own approved test):\n{covers}"
    return text, asked


def _ai_questions(system: str, prompt: str, model: str) -> list[dict]:
    from ai import _client, _db_target, tracked_chat_completion

    res = tracked_chat_completion(
        _client("eval"), model=model, response_format={"type": "json_object"},
        messages=[{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        temperature=0.5, call_type=CALL_TYPE, db_target=_db_target(),
    )
    return parse_ai((res.choices[0].message.content or "").strip())


def draft_module_test(db: Session, module: TrainingModule, *, user=None, per_file: int = PER_FILE) -> TrainingAssessment:
    """`per_file` NEW questions for every file of the module, tagged with their file.
    A file with nothing to write from is skipped and named (`a.skipped`); none at all
    → 400. Replaces an earlier draft; refuses over an approved test."""
    import contextvars
    from concurrent.futures import ThreadPoolExecutor

    from models.training_library import TrainingCourse
    from services.training_library import ordered_files

    existing = get_for(db, module.id, None)
    if existing is not None and existing.status == "approved":
        raise HTTPException(status_code=409, detail="The module test is approved. Edit it, or click \"Back to "
                                                    "draft\" first to let the AI write a new one.")
    files = ordered_files(module.files)
    if not module_test_required(files):
        raise HTTPException(status_code=400, detail="A module test is written over several files — this module "
                                                    "has only one.")
    from openai_client import openai_key_configured
    if not openai_key_configured("eval"):
        raise HTTPException(status_code=503, detail="The AI service is not configured on this server.")
    from services import ai_models

    per_file = max(2, min(10, int(per_file or PER_FILE)))
    course = db.get(TrainingCourse, module.course_id)
    from services.training_library import assessments_by_module
    file_tests = {k: a for k, a in (assessments_by_module(db, [module.id]).get(module.id) or {}).items() if k}
    jobs, skipped = [], []
    for f in files:
        try:
            text, asked = file_material(module, f, file_tests.get(f["key"]))
        except Exception:  # noqa: BLE001
            log.info("training: could not read %s", f.get("name"), exc_info=True)
            text, asked = "", []
        if len(text.strip()) < MIN_TEXT:
            skipped.append(f["name"])
            continue
        jobs.append((f, text, asked))
    if not jobs:
        raise HTTPException(status_code=400, detail="There is nothing to write the module test from — the files "
                                                    "are videos with no key points and no approved test. Approve "
                                                    "each file's test (or type its key points) first.")
    model = ai_models.workhorse_model("TRAINING_TEST_MODEL")

    def one(job):
        f, text, asked = job
        system, prompt = build_module_prompt(module.title, course.title if course else "", f["name"], text,
                                             per_file, asked)
        return drop_repeats(_ai_questions(system, prompt, model), asked)[:per_file]

    results: list = []
    with ThreadPoolExecutor(max_workers=min(DRAFT_WORKERS, len(jobs))) as pool:
        futures = [pool.submit(contextvars.copy_context().run, one, j) for j in jobs]
        for (f, _t, _a), fut in zip(jobs, futures):
            try:
                results.append((f, fut.result()))
            except Exception:  # noqa: BLE001
                log.warning("training: module-test draft failed for %s", f.get("name"), exc_info=True)
                results.append((f, []))
    questions: list[dict] = []
    for f, qs in results:
        if not qs:
            skipped.append(f["name"])
            continue
        questions += tag_questions(qs, f["name"], f["key"])
    questions = clean_questions(questions, strict=False, max_questions=MODULE_TEST_MAX)
    if not questions:
        raise HTTPException(status_code=502, detail="The AI did not return usable questions — try again.")
    a = existing or TrainingAssessment(module_id=module.id, file_key=None, questions=[])
    a.questions, a.status, a.drafted_by, a.model = questions, "draft", "ai", model
    a.drafted_at, a.updated_at = _now(), _now()
    a.approved_by = a.approved_by_name = a.approved_at = None
    if existing is None:
        a.pass_mark = DEFAULT_PASS_MARK
        db.add(a)
    elif a.pass_mark is None:
        a.pass_mark = DEFAULT_PASS_MARK
    db.commit()
    a.skipped = skipped                                 # transient — for the reply message
    return a


def ready_for_auto_draft(db: Session, module: TrainingModule) -> bool:
    """Every file of a multi-file module has an approved test and the module test has
    not been written yet → the AI drafts it by itself."""
    if not module_test_required(module.files):
        return False
    final = get_for(db, module.id, None)
    if final is not None and final.questions:
        return False
    from services.training_library import assessments_by_module, is_approved
    tests_of = assessments_by_module(db, [module.id]).get(module.id) or {}
    return all(is_approved(tests_of.get(f.get("key"))) for f in module.files or [])


def auto_draft_in_background(module_id: int) -> None:
    """`draft_module_test` on its own session in a daemon thread — the approve click
    answers at once; the draft lands a few seconds later for RMG to approve."""
    import threading

    from openai_client import openai_key_configured
    if not openai_key_configured("eval"):
        return

    def _run() -> None:
        from crm_db import get_session_factory
        try:
            db = get_session_factory()()
        except Exception:  # noqa: BLE001
            return
        try:
            m = db.get(TrainingModule, module_id)
            if m is not None and ready_for_auto_draft(db, m):
                a = draft_module_test(db, m)
                log.info("training: module test drafted for module %s (%s questions)", module_id, len(a.questions))
        except Exception:  # noqa: BLE001
            db.rollback()
            log.warning("training: automatic module-test draft failed for module %s", module_id, exc_info=True)
        finally:
            db.close()

    threading.Thread(target=_run, daemon=True, name=f"training-module-test-{module_id}").start()


AUTO_BY = "Automatic (AI)"
RUNNING = "ai-running"
RUNNING_STALE_MIN = 30


def _running(a: TrainingAssessment | None) -> bool:
    if a is None or a.drafted_by != RUNNING or a.drafted_at is None:
        return False
    at = a.drafted_at if a.drafted_at.tzinfo else a.drafted_at.replace(tzinfo=timezone.utc)
    return (_now() - at).total_seconds() < RUNNING_STALE_MIN * 60


def preparing(a: TrainingAssessment | None) -> bool:
    """A file's test is being written right now (another process may be doing it)."""
    return _running(a)


def ensure_file_test(db: Session, module: TrainingModule, file_key: str) -> TrainingAssessment | None:
    """User rule (7 Dec 2026): every file ends with a 10-question test, ready at once.
    Approved → nothing to do. A draft with questions → approved automatically. Nothing yet →
    a video / audio file is transcribed first, then the AI writes the test and it is
    approved automatically (RMG can still edit it or send it back to draft)."""
    from services.training_library import find_file
    f = find_file(module, file_key)
    a = get_for(db, module.id, file_key)
    if a is not None and a.status == "approved" and a.questions:
        return a
    if a is not None and a.questions and len(a.questions) >= MIN_QUESTIONS:
        a.status, a.approved_by, a.approved_by_name, a.approved_at = "approved", None, AUTO_BY, _now()
        a.updated_at = _now()
        if a.drafted_by == RUNNING:
            a.drafted_by = "ai"
        db.commit()
        return a
    if _running(a):
        return None
    if a is None:
        a = TrainingAssessment(module_id=module.id, file_key=file_key, questions=[])
        db.add(a)
    a.status, a.drafted_by, a.drafted_at = "draft", RUNNING, _now()
    db.commit()
    try:
        from services import training_media_text as media
        if media.is_media(f):
            media.transcribe_file(module.id, f)
        a = draft(db, module, file_key=file_key)
        a.status, a.approved_by, a.approved_by_name, a.approved_at = "approved", None, AUTO_BY, _now()
        db.commit()
        return a
    except Exception:
        db.rollback()
        a = get_for(db, module.id, file_key)
        if a is not None and a.drafted_by == RUNNING:
            a.drafted_by = "failed"
            db.commit()
        raise


def auto_draft_file_in_background(module_id: int, file_key: str) -> None:
    """One file's test, now (an employee opened / finished the file)."""
    prepare_tests_in_background([(module_id, [file_key])])


def prepare_module_tests_in_background(module_ids: list[int]) -> None:
    """Every file test (+ the module test) of these modules, in order — started when a
    course is given, so the tests exist before the employee reaches each file."""
    prepare_tests_in_background([(mid, None) for mid in module_ids])


def _auto_module_test(db: Session, m: TrainingModule) -> None:
    if not ready_for_auto_draft(db, m):
        return
    a = draft_module_test(db, m)
    if a is not None and a.questions and a.status != "approved":
        a.status, a.approved_by, a.approved_by_name, a.approved_at = "approved", None, AUTO_BY, _now()
        db.commit()


def _tell_rmg_failed(db: Session, m: TrainingModule, key: str, reason: str) -> None:
    """The AI could not write a file's test (no speech in the video, a scan…) → RMG types
    its key points. Once per file."""
    try:
        from services.notify import notify_roles
        name = next((x.get("name") for x in m.files or [] if x.get("key") == key), key)
        with db.begin_nested():
            notify_roles(db, ["RMG"], f"Type the key points of {name} — its test could not be written",
                         f"The test on \"{name}\" ({m.title}) could not be written automatically ({reason}). Open "
                         "Bench & Deployed ▸ Courses, type what the file teaches as its key points and draft the "
                         "test — employees on this file are waiting.",
                         "/admin/?view=crm&p=bench&tab=courses", event="training.module_done",
                         dedupe_prefix=f"training_autotest_failed:{m.id}:{key}")
        db.commit()
    except Exception:  # noqa: BLE001
        log.info("training: failed-test notice failed", exc_info=True)


def prepare_tests_in_background(jobs: list[tuple[int, list[str] | None]]) -> None:
    """[(module id, file keys | None = every file)] → `ensure_file_test` one after another
    on its own session in a daemon thread; employees waiting on a file are told when its
    test is ready. Failures are logged only."""
    import threading

    from openai_client import openai_key_configured
    if not jobs or not openai_key_configured("eval"):
        return

    def _run() -> None:
        from crm_db import get_session_factory
        try:
            db = get_session_factory()()
        except Exception:  # noqa: BLE001
            return
        try:
            from services.training_library import ordered_files
            for module_id, file_keys in jobs:
                try:
                    m = db.get(TrainingModule, module_id)
                    if m is None:
                        continue
                    for key in file_keys or [x["key"] for x in ordered_files(m.files)]:
                        try:
                            a = ensure_file_test(db, m, key)
                            if a is not None and a.status == "approved":
                                from services.training_learning import tell_test_ready
                                tell_test_ready(db, m, key)
                        except HTTPException as exc:
                            db.rollback()
                            log.info("training: no automatic test for module %s file %s: %s",
                                     module_id, key, exc.detail)
                            _tell_rmg_failed(db, m, key, str(exc.detail))
                        except Exception as exc:  # noqa: BLE001
                            db.rollback()
                            log.warning("training: automatic test failed for module %s file %s",
                                        module_id, key, exc_info=True)
                            _tell_rmg_failed(db, m, key, type(exc).__name__)
                    _auto_module_test(db, m)
                except Exception:  # noqa: BLE001
                    db.rollback()
                    log.warning("training: preparing tests failed for module %s", module_id, exc_info=True)
        finally:
            db.close()

    threading.Thread(target=_run, daemon=True, name="training-tests").start()
