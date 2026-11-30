"""The employee's own career history (27 Nov 2026).

User ask: "give a button to the employee to add their project history so they
can add / update it, and when anyone opens their details it shows; if anything
is wrong Admin can delete it from his end."

* The employee writes entries about themselves in My Workspace — projects and
  jobs before Karnex (or beside it), education, certifications.
* They show on the person's page for RMG / GM / CEO (Bench & Deployed) and on
  the Employees record — beside the Karnex project history, never mixed with it.
* The employee may edit / remove their own; Admin / CEO any entry.

PURE: `clean_entry`, `entry_problem`, `serialize`. DB: `list_entries`,
`create_entry`, `update_entry`, `delete_entry` (flush only — callers commit).
"""
from __future__ import annotations

from datetime import date, datetime, timezone

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from models.employee_portal import CAREER_KINDS, EmployeeCareerEntry

MAX_ENTRIES = 60
MAX_SKILLS = 30
KIND_LABELS = {"project": "Project", "employment": "Job", "education": "Education",
               "certification": "Certification"}


def _clean_text(v, limit: int) -> str | None:
    s = " ".join(str(v or "").split()).strip()
    return s[:limit] or None


def _clean_date(v) -> date | None:
    if v in (None, ""):
        return None
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        raise HTTPException(status_code=400, detail="Dates must be YYYY-MM-DD.")


def clean_skills(raw) -> list[str]:
    """A list or a comma-separated string → clean unique names (PURE)."""
    items = raw if isinstance(raw, (list, tuple)) else str(raw or "").replace(";", ",").split(",")
    out: list[str] = []
    seen: set[str] = set()
    for s in items:
        n = " ".join(str(s or "").split()).strip(" .")
        if n and n.lower() not in seen and len(n) <= 60:
            seen.add(n.lower())
            out.append(n)
    return out[:MAX_SKILLS]


def clean_entry(payload: dict) -> dict:
    """The stored shape of one entry (PURE; dates validated)."""
    kind = str(payload.get("kind") or "project").strip().lower()
    if kind not in CAREER_KINDS:
        raise HTTPException(status_code=400, detail="kind must be project, employment, education or certification")
    return {
        "kind": kind,
        "title": _clean_text(payload.get("title"), 200),
        "organisation": _clean_text(payload.get("organisation"), 200),
        "role": _clean_text(payload.get("role"), 160),
        "location": _clean_text(payload.get("location"), 120),
        "start_date": _clean_date(payload.get("start_date")),
        "end_date": _clean_date(payload.get("end_date")),
        "is_current": bool(payload.get("is_current")),
        "description": (str(payload.get("description") or "").strip()[:4000] or None),
        "skills": clean_skills(payload.get("skills")),
    }


def entry_problem(entry: dict, today: date | None = None) -> str | None:
    """Why an entry cannot be saved, in words (PURE); None when it can."""
    today = today or date.today()
    if not entry.get("title"):
        return "Give the entry a title (the project or company name)."
    s, e = entry.get("start_date"), entry.get("end_date")
    if entry.get("is_current"):
        entry["end_date"] = None
        e = None
    if s and s > today:
        return "The start date cannot be in the future."
    if e and e > today:
        return "The end date cannot be in the future."
    if s and e and e < s:
        return "The end date is before the start date."
    if entry["kind"] in ("project", "employment") and not s:
        return "When did it start? Add the start date."
    return None


def serialize(row: EmployeeCareerEntry) -> dict:
    return {
        "id": row.id, "employee_id": row.employee_id, "kind": row.kind,
        "kind_label": KIND_LABELS.get(row.kind, row.kind.title()),
        "title": row.title, "organisation": row.organisation, "role": row.role, "location": row.location,
        "start_date": row.start_date.isoformat() if row.start_date else None,
        "end_date": row.end_date.isoformat() if row.end_date else None,
        "is_current": bool(row.is_current), "description": row.description,
        "skills": list(row.skills or []),
        "added_by_name": row.added_by_name, "updated_by_name": row.updated_by_name,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _ordered(rows: list[EmployeeCareerEntry]) -> list[EmployeeCareerEntry]:
    """Current first, then newest start first; undated last."""
    return sorted(rows, key=lambda r: (not r.is_current, -(r.start_date.toordinal() if r.start_date else 0), -r.id))


def list_entries(db: Session, employee_id: int) -> list[dict]:
    rows = db.execute(select(EmployeeCareerEntry)
                      .where(EmployeeCareerEntry.employee_id == employee_id)).scalars().all()
    return [serialize(r) for r in _ordered(list(rows))]


def _actor_name(user) -> str | None:
    return (getattr(user, "full_name", None) or getattr(user, "username", None) or None)


def create_entry(db: Session, employee_id: int, payload: dict, user) -> EmployeeCareerEntry:
    entry = clean_entry(payload)
    problem = entry_problem(entry)
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    count = db.execute(select(EmployeeCareerEntry.id)
                       .where(EmployeeCareerEntry.employee_id == employee_id)).all()
    if len(count) >= MAX_ENTRIES:
        raise HTTPException(status_code=400, detail=f"At most {MAX_ENTRIES} entries — remove one first.")
    row = EmployeeCareerEntry(employee_id=employee_id, added_by_user_id=getattr(user, "id", None),
                              added_by_name=_actor_name(user), **entry)
    db.add(row)
    db.flush()
    return row


def get_entry(db: Session, entry_id: int, *, employee_id: int | None = None) -> EmployeeCareerEntry:
    row = db.get(EmployeeCareerEntry, entry_id)
    if row is None or (employee_id is not None and row.employee_id != employee_id):
        raise HTTPException(status_code=404, detail="Entry not found")
    return row


def update_entry(db: Session, row: EmployeeCareerEntry, payload: dict, user) -> EmployeeCareerEntry:
    entry = clean_entry({**serialize(row), **payload})
    problem = entry_problem(entry)
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    for k, v in entry.items():
        setattr(row, k, v)
    row.updated_by_name = _actor_name(user)
    row.updated_at = datetime.now(timezone.utc)
    db.flush()
    return row


def delete_entry(db: Session, row: EmployeeCareerEntry) -> None:
    db.delete(row)
    db.flush()
