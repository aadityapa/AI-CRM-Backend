"""Six sidebar pages become grantable tabs (25 Nov 2026).

User report: "in Access Control some newly added tabs are missing". RMG Desk,
Careers Applications, E-invoices, Received Amount, Received TDS and Expenses
were sidebar pages decided by a role or an approval only, so Admin could not
switch them on or off per role. They are now ordinary tabs
(`access_registry.TABS`). For a CONFIGURED role (tab_access not NULL) an absent
key now means "not shown", so this migration writes each page into every saved
role that saw it before — nothing changes on deploy:

* screening-desk       — RMG, and custom roles holding `profile.rmg_screening`
                         (a never-configured Approvals list on a role named GM)
* careers-applications — roles granting `requirements`, and the screeners above
* e-invoices           — Finance / Sales family roles granting `invoices`
* received-amounts, received-tds, expenses — the Finance role

Roles that were never configured (NULL) keep following the product's rules.
Never lowers a grant. Downgrade is a no-op.

Revision ID: 0161
Revises: 0160
"""
from __future__ import annotations

import json

import sqlalchemy as sa
from alembic import op

revision = "0161"
down_revision = "0160"
branch_labels = None
depends_on = None

#: Frozen copy of the rule above (PURE, pinned by tests/test_page_tabs.py).
SCREENING = "profile.rmg_screening"


def _load(raw):
    if raw is None:
        return None
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def pages_for(name: str, tabs: dict, actions, builtin: bool) -> list[str]:
    """The new page keys a saved role saw before 0161 (PURE)."""
    n = str(name or "").strip().lower()
    if builtin:
        screener = n == "rmg" and (actions is None or SCREENING in actions)
    else:
        screener = (SCREENING in actions) if isinstance(actions, list) else n == "gm"
    sales_or_finance = n in ("sales", "sales_head", "finance") or "sales" in n or "finance" in n
    out: list[str] = []
    if screener:
        out.append("screening-desk")
    if screener or tabs.get("requirements"):
        out.append("careers-applications")
    if sales_or_finance and tabs.get("invoices"):
        out.append("e-invoices")
    if builtin and n == "finance":
        out += ["received-amounts", "received-tds", "expenses"]
    return out


def _apply(bind, query: str, table: str, builtin: bool) -> None:
    try:
        rows = bind.execute(sa.text(query)).fetchall()
    except Exception:  # noqa: BLE001 — a database before the columns
        return
    for rid, name, raw_tabs, raw_actions in rows:
        tabs = _load(raw_tabs)
        if not isinstance(tabs, dict) or not tabs:
            continue
        actions = _load(raw_actions)
        added = False
        for key in pages_for(name, tabs, actions, builtin):
            if not tabs.get(key):
                tabs[key] = "view"
                added = True
        if added:
            bind.execute(sa.text(f"UPDATE {table} SET tab_access = :t WHERE id = :i"),
                         {"t": json.dumps(tabs), "i": rid})
            print(f"[0161] {table} #{rid} {name}: pages added")


def upgrade() -> None:
    bind = op.get_bind()
    _apply(bind, "SELECT id, CAST(name AS TEXT), tab_access, action_access FROM roles", "roles", True)
    _apply(bind, "SELECT id, name, tab_access, action_access FROM custom_roles", "custom_roles", False)


def downgrade() -> None:
    pass
