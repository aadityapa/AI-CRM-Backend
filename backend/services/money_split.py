"""Where every invoice's money stands, split into bank and TDS (6 Nov 2026).

User ask: the CEO Finance tab's "How the year unfolded" reads in these words —
Revenue (Ex. Tax) · Revenue (Inc Tax) · Receivable Bank · Receivable TDS ·
Received Bank · Received TDS · Due Bank · Due TDS · Total Due · Predicted
revenue (project count).

The rule, per Tax invoice, counted in the invoice's WORK month (the dashboard's
month rule — `revenue_report.work_date`):

* Revenue (Ex. Tax)  = sub_total (value before GST).
* Revenue (Inc Tax)  = grand_total (what the invoice asks for, GST included).
* Receivable TDS     = the TDS the customer deducted, as booked on the invoice
                       (`TdsRecord.tds_amount`). An invoice still OPEN with no TDS
                       booked yet is expected to have TDS deducted at Settings ▸
                       `finance.tds_rate_percent` (default 10 %) on the value before
                       GST — never more than what is still unpaid. A fully paid
                       invoice with no TDS booked had none.
* Receivable Bank    = Revenue (Inc Tax) − Receivable TDS (the cash the customer
                       should send).
* Received Bank      = cash recorded against the invoice (InvoicePayment).
* Received TDS       = TDS the customer has deposited and Finance marked received
                       (Form 16A — `TdsRecord.tds_paid`).
* Due Bank           = Receivable Bank − Received Bank, never below 0 and never
                       above the invoice's open balance (a credit note lowers it).
* Due TDS            = Receivable TDS − Received TDS ("pending from client").
* Total Due          = Due Bank + Due TDS.

20 Nov 2026 (CEO ask: "after paid / partially paid the dashboard should move the
same as Revenue (Ex. Tax)") — two words on the before-GST basis, so they always add
up to Revenue (Ex. Tax):

* Due (Ex. Tax)      = the invoice's open balance × (sub_total ÷ grand_total);
                       0 once the invoice reads Paid (cash, TDS deducted, a
                       settlement — whatever closed it).
* Received (Ex. Tax) = Revenue (Ex. Tax) − Due (Ex. Tax). A fully paid invoice
                       counts its whole value before GST; a partly paid one its share.

30 Nov 2026 (0168): when every cash payment of the invoice records what it paid for
(`invoice_payments.gst_part`, `services/payment_split`), Due (Ex. Tax) is exact —
value before GST − its cash − TDS deducted — so a customer who paid only the GST
reads the whole value before GST due. Older payments keep the pro-rata estimate.

15 Dec 2026 (user rule): an invoice reaches Due only once Sales has confirmed the
customer approved it (`invoices.customer_approved_at`). Until then its Due Bank,
Due TDS, Total Due and Due (Ex. Tax) read 0 and the same money is reported as
`awaiting_approval` (with GST) / `awaiting_approval_ex` (before GST) — shown beside
Due, never inside it. Revenue and Receivable still count from the day the tax
invoice is generated. An invoice that already has cash or TDS booked counts as
approved (money in means the customer accepted it). A row with no
`customer_approved` key (an older caller) counts as approved.

Everything except `tds_by_invoice` is PURE.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

KEYS = ("revenue_ex", "revenue_inc", "receivable_bank", "receivable_tds", "received_bank",
        "received_tds", "due_bank", "due_tds", "total_due", "expected_tds",
        "received_ex", "due_ex", "awaiting_approval", "awaiting_approval_ex",
        # 18 Dec 2026 — revenue of invoices the customer has approved (the Customer
        # Ledger's "Customer approved" view): value before GST / with GST.
        "approved_ex", "approved_inc",
        # 18 Dec 2026 (later) — Due the way the Customer Ledger counts it:
        # `due_balance` = the invoice's open balance (cash still to collect; TDS the
        # customer already deducted is settled) and `tds_cert_pending` = TDS deducted
        # whose Form 16A has not come. due_balance + tds_cert_pending = total_due.
        "due_balance", "tds_cert_pending",
        # 18 Dec 2026 (evening) — the Customer Ledger's own arithmetic on approved
        # invoices: Grand Total − (cash + TDS deducted + adjusted) = Balance.
        # `approved_received` = everything that settled them, `approved_cash` the bank
        # part, `approved_tds` the TDS the customer deducted, `approved_due` the balance.
        "approved_received", "approved_cash", "approved_tds", "approved_due",
        # 18 Dec 2026 (night): Form 16A received on approved invoices (the ledger's "TDS received").
        "approved_tds_received")

#: The keys that move to "awaiting approval" while the customer has not approved.
DUE_KEYS = ("due_bank", "due_tds", "total_due", "due_ex", "expected_tds", "due_balance", "tds_cert_pending")


def is_customer_approved(inv: dict) -> bool:
    """Sales confirmed the customer's approval (`customer_approved_at`). A row that
    does not carry the flag counts as approved (older callers). PURE."""
    return inv.get("customer_approved") is not False


def counts_as_due(inv: dict, cash: float = 0.0, tds_booked: float = 0.0) -> bool:
    """True when the invoice's open money belongs in Due (15 Dec 2026): the customer
    approved it, money is already in, or the caller does not know. PURE."""
    if inv.get("customer_approved") is not False:
        return True
    return _f(cash) > 0.005 or _f(tds_booked) > 0.005


def ex_tax_split(sub_total: float, grand_total: float, balance: float, paid_in_full: bool) -> tuple[float, float]:
    """(received_ex, due_ex) — the invoice's value before GST split into what is
    settled and what is still open; the two always add up to sub_total. PURE."""
    sub, grand = max(0.0, _f(sub_total)), max(0.0, _f(grand_total))
    if paid_in_full or sub <= 0:
        return round(sub, 2), 0.0
    share = (sub / grand) if grand > 0 else 1.0
    due = round(min(sub, max(0.0, _f(balance)) * share), 2)
    return round(sub - due, 2), due


def _f(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def expected_tds_rate() -> float:
    """Settings ▸ Finance ▸ TDS rate (%) as a fraction. Never raises."""
    try:
        from services.org_settings import setting

        pct = float(setting("finance.tds_rate_percent") or 10)
    except Exception:  # noqa: BLE001
        pct = 10.0
    return max(0.0, min(pct, 30.0)) / 100.0


def exact_due_ex(sub_total: float, cash: float, gst_cash: float, tds_booked: float,
                 balance: float, paid_in_full: bool) -> tuple[float, float]:
    """(received_ex, due_ex) when the payments' GST part is known (0168). PURE."""
    sub = max(0.0, _f(sub_total))
    if paid_in_full or sub <= 0:
        return round(sub, 2), 0.0
    base_in = max(0.0, _f(cash) - _f(gst_cash)) + max(0.0, _f(tds_booked))
    due = round(min(sub, max(0.0, sub - base_in), max(0.0, _f(balance))), 2)
    return round(sub - due, 2), due


def invoice_money(inv: dict, cash: float, tds: dict | None, rate: float,
                  gst_cash: float | None = None) -> dict:
    """One invoice's split. `tds` = {"amount": booked, "received": Form 16A in};
    `gst_cash` = the GST part of the cash when every payment records it. PURE."""
    ex, inc = _f(inv.get("sub_total")), _f(inv.get("grand_total"))
    balance = max(0.0, _f(inv.get("balance")))
    paid_in_full = str(inv.get("status") or "").lower() == "paid"
    booked = _f((tds or {}).get("amount"))
    tds_in = _f((tds or {}).get("received"))
    expected = 0.0
    if booked > 0:
        rec_tds = booked
    elif not paid_in_full and balance > 0.5:
        expected = min(round(ex * rate, 2), max(0.0, inc - cash))
        rec_tds = expected
    else:
        rec_tds = 0.0
    rec_bank = max(0.0, inc - rec_tds)
    due_bank = max(0.0, min(rec_bank - cash, balance if booked > 0 or paid_in_full else balance - expected))
    if paid_in_full:
        due_bank = 0.0
    due_tds = max(0.0, rec_tds - tds_in)
    if gst_cash is not None:
        received_ex, due_ex = exact_due_ex(ex, cash, gst_cash, booked, balance, paid_in_full)
    else:
        received_ex, due_ex = ex_tax_split(ex, inc, balance, paid_in_full)
    out = {
        "received_ex": received_ex, "due_ex": due_ex,
        "revenue_ex": ex, "revenue_inc": inc,
        "receivable_bank": rec_bank, "receivable_tds": rec_tds,
        "received_bank": cash, "received_tds": min(tds_in, rec_tds),
        "due_bank": due_bank, "due_tds": due_tds, "total_due": due_bank + due_tds,
        "expected_tds": expected,
        "due_balance": due_bank + expected,
        "tds_cert_pending": max(0.0, due_tds - expected),
        "awaiting_approval": 0.0, "awaiting_approval_ex": 0.0,
        "approved_ex": ex if is_customer_approved(inv) else 0.0,
        "approved_inc": inc if is_customer_approved(inv) else 0.0,
    }
    if is_customer_approved(inv):
        open_bal = 0.0 if paid_in_full else min(balance, inc)
        out["approved_due"] = open_bal
        out["approved_received"] = max(0.0, inc - open_bal)
        out["approved_cash"] = min(cash, out["approved_received"])
        out["approved_tds"] = min(booked, max(0.0, out["approved_received"] - out["approved_cash"]))
        out["approved_tds_received"] = max(0.0, float(tds_in or 0.0))
    else:
        out.update({"approved_due": 0.0, "approved_received": 0.0, "approved_cash": 0.0, "approved_tds": 0.0,
                    "approved_tds_received": 0.0})
    if not counts_as_due(inv, cash, booked):
        out["awaiting_approval"] = out["total_due"]
        out["awaiting_approval_ex"] = out["due_ex"]
        for k in DUE_KEYS:
            out[k] = 0.0
    return out


def money_by_month(months, invoices: list[dict], payments: list[dict],
                   tds: dict[int, dict], rate: float) -> dict[str, dict]:
    """{month key: {KEYS…}} over the invoices counted in each month. PURE.

    `payments` are the rows `revenue_report._payments_in_window` returns (mapped
    cash only — money still on account is not received against any invoice)."""
    cash_by: dict[int, float] = defaultdict(float)
    gst_by: dict[int, float | None] = {}
    for p in payments:
        if p.get("invoice_id") and not p.get("on_account"):
            iid = p["invoice_id"]
            cash_by[iid] += _f(p.get("amount"))
            prev = gst_by.get(iid, 0.0)
            # One payment with no split (before 0168) → the estimate for that invoice.
            gst_by[iid] = None if prev is None or p.get("gst_part") is None else prev + _f(p.get("gst_part"))
    out: dict[str, dict] = {}
    for m in months:
        acc = {k: 0.0 for k in KEYS}
        n = ok = 0
        for inv in invoices:
            d = inv.get("invoice_date")
            if not d or not (m.start <= d <= m.end):
                continue
            n += 1
            ok += 1 if is_customer_approved(inv) else 0
            row = invoice_money(inv, cash_by.get(inv["id"], 0.0), tds.get(inv["id"]), rate,
                                gst_by.get(inv["id"]) if inv["id"] in gst_by else None)
            for k in KEYS:
                acc[k] += row[k]
        out[m.key] = {**{k: round(v, 2) for k, v in acc.items()}, "invoices": n,
                      "approved_invoices": ok}
    return out


def totals(rows: list[dict]) -> dict:
    """Sum of the month rows' money keys. PURE."""
    return {k: round(sum(_f(r.get(k)) for r in rows), 2) for k in KEYS}


def tds_by_invoice(db: Session, invoice_ids: list[int]) -> dict[int, dict]:
    """{invoice id: {amount, received}} from TdsRecord. Never raises."""
    if not invoice_ids:
        return {}
    from models import TdsRecord

    out: dict[int, dict] = {}
    try:
        with db.begin_nested():
            for iid, amount, paid in db.execute(
                    select(TdsRecord.invoice_id, TdsRecord.tds_amount, TdsRecord.tds_paid)
                    .where(TdsRecord.invoice_id.in_(list(set(invoice_ids))))).all():
                out[iid] = {"amount": _f(amount), "received": _f(paid)}
    except Exception:  # noqa: BLE001
        return {}
    return out


def gst_cash_by_invoice(db: Session, invoice_ids: list[int]) -> dict[int, float | None]:
    """{invoice id: GST part of its cash} — None when any payment predates 0168
    (or there is no payment). Never raises."""
    if not invoice_ids:
        return {}
    from models import InvoicePayment

    out: dict[int, float | None] = {}
    try:
        with db.begin_nested():
            for iid, gp in db.execute(select(InvoicePayment.invoice_id, InvoicePayment.gst_part)
                                      .where(InvoicePayment.invoice_id.in_(list(set(invoice_ids))))).all():
                prev = out.get(iid, 0.0)
                out[iid] = None if prev is None or gp is None else prev + _f(gp)
    except Exception:  # noqa: BLE001
        return {}
    return out


def comparison_partial(previous_start: date) -> bool:
    """True when the comparison period starts before the work month Orbit has
    data from (Settings ▸ Billing ▸ Data starts from) — "+525 % vs last FY"
    then compares a full year with a few months. Never raises."""
    try:
        from services.billing_rules import data_start_date

        return previous_start < data_start_date()
    except Exception:  # noqa: BLE001
        return False
