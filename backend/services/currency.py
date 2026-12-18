"""Dollar POs and invoices, GST 0 % (export under LUT), one PO divided
between employees (4 Dec 2026, migration 0173).

The rules, in one place:

* A PO is raised in ONE currency (`purchase_orders.currency`, "INR" | "USD").
  Every invoice drawn on it carries the same currency (`invoices.currency`,
  stamped at insert from the PO — `stamp_invoice_from_po`) and every amount on
  that invoice (lines, sub-total, GST, grand total, payments, TDS, balance) is
  in that currency.
* `invoices.exchange_rate` = rupees per 1 unit of the invoice currency. Finance
  types it when the TAX invoice is generated (`require_rate` refuses a dollar
  tax invoice without it); NULL for rupee invoices. Dashboards, the revenue
  report and the CEO pages add a dollar invoice in rupees at THAT rate
  (`inr_factor_sql` / `to_inr`). A payment is converted at its invoice's rate
  — exchange gain / loss is not tracked.
* GST 0 % on the PO (`tax_slab == 0`) = export of services under LUT: the
  invoice carries no CGST / SGST / IGST (`invoices.zero_rated`) and prints the
  LUT line from Settings ▸ Invoice (`invoice.lut_number`, `invoice.lut_note`).
* `po_employee_shares` — one PO divided between the people it pays for. An
  invoice from a person's timesheet draws THEIR share (`ensure_share_covers`,
  `move_share`); the PO total moves as before. Shares may not add up to more
  than the PO value. A manual / milestone invoice names nobody and draws the PO
  only.
"""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

import sqlalchemy as sa
from fastapi import HTTPException

CURRENCIES = ("INR", "USD")
SYMBOLS = {"INR": "₹", "USD": "$"}
#: ASCII prefix used by the PDF renderers (₹ is tofu in the PDF fonts).
PDF_PREFIX = {"INR": "INR", "USD": "USD"}
NAMES = {"INR": "Indian Rupees", "USD": "US Dollars"}
MAX_RATE = Decimal("100000")
TWO = Decimal("0.01")

DEFAULT_LUT_NOTE = "Supply meant for export of services under LUT without payment of IGST"


# --------------------------------------------------------------------- PURE

def clean_currency(raw, default: str = "INR") -> str:
    """"usd" / " USD " / "$" → "USD"; blank → default; anything else → 400."""
    text = str(raw or "").strip().upper()
    if not text:
        return default
    if text in ("$", "US$", "DOLLAR", "DOLLARS"):
        text = "USD"
    if text in ("₹", "RS", "RS.", "RUPEE", "RUPEES"):
        text = "INR"
    if text not in CURRENCIES:
        raise HTTPException(status_code=400, detail=f"Currency must be one of {', '.join(CURRENCIES)}")
    return text


def currency_of(obj) -> str:
    return (getattr(obj, "currency", None) or "INR").upper()


def is_foreign(obj_or_code) -> bool:
    code = obj_or_code if isinstance(obj_or_code, str) else currency_of(obj_or_code)
    return (code or "INR").upper() != "INR"


def clean_rate(raw) -> Decimal | None:
    """A rupees-per-unit rate: > 0 and sane, 4 decimals. None stays None."""
    if raw is None or raw == "":
        return None
    try:
        rate = Decimal(str(raw))
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="The exchange rate must be a number, e.g. 84.50")
    if rate <= 0 or rate > MAX_RATE:
        raise HTTPException(status_code=400, detail="The exchange rate must be more than 0")
    return rate.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def to_inr(amount, currency: str | None, rate) -> Decimal:
    """`amount` in rupees. A foreign amount with no rate is returned as is —
    the callers only ever pass tax invoices, which always carry the rate."""
    value = Decimal(str(amount or 0))
    if not is_foreign(currency or "INR") or rate in (None, ""):
        return value
    return (value * Decimal(str(rate))).quantize(TWO, rounding=ROUND_HALF_UP)


def factor(currency: str | None, rate) -> Decimal:
    if not is_foreign(currency or "INR") or rate in (None, ""):
        return Decimal("1")
    return Decimal(str(rate))


def books_factor(invoice) -> Decimal:
    """Rupees per 1 unit of the invoice's currency, for OUR BOOKS (18 Dec 2026):
    the Customer Ledger, Who owes us, the Billing Tracker and the invoice tracker
    count a dollar invoice in rupees — the rupee copy of the invoice. The rate is
    the one Finance typed on the tax invoice; a dollar PROFORMA has none yet, so
    it is read at Settings ▸ `finance.usd_inr_rate` (default 84) until it is
    converted. 1 for a rupee invoice. Never raises."""
    try:
        code = currency_of(invoice)
        if not is_foreign(code):
            return Decimal("1")
        rate = getattr(invoice, "exchange_rate", None)
        if rate not in (None, ""):
            return Decimal(str(rate))
        try:
            from services.org_settings import setting
            return Decimal(str(setting("finance.usd_inr_rate") or "84"))
        except Exception:  # noqa: BLE001
            return Decimal("84")
    except Exception:  # noqa: BLE001
        return Decimal("1")


def is_zero_rated_slab(tax_slab) -> bool:
    """GST 0 % on the PO — None means "not set", which is NOT zero rated."""
    if tax_slab is None or tax_slab == "":
        return False
    try:
        return Decimal(str(tax_slab)) == 0
    except Exception:  # noqa: BLE001
        return False


def symbol(code: str | None) -> str:
    return SYMBOLS.get((code or "INR").upper(), (code or "INR").upper() + " ")


def format_money(value, code: str | None = "INR") -> str:
    """₹3,39,820.00 (Indian grouping) · $40,000.00 (western grouping)."""
    code = (code or "INR").upper()
    v = float(value or 0)
    sign = "-" if v < 0 else ""
    if code == "INR":
        whole, frac = f"{abs(v):.2f}".split(".")
        if len(whole) > 3:
            last3, rest = whole[-3:], whole[:-3]
            parts = []
            while rest:
                parts.append(rest[-2:])
                rest = rest[:-2]
            whole = ",".join(reversed(parts)) + "," + last3
        return f"{sign}₹{whole}.{frac}"
    return f"{sign}{symbol(code)}{abs(v):,.2f}"


_ONES = ["", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten",
         "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen", "Seventeen",
         "Eighteen", "Nineteen"]
_TENS = ["", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety"]


def _below_thousand(n: int) -> str:
    out = []
    h, rest = divmod(n, 100)
    if h:
        out.append(f"{_ONES[h]} Hundred")
    if rest:
        if rest < 20:
            out.append(_ONES[rest])
        else:
            t, o = divmod(rest, 10)
            out.append(_TENS[t] + (f" {_ONES[o]}" if o else ""))
    return " ".join(out)


def words_western(n: int) -> str:
    """1,234,567 → "One Million Two Hundred Thirty Four Thousand Five Hundred Sixty Seven"."""
    if n == 0:
        return "Zero"
    parts = []
    for size, name in ((10**9, "Billion"), (10**6, "Million"), (10**3, "Thousand"), (1, "")):
        chunk, n = divmod(n, size)
        if chunk:
            parts.append((_below_thousand(chunk) + (f" {name}" if name else "")).strip())
    return " ".join(parts)


def amount_in_words(amount, code: str | None = "INR") -> str:
    """"US Dollars Forty Thousand and Cents Fifty Only". Rupees keep the
    tax-invoice module's own Crore / Lakh wording."""
    code = (code or "INR").upper()
    if code == "INR":
        from services.tax_invoice import amount_in_words as inr_words
        return inr_words(amount)
    val = Decimal(str(amount or 0)).quantize(TWO, rounding=ROUND_HALF_UP)
    negative = val < 0
    whole = int(abs(val))
    cents = int((abs(val) - whole) * 100)
    text = f"{NAMES.get(code, code)} {words_western(whole)}"
    if cents:
        text += f" and Cents {words_western(cents)}"
    text += " Only"
    return f"Minus {text}" if negative else text


def plan_shares(rows, po_total) -> list[tuple[int, Decimal]]:
    """Clean a list of {employee_id, amount}: one row per person, amount > 0,
    together not above the PO value. Returns [(employee_id, amount)]. PURE."""
    seen: set[int] = set()
    out: list[tuple[int, Decimal]] = []
    for row in rows or []:
        eid = row.get("employee_id") if isinstance(row, dict) else getattr(row, "employee_id", None)
        amt = row.get("amount") if isinstance(row, dict) else getattr(row, "amount", None)
        if eid is None:
            continue
        eid = int(eid)
        if eid in seen:
            raise HTTPException(status_code=400, detail="The same employee is listed twice on this PO")
        try:
            value = Decimal(str(amt or 0)).quantize(TWO, rounding=ROUND_HALF_UP)
        except Exception:  # noqa: BLE001
            raise HTTPException(status_code=400, detail="Each employee's share must be an amount")
        if value <= 0:
            raise HTTPException(status_code=400, detail="Each employee's share must be more than 0")
        seen.add(eid)
        out.append((eid, value))
    total = sum((a for _e, a in out), Decimal("0"))
    if out and total > Decimal(str(po_total or 0)):
        raise HTTPException(status_code=400, detail=(
            f"The employees' shares add up to {total:,.2f}, more than the PO value "
            f"{Decimal(str(po_total or 0)):,.2f}"))
    return out


# ------------------------------------------------------------------- SQL / DB

def inr_factor_sql(invoice_cls=None):
    """1 for a rupee invoice, else its exchange rate (1 when not typed yet)."""
    if invoice_cls is None:
        from models import Invoice as invoice_cls  # noqa: N813
    return sa.case(
        (sa.func.coalesce(invoice_cls.currency, "INR") == "INR", sa.literal(1)),
        else_=sa.func.coalesce(invoice_cls.exchange_rate, 1),
    )


def require_rate(invoice) -> None:
    """A dollar TAX invoice must carry its rupee rate."""
    if is_foreign(invoice) and not getattr(invoice, "exchange_rate", None):
        code = currency_of(invoice)
        raise HTTPException(status_code=400, detail=(
            f"This invoice is in {code} — type the {code} → INR exchange rate "
            "(rupees for 1 " + code + ") before generating it."))


def apply_rate(invoice, raw_rate) -> None:
    """Set the rate Finance typed on a foreign-currency invoice; ignored on INR."""
    rate = clean_rate(raw_rate)
    if not is_foreign(invoice):
        invoice.exchange_rate = None
        return
    if rate is not None:
        invoice.exchange_rate = rate


def stamp_invoice_from_po(connection, invoice) -> None:
    """Currency + zero-rated from the invoice's PO, at insert. Never raises."""
    try:
        po_id = getattr(invoice, "po_id", None)
        if po_id is None:
            if getattr(invoice, "currency", None) is None:
                invoice.currency = "INR"
            return
        row = connection.execute(
            sa.text("SELECT currency, tax_slab FROM purchase_orders WHERE id = :i"), {"i": po_id}
        ).first()
        if row is None:
            return
        if getattr(invoice, "currency", None) in (None, "", "INR"):
            invoice.currency = (row[0] or "INR").upper()
        if not getattr(invoice, "zero_rated", None):
            invoice.zero_rated = is_zero_rated_slab(row[1])
    except Exception:  # noqa: BLE001
        pass


def register_listeners() -> None:
    from sqlalchemy import event
    from models import Invoice

    if getattr(register_listeners, "_done", False):
        return

    @event.listens_for(Invoice, "before_insert")
    def _stamp(mapper, connection, target):  # noqa: ARG001
        stamp_invoice_from_po(connection, target)

    register_listeners._done = True


def lut_details() -> dict:
    """{"number", "note"} from Settings ▸ Invoice — never raises."""
    try:
        from services.org_settings import setting
        number = (setting("invoice.lut_number") or "").strip()
        note = (setting("invoice.lut_note") or "").strip() or DEFAULT_LUT_NOTE
    except Exception:  # noqa: BLE001
        number, note = "", DEFAULT_LUT_NOTE
    return {"number": number, "note": note}


def lut_line(number: str | None = None, note: str | None = None) -> str:
    if number is None and note is None:
        d = lut_details()
        number, note = d["number"], d["note"]
    text = (note or DEFAULT_LUT_NOTE).strip()
    if number:
        text += f" (LUT No. {number})"
    return text


# ------------------------------------------------------- employee shares (DB)

def invoice_employee_id(db, invoice) -> int | None:
    ts_id = getattr(invoice, "timesheet_id", None)
    if not ts_id:
        return None
    from models import Timesheet
    ts = getattr(invoice, "timesheet", None) or db.get(Timesheet, ts_id)
    return getattr(ts, "employee_id", None)


def share_for(db, po_id: int | None, employee_id: int | None):
    if not po_id or not employee_id:
        return None
    from sqlalchemy import select
    from models import POEmployeeShare
    return db.execute(select(POEmployeeShare).where(
        POEmployeeShare.po_id == po_id, POEmployeeShare.employee_id == employee_id)).scalars().first()


def po_has_shares(db, po_id: int | None) -> bool:
    if not po_id:
        return False
    from sqlalchemy import select
    from models import POEmployeeShare
    return db.execute(select(POEmployeeShare.id).where(POEmployeeShare.po_id == po_id).limit(1)).first() is not None


def _emp_name(db, employee_id) -> str:
    from models import Employee
    emp = db.get(Employee, employee_id) if employee_id else None
    if emp is None:
        return f"employee #{employee_id}"
    return " ".join(p for p in (emp.first_name, emp.last_name) if p) or f"employee #{employee_id}"


def ensure_share_covers(db, po, employee_id, amount) -> None:
    """400 when the PO is divided between employees and this person's share
    cannot cover `amount` (value before GST), or they have no share at all."""
    if po is None or not employee_id or not po_has_shares(db, po.id):
        return
    share = share_for(db, po.id, employee_id)
    code = currency_of(po)
    if share is None:
        raise HTTPException(status_code=400, detail=(
            f"PO {po.po_number} is divided between employees and {_emp_name(db, employee_id)} "
            "has no share on it — add them on the PO (Commercial Details ▸ Employees on this PO)"))
    left = Decimal(str(share.amount or 0)) - Decimal(str(share.consumed_amount or 0))
    need = Decimal(str(amount or 0))
    if left < need:
        raise HTTPException(status_code=400, detail=(
            f"{_emp_name(db, employee_id)}'s share of PO {po.po_number} has "
            f"{format_money(left, code)} left — cannot cover {format_money(need, code)} "
            "(the invoice value before GST)"))


def move_share(db, po_id, employee_id, amount) -> None:
    share = share_for(db, po_id, employee_id)
    if share is None:
        return
    share.consumed_amount = max(Decimal(str(share.consumed_amount or 0)) + Decimal(str(amount or 0)),
                                Decimal("0"))


def set_shares(db, po, rows) -> list:
    """Replace the PO's employee shares. A share already drawn may not drop
    below what was drawn, and may not be removed while drawn."""
    from models import Employee, POEmployeeShare
    planned = plan_shares(rows, po.total_value)
    current = {s.employee_id: s for s in (po.employee_shares or [])}
    wanted = {eid for eid, _a in planned}
    for eid, share in list(current.items()):
        if eid not in wanted:
            if Decimal(str(share.consumed_amount or 0)) > 0:
                raise HTTPException(status_code=400, detail=(
                    f"{_emp_name(db, eid)} has already been invoiced on this PO — their share cannot be removed"))
            po.employee_shares.remove(share)
    for eid, amount in planned:
        if db.get(Employee, eid) is None:
            raise HTTPException(status_code=400, detail=f"Employee #{eid} not found")
        share = current.get(eid)
        if share is None:
            po.employee_shares.append(POEmployeeShare(employee_id=eid, amount=amount,
                                                      consumed_amount=Decimal("0")))
        else:
            if amount < Decimal(str(share.consumed_amount or 0)):
                raise HTTPException(status_code=400, detail=(
                    f"{_emp_name(db, eid)}'s share cannot be below what was already invoiced "
                    f"({format_money(share.consumed_amount, currency_of(po))})"))
            share.amount = amount
    return po.employee_shares


def serialize_shares(db, po) -> list[dict]:
    out = []
    for s in (getattr(po, "employee_shares", None) or []):
        amount = Decimal(str(s.amount or 0))
        used = Decimal(str(s.consumed_amount or 0))
        out.append({
            "id": s.id, "employee_id": s.employee_id, "employee_name": _emp_name(db, s.employee_id),
            "amount": float(amount), "consumed_amount": float(used),
            "balance": float(max(amount - used, Decimal("0"))),
        })
    return out


def project_currency(db, project_id) -> str:
    """The currency a project bills in (0174) — INR when unknown."""
    if not project_id:
        return "INR"
    from models import Project
    p = db.get(Project, project_id)
    return clean_currency(getattr(p, "currency", None) if p is not None else None)


def po_project_mismatch(db, po, project_id) -> str | None:
    """Words when the PO's currency is not the project's (5 Dec 2026), else None."""
    if po is None or not project_id:
        return None
    want = project_currency(db, project_id)
    have = currency_of(po)
    if want == have:
        return None
    return (f"PO {po.po_number} is in {have} but the project bills in {want} — "
            f"pick a {want} PO, or change the project's currency (Edit project)")


def ensure_po_matches_project(db, po, project_id) -> None:
    msg = po_project_mismatch(db, po, project_id)
    if msg:
        raise HTTPException(status_code=400, detail=msg)


def planning_rates(db, project_ids) -> dict[int, Decimal]:
    """{project id: rupees per unit} for projects NOT in rupees (0174) — the rate
    of the project's latest tax invoice with a rate, else Settings ▸
    `finance.usd_inr_rate` (default 84). Used where a $ team rate has to be read
    in ₹ before anything is invoiced (Predicted revenue, PO cover). Never raises."""
    out: dict[int, Decimal] = {}
    ids = [i for i in set(project_ids or []) if i]
    if not ids:
        return out
    try:
        from sqlalchemy import select
        from models import Project
        from models.finance import Invoice
        with db.begin_nested():
            foreign = {pid: cur for pid, cur in db.execute(
                select(Project.id, Project.currency).where(Project.id.in_(ids))).all()
                if clean_currency(cur) != "INR"}
            if not foreign:
                return out
            for pid, rate in db.execute(
                    select(Invoice.project_id, Invoice.exchange_rate)
                    .where(Invoice.project_id.in_(list(foreign)), Invoice.exchange_rate.is_not(None))
                    .order_by(Invoice.project_id, Invoice.invoice_date.desc(), Invoice.id.desc())).all():
                out.setdefault(pid, Decimal(str(rate)))
        default = None
        for pid in foreign:
            if pid not in out:
                if default is None:
                    try:
                        from services.org_settings import setting
                        default = Decimal(str(setting("finance.usd_inr_rate") or "84"))
                    except Exception:  # noqa: BLE001
                        default = Decimal("84")
                out[pid] = default
    except Exception:  # noqa: BLE001
        return out
    return out
