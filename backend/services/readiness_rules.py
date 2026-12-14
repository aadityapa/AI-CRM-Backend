"""Ready-for-a-project meter — the PURE scoring (11 Dec 2026).

One gauge, 0–100, made of six parts the person can move themselves. Each part is a
percentage; the meter is their weighted sum. `services/project_readiness.py` reads the
facts from the database and calls `score`.

| Part              | Weight | 100 % means                                        |
|-------------------|--------|----------------------------------------------------|
| Courses           | 25     | every course given to them finished                |
| Test scores       | 20     | an average of 100 % on the training tests          |
| AI interview      | 25     | a best AI interview score of 100 %                 |
| Skills on record  | 10     | `SKILLS_TARGET` skills on their record / resume    |
| Resume            | 10     | the company resume complete                        |
| Mentor's view     | 10     | the mentor's latest weekly rating is 5 of 5        |

A part with no data yet scores 0 and says what to do next — a meter that hid the
empty parts would read "ready" for someone who has done nothing.
"""
from __future__ import annotations

SKILLS_TARGET = 5
READY_AT = 75
ALMOST_AT = 50

PARTS = (
    ("courses", "Courses", 25),
    ("tests", "Test scores", 20),
    ("interview", "AI interview", 25),
    ("skills", "Skills on record", 10),
    ("resume", "Resume", 10),
    ("mentor", "Mentor's view", 10),
)


def _clip(v) -> float:
    try:
        return max(0.0, min(100.0, float(v)))
    except (TypeError, ValueError):
        return 0.0


def level(total: float) -> dict:
    if total >= READY_AT:
        return {"key": "ready", "label": "Ready for a project", "tone": "ok"}
    if total >= ALMOST_AT:
        return {"key": "almost", "label": "Almost there", "tone": "warn"}
    return {"key": "starting", "label": "Getting started", "tone": "info"}


def score(facts: dict) -> dict:
    """facts: courses_total, courses_percent (avg of given courses), tests_taken, tests_average,
    interviews_done, interview_best, skills_count, resume_percent, mentor_rating (1–5 | None),
    has_mentor.

    Returns {total, level, parts: [{key, label, weight, percent, points, detail, next, done}],
    next_steps: [words]} — the next steps are the parts furthest from full, biggest gain first."""
    parts = []
    ct = int(facts.get("courses_total") or 0)
    cp = _clip(facts.get("courses_percent")) if ct else 0.0
    tt = int(facts.get("tests_taken") or 0)
    ta = _clip(facts.get("tests_average")) if tt else 0.0
    iv = int(facts.get("interviews_done") or 0)
    ib = _clip(facts.get("interview_best")) if iv else 0.0
    sk = int(facts.get("skills_count") or 0)
    sp = _clip(100.0 * min(sk, SKILLS_TARGET) / SKILLS_TARGET)
    rp = _clip(facts.get("resume_percent"))
    mr = facts.get("mentor_rating")
    mp = _clip(float(mr) * 20.0) if mr else 0.0

    words = {
        "courses": (f"{ct} course(s) given · {cp:.0f}% done" if ct else "No course given yet",
                    "Finish the open course" if ct and cp < 100 else
                    ("Ask your manager or RMG for a course" if not ct else "")),
        "tests": (f"{tt} test(s) · average {ta:.0f}%" if tt else "No training test taken yet",
                  "Retake the tests you scored low on" if tt and ta < 70 else
                  ("Take the test at the end of each file" if not tt else "")),
        "interview": (f"Best AI interview {ib:.0f}% ({iv} taken)" if iv else "No AI interview yet",
                      "Practise and take another AI interview" if iv and ib < 70 else
                      ("Ask RMG for a practice AI interview" if not iv else "")),
        "skills": (f"{sk} skill(s) on record" if sk else "No skills on record",
                   f"Add your skills (aim for {SKILLS_TARGET})" if sk < SKILLS_TARGET else ""),
        "resume": (f"Resume {rp:.0f}% complete", "Complete your resume" if rp < 100 else ""),
        "mentor": (f"Mentor's last rating {float(mr):g} of 5" if mr else
                   ("Mentor has not written a check-in yet" if facts.get("has_mentor") else "No mentor yet"),
                   "Talk to your mentor about what to improve" if mr and float(mr) < 4 else
                   ("" if mr else ("Ask HR or your manager for a mentor" if not facts.get("has_mentor")
                                   else "Your mentor writes a check-in each week"))),
    }
    pct = {"courses": cp, "tests": ta, "interview": ib, "skills": sp, "resume": rp, "mentor": mp}
    total = 0.0
    for key, label, weight in PARTS:
        points = round(weight * pct[key] / 100.0, 1)
        total += points
        detail, nxt = words[key]
        parts.append({"key": key, "label": label, "weight": weight, "percent": round(pct[key]),
                      "points": points, "detail": detail, "next": nxt, "done": pct[key] >= 100})
    total = round(total)
    gains = sorted((p for p in parts if p["next"]), key=lambda p: -(p["weight"] - p["points"]))
    return {"total": total, "level": level(total), "parts": parts,
            "next_steps": [p["next"] for p in gains[:3]]}
