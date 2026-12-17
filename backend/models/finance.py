"""Finance: purchase orders, allocations, invoices, payments, TDS.

Note: GST/TDS *computation* logic lives in services/tax.py (separate,
decoupled module per Indian tax-compliance requirement). These are storage
models only.
"""
from __future__ import annotations

import enum

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import relationship

from models.base import Base, USERS_FK, pg_enum


class POType(str, enum.Enum):
    STANDARD = "Standard"   # legacy rows
    BLANKET = "Blanket"     # legacy rows
    OPEN = "Open PO"
    REGULAR = "Regular PO"


class POStatus(str, enum.Enum):
    ACTIVE = "Active"
    EXHAUSTED = "Exhausted"
    CANCELLED = "Cancelled"


class PaymentStatus(str, enum.Enum):
    UNPAID = "Unpaid"
    PARTIALLY_PAID = "Partially_Paid"
    PAID = "Paid"


class TdsStatus(str, enum.Enum):
    PENDING = "Pending"
    PARTIALLY_PAID = "Partially_Paid"
    PAID = "Paid"


class InvoiceKind(str, enum.Enum):
    """Proforma → Tax lifecycle (23 Sep 2026). A plain String column, not a
    pg_enum, so a new kind never needs an ALTER TYPE.

    PROFORMA — raised by the GM from an approved timesheet for Finance to
    review. Consumes NO PO balance, takes no payments, no TDS; printed as
    "PROFORMA INVOICE". Finance converts it (→ TAX) or returns it to the GM.
    TAX — the original tax invoice: the only kind that draws down a PO.
    """
    PROFORMA = "Proforma"
    TAX = "Tax"


class PurchaseOrder(Base):
    __tablename__ = "purchase_orders"
    id = sa.Column(sa.Integer, primary_key=True)
    po_number = sa.Column(sa.String(64), nullable=False, unique=True)
    customer_id = sa.Column(sa.Integer, sa.ForeignKey("customers.id"), nullable=False, index=True)
    billing_branch_id = sa.Column(sa.Integer, sa.ForeignKey("customer_branches.id"), nullable=True)
    delivery_branch_id = sa.Column(sa.Integer, sa.ForeignKey("customer_branches.id"), nullable=True)
    received_date = sa.Column(sa.Date, nullable=True)
    start_date = sa.Column(sa.Date, nullable=True)
    end_date = sa.Column(sa.Date, nullable=True)
    # List of {"name": str, "url": str, "kind": "image" | "file"} upload refs.
    attachments = sa.Column(JSONB, nullable=True)
    # Editable snapshots filled from branch on the New PO form; not FK'd to branch rows.
    billing_address_snapshot = sa.Column(JSONB, nullable=True)
    delivery_address_snapshot = sa.Column(JSONB, nullable=True)
    contact_person_id = sa.Column(sa.Integer, sa.ForeignKey("contact_persons.id"), nullable=True)
    # Which employee this PO funds (0085) — picked from the Employees master
    # on the New PO form. Nullable: not every PO is tied to one person.
    employee_id = sa.Column(sa.Integer, sa.ForeignKey("employees.id"), nullable=True, index=True)
    po_type = sa.Column(pg_enum(POType, "po_type"), nullable=False, server_default=POType.STANDARD.value)
    payment_terms = sa.Column(sa.Text, nullable=True)
    terms_conditions = sa.Column(sa.Text, nullable=True)
    tax_slab = sa.Column(sa.Numeric(5, 2), nullable=True)   # e.g. 18.00 (%)
    sgst = sa.Column(sa.Numeric(5, 2), nullable=True)
    cgst = sa.Column(sa.Numeric(5, 2), nullable=True)
    igst = sa.Column(sa.Numeric(5, 2), nullable=True)
    total_value = sa.Column(sa.Numeric(14, 2), nullable=False)
    consumed_value = sa.Column(sa.Numeric(14, 2), nullable=False, server_default="0")
    balance_value = sa.Column(sa.Numeric(14, 2), nullable=False, server_default="0")
    status = sa.Column(pg_enum(POStatus, "po_status"), nullable=False,
                       server_default=POStatus.ACTIVE.value, index=True)
    #: The PO this one was raised to replace. Set by POST /purchase-orders/{id}/renew.
    #: Deliberately does NOT change the old PO — it keeps its status and runs to
    #: its own end date, because invoices may still be in flight against it.
    renewed_from_po_id = sa.Column(sa.Integer, sa.ForeignKey("purchase_orders.id"),
                                   nullable=True, index=True)
    #: 0173 (4 Dec 2026) — the currency the PO is raised in: "INR" | "USD".
    #: Every invoice drawn on the PO is in the same currency (services/currency.py).
    currency = sa.Column(sa.String(3), nullable=False, server_default="INR")

    renewed_from = relationship("PurchaseOrder", remote_side=[id], backref="renewals")
    allocations = relationship("POProjectAllocation", back_populates="po", cascade="all, delete-orphan")
    employee_shares = relationship("POEmployeeShare", back_populates="po", cascade="all, delete-orphan",
                                   order_by="POEmployeeShare.id")
    invoices = relationship("Invoice", back_populates="po")
    activity_log = relationship("POActivityLog", back_populates="po", cascade="all, delete-orphan",
                                order_by="POActivityLog.timestamp")


class POProjectAllocation(Base):
    __tablename__ = "po_project_allocations"
    id = sa.Column(sa.Integer, primary_key=True)
    po_id = sa.Column(sa.Integer, sa.ForeignKey("purchase_orders.id"), nullable=False, index=True)
    project_id = sa.Column(sa.Integer, sa.ForeignKey("projects.id"), nullable=False, index=True)
    allocated_amount = sa.Column(sa.Numeric(14, 2), nullable=False)
    consumed_amount = sa.Column(sa.Numeric(14, 2), nullable=False, server_default="0")
    hsn_sac = sa.Column(sa.String(16), nullable=True)  # HSN/SAC code for the allocated service
    #: Contact captured AT ALLOCATION TIME (26 Aug 2026) — the PO header field
    #: was removed; a contact only means something once a project is chosen.
    contact_person_id = sa.Column(sa.Integer, sa.ForeignKey("contact_persons.id"), nullable=True)
    __table_args__ = (sa.UniqueConstraint("po_id", "project_id", name="uq_po_project"),)

    po = relationship("PurchaseOrder", back_populates="allocations")
    project = relationship("Project")
    contact = relationship("ContactPerson")


class POEmployeeShare(Base):
    """0173 (4 Dec 2026) — one PO divided between the people it pays for: each
    employee's share of the PO value (before GST). An invoice from that
    person's timesheet draws their share; the PO total moves as before."""

    __tablename__ = "po_employee_shares"
    id = sa.Column(sa.Integer, primary_key=True)
    po_id = sa.Column(sa.Integer, sa.ForeignKey("purchase_orders.id", ondelete="CASCADE"),
                      nullable=False, index=True)
    employee_id = sa.Column(sa.Integer, sa.ForeignKey("employees.id", ondelete="CASCADE"),
                            nullable=False, index=True)
    amount = sa.Column(sa.Numeric(14, 2), nullable=False)
    consumed_amount = sa.Column(sa.Numeric(14, 2), nullable=False, server_default="0")
    __table_args__ = (sa.UniqueConstraint("po_id", "employee_id", name="uq_po_employee_share"),)

    po = relationship("PurchaseOrder", back_populates="employee_shares")


class POActivityLog(Base):
    """Per-PO audit trail (requirement_activity_log style, Tab 10).

    section/record_id optionally point at the sub-record the action touched
    (e.g. section="allocations", record_id="<allocation id>").
    """

    __tablename__ = "po_activity_log"
    id = sa.Column(sa.Integer, primary_key=True)
    po_id = sa.Column(sa.Integer, sa.ForeignKey("purchase_orders.id"), nullable=False, index=True)
    user_id = sa.Column(sa.Integer, sa.ForeignKey(USERS_FK), nullable=False)
    action_type = sa.Column(sa.String(64), nullable=False)
    comment = sa.Column(sa.Text, nullable=True)
    section = sa.Column(sa.String(64), nullable=True)
    record_id = sa.Column(sa.String(64), nullable=True)
    timestamp = sa.Column(sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)

    po = relationship("PurchaseOrder", back_populates="activity_log")


class Invoice(Base):
    __tablename__ = "invoices"
    id = sa.Column(sa.Integer, primary_key=True)
    invoice_number = sa.Column(sa.String(64), nullable=False, unique=True)
    po_id = sa.Column(sa.Integer, sa.ForeignKey("purchase_orders.id"), nullable=True, index=True)
    project_id = sa.Column(sa.Integer, sa.ForeignKey("projects.id"), nullable=False, index=True)
    # Source timesheet when the invoice was generated from a timesheet. Since
    # 0141 a sheet may carry SEVERAL invoices — one per PO, when one PO covers
    # only part of the month (`split_no` / `split_qty` below).
    timesheet_id = sa.Column(sa.Integer, sa.ForeignKey("timesheets.id"), nullable=True, index=True)
    #: Part number of a split sheet (1, 2 …). NULL = the invoice bills the WHOLE sheet.
    split_no = sa.Column(sa.Integer, nullable=True)
    #: The share of the sheet's billed quantity this part carries (hours / days,
    #: or the fraction of a month on a Monthly rate). NULL on a whole-sheet invoice.
    split_qty = sa.Column(sa.Numeric(12, 4), nullable=True)
    #: 0142 — the days this part bills when the sheet was split BY DATES
    #: (1–29 Mar on PO A, 30–31 Mar on PO B). NULL on an amount / hours split.
    split_start = sa.Column(sa.Date, nullable=True)
    split_end = sa.Column(sa.Date, nullable=True)
    invoice_date = sa.Column(sa.Date, nullable=False)
    due_date = sa.Column(sa.Date, nullable=True)
    sub_total = sa.Column(sa.Numeric(14, 2), nullable=False)
    tax_amount = sa.Column(sa.Numeric(14, 2), nullable=False, server_default="0")
    grand_total = sa.Column(sa.Numeric(14, 2), nullable=False)
    #: Rupee round-off folded into grand_total (0120). NULL = not rounded;
    #: 0.00 = rounded and already whole. See services.finance.apply_round_off.
    round_off = sa.Column(sa.Numeric(6, 2), nullable=True)
    #: 0159 — Admin / CEO typed the amounts by hand to match the invoice that
    #: was issued (24 Nov 2026): {sub_total, cgst, sgst, igst, total_gst,
    #: round_off, grand_total, reason, by, by_name, at, previous}. NULL = the
    #: amounts follow the lines. See services.invoice_amounts.
    amount_override = sa.Column(JSONB, nullable=True)
    #: 0148 — per-day round off (24 Oct 2026): the rounded per-day figure and
    #: the days it bills (amount = days × per-day). NULL = not rounded.
    #: See services.proforma.round_per_day.
    per_day_rate = sa.Column(sa.Numeric(14, 2), nullable=True)
    per_day_days = sa.Column(sa.Numeric(8, 2), nullable=True)
    # Per-invoice GST buyer state override (2-digit). Resolution:
    # invoice.buyer_state_code → branch.state (2-digit) → GSTIN[:2].
    buyer_state_code = sa.Column(sa.String(2), nullable=True)
    #: 0173 (4 Dec 2026) — every amount on this invoice is in `currency`
    #: ("INR" | "USD", from its PO). `exchange_rate` = rupees per 1 unit, typed
    #: by Finance when the tax invoice is generated (NULL for INR); dashboards
    #: add the invoice in rupees at that rate (services/currency.py).
    currency = sa.Column(sa.String(3), nullable=False, server_default="INR")
    exchange_rate = sa.Column(sa.Numeric(12, 4), nullable=True)
    #: 0173 — GST 0 % on the PO: export of services under LUT, no tax at all.
    zero_rated = sa.Column(sa.Boolean, nullable=False, server_default=sa.false())
    payment_status = sa.Column(pg_enum(PaymentStatus, "invoice_payment_status"), nullable=False,
                               server_default=PaymentStatus.UNPAID.value, index=True)
    paid_amount = sa.Column(sa.Numeric(14, 2), nullable=False, server_default="0")
    balance_amount = sa.Column(sa.Numeric(14, 2), nullable=False, server_default="0")
    invoice_pdf_url = sa.Column(sa.String(1024), nullable=True)
    # ---- Proforma → Tax lifecycle (0107, 23 Sep 2026) ---------------------
    kind = sa.Column(sa.String(16), nullable=False, server_default=InvoiceKind.TAX.value, index=True)
    #: The PI-… number the document carried while it was a Proforma; kept after
    #: conversion so the customer's reference still resolves.
    proforma_number = sa.Column(sa.String(64), nullable=True)
    #: Customer-specific column choice frozen on THIS document
    #: (`services/invoice_format.py`): {"sac": bool, "leave": bool, "per_day": bool}.
    #: NULL = every column. Copied from the Proforma onto the Tax invoice.
    invoice_format = sa.Column(JSONB, nullable=True)
    #: Finance sent the Proforma back to the GM: why, when, who. Cleared on reissue.
    returned_reason = sa.Column(sa.Text, nullable=True)
    returned_at = sa.Column(sa.DateTime(timezone=True), nullable=True)
    returned_by = sa.Column(sa.Integer, sa.ForeignKey(USERS_FK), nullable=True)
    # ---- Customer approval + e-invoice IRN (0121, 5 Oct 2026) -------------
    #: The Sales Manager / Sales Head confirmed the customer accepted the
    #: original invoice unchanged (services/invoice_customer_approval.py).
    customer_approved_at = sa.Column(sa.DateTime(timezone=True), nullable=True, index=True)
    customer_approved_by = sa.Column(sa.Integer, sa.ForeignKey(USERS_FK), nullable=True)
    customer_approval_note = sa.Column(sa.Text, nullable=True)
    #: GST e-invoice details Finance records after the approval. Finance /
    #: Admin / CEO only — never serialised for anyone else.
    irn_number = sa.Column(sa.String(64), nullable=True)
    ack_number = sa.Column(sa.String(32), nullable=True)
    ack_date = sa.Column(sa.Date, nullable=True)
    irn_recorded_at = sa.Column(sa.DateTime(timezone=True), nullable=True)
    irn_recorded_by = sa.Column(sa.Integer, sa.ForeignKey(USERS_FK), nullable=True)
    #: TDS the customer withheld (0136, 16 Oct 2026). It settles the invoice
    #: beside the cash — balance = grand_total − paid − tds_deducted — and is
    #: followed as "pending from client" on the TdsRecord until Form 16A is in.
    tds_deducted = sa.Column(sa.Numeric(14, 2), nullable=False, server_default="0")
    #: Settled in full by Finance / Admin (0154): the small balance left on a
    #: partly paid invoice, adjusted (not cash). balance = grand − paid − TDS − this.
    settled_adjustment = sa.Column(sa.Numeric(14, 2), nullable=False, server_default="0")
    settled_reason = sa.Column(sa.Text, nullable=True)
    settled_by = sa.Column(sa.Integer, nullable=True)
    settled_at = sa.Column(sa.DateTime(timezone=True), nullable=True)
    #: Admin / CEO final approval once everything about the invoice is done (0156,
    #: services/invoice_closure.py) — customer approved, IRN, money and TDS in.
    closure_approved_at = sa.Column(sa.DateTime(timezone=True), nullable=True, index=True)
    closure_approved_by = sa.Column(sa.Integer, nullable=True)
    closure_note = sa.Column(sa.Text, nullable=True)
    #: Buyer / shipping details as they were when the invoice was issued (0143):
    #: a later change to the customer's address never moves an issued invoice.
    #: See services/invoice_parties.py. NULL = read the branch live.
    party_snapshot = sa.Column(JSONB, nullable=True)
    #: Who generated the original (tax) invoice and when (0144) — stamped by
    #: services.finance.consume_po_for_invoice. NULL on a Proforma.
    issued_by = sa.Column(sa.Integer, nullable=True)
    issued_at = sa.Column(sa.DateTime(timezone=True), nullable=True)

    @property
    def is_proforma(self) -> bool:
        return (self.kind or InvoiceKind.TAX.value) == InvoiceKind.PROFORMA.value

    po = relationship("PurchaseOrder", back_populates="invoices")
    project = relationship("Project")
    timesheet = relationship("Timesheet")
    lines = relationship("InvoiceLine", back_populates="invoice", cascade="all, delete-orphan",
                         order_by="InvoiceLine.s_no")
    payments = relationship("InvoicePayment", back_populates="invoice", cascade="all, delete-orphan",
                            order_by="InvoicePayment.payment_date")
    tds_record = relationship("TdsRecord", back_populates="invoice", uselist=False,
                              cascade="all, delete-orphan")


class InvoiceLine(Base):
    """Invoice line item (Tab 11): S.No | Description | Qty | Rate | Amount."""

    __tablename__ = "invoice_lines"
    id = sa.Column(sa.Integer, primary_key=True)
    invoice_id = sa.Column(sa.Integer, sa.ForeignKey("invoices.id"), nullable=False, index=True)
    s_no = sa.Column(sa.Integer, nullable=False)
    description = sa.Column(sa.String(512), nullable=False)
    # 4dp (0074): a Monthly qty is the billed FRACTION of the month, and at
    # 2dp qty x rate could sit ~1% of a month away from the amount — a phantom
    # few thousand rupees between the stored line and the printed invoice.
    qty = sa.Column(sa.Numeric(12, 4), nullable=False)
    rate = sa.Column(sa.Numeric(12, 2), nullable=False)
    amount = sa.Column(sa.Numeric(14, 2), nullable=False)

    invoice = relationship("Invoice", back_populates="lines")


class InvoicePayment(Base):
    __tablename__ = "invoice_payments"
    id = sa.Column(sa.Integer, primary_key=True)
    invoice_id = sa.Column(sa.Integer, sa.ForeignKey("invoices.id"), nullable=False, index=True)
    payment_date = sa.Column(sa.Date, nullable=False)
    amount = sa.Column(sa.Numeric(14, 2), nullable=False)
    payment_mode = sa.Column(sa.String(64), nullable=True)
    reference_number = sa.Column(sa.String(128), nullable=True)
    notes = sa.Column(sa.Text, nullable=True)
    # Payment proof upload (see POST /api/invoices/{id}/payments/upload).
    attachment_url = sa.Column(sa.String(512), nullable=True)
    #: The customer receipt this payment was allocated from (0096); NULL for
    #: payments recorded directly on the invoice.
    receipt_id = sa.Column(sa.Integer, sa.ForeignKey("customer_receipts.id", ondelete="SET NULL"),
                           nullable=True, index=True)
    #: Who recorded it (0144). From a receipt = the receipt's author.
    created_by = sa.Column(sa.Integer, nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), nullable=True, server_default=sa.func.now())
    #: What this cash paid for (0168, 30 Nov 2026 — `services/payment_split`):
    #: the GST part and the value-before-GST part; they add up to `amount`.
    #: NULL = recorded before 0168 and not back-filled.
    gst_part = sa.Column(sa.Numeric(14, 2), nullable=True)
    base_part = sa.Column(sa.Numeric(14, 2), nullable=True)

    invoice = relationship("Invoice", back_populates="payments")
    receipt = relationship("CustomerReceipt", back_populates="payments")


class CustomerReceipt(Base):
    """Money received from a customer (7 Sep 2026, user request): one receipt
    can settle several invoices — Finance records the bank credit once and
    picks the employees' invoices it covers. Each allocation is ALSO written
    as an InvoicePayment (linked by receipt_id) so invoice balances and
    payment statuses stay exactly as they were before this table existed."""
    __tablename__ = "customer_receipts"
    id = sa.Column(sa.Integer, primary_key=True)
    customer_id = sa.Column(sa.Integer, sa.ForeignKey("customers.id"), nullable=False, index=True)
    #: The customer branch that paid (0135, 16 Oct 2026). NULL = before that, or
    #: invoices with no branch on record.
    branch_id = sa.Column(sa.Integer, sa.ForeignKey("customer_branches.id"), nullable=True, index=True)
    received_date = sa.Column(sa.Date, nullable=False, index=True)
    amount = sa.Column(sa.Numeric(14, 2), nullable=False)
    payment_mode = sa.Column(sa.String(64), nullable=True)
    reference_number = sa.Column(sa.String(128), nullable=True)
    notes = sa.Column(sa.Text, nullable=True)
    #: Part of the amount not applied to any invoice (advance / on account).
    unallocated_amount = sa.Column(sa.Numeric(14, 2), nullable=False, server_default="0")
    #: 0173 — the currency the money came in ("INR" | "USD"); a receipt pays
    #: only invoices in the same currency.
    currency = sa.Column(sa.String(3), nullable=False, server_default="INR")
    #: TDS the customer withheld on the invoices this receipt settles (0136).
    tds_total = sa.Column(sa.Numeric(14, 2), nullable=False, server_default="0")
    #: Part of the credit that pays invoices from an earlier financial year, not
    #: kept in Orbit (0154). Left out of on account: amount − applied − this.
    prior_period_amount = sa.Column(sa.Numeric(14, 2), nullable=False, server_default="0")
    prior_period_note = sa.Column(sa.Text, nullable=True)
    #: Proof of the credit — bank screenshot / remittance advice (0140).
    proof_url = sa.Column(sa.String(512), nullable=True)
    proof_name = sa.Column(sa.String(255), nullable=True)
    created_by = sa.Column(sa.Integer, sa.ForeignKey(USERS_FK), nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)

    payments = relationship("InvoicePayment", back_populates="receipt")


class Expense(Base):
    """A company expense Finance records (0152, 4 Nov 2026): rent, software,
    travel, recruitment fees … Net revenue = billed − expenses; net profit also
    takes off people cost. Amounts are before GST (`tax_amount` kept beside)."""
    __tablename__ = "expenses"
    id = sa.Column(sa.Integer, primary_key=True)
    expense_date = sa.Column(sa.Date, nullable=False, index=True)
    category = sa.Column(sa.String(64), nullable=False, index=True)
    description = sa.Column(sa.String(255), nullable=False)
    vendor = sa.Column(sa.String(255), nullable=True)
    amount = sa.Column(sa.Numeric(14, 2), nullable=False)
    tax_amount = sa.Column(sa.Numeric(14, 2), nullable=False, server_default="0")
    paid_via = sa.Column(sa.String(64), nullable=True)
    reference = sa.Column(sa.String(128), nullable=True)
    proof_url = sa.Column(sa.String(512), nullable=True)
    proof_name = sa.Column(sa.String(255), nullable=True)
    notes = sa.Column(sa.Text, nullable=True)
    branch_id = sa.Column(sa.Integer, sa.ForeignKey("customer_branches.id"), nullable=True)
    created_by = sa.Column(sa.Integer, sa.ForeignKey(USERS_FK), nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)
    updated_at = sa.Column(sa.DateTime(timezone=True), server_default=sa.func.now(),
                           onupdate=sa.func.now(), nullable=False)


class TdsRecord(Base):
    __tablename__ = "tds_records"
    id = sa.Column(sa.Integer, primary_key=True)
    invoice_id = sa.Column(sa.Integer, sa.ForeignKey("invoices.id"), nullable=False, unique=True)
    tds_amount = sa.Column(sa.Numeric(14, 2), nullable=False)
    tds_paid = sa.Column(sa.Numeric(14, 2), nullable=False, server_default="0")
    tds_balance = sa.Column(sa.Numeric(14, 2), nullable=False, server_default="0")
    tds_status = sa.Column(pg_enum(TdsStatus, "tds_status"), nullable=False,
                           server_default=TdsStatus.PENDING.value)
    # ---- How it was worked out (0136, 16 Oct 2026) -------------------------
    #: Percent the customer deducted; NULL = an amount typed by hand.
    tds_rate = sa.Column(sa.Numeric(5, 2), nullable=True)
    #: "taxable" (before GST — the default) | "total" (incl. GST).
    tds_base = sa.Column(sa.String(16), nullable=True)
    base_amount = sa.Column(sa.Numeric(14, 2), nullable=True)
    #: Income-tax section, e.g. 194J / 194C (optional, for the register).
    section = sa.Column(sa.String(16), nullable=True)
    #: The customer receipt it was booked with; NULL = recorded on the invoice.
    receipt_id = sa.Column(sa.Integer, sa.ForeignKey("customer_receipts.id", ondelete="SET NULL"),
                           nullable=True, index=True)
    #: Booked by mapping a Received TDS entry (0155) — unmapping removes it again.
    tds_receipt_id = sa.Column(sa.Integer, sa.ForeignKey("tds_receipts.id", ondelete="SET NULL"),
                               nullable=True, index=True)
    created_by = sa.Column(sa.Integer, nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), nullable=True, server_default=sa.func.now())

    invoice = relationship("Invoice", back_populates="tds_record")
    payments = relationship("TdsPayment", back_populates="tds_record",
                            cascade="all, delete-orphan",
                            order_by="TdsPayment.payment_date")


class TdsPayment(Base):
    """Individual TDS payment against a TdsRecord (audit trail; the running
    tds_paid/tds_balance/tds_status aggregate on TdsRecord is still updated
    exclusively via services/tax.py apply_tds_payment)."""

    __tablename__ = "tds_payments"
    id = sa.Column(sa.Integer, primary_key=True)
    tds_record_id = sa.Column(sa.Integer, sa.ForeignKey("tds_records.id"), nullable=False, index=True)
    payment_date = sa.Column(sa.Date, nullable=False)
    amount = sa.Column(sa.Numeric(12, 2), nullable=False)
    transaction_id = sa.Column(sa.String(64), nullable=True)
    attachment_url = sa.Column(sa.String(512), nullable=True)
    notes = sa.Column(sa.String(255), nullable=True)
    #: The Received TDS entry this line came from (0155); NULL = marked on the invoice.
    tds_receipt_id = sa.Column(sa.Integer, sa.ForeignKey("tds_receipts.id", ondelete="SET NULL"),
                               nullable=True, index=True)
    #: TDS typed for this invoice above its TDS (0180): it stayed on the Received
    #: TDS entry as the customer's TDS in plus — recorded here so the invoice shows it.
    extra_amount = sa.Column(sa.Numeric(12, 2), nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)

    tds_record = relationship("TdsRecord", back_populates="payments")


class TdsReceipt(Base):
    """TDS the customer deposited for us (Form 16A / 26AS credit), recorded once
    by Finance and mapped onto the invoices it covers (0155, 20 Nov 2026) —
    the TDS twin of CustomerReceipt. Each mapping is a TdsPayment with
    `tds_receipt_id`; what is not mapped yet stays as `unallocated_amount`."""
    __tablename__ = "tds_receipts"
    id = sa.Column(sa.Integer, primary_key=True)
    customer_id = sa.Column(sa.Integer, sa.ForeignKey("customers.id"), nullable=False, index=True)
    branch_id = sa.Column(sa.Integer, sa.ForeignKey("customer_branches.id"), nullable=True, index=True)
    received_date = sa.Column(sa.Date, nullable=False, index=True)
    amount = sa.Column(sa.Numeric(14, 2), nullable=False)
    #: Form 16A certificate number (optional).
    certificate_number = sa.Column(sa.String(64), nullable=True)
    #: e.g. "Q2 FY2026-27" (optional).
    quarter = sa.Column(sa.String(16), nullable=True)
    section = sa.Column(sa.String(16), nullable=True)
    reference_number = sa.Column(sa.String(128), nullable=True)
    notes = sa.Column(sa.Text, nullable=True)
    unallocated_amount = sa.Column(sa.Numeric(14, 2), nullable=False, server_default="0")
    #: The received amount (bank credit) this TDS goes with — optional.
    receipt_id = sa.Column(sa.Integer, sa.ForeignKey("customer_receipts.id", ondelete="SET NULL"),
                           nullable=True, index=True)
    proof_url = sa.Column(sa.String(512), nullable=True)
    proof_name = sa.Column(sa.String(255), nullable=True)
    created_by = sa.Column(sa.Integer, nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)


class CreditNote(Base):
    """Credit note raised against an invoice (Full / Partial / Adjustment).

    Lifecycle: Draft -> Approved -> Settled (or Cancelled from Draft/Approved).
    Settling with settled_against="Adjust_Balance" reduces the invoice's
    balance_amount (never below 0). Totals are always server-computed from the
    lines (services rounding: Decimal half-up, 2 places).
    """

    __tablename__ = "credit_notes"
    id = sa.Column(sa.Integer, primary_key=True)
    credit_note_number = sa.Column(sa.String(32), nullable=False, unique=True)
    invoice_id = sa.Column(sa.Integer, sa.ForeignKey("invoices.id"), nullable=False, index=True)
    credit_type = sa.Column(sa.String(24), nullable=False)  # Full | Partial | Adjustment
    credit_date = sa.Column(sa.Date, nullable=False, server_default=sa.func.current_date())
    reason = sa.Column(sa.Text, nullable=True)
    sub_total = sa.Column(sa.Numeric(14, 2), nullable=False)
    tax_amount = sa.Column(sa.Numeric(14, 2), nullable=False, server_default="0")
    total_amount = sa.Column(sa.Numeric(14, 2), nullable=False)
    status = sa.Column(sa.String(16), nullable=False,
                       server_default="Draft")  # Draft | Approved | Settled | Cancelled
    approved_by = sa.Column(sa.Integer, sa.ForeignKey(USERS_FK), nullable=True)
    approved_at = sa.Column(sa.DateTime(timezone=True), nullable=True)
    settled_against = sa.Column(sa.String(24), nullable=True)  # Refund | Adjust_Balance
    created_by = sa.Column(sa.Integer, sa.ForeignKey(USERS_FK), nullable=False)
    created_at = sa.Column(sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)

    invoice = relationship("Invoice")
    lines = relationship("CreditNoteLine", back_populates="credit_note",
                         cascade="all, delete-orphan", order_by="CreditNoteLine.s_no")


class CreditNoteLine(Base):
    """Credit note line item.

    line_total is server-computed as qty * unit_price * (1 + gst_percent/100),
    rounded half-up to 2 decimal places (base and GST component are each
    quantized half-up to 2dp before summing — same style as invoices/tax.py).
    """

    __tablename__ = "credit_note_lines"
    id = sa.Column(sa.Integer, primary_key=True)
    credit_note_id = sa.Column(sa.Integer,
                               sa.ForeignKey("credit_notes.id", ondelete="CASCADE"),
                               nullable=False, index=True)
    s_no = sa.Column(sa.Integer, nullable=False)
    item = sa.Column(sa.String(255), nullable=False)
    hsn_sac = sa.Column(sa.String(16), nullable=True)
    description = sa.Column(sa.String(512), nullable=True)
    qty = sa.Column(sa.Numeric(10, 2), nullable=False)
    unit_price = sa.Column(sa.Numeric(12, 2), nullable=False)
    gst_percent = sa.Column(sa.Numeric(5, 2), nullable=False, server_default="0")
    line_total = sa.Column(sa.Numeric(14, 2), nullable=False)

    credit_note = relationship("CreditNote", back_populates="lines")


class CompanyBankAccount(Base):
    """Karnex receivable bank accounts (11 Sep 2026, user request).

    Admin/CEO keep the list under Settings ▸ Invoice; Sales picks ONE for a
    customer on the Leave & Holiday Billing step, and only that account is
    printed on the customer's tax invoices. No customer pick → the default
    account → the legacy `invoice.bank_*` settings.
    """

    __tablename__ = "company_bank_accounts"
    id = sa.Column(sa.Integer, primary_key=True)
    label = sa.Column(sa.String(120), nullable=False)          # e.g. "HDFC — Baner (Current)"
    bank_name = sa.Column(sa.String(120), nullable=False)
    account_name = sa.Column(sa.String(255), nullable=False)
    account_number = sa.Column(sa.String(40), nullable=False)
    ifsc = sa.Column(sa.String(20), nullable=False)
    branch = sa.Column(sa.String(160), nullable=True)
    account_type = sa.Column(sa.String(40), nullable=True)     # Current / Savings / OD / CC
    swift_code = sa.Column(sa.String(20), nullable=True)
    micr_code = sa.Column(sa.String(20), nullable=True)
    upi_id = sa.Column(sa.String(120), nullable=True)
    bank_address = sa.Column(sa.String(255), nullable=True)
    is_default = sa.Column(sa.Boolean, nullable=False, server_default=sa.false())
    is_active = sa.Column(sa.Boolean, nullable=False, server_default=sa.true())
    created_at = sa.Column(sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)
    updated_at = sa.Column(sa.DateTime(timezone=True), server_default=sa.func.now(),
                           onupdate=sa.func.now(), nullable=False)


class InvoiceRevisionStatus(str, enum.Enum):
    PENDING = "Pending"
    APPROVED = "Approved"
    REJECTED = "Rejected"


class InvoiceRevision(Base):
    """A requested change to a GENERATED invoice (11 Sep 2026, user flow).

    The customer asks for a correction → Sales/Finance request the change with
    a reason → an approver (Sales / Sales Head; Admin/CEO always) approves or
    rejects → only then the invoice row changes. Every request, decision and
    the before/after of each field is kept here forever: the invoice's own
    change history. Admin/CEO + Sales Head are notified at each step.
    """

    __tablename__ = "invoice_revisions"
    id = sa.Column(sa.Integer, primary_key=True)
    invoice_id = sa.Column(sa.Integer, sa.ForeignKey("invoices.id", ondelete="CASCADE"),
                           nullable=False, index=True)
    status = sa.Column(sa.String(16), nullable=False, server_default="Pending", index=True)
    reason = sa.Column(sa.Text, nullable=False)
    #: {"field": {"from": x, "to": y}, "lines": [{"id", "s_no", "qty": {from,to}, "rate": {...}}]}
    changes = sa.Column(JSONB, nullable=False)
    #: Full header + lines before the change (what the customer already had).
    snapshot_before = sa.Column(JSONB, nullable=True)
    snapshot_after = sa.Column(JSONB, nullable=True)
    requested_by = sa.Column(sa.Integer, sa.ForeignKey(USERS_FK), nullable=True, index=True)
    requested_by_name = sa.Column(sa.String(255), nullable=True)
    requested_at = sa.Column(sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)
    decided_by = sa.Column(sa.Integer, sa.ForeignKey(USERS_FK), nullable=True)
    decided_by_name = sa.Column(sa.String(255), nullable=True)
    decided_at = sa.Column(sa.DateTime(timezone=True), nullable=True)
    decision_note = sa.Column(sa.Text, nullable=True)

    invoice = relationship("Invoice")
