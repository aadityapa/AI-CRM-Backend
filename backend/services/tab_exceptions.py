"""One person's tab exceptions — what differs from their roles (24 Dec 2026).

User report: "I unticked the Emails tab for Amit Yadav but he still sees it."
The saved list used to be ADDED on top of the role's tabs, so an untick of a tab
the role grants never did anything. An exception is now stored as the DIFFERENCE
from the role, in the same `user_profiles.tab_access` text column:

    {"v": 2, "add": {"invoices": "view"}, "hide": ["emails", "reports/revenue"]}

* ``add``  — extra tabs (or a higher level on a tab the role gives);
* ``hide`` — tabs taken away from this login only. ``<tab>/<sub>`` hides one
  section inside a page. Hide always wins, in the menu AND on the server.

Because only the difference is stored, a role change or a newly built tab keeps
following the role. A JSON LIST is the old format: it keeps the behaviour it
always had (adds only) until Admin / CEO opens that person and saves, because an
old list cannot say whether a missing tab was unticked or simply did not exist.
"""
from __future__ import annotations

import json

from services import access_registry

VERSION = 2

#: Pages that are not grantable tabs of their own, but can be hidden for one
#: login: Leave Desk follows Leave Applications; the rest are the fixed sidebar
#: of an employee-only login (F-V2 `nav.EMPLOYEE_NAV`).
HIDE_ONLY_PAGES: dict[str, str] = {
    "leave-desk": "Leave Desk",
    "my-work": "My work",
    "my-reports": "Reports & tests",
    "my-learning": "Learning",
    "my-profile": "My profile",
    "refer-a-friend": "Refer a friend",
    "my-team": "My team",
    "my-mentees": "My mentees",
}
#: Page sections shown by a ROLE rule, so they are not a tick on the role itself.
EXTRA_SUBTABS: dict[str, dict[str, str]] = {"reports": {"rmg_productivity": "RMG Productivity"}}
#: Never an exception: everyone lands on the Dashboard; the last two are Admin / CEO pages.
NOT_ALLOWED = ("dashboard", "users", "settings")
#: A page that reads another tab's list needs that tab too.
NEEDS = {"e-invoices": "invoices"}


def bare(key) -> str:
    k = str(key or "").strip()
    return (k[4:] or "dashboard") if k.startswith("crm:") else k


def subtabs_of(tab: str) -> dict[str, str]:
    return {**access_registry.SUB_TABS.get(tab, {}), **EXTRA_SUBTABS.get(tab, {})}


def higher(a: str | None, b: str | None) -> str | None:
    """PURE — the higher rung of two grants."""
    if not a or not b:
        return a or b
    return a if access_registry.mode_satisfies(a, b) else b


def parse(raw) -> dict | None:
    """PURE — `{"add": {tab: mode}, "hide": [key], "legacy": bool}` or None."""
    if not raw:
        return None
    try:
        val = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        return None
    if isinstance(val, list):
        return {"add": {bare(k): "create" for k in val if bare(k)}, "hide": [], "legacy": True}
    if isinstance(val, dict) and ("add" in val or "hide" in val):
        add = {bare(k): m for k, m in (val.get("add") or {}).items() if m in access_registry.MODES}
        hide = sorted({bare(k) for k in (val.get("hide") or []) if bare(k)})
        return {"add": add, "hide": hide, "legacy": False}
    return None


def clean(add: dict | None, hide: list | None, role_tabs: dict[str, str]) -> dict | None:
    """PURE — the validated exception to store, None when nothing differs from the
    role. ValueError names a key or level that does not exist."""
    out_hide: set[str] = set()
    for raw in hide or []:
        key = bare(raw)
        tab, _, sub = key.partition("/")
        known = (sub in subtabs_of(tab)) if sub else (key in access_registry.TABS or key in HIDE_ONLY_PAGES)
        if not known:
            raise ValueError(f"Unknown tab '{raw}'")
        if key not in NOT_ALLOWED:
            out_hide.add(key)
    out_add: dict[str, str] = {}
    for raw, mode in (add or {}).items():
        key = bare(raw)
        if key not in access_registry.TABS:
            raise ValueError(f"Unknown tab '{raw}'")
        if mode not in access_registry.MODES:
            raise ValueError(f"Unknown level '{mode}' for '{raw}'")
        if key in NOT_ALLOWED or key in out_hide:
            continue
        if role_tabs.get(key) and access_registry.mode_satisfies(role_tabs[key], mode):
            continue                                    # the role already gives it
        out_add[key] = mode
    for page, needed in NEEDS.items():
        if page in out_add and needed not in out_hide and not (role_tabs.get(needed) or out_add.get(needed)):
            out_add[needed] = "view"
    if not out_add and not out_hide:
        return None
    return {"v": VERSION, "add": dict(sorted(out_add.items())), "hide": sorted(out_hide)}


def hide_subtab(fmap: dict[str, str], tab: str, sub: str) -> None:
    """Mark one section hidden in a tab's field map. When the role had ticked a
    list and this was its last visible one, the others stay hidden — without a
    tick left the map would otherwise read "not configured" and show them all."""
    from services.access_registry import SUBTAB_SHOWN
    picked = any(str(k).startswith("tab:") and v in SUBTAB_SHOWN for k, v in fmap.items())
    fmap[f"tab:{sub}"] = "hidden"
    if picked and not any(str(k).startswith("tab:") and v in SUBTAB_SHOWN for k, v in fmap.items()):
        for other in access_registry.SUB_TABS.get(tab, {}):
            fmap.setdefault(f"tab:{other}", "hidden")


def words(ex: dict | None) -> str:
    """PURE — one line for the audit log."""
    if not ex:
        return "none"
    if ex.get("legacy"):
        return f"{len(ex['add'])} tabs (old list)"
    def label(key: str) -> str:
        tab, _, sub = key.partition("/")
        if sub:
            return f"{access_registry.TABS.get(tab, tab)} ▸ {subtabs_of(tab).get(sub, sub)}"
        return access_registry.TABS.get(key) or HIDE_ONLY_PAGES.get(key) or key
    bits = []
    if ex["hide"]:
        bits.append("hidden: " + ", ".join(label(k) for k in ex["hide"]))
    if ex["add"]:
        bits.append("extra: " + ", ".join(f"{label(k)} ({m})" for k, m in ex["add"].items()))
    return " · ".join(bits) or "none"


def is_hidden(access: dict | None, key: str) -> bool:
    return key in ((access or {}).get("hidden") or ())
