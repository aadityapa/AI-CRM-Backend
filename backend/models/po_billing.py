"""The billing plan of a purchase order (30 Nov 2026).

A SOW / fixed-price customer (Brakes India) has no timesheets: Finance bills
straight against the PO, by month or by milestone. Each plan row is one
invoice to raise — what it is for, when, how much before GST — and points at
the tax invoice once raised (``invoice_id``; a deleted invoice puts the row
back to "to raise").
"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.orm import relationship

from models.base import Base


class POBillingPlanItem(Base):
    __tablename__ = "po_billing_plan_items"

    id = sa.Column(sa.Integer, primary_key=True)
    #: NULL (0167) = a SOW project's milestone whose PO is picked when it is
    #: invoiced.
    po_id = sa.Column(sa.Integer, sa.ForeignKey("purchase_orders.id", ondelete="CASCADE"),
                      nullable=True, index=True)
    #: The project the invoice is raised on. NULL = the PO's only project.
    project_id = sa.Column(sa.Integer, sa.ForeignKey("projects.id", ondelete="SET NULL"), nullable=True,
                           index=True)
    s_no = sa.Column(sa.Integer, nullable=False, server_default="1")
    description = sa.Column(sa.String(512), nullable=False)
    planned_date = sa.Column(sa.Date, nullable=True)
    #: Amount before GST.
    amount = sa.Column(sa.Numeric(14, 2), nullable=False)
    #: Share of the PO value it was planned as (information only).
    percent = sa.Column(sa.Numeric(6, 2), nullable=True)
    notes = sa.Column(sa.Text, nullable=True)
    invoice_id = sa.Column(sa.Integer, sa.ForeignKey("invoices.id", ondelete="SET NULL"),
                           nullable=True, index=True)
    created_by = sa.Column(sa.Integer, nullable=True)
    created_at = sa.Column(sa.DateTime(timezone=True), server_default=sa.func.now())
    updated_at = sa.Column(sa.DateTime(timezone=True), server_default=sa.func.now(),
                           onupdate=sa.func.now())

    po = relationship("PurchaseOrder")
    project = relationship("Project")
    invoice = relationship("Invoice")
