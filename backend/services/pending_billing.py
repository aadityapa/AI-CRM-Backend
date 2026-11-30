"""Pending billing work — one list from timesheet to tax invoice (26 Nov 2026).

User ask: "one tab in Invoices that holds the invoices pending after the
Proforma is generated and the timesheets pending for approval, with all the
filters, so we can see straight away which employee's timesheet is waiting —
today we have to open each project and check its timesheets".

One row is one piece of work that has NOT yet become a tax invoice, at the step
it is stuck on (`STAGES`, in the order the chain runs):

    not_created        a month that has ended, no timesheet at all   → Sales
    not_submitted      Draft sheet for a month that has ended        → Sales
    rejected           sent back by the approver, to fix & resubmit  → Sales
    awaiting_approval  Submitted, waiting for the GM's approval      → GM
    to_raise           Approved, Proforma not raised (or the rest of
                       a sheet split across POs)                      → GM
    returned           Proforma Finance sent back to the GM          → GM
    proforma           Proforma with Finance — tax invoice to issue  → Finance

The same rules as every other billing screen: work months from Settings ▸
Billing ▸ "Data starts from" (`billing_rules.work_month_clause`); ONE customer
per invoice (the PO's, else the project's — `invoice_customer_id`); a returned
Proforma does not count as billed (`timesheets.live_invoices`). Read-only — the
buttons open the timesheet / invoice page, where every rule already lives.

Batched: a fixed number of queries for the whole list, never one per row.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

STAGES: tuple[tuple[str, str, str], ...] = (
    # key, label, whose move
    ("not_created", "Timesheet not created", "Sales"),
    ("not_submitted", "Not submitted", "Sales"),
    ("rejected", "Rejected — to fix & resubmit", "Sales"),
    ("awaiting_approval", "Waiting for approval", "GM"),
    ("to_raise", "Approved — Proforma to raise", "GM"),
    ("returned", "Proforma returned by Finance", "GM"),
    ("proforma", "Proforma — tax invoice to issue", "Finance"),
    # 30 Nov 2026 — SOW / PO billing: a billing-plan row due this month or
    # before with no invoice yet (no timesheet behind it).
    ("sow_to_raise", "Milestone — invoice to raise", "Finance"),
)
STAGE_KEYS = tuple(k for k, _, _ in STAGES)
STAGE_LABELS = {k: lbl for k, lbl, _ in STAGES}
STAGE_OWNER = {k: who for k, _, who in STAGES}

SORTS = ("waiting", "newest", "amount", "employee", "month", "customer", "project")
# Quick "how long has it waited" chips on the page (26 Nov 2026): key, lowest day.
WAIT_BUCKETS = (("under_3", 0), ("d3", 3), ("d15", 15), ("d30", 30))
MAX_LIMIT = 100
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


@dataclass
class PendingFilters:
    stage: tuple[str, ...] = ()
    customer_id: int | None = None
    branch_id: int | None = None      # 0 = no branch on record
    project_id: int | None = None
    employee_id: int | None = None
    owner_id: int | None = None
    month: str | None = None          # YYYY-MM, the WORK month
    search: str | None = None
    waiting_min: int | None = None
    sort: str = "waiting"
    page: int = 1
    limit: int = 25


# ---------------------------------------------------------------- pure helpers

def parse_stages(raw: str | None) -> tuple[str, ...]:
    """CSV → stage keys in chain order; an unknown key is a ValueError (PURE)."""
    if not raw:
        return ()
    picked = {s.strip() for s in str(raw).split(",") if s.strip()}
    bad = picked - set(STAGE_KEYS)
    if bad:
        raise ValueError(f"unknown stage: {', '.join(sorted(bad))}")
    return tuple(k for k in STAGE_KEYS if k in picked)


def parse_month(raw: str | None) -> tuple[int, int] | None:
    if not raw:
        return None
    try:
        y, m = str(raw).split("-")
        y, m = int(y), int(m)
    except (ValueError, TypeError):
        raise ValueError("month must be YYYY-MM")
    if not 1 <= m <= 12:
        raise ValueError("month must be YYYY-MM")
    return y, m


def month_key(year: int | None, month: int | None) -> str | None:
    return f"{int(year):04d}-{int(month):02d}" if year and month else None


def month_label(key: str | None) -> str | None:
    if not key:
        return None
    y, m = key.split("-")
    return f"{_MONTHS[int(m) - 1]} {y}"


def month_end(year: int, month: int) -> date:
    nxt = date(year + (month == 12), 1 if month == 12 else month + 1, 1)
    return nxt - timedelta(days=1)


def period_text(year: int, month: int, start: date | None, end: date | None) -> str | None:
    """'21 Apr – 30 May 2026' when the sheet's window is not its calendar month
    (PURE); None for an ordinary month."""
    if not start and not end:
        return None
    s = start or date(year, month, 1)
    e = end or month_end(year, month)
    if s == date(year, month, 1) and e == month_end(year, month):
        return None
    left = f"{s.day} {_MONTHS[s.month - 1]}" + (f" {s.year}" if s.year != e.year else "")
    return f"{left} – {e.day} {_MONTHS[e.month - 1]} {e.year}"


def waiting_days(since, today: date) -> int | None:
    """Whole days since `since` (date or datetime), never negative (PURE)."""
    if since is None:
        return None
    d = since.date() if isinstance(since, datetime) else since
    if not isinstance(d, date):
        return None
    return max(0, (today - d).days)


def filter_rows(rows: list[dict], f: PendingFilters) -> list[dict]:
    """Everything except the stage (the counts are taken after this) (PURE)."""
    out = rows
    if f.customer_id:
        out = [r for r in out if r.get("customer_id") == f.customer_id]
    if f.branch_id is not None:
        out = [r for r in out if (r.get("branch_id") or 0) == f.branch_id]
    if f.project_id:
        out = [r for r in out if r.get("project_id") == f.project_id]
    if f.employee_id:
        out = [r for r in out if r.get("employee_id") == f.employee_id]
    if f.owner_id:
        out = [r for r in out if r.get("owner_id") == f.owner_id]
    if f.month:
        out = [r for r in out if r.get("month") == f.month]
    if f.waiting_min:
        out = [r for r in out if (r.get("waiting_days") or 0) >= f.waiting_min]
    if f.search:
        words = [w for w in str(f.search).lower().split() if w]

        def hay(r: dict) -> str:
            return " ".join(str(r.get(k) or "") for k in (
                "employee", "employee_code", "project", "customer", "branch", "proforma_number",
                "po_number", "owner", "month_label", "stage_label")).lower()
        out = [r for r in out if all(w in hay(r) for w in words)]
    return out


def sort_rows(rows: list[dict], sort: str) -> list[dict]:
    """waiting = longest waiting first (the default); newest = most recent
    first; amount = largest first; employee = A→Z; month = oldest month first."""
    if sort == "newest":
        return sorted(rows, key=lambda r: (r.get("waiting_days") is None, r.get("waiting_days") or 0))
    if sort == "amount":
        return sorted(rows, key=lambda r: -(r.get("amount") or 0))
    if sort == "employee":
        return sorted(rows, key=lambda r: ((r.get("employee") or "~").lower(), r.get("month") or ""))
    if sort == "month":
        return sorted(rows, key=lambda r: (r.get("month") or "", (r.get("employee") or "").lower()))
    if sort in ("customer", "project"):
        # A→Z by the group, longest waiting first inside it — the page groups by it.
        return sorted(rows, key=lambda r: ((r.get(sort) or "~").lower(), -(r.get("waiting_days") or 0),
                                           (r.get("employee") or "").lower()))
    return sorted(rows, key=lambda r: (-(r.get("waiting_days") or 0), r.get("month") or ""))


def stage_counts(rows: list[dict]) -> dict:
    """{stage: {count, amount}} over the rows given, every stage present (PURE)."""
    out = {k: {"count": 0, "amount": 0.0} for k in STAGE_KEYS}
    for r in rows:
        c = out.get(r.get("stage"))
        if c is None:
            continue
        c["count"] += 1
        c["amount"] = round(c["amount"] + float(r.get("amount") or 0), 2)
    return out


def wait_buckets(rows: list[dict]) -> dict:
    """How many rows waited at least N days — the page's quick chips (PURE).
    `under_3` counts rows below 3 days (or with no clock); the others are
    "at least" counts, so 30+ is inside 15+."""
    out = {k: 0 for k, _ in WAIT_BUCKETS}
    for r in rows:
        d = r.get("waiting_days") or 0
        if d < 3:
            out["under_3"] += 1
        for k, lo in WAIT_BUCKETS[1:]:
            if d >= lo:
                out[k] += 1
    return out


def row_options(rows: list[dict]) -> dict:
    """The filter choices, taken from every row BEFORE the filters so a picked
    value never empties its own dropdown (PURE)."""
    def uniq(pairs):
        seen: dict = {}
        for k, v in pairs:
            if k is not None and k not in seen:
                seen[k] = v
        return seen
    customers = uniq((r.get("customer_id"), r.get("customer")) for r in rows)
    branches: dict = {}
    for r in rows:
        bid = r.get("branch_id")
        if bid and bid not in branches:
            branches[bid] = {"id": bid, "name": r.get("branch"), "customer_id": r.get("customer_id")}
    projects: dict = {}
    for r in rows:
        pid = r.get("project_id")
        if pid and pid not in projects:
            projects[pid] = {"id": pid, "name": r.get("project"), "customer_id": r.get("customer_id"),
                             "branch_id": r.get("branch_id")}
    employees = uniq((r.get("employee_id"), r.get("employee")) for r in rows)
    owners = uniq((r.get("owner_id"), r.get("owner")) for r in rows)
    months = sorted({r.get("month") for r in rows if r.get("month")}, reverse=True)
    by_name = lambda d: sorted(({"id": k, "name": v or f"#{k}"} for k, v in d.items()),  # noqa: E731
                               key=lambda x: (x["name"] or "").lower())
    return {
        "customers": by_name(customers),
        "branches": sorted(branches.values(), key=lambda x: (x["name"] or "").lower()),
        "no_branch": sum(1 for r in rows if not r.get("branch_id")),
        "projects": sorted(projects.values(), key=lambda x: (x["name"] or "").lower()),
        "employees": by_name(employees),
        "owners": by_name(owners),
        "months": [{"key": m, "label": month_label(m)} for m in months],
    }


CSV_COLUMNS = (
    ("stage_label", "Stage"), ("next_owner", "Whose move"), ("employee", "Employee"),
    ("employee_code", "Emp ID"), ("customer", "Customer"), ("branch", "Branch"), ("project", "Project"),
    ("month_label", "Work month"), ("period_label", "Period"), ("hours", "Hours"),
    ("billable_days", "Billable days"), ("proforma_number", "Proforma"), ("po_number", "PO"),
    ("amount", "Amount"), ("waiting_days", "Waiting (days)"), ("since_label", "Since"),
    ("by_name", "By"), ("note", "Note"), ("owner", "Sales owner"),
)


def to_csv(rows: list[dict]) -> str:
    import csv
    import io

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([lbl for _, lbl in CSV_COLUMNS])
    for r in rows:
        vals = []
        for key, _ in CSV_COLUMNS:
            v = r.get(key)
            s = "" if v is None else str(v)
            if s[:1] in ("=", "+", "-", "@") and key not in ("amount", "hours", "billable_days", "waiting_days"):
                s = "'" + s
            vals.append(s)
        w.writerow(vals)
    return buf.getvalue()


# ---------------------------------------------------------------- the list

def _status(v) -> str:
    return str(getattr(v, "value", v) or "")


def _emp_name(emp) -> str | None:
    if emp is None:
        return None
    return " ".join(x for x in (emp.first_name, emp.last_name) if x) or None


def collect_rows(db: Session, *, today: date | None = None) -> list[dict]:
    """Every pending row, unfiltered (the options and counts read it)."""
    from models import (
        Customer, CustomerBranch, Employee, Invoice, Opportunity, Project, ProjectEmployee, PurchaseOrder,
        Timesheet, TimesheetStatus,
    )
    from models.finance import InvoiceKind
    from models.timesheets import TimesheetActivityLog, TimesheetEntry
    from services.billing_rules import (
        data_start, invoice_customer_id, invoice_window_clause, owed_months, work_month_clause,
    )
    from services.revenue_report import _user_names
    from services.timesheets import _assignment_start, billing_progress, live_invoices

    today = today or date.today()

    # Small lookup tables, once.
    projects: dict[int, tuple] = {}
    for pid, pname, cid, bid, oid in db.execute(select(
            Project.id, Project.name, Project.customer_id, Project.branch_id, Project.opportunity_id)).all():
        projects[pid] = (pname, cid, bid, oid)
    cust_names = dict(db.execute(select(Customer.id, func.coalesce(Customer.legal_entity_name, Customer.name))).all())
    branch_names = dict(db.execute(select(CustomerBranch.id, CustomerBranch.branch_name)).all())
    opp_ids = {p[3] for p in projects.values() if p[3]}
    opp_owner = dict(db.execute(select(Opportunity.id, Opportunity.created_by)
                                .where(Opportunity.id.in_(opp_ids))).all()) if opp_ids else {}

    rows: list[dict] = []
    user_ids: set[int] = set()

    def base(project_id, emp, *, po=None, year=None, month=None) -> dict:
        pname, pcid, pbid, oid = projects.get(project_id, (None, None, None, None))
        cid = invoice_customer_id(pcid, po.customer_id if po is not None else None)
        bid = pbid or (po.billing_branch_id if po is not None else None)
        owner = opp_owner.get(oid) if oid else None
        if owner:
            user_ids.add(int(owner))
        mkey = month_key(year, month)
        return {
            "project_id": project_id, "project": pname,
            "customer_id": cid, "customer": cust_names.get(cid),
            "branch_id": bid, "branch": branch_names.get(bid) if bid else None,
            "employee_id": getattr(emp, "id", None), "employee": _emp_name(emp),
            "employee_code": getattr(emp, "employee_code", None),
            "owner_id": owner, "month": mkey, "month_label": month_label(mkey),
        }

    # 1 — timesheets that are not finished (Draft for an ended month, Rejected,
    # Submitted) and Approved ones (checked against their invoices below).
    sheet_rows = db.execute(
        select(Timesheet, Employee).outerjoin(Employee, Employee.id == Timesheet.employee_id)
        .where(work_month_clause(Timesheet.year, Timesheet.month),
               Timesheet.status.in_([TimesheetStatus.DRAFT, TimesheetStatus.REJECTED,
                                     TimesheetStatus.SUBMITTED, TimesheetStatus.APPROVED]))
    ).all()
    sheet_ids = [ts.id for ts, _ in sheet_rows]

    totals: dict[int, tuple[float, float]] = {}
    acts: dict[int, dict[str, tuple]] = {}
    invs_by_sheet: dict[int, list] = {}
    if sheet_ids:
        for tid, hrs, days in db.execute(
                select(TimesheetEntry.timesheet_id, func.coalesce(func.sum(TimesheetEntry.hours_worked), 0),
                       func.coalesce(func.sum(TimesheetEntry.billable_days), 0))
                .where(TimesheetEntry.timesheet_id.in_(sheet_ids))
                .group_by(TimesheetEntry.timesheet_id)).all():
            totals[tid] = (float(hrs or 0), float(days or 0))
        for tid, action, uid, ts_at, comment in db.execute(
                select(TimesheetActivityLog.timesheet_id, TimesheetActivityLog.action_type,
                       TimesheetActivityLog.user_id, TimesheetActivityLog.timestamp, TimesheetActivityLog.comment)
                .where(TimesheetActivityLog.timesheet_id.in_(sheet_ids),
                       TimesheetActivityLog.action_type.in_(("TS_SUBMITTED", "TS_REJECTED", "TS_CREATED")))
                .order_by(TimesheetActivityLog.id)).all():
            acts.setdefault(tid, {})[action] = (uid, ts_at, comment)  # latest wins
        for inv in db.execute(select(Invoice).where(Invoice.timesheet_id.in_(sheet_ids))).scalars():
            invs_by_sheet.setdefault(inv.timesheet_id, []).append(inv)

    po_ids = {i.po_id for lst in invs_by_sheet.values() for i in lst if i.po_id}

    for ts, emp in sheet_rows:
        st = _status(ts.status)
        hrs, days = totals.get(ts.id, (0.0, 0.0))
        period = period_text(ts.year, ts.month, ts.period_start_date, ts.period_end_date)
        end = ts.period_end_date or month_end(ts.year, ts.month)
        common = {
            "timesheet_id": ts.id, "timesheet_status": st, "period_label": period,
            "hours": round(hrs, 2), "billable_days": round(days, 2),
        }
        a = acts.get(ts.id, {})
        if st == TimesheetStatus.DRAFT.value:
            if end >= today:
                continue                       # month still running — nothing late yet
            by = a.get("TS_CREATED")
            row = {**base(ts.project_id, emp, year=ts.year, month=ts.month), **common,
                   "stage": "not_submitted", "since": end + timedelta(days=1),
                   "by_id": by[0] if by else None, "note": None, "amount": None}
        elif st == TimesheetStatus.REJECTED.value:
            by = a.get("TS_REJECTED")
            row = {**base(ts.project_id, emp, year=ts.year, month=ts.month), **common,
                   "stage": "rejected", "since": by[1] if by else (ts.submitted_at or getattr(ts, "updated_at", None)),
                   "by_id": by[0] if by else None, "note": ts.rejection_reason, "amount": None}
        elif st == TimesheetStatus.SUBMITTED.value:
            by = a.get("TS_SUBMITTED")
            row = {**base(ts.project_id, emp, year=ts.year, month=ts.month), **common,
                   "stage": "awaiting_approval", "since": ts.submitted_at or (by[1] if by else None),
                   "by_id": by[0] if by else None, "note": None, "amount": None}
        else:  # Approved — what is still to raise (Proformas are listed below)
            invs = invs_by_sheet.get(ts.id, [])
            prog = billing_progress(None, ts, invs)
            if prog.get("fully_billed"):
                continue
            live = live_invoices(invs)
            remaining = prog.get("remaining")
            if live and not remaining:
                continue                       # nothing left to raise
            if not live and any(i.returned_at for i in invs):
                continue                       # the returned Proforma row covers it
            row = {**base(ts.project_id, emp, year=ts.year, month=ts.month), **common,
                   "stage": "to_raise", "since": ts.approved_at, "by_id": ts.approved_by,
                   "note": (f"Part billed — ₹{remaining:,.2f} still to raise" if live and remaining else None),
                   "amount": remaining if remaining is not None else prog.get("total")}
        if row.get("by_id"):
            user_ids.add(int(row["by_id"]))
        rows.append(row)

    # 2 — Proformas (raised from a sheet, or by hand): with Finance, or returned.
    pis = db.execute(select(Invoice).where(Invoice.kind == InvoiceKind.PROFORMA.value,
                                           invoice_window_clause())).scalars().all()
    po_ids |= {i.po_id for i in pis if i.po_id}
    pos = {p.id: p for p in db.execute(select(PurchaseOrder).where(PurchaseOrder.id.in_(po_ids))).scalars()} \
        if po_ids else {}
    sheets_by_id = {ts.id: (ts, emp) for ts, emp in sheet_rows}
    missing = [i.timesheet_id for i in pis if i.timesheet_id and i.timesheet_id not in sheets_by_id]
    if missing:
        for ts, emp in db.execute(select(Timesheet, Employee).outerjoin(Employee, Employee.id == Timesheet.employee_id)
                                  .where(Timesheet.id.in_(missing))).all():
            sheets_by_id[ts.id] = (ts, emp)
    for inv in pis:
        ts, emp = sheets_by_id.get(inv.timesheet_id, (None, None)) if inv.timesheet_id else (None, None)
        po = pos.get(inv.po_id) if inv.po_id else None
        y, m = (ts.year, ts.month) if ts is not None else (
            (inv.invoice_date.year, inv.invoice_date.month) if inv.invoice_date else (None, None))
        returned = bool(inv.returned_at)
        period = (period_text(ts.year, ts.month, inv.split_start or ts.period_start_date,
                              inv.split_end or ts.period_end_date) if ts is not None else None)
        hrs, days = totals.get(ts.id, (None, None)) if ts is not None else (None, None)
        row = {**base(inv.project_id or (ts.project_id if ts is not None else None), emp, po=po, year=y, month=m),
               "timesheet_id": ts.id if ts is not None else None,
               "timesheet_status": _status(ts.status) if ts is not None else None,
               "period_label": period, "hours": hrs, "billable_days": days,
               "invoice_id": inv.id, "proforma_number": inv.proforma_number or inv.invoice_number,
               "part": inv.split_no, "po_id": inv.po_id, "po_number": po.po_number if po is not None else None,
               "sub_total": float(inv.sub_total or 0), "amount": float(inv.grand_total or 0),
               "stage": "returned" if returned else "proforma",
               "since": inv.returned_at if returned else (getattr(inv, "created_at", None) or inv.invoice_date),
               "by_id": inv.returned_by if returned else None,
               "note": inv.returned_reason if returned else None}
        if row.get("by_id"):
            user_ids.add(int(row["by_id"]))
        rows.append(row)

    # 3 — months that ended with no timesheet at all (the "Due" report's rule,
    # one query for the existing sheets instead of one per assignment / month).
    have = {(p, e, y, m) for p, e, y, m in db.execute(
        select(Timesheet.project_id, Timesheet.employee_id, Timesheet.year, Timesheet.month)
        .where(work_month_clause(Timesheet.year, Timesheet.month))).all()}
    pes = db.execute(select(ProjectEmployee, Employee).outerjoin(Employee, Employee.id == ProjectEmployee.employee_id)
                     .where(ProjectEmployee.is_active.is_(True))).all()
    proj_objs = {p.id: p for p in db.execute(select(Project).where(
        Project.id.in_({pe.project_id for pe, _ in pes}))).scalars()} if pes else {}
    ds = data_start()
    for pe, emp in pes:
        try:
            months = owed_months(pe, proj_objs.get(pe.project_id), today, start=_assignment_start(pe))
        except Exception:  # noqa: BLE001 — one odd assignment never blanks the list
            continue
        for y, m in months:
            if (y, m) >= (today.year, today.month) or (y, m) < ds:
                continue
            if (pe.project_id, pe.employee_id, y, m) in have:
                continue
            rows.append({**base(pe.project_id, emp, year=y, month=m),
                         "timesheet_id": None, "timesheet_status": None, "period_label": None,
                         "hours": None, "billable_days": None, "stage": "not_created",
                         "since": month_end(y, m) + timedelta(days=1), "by_id": None,
                         "note": None, "amount": None, "project_employee_id": pe.id})

    # 4 — SOW / PO billing-plan rows due this month or earlier (30 Nov 2026).
    try:
        with db.begin_nested():
            from services.po_billing_plan import due_rows
            plan_rows = due_rows(db, today)
    except Exception:  # noqa: BLE001 — a DB before 0166 simply has none
        plan_rows = []
    for item, po in plan_rows:
        pid = item.project_id
        if pid is None and po is not None:
            alloc = [a.project_id for a in (po.allocations or [])]
            pid = alloc[0] if len(alloc) == 1 else None
        d = item.planned_date
        rows.append({**base(pid, None, po=po, year=d.year, month=d.month),
                     "timesheet_id": None, "timesheet_status": None, "period_label": None,
                     "hours": None, "billable_days": None, "stage": "sow_to_raise",
                     "since": d, "by_id": None, "note": item.description,
                     "amount": float(item.amount or 0), "sub_total": float(item.amount or 0),
                     "po_id": po.id if po is not None else None,
                     "po_number": po.po_number if po is not None else None,
                     "plan_item_id": item.id, "project_id": pid})

    names = _user_names(db, user_ids)
    for r in rows:
        r["stage_label"] = STAGE_LABELS[r["stage"]]
        r["next_owner"] = STAGE_OWNER[r["stage"]]
        r["owner"] = names.get(r.get("owner_id")) if r.get("owner_id") else None
        r["by_name"] = names.get(r.get("by_id")) if r.get("by_id") else None
        since = r.pop("since", None)
        r["waiting_days"] = waiting_days(since, today)
        r["since"] = since.isoformat() if hasattr(since, "isoformat") else None
        r["since_label"] = (since.date() if isinstance(since, datetime) else since).strftime("%d %b %Y") \
            if since else None
        r["key"] = (f"plan:{r['plan_item_id']}" if r.get("plan_item_id")
                    else f"pi:{r['invoice_id']}" if r.get("invoice_id")
                    else f"ts:{r['timesheet_id']}" if r.get("timesheet_id")
                    else f"pe:{r.get('project_employee_id')}:{r.get('month')}")
    return rows


def pending_billing(db: Session, f: PendingFilters, *, export: bool = False, today: date | None = None) -> dict:
    """{rows, meta: {total, page, limit, counts, options, totals}}."""
    if f.sort not in SORTS:
        raise ValueError("unknown sort")
    if f.month:
        parse_month(f.month)
    every = collect_rows(db, today=today)
    options = row_options(every)
    narrowed = filter_rows(every, f)
    counts = stage_counts(narrowed)
    shown = [r for r in narrowed if not f.stage or r["stage"] in f.stage]
    # The waiting chips count every other filter but their own.
    if f.waiting_min:
        no_wait = filter_rows(every, replace(f, waiting_min=None))
        buckets = wait_buckets([r for r in no_wait if not f.stage or r["stage"] in f.stage])
    else:
        buckets = wait_buckets(shown)
    shown = sort_rows(shown, f.sort)
    total = len(shown)
    if export:
        page_rows = shown
        limit, page = total, 1
    else:
        limit = max(1, min(int(f.limit or 25), MAX_LIMIT))
        page = max(1, int(f.page or 1))
        page_rows = shown[(page - 1) * limit: page * limit]
    return {
        "rows": page_rows,
        "meta": {
            "total": total, "page": page, "limit": limit,
            "counts": counts, "all": len(narrowed), "wait_buckets": buckets,
            "amount": round(sum(float(r.get("amount") or 0) for r in shown), 2),
            "stages": [{"key": k, "label": lbl, "owner": who} for k, lbl, who in STAGES],
            "options": options,
        },
    }
