"""Candidate Billing Data — one row per person per billed month (9 Dec 2026, user ask).

Sales reads, for every deployed resource, what a month billed in hours and days:

    Emp ID | Client | Resource Name | Billing Month | Hours | Days
    104    | Uno Minda | Aakash Malwade | Jul-26  | 176   | 31

Rules (the sheet is the source — nothing is recomputed):

* One row = one TIMESHEET (a person on a project for a month). A SOW project has no
  timesheets, so it never appears.
* Hours = the hours worked on the sheet (Σ `hours_worked`); Billable hours =
  Σ `billable_hours`; Days = the billable days (Σ `billable_days` — paid week-offs
  and holidays included where the customer bills them, so a full July reads 31).
* Client = the project's customer (legal entity name, else name); Billing Month =
  the sheet's work month ("Jul-26"); a sheet whose period crosses a month also
  carries its dates.
* Status defaults to Approved — what is billed or about to be. Any status can be
  asked for.
* Invoice = the sheet's live invoices (a returned Proforma is ignored).
* The window is the work month: a month, a quarter or financial year (Indian FY,
  April start), or From / To months.
"""
from __future__ import annotations

import io
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.orm import Session

STATUSES = ("Draft", "Submitted", "Approved", "Rejected")
DEFAULT_STATUSES = ("Approved",)
GROUPS = ("customer", "month", "employee", "project", "owner", "branch")
SORTS = ("month_desc", "month_asc", "employee", "customer", "hours", "days")
INVOICED = ("yes", "no", "proforma")
_MON = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

COLUMNS = (
    ("emp_id", "Emp ID"), ("client", "Client"), ("resource", "Resource Name"),
    ("billing_month", "Billing Month"), ("hours", "Hours"), ("days", "Days"),
    ("billable_hours", "Billable Hours"), ("period", "Period"), ("project", "Project"),
    ("branch", "Branch"), ("status", "Timesheet Status"), ("invoice", "Invoice"),
    ("owner", "Sales Owner"),
)


# ------------------------------------------------------------------ pure helpers
def month_key(y: int, m: int) -> str:
    return f"{int(y):04d}-{int(m):02d}"


def billing_month_label(y: int, m: int) -> str:
    """(2026, 7) → "Jul-26" — the way Sales writes it. PURE."""
    return f"{_MON[int(m) - 1]}-{int(y) % 100:02d}"


def parse_month(key: str | None) -> tuple[int, int] | None:
    if not key:
        return None
    try:
        y, m = (int(x) for x in str(key).split("-")[:2])
    except ValueError:
        raise ValueError("Months are written YYYY-MM") from None
    if not (2000 <= y <= 2100 and 1 <= m <= 12):
        raise ValueError("Months are written YYYY-MM")
    return y, m


def add_months(y: int, m: int, n: int) -> tuple[int, int]:
    i = y * 12 + (m - 1) + n
    return i // 12, i % 12 + 1


def window(period: str, anchor: str | None, date_from: str | None, date_to: str | None,
           today: date | None = None) -> tuple[tuple[int, int] | None, tuple[int, int] | None, str]:
    """(first month, last month, label) for month | quarter | fy | custom | all. PURE."""
    t = today or date.today()
    a = parse_month(anchor) or (t.year, t.month)
    p = (period or "month").strip().lower()
    if p == "month":
        return a, a, billing_month_label(*a)
    if p == "quarter":
        fy = a[0] if a[1] >= 4 else a[0] - 1
        q = ((a[1] - 4) % 12) // 3
        start = add_months(fy, 4, q * 3)
        return start, add_months(*start, 2), f"Q{q + 1} FY {fy}-{(fy + 1) % 100:02d}"
    if p == "fy":
        fy = a[0] if a[1] >= 4 else a[0] - 1
        return (fy, 4), (fy + 1, 3), f"FY {fy}-{(fy + 1) % 100:02d}"
    if p == "custom":
        f, to = parse_month(date_from), parse_month(date_to)
        if f and to and f > to:
            raise ValueError("From month is after To month")
        label = " – ".join(billing_month_label(*x) for x in (f, to) if x) or "All months"
        return f, to, label
    if p == "all":
        return None, None, "All months"
    raise ValueError("period must be month, quarter, fy, custom or all")


def keep(rows: list[dict], *, statuses=None, invoiced: str | None = None, search: str = "",
         min_hours: float | None = None) -> list[dict]:
    """Narrow the rows (PURE)."""
    out = rows
    if statuses:
        want = {s.lower() for s in statuses}
        out = [r for r in out if (r["status"] or "").lower() in want]
    if invoiced == "yes":
        out = [r for r in out if r["invoice_state"] == "invoiced"]
    elif invoiced == "no":
        out = [r for r in out if r["invoice_state"] == "none"]
    elif invoiced == "proforma":
        out = [r for r in out if r["invoice_state"] == "proforma"]
    if min_hours is not None:
        out = [r for r in out if (r["hours"] or 0) >= min_hours]
    q = (search or "").strip().lower()
    if q:
        out = [r for r in out if q in " ".join(str(r.get(k) or "") for k in
                                               ("emp_id", "client", "resource", "project", "branch",
                                                "billing_month", "invoice", "owner")).lower()]
    return out


def sort_rows(rows: list[dict], sort: str) -> list[dict]:
    s = sort if sort in SORTS else "month_desc"
    if s == "month_asc":
        return sorted(rows, key=lambda r: (r["month"], (r["resource"] or "").lower()))
    if s == "employee":
        return sorted(rows, key=lambda r: ((r["resource"] or "").lower(), r["month"]))
    if s == "customer":
        return sorted(rows, key=lambda r: ((r["client"] or "~").lower(), (r["resource"] or "").lower(), r["month"]))
    if s in ("hours", "days"):
        return sorted(rows, key=lambda r: -(r[s] or 0))
    return sorted(rows, key=lambda r: (-int(r["month"].replace("-", "")), (r["resource"] or "").lower()))


def totals(rows: list[dict]) -> dict:
    """Σ hours / days, people, clients, months (PURE)."""
    return {
        "rows": len(rows),
        "hours": round(sum(r["hours"] or 0 for r in rows), 2),
        "billable_hours": round(sum(r["billable_hours"] or 0 for r in rows), 2),
        "days": round(sum(r["days"] or 0 for r in rows), 2),
        "people": len({r["employee_id"] for r in rows if r["employee_id"]}),
        "clients": len({r["customer_id"] for r in rows if r["customer_id"]}),
        "months": len({r["month"] for r in rows}),
        "invoiced": sum(1 for r in rows if r["invoice_state"] == "invoiced"),
        "not_invoiced": sum(1 for r in rows if r["invoice_state"] == "none"),
    }


_GROUP_KEY = {"customer": ("customer_id", "client"), "month": ("month", "billing_month"),
              "employee": ("employee_id", "resource"), "project": ("project_id", "project"),
              "owner": ("owner_id", "owner"), "branch": ("branch_id", "branch")}


def group_rows(rows: list[dict], by: str) -> list[dict]:
    """Rows in groups with their totals, in the order the rows already have (PURE)."""
    if by not in _GROUP_KEY:
        return []
    kid, klabel = _GROUP_KEY[by]
    groups: dict = {}
    for r in rows:
        g = groups.setdefault(r.get(kid), {"key": r.get(kid), "label": r.get(klabel) or "Not set", "rows": []})
        g["rows"].append(r)
    out = []
    for g in groups.values():
        out.append({"key": g["key"], "label": g["label"], "totals": totals(g["rows"]),
                    "row_ids": [r["timesheet_id"] for r in g["rows"]]})
    return out


def options_of(rows: list[dict]) -> dict:
    """Picker choices from every row of the window (PURE) — a pick never empties its own list."""
    def pairs(kid, klabel, extra=None):
        seen = {}
        for r in rows:
            k = r.get(kid)
            if k is not None and k not in seen:
                seen[k] = {"id": k, "name": r.get(klabel) or "—", **({extra: r.get(extra)} if extra else {})}
        return sorted(seen.values(), key=lambda x: str(x["name"]).lower())
    months = sorted({(r["month"], r["billing_month"]) for r in rows}, reverse=True)
    return {"customers": pairs("customer_id", "client"),
            "branches": pairs("branch_id", "branch", "customer_id"),
            "projects": pairs("project_id", "project", "customer_id"),
            "employees": pairs("employee_id", "resource"),
            "owners": pairs("owner_id", "owner"),
            "months": [{"key": k, "label": lbl} for k, lbl in months],
            "statuses": list(STATUSES)}


def table(rows: list[dict]) -> list[dict]:
    """Rows as the file / copy columns (PURE)."""
    return [{label: r.get(key) for key, label in COLUMNS} for r in rows]


def to_csv(rows: list[dict]) -> str:
    import csv
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([label for _, label in COLUMNS])
    for r in rows:
        vals = []
        for key, _ in COLUMNS:
            v = r.get(key)
            if isinstance(v, str) and v[:1] in ("=", "+", "-", "@"):
                v = "'" + v
            vals.append("" if v is None else v)
        w.writerow(vals)
    return buf.getvalue()


def to_xlsx(rows: list[dict], title: str, sums: dict) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    wb = Workbook()
    ws = wb.active
    ws.title = "Candidate Billing Data"
    ws.append([f"Candidate Billing Data — {title}"])
    ws["A1"].font = Font(bold=True, size=13)
    headers = [label for _, label in COLUMNS]
    ws.append(headers)
    navy = PatternFill("solid", fgColor="1E3A8A")
    for c in ws[2]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = navy
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for r in rows:
        ws.append([r.get(k) for k, _ in COLUMNS])
    ws.append(["Total", "", f"{sums['people']} people", f"{sums['months']} months", sums["hours"], sums["days"],
               sums["billable_hours"]])
    for c in ws[ws.max_row]:
        c.font = Font(bold=True)
    widths = (10, 28, 24, 13, 9, 8, 13, 24, 26, 20, 15, 22, 20)
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[ws.cell(row=2, column=i).column_letter].width = w
    ws.freeze_panes = "D3"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ------------------------------------------------------------------ the read
def collect_rows(db: Session, first: tuple[int, int] | None, last: tuple[int, int] | None, *,
                 customer_id: int | None = None, branch_id: int | None = None, project_id: int | None = None,
                 employee_id: int | None = None, owner_id: int | None = None) -> list[dict]:
    """Every timesheet of the window (any status) with its totals, in a fixed number
    of batched queries."""
    from models import Customer, CustomerBranch, Employee, Invoice, Opportunity, Project, Timesheet
    from models.finance import InvoiceKind
    from models.timesheets import TimesheetEntry
    from services.revenue_report import _user_names

    ym = Timesheet.year * 100 + Timesheet.month
    stmt = (select(Timesheet, Employee, Project)
            .join(Project, Project.id == Timesheet.project_id)
            .outerjoin(Employee, Employee.id == Timesheet.employee_id))
    if first:
        stmt = stmt.where(ym >= first[0] * 100 + first[1])
    if last:
        stmt = stmt.where(ym <= last[0] * 100 + last[1])
    if customer_id:
        stmt = stmt.where(Project.customer_id == customer_id)
    if branch_id is not None:
        stmt = stmt.where(Project.branch_id.is_(None) if branch_id == 0 else Project.branch_id == branch_id)
    if project_id:
        stmt = stmt.where(Timesheet.project_id == project_id)
    if employee_id:
        stmt = stmt.where(Timesheet.employee_id == employee_id)
    if owner_id:
        stmt = stmt.where(Project.opportunity_id.in_(
            select(Opportunity.id).where(Opportunity.created_by == owner_id)))
    found = db.execute(stmt).all()
    if not found:
        return []
    ids = [ts.id for ts, _, _ in found]

    sums: dict[int, tuple] = {}
    for i in range(0, len(ids), 900):
        chunk = ids[i:i + 900]
        for tid, hrs, bh, days in db.execute(
                select(TimesheetEntry.timesheet_id,
                       func.coalesce(func.sum(TimesheetEntry.hours_worked), 0),
                       func.coalesce(func.sum(TimesheetEntry.billable_hours), 0),
                       func.coalesce(func.sum(TimesheetEntry.billable_days), 0))
                .where(TimesheetEntry.timesheet_id.in_(chunk))
                .group_by(TimesheetEntry.timesheet_id)).all():
            sums[tid] = (float(hrs or 0), float(bh or 0), float(days or 0))

    invs: dict[int, list] = {}
    for i in range(0, len(ids), 900):
        for inv in db.execute(select(Invoice).where(Invoice.timesheet_id.in_(ids[i:i + 900]))).scalars():
            if inv.kind == InvoiceKind.PROFORMA.value and inv.returned_at is not None:
                continue
            invs.setdefault(inv.timesheet_id, []).append(inv)

    cids = {p.customer_id for _, _, p in found if p.customer_id}
    cust = dict(db.execute(select(Customer.id, func.coalesce(Customer.legal_entity_name, Customer.name))
                           .where(Customer.id.in_(cids))).all()) if cids else {}
    bids = {p.branch_id for _, _, p in found if p.branch_id}
    branch = dict(db.execute(select(CustomerBranch.id, CustomerBranch.branch_name)
                             .where(CustomerBranch.id.in_(bids))).all()) if bids else {}
    oids = {p.opportunity_id for _, _, p in found if p.opportunity_id}
    owner_of = dict(db.execute(select(Opportunity.id, Opportunity.created_by)
                               .where(Opportunity.id.in_(oids))).all()) if oids else {}
    names = _user_names(db, {v for v in owner_of.values() if v})

    rows = []
    for ts, emp, proj in found:
        hrs, bh, days = sums.get(ts.id, (0.0, 0.0, 0.0))
        lst = invs.get(ts.id, [])
        tax = [i for i in lst if i.kind != InvoiceKind.PROFORMA.value]
        pis = [i for i in lst if i.kind == InvoiceKind.PROFORMA.value]
        if tax:
            state, text = "invoiced", ", ".join(i.invoice_number or f"#{i.id}" for i in tax)
        elif pis:
            state, text = "proforma", "Proforma " + ", ".join(i.invoice_number or f"#{i.id}" for i in pis)
        else:
            state, text = "none", None
        period = None
        if ts.period_start_date and ts.period_end_date and (
                ts.period_start_date.month != ts.month or ts.period_end_date.month != ts.month):
            period = f"{ts.period_start_date:%d %b} – {ts.period_end_date:%d %b %Y}"
        owner = owner_of.get(proj.opportunity_id) if proj.opportunity_id else None
        status = str(getattr(ts.status, "value", ts.status) or "")
        rows.append({
            "timesheet_id": ts.id,
            "emp_id": getattr(emp, "employee_code", None),
            "employee_id": ts.employee_id,
            "resource": " ".join(x for x in (getattr(emp, "first_name", None), getattr(emp, "last_name", None)) if x)
                        or None,
            "customer_id": proj.customer_id, "client": cust.get(proj.customer_id),
            "branch_id": proj.branch_id, "branch": branch.get(proj.branch_id) if proj.branch_id else None,
            "project_id": proj.id, "project": proj.name,
            "month": month_key(ts.year, ts.month), "billing_month": billing_month_label(ts.year, ts.month),
            "period": period,
            "hours": round(hrs, 2), "billable_hours": round(bh, 2), "days": round(days, 2),
            "status": status, "invoice": text, "invoice_state": state,
            "invoice_id": (tax or pis)[0].id if (tax or pis) else None,
            "owner_id": owner, "owner": names.get(int(owner)) if owner else None,
        })
    return rows


def candidate_billing(db: Session, *, period: str = "month", anchor: str | None = None,
                      date_from: str | None = None, date_to: str | None = None,
                      customer_id: int | None = None, branch_id: int | None = None,
                      project_id: int | None = None, employee_id: int | None = None,
                      owner_id: int | None = None, statuses: list[str] | None = None,
                      invoiced: str | None = None, search: str = "", min_hours: float | None = None,
                      sort: str = "month_desc", group_by: str | None = None,
                      today: date | None = None) -> dict:
    if invoiced and invoiced not in INVOICED:
        raise ValueError("invoiced must be yes, no or proforma")
    if statuses:
        bad = [s for s in statuses if s not in STATUSES]
        if bad:
            raise ValueError(f"Unknown timesheet status: {', '.join(bad)}")
    if group_by and group_by not in GROUPS:
        raise ValueError(f"group_by must be one of {', '.join(GROUPS)}")
    first, last, label = window(period, anchor, date_from, date_to, today)
    # Pickers come from the window alone (customer / … filters not applied).
    every = collect_rows(db, first, last)
    narrowed = [r for r in every
                if (not customer_id or r["customer_id"] == customer_id)
                and (branch_id is None or (r["branch_id"] or 0) == branch_id)
                and (not project_id or r["project_id"] == project_id)
                and (not employee_id or r["employee_id"] == employee_id)
                and (not owner_id or r["owner_id"] == owner_id)]
    status_counts: dict[str, int] = {}
    for r in narrowed:
        status_counts[r["status"]] = status_counts.get(r["status"], 0) + 1
    rows = sort_rows(keep(narrowed, statuses=statuses if statuses is not None else list(DEFAULT_STATUSES),
                          invoiced=invoiced, search=search, min_hours=min_hours), sort)
    return {
        "window": {"from": month_key(*first) if first else None, "to": month_key(*last) if last else None,
                   "label": label, "period": period},
        "rows": rows,
        "totals": totals(rows),
        "groups": group_rows(rows, group_by) if group_by else [],
        "status_counts": status_counts,
        "options": options_of(every),
        "columns": [{"key": k, "label": lbl} for k, lbl in COLUMNS],
    }
