"""Pydantic schemas for the Finance module (purchase orders, invoices, payments, TDS)."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, Field

from models import POType


class AddressSnapshotIn(BaseModel):
    """Editable billing/delivery address captured on the New PO form."""

    address_line_1: str | None = Field(default=None, max_length=512)
    address_line_2: str | None = Field(default=None, max_length=512)
    city: str | None = Field(default=None, max_length=128)
    state: str | None = Field(default=None, max_length=128)
    pincode: str | None = Field(default=None, max_length=32)
    country: str | None = Field(default=None, max_length=128)


class EmployeeShareIn(BaseModel):
    """0173 — one employee's share of a PO divided between people (before GST)."""
    employee_id: int
    amount: Decimal = Field(gt=0)


class PurchaseOrderCreate(BaseModel):
    po_number: str | None = Field(default=None, max_length=64)
    customer_id: int
    billing_branch_id: int | None = None
    delivery_branch_id: int | None = None
    received_date: date | None = None
    start_date: date | None = None
    end_date: date | None = None
    contact_person_id: int | None = None
    employee_id: int | None = None
    po_type: POType = POType.OPEN
    payment_terms: str | None = None
    terms_conditions: str | None = None
    tax_slab: Decimal | None = Field(default=None, ge=0, le=100)
    inter_state: bool = False
    total_value: Decimal = Field(gt=0)
    billing_address: AddressSnapshotIn | None = None
    delivery_address: AddressSnapshotIn | None = None
    #: 0173 — "INR" | "USD".
    currency: str | None = Field(default=None, max_length=8)
    #: 24 Dec 2026: GST 0 % on an Indian customer's PO is refused unless this says it is a
    #: supply to an SEZ unit under LUT (services.zero_rated). Not stored; logged on the PO.
    sez_supply: bool = False
    #: 0173 — the PO divided between employees (empty / null = not divided).
    employee_shares: list[EmployeeShareIn] | None = None


class PurchaseOrderUpdate(BaseModel):
    po_number: str | None = Field(default=None, max_length=64)
    # Changeable only while the PO has no invoices and no project allocations
    # (the endpoint enforces it) — fixes a wrong pick on the New PO form.
    customer_id: int | None = None
    billing_branch_id: int | None = None
    delivery_branch_id: int | None = None
    received_date: date | None = None
    start_date: date | None = None
    end_date: date | None = None
    contact_person_id: int | None = None
    employee_id: int | None = None
    po_type: POType | None = None
    payment_terms: str | None = None
    terms_conditions: str | None = None
    tax_slab: Decimal | None = Field(default=None, ge=0, le=100)
    inter_state: bool | None = None
    total_value: Decimal | None = Field(default=None, gt=0)
    billing_address: AddressSnapshotIn | None = None
    delivery_address: AddressSnapshotIn | None = None
    currency: str | None = Field(default=None, max_length=8)
    #: 24 Dec 2026: GST 0 % on an Indian customer's PO is refused unless this says it is a
    #: supply to an SEZ unit under LUT (services.zero_rated). Not stored; logged on the PO.
    sez_supply: bool = False
    #: A list REPLACES the shares; [] = not divided; omitted = unchanged.
    employee_shares: list[EmployeeShareIn] | None = None


class PurchaseOrderRenewIn(BaseModel):
    """Raise the next PO in a series from an expiring one.

    ``po_number`` is required and has no default: a purchase order number comes
    from the customer, so generating one here would invent a reference that
    does not exist on their side. Everything else defaults to the old PO's
    terms and can be overridden per field.

    Money never carries over. ``total_value`` is the new order's own value —
    the old PO keeps its consumed and balance figures so its invoices still
    reconcile.
    """

    po_number: str = Field(min_length=1, max_length=64)
    total_value: Decimal = Field(gt=0)
    start_date: date | None = None
    end_date: date | None = None
    received_date: date | None = None
    #: Omit to inherit from the PO being renewed.
    billing_branch_id: int | None = None
    delivery_branch_id: int | None = None
    contact_person_id: int | None = None
    po_type: POType | None = None
    payment_terms: str | None = None
    terms_conditions: str | None = None
    tax_slab: Decimal | None = Field(default=None, ge=0, le=100)
    inter_state: bool | None = None


class AllocationIn(BaseModel):
    project_id: int
    allocated_amount: Decimal = Field(gt=0)
    hsn_sac: str | None = Field(default=None, max_length=16)
    #: Contact person for THIS allocation (moved off the PO header, 26 Aug 2026).
    contact_person_id: int | None = None


class AllocationHsnUpdate(BaseModel):
    hsn_sac: str | None = Field(default=None, max_length=16)


class ProjectCreatePOIn(BaseModel):
    """PO creation from a project — full form minus customer/branch/contact,
    which derive from the project. Regular PO is the house default."""

    total_value: Decimal = Field(gt=0)
    tax_slab: Decimal | None = Field(default=None, ge=0, le=100)
    inter_state: bool = False
    #: 24 Dec 2026: GST 0 % on an Indian customer's PO is refused unless this says it is a
    #: supply to an SEZ unit under LUT (services.zero_rated). Not stored; logged on the PO.
    sez_supply: bool = False
    po_type: POType = POType.REGULAR
    received_date: date | None = None
    start_date: date | None = None
    end_date: date | None = None
    payment_terms: str | None = None


class InvoiceLineIn(BaseModel):
    """Invoice line item: amount is always computed server-side as qty x rate."""

    description: str = Field(min_length=1, max_length=512)
    qty: Decimal = Field(gt=0)
    rate: Decimal = Field(ge=0)


class InvoiceCreate(BaseModel):
    invoice_number: str | None = Field(default=None, max_length=64)
    po_id: int | None = None
    project_id: int
    invoice_date: date
    due_date: date | None = None
    # Either give an explicit sub_total, or provide lines (sub_total is then
    # derived as the sum of the computed line amounts).
    sub_total: Decimal | None = Field(default=None, gt=0)
    tax_amount: Decimal | None = Field(default=None, ge=0)
    inter_state: bool = False
    lines: list[InvoiceLineIn] | None = None
    #: Round the grand total to the rupee (30 Nov 2026).
    round_off: bool = False
    #: 0173 — rupees per 1 unit on a dollar PO's invoice (required there).
    exchange_rate: Decimal | None = Field(default=None, gt=0)


class InvoiceUpdate(BaseModel):
    #: Editable since 11 Sep 2026 (user request) — must stay unique.
    invoice_number: str | None = Field(default=None, min_length=1, max_length=64)
    invoice_date: date | None = None
    due_date: date | None = None
    # Per-invoice GST buyer state override: exactly 2 digits, or blank/null to clear.
    buyer_state_code: str | None = None
    #: Column choice on a PROFORMA only (Finance may correct it before converting).
    invoice_format: dict[str, bool] | None = None
    #: Round the grand total to the rupee — PROFORMA only (5 Oct 2026).
    round_off: bool | None = None


class ConvertProformaIn(BaseModel):
    """Body for POST /invoices/{id}/convert — Finance generates the original."""
    #: Blank = the next INV-YYYY-NNN. Must be unique.
    invoice_number: str | None = Field(default=None, max_length=64)
    #: Blank = keep the Proforma's date.
    invoice_date: date | None = None
    #: Round off to the nearest rupee (5 Oct 2026). None = keep the Proforma's choice.
    round_off: bool | None = None
    #: 0173 — rupees per 1 unit when the PO is in dollars (required then).
    exchange_rate: Decimal | None = Field(default=None, gt=0)


class PaymentIn(BaseModel):
    payment_date: date
    amount: Decimal = Field(gt=0)
    payment_mode: str | None = Field(default=None, max_length=64)
    reference_number: str | None = Field(default=None, max_length=128)
    notes: str | None = None
    # Optional payment-proof URL (from POST /api/invoices/{id}/payments/upload).
    attachment_url: str | None = Field(default=None, max_length=512)
    #: 2 Nov 2026 — optional link to Received Amount (services/invoice_payments):
    #: take the money from a received amount on account …
    receipt_id: int | None = None
    #: … or also save this payment as a new received amount mapped to the invoice.
    add_to_received: bool = False


class PaymentReverseIn(BaseModel):
    """Undo one payment (2 Nov 2026). `remove_receipt` also deletes the received
    amount it came from when nothing else is left on it."""
    reason: str = Field(min_length=1, max_length=1000)
    remove_receipt: bool = False


class TdsCreateIn(BaseModel):
    tds_amount: Decimal | None = Field(default=None, gt=0)
    #: Percent the customer deducted (16 Oct 2026) — wins over tds_amount.
    tds_rate: Decimal | None = Field(default=None, gt=0, le=30)
    #: "taxable" (before GST, default) | "total" | "received" (30 Nov 2026).
    tds_base: str | None = Field(default=None, max_length=16)
    #: With tds_base "received": what the customer paid for this invoice.
    received_amount: Decimal | None = Field(default=None, gt=0)
    section: str | None = Field(default=None, max_length=16)


class TdsPaymentIn(BaseModel):
    amount: Decimal = Field(gt=0)
    # All optional so legacy {"amount": ...}-only bodies keep working.
    payment_date: date | None = None  # defaults to today server-side
    transaction_id: str | None = Field(default=None, max_length=64)
    attachment_url: str | None = Field(default=None, max_length=512)
    notes: str | None = Field(default=None, max_length=255)


# ---------------------------------------------------------------- credit notes

class CreditNoteLineIn(BaseModel):
    """Credit note line item: line_total is always computed server-side as
    qty * unit_price * (1 + gst_percent/100), rounded half-up to 2 dp."""

    item: str = Field(min_length=1, max_length=255)
    hsn_sac: str | None = Field(default=None, max_length=16)
    description: str | None = Field(default=None, max_length=512)
    qty: Decimal = Field(gt=0)
    unit_price: Decimal = Field(ge=0)
    gst_percent: Decimal = Field(default=Decimal("0"), ge=0, le=100)


class CreditNoteCreate(BaseModel):
    invoice_id: int
    credit_type: str = Field(max_length=24)  # Full | Partial | Adjustment
    credit_date: date | None = None  # defaults to today server-side
    reason: str | None = None
    lines: list[CreditNoteLineIn] = Field(min_length=1)


class CreditNoteSettleIn(BaseModel):
    settled_against: str = Field(max_length=24)  # Refund | Adjust_Balance
