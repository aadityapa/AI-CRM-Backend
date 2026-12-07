"""One tax invoice raised by hand, with no timesheet behind it (30 Nov 2026).

Used by Invoices ▸ New invoice and by a PO billing-plan row ("Raise invoice")
— SOW / fixed-price customers such as Brakes India bill straight against the
PO. The rules:

* The invoice NUMBER is typed by Finance at generation (`require_number`);
  it may exist only once (`ensure_unique_invoice_number`).
* Every invoice carries at least one LINE (description · qty · rate) — the
  printed invoice shows what the money is for. The sub-total is the sum of
  the lines; GST follows the billing branch / PO (`karnex_gst_tax_and_grand`).
* The PO is drawn by the value BEFORE GST, through `consume_po_for_invoice`
  (the one PO-drawdown). An expired PO is refused unless Settings ▸ Billing ▸
  "Allow billing an expired PO" is on; its balance must always cover it.
* The due date, when not typed, is the invoice date + the branch / PO credit
  days (`proforma.invoice_credit_days`).
* The address of the day is frozen on the invoice (0143).

No commit — the caller commits.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from fastapi import HTTPException
from sqlalchemy.orm import Session

from models import Invoice, InvoiceLine, PaymentStatus, PurchaseOrder
from models.finance import POStatus

MAX_LINES = 50


@dataclass(frozen=True)
class LineIn:
    description: str
    qty: Decimal
    rate: Decimal


def clean_lines(raw) -> list[LineIn]:
    """PURE — [{description, qty, rate}] → LineIn list; 400 with the reason."""
    out: list[LineIn] = []
    for i, item in enumerate(raw or [], start=1):
        get = item.get if isinstance(item, dict) else (lambda k, _o=item: getattr(_o, k, None))
        desc = " ".join(str(get("description") or "").split())
        if not desc:
            raise HTTPException(status_code=400, detail=f"Line {i}: write what this line is for")
        if len(desc) > 512:
            raise HTTPException(status_code=400, detail=f"Line {i}: the description is too long")
        try:
            qty = Decimal(str(get("qty") if get("qty") not in (None, "") else 1))
            rate = Decimal(str(get("rate")))
        except Exception:
            raise HTTPException(status_code=400, detail=f"Line {i}: quantity and rate must be numbers")
        if qty <= 0:
            raise HTTPException(status_code=400, detail=f"Line {i}: quantity must be more than 0")
        if rate < 0:
            raise HTTPException(status_code=400, detail=f"Line {i}: the rate cannot be negative")
        out.append(LineIn(desc, qty, rate))
    if len(out) > MAX_LINES:
        raise HTTPException(status_code=400, detail=f"At most {MAX_LINES} lines on one invoice")
    return out


def line_amount(line: LineIn) -> Decimal:
    return (line.qty * line.rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def default_description() -> str:
    try:
        from services.org_settings import setting
        return setting("invoice.service_description") or "Contract Staffing Service"
    except Exception:
        return "Contract Staffing Service"


def check_po_for_invoice(po: PurchaseOrder | None, invoice_date: date | None = None) -> None:
    """The PO may be billed: not cancelled / exhausted by status, not expired
    (unless the admin allows it). The balance is checked against the amount."""
    if po is None:
        return
    status = getattr(po.status, "value", po.status)
    if status == POStatus.CANCELLED.value:
        raise HTTPException(status_code=400, detail=f"PO {po.po_number} is cancelled")
    if status != POStatus.ACTIVE.value:
        raise HTTPException(status_code=400, detail=f"PO {po.po_number} is not active")
    try:
        from services.org_settings import split_po_rules
        allow_expired = bool(split_po_rules().get("allow_expired_po"))
    except Exception:
        allow_expired = False
    today = date.today()
    if po.end_date is not None and today > po.end_date and not allow_expired:
        raise HTTPException(status_code=400, detail=(
            f"PO {po.po_number} expired on {po.end_date.strftime('%d %b %Y')}. Billing an expired PO "
            "is switched off — Settings ▸ Organisation ▸ Billing, or use the renewed PO."))


def create_manual_invoice(db: Session, *, project_id: int, po: PurchaseOrder | None,
                          invoice_number: str | None, invoice_date: date,
                          due_date: date | None = None, lines: list[LineIn] | None = None,
                          sub_total: Decimal | None = None, user_id: int | None = None,
                          round_off: bool = False, require_number: bool = True,
                          exchange_rate=None) -> Invoice:
    from services.crm_common import next_sequence_number
    from services.finance import (
        apply_round_off, consume_po_for_invoice, ensure_po_covers, ensure_unique_invoice_number,
        get_project_or_404, karnex_gst_tax_and_grand, po_draw_amount,
    )
    from services.invoice_parties import freeze as freeze_parties
    from services.proforma import invoice_credit_days

    get_project_or_404(db, project_id)
    if invoice_date is None:
        raise HTTPException(status_code=400, detail="Pick the invoice date")
    check_po_for_invoice(po, invoice_date)

    number = (invoice_number or "").strip()
    if not number:
        if require_number:
            raise HTTPException(status_code=400, detail="Type the invoice number")
        number = next_sequence_number(db, Invoice, Invoice.invoice_number, "INV")
    number = ensure_unique_invoice_number(db, number)

    rows = list(lines or [])
    if not rows:
        if sub_total is None or Decimal(str(sub_total)) <= 0:
            raise HTTPException(status_code=400, detail="Add at least one line with an amount")
        rows = [LineIn(default_description(), Decimal("1"), Decimal(str(sub_total)))]

    line_rows: list[InvoiceLine] = []
    total = Decimal("0")
    for i, line in enumerate(rows, start=1):
        amount = line_amount(line)
        total += amount
        line_rows.append(InvoiceLine(s_no=i, description=line.description, qty=line.qty,
                                     rate=line.rate, amount=amount))
    if total <= 0:
        raise HTTPException(status_code=400, detail="The invoice amount must be more than 0")
    # 0173 — a dollar PO's invoice needs the rupee rate, checked before any write.
    from services import currency as _cur
    rate = _cur.clean_rate(exchange_rate)
    if po is not None and _cur.is_foreign(po) and rate is None:
        _cur.require_rate(po)   # a PO has no rate: names the currency and refuses

    tax_amount, grand_total, _gst = karnex_gst_tax_and_grand(
        db, po=po, project_id=project_id, lines=line_rows, sub_total=total)
    ensure_po_covers(po, po_draw_amount(total))

    if due_date is None:
        days, _src = invoice_credit_days(db, project_id, po)
        due_date = invoice_date + timedelta(days=days)
    if due_date < invoice_date:
        raise HTTPException(status_code=400, detail="The due date cannot be before the invoice date")

    invoice = Invoice(
        invoice_number=number, po_id=po.id if po is not None else None, project_id=project_id,
        invoice_date=invoice_date, due_date=due_date, sub_total=total, tax_amount=tax_amount,
        grand_total=grand_total, paid_amount=Decimal("0"), balance_amount=grand_total,
        payment_status=PaymentStatus.UNPAID, lines=line_rows,
    )
    db.add(invoice)
    db.flush()
    _cur.apply_rate(invoice, rate)
    if round_off:
        apply_round_off(invoice, True)
    freeze_parties(db, invoice)
    consume_po_for_invoice(db, invoice, po, user_id)
    return invoice
