"""GST 0 % (zero-rated, export of services under LUT) — who may have it (24 Dec 2026).

User report: a Visteon (Indian customer, Karnataka GSTIN, billed in ₹) Proforma printed
"Export of Services · Not applicable (LUT)" with no GST. Since 4 Dec a PO whose GST slab
is 0 % makes every invoice on it zero-rated (`services.currency.stamp_invoice_from_po`),
and nothing checked who the customer was — 0 % had been picked on an Indian PO.

Rule (user decision): zero-rated is for a FOREIGN customer such as VinFast. A PO is an
Indian supply when it is billed in ₹, or its billing branch — else any branch of the
customer — carries an Indian GSTIN. GST 0 % on such a PO is refused unless the person
says it is a supply to an SEZ unit under LUT (also zero-rated by law; the box is the
only way through, and it is logged on the PO).

A Proforma is not issued yet, so it follows its PO: when a PO's slab changes, every
Proforma on it is re-rated (`restamp_proformas`). Tax invoices already issued never
change here — they are corrected through Admin's "Correct amounts" or reissued.
"""
from __future__ import annotations

from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy.orm import Session

from models import Customer, CustomerBranch
from models.finance import Invoice, InvoiceKind, PurchaseOrder
from services.currency import clean_currency, is_zero_rated_slab


def _gstin(v) -> str:
    """The branch's GSTIN when it is an INDIAN one — a foreign buyer's own tax ID
    (VinFast's Vietnam Tax Code) is often typed in the same box and must not count."""
    from services.tax_invoice import is_indian_gstin
    g = (v or "").strip().upper()
    return g if is_indian_gstin(g) else ""


def indian_buyer_reasons(db: Session, *, customer_id, billing_branch_id, currency) -> list[str]:
    """Why this PO is a supply inside India — empty when it looks foreign."""
    reasons: list[str] = []
    if clean_currency(currency) == "INR":
        reasons.append("it is billed in Indian Rupees (₹)")
    branch = db.get(CustomerBranch, billing_branch_id) if billing_branch_id else None
    if branch is not None and _gstin(branch.gstin):
        reasons.append(f"its billing branch {branch.branch_name} has the Indian GSTIN {_gstin(branch.gstin)}")
    elif branch is None and customer_id:
        row = (db.query(CustomerBranch)
               .filter(CustomerBranch.customer_id == customer_id,
                       CustomerBranch.gstin.isnot(None), CustomerBranch.gstin != "")
               .all())
        row = next((b for b in row if _gstin(b.gstin)), None)
        if row is not None:
            reasons.append(f"its branch {row.branch_name} has the Indian GSTIN {_gstin(row.gstin)}")
    return reasons


def zero_rated_refusal(db: Session, *, customer_id, billing_branch_id, currency, tax_slab,
                       sez_supply: bool = False) -> str | None:
    """The words of the refusal, or None when the slab is fine."""
    if not is_zero_rated_slab(tax_slab) or sez_supply:
        return None
    reasons = indian_buyer_reasons(db, customer_id=customer_id,
                                   billing_branch_id=billing_branch_id, currency=currency)
    if not reasons:
        return None
    cust = db.get(Customer, customer_id) if customer_id else None
    who = (cust.legal_entity_name or cust.name) if cust else "This customer"
    return (f"GST 0 % (export of services under LUT) is only for a foreign customer billed in "
            f"dollars. {who} is an Indian customer: {' and '.join(reasons)}. Pick 18 % (or the "
            f"slab on the customer's PO). Only if this is a supply to an SEZ unit under LUT, tick "
            f"\"Supply to an SEZ unit under LUT\".")


def check_zero_rated_po(db: Session, **kw) -> None:
    msg = zero_rated_refusal(db, **kw)
    if msg:
        raise HTTPException(status_code=400, detail=msg)


def restamp_proformas(db: Session, po: PurchaseOrder) -> list[str]:
    """Re-rate every Proforma on this PO after its slab changed; returns their numbers."""
    from services.finance import apply_invoice_gst_totals, karnex_gst_tax_and_grand

    zero = is_zero_rated_slab(po.tax_slab)
    done: list[str] = []
    rows = (db.query(Invoice)
            .filter(Invoice.po_id == po.id, Invoice.kind == InvoiceKind.PROFORMA.value)
            .all())
    for inv in rows:
        inv.zero_rated = zero
        _tax, _grand, gst = karnex_gst_tax_and_grand(
            db, po=po, project_id=inv.project_id, lines=list(inv.lines),
            sub_total=Decimal(str(inv.sub_total or 0)),
            state_code_override=getattr(inv, "buyer_state_code", None))
        apply_invoice_gst_totals(inv, gst)
        db.add(inv)
        done.append(inv.proforma_number or inv.invoice_number or f"#{inv.id}")
    return done


def audit(db: Session) -> dict:
    """Every 0 % PO of an Indian customer, and every invoice on one — for the clean-up."""
    pos = (db.query(PurchaseOrder)
           .filter(PurchaseOrder.tax_slab == 0)
           .order_by(PurchaseOrder.id).all())
    out_pos, out_inv = [], []
    for po in pos:
        reasons = indian_buyer_reasons(db, customer_id=po.customer_id,
                                       billing_branch_id=po.billing_branch_id,
                                       currency=po.currency)
        if not reasons:
            continue
        cust = db.get(Customer, po.customer_id)
        out_pos.append({"po_id": po.id, "po_number": po.po_number,
                        "customer": cust.name if cust else None, "why": reasons})
        for inv in (db.query(Invoice).filter(Invoice.po_id == po.id).order_by(Invoice.id)):
            out_inv.append({
                "invoice_id": inv.id, "kind": inv.kind,
                "number": inv.invoice_number or inv.proforma_number,
                "po_number": po.po_number, "zero_rated": bool(inv.zero_rated),
                "sub_total": float(inv.sub_total or 0), "tax_amount": float(inv.tax_amount or 0),
                "irn": bool(getattr(inv, "irn_number", None)),
                "paid": float(inv.paid_amount or 0)})
    return {"pos": out_pos, "invoices": out_inv}
