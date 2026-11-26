"""Admin / CEO correct an invoice's amounts by hand (24 Nov 2026, migration 0159).

User ask (screenshot of three UNO MINDA invoices): the amount Karnex Orbit
showed and the invoice that was issued differed by ₹3.34 / ₹19.86 / ₹11.60 —
"admin can manually add the amount and correct it".

Two causes were fixed beside this module: the invoice page recomputed the
sub-total / GST from qty × rate (qty kept to 4 decimals) instead of the stored
line amounts (`finance._items_from_lines`, `tax_invoice.map_crm_invoice_to_tax_invoice`).
What is left — an invoice issued outside Orbit with other figures — is what
this module is for:

* `correct_amounts` stores the typed figures in `invoices.amount_override`
  (sub-total, CGST, SGST, IGST, total GST, round-off, grand total + reason,
  who, when and `previous` — the stored amounts and line amounts before) and
  writes them onto the invoice columns. The LAST line absorbs the change in
  the sub-total so the service table adds up to it. Every renderer (on-screen
  sheet, PDF, Word, e-invoice) prints the typed figures — never recomputes them.
* A Tax invoice's purchase order is drawn by the sub-total, so the PO moves by
  the difference (`move_po_drawdown`; a PO that cannot cover more refuses).
  A Proforma moves no money.
* Balance / payment status are refreshed; money already received above the new
  total is reported (`excess_received`), never silently dropped.
* `undo_correction` puts back the stored amounts and line amounts from before.
* Each correction is an Approved row in the invoice's change history
  (`invoice_revisions`) and a line on the customer's Activity Log.

Callers commit.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy.orm import Session

log = logging.getLogger("karnex.invoices.amounts")

TWO = Decimal("0.01")
MIN_REASON = 10
#: A round-off is a few paise to a rupee; anything bigger is a typing slip.
MAX_ROUND_OFF = Decimal("100")
#: The typed GST may differ from 18 % of the sub-total by rounding only.
GST_TOLERANCE_PCT = Decimal("0.5")
GST_RATE = Decimal("18")


class AmountsError(ValueError):
    """400 — the figures typed cannot be used."""


class AmountsConflict(RuntimeError):
    """409 — the invoice cannot take the change right now."""


def _d(v) -> Decimal:
    if v is None or v == "":
        return Decimal("0")
    return Decimal(str(v)).quantize(TWO, rounding=ROUND_HALF_UP)


def gst_parts(sub_total, intra: bool) -> dict:
    """18 % GST on `sub_total`, split CGST + SGST (intra-state) or IGST. PURE."""
    sub = _d(sub_total)
    total = (sub * GST_RATE / 100).quantize(TWO, rounding=ROUND_HALF_UP)
    if intra:
        half = (total / 2).quantize(TWO, rounding=ROUND_HALF_UP)
        return {"cgst": half, "sgst": total - half, "igst": Decimal("0"), "total_gst": total}
    return {"cgst": Decimal("0"), "sgst": Decimal("0"), "igst": total, "total_gst": total}


def figures(sub_total, cgst, sgst, igst, round_off) -> dict:
    """The full set of amounts from what was typed. PURE."""
    sub, c, s, i = _d(sub_total), _d(cgst), _d(sgst), _d(igst)
    ro = None if round_off is None or round_off == "" else _d(round_off)
    total_gst = c + s + i
    grand = sub + total_gst + (ro or Decimal("0"))
    return {"sub_total": sub, "cgst": c, "sgst": s, "igst": i, "total_gst": total_gst,
            "round_off": ro, "grand_total": grand}


def problems(f: dict) -> str | None:
    """Why the typed figures cannot be used, in words; None when fine. PURE."""
    if f["sub_total"] <= 0:
        return "The amount before GST must be more than zero."
    if min(f["cgst"], f["sgst"], f["igst"]) < 0:
        return "GST cannot be negative."
    if f["igst"] > 0 and (f["cgst"] > 0 or f["sgst"] > 0):
        return "Use CGST + SGST (same state) or IGST (another state), not both."
    if abs(f["cgst"] - f["sgst"]) > Decimal("0.01"):
        return "CGST and SGST are the same amount (half the GST each)."
    if f["round_off"] is not None and abs(f["round_off"]) > MAX_ROUND_OFF:
        return f"A round-off of more than ₹{MAX_ROUND_OFF} looks like a typing slip — check it."
    if f["total_gst"] > 0:
        expected = (f["sub_total"] * GST_RATE / 100)
        if abs(f["total_gst"] - expected) > expected * GST_TOLERANCE_PCT / 100 + Decimal("1"):
            return (f"GST ₹{f['total_gst']:,.2f} is not 18 % of ₹{f['sub_total']:,.2f} "
                    f"(that would be ₹{expected.quantize(TWO):,.2f}).")
    if f["grand_total"] <= 0:
        return "The invoice total must be more than zero."
    return None


def _num(v):
    return None if v is None else float(v)


def _stored(inv) -> dict:
    return {
        "sub_total": _num(inv.sub_total), "tax_amount": _num(inv.tax_amount),
        "grand_total": _num(inv.grand_total),
        "round_off": _num(inv.round_off) if inv.round_off is not None else None,
        "lines": {str(l.id): _num(l.amount) for l in (inv.lines or [])},
    }


def spread_on_lines(line_amounts: list[Decimal], sub_total: Decimal) -> list[Decimal]:
    """New line amounts adding up to `sub_total`: the last line absorbs the
    difference; when that would go below zero, every line is scaled. PURE."""
    if not line_amounts:
        return []
    amounts = [_d(a) for a in line_amounts]
    diff = sub_total - sum(amounts, Decimal("0"))
    if amounts[-1] + diff >= 0:
        amounts[-1] = amounts[-1] + diff
        return amounts
    total = sum(amounts, Decimal("0"))
    if total <= 0:
        return [Decimal("0")] * (len(amounts) - 1) + [sub_total]
    out = [(a * sub_total / total).quantize(TWO, rounding=ROUND_HALF_UP) for a in amounts]
    out[-1] += sub_total - sum(out, Decimal("0"))
    return out


def gst_block_with_override(gst: dict, ov: dict) -> dict:
    """The invoice detail's `gst` block, carrying the typed figures. PURE."""
    out = dict(gst or {})
    c, s, i = float(ov.get("cgst") or 0), float(ov.get("sgst") or 0), float(ov.get("igst") or 0)
    sub = float(ov.get("sub_total") or 0)
    out.update({
        "subtotal": sub, "sub_total": sub, "cgst": c, "sgst": s, "igst": i,
        "total_gst": float(ov.get("total_gst") or (c + s + i)),
        "grand_total": float(ov.get("grand_total") or 0),
        "manual": True,
    })
    if i > 0:
        out.update({"intra": False, "inter_state": True, "cgst_percent": 0.0, "sgst_percent": 0.0,
                    "igst_percent": 18.0})
    elif c + s > 0:
        out.update({"intra": True, "inter_state": False, "cgst_percent": 9.0, "sgst_percent": 9.0,
                    "igst_percent": 0.0})
    ro = ov.get("round_off")
    if ro is None:
        out.pop("round_off", None)
    else:
        out["round_off"] = float(ro)
    out.pop("note", None)
    return out


def payload(inv) -> dict | None:
    """What the invoice page shows about a correction. None = not corrected."""
    ov = getattr(inv, "amount_override", None)
    if not ov:
        return None
    prev = ov.get("previous") or {}
    return {
        "sub_total": ov.get("sub_total"), "cgst": ov.get("cgst"), "sgst": ov.get("sgst"),
        "igst": ov.get("igst"), "total_gst": ov.get("total_gst"), "round_off": ov.get("round_off"),
        "grand_total": ov.get("grand_total"), "reason": ov.get("reason"),
        "by": ov.get("by"), "by_name": ov.get("by_name"), "at": ov.get("at"),
        "previous_grand_total": prev.get("grand_total"),
        "previous_sub_total": prev.get("sub_total"),
    }


def _received(inv) -> Decimal:
    return (_d(inv.paid_amount) + _d(getattr(inv, "tds_deducted", 0))
            + _d(getattr(inv, "settled_adjustment", 0)))


def _po_move(db: Session, inv, old_sub: Decimal, new_sub: Decimal) -> None:
    from models import PurchaseOrder
    from models.finance import InvoiceKind
    from services.finance import ensure_po_covers, move_po_drawdown, po_draw_amount

    if (inv.kind or InvoiceKind.TAX.value) != InvoiceKind.TAX.value or not inv.po_id:
        return
    po = inv.po or db.get(PurchaseOrder, inv.po_id)
    delta = po_draw_amount(new_sub) - po_draw_amount(old_sub)
    if delta == 0:
        return
    if delta > 0:
        try:
            ensure_po_covers(po, delta)
        except Exception as exc:  # HTTPException from the shared check
            raise AmountsConflict(getattr(exc, "detail", None) or str(exc)) from exc
    move_po_drawdown(db, po, inv.project_id, delta)


def _history(db: Session, inv, before: dict, after: dict, reason: str, user, label: str) -> None:
    from models.finance import InvoiceRevision

    changes = {"amounts": {
        k: {"from": before.get(k), "to": after.get(k)}
        for k in ("sub_total", "tax_amount", "round_off", "grand_total")
        if before.get(k) != after.get(k)
    }, "kind": label}
    now = datetime.now(timezone.utc)
    name = getattr(user, "full_name", None) or getattr(user, "username", None)
    try:
        with db.begin_nested():
            db.add(InvoiceRevision(
                invoice_id=inv.id, status="Approved", reason=reason, changes=changes,
                snapshot_before=before, snapshot_after=after,
                requested_by=getattr(user, "id", None), requested_by_name=name,
                decided_by=getattr(user, "id", None), decided_by_name=name, decided_at=now,
                decision_note=label))
    except Exception:  # noqa: BLE001 — history must not undo the correction
        log.warning("invoice amount history not written invoice=%s", inv.id, exc_info=True)
    try:
        from services.billing_rules import invoice_customer_id
        from models import Project, PurchaseOrder

        project = inv.project or db.get(Project, inv.project_id)
        po = inv.po or (db.get(PurchaseOrder, inv.po_id) if inv.po_id else None)
        cid = invoice_customer_id(getattr(project, "customer_id", None), getattr(po, "customer_id", None))
        if cid:
            from services.customer_activity import record
            record(db, cid, "INVOICE_AMOUNTS_CORRECTED" if label == "corrected" else "INVOICE_AMOUNTS_RESTORED",
                   f"{inv.invoice_number}: total ₹{before.get('grand_total') or 0:,.2f} → "
                   f"₹{after.get('grand_total') or 0:,.2f} ({'corrected by hand' if label == 'corrected' else 'correction undone'}). "
                   f"Reason: {reason}",
                   entity="invoice", entity_id=inv.id, subject=inv.invoice_number,
                   changes=changes["amounts"], user=user)
    except Exception:  # noqa: BLE001
        log.warning("invoice amount activity not written invoice=%s", inv.id, exc_info=True)


def _clean_reason(reason: str | None) -> str:
    reason = (reason or "").strip()
    if len(reason) < MIN_REASON:
        raise AmountsError(f"Give a reason of at least {MIN_REASON} characters.")
    return reason


def correct_amounts(db: Session, inv, *, sub_total, cgst, sgst, igst, round_off, reason: str, user) -> dict:
    """Write the typed amounts onto the invoice. Raises AmountsError / AmountsConflict."""
    from services import tax

    reason = _clean_reason(reason)
    f = figures(sub_total, cgst, sgst, igst, round_off)
    why = problems(f)
    if why:
        raise AmountsError(why)

    before = _stored(inv)
    previous = (inv.amount_override or {}).get("previous") or before   # Undo goes to the ORIGINAL
    old_sub = _d(inv.sub_total)
    _po_move(db, inv, old_sub, f["sub_total"])

    lines = sorted(inv.lines or [], key=lambda l: l.s_no or 0)
    for line, amount in zip(lines, spread_on_lines([l.amount for l in lines], f["sub_total"])):
        line.amount = amount

    now = datetime.now(timezone.utc)
    inv.amount_override = {
        "sub_total": float(f["sub_total"]), "cgst": float(f["cgst"]), "sgst": float(f["sgst"]),
        "igst": float(f["igst"]), "total_gst": float(f["total_gst"]),
        "round_off": None if f["round_off"] is None else float(f["round_off"]),
        "grand_total": float(f["grand_total"]),
        "reason": reason, "by": getattr(user, "id", None),
        "by_name": getattr(user, "full_name", None) or getattr(user, "username", None),
        "at": now.isoformat(), "previous": previous,
    }
    inv.sub_total = f["sub_total"]
    inv.tax_amount = f["total_gst"]
    inv.round_off = f["round_off"]
    inv.grand_total = f["grand_total"]
    tax.refresh_invoice_balance(inv)
    db.flush()
    after = _stored(inv)
    _history(db, inv, before, after, reason, user, "corrected")
    excess = _received(inv) - f["grand_total"]
    return {
        "before": before, "after": after,
        "excess_received": float(excess) if excess > 0 else 0.0,
        "difference": float(f["grand_total"] - _d(before["grand_total"])),
    }


def undo_correction(db: Session, inv, *, reason: str, user) -> dict:
    """Put back the amounts from before the first correction."""
    from services import tax

    ov = inv.amount_override
    if not ov:
        raise AmountsConflict("This invoice's amounts were not corrected by hand.")
    reason = _clean_reason(reason)
    prev = ov.get("previous") or {}
    before = _stored(inv)
    new_sub = _d(prev.get("sub_total"))
    _po_move(db, inv, _d(inv.sub_total), new_sub)
    amounts = prev.get("lines") or {}
    for line in inv.lines or []:
        if str(line.id) in amounts and amounts[str(line.id)] is not None:
            line.amount = _d(amounts[str(line.id)])
    inv.amount_override = None
    inv.sub_total = new_sub
    inv.tax_amount = _d(prev.get("tax_amount"))
    inv.round_off = None if prev.get("round_off") is None else _d(prev.get("round_off"))
    inv.grand_total = _d(prev.get("grand_total"))
    tax.refresh_invoice_balance(inv)
    db.flush()
    after = _stored(inv)
    _history(db, inv, before, after, reason, user, "restored")
    return {"before": before, "after": after}
