"""Customer Ledger by invoice date — one line per tax invoice (27 Nov 2026).

Run:  cd backend && python -m pytest tests/test_customer_invoice_ledger.py -q
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from fastapi import HTTPException

from tests.test_branch_wise_finance import book  # noqa: F401 — the VISTEON book (3 invoices, 1 payment)
from models import Invoice, TdsRecord
from services import customer_invoice_ledger as svc

TODAY = date(2026, 10, 15)


def test_gst_split_follows_the_buyers_state_and_a_typed_override():
    assert svc.gst_split(18, True) == {"cgst": Decimal("9.00"), "sgst": Decimal("9.00"), "igst": Decimal("0"), "gst_type": "intra"}
    assert svc.gst_split(18, False)["igst"] == Decimal("18") and svc.gst_split(18, False)["gst_type"] == "inter"
    assert svc.gst_split(18, None)["gst_type"] == "unknown"
    ov = svc.gst_split(18, True, {"cgst": 0, "sgst": 0, "igst": 18})
    assert ov["gst_type"] == "inter" and ov["igst"] == Decimal("18")


def test_period_bounds_follow_the_indian_fy():
    assert svc.period_bounds("fy", date(2026, 11, 27)) == (date(2026, 4, 1), date(2027, 3, 31))
    assert svc.period_bounds("fy", date(2026, 2, 1)) == (date(2025, 4, 1), date(2026, 3, 31))
    assert svc.period_bounds("quarter", date(2026, 11, 27)) == (date(2026, 10, 1), date(2026, 12, 31))
    assert svc.period_bounds("quarter", date(2027, 2, 1)) == (date(2027, 1, 1), date(2027, 3, 31))
    assert svc.period_bounds("month", date(2026, 2, 10)) == (date(2026, 2, 1), date(2026, 2, 28))
    with pytest.raises(HTTPException):
        svc.period_bounds("week", date(2026, 1, 1))


def test_the_ledger_lines_tie_up(book):
    s = book[0]
    paid = s.query(Invoice).filter(Invoice.invoice_number == "INV-P").one()
    paid.paid_amount, paid.balance_amount = Decimal("40000"), Decimal("60000")
    paid.tax_amount, paid.grand_total, paid.buyer_state_code = Decimal("18000"), Decimal("118000"), "27"
    paid.balance_amount = Decimal("78000")
    s.add(TdsRecord(invoice_id=paid.id, tds_amount=Decimal("10000"), tds_paid=Decimal("4000"),
                    tds_balance=Decimal("6000"), tds_status="Partially_Paid", tds_rate=Decimal("10")))
    paid.tds_deducted = Decimal("10000"); paid.balance_amount = Decimal("68000")
    s.commit()

    f = svc.LedgerFilters(date_from=date(2026, 9, 1), date_to=date(2026, 9, 30))
    rep = svc.ledger(s, f, today=TODAY)
    assert rep["total"] == 3 and rep["opening"]["invoices"] == 0
    line = next(r for r in rep["rows"] if r["invoice_number"] == "INV-P")
    assert line["basic"] == 100000 and line["cgst"] == 9000 and line["sgst"] == 9000 and line["gst_type"] == "intra"
    assert line["received"] == 40000 and line["received_on"] == "2026-09-20"
    assert line["tds_deducted"] == 10000 and line["tds_received"] == 4000 and line["tds_pending"] == 6000
    assert line["balance"] == 68000 and line["status_key"] == "overdue" and line["days_late"] == 14
    assert line["branch"] == "Pune"
    t = rep["totals"]
    assert t["grand_total"] == 188000 and t["received"] == 40000 and t["balance"] == 138000
    assert rep["closing_balance"] == 138000

    # Opening balance: a window after the invoices carries what is still open.
    later = svc.ledger(s, svc.LedgerFilters(date_from=date(2026, 10, 1), date_to=date(2026, 10, 31)), today=TODAY)
    assert later["total"] == 0 and later["opening"]["balance"] == 138000 and later["closing_balance"] == 138000

    # Filters: branch 0 = no branch on record; TDS pending; search by number; GST type.
    assert [r["invoice_number"] for r in svc.ledger(s, svc.LedgerFilters(branch_id=0), today=TODAY)["rows"]] == ["INV-N"]
    assert [r["invoice_number"] for r in svc.ledger(s, svc.LedgerFilters(tds="pending"), today=TODAY)["rows"]] == ["INV-P"]
    assert svc.ledger(s, svc.LedgerFilters(search="inv-b"), today=TODAY)["total"] == 1
    assert svc.ledger(s, svc.LedgerFilters(gst_type="intra"), today=TODAY)["total"] == 1
    assert svc.ledger(s, svc.LedgerFilters(amount_min=Decimal("100000")), today=TODAY)["total"] == 1
    grouped = svc.ledger(s, svc.LedgerFilters(), today=TODAY, group_by="branch")
    assert [g["label"] for g in grouped["groups"]] == ["Pune", "Bengaluru", "No branch on record"]
    assert rep["options"]["branches"][-1] == {"id": 0, "name": "No branch on record"}
    csv_text = svc.to_csv(rep["rows"])
    assert csv_text.splitlines()[0].startswith("Invoice Date,Invoice No.,Employee")
    assert "Customer" not in csv_text.splitlines()[0] and "Days late" not in csv_text.splitlines()[0]
    assert len(svc.to_xlsx(svc.ledger(s, f, today=TODAY, export=True), "Customer Ledger — VISTEON")) > 2000


def test_the_approval_switch_counts_and_marks_the_export():
    """16 Dec 2026: approved / not approved / all, and an "all" export says which is which."""
    rows = [
        {"grand_total": 100.0, "balance": 0.0, "customer_approved": True, "approval_label": "Approved"},
        {"grand_total": 50.0, "balance": 50.0, "customer_approved": False, "approval_label": "Not approved"},
    ]
    s = svc.approval_summary(rows)
    assert s["all"] == {"invoices": 2, "grand_total": 150.0, "balance": 50.0}
    assert s["approved"]["invoices"] == 1 and s["not_approved"]["balance"] == 50.0
    assert svc.export_columns(True)[-1][0] == "approval_label"
    assert len(svc.export_columns()) == len(svc.COLUMNS)
    head = svc.to_csv([], approval_column=True).splitlines()[0]
    assert head.endswith("Customer approval")
    assert svc.APPROVAL_VIEWS[False].startswith("Invoices NOT")


def test_tds_closing_is_opening_plus_deducted_less_received():
    """17 Dec 2026 — TDS closing (pending from client) as Finance reads it."""
    from services.customer_invoice_ledger import opening_balance, tds_closing, totals
    def row(tds, got, status="paid_tds_pending"):
        return {"grand_total": 0, "balance": 0, "tds_deducted": tds, "tds_received": got,
                "tds_pending": tds - got, "status_key": status}
    op = opening_balance([row(1000, 400)])
    assert op["tds_pending"] == 600
    tc = tds_closing(op, totals([row(2000, 0), row(500, 500)]))
    assert tc == {"opening_pending": 600, "deducted": 2500, "received": 500, "closing_pending": 2600}
    assert tds_closing(op, totals([row(2000, 0)]), with_opening=False)["closing_pending"] == 2000



def test_a_dollar_invoice_is_counted_in_rupees():
    """18 Dec 2026 — the ledger is our books: USD 8,640 at 91.9857 = ₹7,94,756.45."""
    from datetime import date as _date
    from decimal import Decimal as _D
    from types import SimpleNamespace as NS
    from services import customer_invoice_ledger as L

    inv = NS(id=1, invoice_number="KRSW26-27-02-VF", proforma_number=None, invoice_date=_date(2026, 12, 16),
             due_date=None, project_id=1, po_id=1, sub_total=_D("8640"), tax_amount=_D("0"), grand_total=_D("8640"),
             round_off=None, paid_amount=_D("0"), balance_amount=_D("8640"), tds_deducted=_D("0"),
             settled_adjustment=_D("0"), amount_override=None, buyer_state_code=None, party_snapshot=None,
             returned_at=None, irn_number=None, customer_approved_at=None, kind="Tax", payment_status="Unpaid",
             currency="USD", exchange_rate=_D("91.9857"))
    names = {"customers": {}, "owners": {}, "owner_names": {}}
    row = L._line(inv, None, None, {}, names, {}, {}, _date(2026, 12, 18))
    assert row["grand_total"] == 794756.45 and row["basic"] == 794756.45 and row["balance"] == 794756.45
    assert row["foreign"] == {"currency": "USD", "rate": 91.9857, "grand_total": 8640.0, "balance": 8640.0}
    inv.currency, inv.exchange_rate = "INR", None
    row = L._line(inv, None, None, {}, names, {}, {}, _date(2026, 12, 18))
    assert row["grand_total"] == 8640.0 and row["foreign"] is None
