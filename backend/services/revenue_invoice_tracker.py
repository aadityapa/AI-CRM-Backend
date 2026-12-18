"""Invoice tracker on the Revenue page (24 Nov 2026, user ask).

One row per issued Tax invoice of the period, in Finance's own tracker layout:

    Resource Name | Billing Month | Expected Revenue | No. Of Days | Rate/day |
    WeekOff | Holiday | Leave | Extra Days | Billed Days | Amount | GST @18% |
    Total Amount | Invoice No. | Invoice Date | Payment Status | Received Date |
    Received Amount (In Account) | TDS Amount | Diff | Amount Received

Everything comes from what the tool already stores — nothing is recomputed with a
second rule:

* the invoice: number, date, sub-total (Amount), GST, grand total, cash received
  (`paid_amount`), TDS deducted (`tds_deducted`), payment status;
* the payments: the latest cash `payment_date` (Received Date);
* the timesheet the invoice was raised from, through the figures FROZEN at
  approval (`approved_figures`, 0075): the line (rate, unit, per-day charge,
  billing denominator, billed days) and the summary (calendar days, week-offs,
  holidays, LOP, weekend / holiday work billed).

Column rules (the docstring is the contract):

* **Expected Revenue** = what a FULL period bills: the monthly rate (Monthly /
  Yearly ÷ 12), rate × days (Daily), rate × hours a day × days (Hourly).
* **No. Of Days** = calendar days in the sheet's window (the month, or a
  cross-month window).
* **Rate/day** = the per-day figure the invoice billed (rounded per-day when
  0148's round-off was used, else the engine's per-day charge).
* **Leave** = leave days NOT billed (loss of pay) — the days that reduced the
  amount. Paid leave the customer bills is not counted here.
* **Extra Days** = week-off / holiday work billed to the customer.
* **Billed Days** = the days on the invoice: the stored per-day days, else the
  line's billed days, else Amount ÷ Rate/day (snapped to a half day).
* **Payment Status** = "Received" when the invoice reads Paid in the tool
  (cash + TDS + any settlement cover it), else "Not Received" — the Diff column
  shows what is still open.
* **Diff** = Total Amount − (Received Amount + TDS Amount). **Amount Received**
  = Received Amount + TDS Amount.

Rows follow the page: the period's invoices counted in their WORK month
(`revenue_report.work_window_clause`), the same customer / branch / project
scope, Proformas never. A manual invoice (no timesheet) keeps its money columns
and leaves the day columns blank.
"""
from __future__ import annotations

from calendar import monthrange
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from models import (
    Customer, Employee, Invoice, InvoicePayment, PaymentStatus, Project, PurchaseOrder, Timesheet,
)
from models.finance import InvoiceLine

#: Header row — exactly Finance's sheet (24 Nov 2026).
COLUMNS: list[tuple[str, str]] = [
    ("resource", "Resource Name"),
    ("billing_month_label", "Billing Month"),
    ("expected_revenue", "Expected Revenue"),
    ("no_of_days", "No. Of Days"),
    ("rate_per_day", "Rate/day"),
    ("week_off", "WeekOff"),
    ("holiday", "Holiday"),
    ("leave", "Leave"),
    ("extra_days", "Extra Days"),
    ("billed_days", "Billed Days"),
    ("amount", "Amount"),
    ("gst", "GST @18%"),
    ("total_amount", "Total Amount"),
    ("invoice_number", "Invoice No."),
    ("invoice_date", "Invoice Date"),
    ("payment_status", "Payment Status"),
    ("received_date", "Received Date"),
    ("received_amount", "Received Amount\n(In Account)"),
    ("tds_amount", "TDS Amount"),
    ("diff", "Diff"),
    ("amount_received", "Amount Received"),
]
MONEY_KEYS = ("expected_revenue", "rate_per_day", "amount", "gst", "total_amount",
              "received_amount", "tds_amount", "diff", "amount_received")
DAY_KEYS = ("no_of_days", "week_off", "holiday", "leave", "extra_days", "billed_days")
TOTAL_KEYS = ("expected_revenue", "amount", "gst", "total_amount", "received_amount",
              "tds_amount", "diff", "amount_received")

RECEIVED = "Received"
NOT_RECEIVED = "Not Received"

#: Old sheets approved before the 0075 freeze have no stored figures; the live
#: preview is read for at most this many per request (it reads every entry).
LIVE_FALLBACK_MAX = 150

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _f(v) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _r2(v: float | None) -> float | None:
    return None if v is None else round(v + 0.0, 2)


def month_label(year: int | None, month: int | None) -> str | None:
    """PURE. 2026, 9 → "Sep 2026"."""
    if not year or not month:
        return None
    return f"{_MONTHS[int(month) - 1]} {int(year)}"


def window_label(start: date | None, end: date | None, year: int | None, month: int | None) -> str | None:
    """PURE. The sheet's window only when it is not the calendar month."""
    if not start or not end or not year or not month:
        return None
    if start == date(year, month, 1) and end == date(year, month, monthrange(year, month)[1]):
        return None
    a = f"{start.day} {_MONTHS[start.month - 1]}" + (f" {start.year}" if start.year != end.year else "")
    return f"{a} – {end.day} {_MONTHS[end.month - 1]} {end.year}"


def snap_days(amount: float | None, per_day: float | None) -> float | None:
    """PURE. Days an amount pays at a per-day figure, snapped to a half day
    when it is within 0.05 of one, else 2 decimals."""
    if not amount or not per_day or per_day <= 0:
        return None
    raw = amount / per_day
    half = round(raw * 2) / 2
    return half if abs(raw - half) < 0.05 else round(raw, 2)


def expected_revenue(unit: str | None, rate: float | None, monthly_cost: float | None,
                     days: float | None, hours_per_day: float | None) -> float | None:
    """PURE. What a FULL period bills at the employee's rate."""
    u = (unit or "Monthly").title()
    if u in ("Monthly", "Yearly"):
        return monthly_cost if monthly_cost is not None else rate
    if rate is None or not days:
        return None
    if u == "Daily":
        return rate * days
    if u == "Hourly":
        return rate * (hours_per_day or 8) * days
    return monthly_cost if monthly_cost is not None else rate


def payment_columns(total: float, cash: float, tds: float, paid: bool) -> dict:
    """PURE. Payment Status, Diff and Amount Received."""
    received = round(cash + tds, 2)
    return {
        "payment_status": RECEIVED if paid else NOT_RECEIVED,
        "received_amount": round(cash, 2),
        "tds_amount": round(tds, 2),
        "amount_received": received,
        "diff": round(total - received, 2),
    }


def day_columns(inv: dict, line: dict | None, summary: dict | None) -> dict:
    """PURE. The day columns of one invoice from the frozen line + summary.

    `inv` carries sub_total, per_day_rate, per_day_days, split_no, split_qty."""
    out = {k: None for k in ("expected_revenue", "no_of_days", "rate_per_day", "week_off", "holiday",
                              "leave", "extra_days", "billed_days", "billing_unit")}
    if not line and not summary:
        return out
    line, summary = line or {}, summary or {}
    unit = str(line.get("billing_unit") or "Monthly")
    rate = _f(line.get("rate_per_unit"))
    monthly_cost = _f(line.get("monthly_cost"))
    denom = _f(line.get("working_days_in_period"))
    per_day = _f(inv.get("per_day_rate")) or _f(line.get("per_day_charge"))
    amount = _f(inv.get("sub_total")) or 0.0
    calendar_days = _f(summary.get("total_days")) or denom
    out.update({
        "billing_unit": unit,
        "expected_revenue": _r2(expected_revenue(unit, rate, monthly_cost, denom,
                                                 _f(line.get("hours_per_full_day")))),
        "no_of_days": calendar_days,
        "rate_per_day": _r2(per_day),
        "week_off": _f(summary.get("total_week_off")),
        "holiday": _f(summary.get("holidays")),
        "leave": _f(summary.get("total_loss_of_pay_days", line.get("loss_of_pay_days"))),
        "extra_days": _f(summary.get("comp_off_billed", line.get("comp_off_billable_qty"))),
    })
    split = inv.get("split_no") is not None
    billed = None
    if inv.get("per_day_days") is not None and not split:
        billed = _f(inv.get("per_day_days"))
    elif split and unit in ("Daily", "Hourly") and inv.get("split_qty") is not None:
        billed = _f(inv.get("split_qty"))
        if unit == "Hourly" and billed is not None:
            billed = round(billed / (_f(line.get("hours_per_full_day")) or 8), 2)
    elif not split and line.get("billed_days") is not None:
        billed = _f(line.get("billed_days"))
    elif not split and unit == "Daily":
        billed = _f(line.get("total_billed_qty"))
    elif not split and unit == "Hourly":
        billed = _f(summary.get("total_billable_days"))
    if billed is None:
        billed = snap_days(amount, per_day)
        if billed is None and not split and denom:
            billed = denom
    out["billed_days"] = billed
    return out


def _scope(db: Session, customer_id, project_id, branch_id):
    from services.revenue_report import scope_projects
    return scope_projects(db, customer_id, project_id, branch_id)


def invoice_tracker(db: Session, month_raw: str | None = None, period_raw: str | None = None,
                    customer_id: int | None = None, project_id: int | None = None,
                    branch_id: int | None = None, today: date | None = None) -> dict:
    """The tracker rows of the Revenue page's period + scope, grouped by customer."""
    from services.revenue_report import (
        INVOICE_CUSTOMER_ID, Period, _invoice_filters, work_window_clause,
    )

    today = today or date.today()
    period = Period.parse(period_raw, month_raw, today)
    scoped = _scope(db, customer_id, project_id, branch_id)
    rows = db.execute(
        select(
            Invoice.id, Invoice.invoice_number, Invoice.invoice_date,
            Invoice.sub_total, Invoice.tax_amount, Invoice.grand_total,
            Invoice.paid_amount, Invoice.tds_deducted, Invoice.payment_status,
            Invoice.per_day_rate, Invoice.per_day_days, Invoice.split_no, Invoice.split_qty,
            Invoice.split_start, Invoice.split_end,
            Customer.id, Customer.name, Project.name,
            Timesheet.id, Timesheet.year, Timesheet.month,
            Timesheet.period_start_date, Timesheet.period_end_date, Timesheet.approved_figures,
            Employee.first_name, Employee.last_name, Employee.employee_code,
            Invoice.currency, Invoice.exchange_rate,
        )
        .join(Project, Project.id == Invoice.project_id)
        .outerjoin(PurchaseOrder, PurchaseOrder.id == Invoice.po_id)
        .join(Customer, Customer.id == INVOICE_CUSTOMER_ID)
        .outerjoin(Timesheet, Timesheet.id == Invoice.timesheet_id)
        .outerjoin(Employee, Employee.id == Timesheet.employee_id)
        .where(work_window_clause(period.start, period.end), *_invoice_filters(customer_id, scoped))
    ).all()

    ids = [r[0] for r in rows]
    last_paid: dict[int, date] = {}
    first_line: dict[int, str] = {}
    if ids:
        for inv_id, d in db.execute(
            select(InvoicePayment.invoice_id, func.max(InvoicePayment.payment_date))
            .where(InvoicePayment.invoice_id.in_(ids)).group_by(InvoicePayment.invoice_id)
        ).all():
            last_paid[inv_id] = d
        manual = [r[0] for r in rows if r[18] is None]
        if manual:
            for inv_id, desc in db.execute(
                select(InvoiceLine.invoice_id, InvoiceLine.description)
                .where(InvoiceLine.invoice_id.in_(manual)).order_by(InvoiceLine.id)
            ).all():
                first_line.setdefault(inv_id, desc)

    live_budget = LIVE_FALLBACK_MAX
    out: list[dict] = []
    for r in rows:
        (inv_id, number, inv_date, sub, tax, grand, cash, tds, status, pdr, pdd, split_no, split_qty,
         split_start, split_end, cust_id, cust, project, ts_id, ts_year, ts_month, p_start, p_end,
         figures, first, last, code, cur_code, cur_rate) = r
        # 18 Dec 2026 — the Revenue page is in rupees: a dollar invoice is read at
        # its own exchange rate (rate / expected revenue / amounts / money in).
        from services import currency as _cur
        fx = float(_cur.factor(cur_code, cur_rate))
        if fx != 1.0:
            sub, tax, grand, cash, tds = (None if v is None else float(v) * fx for v in (sub, tax, grand, cash, tds))
            pdr = None if pdr is None else float(pdr) * fx
        line = summary = None
        figures = figures or {}
        items = figures.get("line_items") if isinstance(figures, dict) else None
        if items:
            line = items[0]
            summary = figures.get("summary") or {}
        elif ts_id is not None and live_budget > 0:
            live_budget -= 1
            line, summary = _live_figures(db, ts_id)
        inv = {"sub_total": _f(sub), "per_day_rate": pdr, "per_day_days": pdd,
               "split_no": split_no, "split_qty": split_qty}
        if fx != 1.0 and line:
            line = {**line, **{k: (float(line[k]) * fx) for k in
                               ("rate_per_unit", "per_day_charge", "monthly_cost", "billing_rate", "rate", "amount")
                               if isinstance(line.get(k), (int, float)) or (isinstance(line.get(k), str) and line.get(k).replace(".", "", 1).isdigit())}}
        days = day_columns(inv, line, summary)
        if split_no is not None and split_start and split_end:
            days["no_of_days"] = float((split_end - split_start).days + 1)
        name = " ".join(p for p in (first, last) if p) or None
        year, month = (ts_year, ts_month) if ts_year else (inv_date.year, inv_date.month) if inv_date else (None, None)
        paid = getattr(status, "value", status) == PaymentStatus.PAID.value
        total = _f(grand) or 0.0
        row = {
            "invoice_id": inv_id,
            "timesheet_id": ts_id,
            "customer_id": cust_id,
            "customer": cust,
            "project": project,
            "resource": name or first_line.get(inv_id) or project or "—",
            "employee_code": code,
            "billing_month": f"{year}-{int(month):02d}" if year and month else None,
            "billing_month_label": month_label(year, month),
            "period_label": (window_label(split_start, split_end, year, month) if split_start
                             else window_label(p_start, p_end, year, month)),
            "part": split_no,
            **{k: v for k, v in days.items()},
            "amount": _r2(_f(sub)) or 0.0,
            "gst": _r2(_f(tax)) or 0.0,
            "total_amount": round(total, 2),
            "invoice_number": number,
            "invoice_date": inv_date.isoformat() if inv_date else None,
            "received_date": last_paid[inv_id].isoformat() if last_paid.get(inv_id) else None,
            **payment_columns(total, _f(cash) or 0.0, _f(tds) or 0.0, paid),
        }
        if ts_id is None:
            row["manual"] = True
        if fx != 1.0:
            row["currency"] = cur_code
            row["exchange_rate"] = fx
        out.append(row)

    out.sort(key=lambda x: ((x["customer"] or "").lower(), x["billing_month"] or "",
                            (x["resource"] or "").lower(), x["invoice_number"] or ""))
    groups: list[dict] = []
    for row in out:
        if not groups or groups[-1]["customer_id"] != row["customer_id"]:
            groups.append({"customer_id": row["customer_id"], "customer": row["customer"], "rows": []})
        groups[-1]["rows"].append(row)
    for g in groups:
        g["totals"] = totals(g["rows"])
    return {
        "period": period.kind,
        "period_key": period.key,
        "label": period.label,
        "period_start": period.start.isoformat(),
        "period_end": period.end.isoformat(),
        "columns": [{"key": k, "label": label} for k, label in COLUMNS],
        "groups": groups,
        "totals": totals(out),
        "count": len(out),
    }


def totals(rows: list[dict]) -> dict:
    """PURE. Sums of the money columns + counts by payment status."""
    t = {k: round(sum((r.get(k) or 0.0) for r in rows), 2) for k in TOTAL_KEYS}
    t["invoices"] = len(rows)
    t["received"] = sum(1 for r in rows if r.get("payment_status") == RECEIVED)
    t["not_received"] = len(rows) - t["received"]
    return t


def _live_figures(db: Session, ts_id: int):
    """A sheet approved before the 0075 freeze: read its figures live (savepointed)."""
    try:
        with db.begin_nested():
            from models import TimesheetEntry
            from services.timesheets import timesheet_invoice_preview, timesheet_summary
            ts = db.get(Timesheet, ts_id)
            if ts is None:
                return None, None
            entries = db.execute(
                select(TimesheetEntry).where(TimesheetEntry.timesheet_id == ts_id)
                .order_by(TimesheetEntry.entry_date)
            ).scalars().all()
            prev = timesheet_invoice_preview(db, ts, entries)
            items = prev.get("line_items") or []
            return (items[0] if items else None), timesheet_summary(db, ts, entries)
    except Exception:
        return None, None
