"""Customer Ledger — one line per issued tax invoice, by invoice date (27 Nov 2026).

User ask (a CA's view): "separate the Customer Ledger; columns Invoice Date ·
Invoice No. · Basic · GST · Grand Total · Received Amount · TDS; based on the
invoice date mentioned on the invoice; every filter we may need."

What a line is
--------------
Every ISSUED tax invoice (never a Proforma — it is not an invoice) dated in the
window, with the money that stands against it TODAY:

* basic        = `sub_total` (the value before GST)
* cgst / sgst / igst  = the stored `tax_amount` split by the buyer's state —
                 intra-state (buyer state = Karnex's) → CGST + SGST half each,
                 else IGST; an invoice whose amounts Admin typed by hand
                 (`amount_override`) keeps the typed split
* round_off, grand_total (what the customer owes on the face of the invoice)
* received     = cash mapped to the invoice (`paid_amount`), and when it last came
* tds_deducted = the TDS booked on it; tds_received = Form 16A credit in;
                 tds_pending = the rest
* adjusted     = settled in full by Finance / Admin (0154) — never cash
* balance      = grand_total − received − tds_deducted − adjusted (the invoice's own
                 `balance_amount`, which the payment paths keep)
* status       = `billing_rules.invoice_status` (overdue · due soon · not due ·
                 paid · TDS pending · …) with the effective due date and days late

Opening balance = the balance still open on invoices dated BEFORE the window
(invoice-date basis, so the statement ties up like a CA's: opening + billed −
received − TDS − adjusted = closing).

Filters (`LedgerFilters`): customer · branch (0 = none on record) · project ·
employee · PO · Sales owner · invoice-date window (`date_from` / `date_to` — the
page offers FY / quarter / month / custom) · due-date window · status keys ·
stage keys · GST type (intra / inter) · TDS state (none · pending · received) ·
amount range on the grand total · days late at least · with / without IRN ·
customer approved yes / no · search (invoice / PI / PO number, project, employee,
customer). Everything in Python over the window's invoices (a book of hundreds a
month), facets through `invoice_facets` and `billing_rules` so every figure is
the one the Invoices tabs and the CEO dashboard print.
"""
from __future__ import annotations

import csv
import io
import logging
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from models import Customer, Invoice, InvoicePayment, Opportunity, Project, PurchaseOrder, TdsRecord
from models.finance import InvoiceKind
from services import billing_rules

log = logging.getLogger("karnex.crm.customer_ledger")

ZERO = Decimal("0")
SELLER_STATE_CODE = "27"
DEFAULT_TERMS_DAYS = billing_rules.DEFAULT_TERMS_DAYS
GST_TYPES = ("intra", "inter")
TDS_STATES = ("none", "pending", "received", "booked")
SORTS = ("date", "date_desc", "number", "customer", "grand", "balance", "days_late")
#: Columns in the CA's order — key · label · money? (2 Dec 2026: Customer, Branch,
#: Project, Due date, Days late, Status, GST type, IRN and Customer approved left the
#: page and the exports — they stay as FILTERS and on every row of the payload.)
COLUMNS: tuple[tuple[str, str, bool], ...] = (
    ("invoice_date", "Invoice Date", False),
    ("invoice_number", "Invoice No.", False),
    ("employee", "Employee", False),
    ("po_number", "PO No.", False),
    ("month_label", "Work month", False),
    ("basic", "Basic", True),
    ("cgst", "CGST", True),
    ("sgst", "SGST", True),
    ("igst", "IGST", True),
    ("gst", "GST", True),
    ("round_off", "Round off", True),
    ("grand_total", "Grand Total", True),
    ("received", "Received Amount", True),
    ("received_on", "Received on", False),
    ("tds_deducted", "TDS", True),
    ("tds_received", "TDS received (16A)", True),
    ("tds_pending", "TDS pending", True),
    ("adjusted", "Adjusted", True),
    ("balance", "Balance", True),
)
#: Printed after Balance in an "all invoices" export only (16 Dec 2026), so Finance
#: can see which lines the customer has not approved yet.
APPROVAL_COLUMN = ("approval_label", "Customer approval", False)
#: The three views of the approval switch — key → the words the export carries.
APPROVAL_VIEWS = {None: "All invoices", True: "Customer approved invoices",
                  False: "Invoices NOT yet approved by the customer"}


def export_columns(approval_column: bool = False) -> tuple[tuple[str, str, bool], ...]:
    """PURE."""
    return COLUMNS + ((APPROVAL_COLUMN,) if approval_column else ())


def approval_summary(rows: list[dict]) -> dict:
    """Invoices · grand total · balance for all / approved / not approved. PURE."""
    def part(rs: list[dict]) -> dict:
        return {"invoices": len(rs), "grand_total": round(sum(_num(r["grand_total"]) for r in rs), 2),
                "balance": round(sum(_num(r["balance"]) for r in rs), 2)}
    return {"all": part(rows), "approved": part([r for r in rows if r["customer_approved"]]),
            "not_approved": part([r for r in rows if not r["customer_approved"]])}


def _d(v) -> Decimal:
    try:
        return Decimal(str(v or 0))
    except Exception:  # noqa: BLE001
        return ZERO


def _num(v) -> float:
    return float(_d(v))


def _iso(v) -> str | None:
    return v.isoformat() if isinstance(v, date) else None


@dataclass
class LedgerFilters:
    customer_id: int | None = None
    branch_id: int | None = None          # 0 = no branch on record
    project_id: int | None = None
    employee_id: int | None = None
    po_id: int | None = None
    owner_id: int | None = None
    date_from: date | None = None
    date_to: date | None = None
    due_from: date | None = None
    due_to: date | None = None
    status: tuple[str, ...] = ()
    stage: tuple[str, ...] = ()
    gst_type: str | None = None
    tds: str | None = None
    amount_min: Decimal | None = None
    amount_max: Decimal | None = None
    days_late_min: int | None = None
    irn: bool | None = None
    approved: bool | None = None
    search: str = ""
    sort: str = "date"
    extra: dict = field(default_factory=dict)


def gst_split(tax_amount, intra: bool | None, override: dict | None = None) -> dict:
    """{cgst, sgst, igst, gst_type} from the stored GST and the buyer's state;
    a typed override wins. `intra` None (no state on record) reads as IGST-less
    "unknown" split: the GST stays one figure. PURE."""
    if override:
        c, s, i = _d(override.get("cgst")), _d(override.get("sgst")), _d(override.get("igst"))
        if c + s + i > 0:
            return {"cgst": c, "sgst": s, "igst": i, "gst_type": "inter" if i > 0 else "intra"}
    tax = _d(tax_amount)
    if intra is True:
        half = (tax / 2).quantize(Decimal("0.01"))
        return {"cgst": half, "sgst": tax - half, "igst": ZERO, "gst_type": "intra"}
    if intra is False:
        return {"cgst": ZERO, "sgst": ZERO, "igst": tax, "gst_type": "inter"}
    return {"cgst": ZERO, "sgst": ZERO, "igst": ZERO, "gst_type": "unknown"}


def buyer_state(inv: Invoice) -> str | None:
    """The buyer's state code: the invoice's own, else the frozen party snapshot
    (its state code, else the GSTIN's first two digits). PURE."""
    code = (getattr(inv, "buyer_state_code", None) or "").strip()
    if code:
        return code
    snap = getattr(inv, "party_snapshot", None) or {}
    billing = snap.get("billing") if isinstance(snap, dict) else None
    if isinstance(billing, dict):
        for k in ("state_code", "gst_state_code"):
            v = str(billing.get(k) or "").strip()
            if v:
                return v[:2]
        g = str(billing.get("gstin") or billing.get("gst_number") or "").strip()
        if len(g) >= 2 and g[:2].isdigit():
            return g[:2]
    return None


def parse_csv(raw: str | None, allowed: tuple[str, ...] | None = None, what: str = "value") -> tuple[str, ...]:
    """CSV → tuple, each checked against `allowed` (400 otherwise). PURE."""
    out = tuple(x.strip() for x in str(raw or "").split(",") if x.strip())
    if allowed is not None:
        bad = [x for x in out if x not in allowed]
        if bad:
            raise HTTPException(status_code=400, detail=f"Unknown {what}: {', '.join(bad)}")
    return out


# ------------------------------------------------------------------ loading

def _invoice_rows(db: Session, f: LedgerFilters, *, before: bool = False) -> list[tuple]:
    """Issued tax invoices in SQL: customer (PO's, else project's), optional
    project / PO / branch-less narrowing, and the invoice-date window. `before`
    = the invoices dated before `date_from` (for the opening balance)."""
    stmt = (select(Invoice, Project, PurchaseOrder)
            .outerjoin(Project, Project.id == Invoice.project_id)
            .outerjoin(PurchaseOrder, PurchaseOrder.id == Invoice.po_id)
            .where(Invoice.kind != InvoiceKind.PROFORMA.value))
    if f.customer_id:
        stmt = stmt.where(billing_rules.invoice_customer_clause(f.customer_id))
    if f.project_id:
        stmt = stmt.where(Invoice.project_id == f.project_id)
    if f.po_id:
        stmt = stmt.where(Invoice.po_id == f.po_id)
    if before:
        if f.date_from is None:
            return []
        stmt = stmt.where(Invoice.invoice_date < f.date_from)
    else:
        if f.date_from is not None:
            stmt = stmt.where(Invoice.invoice_date >= f.date_from)
        if f.date_to is not None:
            stmt = stmt.where(Invoice.invoice_date <= f.date_to)
    return db.execute(stmt.order_by(Invoice.invoice_date, Invoice.id)).all()


def _names(db: Session, rows) -> dict:
    cust_ids = {r[2].customer_id for r in rows if r[2] is not None} | {r[1].customer_id for r in rows if r[1] is not None}
    customers = {c.id: c for c in db.execute(select(Customer).where(Customer.id.in_(cust_ids or [-1]))).scalars().all()}
    opp_ids = {r[1].opportunity_id for r in rows if r[1] is not None and getattr(r[1], "opportunity_id", None)}
    owners = dict(db.execute(select(Opportunity.id, Opportunity.created_by)
                             .where(Opportunity.id.in_(opp_ids or [-1]))).all()) if opp_ids else {}
    owner_names: dict[int, str] = {}
    if owners:
        try:
            from services.revenue_report import _user_names
            owner_names = _user_names(db, {v for v in owners.values() if v})
        except Exception:  # noqa: BLE001
            owner_names = {}
    return {"customers": customers, "owners": owners, "owner_names": owner_names}


def _money(db: Session, inv_ids: list[int]) -> tuple[dict, dict]:
    """Latest cash date per invoice + the TDS record per invoice. Two queries."""
    if not inv_ids:
        return {}, {}
    last_paid = dict(db.execute(
        select(InvoicePayment.invoice_id, func.max(InvoicePayment.payment_date))
        .where(InvoicePayment.invoice_id.in_(inv_ids)).group_by(InvoicePayment.invoice_id)).all())
    tds = {t.invoice_id: t for t in db.execute(select(TdsRecord).where(TdsRecord.invoice_id.in_(inv_ids))).scalars().all()}
    return last_paid, tds


def _line(inv: Invoice, prj, po, facets: dict, names: dict, last_paid: dict, tds_by: dict, today: date) -> dict:
    cust_id = billing_rules.invoice_customer_id(getattr(prj, "customer_id", None), getattr(po, "customer_id", None))
    cust = names["customers"].get(cust_id)
    fac = facets.get(inv.id) or {}
    override = getattr(inv, "amount_override", None) or None
    state = buyer_state(inv)
    split = gst_split(inv.tax_amount, (state == SELLER_STATE_CODE) if state else None,
                      override if isinstance(override, dict) else None)
    # 18 Dec 2026 — the ledger is our books, so a dollar invoice is counted in
    # RUPEES at the rate Finance typed on it (the rupee copy of the invoice).
    # The dollar figures stay on the row as `foreign` for the screen to name.
    from services import currency as _cur
    code = _cur.currency_of(inv)
    fx = _cur.books_factor(inv)
    foreign = _cur.is_foreign(code)

    def inr(v) -> Decimal:
        return (_d(v) * fx).quantize(Decimal("0.01")) if foreign else _d(v)

    split = {**split, "cgst": inr(split["cgst"]), "sgst": inr(split["sgst"]), "igst": inr(split["igst"])}
    t = tds_by.get(inv.id)
    tds_deducted = inr(inv.tds_deducted) if _d(inv.tds_deducted) > 0 else (inr(t.tds_amount) if t else ZERO)
    tds_received = inr(t.tds_paid) if t else ZERO
    tds_pending = max(tds_deducted - tds_received, ZERO)
    adjusted = inr(getattr(inv, "settled_adjustment", 0))
    received = inr(inv.paid_amount)
    balance = inr(inv.balance_amount)
    due = billing_rules.effective_due(inv.due_date, inv.invoice_date)
    days_late = billing_rules.days_late(inv.due_date, inv.invoice_date, today) if balance > 0 else 0
    stage = billing_rules.stage_of_invoice(inv)
    status_key = billing_rules.invoice_status(
        stage=stage, returned=inv.returned_at is not None, tds_pending=tds_pending > 0,
        due=inv.due_date, invoice_date=inv.invoice_date, today=today)
    status = {"key": status_key, "label": billing_rules.STATUS_LABELS.get(status_key, status_key)}
    owner_id = names["owners"].get(getattr(prj, "opportunity_id", None)) if prj is not None else None
    return {
        "invoice_id": inv.id, "invoice_date": _iso(inv.invoice_date), "invoice_number": inv.invoice_number,
        "proforma_number": inv.proforma_number,
        "customer_id": cust_id, "customer": (cust.name if cust else None),
        "customer_legal": (getattr(cust, "legal_entity_name", None) if cust else None),
        "branch_id": fac.get("branch_id"), "branch": fac.get("branch_name"),
        "project_id": inv.project_id, "project": getattr(prj, "name", None),
        "employee_id": fac.get("employee_id"), "employee": fac.get("employee"),
        "po_id": inv.po_id, "po_number": getattr(po, "po_number", None),
        "month": fac.get("month"), "month_label": fac.get("month_label"), "period_label": fac.get("period_label"),
        "owner_id": owner_id, "owner": names["owner_names"].get(owner_id) if owner_id else None,
        "basic": _num(inr(inv.sub_total)), "cgst": _num(split["cgst"]), "sgst": _num(split["sgst"]),
        "igst": _num(split["igst"]), "gst": _num(inr(inv.tax_amount)), "gst_type": split["gst_type"],
        "round_off": _num(inr(inv.round_off)) if inv.round_off is not None else 0.0,
        "grand_total": _num(inr(inv.grand_total)),
        "currency": code,
        "foreign": ({"currency": code, "rate": _num(fx) if getattr(inv, "exchange_rate", None) else None,
                     "grand_total": _num(inv.grand_total), "balance": _num(inv.balance_amount)}
                    if foreign else None),
        "received": _num(received), "received_on": _iso(last_paid.get(inv.id)),
        "tds_deducted": _num(tds_deducted), "tds_received": _num(tds_received), "tds_pending": _num(tds_pending),
        "tds_rate": _num(t.tds_rate) if t and t.tds_rate is not None else None,
        "tds_section": getattr(t, "section", None) if t else None,
        "adjusted": _num(adjusted), "balance": _num(balance),
        "due_date": _iso(due), "days_late": days_late,
        "status_key": status["key"], "status_label": status["label"], "stage": stage,
        "irn": bool(inv.irn_number), "customer_approved": inv.customer_approved_at is not None,
        "approval_label": "Approved" if inv.customer_approved_at is not None else "Not approved",
        "settled": adjusted > 0,
    }


# ------------------------------------------------------------------ filters (PURE)

def keep(row: dict, f: LedgerFilters) -> bool:
    """Whether a line passes the Python-side filters. PURE."""
    if f.branch_id is not None:
        if f.branch_id == 0:
            if row["branch_id"]:
                return False
        elif row["branch_id"] != f.branch_id:
            return False
    if f.employee_id and row["employee_id"] != f.employee_id:
        return False
    if f.owner_id and row["owner_id"] != f.owner_id:
        return False
    if f.status and row["status_key"] not in f.status:
        return False
    if f.stage and row["stage"] not in f.stage:
        return False
    if f.gst_type and row["gst_type"] != f.gst_type:
        return False
    if f.tds:
        has = row["tds_deducted"] > 0
        want = {"none": not has, "booked": has, "pending": has and row["tds_pending"] > 0,
                "received": has and row["tds_pending"] <= 0}[f.tds]
        if not want:
            return False
    if f.amount_min is not None and _d(row["grand_total"]) < f.amount_min:
        return False
    if f.amount_max is not None and _d(row["grand_total"]) > f.amount_max:
        return False
    if f.days_late_min is not None and (row["days_late"] or 0) < f.days_late_min:
        return False
    if f.due_from is not None and (row["due_date"] or "") < f.due_from.isoformat():
        return False
    if f.due_to is not None and (row["due_date"] or "9999") > f.due_to.isoformat():
        return False
    if f.irn is not None and row["irn"] != f.irn:
        return False
    if f.approved is not None and row["customer_approved"] != f.approved:
        return False
    q = " ".join(str(f.search or "").lower().split())
    if q:
        hay = " ".join(str(row.get(k) or "") for k in ("invoice_number", "proforma_number", "po_number", "project",
                                                         "employee", "customer", "customer_legal", "branch",
                                                         "month_label")).lower()
        if not all(w in hay for w in q.split()):
            return False
    return True


def sort_rows(rows: list[dict], sort: str) -> list[dict]:
    """PURE."""
    keys = {
        "date": lambda r: (r["invoice_date"] or "", r["invoice_id"]),
        "date_desc": lambda r: (r["invoice_date"] or "", r["invoice_id"]),
        "number": lambda r: (r["invoice_number"] or "").lower(),
        "customer": lambda r: ((r["customer"] or "").lower(), r["invoice_date"] or ""),
        "grand": lambda r: -(r["grand_total"] or 0),
        "balance": lambda r: -(r["balance"] or 0),
        "days_late": lambda r: -(r["days_late"] or 0),
    }
    if sort not in keys:
        raise HTTPException(status_code=400, detail=f"sort must be one of {', '.join(SORTS)}")
    return sorted(rows, key=keys[sort], reverse=(sort == "date_desc"))


MONEY_KEYS = ("basic", "cgst", "sgst", "igst", "gst", "round_off", "grand_total", "received",
              "tds_deducted", "tds_received", "tds_pending", "adjusted", "balance")


def totals(rows: list[dict]) -> dict:
    """Σ of every money column + counts. PURE."""
    out = {k: round(sum(float(r.get(k) or 0) for r in rows), 2) for k in MONEY_KEYS}
    out["invoices"] = len(rows)
    out["paid"] = sum(1 for r in rows if r["status_key"] in ("paid", "paid_tds_pending"))
    out["overdue"] = sum(1 for r in rows if r["status_key"] == "overdue")
    out["overdue_amount"] = round(sum(float(r["balance"] or 0) for r in rows if r["status_key"] == "overdue"), 2)
    out["collected"] = round(out["received"] + out["tds_deducted"] + out["adjusted"], 2)
    out["collection_pct"] = round(out["collected"] / out["grand_total"] * 100, 1) if out["grand_total"] else None
    return out


def group_rows(rows: list[dict], by: str) -> list[dict]:
    """Rows grouped by customer / branch / project / employee / month with totals. PURE."""
    key = {"customer": lambda r: (r["customer_id"] or 0, r["customer"] or "—"),
           "branch": lambda r: (r["branch_id"] or 0, r["branch"] or "No branch on record"),
           "project": lambda r: (r["project_id"] or 0, r["project"] or "—"),
           "employee": lambda r: (r["employee_id"] or 0, r["employee"] or "No employee named"),
           "month": lambda r: (r["month"] or "", r["month_label"] or "—"),
           "owner": lambda r: (r["owner_id"] or 0, r["owner"] or "—")}.get(by)
    if key is None:
        return []
    acc: dict = {}
    for r in rows:
        k = key(r)
        acc.setdefault(k, []).append(r)
    out = [{"key": k[0], "label": k[1], "rows": v, "totals": totals(v)} for k, v in acc.items()]
    out.sort(key=lambda g: -(g["totals"]["grand_total"] or 0))
    return out


def opening_balance(before_rows: list[dict]) -> dict:
    """What was still open on invoices dated before the window. PURE."""
    return {"invoices": len(before_rows),
            "billed": round(sum(r["grand_total"] for r in before_rows), 2),
            "balance": round(sum(r["balance"] for r in before_rows), 2),
            # TDS still pending from the client on those earlier invoices (17 Dec 2026).
            "tds_pending": round(sum(float(r.get("tds_pending") or 0) for r in before_rows), 2)}


def tds_closing(opening: dict, tot: dict, with_opening: bool = True) -> dict:
    """TDS the way Finance reads its "TDS receivable" account (17 Dec 2026). PURE.

    Opening TDS pending from the client (earlier invoices) + TDS deducted on the
    invoices shown − TDS received (Form 16A / 26AS) on them = closing TDS still
    pending from the client. As with the balance, money is as of today."""
    opening_pending = round(float(opening.get("tds_pending") or 0), 2) if with_opening else 0.0
    deducted = round(float(tot.get("tds_deducted") or 0), 2)
    received = round(float(tot.get("tds_received") or 0), 2)
    return {"opening_pending": opening_pending, "deducted": deducted, "received": received,
            "closing_pending": round(opening_pending + deducted - received, 2)}


def options_of(rows: list[dict]) -> dict:
    """The pickers, from every line of the window (never shrunk by the current filter). PURE."""
    def uniq(key_id, key_name):
        seen: dict = {}
        for r in rows:
            i, n = r.get(key_id), r.get(key_name)
            if i and i not in seen:
                seen[i] = n or f"#{i}"
        return [{"id": i, "name": n} for i, n in sorted(seen.items(), key=lambda x: (x[1] or "").lower())]
    months = sorted({(r["month"], r["month_label"]) for r in rows if r["month"]}, reverse=True)
    return {
        "customers": uniq("customer_id", "customer"),
        "branches": uniq("branch_id", "branch") + ([{"id": 0, "name": "No branch on record"}]
                                                   if any(not r["branch_id"] for r in rows) else []),
        "projects": [{**p, "customer_id": next((r["customer_id"] for r in rows if r["project_id"] == p["id"]), None)}
                     for p in uniq("project_id", "project")],
        "employees": uniq("employee_id", "employee"),
        "pos": uniq("po_id", "po_number"),
        "owners": uniq("owner_id", "owner"),
        "months": [{"key": k, "label": l} for k, l in months],
        "statuses": [{"key": k, "label": l} for k, l in billing_rules.INVOICE_STATUSES if not k.startswith("proforma")],
        "stages": [{"key": k, "label": l} for k, l in billing_rules.INVOICE_STAGES if k != "proforma"],
        "gst_types": [{"key": "intra", "label": "CGST + SGST (intra-state)"}, {"key": "inter", "label": "IGST (inter-state)"}],
        "tds": [{"key": "none", "label": "No TDS booked"}, {"key": "booked", "label": "TDS booked"},
                {"key": "pending", "label": "TDS pending from client"}, {"key": "received", "label": "TDS received (16A)"}],
        "sorts": list(SORTS),
    }


# ------------------------------------------------------------------ the report

def ledger(db: Session, f: LedgerFilters, *, today: date | None = None, group_by: str | None = None,
           page: int = 1, limit: int = 100, export: bool = False) -> dict:
    today = today or date.today()
    from services.invoice_facets import invoice_facets

    rows_sql = _invoice_rows(db, f)
    before_sql = _invoice_rows(db, f, before=True)
    all_inv = [r[0] for r in rows_sql] + [r[0] for r in before_sql]
    facets = invoice_facets(db, all_inv)
    names = _names(db, rows_sql + before_sql)
    last_paid, tds_by = _money(db, [i.id for i in all_inv])
    lines = [_line(inv, prj, po, facets, names, last_paid, tds_by, today) for inv, prj, po in rows_sql]
    before = [_line(inv, prj, po, facets, names, last_paid, tds_by, today) for inv, prj, po in before_sql]
    # The opening balance follows the same non-date filters (branch, employee, …) so
    # opening + billed − money = closing on exactly the lines shown.
    scope = LedgerFilters(**{**f.__dict__, "status": (), "stage": (), "search": "", "amount_min": None,
                             "amount_max": None, "days_late_min": None, "due_from": None, "due_to": None,
                             "tds": None, "gst_type": None, "irn": None})
    before = [r for r in before if keep(r, scope)]
    options = options_of(lines)
    # The approval switch counts every line the OTHER filters keep (16 Dec 2026).
    no_approval = LedgerFilters(**{**f.__dict__, "approved": None})
    approval = approval_summary([r for r in lines if keep(r, no_approval)])
    kept = sort_rows([r for r in lines if keep(r, f)], f.sort)
    tot = totals(kept)
    opening = opening_balance(before)
    closing = round(opening["balance"] + tot["balance"], 2) if f.date_from else tot["balance"]
    out = {
        "window": {"from": _iso(f.date_from), "to": _iso(f.date_to), "as_of": today.isoformat()},
        "opening": opening, "totals": tot, "closing_balance": closing,
        "tds_closing": tds_closing(opening, tot, with_opening=bool(f.date_from)),
        "options": options, "columns": [{"key": k, "label": l, "money": m} for k, l, m in COLUMNS],
        "all_count": len(lines), "approval": approval, "approved_view": f.approved,
    }
    if group_by:
        out["groups"] = group_rows(kept, group_by)
        out["rows"] = kept if export else []
    elif export:
        out["rows"] = kept
    else:
        start = max(page - 1, 0) * limit
        out["rows"] = kept[start:start + limit]
    out["total"] = len(kept)
    out["page"] = page
    out["limit"] = limit
    return out


# ------------------------------------------------------------------ exports

def to_csv(rows: list[dict], approval_column: bool = False) -> str:
    """Formula-neutralised CSV in the column order. PURE."""
    cols = export_columns(approval_column)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([l for _, l, _ in cols])
    for r in rows:
        line = []
        for k, _, money in cols:
            v = r.get(k)
            if money:
                v = f"{float(v or 0):.2f}"
            s = "" if v is None else str(v)
            if s[:1] in ("=", "+", "-", "@"):
                s = "'" + s
            line.append(s)
        w.writerow(line)
    return buf.getvalue()


def to_xlsx(report: dict, title: str, approval_column: bool = False) -> bytes:
    """One sheet — Finance's layout: title, window, the lines, totals; opening
    and closing balance rows."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "Customer Ledger"
    cols = export_columns(approval_column)
    navy = PatternFill("solid", fgColor="1E3A8A")
    white = Font(color="FFFFFF", bold=True)
    bold = Font(bold=True)
    ws.append([title])
    ws["A1"].font = Font(bold=True, size=13)
    w = report["window"]
    ws.append([f"{APPROVAL_VIEWS.get(report.get('approved_view'), 'All invoices')} · "
               f"invoice date {w['from'] or 'start'} to {w['to'] or 'today'} · as of {w['as_of']} · "
               f"{report['total']} invoices"])
    ws.append([])
    ws.append([l for _, l, _ in cols])
    for c in ws[4]:
        c.fill, c.font, c.alignment = navy, white, Alignment(wrap_text=True, vertical="center")
    keys = [k for k, _, _ in cols]

    def at(values: dict) -> list:
        """A row with each value under its column (by key)."""
        return [values.get(k, "") for k in keys]

    op = report["opening"]
    tc = report.get("tds_closing") or tds_closing(op, report["totals"])
    ws.append(at({"invoice_number": "Opening balance", "employee": f"{op['invoices']} earlier invoices",
                  "tds_pending": tc["opening_pending"], "balance": op["balance"]}))
    ws[ws.max_row][1].font = bold
    for r in report["rows"]:
        line = []
        for k, _, money in cols:
            v = r.get(k)
            if money:
                v = float(v or 0)
            line.append(v)
        ws.append(line)
    t = report["totals"]
    ws.append(at({**{k: t.get(k) for k, _, money in COLUMNS if money},
                  "invoice_number": "Total", "employee": f"{t['invoices']} invoices"}))
    for c in ws[ws.max_row]:
        c.font = bold
    ws.append(at({"invoice_number": "TDS closing", "employee": "Pending from client",
                  "month_label": "Opening + TDS − received (16A)",
                  "tds_deducted": tc["deducted"], "tds_received": tc["received"],
                  "tds_pending": tc["closing_pending"]}))
    ws[ws.max_row][1].font = bold
    ws.append(at({"invoice_number": "Closing balance", "tds_pending": tc["closing_pending"],
                  "balance": report["closing_balance"]}))
    ws[ws.max_row][1].font = bold
    for i, (k, _, money) in enumerate(cols, start=1):
        ws.column_dimensions[get_column_letter(i)].width = 16 if money else 18
        if money:
            for row in ws.iter_rows(min_row=5, min_col=i, max_col=i):
                for c in row:
                    c.number_format = "#,##0.00"
    ws.freeze_panes = "C5"
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def period_bounds(kind: str, anchor: date) -> tuple[date, date]:
    """fy · quarter (Indian FY) · month → (from, to) holding `anchor`. PURE."""
    if kind == "month":
        start = anchor.replace(day=1)
        nxt = (start + timedelta(days=32)).replace(day=1)
        return start, nxt - timedelta(days=1)
    fy_start_year = anchor.year if anchor.month >= 4 else anchor.year - 1
    if kind == "fy":
        return date(fy_start_year, 4, 1), date(fy_start_year + 1, 3, 31)
    if kind == "quarter":
        q = (anchor.month - 4) % 12 // 3
        start = date(fy_start_year + (1 if q == 3 else 0), [4, 7, 10, 1][q], 1)
        end = (start + timedelta(days=93)).replace(day=1) - timedelta(days=1)
        return start, end
    raise HTTPException(status_code=400, detail="period must be fy, quarter or month")
