"""Invoice tracker on the Revenue page + its Excel sheet (24 Nov 2026).

Run:  cd backend && python -m pytest tests/test_revenue_invoice_tracker.py -q
"""
from __future__ import annotations

import inspect
from datetime import date
from io import BytesIO

from openpyxl import load_workbook

from tests.test_revenue_report import TODAY, _invoice, db, ledger  # noqa: F401
from models import Employee, InvoicePayment, PaymentStatus, Project, Timesheet, TimesheetStatus
from services import revenue_invoice_tracker as tr


# ------------------------------------------------------------------ pure

def test_day_columns_read_the_frozen_figures():
    line = {"billing_unit": "Monthly", "rate_per_unit": 260000, "monthly_cost": 260000,
            "working_days_in_period": 31, "per_day_charge": 8387.10, "billed_days": 30,
            "loss_of_pay_days": 1, "comp_off_billable_qty": 0}
    summary = {"total_days": 31, "total_week_off": 9, "holidays": 1, "total_loss_of_pay_days": 1,
               "comp_off_billed": 0}
    d = tr.day_columns({"sub_total": 251613.0}, line, summary)
    assert d["expected_revenue"] == 260000 and d["no_of_days"] == 31 and d["rate_per_day"] == 8387.10
    assert (d["week_off"], d["holiday"], d["leave"], d["extra_days"], d["billed_days"]) == (9, 1, 1, 0, 30)
    # A rounded per-day invoice (0148) wins over the engine's per-day figure.
    d = tr.day_columns({"sub_total": 69678.0, "per_day_rate": 3871, "per_day_days": 18}, line, summary)
    assert d["rate_per_day"] == 3871 and d["billed_days"] == 18
    # No billed days on the line: Amount ÷ Rate/day, snapped to a half day.
    line2 = {**line, "billed_days": None}
    assert tr.day_columns({"sub_total": 260000.0}, line2, summary)["billed_days"] == 31
    # Hourly: expected = rate × hours × days.
    hourly = {"billing_unit": "Hourly", "rate_per_unit": 1000, "working_days_in_period": 22,
              "hours_per_full_day": 9, "per_day_charge": 9000}
    assert tr.day_columns({"sub_total": 180000.0}, hourly, {"total_billable_days": 20})["expected_revenue"] == 198000
    # A manual invoice has no day columns.
    assert tr.day_columns({"sub_total": 1.0}, None, None)["billed_days"] is None


def test_payment_columns_and_labels():
    p = tr.payment_columns(118000, 100000, 10000, False)
    assert p == {"payment_status": "Not Received", "received_amount": 100000, "tds_amount": 10000,
                 "amount_received": 110000, "diff": 8000}
    assert tr.payment_columns(118000, 108000, 10000, True)["payment_status"] == "Received"
    assert tr.month_label(2026, 9) == "Sep 2026"
    assert tr.window_label(date(2026, 8, 21), date(2026, 9, 20), 2026, 9) == "21 Aug – 20 Sep 2026"
    assert tr.window_label(date(2026, 9, 1), date(2026, 9, 30), 2026, 9) is None
    assert tr.snap_days(126000, 8400) == 15


# ------------------------------------------------------------------ rows + Excel

def _tracker_ledger(ledger):
    emp = ledger.query(Employee).one()
    emp.last_name = "Rao"
    project = ledger.query(Project).filter_by(name="Cluster").one()
    sheet = Timesheet(project_id=project.id, employee_id=emp.id, month=9, year=2026,
                      status=TimesheetStatus.APPROVED, approved_figures={
                          "line_items": [{"billing_unit": "Monthly", "rate_per_unit": 300000,
                                          "monthly_cost": 300000, "working_days_in_period": 30,
                                          "per_day_charge": 10000, "billed_days": 29,
                                          "loss_of_pay_days": 1}],
                          "summary": {"total_days": 30, "total_week_off": 8, "holidays": 1,
                                      "total_loss_of_pay_days": 1, "comp_off_billed": 0},
                          "totals": {"sub_total": 290000}})
    ledger.add(sheet); ledger.flush()
    inv = _invoice(ledger, project, "INV-TS", date(2026, 10, 3), 290000, 52200)
    inv.timesheet_id = sheet.id
    inv.paid_amount = 313200; inv.tds_deducted = 29000; inv.balance_amount = 0
    inv.payment_status = PaymentStatus.PAID
    ledger.add(InvoicePayment(invoice_id=inv.id, payment_date=date(2026, 11, 2), amount=313200))
    ledger.commit()
    return inv


def test_tracker_rows_follow_the_page(ledger):
    _tracker_ledger(ledger)
    t = tr.invoice_tracker(ledger, "2026-09", today=TODAY)
    rows = [r for g in t["groups"] for r in g["rows"]]
    ts = next(r for r in rows if r["invoice_number"] == "INV-TS")
    assert ts["resource"] == "Dev Rao" and ts["billing_month_label"] == "Sep 2026"
    assert (ts["expected_revenue"], ts["no_of_days"], ts["rate_per_day"], ts["billed_days"]) == (300000, 30, 10000, 29)
    assert (ts["week_off"], ts["holiday"], ts["leave"]) == (8, 1, 1)
    assert (ts["amount"], ts["gst"], ts["total_amount"]) == (290000, 52200, 342200)
    assert ts["payment_status"] == "Received" and ts["received_date"] == "2026-11-02"
    assert (ts["received_amount"], ts["tds_amount"], ts["amount_received"], ts["diff"]) == (313200, 29000, 342200, 0)
    # Manual invoices of September are listed too (money columns only), one group per customer.
    assert {g["customer"] for g in t["groups"]} == {"HARMAN", "VISTEON"}
    manual = next(r for r in rows if r["invoice_number"] == "INV-1")
    assert manual["manual"] and manual["billed_days"] is None and manual["payment_status"] == "Not Received"
    assert t["totals"]["invoices"] == 3 and t["totals"]["received"] == 1
    assert t["totals"]["amount"] == 600000 + 200000 + 290000
    # Scope: one customer.
    harman = next(g["customer_id"] for g in t["groups"] if g["customer"] == "HARMAN")
    assert tr.invoice_tracker(ledger, "2026-09", customer_id=harman, today=TODAY)["count"] == 1


def test_tracker_sheet_has_finances_columns(ledger):
    from services.revenue_export import build_revenue_workbook, build_tracker_workbook
    from services.revenue_report import revenue_report
    _tracker_ledger(ledger)
    t = tr.invoice_tracker(ledger, "2026-09", today=TODAY)
    wb = load_workbook(BytesIO(build_tracker_workbook(t)))
    ws = wb["Invoice tracker"]
    header = [c.value for c in ws[2]]
    assert header[0] == "Resource Name" and header[-1] == "Amount Received" and len(header) == 21
    assert "GST @18%" in header and "Payment Status" in header and "Diff" in header
    values = [[c.value for c in row] for row in ws.iter_rows(min_row=3)]
    assert any(v[0] == "Dev Rao" and v[15] == "Received" for v in values)
    assert values[-1][0].startswith("Grand total (3 invoices")
    # The Excel pack opens on the tracker.
    pack = load_workbook(BytesIO(build_revenue_workbook(revenue_report(ledger, "2026-09", today=TODAY), None, t)))
    assert pack.sheetnames[0] == "Invoice tracker"


def test_route_is_the_pages_readers():
    from routers.crm import reports
    src = inspect.getsource(reports.revenue_invoice_tracker)
    assert "REVENUE_READ" in src and "build_tracker_workbook" in src
    assert "invoice_tracker(" in inspect.getsource(reports.revenue_export)
