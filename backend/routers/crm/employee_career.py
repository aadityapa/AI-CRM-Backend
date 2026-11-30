"""An employee's own career entries, read by staff and corrected by Admin (27 Nov 2026).

`GET /api/employees/{id}/career-entries` — any staff login that can open the
person (RMG / GM on Bench & Deployed, HR on Employees); never an employee-only
login (their own entries live under /api/my-workspace/history).
`PUT|DELETE /api/employees/{id}/career-entries/{entry_id}` — Admin / CEO only
(user rule: "if anything is wrong Admin can delete it from his end").

`GET|POST /api/users/{user_id}/employee-link` — Admin: which Employees record a
login is, the records whose email matches, link one, or create a record from
the login (so "Your login is not linked" is fixable from Access Control).
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from crm_deps import CurrentUser, get_crm_db, role_required, staff_crm_role
from models import Employee
from routers.crm.my_workspace import CareerEntryPatch
from schemas.common import envelope
from services import employee_career as svc

router = APIRouter(prefix="/api", tags=["CRM: Employee career entries"])

admin_only = role_required()


def _employee(db: Session, employee_id: int) -> Employee:
    emp = db.get(Employee, employee_id)
    if emp is None:
        raise HTTPException(status_code=404, detail="Employee not found")
    return emp


@router.get("/employees/{employee_id}/career-entries")
def career_entries(employee_id: int, db: Session = Depends(get_crm_db),
                   user: CurrentUser = Depends(staff_crm_role)):
    _employee(db, employee_id)
    return envelope(data=svc.list_entries(db, employee_id),
                    meta={"can_edit": bool(getattr(user, "is_admin", False))})


@router.put("/employees/{employee_id}/career-entries/{entry_id}")
def career_entry_edit(employee_id: int, entry_id: int, payload: CareerEntryPatch,
                      db: Session = Depends(get_crm_db), user: CurrentUser = Depends(admin_only)):
    row = svc.get_entry(db, entry_id, employee_id=employee_id)
    svc.update_entry(db, row, payload.model_dump(exclude_unset=True), user)
    db.commit()
    return envelope(data=svc.serialize(row), message="Entry corrected")


@router.delete("/employees/{employee_id}/career-entries/{entry_id}")
def career_entry_delete(employee_id: int, entry_id: int, db: Session = Depends(get_crm_db),
                        user: CurrentUser = Depends(admin_only)):
    row = svc.get_entry(db, entry_id, employee_id=employee_id)
    svc.delete_entry(db, row)
    db.commit()
    return envelope(data={"id": entry_id}, message="Entry removed")


@router.get("/employees/{employee_id}/referrals")
def employee_referrals(employee_id: int, db: Session = Depends(get_crm_db),
                       user: CurrentUser = Depends(staff_crm_role)):
    """The people this employee referred (27 Nov 2026, user ask: "this also in
    record") — for the staff pages that open the person; the staff view adds
    the candidate / candidacy ids so TA can open them."""
    from models.employee_portal import EmployeeReferral
    from services import employee_referrals as refs

    emp = _employee(db, employee_id)
    rows = db.execute(select(EmployeeReferral).where(EmployeeReferral.employee_id == emp.id)
                      .order_by(EmployeeReferral.id.desc())).scalars().all()
    out = []
    for r in rows:
        item = refs.serialize(db, r)
        item["candidate_id"] = r.candidate_id
        item["profile_id"] = r.profile_id
        out.append(item)
    return envelope(data=out, meta=refs.referral_counts(db, emp))


# ---------------------------------------------------------------- login ↔ Employees record

class EmployeeLinkIn(BaseModel):
    employee_id: int | None = None
    create: bool = False
    first_name: str | None = Field(default=None, max_length=120)
    last_name: str | None = Field(default=None, max_length=120)
    employee_code: str | None = Field(default=None, max_length=32)


def _login_row(db: Session, user_id: int) -> dict:
    from sqlalchemy import text
    row = db.execute(text("SELECT id, full_name, email, username FROM registration_data WHERE id = :i"),
                     {"i": user_id}).mappings().first()
    if row is None:
        raise HTTPException(status_code=404, detail="Login not found")
    return dict(row)


def _emp_brief(e: Employee) -> dict:
    return {"id": e.id, "name": " ".join(x for x in (e.first_name, e.last_name) if x),
            "employee_code": e.employee_code, "email": e.email, "personal_email": e.personal_email,
            "is_active": bool(e.is_active), "user_id": e.user_id}


SEARCH_LIMIT = 12


def name_parts(full_name: str) -> tuple[str, str]:
    """PURE. "Payal  Kanwar" → ("payal", "kanwar"); one word → (word, "")."""
    words = [w for w in str(full_name or "").strip().lower().split() if w]
    if not words:
        return "", ""
    return words[0], (words[-1] if len(words) > 1 else "")


def _name_matches(db: Session, full_name: str, skip: set[int]) -> list[Employee]:
    """Records whose first + last name are the login's (30 Nov 2026) — the record
    HR made with another mailbox (personal Gmail, a typo) is still offered."""
    first, last = name_parts(full_name)
    if not first:
        return []
    q = select(Employee).where(func.lower(func.trim(Employee.first_name)) == first)
    if last:
        q = q.where(func.lower(func.trim(func.coalesce(Employee.last_name, ""))) == last)
    rows = db.execute(q.order_by(Employee.id).limit(SEARCH_LIMIT)).scalars().all()
    return [e for e in rows if e.id not in skip]


def _search(db: Session, term: str, skip: set[int]) -> list[Employee]:
    """Any Employees record by name, Emp ID or email (30 Nov 2026) — so Admin can
    link a record whose email has nothing in common with the login."""
    from services.search_terms import clean_search

    term = clean_search(term or "")
    if len(term) < 2:
        return []
    like = f"%{term.lower()}%"
    full = func.lower(func.coalesce(Employee.first_name, "") + " " + func.coalesce(Employee.last_name, ""))
    rows = db.execute(select(Employee).where(or_(
        full.like(like),
        func.lower(func.coalesce(Employee.employee_code, "")).like(like),
        func.lower(func.coalesce(Employee.email, "")).like(like),
        func.lower(func.coalesce(Employee.personal_email, "")).like(like),
    )).order_by(Employee.is_active.desc(), Employee.first_name, Employee.id).limit(SEARCH_LIMIT)).scalars().all()
    return [e for e in rows if e.id not in skip]


@router.get("/users/{user_id}/employee-link")
def employee_link(user_id: int, q: str | None = None, db: Session = Depends(get_crm_db),
                  user: CurrentUser = Depends(admin_only)):
    login = _login_row(db, user_id)
    linked = db.execute(select(Employee).where(Employee.user_id == user_id)).scalars().first()
    emails = {str(login.get("email") or "").strip().lower(), str(login.get("username") or "").strip().lower()}
    emails = {e for e in emails if e and "@" in e}
    matches = []
    if emails:
        matches = db.execute(select(Employee).where(or_(
            func.lower(func.trim(func.coalesce(Employee.email, ""))).in_(emails),
            func.lower(func.trim(func.coalesce(Employee.personal_email, ""))).in_(emails),
        )).order_by(Employee.id)).scalars().all()
    skip = {e.id for e in matches} | ({linked.id} if linked else set())
    by_name = [] if linked else _name_matches(db, login.get("full_name") or "", skip)
    skip |= {e.id for e in by_name}
    found = _search(db, q, skip) if q else []
    return envelope(data={
        "login": login,
        "linked": _emp_brief(linked) if linked else None,
        "matches": [_emp_brief(e) for e in matches if not linked or e.id != linked.id],
        "name_matches": [_emp_brief(e) for e in by_name],
        "search": [_emp_brief(e) for e in found],
    })


@router.post("/users/{user_id}/employee-link")
def employee_link_set(user_id: int, payload: EmployeeLinkIn, db: Session = Depends(get_crm_db),
                      user: CurrentUser = Depends(admin_only)):
    from services import access_audit as audit
    login = _login_row(db, user_id)
    current = db.execute(select(Employee).where(Employee.user_id == user_id)).scalars().first()
    if payload.create:
        if current is not None:
            raise HTTPException(status_code=409, detail=f"This login is already {current.first_name}'s Employees record.")
        email = str(login.get("email") or "").strip().lower()
        if not email or "@" not in email:
            raise HTTPException(status_code=400, detail="The login has no email to make a record from.")
        if db.execute(select(Employee.id).where(func.lower(Employee.email) == email)).scalar():
            raise HTTPException(status_code=409, detail="An Employees record with this email already exists — link it instead.")
        full = str(login.get("full_name") or "").strip()
        first = (payload.first_name or (full.split(" ", 1)[0] if full else "")).strip()
        last = (payload.last_name if payload.last_name is not None
                else (full.split(" ", 1)[1] if " " in full else "")).strip()
        if not first:
            raise HTTPException(status_code=400, detail="A first name is needed.")
        emp = Employee(first_name=first, last_name=last or None, email=email, user_id=user_id,
                       employee_code=(payload.employee_code or "").strip() or None)
        db.add(emp)
        db.flush()
        what = f"Employees record created from the login ({emp.email})"
    else:
        if not payload.employee_id:
            raise HTTPException(status_code=400, detail="Pick an Employees record, or choose create.")
        emp = _employee(db, payload.employee_id)
        if emp.user_id and emp.user_id != user_id:
            raise HTTPException(status_code=409, detail="That Employees record is linked to another login — unlink it there first.")
        if current is not None and current.id != emp.id:
            current.user_id = None
        emp.user_id = user_id
        what = f"Login linked to Employees record #{emp.id} ({emp.email})"
    db.commit()
    audit.record(db, actor=user, action="user.employee_linked", target_user_id=user_id, summary=what)
    db.commit()
    return envelope(data=_emp_brief(emp), message=what)


@router.delete("/users/{user_id}/employee-link")
def employee_link_clear(user_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(admin_only)):
    from services import access_audit as audit
    current = db.execute(select(Employee).where(Employee.user_id == user_id)).scalars().first()
    if current is None:
        return envelope(data=None, message="This login is not linked to any Employees record")
    current.user_id = None
    db.commit()
    audit.record(db, actor=user, action="user.employee_unlinked", target_user_id=user_id,
                 summary=f"Login unlinked from Employees record #{current.id}")
    db.commit()
    return envelope(data=None, message="Unlinked")
