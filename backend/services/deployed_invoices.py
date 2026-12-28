"""Deployed heads vs invoices on the Revenue page (28 Dec 2026, user ask).

"This month N people were deployed — how many invoices were generated against
them?" One row per person × project × work month of the page's period, with the
tax invoice(s) raised for that month's timesheet, or the step it is stuck on.

Rules (the docstring is the contract):

* **Deployed head** = an assignment (person on a project) on the project for at
  least one day of the month: onboarding (else billing) date → the earlier of the
  exit date and the project's last working day. Somebody who has left since still
  counts in the months they worked. An assignment switched off without an exit was
  a mistake and never counts.
* **Invoiced** = the month's timesheet is fully billed by TAX invoices. A Proforma
  is not an invoice; a sheet billed in part (split POs) waits for the rest.
* **No invoice needed** = SOW projects (billed by milestone), a month wholly before
  the billing date, an approved sheet worth ₹0, or days that sit on the
  neighbouring month's timesheet (21st → 20th cycles).
* Months: only those already begun, and never before Settings ▸ Billing ▸ "Data
  starts from".
* **Reconciliation**: the page's own tax invoices (`work_window_clause` + scope, the
  Invoice tracker's rule) that match no head are listed in `other_invoices` — raised
  by hand, or for somebody not on the project that month.

Read-only; a fixed number of queries, whatever the size of the period.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

INVOICED, PENDING, NOT_NEEDED = "invoiced", "pending", "not_needed"
GROUPS = (INVOICED, PENDING, NOT_NEEDED)

#: state → (group, label, whose move). The pending labels are Pending work's own.
STATES: dict[str, tuple[str, str, str]] = {
    "invoiced": (INVOICED, "Invoice generated", ""),
    "part": (PENDING, "Part invoiced, rest to raise", "GM"),
    "proforma": (PENDING, "Proforma with Finance, tax invoice to issue", "Finance"),
    "returned": (PENDING, "Proforma returned by Finance", "GM"),
    "to_raise": (PENDING, "Timesheet approved, Proforma to raise", "GM"),
    "awaiting_approval": (PENDING, "Timesheet waiting for approval", "GM"),
    "rejected": (PENDING, "Timesheet rejected, to fix and resubmit", "Sales"),
    "not_submitted": (PENDING, "Timesheet not submitted", "Sales"),
    "not_created": (PENDING, "Timesheet not created", "Sales"),
    "running": (PENDING, "Month still running", ""),
    "sow": (NOT_NEEDED, "SOW project, billed by milestone", ""),
    "before_billing": (NOT_NEEDED, "Billing had not started", ""),
    "zero": (NOT_NEEDED, "Nothing to bill in this month", ""),
    "other_sheet": (NOT_NEEDED, "On the neighbouring month's timesheet", ""),
}


def deployed_span(onboarding, billing, exit_, is_exit, project_end) -> tuple[date | None, date | None] | None:
    """PURE. (first, last) day on the project; None = exited with no date on record."""
    if is_exit and exit_ is None:
        return None
    starts = [d for d in (onboarding, billing) if d]
    ends = [d for d in (exit_, project_end) if d]
    return (min(starts) if starts else None), (min(ends) if ends else None)


def days_in(span, first: date, last: date) -> tuple[date, date] | None:
    """PURE. The days of [first, last] the span covers, or None."""
    lo = max(first, span[0]) if span[0] else first
    hi = min(last, span[1]) if span[1] else last
    return (lo, hi) if lo <= hi else None


def state_of(*, status: str | None, tax: int, fully: bool, live_proforma: bool, returned: bool,
             total: float | None, running: bool) -> str:
    """PURE. Where one head's month stands, from its timesheet and invoices."""
    if tax and fully and not live_proforma:
        return "invoiced"
    if live_proforma:
        return "proforma"
    if tax:
        return "part"
    if returned:
        return "returned"
    if status == "Approved":
        return "zero" if total is not None and total <= 0 else "to_raise"
    if status == "Submitted":
        return "awaiting_approval"
    if status == "Rejected":
        return "rejected"
    if running:
        return "running"
    return "not_submitted" if status else "not_created"


def summarise(rows: list[dict]) -> dict:
    """PURE. The counts over the rows given."""
    states: dict[str, int] = defaultdict(int)
    for r in rows:
        states[r["state"]] += 1
    group = lambda g: sum(1 for r in rows if r["group"] == g)  # noqa: E731
    return {
        "rows": len(rows),
        "heads": len({(r["employee_id"], r["project_id"]) for r in rows}),
        "people": len({r["employee_id"] for r in rows}),
        "invoiced": group(INVOICED), "pending": group(PENDING), "not_needed": group(NOT_NEEDED),
        "expected": group(INVOICED) + group(PENDING),
        "invoices": len({i["id"] for r in rows for i in r["invoices"]}),
        "amount": round(sum(r["amount"] for r in rows), 2),
        "states": [{"key": k, "label": v[1], "owner": v[2], "group": v[0], "count": states[k]}
                   for k, v in STATES.items() if states.get(k)],
    }


def deployed_invoices(db: Session, month_raw: str | None = None, period_raw: str | None = None,
                      customer_id: int | None = None, project_id: int | None = None,
                      branch_id: int | None = None, today: date | None = None) -> dict:
    from models import (
        Customer, Employee, Invoice, Project, ProjectEmployee, PurchaseOrder, Timesheet,
    )
    from models.finance import InvoiceKind
    from services.billing_rules import data_start, is_sow
    from services.currency import books_factor, planning_rates
    from services.pending_billing import period_text
    from services.revenue_report import (
        Month, Period, _invoice_filters, project_clause, scope_projects, work_window_clause,
    )
    from services.timesheets import billing_progress, sheet_period_bounds

    def rupees(inv) -> float:          # a dollar invoice at its own rate, like the page
        return float(inv.sub_total or 0) * float(books_factor(inv))

    today = today or date.today()
    period = Period.parse(period_raw, month_raw, today)
    scoped = scope_projects(db, customer_id, project_id, branch_id)
    ds = data_start()
    all_months = [period.first_month.shift(i) for i in range(period.months)]
    months = [m for m in all_months if (m.year, m.month) >= ds and m.start <= today]

    # ---- who was on a project
    q = (select(ProjectEmployee, Project, Employee, Customer.name)
         .join(Project, Project.id == ProjectEmployee.project_id)
         .join(Employee, Employee.id == ProjectEmployee.employee_id)
         .join(Customer, Customer.id == Project.customer_id)
         .where(or_(ProjectEmployee.is_active.is_(True), ProjectEmployee.is_exit.is_(True))))
    if customer_id:
        q = q.where(Project.customer_id == customer_id)
    if scoped:
        q = q.where(project_clause(ProjectEmployee.project_id, scoped))
    assignments = db.execute(q).all()

    # ---- their timesheets (a month either side: 21st → 20th sheets) and invoices
    sheets: dict[tuple, Timesheet] = {}
    by_pair: dict[tuple, list[Timesheet]] = defaultdict(list)
    invoices: dict[int, list[Invoice]] = defaultdict(list)
    if months and assignments:
        lo, hi = months[0].shift(-1), months[-1].shift(1)
        pids = {p.id for _, p, _, _ in assignments}
        idx = Timesheet.year * 12 + Timesheet.month
        for ts in db.execute(select(Timesheet).where(
                Timesheet.project_id.in_(pids),
                idx >= lo.year * 12 + lo.month, idx <= hi.year * 12 + hi.month)).scalars():
            sheets[(ts.employee_id, ts.project_id, ts.year, ts.month)] = ts
            by_pair[(ts.employee_id, ts.project_id)].append(ts)
        ids = [t.id for t in sheets.values()]
        if ids:
            for inv in db.execute(select(Invoice).where(Invoice.timesheet_id.in_(ids)).order_by(Invoice.id)).scalars():
                invoices[inv.timesheet_id].append(inv)
    fx = planning_rates(db, list({p.id for _, p, _, _ in assignments}))

    merged: dict[tuple, dict] = {}
    for m in months:
        running = m.end >= today
        for pe, proj, emp, cust in assignments:
            span = deployed_span(pe.onboarding_date, pe.billing_date, pe.exit_date, bool(pe.is_exit), proj.end_date)
            on = days_in(span, m.start, m.end) if span else None
            if on is None:
                continue
            key = (emp.id, proj.id, m.key)
            if key in merged:                       # left and came back in the same month
                merged[key]["from"] = min(merged[key]["from"], on[0].isoformat())
                merged[key]["to"] = max(merged[key]["to"], on[1].isoformat())
                continue
            ts = sheets.get((emp.id, proj.id, m.year, m.month))
            invs = invoices.get(ts.id, []) if ts is not None else []
            tax = [i for i in invs if i.kind != InvoiceKind.PROFORMA.value]
            live_pi = [i for i in invs if i.kind == InvoiceKind.PROFORMA.value and not i.returned_at]
            returned = [i for i in invs if i.kind == InvoiceKind.PROFORMA.value and i.returned_at]
            status = str(getattr(ts.status, "value", ts.status)) if ts is not None else None
            prog = billing_progress(None, ts, invs) if ts is not None and status == "Approved" else {}
            state = state_of(status=status, tax=len(tax), live_proforma=bool(live_pi), returned=bool(returned),
                             fully=bool(prog.get("fully_billed", True)), total=prog.get("total"), running=running)
            other = None
            if not invs and state in ("not_created", "not_submitted", "running"):
                if is_sow(proj):
                    state = "sow"
                elif pe.billing_date and pe.billing_date > on[1]:
                    state = "before_billing"
                elif ts is None:
                    for cand in by_pair.get((emp.id, proj.id), []):
                        s, e = sheet_period_bounds(cand, pe)
                        if s and e and s <= on[0] and on[1] <= e:
                            other, state = cand, "other_sheet"
                            break
            left = prog.get("remaining")
            waiting = (sum(rupees(i) for i in live_pi) if live_pi
                       else float(left) * float(fx.get(proj.id, 1)) if left else 0.0)
            group, label, owner = STATES[state]
            shown = ts if ts is not None else other
            merged[key] = {
                "pe_id": pe.id, "employee_id": emp.id,
                "employee": " ".join(x for x in (emp.first_name, emp.last_name) if x) or f"#{emp.id}",
                "employee_code": emp.employee_code,
                "customer_id": proj.customer_id, "customer": cust,
                "project_id": proj.id, "project": proj.name,
                "month": m.key, "month_label": m.start.strftime("%b %Y"),
                "from": on[0].isoformat(), "to": on[1].isoformat(),
                "full_month": on == (m.start, m.end),
                "timesheet_id": shown.id if shown is not None else None,
                "timesheet_status": str(getattr(shown.status, "value", shown.status)) if shown is not None else None,
                "timesheet_month": Month(shown.year, shown.month).start.strftime("%b %Y") if shown is not None else None,
                "period_label": (period_text(shown.year, shown.month, shown.period_start_date, shown.period_end_date)
                                 if shown is not None else None),
                "invoices": [{"id": i.id, "number": i.invoice_number,
                              "date": i.invoice_date.isoformat() if i.invoice_date else None,
                              "part": i.split_no} for i in tax],
                "proforma": ({"id": (live_pi or returned)[0].id, "number": (live_pi or returned)[0].invoice_number}
                             if (live_pi or returned) else None),
                "amount": round(sum(rupees(i) for i in tax), 2),
                "waiting_amount": round(waiting, 2),
                "state": state, "group": group, "state_label": label, "owner": owner,
            }
    rows = sorted(merged.values(), key=lambda r: ((r["customer"] or "").lower(), r["employee"].lower(),
                                                  (r["project"] or "").lower(), r["month"]))

    # ---- the page's tax invoices that match no head
    linked = {i["id"] for r in rows for i in r["invoices"]}
    page = db.execute(
        select(Invoice, Timesheet.year, Timesheet.month, Employee.first_name, Employee.last_name,
               Project.name, PurchaseOrder.customer_id, Project.customer_id)
        .join(Project, Project.id == Invoice.project_id)
        .outerjoin(PurchaseOrder, PurchaseOrder.id == Invoice.po_id)
        .outerjoin(Timesheet, Timesheet.id == Invoice.timesheet_id)
        .outerjoin(Employee, Employee.id == Timesheet.employee_id)
        .where(work_window_clause(period.start, period.end), *_invoice_filters(customer_id, scoped))
        .order_by(Invoice.id)
    ).all()
    names = dict(db.execute(select(Customer.id, Customer.name)).all())
    others = [{
        "id": inv.id, "number": inv.invoice_number,
        "date": inv.invoice_date.isoformat() if inv.invoice_date else None,
        "employee": " ".join(x for x in (first, last) if x) or None,
        "customer": names.get(po_cid or pr_cid), "project": pname,
        "amount": round(rupees(inv), 2),
        "reason": ("Raised by hand, no timesheet" if inv.timesheet_id is None
                   else f"Not on the project in {Month(y, mo).start.strftime('%b %Y')}"),
    } for inv, y, mo, first, last, pname, po_cid, pr_cid in page if inv.id not in linked]

    skipped = [m for m in all_months if (m.year, m.month) < ds]
    return {
        "period": period.kind, "period_key": period.key, "label": period.label,
        "rows": rows, "counts": summarise(rows),
        "invoices_total": len(page), "other_invoices": others,
        "single_month": period.months == 1,
        "running": any(m.end >= today for m in months),
        "not_counted_before": Month(*ds).label if skipped else None,
    }
