"""Admin user-management services.

User records live in the legacy registration_data table (owned by auth_db.py,
raw SQL). We REUSE auth_db.register_user — which applies the platform's
PBKDF2-HMAC-SHA256 password hashing (auth_db._hash_password) and IST
timestamps — instead of reimplementing any of it. CRM roles live in the
user_roles/roles tables (SQLAlchemy models).
"""
from __future__ import annotations

import json

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from auth_db import register_user
from crm_db import CrmNotConfiguredError, crm_database_url
from crm_deps import PageParams
from models import Employee, Role, RoleName, UserRole
from models.user_profiles import UserProfile

VALID_ROLE_NAMES = [m.value for m in RoleName]


def _legacy_db_target() -> str:
    """psycopg2 DSN of the database holding registration_data.

    The CRM session reads registration_data through the same Postgres the CRM
    is configured for, so that DSN (minus the SQLAlchemy driver suffix) is the
    correct target for auth_db's raw-SQL helpers.
    """
    try:
        url = crm_database_url()
    except CrmNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return url.replace("postgresql+psycopg2://", "postgresql://", 1)


def _role_member(name: str) -> RoleName:
    for member in RoleName:
        if member.value == name:
            return member
    raise HTTPException(
        status_code=400,
        detail=f"Unknown CRM role '{name}'. Valid roles: {', '.join(VALID_ROLE_NAMES)}",
    )


def _display_name(db: Session, user_id: int) -> str:
    row = _require_user_row(db, user_id)
    return row.get("full_name") or row.get("username") or f"User #{user_id}"


#: A ROLE is what lets someone into the CRM — a user left with none is refused
#: everywhere ("No CRM role is assigned").
_ENTRY_MESSAGE = (
    "{name} has no built-in role, so {what} would leave them with no role at all and the CRM would "
    "refuse them (\"No CRM role is assigned\"). Give them a built-in role in Edit Roles first{hint}."
)


def _refuse_roleless(db: Session, user_id: int, what: str) -> None:
    raise HTTPException(status_code=400, detail=_ENTRY_MESSAGE.format(
        name=_display_name(db, user_id), what=what, hint=""))


def _get_or_create_role(db: Session, member: RoleName) -> Role:
    role = db.execute(select(Role).where(Role.name == member)).scalar_one_or_none()
    if role is None:
        role = Role(name=member)
        db.add(role)
        db.flush()
    return role


def _roles_map(db: Session, user_ids: list[int]) -> dict[int, list[str]]:
    out: dict[int, list[str]] = {}
    if not user_ids:
        return out
    rows = db.execute(
        select(UserRole.user_id, Role.name)
        .join(Role, Role.id == UserRole.role_id)
        .where(UserRole.user_id.in_(user_ids))
    ).all()
    for uid, rname in rows:
        out.setdefault(uid, []).append(rname.value if hasattr(rname, "value") else str(rname))
    for uid in out:
        out[uid].sort()
    return out


def _require_user_row(db: Session, user_id: int) -> dict:
    row = db.execute(
        sa.text(
            "SELECT id, full_name, email, username, role, "
            "COALESCE(is_active, TRUE) AS is_active "
            "FROM registration_data WHERE id = :i"
        ),
        {"i": user_id},
    ).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="User not found")
    return dict(row)


def _user_out(row: dict, roles: list[str], tab_access: list[str] | None = None,
              custom_roles: list[str] | None = None) -> dict:
    return {
        # Admin/CEO-defined roles (Access Control ▸ Roles), kept apart from the
        # built-in `roles` so the UI can chip them differently.
        "custom_roles": list(custom_roles or []),
        "id": row["id"],
        "full_name": row["full_name"] or "",
        "email": row["email"] or "",
        "username": row["username"] or "",
        "legacy_role": row["role"] or "",
        "is_active": bool(row["is_active"]),
        "roles": roles,
        # None => no override (full role-based access); list => allowed tab keys.
        "tab_access": tab_access,
    }


def _decode_tab_access(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    try:
        val = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if isinstance(val, list):
        return [str(x) for x in val]
    return None


def _tab_access_map(db: Session, user_ids: list[int]) -> dict[int, list[str] | None]:
    out: dict[int, list[str] | None] = {}
    if not user_ids:
        return out
    rows = db.execute(
        select(UserProfile.user_id, UserProfile.tab_access).where(UserProfile.user_id.in_(user_ids))
    ).all()
    for uid, raw in rows:
        out[uid] = _decode_tab_access(raw)
    return out


def tab_exceptions_map(db: Session, user_ids: list[int]) -> dict[int, dict | None]:
    """`{user_id: {"add", "hide", "legacy"} | None}` — see services/tab_exceptions."""
    from services.tab_exceptions import parse
    if not user_ids:
        return {}
    rows = db.execute(
        select(UserProfile.user_id, UserProfile.tab_access).where(UserProfile.user_id.in_(user_ids))
    ).all()
    return {uid: parse(raw) for uid, raw in rows}


def access_page(db: Session, user_id: int) -> dict:
    """Everything the Manage ▸ Roles & tabs page needs about one login: what the
    roles give, this person's exceptions, and what they can open right now."""
    from services import access_registry as reg
    from services import tab_exceptions as tx
    from services.access_templates import effective_access, role_grants
    from services.custom_roles import custom_roles_by_user
    from services.employee_scope import names_are_employee_only

    _require_user_row(db, user_id)
    builtin = _roles_map(db, [user_id]).get(user_id, [])
    custom = sorted(custom_roles_by_user(db, [user_id]).get(user_id, []))
    full = bool({"Admin", "CEO"} & set(builtin))
    role_tabs, role_fields, _ = ({}, {}, None) if full else role_grants(db, user_id)
    if role_tabs:
        role_tabs = reg.with_implied_tabs(role_tabs)
    acc = effective_access(db, user_id, set(builtin) | set(custom))
    ex = tab_exceptions_map(db, [user_id]).get(user_id)
    # Pages this login opens without a tab grant (role / membership / the RMG
    # screening approval) — the menu shows them, so the page must tick them.
    also_open = ["task-groups"] + (["my-leave"] if builtin and not full else [])
    if not full:
        from crm_deps import CurrentUser
        from services.action_permissions import screens_as_rmg
        from services.role_implications import with_implied
        if screens_as_rmg(db, CurrentUser(id=user_id, username="", roles=set(with_implied({*builtin, *custom})))):
            also_open += ["bench", "talent-pool"] + ([] if role_tabs else ["screening-desk", "careers-applications"])
    # A list saved before 24 Dec 2026: the role's tabs missing from it are the
    # ones Admin had most likely unticked — offered on the page, never assumed.
    unticked = sorted(k for k in role_tabs if k not in ex["add"] and k not in tx.NOT_ALLOWED
                      and k not in reg.IMPLIED_TABS) if ex and ex["legacy"] else []
    return {
        "user_id": user_id, "roles": builtin, "custom_roles": custom,
        "full": full,
        "employee_only": names_are_employee_only({*builtin, *custom}),
        "role_configured": bool(role_tabs),
        "role_tabs": role_tabs,
        "also_open": also_open,
        "role_iv_decides": any(k.startswith("iv:") for k in role_tabs),
        "exceptions": ex,
        "unticked_before": unticked,
        "effective": {"tabs": acc["tabs"], "hidden": acc["hidden"], "restricted": acc["visible_tabs"] is not None},
        "tabs": [
            {"key": t["key"], "label": t["label"], "group": t["group"], "default_roles": t["default_roles"],
             "subtabs": [{"key": k, "label": label,
                          "off_in_role": reg.subtab_choice(role_fields.get(t["key"]), k) == "hide"}
                         for k, label in tx.subtabs_of(t["key"]).items()]}
            for t in reg.registry()["tabs"] if t["key"] not in tx.NOT_ALLOWED
        ],
        "hide_only": [{"key": k, "label": v} for k, v in tx.HIDE_ONLY_PAGES.items()],
    }


def set_tab_exceptions(db: Session, user_id: int, add: dict | None, hide: list | None) -> dict:
    """Save what differs from the roles for this one login (nothing left → cleared).
    Returns the fresh `access_page`."""
    from services import access_registry as reg
    from services.access_templates import role_grants
    from services.tab_exceptions import clean

    _require_user_row(db, user_id)
    if {"Admin", "CEO"} & set(_roles_map(db, [user_id]).get(user_id, [])):
        raise HTTPException(status_code=400, detail="Admin and CEO always see every tab — change their role instead.")
    role_tabs, _, _ = role_grants(db, user_id)
    try:
        value = clean(add, hide, reg.with_implied_tabs(role_tabs) if role_tabs else {})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    encoded = json.dumps(value) if value else None
    profile = db.execute(select(UserProfile).where(UserProfile.user_id == user_id)).scalar_one_or_none()
    if profile is None:
        db.add(UserProfile(user_id=user_id, tab_access=encoded))
    else:
        profile.tab_access = encoded
    db.commit()
    return access_page(db, user_id)


def get_tab_access(db: Session, user_id: int) -> list[str] | None:
    _require_user_row(db, user_id)
    raw = db.execute(
        select(UserProfile.tab_access).where(UserProfile.user_id == user_id)
    ).scalar_one_or_none()
    return _decode_tab_access(raw)


def get_field_access(db: Session, user_id: int) -> dict | None:
    raw = db.execute(
        select(UserProfile.field_access).where(UserProfile.user_id == user_id)
    ).scalar_one_or_none()
    if not raw:
        return None
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else None
    except (ValueError, TypeError):
        return None


def set_tab_access(db: Session, user_id: int, tabs: list[str] | None,
                   field_access: dict | None = None) -> dict:
    row = _require_user_row(db, user_id)
    # Normalise: None (or empty -> None) clears the override; else store a JSON array.
    encoded = None
    if tabs:
        clean = sorted({str(t).strip() for t in tabs if str(t).strip()})
        encoded = json.dumps(clean) if clean else None
    # field_access: keep only non-empty per-tab lists; empty -> no restriction (None).
    fa_encoded = None
    if field_access:
        cleaned = {
            str(k): sorted({str(x) for x in v})
            for k, v in field_access.items()
            if isinstance(v, list) and v
        }
        fa_encoded = json.dumps(cleaned) if cleaned else None
    profile = db.execute(
        select(UserProfile).where(UserProfile.user_id == user_id)
    ).scalar_one_or_none()
    if profile is None:
        profile = UserProfile(user_id=user_id, tab_access=encoded, field_access=fa_encoded)
        db.add(profile)
    else:
        profile.tab_access = encoded
        profile.field_access = fa_encoded
    db.commit()
    roles = _roles_map(db, [user_id]).get(user_id, [])
    return _user_out(row, roles, _decode_tab_access(encoded))


#: Status filter values on the Users tab.
USER_STATUSES = ("active", "inactive", "no_role", "password_pending", "left")


def _role_user_ids(db: Session, role: str) -> set[int]:
    """Users holding `role` — a built-in role name or a custom role name."""
    member = next((m for m in RoleName if m.value == role), None)
    if member is not None:
        return set(db.execute(
            select(UserRole.user_id).join(Role, Role.id == UserRole.role_id).where(Role.name == member)
        ).scalars().all())
    from models.custom_roles import CustomRole, UserCustomRole
    return set(db.execute(
        select(UserCustomRole.user_id).join(CustomRole, CustomRole.id == UserCustomRole.custom_role_id)
        .where(sa.func.lower(CustomRole.name) == role.strip().lower())
    ).scalars().all())


def _users_with_any_role(db: Session) -> set[int]:
    ids = set(db.execute(select(UserRole.user_id)).scalars().all())
    from models.custom_roles import CustomRole, UserCustomRole
    ids |= set(db.execute(
        select(UserCustomRole.user_id).join(CustomRole, CustomRole.id == UserCustomRole.custom_role_id)
        .where(CustomRole.is_active.is_(True))
    ).scalars().all())
    return ids


def _optional_user_facts(db: Session, ids: list[int]) -> tuple[dict[int, str], set[int]]:
    """Last successful sign-in (ISO, from login_data) and who must change their
    password — both best-effort: a table / column that is not there reads empty."""
    last: dict[int, str] = {}
    pending: set[int] = set()
    if not ids:
        return last, pending
    try:
        with db.begin_nested():
            for uid, at in db.execute(sa.text(
                "SELECT user_id, MAX(login_at_ist) FROM login_data WHERE success = 1 AND user_id IN :ids "
                "GROUP BY user_id").bindparams(sa.bindparam("ids", expanding=True)), {"ids": ids}).all():
                if uid is not None and at:
                    last[int(uid)] = str(at)
    except Exception:  # noqa: BLE001
        pass
    try:
        with db.begin_nested():
            pending = {int(i) for i in db.execute(sa.text(
                "SELECT id FROM registration_data WHERE COALESCE(must_change_password, FALSE) AND id IN :ids"
            ).bindparams(sa.bindparam("ids", expanding=True)), {"ids": ids}).scalars().all()}
    except Exception:  # noqa: BLE001
        pass
    return last, pending


def _password_pending_ids(db: Session) -> set[int] | None:
    try:
        with db.begin_nested():
            return {int(i) for i in db.execute(sa.text(
                "SELECT id FROM registration_data WHERE COALESCE(must_change_password, FALSE)")).scalars().all()}
    except Exception:  # noqa: BLE001 — column not there yet
        return None


def list_users(db: Session, p: PageParams, *, status: str | None = None,
               role: str | None = None) -> tuple[list[dict], dict]:
    """Application logins (legacy role = hr), newest-id order kept stable.

    Filters (7 Oct 2026): `status` active · inactive · no_role · password_pending · left,
    `role` = a built-in or custom role name. `meta.counts` gives the header tiles
    over the WHOLE list (search applied, filters not), so the numbers never move
    when a chip is clicked."""
    if status and status not in USER_STATUSES:
        raise HTTPException(status_code=400, detail=f"status must be one of {', '.join(USER_STATUSES)}")
    # Users tab manages application login accounts only (legacy role = hr).
    # Candidate interview accounts stay out of Admin/CEO user management.
    base = ["LOWER(role) = 'hr'"]
    params: dict = {}
    if p.search:
        base.append("(LOWER(username) LIKE :like OR LOWER(email) LIKE :like OR LOWER(full_name) LIKE :like)")
        params["like"] = f"%{p.search.lower()}%"
    all_rows = db.execute(
        sa.text(f"SELECT id, COALESCE(is_active, TRUE) AS is_active FROM registration_data WHERE {' AND '.join(base)}"),
        params,
    ).mappings().all()
    with_role = _users_with_any_role(db)
    pending_all = _password_pending_ids(db) or set()
    every = [int(r["id"]) for r in all_rows]
    active_ids = {int(r["id"]) for r in all_rows if r["is_active"]}
    counts = {
        "total": len(every),
        "active": len(active_ids),
        "inactive": len(every) - len(active_ids),
        "no_role": len([i for i in every if i not in with_role]),
        "password_pending": len([i for i in every if i in pending_all]),
    }
    # Logins still on although the person is Inactive on Employees (30 Dec 2026).
    left: set[int] = set()
    try:
        with db.begin_nested():
            from services.employee_login import left_logins
            left = set(left_logins(db)) & active_ids
    except Exception:  # noqa: BLE001 — a chip never breaks the list
        pass
    counts["left"] = len(left)
    keep = set(every)
    if status == "left":
        keep &= left
    elif status == "active":
        keep &= active_ids
    elif status == "inactive":
        keep -= active_ids
    elif status == "no_role":
        keep -= with_role
    elif status == "password_pending":
        keep &= pending_all
    if role:
        keep &= _role_user_ids(db, role)
    ordered = [i for i in every if i in keep]
    ordered.sort()
    total = len(ordered)
    page_ids = ordered[p.offset:p.offset + p.limit]
    rows = []
    if page_ids:
        rows = db.execute(
            sa.text(
                "SELECT id, full_name, email, username, role, "
                "COALESCE(is_active, TRUE) AS is_active "
                "FROM registration_data WHERE id IN :ids ORDER BY id ASC"
            ).bindparams(sa.bindparam("ids", expanding=True)),
            {"ids": page_ids},
        ).mappings().all()
    ids = [r["id"] for r in rows]
    roles = _roles_map(db, ids)
    tabs = _tab_access_map(db, ids)
    from services.custom_roles import custom_roles_by_user
    customs = custom_roles_by_user(db, ids)
    last_login, pending = _optional_user_facts(db, ids)
    exceptions = tab_exceptions_map(db, ids)
    linked = set(db.execute(select(Employee.user_id).where(Employee.user_id.in_(ids or [-1]))).scalars().all())
    users = []
    for r in rows:
        out = _user_out(dict(r), roles.get(r["id"], []), tabs.get(r["id"]),
                        custom_roles=customs.get(r["id"], []))
        out["last_login"] = last_login.get(r["id"])
        out["tab_exceptions"] = exceptions.get(r["id"])
        out["must_change_password"] = r["id"] in pending
        out["has_employee"] = r["id"] in linked
        users.append(out)
    pages = (total + p.limit - 1) // p.limit if p.limit else 1
    meta = {"page": p.page, "limit": p.limit, "total": total, "pages": pages, "counts": counts}
    return users, meta


def create_user(db: Session, full_name: str, email: str, username: str,
                password: str, legacy_role: str, role_names: list[str],
                custom_role_ids: list[int] | None = None) -> dict:
    """Create a login with built-in roles and/or custom roles (25 Sep 2026: a
    GM or Sales Manager can be created directly — a custom role alone is
    enough to reach the CRM)."""
    from services.custom_roles import set_user_roles, validate_role_ids

    # Validate CRM roles BEFORE touching the legacy table.
    members = [_role_member(n) for n in dict.fromkeys(role_names or [])]
    custom_ids = validate_role_ids(db, custom_role_ids)
    if not members and not custom_ids:
        raise HTTPException(
            status_code=400,
            detail="Assign at least one CRM role so the user can access the application.",
        )
    try:
        created = register_user(
            _legacy_db_target(),
            full_name=full_name, email=email, username=username,
            password=password, role=legacy_role or "hr",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    user_id = int(created["id"])
    for member in members:
        role = _get_or_create_role(db, member)
        db.add(UserRole(user_id=user_id, role_id=role.id))
    customs = set_user_roles(db, user_id, custom_ids) if custom_ids else []
    db.commit()
    row = _require_user_row(db, user_id)
    return _user_out(row, sorted(m.value for m in members), custom_roles=customs)


def replace_roles(db: Session, user_id: int, role_names: list[str],
                  custom_role_ids: list[int] | None = None, actor_id: int | None = None) -> dict:
    """Replace the built-in roles and — when `custom_role_ids` is given — the
    custom roles too, in ONE save (the Edit Roles dialog lists both). `None`
    leaves the custom set untouched so older callers keep their behaviour."""
    from services.custom_roles import custom_roles_by_user, set_user_roles

    row = _require_user_row(db, user_id)
    members = [_role_member(n) for n in dict.fromkeys(role_names or [])]
    if not ({m.value for m in members} & ADMIN_ROLE_NAMES):
        guard_admin_removal(db, user_id, actor_id, "remove the Admin / CEO role from")
    db.execute(delete(UserRole).where(UserRole.user_id == user_id))
    for member in members:
        role = _get_or_create_role(db, member)
        db.add(UserRole(user_id=user_id, role_id=role.id))
    if custom_role_ids is not None:
        customs = set_user_roles(db, user_id, custom_role_ids)   # validates
    else:
        customs = custom_roles_by_user(db, [user_id]).get(user_id, [])
    if not members and not customs:
        # Clearing every role locks the account out of the CRM (no role = 403
        # everywhere). Deactivate it instead.
        raise HTTPException(
            status_code=400,
            detail="Keep at least one role — with none the user cannot open the CRM. "
                   "To remove their access, deactivate the account instead.")
    db.commit()
    return _user_out(row, sorted(m.value for m in members), custom_roles=customs)


def set_user_active(db: Session, user_id: int, active: bool, actor_id: int | None = None,
                    reason: str | None = None) -> dict:
    """(De)activate a login. Deactivating needs a reason (≥ MIN_REASON chars — it is
    the audit trail's answer to "why can't X sign in?"), never yourself, never the
    last active Admin / CEO (7 Oct 2026)."""
    _require_user_row(db, user_id)
    if not active:
        if actor_id is not None and int(actor_id) == int(user_id):
            raise HTTPException(status_code=400, detail="You cannot deactivate your own account.")
        if len((reason or "").strip()) < MIN_REASON:
            raise HTTPException(status_code=400,
                                detail=f"Give a reason for deactivating (at least {MIN_REASON} characters).")
        guard_admin_removal(db, user_id, None, "deactivate")
    db.execute(
        sa.text("UPDATE registration_data SET is_active = :a WHERE id = :i"),
        {"a": active, "i": user_id},
    )
    released: list[int] = []
    if not active:
        # 14 Oct 2026 — a person who left must not stay on any position's sourcing
        # team (reported: Sweety Falke, deactivated, still listed on C-2026-00101).
        try:
            from services.requirement_assignments import release_user
            with db.begin_nested():
                released = release_user(db, user_id, reason, actor_id)
        except Exception:  # noqa: BLE001 — the deactivation itself must still go through
            released = []
    db.commit()
    row = _require_user_row(db, user_id)
    out = _user_out(row, _roles_map(db, [user_id]).get(user_id, []))
    if not active:
        out["released_positions"] = len(released)
    return out


def _table_has_column(db: Session, table: str, column: str) -> bool:
    """Does `table.column` exist? information_schema on Postgres, the SQLAlchemy
    inspector elsewhere (SQLite has no information_schema)."""
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        return bool(
            db.execute(
                sa.text(
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_name = :t AND column_name = :c"
                ),
                {"t": table, "c": column},
            ).scalar()
        )
    try:
        return any(col["name"] == column for col in sa.inspect(db.connection()).get_columns(table))
    except Exception:  # noqa: BLE001 — no such table
        return False


#: Rows that belong to the LOGIN itself — removed with the account. Anything else
#: pointing at the user is HISTORY (they created / approved / owned something).
_OWNED_REFS: tuple[tuple[str, str], ...] = (
    ("user_roles", "user_id"), ("user_profiles", "user_id"), ("user_custom_roles", "user_id"),
    ("notifications", "user_id"), ("user_table_preferences", "user_id"), ("user_notify_prefs", "user_id"),
    ("timesheet_drafts", "user_id"), ("requirement_watchers", "user_id"), ("opportunity_watchers", "user_id"),
    ("invoice_watchers", "user_id"), ("login_history", "user_id"), ("login_data", "user_id"),
    ("password_reset_tokens", "user_id"), ("requirement_ta_assignments", "user_id"),
)
#: The person's record survives the login: the link is cleared, never the employee.
_UNLINK_REFS: tuple[tuple[str, str], ...] = (("employees", "user_id"),)

#: References that are history even where no FK constraint exists (activity logs
#: carry plain user ids) — counted on every dialect.
_HISTORY_REFS: tuple[tuple[str, str, str], ...] = (
    ("opportunities", "created_by", "opportunities created"),
    ("requirements", "created_by", "positions raised"),
    ("invoices", "created_by", "invoices created"),
    ("timesheets", "approved_by", "timesheets approved"),
    ("candidate_profiles", "ta_owner_id", "candidates owned"),
    ("interview_events", "created_by", "interview rounds"),
    ("leave_applications", "decided_by", "leave decisions"),
    ("requirements", "engineering_reviewed_by", "RMG approvals"),
    ("opportunities", "sales_head_approved_by", "Sales Head approvals"),
    ("ai_interview_links", "scheduled_by", "AI interviews scheduled"),
    ("opportunity_activity_log", "user_id", "opportunity activity"),
    ("requirement_activity_log", "user_id", "position activity"),
    ("candidate_profile_activity_log", "user_id", "candidate activity"),
    ("po_activity_log", "user_id", "purchase-order activity"),
    ("timesheet_activity_log", "user_id", "timesheet activity"),
)


def _fk_refs_postgres(db: Session) -> list[tuple[str, str]]:
    """Every (table, column) with a FOREIGN KEY to registration_data (Postgres)."""
    try:
        with db.begin_nested():
            rows = db.execute(sa.text(
                "SELECT c.conrelid::regclass::text AS tbl, a.attname AS col "
                "FROM pg_constraint c "
                "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey) "
                "WHERE c.contype = 'f' AND c.confrelid = 'registration_data'::regclass"
            )).all()
        return [(str(t).split(".")[-1].strip('"'), str(c)) for t, c in rows]
    except Exception:  # noqa: BLE001 — discovery is a bonus over the static list
        return []


def user_history(db: Session, user_id: int) -> list[dict]:
    """What this login did that other records point at — `[{label, count}]`, biggest
    first. Empty = the account can be deleted without rewriting anybody's history."""
    owned = set(_OWNED_REFS) | set(_UNLINK_REFS)
    refs: dict[tuple[str, str], str] = {(t, c): label for t, c, label in _HISTORY_REFS}
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        for t, c in _fk_refs_postgres(db):
            if (t, c) not in owned and (t, c) not in refs:
                refs[(t, c)] = t.replace("_", " ")
    out: list[dict] = []
    for (table, col), label in refs.items():
        if not _table_has_column(db, table, col):
            continue
        try:
            with db.begin_nested():
                n = db.execute(sa.text(f"SELECT COUNT(*) FROM {table} WHERE {col} = :i"),  # noqa: S608 — constants
                               {"i": user_id}).scalar() or 0
        except Exception:  # noqa: BLE001
            continue
        if n:
            out.append({"label": label, "count": int(n)})
    return sorted(out, key=lambda r: -r["count"])


def delete_user(db: Session, user_id: int, actor_id: int) -> dict:
    """Delete a login that has NO history (7 Oct 2026).

    The old path blanked every "approved by" and handed the person's opportunities,
    positions and invoices to the admin who clicked Delete — rewriting who owned
    and signed off what (and the Sales scoping / revenue split that reads it). An
    account that did anything is now DEACTIVATED, never deleted: 409 lists what it
    did. A mistaken / unused account still deletes cleanly."""
    row = _require_user_row(db, user_id)
    if user_id == actor_id:
        raise HTTPException(status_code=400, detail="You cannot delete your own account.")
    guard_admin_removal(db, user_id, None, "delete")
    history = user_history(db, user_id)
    if history:
        what = ", ".join(f"{h['count']} {h['label']}" for h in history[:4])
        raise HTTPException(
            status_code=409,
            detail=(f"{row.get('full_name') or row.get('username')} has history ({what}) — deleting would "
                    "rewrite who created and approved those records. Deactivate the account instead; "
                    "a deactivated account cannot sign in."),
        )
    for table, col in _OWNED_REFS:
        if _table_has_column(db, table, col):
            db.execute(sa.text(f"DELETE FROM {table} WHERE {col} = :i"), {"i": user_id})  # noqa: S608
    for table, col in _UNLINK_REFS:
        if _table_has_column(db, table, col):
            db.execute(sa.text(f"UPDATE {table} SET {col} = NULL WHERE {col} = :i"), {"i": user_id})  # noqa: S608
    try:
        db.execute(sa.text("DELETE FROM registration_data WHERE id = :i"), {"i": user_id})
        db.commit()
    except sa.exc.IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail=("This user is still referenced by other records and cannot be deleted. "
                    "Deactivate the user instead — deactivated accounts cannot sign in."),
        )
    return {"id": user_id, "username": row["username"], "full_name": row.get("full_name") or ""}


# ------------------------------------------------------------ guards (7 Oct 2026)

ADMIN_ROLE_NAMES = frozenset({"Admin", "CEO"})
#: Minimum length of a deactivation reason.
MIN_REASON = 5


def active_admin_ids(db: Session) -> set[int]:
    """Active logins holding the built-in Admin or CEO role."""
    rows = db.execute(
        select(UserRole.user_id, Role.name).join(Role, Role.id == UserRole.role_id)
    ).all()
    ids = {uid for uid, name in rows
           if (name.value if hasattr(name, "value") else str(name)) in ADMIN_ROLE_NAMES}
    if not ids:
        return set()
    active = db.execute(sa.text(
        "SELECT id FROM registration_data WHERE COALESCE(is_active, TRUE) AND id IN :ids"
    ).bindparams(sa.bindparam("ids", expanding=True)), {"ids": sorted(ids)}).scalars().all()
    return {int(i) for i in active}


def guard_admin_removal(db: Session, user_id: int, actor_id: int | None, what: str) -> None:
    """Refuse to take the last active Admin / CEO out (and your own admin role away).

    `what` completes "You cannot … yourself" / "… the last active Admin / CEO".
    Only relevant when the user currently IS an active admin."""
    admins = active_admin_ids(db)
    if int(user_id) not in admins:
        return
    if actor_id is not None and int(actor_id) == int(user_id):
        raise HTTPException(status_code=400,
                            detail="You cannot remove your own Admin / CEO role — ask another Admin.")
    if len(admins) <= 1:
        raise HTTPException(status_code=400,
                            detail=f"You cannot {what} the last active Admin / CEO — nobody could manage "
                                   "access afterwards. Make someone else Admin first.")


def open_work(db: Session, user_id: int) -> list[dict]:
    """Live work still pointing at this person — shown before deactivating so it can
    be handed over (a warning only; nothing is reassigned). `[{key, label, count, hint}]`."""
    from models import (
        CandidateProfile, Opportunity, PipelineStage, PipelineStatus, Requirement, RequirementStatus,
    )
    from services.candidate_profiles import REJECTED_BUCKET
    closed_profile = [PipelineStatus(s) for s in REJECTED_BUCKET] + [PipelineStatus.JOINED]
    out: list[dict] = []

    def _add(key: str, label: str, hint: str, stmt) -> None:
        try:
            with db.begin_nested():
                n = db.execute(stmt).scalar() or 0
        except Exception:  # noqa: BLE001 — one missing table must not hide the rest
            return
        if n:
            out.append({"key": key, "label": label, "count": int(n), "hint": hint})

    from sqlalchemy import func as _f
    _add("candidates", "Candidates they own as TA",
         "Reassign the TA owner so the candidates' notices reach someone.",
         select(_f.count()).select_from(CandidateProfile).where(
             CandidateProfile.ta_owner_id == user_id,
             _f.coalesce(CandidateProfile.is_hidden, False).is_(False),
             CandidateProfile.pipeline_status.notin_(closed_profile)))
    try:
        from models.requirements import RequirementTaAssignment
        live = [RequirementStatus.OPEN_FOR_SOURCING, RequirementStatus.POSTED_ON_PORTALS,
                RequirementStatus.IN_PROGRESS, RequirementStatus.PENDING_ENGINEERING_REVIEW,
                RequirementStatus.PENDING_HM_REVIEW]
        _add("positions", "Positions assigned to them",
             "They are taken off these sourcing teams automatically — assign another TA if needed.",
             select(_f.count()).select_from(RequirementTaAssignment)
             .join(Requirement, Requirement.id == RequirementTaAssignment.requirement_id)
             .where(RequirementTaAssignment.user_id == user_id, Requirement.status.in_(live)))
    except ImportError:
        pass
    _add("deals", "Open opportunities they raised",
         "Another Sales owner should pick these up.",
         select(_f.count()).select_from(Opportunity).where(
             Opportunity.created_by == user_id,
             Opportunity.pipeline_stage.in_([PipelineStage.NEW, PipelineStage.ACTIVE])))
    return out


def toggle_portal_access(db: Session, user_id: int) -> dict:
    _require_user_row(db, user_id)
    employee = db.execute(
        select(Employee).where(Employee.user_id == user_id)
    ).scalar_one_or_none()
    if employee is None:
        raise HTTPException(status_code=404, detail="No employee is linked to this user")
    employee.portal_access = not bool(employee.portal_access)
    db.commit()
    return {
        "user_id": user_id,
        "employee_id": employee.id,
        "portal_access": bool(employee.portal_access),
    }


# ------------------------------------------------------------ password reset

TEMP_PASSWORD_LENGTH = 12


def generate_temporary_password() -> str:
    """A policy-passing temporary password: letters, digits and a symbol."""
    import secrets
    import string
    alphabet = string.ascii_letters + string.digits
    body = "".join(secrets.choice(alphabet) for _ in range(TEMP_PASSWORD_LENGTH - 3))
    # Guarantee one of each class the policy may ask for, then shuffle.
    chars = list(body + secrets.choice(string.ascii_uppercase) + secrets.choice(string.digits) + secrets.choice("!@#$%"))
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def reset_password(db: Session, user_id: int, new_password: str | None, actor_id: int) -> dict:
    """Admin/CEO sets a user's password (23 Sep 2026).

    Blank → a temporary password is generated and RETURNED ONCE so the admin
    can hand it over; it is never stored in clear or logged. The same policy
    the self-service reset enforces applies (`password_hashing.validate_password`),
    and the user cannot reset their own account here — that is the ordinary
    change-password flow, which asks for the current one.
    """
    import password_hashing as pwh
    from auth_db import update_user_password

    if int(user_id) == int(actor_id):
        raise HTTPException(status_code=400, detail="Use Change password for your own account")
    row = _require_user_row(db, user_id)
    generated = not (new_password or "").strip()
    password = generate_temporary_password() if generated else str(new_password)
    try:
        pwh.validate_password(password)
    except pwh.PasswordPolicyError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    update_user_password(_legacy_db_target(), int(row["id"]), pwh.hash_password(password))
    # The next sign-in must set a password only the user knows (7 Oct 2026).
    from auth_db import set_must_change_password
    set_must_change_password(_legacy_db_target(), int(row["id"]), True)
    return {
        "id": int(row["id"]),
        "username": row["username"] or "",
        "email": row["email"] or "",
        "generated": generated,
        "temporary_password": password if generated else None,
    }


# ------------------------------------------------------------ access source

def set_access_source(db: Session, user_id: int, kind: str, ref_id: int | None) -> dict:
    """The Users-tab "Permissions from" dropdown. Since Access Templates were
    merged into Roles (27 Oct 2026) there are two choices: `role` — ONE custom
    role (any other custom role is dropped) — or `default` — no custom role,
    the user's built-in roles decide (their own permissions, else the product
    rules). Built-in roles stay in Edit Roles."""
    from services.custom_roles import (get_or_404 as _role_or_404, list_members,
                                       remove_user_from_all_roles, set_members)

    _require_user_row(db, user_id)
    kind = (kind or "default").strip().lower()
    if kind == "template":
        raise HTTPException(status_code=400,
                            detail="Access Templates were merged into Roles — pick a role instead")
    if kind == "role":
        if ref_id is None:
            raise HTTPException(status_code=400, detail="role id required")
        role = _role_or_404(db, int(ref_id))
        remove_user_from_all_roles(db, user_id)             # one role from this control
        current = [m["id"] for m in list_members(db, role.id)]
        set_members(db, role.id, current + [user_id])
    elif kind == "default":
        if not _roles_map(db, [user_id]).get(user_id):
            # "Built-in role" means "the rules of their built-in role" — a user
            # with none would be left with nothing (their custom role removed).
            _refuse_roleless(db, user_id, "switching to their built-in role")
        remove_user_from_all_roles(db, user_id)
    else:
        raise HTTPException(status_code=400, detail="kind must be default or role")
    db.commit()
    from services.custom_roles import custom_roles_by_user
    return {
        "user_id": user_id,
        "custom_roles": custom_roles_by_user(db, [user_id]).get(user_id, []),
        "roles": _roles_map(db, [user_id]).get(user_id, []),
    }
