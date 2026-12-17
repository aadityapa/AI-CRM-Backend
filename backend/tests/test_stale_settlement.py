"""A settlement left behind after its money was taken away is cleared (17 Dec 2026)."""
from decimal import Decimal
from types import SimpleNamespace

from services import tax


def _inv(**kw):
    base = dict(grand_total=Decimal("179360"), paid_amount=Decimal("0"), tds_deducted=Decimal("0"),
                settled_adjustment=Decimal("3040"), settled_reason="Bank charges", settled_by=10,
                settled_at="x", balance_amount=Decimal("176320"), payment_status="Unpaid")
    base.update(kw)
    return SimpleNamespace(**base)


def test_a_settlement_with_no_money_in_is_cleared():
    inv = _inv()
    tax.refresh_invoice_balance(inv)
    assert inv.settled_adjustment == 0 and inv.settled_reason is None
    assert inv.balance_amount == Decimal("179360.00") and inv.payment_status == "Unpaid"


def test_tds_booked_on_a_stale_settlement_leaves_invoice_total_less_tds():
    inv = _inv()
    tax.apply_tds_deduction(inv, Decimal("15200"))
    assert inv.balance_amount == Decimal("164160.00")


def test_a_settlement_that_closes_the_invoice_stays():
    inv = _inv(paid_amount=Decimal("176320"), balance_amount=Decimal("0"), payment_status="Paid")
    tax.refresh_invoice_balance(inv)
    assert inv.settled_adjustment == Decimal("3040") and inv.payment_status == "Paid"
