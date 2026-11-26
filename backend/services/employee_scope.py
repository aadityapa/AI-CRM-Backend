"""An employee-only login never reads the CRM's deal data (26 Nov 2026).

User report with screenshots: an employee (roles Employee + Interviewer) opened
Opportunities and saw the Sales pipeline — customers, budgets, the CTC slab, the
commercial details. An employee only needs the open roles and their JDs, which
`/api/my-workspace/opportunities` already serves (title + JD + skills, no customer,
no money). So whatever grants such a role carries, the deal / position endpoints
refuse it, and the Opportunities page shows the employee view instead.

Employee-only = the login HOLDS the "Employee" custom role and nothing else
except the "Interviewer" panel role (`EMPLOYEE_ONLY_ROLES`). Anyone who also
holds a built-in role, Hiring Manager, GM, … keeps their own view.
"""
from __future__ import annotations

from fastapi import HTTPException

EMPLOYEE_ROLE = "employee"
EMPLOYEE_ONLY_ROLES = frozenset({"employee", "interviewer"})
REFUSAL = ("Open positions are under My Workspace ▸ Open positions — "
           "the role and its job description, with Apply.")


def held_role_names(user) -> set[str]:
    held = getattr(user, "held_roles", None) or getattr(user, "roles", None) or set()
    return {str(r).strip().lower() for r in held if str(r).strip()}


def names_are_employee_only(names) -> bool:
    """PURE. True when a set of role names is Employee (+ Interviewer) and nothing else."""
    low = {str(r).strip().lower() for r in (names or ()) if str(r).strip()}
    return EMPLOYEE_ROLE in low and low <= EMPLOYEE_ONLY_ROLES


def employee_only(user) -> bool:
    """PURE. True for a login whose only roles are Employee (+ Interviewer)."""
    if user is None or getattr(user, "is_admin", False):
        return False
    return names_are_employee_only(held_role_names(user))


# 25 Nov 2026: the Interview Platform's Reports / Dashboard / Templates / ATS /
# Integrity pages list EVERY candidate. An employee reads only their own AI
# interviews — under My Workspace (`/api/my-workspace/interviews`).
PLATFORM_REFUSAL = ("The interview reports list every candidate. Your own AI interviews and their "
                    "reports are under Reports ▸ My AI reports (My Workspace ▸ AI interviews).")


def refuse_employee_only(user) -> None:
    if employee_only(user):
        raise HTTPException(status_code=403, detail=REFUSAL)
