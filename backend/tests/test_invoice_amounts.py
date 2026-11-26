"""24 Nov 2026 — invoice amounts on screen vs the invoice that was issued.

User ask (screenshot of three UNO MINDA invoices, differences ₹3.34 / ₹19.86 /
₹11.60): "admin can manually add the amount and correct it". Also pins the
cause: the invoice page recomputed the sub-total from qty × rate instead of the
stored line amounts.

Run:  cd backend && python -m pytest tests/test_invoice_amounts.py -q
"""
from __future__ import annotations

from decimal import Decimal

import pytest
from fastapi import HTTPException

from crm_deps import CurrentUser
from tests.test_customer_receipts import FIN, _open_invoice, db  # noqa: F401 — fixture + helpers

ADMIN = CurrentUser(id=2, username="admin", full_name="Admin", roles={"Admin"})


def _with_line(db, number, amount, qty, rate, gst):  # noqa: F811
    from models import InvoiceLine
    _cust, inv = _open_invoice(db, number, amount, gst)
    db.add(InvoiceLine(invoice_id=inv.id, s_no=1, description="Contract Staffing Service A - Sep 2026",
                       qty=qty, rate=rate, amount=amount))
    db.commit()
    db.refresh(inv)
    return inv


def test_the_page_uses_the_stored_line_amounts_not_qty_times_rate():
    from services.finance import compute_karnex_gst, _items_from_lines
    from types import SimpleNamespace

    # 30 of 31 days at ₹2,82,500: qty 0.9677 × rate ≠ the amount billed (days × per-day).
    line = SimpleNamespace(qty=Decimal("0.9677"), rate=Decimal("282500.00"), amount=Decimal("273387.10"))
    items = _items_from_lines([line])
    assert items[0]["amount_override"] == 273387.10
    gst = compute_karnex_gst(items=items, subtotal=273387.10, state_code_override="27",
                             buyer={"state_code": "27"})
    assert round(gst["subtotal"], 2) == 273387.10      # qty × rate would give 273,375.25


def test_pure_rules():
    from services.invoice_amounts import figures, gst_parts, problems, spread_on_lines

    assert gst_parts("273337", intra=True)["total_gst"] == Decimal("49200.66")
    f = figures("273337", "24600.33", "24600.33", "0", None)
    assert f["grand_total"] == Decimal("322537.66") and problems(f) is None
    assert "not 18 %" in problems(figures("273337", "1000", "1000", "0", None))
    assert "not both" in problems(figures("100", "9", "9", "18", None))
    assert "typing slip" in problems(figures("100000", "9000", "9000", "0", "500"))
    assert spread_on_lines([Decimal("100"), Decimal("50")], Decimal("147")) == [Decimal("100"), Decimal("47")]
    out = spread_on_lines([Decimal("100"), Decimal("10")], Decimal("55"))
    assert sum(out) == Decimal("55") and min(out) >= 0


def test_admin_corrects_the_amounts_and_can_undo(db):  # noqa: F811
    from routers.crm.finance import AmountsIn, AmountsUndoIn, correct_invoice_amounts, undo_invoice_amounts
    from models.finance import InvoiceRevision
    from services import tax_invoice as ti

    inv = _with_line(db, "KRNX26-27-06-MI", Decimal("273339.83"), Decimal("1"), Decimal("273339.83"),
                     Decimal("49201.17"))
    body = AmountsIn(sub_total=Decimal("273337"), cgst=Decimal("24600.33"), sgst=Decimal("24600.33"),
                     reason="Match the invoice issued to UNO MINDA")
    res = correct_invoice_amounts(inv.id, body, request=None, db=db, user=ADMIN)
    db.refresh(inv)
    assert float(inv.sub_total) == 273337 and float(inv.tax_amount) == 49200.66
    assert float(inv.grand_total) == 322537.66 and float(inv.balance_amount) == 322537.66
    assert float(inv.lines[0].amount) == 273337              # the table adds up to the sub-total
    d = res["data"]
    assert d["gst"]["grand_total"] == 322537.66 and d["gst"]["manual"] is True
    assert d["amount_correction"]["reason"].startswith("Match") and d["can_correct_amounts"] is True
    assert "322,537.66" in res["message"]
    # Every printed copy shows the typed figures.
    t = ti.compute_totals(ti.map_crm_invoice_to_tax_invoice(db, inv))
    assert round(t.total, 2) == 322537.66 and round(t.total_gst, 2) == 49200.66
    assert db.query(InvoiceRevision).filter_by(invoice_id=inv.id, status="Approved").count() == 1

    undo_invoice_amounts(inv.id, AmountsUndoIn(reason="Wrong invoice corrected"), request=None, db=db, user=ADMIN)
    db.refresh(inv)
    assert inv.amount_override is None
    assert float(inv.grand_total) == 322541.00 and float(inv.lines[0].amount) == 273339.83


def test_only_admin_or_ceo_may_correct_and_bad_figures_are_refused(db):  # noqa: F811
    import inspect
    from routers.crm import finance
    from routers.crm.finance import AmountsIn, correct_invoice_amounts

    src = inspect.getsource(finance.correct_invoice_amounts)
    assert "Depends(role_required())" in src
    inv = _with_line(db, "KRNX-A2", Decimal("100000"), Decimal("1"), Decimal("100000"), Decimal("18000"))
    with pytest.raises(HTTPException) as err:
        correct_invoice_amounts(inv.id, AmountsIn(sub_total=Decimal("100000"), cgst=Decimal("100"),
                                                  sgst=Decimal("100"), reason="Match the issued invoice"),
                                request=None, db=db, user=ADMIN)
    assert err.value.status_code == 400 and "18 %" in err.value.detail
    with pytest.raises(HTTPException) as err:
        correct_invoice_amounts(inv.id, AmountsIn(sub_total=Decimal("100000"), igst=Decimal("18000"),
                                                  reason="short"), request=None, db=db, user=ADMIN)
    assert err.value.status_code == 400


def test_every_download_is_named_after_the_employee(db):  # noqa: F811
    """24 Nov 2026: "Tax Invoice (PDF)" saved `TaxInvoice_<no>.pdf` while Word saved
    `<Employee>_<no>.docx` — the invoice payload now carries the one name."""
    from routers.crm.finance import download_names
    from services import tax_invoice as ti
    from services.tax_invoice_docx import docx_filename

    inv = _with_line(db, "KRSW26-27-158-VS", Decimal("171817.92"), Decimal("144"), Decimal("1193.18"),
                     Decimal("30927.23"))
    inv.lines[0].description = "Contract Staffing Service Souhan C H - Oct 2026"
    db.commit()
    names = download_names(inv, "Someone Else")
    assert names["file_stem"] == "Souhan_C_H_KRSW26-27-158-VS"
    assert names["einvoice_file_stem"] == "EInvoice_Souhan_C_H_KRSW26-27-158-VS"
    assert docx_filename(ti.map_crm_invoice_to_tax_invoice(db, inv)) == f"{names['file_stem']}.docx"
    inv.kind = "Proforma"
    assert download_names(inv)["file_stem"].startswith("Proforma_Souhan_C_H_")


def test_a_later_round_off_change_keeps_the_typed_amounts(db):  # noqa: F811
    from routers.crm.finance import AmountsIn, correct_invoice_amounts
    from services.finance import apply_round_off

    inv = _with_line(db, "KRNX-A3", Decimal("100000"), Decimal("1"), Decimal("100000"), Decimal("18000"))
    correct_invoice_amounts(inv.id, AmountsIn(sub_total=Decimal("100003"), igst=Decimal("18000.54"),
                                              round_off=Decimal("-0.54"), reason="Match the issued invoice"),
                            request=None, db=db, user=ADMIN)
    db.refresh(inv)
    assert float(inv.grand_total) == 118003.00
    apply_round_off(inv, False)
    assert float(inv.grand_total) == 118003.00 and float(inv.round_off) == -0.54
