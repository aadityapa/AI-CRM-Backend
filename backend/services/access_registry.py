"""Registry of grantable CRM tabs + fields, and validation for Access Templates.

This is the catalogue the template editor renders (real checkboxes) and the server
validates against, so a template can never grant an unknown tab/field/mode.

MODES form a LADDER: "view" < "edit" < "create". A higher grant satisfies every
lower requirement — someone who may create records on a tab can obviously edit
and view them, so the editor asks one question per tab, not three. Fields carry
only "view" | "edit": creation is a record-level act, there is no such thing as
creating a single field.

Tab keys mirror the CRM router nav; field keys mirror each page's primary form
fields. Extend freely — add tabs/fields here and they light up in the editor
automatically.
"""
from __future__ import annotations

MODES = ("view", "edit", "create")
#: Field grants stop at edit — see module docstring.
#: "hidden" (25 Aug 2026) exists for the `tab:*` SUB-TAB entries: a template can
#: remove a detail-page tab (e.g. Requirements → Interview Slots) from a role's
#: view entirely. For ordinary form fields "view"/"edit" remain the ladder.
FIELD_MODES = ("hidden", "view", "edit")

_MODE_RANK = {"view": 1, "edit": 2, "create": 3}


def mode_satisfies(granted: str | None, required: str) -> bool:
    """True when a granted mode covers the required one (ladder semantics)."""
    if granted is None:
        return False
    return _MODE_RANK.get(granted, 0) >= _MODE_RANK.get(required, 99)


# ------------------------------------------------------------------ tabs
# key -> human label. Keys match the CRM query-param routes (?view=crm&p=<key>).
TABS: dict[str, str] = {
    "dashboard": "Dashboard",
    "customers": "Customers",
    "rate-cards": "Rate Card",
    "opportunities": "Opportunities",
    "candidates": "Candidates",
    "template-requests": "Template Requests",
    "profiles": "Candidate Profiles",
    # Like "dashboard", calendar has no form so no FIELDS_BY_TAB entry. The
    # frontend has always offered this key (MANAGEABLE_TABS) — before it existed
    # here, granting Calendar silently saved nothing (_strip_removed_keys).
    "calendar": "Interview Calendar",
    # Like dashboard/calendar: no form, so no FIELDS_BY_TAB entry.
    "emails": "Emails",
    "activity-log": "Activity Log",
    "projects": "Projects",
    "project-employees": "Project Employees",
    "branch-policy": "Branch Policy",
    "my-leave": "My Leave",
    "leave-applications": "Leave Applications",
    "holidays": "Holidays",
    "timesheets": "Timesheets",
    "pos": "Purchase Orders",
    "invoices": "Invoices",
    "tds": "TDS",
    "employees": "Employees",
    "reports": "Reports",
    "users": "Users",
    "settings": "Settings",
    # Completing the catalogue (25 Aug 2026): these three were routed pages the
    # frontend gate-checks (`crmTabVisibleFromMe`) but could never be granted
    # from the editor — the same silent-drop trap calendar used to be.
    "requirements": "Requirements (Sourcing)",
    "finance-reports": "Finance Reports",
    "payroll": "Payroll",
    # 7 Oct 2026 — the panel member's own technical rounds (CV · AI interview ·
    # feedback form), scoped to the rounds whose employee IS the login. The
    # seeded "Interviewer" custom role grants this tab and nothing else.
    "my-interviews": "My Interviews (panel feedback)",
    # 16 Oct 2026 — every candidate we have ever had, searched by skill (Phase 1
    # over existing data). Read-only page, no form: applying reuses the
    # candidate page's multi-apply. Defaults: TA · RMG · Sales Head.
    "talent-pool": "Talent Pool",
    # 23 Nov 2026 — RMG / GM / CEO track every bench and deployed person with
    # their history, tasks, daily activity and resume. No form.
    "bench": "Bench & Deployed",
    # 23 Nov 2026 — every employee's own login: daily activity, the tasks RMG
    # gave them, their resume. The seeded "Employee" role grants only this.
    "my-workspace": "My Workspace (employee)",
    # 25 Nov 2026 (user report: "some newly added tabs are missing in Access
    # Control"). Sidebar pages that used to follow a role / approval only, now
    # grantable on their own. Each page's data routes also accept the page grant
    # (`crm_deps.page_or`); migration 0161 wrote them into every configured role
    # that saw the page before, so nothing changed on deploy.
    "screening-desk": "RMG Desk",
    "careers-applications": "Careers Applications",
    "e-invoices": "E-invoices (needs Invoices: View)",
    "received-amounts": "Received Amount",
    "received-tds": "Received TDS",
    "expenses": "Expenses",
    # 21 Dec 2026 — Task groups (like IBM DOORS). Every login sees the groups it
    # was ADDED to; this tab at Create lets a role create groups. No form.
    "task-groups": "Task groups",
}

# ------------------------------------------------------------------ Interview Platform tabs
# 7 Oct 2026 — the Interview Platform's top-nav tabs are grantable too, so ONE
# template decides everything a login sees (user ask: "Admin can give access of
# all tabs, each button, each field, at the time the template is created").
# Keys carry the `iv:` prefix the React shell already uses for per-user
# overrides. AI Costs and the Question Bank stay Admin/CEO-only on the server
# (`role_required()`), so they are deliberately NOT grantable — a tab that
# would 403 on open is worse than no tab.
IV_TABS: dict[str, str] = {
    "iv:dashboard": "Interview Dashboard",
    "iv:templates": "Interview Templates",
    "iv:candidates": "Interview Reports",
    "iv:ats": "ATS Scoring",
    "iv:integrityLogs": "Interview Integrity",
}
#: The roles each Interview Platform tab opens for by DEFAULT — the mirror of
#: `lib/rbac.ts INTERVIEW_VIEW_ROLES`. Used to seed a new template from its role
#: tag and by migration 0124 to backfill templates created before the tabs
#: were grantable (so nothing changes for them on deploy).
IV_TAB_DEFAULT_ROLES: dict[str, tuple[str, ...]] = {
    "iv:dashboard": ("TA", "HR", "RMG"),
    "iv:templates": ("RMG",),
    "iv:candidates": ("TA", "HR", "RMG"),
    "iv:ats": ("TA", "HR", "RMG"),
    "iv:integrityLogs": ("TA", "HR", "RMG"),
}
#: Custom roles that act as a built-in role on the Interview Platform (user
#: decision 7 Oct 2026: RMG and the GM get Reports · ATS · Integrity). Keyed by
#: lower-cased role name; `iv_tabs_for_roles` reads it through `IV_ROLE_ALIASES`.
IV_ROLE_ALIASES: dict[str, tuple[str, ...]] = {"gm": ("RMG",)}
TABS.update(IV_TABS)

#: Tabs a page OPENS INTO (16 Oct 2026). A login granted the key on the right
#: reaches the tab on the left through a link on that page, so it is granted at
#: "view" whenever the template / custom role does not name it. Reported: a
#: Finance login opened Customers ▸ Branches ▸ "Received amount" (the branch
#: page's Received Amount tab) and got "You do not have access to the
#: 'branch-policy' tab" — no role template had ever listed the branch page.
#: Never LOWERS an explicit grant; only fills a gap.
IMPLIED_TABS: dict[str, tuple[str, ...]] = {
    "branch-policy": ("customers", "invoices"),
}


def with_implied_tabs(tabs: dict[str, str]) -> dict[str, str]:
    """Return ``tabs`` plus every IMPLIED_TABS entry its grants open into (PURE)."""
    out = dict(tabs or {})
    for implied, sources in IMPLIED_TABS.items():
        if implied in out:
            continue
        if any(out.get(src) for src in sources):
            out[implied] = "view"
    return out


def is_iv_tab(key: str) -> bool:
    return str(key or "").startswith("iv:")


def iv_tabs_for_roles(roles) -> dict[str, str]:
    """`{iv tab: "view"}` for the tabs these roles open by default (custom
    role names are mapped through `IV_ROLE_ALIASES`)."""
    names: set[str] = set()
    for r in roles or ():
        names.add(str(r))
        names.update(IV_ROLE_ALIASES.get(str(r).strip().lower(), ()))
    return {k: "view" for k, allowed in IV_TAB_DEFAULT_ROLES.items() if names & set(allowed)}


# ------------------------------------------------------------------ fields per tab
# tab_key -> { field_key: label }. The primary form fields of each page — what a
# template can independently show or lock. Grouped keys (e.g. "address") stand
# for the whole section where locking individual sub-inputs would be noise.
FIELDS_BY_TAB: dict[str, dict[str, str]] = {
    "rate-cards": {
        "band": "Experience Band", "rate_hourly": "Hourly Rate",
        "rate_daily": "Daily Rate", "rate_weekly": "Weekly Rate",
        "rate_monthly": "Monthly Rate", "rate_yearly": "Yearly Rate",
    },
    "customers": {
        "name": "Customer Name", "legal_entity_name": "Legal Entity Name",
        "customer_type": "Customer Type", "status": "Status",
        "address": "Address", "branches": "Branches", "billing_policy": "Billing Policy",
        "leave_policy": "Leave Billing Policy", "comp_off": "Comp Off",
        "attendance_rule": "Attendance Rule",
        "contacts": "Contacts", "documents": "Documents",
    },
    "opportunities": {
        "title": "Opportunity Title", "customer_id": "Customer", "branch_id": "Branch",
        "opp_type": "Type", "pipeline_stage": "Pipeline Stage",
        "sales_stage": "Sales Stage", "onboarding_status": "Onboarding Status",
        "rfi_value": "RFI Value", "rfi_received_date": "RFI Received Date",
        "customer_type": "Customer Type", "contact_email": "Contact Email",
        "hiring_manager_email": "Hiring Manager Email",
        "ctc_slab": "CTC Slab", "skills": "Skills", "attachments": "Attachments",
        "details": "Type-specific Details",
    },
    "candidates": {
        "name": "Name", "email": "Email", "phone": "Phone",
        "experience_years": "Experience", "notice_period": "Notice Period",
        "current_ctc": "Current CTC", "expected_ctc": "Expected CTC",
        "cv": "Resume", "education": "Education", "experience_history": "Work Experience",
        "skills": "Skills", "outreach": "Outreach Log",
        "resignation": "Resignation Details",
    },
    "profiles": {
        "candidate": "Candidate", "opportunity": "Opportunity",
        "pipeline_status": "Pipeline Status", "status_transition": "Stage Transitions",
        "current_ctc": "Current CTC", "expected_ctc": "Expected CTC",
        "approved_ctc": "Approved CTC", "hike_percent": "Hike %",
        "skill_evaluation": "Skill Evaluation", "offers": "Offers",
        "interview_rounds": "Interview Rounds", "ai_interviews": "AI Interviews",
        "submit_to_customer": "Submit to Customer",
        # The Workflow block on the profile Overview (offer letter ref,
        # onboarding dates, official email, department/designation, locations,
        # experience, relocation, CV/resignation docs). One key for the whole
        # block (3 Sep 2026, user request): Admin/CEO decide per template
        # which logins see it, and "edit" is what HR needs at Pre Onboarding.
        "workflow": "Workflow (onboarding details)",
    },
    "template-requests": {
        "title": "Title", "requirement_id": "Requirement", "status": "Status",
        "template_body": "Body", "fulfill": "Fulfill (RMG)", "prepare": "Prepare (TA)",
    },
    "projects": {
        "name": "Project Name", "customer_id": "Customer", "branch_id": "Branch",
        "status": "Status",
        "billing_frequency": "Billing Frequency", "billing_cycle_start_day": "Cycle Start",
        "billing_cycle_end_day": "Cycle End", "recurring_billing": "Recurring Billing",
        "billability": "Billability Flags", "thresholds": "Hour Thresholds",
        "caps": "Billing Caps", "leave_policies": "Leave Billing Policy",
        "team": "Team", "communication_matrix": "Communication Matrix",
        "create_po": "Create PO",
    },
    "project-employees": {
        "employee_id": "Employee", "project_id": "Project", "onboarding_date": "Onboarding Date",
        "billing_rate": "Billing Rate", "billing_unit": "Billing Unit",
        "work_mode": "Work Mode", "location": "Location",
        "leave_details": "Leave", "leave_sync": "Leave Sync",
        "rates": "Commercial Rate", "is_exit": "Exit / Settlement",
    },
    "branch-policy": {
        "identity": "Branch Identity", "holiday_years": "Holiday Years",
        "billability": "Billability Flags", "thresholds": "Hour Thresholds",
        "caps": "Billing Caps", "leave_policies": "Billable Leave Policy",
    },
    "my-leave": {
        "balance": "Leave Balance", "projects": "Project Leave",
    },
    "leave-applications": {
        "employee_id": "Employee", "project_id": "Project", "leave_type": "Leave Type",
        "period_type": "Period Type", "dates": "Dates", "reason": "Reason",
        "status": "Status", "approve": "Approve/Reject",
    },
    "holidays": {
        "customer_id": "Customer", "branch_id": "Branch", "year": "Year",
        "holiday_date": "Date", "name": "Holiday Name",
        "holiday_type": "Type", "observance": "Observance",
    },
    "timesheets": {
        "period": "Period", "status": "Status", "entries": "Daily Entries",
        "hours_worked": "Hours Worked", "attendance": "Attendance",
        "leave_applied": "Leave Applied", "billable_days": "Billable Days",
        "attachments": "Attachments", "approve": "Approve/Reject",
        "generate_invoice": "Generate Invoice",
    },
    "pos": {
        "po_number": "PO Number", "customer_id": "Customer", "branches": "Branches",
        "contact_person_id": "Contact", "po_type": "PO Type",
        "dates": "Dates", "payment_terms": "Payment Terms",
        "tax_slab": "Tax Slab", "total_value": "Total Value",
        "allocations": "Project Allocations", "attachments": "Attachments",
        "status": "Status", "renew": "Renew", "cancel": "Cancel",
    },
    "invoices": {
        "invoice_number": "Invoice Number", "po_id": "PO", "project_id": "Project",
        "invoice_date": "Invoice Date", "due_date": "Due Date",
        "lines": "Line Items", "sub_total": "Sub Total",
        "tax_amount": "Tax", "grand_total": "Grand Total",
        "payment_status": "Payment Status", "record_payment": "Record Payment",
        "record_tds": "Record TDS", "pdf": "Invoice PDF",
    },
    "tds": {
        "tds_amount": "TDS Amount", "payment_status": "Payment Status", "payments": "Payments",
    },
    "employees": {
        "name": "Name", "email": "Email", "phone": "Phone",
        "employee_code": "Employee Code", "profile_type": "Profile Type",
        "department_id": "Department", "designation_id": "Designation",
        "reporting": "Reporting Manager / HR", "employment_type": "Employment Type",
        "current_ctc": "CTC", "bank_details": "Bank Details",
        "addresses": "Addresses", "education": "Education",
        "experience": "Experience", "leave_balances": "Leave Balances",
        "attendance_rule": "Attendance Rule", "separation": "Separation",
        "cv": "CV",
    },
    # The three report names that used to sit here as FIELDS are sub-tabs now
    # (`tab:*`, see SUB_TABS — 22 Oct 2026); `_strip_removed_keys` drops the old
    # keys from a saved template on its next save.
    "reports": {
        "export": "CSV Export",
    },
    "users": {
        "roles": "Roles", "tab_access": "Tab Access", "access_template": "Permissions from (role)",
        "activation": "Activation", "portal_access": "Portal Access",
        "email_flows": "Email Flows", "action_permissions": "Action Permissions",
    },
    "settings": {
        "masters": "Masters (Departments, Skills…)", "organisation": "Organisation",
        "operations": "Operations / Scheduler", "app_settings": "App Settings",
    },
    # Requirements (sourcing) — the fields a template can scope on the detail
    # page. calendar / finance-reports / payroll are view-only pages with no
    # form, so like dashboard they carry no field catalogue.
    # `tab:*` keys are the detail page's SUB-TABS (25 Aug 2026): set one to
    # "hidden" and that tab disappears for the templated user.
    "requirements": {
        "title": "Title", "description": "Description", "no_of_positions": "Positions",
        "experience": "Experience Range", "budget_ctc": "Budget CTC",
        "work_mode": "Work Mode", "location": "Location", "priority": "Priority",
        "target_closure_date": "Target Closure", "jd": "Job Description",
        "tab:details": "Sub-tab: Details", "tab:postings": "Sub-tab: Job Postings",
        "tab:resumes": "Sub-tab: Applied Candidates", "tab:slots": "Sub-tab: Interview Slots",
        "tab:applicants": "Sub-tab: Applicants", "tab:suggested": "Sub-tab: Suggested Candidates",
        "tab:activity": "Sub-tab: Activity Log",
    },
}

# Sub-tab entries for detail pages that already have field catalogues.
FIELDS_BY_TAB["profiles"].update({
    "tab:overview": "Sub-tab: Overview", "tab:interviews": "Sub-tab: Interviews",
    "tab:skills": "Sub-tab: Skill Evaluation",
    # "tab:offers" removed 15 Sep 2026 — the Offers tab is gone from the profile
    # page (offer terms are captured inline in the Customer Approval move).
    # _strip_removed_keys drops the key from any saved template on next save.
    "tab:activity": "Sub-tab: Activity Log", "tab:ai": "Sub-tab: AI Interview",
})
FIELDS_BY_TAB["opportunities"].update({
    "tab:details": "Sub-tab: Details", "tab:applicants": "Sub-tab: Applicants",
    "tab:skill-eval": "Sub-tab: Skill Evaluation", "tab:activity": "Sub-tab: Activity Log",
})


# ------------------------------------------------------------------ sub-tabs
# 22 Oct 2026 (user report: "in Access Template a lot of tabs and sub-tabs are
# missing — I need to give access to each sub-tab, e.g. Finance only Financial
# Reports + Revenue under Reports"). Every page section a template can switch
# off or on is listed here; each one becomes a `tab:<key>` entry of its tab's
# field map, stored in `field_access` like the detail-page sub-tabs of 25 Aug.
#
# Semantics (`subtab_choice`, PURE, mirrored by F-V2 `useAccess.subTabChoice`):
#   * none of a tab's sub-tabs set to view/edit → the ROLE decides as before,
#     and only an explicit "hidden" removes one (templates saved before today
#     keep exactly what they had);
#   * any sub-tab of the tab set to "view" → the template decides that tab's
#     sub-tabs ALONE: "view" shows it (even when the role alone would not —
#     e.g. Revenue for a non-Finance login), anything else hides it.
# Status chips (Active / Inactive, Pending / Approved …) are list filters, not
# sub-tabs, and are not listed.
SUB_TABS: dict[str, dict[str, str]] = {
    "reports": {
        "opportunities": "Opportunities", "profiles": "Candidate Profiles",
        "productivity": "Recruiter Productivity", "financial": "Financial Reports",
        "revenue": "Revenue", "invoice_summary": "Invoice Summary",
        "candidate_billing": "Candidate Billing Data",
        "customer_ledger": "Customer Ledger",
    },
    "finance-reports": {"profit": "Profit", "receivables": "Who owes us", "ledger": "Customer ledger"},
    "customers": {
        "branches": "Branches", "billing": "Default Billing Policy", "contacts": "Contacts",
        "documents": "Documents", "holidays": "Holidays", "opportunities": "Opportunities",
        "pos": "Purchase Orders", "invoices": "Invoices", "projects": "Projects",
        "project-employees": "Project Employees", "receipts": "Received Amount",
        "tds-receipts": "Received TDS", "activity": "Activity Log",
    },
    # 25 Nov 2026 — the Dashboard's tabs (Admin / CEO dashboard; Finance / Sales
    # get Finance + Billing Tracker). A tick can only HIDE one: the server keeps
    # the Customer / Sales / People data Admin / CEO only.
    "dashboard": {
        "finance": "Finance", "customer": "Customer", "sales": "Sales", "people": "People",
        "billing": "Billing Tracker", "approvals": "Invoice approvals",
    },
    "bench": {
        "bench": "Bench", "deployed": "Deployed", "groups": "Groups",
        "insights": "Insights", "training": "Training", "courses": "Courses (training library)",
    },
    # 25 Nov 2026: the employee portal adds Home, Open positions, AI interviews,
    # Applications and Training beside the first four.
    "my-workspace": {"home": "Home", "opportunities": "Open positions", "applications": "My applications",
                     "interviews": "AI interview reports", "training": "Training", "tests": "My test results",
                     "today": "Today", "tasks": "Tasks", "resume": "Resume", "history": "History", "profile": "My details",
                     "referrals": "Refer a friend", "team": "My team (reporting managers)"},
    "branch-policy": {
        "policy": "Policy & Billing", "opportunities": "Opportunities", "projects": "Projects",
        "timesheets": "Timesheets", "invoices": "Invoices", "receipts": "Received Amount",
        "pos": "Purchase Orders", "employees": "Employees Working", "ctc-slab": "CTC Slab",
    },
    "opportunities": {
        "details": "Details", "applied": "Applied Candidates (RMG / GM)",
        "applicants": "Applicants", "suggested": "Suggested Candidates",
        "skill-eval": "Skill Evaluation", "activity": "Activity Log",
        "projects": "Projects", "pes": "Project Employees",
    },
    "requirements": {
        "details": "Details", "postings": "Job Postings", "resumes": "Applied Candidates",
        "slots": "Interview Slots", "applicants": "Applicants",
        "suggested": "Suggested Candidates", "activity": "Activity Log",
    },
    "profiles": {
        "overview": "Overview", "interviews": "Interviews", "skills": "Skill Evaluation",
        "activity": "Activity Log", "ai": "AI Interview",
    },
    "candidates": {
        "personal": "Personal Info", "education": "Education", "experience": "Experience",
        "skills": "Skills", "profiles": "Linked Opportunities", "resumes": "Resumes",
        "matching": "Matching positions", "outreach": "Outreach", "emails": "Emails",
        # The list page's second view (24 Nov 2026).
        "readiness": "Interview readiness",
    },
    "projects": {
        "overview": "Overview", "team": "Team", "timesheets": "Timesheet",
        "finance": "PO & Invoices", "comm": "Communication Matrix",
    },
    "project-employees": {
        "general": "General", "leave": "Leave", "holidays": "Holidays",
        "timesheets": "Timesheet", "invoice": "Invoice",
    },
    "timesheets": {
        "due": "Timesheet Due", "submission": "Submit for Approval",
        "approvals": "Timesheet Approvals", "all": "All Timesheets",
    },
    "invoices": {
        "All": "All invoices", "Pending": "Pending work (timesheets & Proformas)",
        "Proforma": "Proforma", "Awaiting_Customer": "Awaiting customer",
        "Customer_Approved": "Customer approved", "EInvoice": "E-invoice",
        "Unpaid": "Unpaid", "Partially_Paid": "Partially Paid", "Paid": "Paid",
    },
    "employees": {"profile": "Profile", "employee_history": "History", "history": "Project History"},
    "talent-pool": {"search": "Search the pool", "ready": "Ready to place", "position": "Match a position",
                    "groups": "Groups", "retention": "Retention", "fresh": "Keep up to date",
                    "dupes": "Duplicates"},
}
for _tab, _subs in SUB_TABS.items():
    _fields = FIELDS_BY_TAB.setdefault(_tab, {})
    for _k, _label in _subs.items():
        _fields[f"tab:{_k}"] = f"Sub-tab: {_label}"

SUBTAB_SHOWN = ("view", "edit")


def subtab_choice(tab_fields: dict | None, sub: str) -> str:
    """"show" | "hide" | "default" for ONE sub-tab, given the tab's field map
    (`effective_access["fields"][tab]`). PURE — see the SUB_TABS comment."""
    entries = {k: v for k, v in (tab_fields or {}).items() if str(k).startswith("tab:")}
    mode = entries.get(f"tab:{sub}")
    if any(v in SUBTAB_SHOWN for v in entries.values()):
        return "show" if mode in SUBTAB_SHOWN else "hide"
    return "hide" if mode == "hidden" else "default"


# ------------------------------------------------------------------ departments
# 7 Oct 2026 — roles are shown DEPARTMENT-WISE on Access Control (user ask: "we
# need to divide this department wise, more logins are coming"). A built-in
# role's department is fixed here; a custom role carries its own
# (`custom_roles.department`, one of these keys, "other" when unknown); an
# Access Template follows its role tag. Pure data — the pages group by it.
DEPARTMENTS: tuple[tuple[str, str], ...] = (
    ("leadership", "Leadership"),
    ("sales", "Sales"),
    ("recruitment", "Recruitment (TA)"),
    ("engineering", "Engineering / RMG"),
    ("panel", "Interview Panel"),
    ("hr", "HR"),
    ("finance", "Finance"),
    ("other", "Other"),
)
DEPARTMENT_KEYS: tuple[str, ...] = tuple(k for k, _ in DEPARTMENTS)
BUILTIN_ROLE_DEPARTMENT: dict[str, str] = {
    "CEO": "leadership", "Admin": "leadership",
    "Sales": "sales", "Sales_Head": "sales",
    "TA": "recruitment", "RMG": "engineering",
    "HR": "hr", "Finance": "finance",
}
#: Words in a custom role's name that say which department it belongs to —
#: used ONCE by migration 0129 to place the roles that exist today, and by
#: the editor as the suggested default for a new name. PURE.
_DEPARTMENT_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("panel", ("interview", "panel")),
    ("sales", ("sales", "account", "bd", "business")),
    ("recruitment", ("recruit", "talent", "sourcing", " ta")),
    ("engineering", ("rmg", "engineer", "gm", "delivery", "tech")),
    ("hr", ("hr", "people", "onboard")),
    ("finance", ("finance", "account", "billing", "invoice")),
    ("leadership", ("ceo", "director", "head", "chief", "founder", "admin")),
)


def guess_department(name: str | None) -> str:
    """The department a role NAME suggests, else "other". Case-insensitive,
    first hint wins ("Sales Head" → sales, not leadership)."""
    low = f" {str(name or '').strip().lower()} "
    for key, words in _DEPARTMENT_HINTS:
        if any(w in low for w in words):
            return key
    return "other"


def department_of_role(name: str | None, custom_department: str | None = None) -> str:
    """A built-in role's fixed department, else the custom role's own (cleaned)."""
    if name in BUILTIN_ROLE_DEPARTMENT:
        return BUILTIN_ROLE_DEPARTMENT[name]
    key = str(custom_department or "").strip().lower()
    return key if key in DEPARTMENT_KEYS else "other"


def tab_keys() -> list[str]:
    return list(TABS.keys())


def is_valid_tab(key: str) -> bool:
    return key in TABS


def field_keys(tab: str) -> list[str]:
    return list(FIELDS_BY_TAB.get(tab, {}).keys())


def is_valid_field(tab: str, field: str) -> bool:
    return field in FIELDS_BY_TAB.get(tab, {})


def registry() -> dict:
    """Full catalogue for the template-editor UI."""
    return {
        "modes": list(MODES),
        "field_modes": list(FIELD_MODES),
        "departments": [{"key": k, "label": v} for k, v in DEPARTMENTS],
        "builtin_departments": dict(BUILTIN_ROLE_DEPARTMENT),
        "tabs": [
            {"key": k, "label": v,
             "group": "Interview Platform" if is_iv_tab(k) else "CRM",
             "default_roles": list(IV_TAB_DEFAULT_ROLES.get(k, ())),
             "fields": [{"key": fk, "label": fl} for fk, fl in FIELDS_BY_TAB.get(k, {}).items()
                        if not fk.startswith("tab:")],
             # Sub-tabs as their own list (22 Oct 2026) — the editor shows them
             # as ticks; stored as `tab:<key>` in field_access.
             "subtabs": [{"key": f"tab:{sk}", "label": sl} for sk, sl in SUB_TABS.get(k, {}).items()]}
            for k, v in TABS.items()
        ],
    }


def validate_access(tab_access: dict | None, field_access: dict | None) -> None:
    """Raise ValueError on any unknown tab / field / mode."""
    for k, mode in (tab_access or {}).items():
        if not is_valid_tab(k):
            raise ValueError(f"Unknown tab key: {k}")
        if mode not in MODES:
            raise ValueError(f"Invalid mode {mode!r} for tab {k}")
    for tab, fields in (field_access or {}).items():
        if not is_valid_tab(tab):
            raise ValueError(f"Unknown tab key in field_access: {tab}")
        for fk, mode in (fields or {}).items():
            if not is_valid_field(tab, fk):
                raise ValueError(f"Unknown field {fk!r} for tab {tab}")
            if mode not in FIELD_MODES:
                raise ValueError(f"Invalid mode {mode!r} for field {tab}.{fk}")
