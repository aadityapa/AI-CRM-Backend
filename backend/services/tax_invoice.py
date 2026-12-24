"""KARNEX GST Tax Invoice — totals, amount-in-words, numbering, Excel, PDF.

Backend is the source of truth for numbers on the Tax Invoice PDF.
Seller PAN/GSTIN/bank are hardcoded constants (never env-overridden here).
"""
from __future__ import annotations

import io
import logging
import re
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from pydantic import BaseModel, Field

logger = logging.getLogger("karnex.crm.tax_invoice")

# ---------------------------------------------------------------------------
# Fixed seller constants (exact)
# ---------------------------------------------------------------------------

SELLER_NAME = "Karnex Software Solutions Private Limited"
SELLER_ADDRESS = (
    "103, Pride Purple Accord, Opp. RMZ Icon\n"
    "Near Mahalaxwiwar Hotel, Baner\n"
    "Pune, MH, India - 411045"
)
SELLER_STATE_NAME = "Maharashtra"
SELLER_STATE_CODE = "27"
# Fallbacks ONLY — the live values come from Settings ▸ Invoice
# (services.company_invoice_config). Corrected 11 Sep 2026 (user): the CIN
# here was a typo'd 2019 OPC number.
SELLER_EMAIL = "karnex.singh@karnex.in"
SELLER_CIN = "U72900RJ2018PTC638288"
SELLER_PAN = "AAHCK4749A"
SELLER_GSTIN = "27AAHCK4749A1ZL"
BANK_NAME = "HDFC Bank, Baner"
BANK_NAME_SHORT = "HDFC Bank"
BANK_ACC = "50200075368143"
BANK_IFSC = "HDFC0001784"
BANK_BRANCH = "Baner, Pune"
CONTACT_WEB = "www.karnex.in"
CONTACT_EMAIL = "info@karnex.in"
CONTACT_PHONE = "+91 20 1234 5678"
CONTACT_LOC = "Pune, Maharashtra, India"

DEFAULT_INVOICE_NO = "KRSW26-27-65-VS"
#: SAC 998513 = contract staffing services (11 Sep 2026, user correction; the
#: old 998314 was IT-design). Settings key `invoice.sac_code` overrides.
DEFAULT_SAC = "998513"
#: Allocation-level SACs still carrying the OLD default are treated as unset.
STALE_SAC_CODES = frozenset({"998314"})
DEFAULT_FOOTER = (
    "Certified that all the particulars given above are true and correct. "
    "The amount indicated represents the price actually charged and there is "
    "no flow of additional consideration directly or indirectly from the "
    "Service Recipient."
)


def default_sac() -> str:
    """Settings-driven SAC (Settings ▸ Invoice), code default 998513."""
    try:
        from services.org_settings import setting
        return (setting("invoice.sac_code") or "").strip() or DEFAULT_SAC
    except Exception:
        return DEFAULT_SAC


def effective_sac(alloc_sac: str | None) -> str:
    """The SAC to print: the PO allocation's own code unless it is blank or one
    of the old wrong defaults, else the Settings default."""
    code = (alloc_sac or "").strip()
    if code and code not in STALE_SAC_CODES:
        return code
    return default_sac()


def seller_from_settings() -> dict:
    """Seller block for the server renderers (WeasyPrint / reportlab / DOCX) —
    the SAME Settings ▸ Invoice values the on-screen sheet shows, so the
    hardcoded constants below are only the last-resort fallback."""
    try:
        from services.company_invoice_config import get_seller_details
        d = get_seller_details()
        if d.get("name"):
            return d
    except Exception:
        pass
    return {
        "name": SELLER_NAME, "tagline": "", "address_line1": SELLER_ADDRESS.replace("\n", ", "),
        "address_line2": "", "city": "Pune", "state": SELLER_STATE_NAME,
        "state_code": SELLER_STATE_CODE, "pincode": "", "country": "India", "phone": CONTACT_PHONE,
        "email": SELLER_EMAIL, "contact_email": CONTACT_EMAIL, "website": CONTACT_WEB,
        "gstin": SELLER_GSTIN, "pan": SELLER_PAN, "cin": SELLER_CIN, "logo_url": "", "seal_url": "",
        "declaration": DEFAULT_FOOTER, "sac_code": DEFAULT_SAC,
        "service_description": "Contract Staffing Service",
        "signatory_line": "For Karnex Software Solutions Pvt. Ltd.",
        "footer_website_url": "https://" + CONTACT_WEB, "footer_text": "",
    }


def bank_from_settings(db=None, customer_id: int | None = None) -> dict:
    try:
        from services.company_invoice_config import resolve_bank_details
        return resolve_bank_details(db, customer_id)
    except Exception:
        return {"bank_name": BANK_NAME_SHORT, "account_name": SELLER_NAME, "account_number": BANK_ACC,
                "ifsc": BANK_IFSC, "branch": BANK_BRANCH, "account_type": "Current"}


#: A Proforma prints its title in orange (user decision, 23 Sep 2026) so the
#: document can never be mistaken for the tax invoice it precedes. One value
#: for HTML, reportlab, Word and the on-screen sheet (F-V2 mirrors the hex).
PROFORMA_COLOR = "#c2410c"

#: Billing-unit → column wording for the service table (11 Sep 2026, user's
#: reference invoice: Monthly Cost · Qty (Days) · Leave · Rate Per Day · Amount).
UNIT_COLUMNS: dict[str, dict[str, str]] = {
    "Hourly": {"cost": "Rate/Hour (INR)", "qty": "Qty (Hours)", "leave": "Leave (Days)",
               "per_day": "Rate Per Day (Rate/Hour × Hours/Day)", "amount": "Amount (Rs.) = Qty × Rate/Hour"},
    "Daily": {"cost": "Rate/Day (INR)", "qty": "Qty (Days)", "leave": "Leave (Days)",
              "per_day": "Rate Per Day", "amount": "Amount (Rs.) = Qty × Rate/Day"},
    "Monthly": {"cost": "Monthly Cost", "qty": "Qty (Days)", "leave": "Leave (Days)",
                "per_day": "Rate Per Day (Monthly Cost / Days in Month)",
                "amount": "Amount (Rs.) = Monthly Fixed − Leave Deduction"},
    "Yearly": {"cost": "Monthly Cost (Yearly / 12)", "qty": "Qty (Days)", "leave": "Leave (Days)",
               "per_day": "Rate Per Day (Monthly Cost / Days in Month)",
               "amount": "Amount (Rs.) = Monthly Fixed − Leave Deduction"},
}


def billing_breakdown_for_invoice(db, invoice) -> dict | None:
    """Per-line billing figures behind a CRM invoice (11 Sep 2026).

    Source of truth = the timesheet's figures FROZEN at approval (0075);
    falls back to a live preview for sheets approved before the freeze.
    Returns None for invoices not raised from a timesheet (manual finance
    invoices) — the renderers then print the plain qty × rate columns.
    """
    try:
        ts = getattr(invoice, "timesheet", None)
        if ts is None and getattr(invoice, "timesheet_id", None) and db is not None:
            from models import Timesheet
            ts = db.get(Timesheet, invoice.timesheet_id)
        if ts is None:
            return None
        frozen = getattr(ts, "approved_figures", None) or {}
        items = frozen.get("line_items") or []
        line = items[0] if items else None
        if line is None and db is not None:
            from services.timesheets import timesheet_invoice_preview
            prev = timesheet_invoice_preview(db, ts)
            items = prev.get("line_items") or []
            line = items[0] if items else None
        if not line:
            return None
        unit = str(line.get("billing_unit") or "Monthly")
        cols = UNIT_COLUMNS.get(unit, UNIT_COLUMNS["Monthly"])
        working_days = float(line.get("working_days_in_period") or 0)
        qty = float(line.get("total_billed_qty") or 0)
        rate = float(line.get("rate_per_unit") or 0)
        monthly_cost = line.get("monthly_cost")
        cost = float(monthly_cost) if monthly_cost is not None else rate
        per_day = line.get("per_day_charge")
        per_day = float(per_day) if per_day is not None else None
        leave_days = float(line.get("loss_of_pay_days") or 0)
        amount = float(line.get("amount") or 0)
        # Period bounds (override → PE window → calendar month) for the description.
        period_start = period_end = None
        try:
            from services.timesheets import period_bounds, sheet_period_bounds
            from models import ProjectEmployee
            pe = db.get(ProjectEmployee, ts.project_employee_id) if (db is not None and getattr(ts, "project_employee_id", None)) else None
            if pe is not None:
                period_start, period_end = sheet_period_bounds(ts, pe)
            else:
                period_start, period_end = period_bounds(ts.year, ts.month)
        except Exception:
            period_start = period_end = None
        if unit in ("Monthly", "Yearly"):
            # Days shown = the days the flat rate covers in this window; the
            # engine's denominator (working days) so Leave × Rate/Day reconciles.
            qty_days = working_days if working_days else qty
        else:
            qty_days = qty
        part_label = ""
        if getattr(invoice, "split_no", None) is not None:
            # 0141 — one part of a sheet split across POs: this document bills
            # its own share, never the whole month's figures.
            full = amount
            amount = float(getattr(invoice, "sub_total", 0) or 0)
            share = (amount / full) if full else 0.0
            sq = getattr(invoice, "split_qty", None)
            if unit in ("Hourly", "Daily") and sq is not None:
                qty_days = float(sq)
            elif working_days:
                qty_days = round(working_days * share, 2)
            leave_days = 0.0
            part_label = f"Part {invoice.split_no}"
            # 0142 — a part split BY DATES prints its own days as the period.
            if getattr(invoice, "split_start", None) and getattr(invoice, "split_end", None):
                period_start, period_end = invoice.split_start, invoice.split_end
        # 0148 — per-day round off: the document billed days × the rounded
        # per-day figure; print exactly those, so Qty × Rate/Day = Amount.
        pdr = getattr(invoice, "per_day_rate", None)
        pdd = getattr(invoice, "per_day_days", None)
        billed_days = None
        if pdr is not None and pdd is not None and getattr(invoice, "split_no", None) is None:
            per_day = float(pdr)
            billed_days = float(pdd)
            amount = float(getattr(invoice, "sub_total", 0) or 0)
        elif unit in ("Monthly", "Yearly") and getattr(invoice, "split_no", None) is None:
            billed_days = line.get("billed_days")
            if billed_days is None and per_day and 0 < amount < cost:
                # An invoice raised before 24 Oct: read the days off the amount.
                raw = amount / per_day
                half = round(raw * 2) / 2
                billed_days = half if abs(raw - half) < 0.05 else None
        from services.invoice_format import normalize_invoice_format
        fmt = normalize_invoice_format(getattr(invoice, "invoice_format", None))
        if billed_days is not None:
            # Qty = the days billed; with the Leave column printed the row reads
            # "31 days − 1 leave", without it "30 days" — Qty × Rate/Day = Amount
            # either way (24 Oct 2026: a hidden Leave column printed Qty 31).
            qty_days = float(billed_days) + (leave_days if fmt.get("leave") else 0.0)
        return {
            "part_label": part_label,
            "billing_unit": unit,
            "columns": cols,
            # The customer's column choice frozen on this document — the
            # on-screen sheet reads it from here, the printers from Invoice.
            "invoice_format": fmt,
            "monthly_cost": cost,
            "qty": qty_days,
            "leave_days": leave_days,
            "rate_per_day": per_day,
            "rate_per_unit": rate,
            "working_days_in_period": working_days,
            "amount": amount,
            "period_start": period_start.isoformat() if period_start else None,
            "period_end": period_end.isoformat() if period_end else None,
            "period_label": (f"{format_date_en_in(period_start)} to {format_date_en_in(period_end)}"
                             if period_start and period_end else ""),
        }
    except Exception:
        return None

STATIC_DIR = Path(__file__).resolve().parent.parent / "static" / "tax_invoice"
LOGO_PATH = STATIC_DIR / "karnex-logo-invoice.png"
SEAL_PATH = STATIC_DIR / "karnex-seal-sign.png"

# Codes 25 and 28 intentionally absent (GST).
INDIA_STATES: list[dict[str, str]] = [
    {"code": "01", "name": "Jammu & Kashmir"},
    {"code": "02", "name": "Himachal Pradesh"},
    {"code": "03", "name": "Punjab"},
    {"code": "04", "name": "Chandigarh"},
    {"code": "05", "name": "Uttarakhand"},
    {"code": "06", "name": "Haryana"},
    {"code": "07", "name": "Delhi"},
    {"code": "08", "name": "Rajasthan"},
    {"code": "09", "name": "Uttar Pradesh"},
    {"code": "10", "name": "Bihar"},
    {"code": "11", "name": "Sikkim"},
    {"code": "12", "name": "Arunachal Pradesh"},
    {"code": "13", "name": "Nagaland"},
    {"code": "14", "name": "Manipur"},
    {"code": "15", "name": "Mizoram"},
    {"code": "16", "name": "Tripura"},
    {"code": "17", "name": "Meghalaya"},
    {"code": "18", "name": "Assam"},
    {"code": "19", "name": "West Bengal"},
    {"code": "20", "name": "Jharkhand"},
    {"code": "21", "name": "Odisha"},
    {"code": "22", "name": "Chhattisgarh"},
    {"code": "23", "name": "Madhya Pradesh"},
    {"code": "24", "name": "Gujarat"},
    {"code": "26", "name": "Dadra and Nagar Haveli and Daman and Diu"},
    {"code": "27", "name": "Maharashtra"},
    {"code": "29", "name": "Karnataka"},
    {"code": "30", "name": "Goa"},
    {"code": "31", "name": "Lakshadweep"},
    {"code": "32", "name": "Kerala"},
    {"code": "33", "name": "Tamil Nadu"},
    {"code": "34", "name": "Puducherry"},
    {"code": "35", "name": "Andaman and Nicobar Islands"},
    {"code": "36", "name": "Telangana"},
    {"code": "37", "name": "Andhra Pradesh"},
    {"code": "38", "name": "Ladakh"},
    {"code": "97", "name": "Other Territory"},
]

_STATE_BY_CODE = {s["code"]: s["name"] for s in INDIA_STATES}

# ---------------------------------------------------------------------------
# Pydantic models (field names identical to TS)
# ---------------------------------------------------------------------------


class LineItem(BaseModel):
    employee_name: str = ""
    service_month: str = ""
    sac: str = DEFAULT_SAC
    billing_hours: float = 0
    rate_per_hour: float = 0
    #: Billing breakdown (11 Sep 2026) — present for timesheet-raised
    #: invoices: cost basis, leave days and the per-day rate so the table can
    #: print "Monthly Cost · Qty (Days) · Leave · Rate Per Day · Amount".
    monthly_cost: float | None = None
    leave_days: float | None = None
    rate_per_day: float | None = None
    period_label: str = ""
    #: Explicit amount from the billing engine (leave deduction applied).
    #: None = billing_hours × rate_per_hour.
    amount_override: float | None = None
    #: The line as typed (30 Nov 2026) — an invoice raised by hand (no
    #: timesheet: SOW / PO billing) prints what Finance wrote, never the
    #: "Contract Staffing Service <employee> - <month>" timesheet wording.
    description: str = ""


class Buyer(BaseModel):
    name: str = ""
    address: str = ""
    pan: str = ""
    gstn: str = ""
    state_code: str = ""
    state_name: str = ""
    shipping: str = ""
    shipping_address: str = ""
    #: 24 Dec 2026 — a foreign buyer of a zero-rated invoice (VinFast): its own tax ID
    #: (Vietnam "Tax Code") and country; GSTIN / State are then left out.
    tax_code: str = ""
    country: str = ""


#: An Indian GSTIN: 2-digit state code + PAN (5 letters, 4 digits, letter) + entity
#: + "Z" + check character. Anything else typed in a branch's GSTIN box is a foreign tax ID.
INDIAN_GSTIN_RE = re.compile(r"^[0-3][0-9][A-Z]{5}[0-9]{4}[A-Z][0-9A-Z]Z[0-9A-Z]$")
_INDIA_NAMES = {"india", "in", "ind", "bharat"}


def is_indian_gstin(value) -> bool:
    return bool(INDIAN_GSTIN_RE.match(str(value or "").strip().upper()))


def foreign_buyer(*, zero_rated: bool, gstin, country) -> tuple[bool, str]:
    """PURE (24 Dec 2026) — ``(foreign, tax_code)`` for a buyer.

    Only a zero-rated (export under LUT) invoice can have a foreign buyer. A buyer
    with an Indian GSTIN is an SEZ unit — it keeps its GSTIN and State. Otherwise
    (no Indian GSTIN, country not India) it is foreign: whatever sits in the GSTIN
    box is its own tax ID and prints as "Tax Code"."""
    if not zero_rated:
        return False, ""
    g = str(gstin or "").strip()
    if is_indian_gstin(g):
        return False, ""
    if str(country or "").strip().lower() in _INDIA_NAMES:
        return False, ""
    return True, g


def foreign_country(country) -> str:
    c = str(country or "").strip()
    return "" if c.lower() in _INDIA_NAMES else c


class Invoice(BaseModel):
    invoice_no: str = DEFAULT_INVOICE_NO
    invoice_date: str = ""
    po_no: str | None = None
    po_date: str | None = None
    footer_text: str = DEFAULT_FOOTER
    buyer: Buyer = Field(default_factory=Buyer)
    items: list[LineItem] = Field(default_factory=list)
    #: Column labels follow the assignment's billing unit — a Monthly-billed
    #: project must not print "Rate/Hour" (customers query invoices over less).
    qty_label: str = "Billing Hours"
    rate_label: str = "Rate/Hour (INR)"
    #: "Scan to view this invoice" (3 Sep 2026): the URL the QR code beside the
    #: seal encodes — a public, signed link to the invoice. None = no QR (the
    #: standalone generator, bulk Excel).
    share_url: str | None = None
    #: Billing-unit column wording (UNIT_COLUMNS); None = plain qty × rate table.
    columns: dict[str, str] | None = None
    #: Seller / bank blocks from Settings ▸ Invoice (None = module constants).
    seller: dict | None = None
    bank: dict | None = None
    #: "Proforma" prints PROFORMA INVOICE in orange; anything else is a Tax invoice.
    kind: str = "Tax"
    #: Client-specific column choice (services/invoice_format.py); None = all.
    invoice_format: dict[str, bool] | None = None
    #: Grand total rounded to the nearest rupee with a "Round Off" line (5 Oct
    #: 2026). Mirrors `invoices.round_off IS NOT NULL`.
    round_off: bool = False
    #: The GST e-invoice (8 Oct 2026): ``{"irn", "ack_no", "ack_date"}`` once
    #: Finance recorded them — the invoice then prints an e-Invoice band with
    #: those three and a QR to the public e-invoice page. None = a plain invoice.
    einvoice: dict | None = None
    #: Admin / CEO typed the amounts by hand (24 Nov 2026, `invoices.amount_override`):
    #: ``{sub_total, cgst, sgst, igst, total_gst, round_off, grand_total}`` —
    #: printed as they are, never recomputed. None = computed from the lines.
    fixed_totals: dict | None = None
    #: 0173 (4 Dec 2026) — "INR" | "USD": every amount prints in this currency.
    currency: str = "INR"
    #: 0173 — GST 0 % (export under LUT): no tax, plus `lut_line` printed.
    zero_rated: bool = False
    lut_line: str = ""
    lut_number: str = ""

    @property
    def is_proforma(self) -> bool:
        return (self.kind or "Tax") == "Proforma"

    @property
    def is_einvoice(self) -> bool:
        return bool(self.einvoice and self.einvoice.get("irn"))

    @property
    def title(self) -> str:
        return "PROFORMA INVOICE" if self.is_proforma else "TAX INVOICE"


# ------------------------------------------------ service table, ONE definition
# Every renderer (HTML/WeasyPrint, reportlab, Word, and the on-screen sheet via
# the same `columns` + `invoice_format` payload) builds its header and cells
# from these two functions, so a column switched off for a customer is off
# everywhere — there is no second list to forget.

#: Print order of the service table. `sac`/`leave`/`per_day` are the optional
#: ones (services/invoice_format.py); `hours`/`rate` only exist on the plain
#: (manual-invoice) table, `cost`/`qty`/`leave`/`per_day` only with a breakdown.
SERVICE_COLUMN_ORDER = ("sno", "desc", "sac", "cost", "qty", "leave", "per_day", "hours", "rate", "amount")
SERVICE_COLUMN_ALIGN = {"sno": "c", "desc": "l", "sac": "c"}   # everything else is right-aligned


def service_columns(inv: "Invoice") -> list[tuple[str, str]]:
    """[(key, header label)] for this invoice, honouring its format."""
    from services.invoice_format import normalize_invoice_format
    fmt = normalize_invoice_format(inv.invoice_format)
    cols = inv.columns
    labels: dict[str, str] = {"sno": "S. No.", "desc": "Description of Services", "sac": "SAC Code"}
    if cols:
        labels.update({"cost": cols["cost"], "qty": cols["qty"], "leave": cols["leave"],
                       "per_day": cols["per_day"], "amount": cols["amount"]})
    else:
        labels.update({"hours": inv.qty_label, "rate": inv.rate_label, "amount": "Amount (INR)"})
    code = (getattr(inv, "currency", None) or "INR").upper()
    if code != "INR":
        labels = {k: str(v).replace("INR", code).replace("Rs.", code).replace("₹", code) for k, v in labels.items()}
    if getattr(inv, "zero_rated", False):
        fmt = {**fmt, "sac": True}   # 24 Dec 2026: the SAC code is required on an export invoice
    return [(key, labels[key]) for key in SERVICE_COLUMN_ORDER
            if key in labels and fmt.get(key, True)]


def service_cell(it: "LineItem", key: str, index: int) -> str:
    """Plain-text cell value for one line; renderers only add styling."""
    def _qty(v: float) -> str:
        return f"{v:,.2f}".rstrip("0").rstrip(".") if v != int(v) else f"{int(v):,}"

    def _rs(v: float) -> str:
        return format_inr(v).split(" ", 1)[-1]

    if key == "sno":
        return str(index)
    if key == "desc":
        if getattr(it, "description", ""):
            return it.description
        return line_description(it.employee_name, getattr(it, "service_month", None) or None)
    if key == "sac":
        return it.sac or default_sac()
    if key == "cost":
        return _rs(num(it.monthly_cost if it.monthly_cost is not None else it.rate_per_hour))
    if key == "qty":
        return _qty(num(it.billing_hours))
    if key == "leave":
        return _qty(num(it.leave_days))
    if key == "per_day":
        return _rs(num(it.rate_per_day)) if it.rate_per_day is not None else "—"
    if key == "hours":
        return _qty(num(it.billing_hours))
    if key == "rate":
        return format_inr(num(it.rate_per_hour))
    if key == "amount":
        return _rs(line_amount(it))
    return ""


#: PE billing_unit -> (qty column, rate column) on the Tax Invoice.
UNIT_LABELS: dict[str, tuple[str, str]] = {
    "Hourly": ("Billing Hours", "Rate/Hour (INR)"),
    "Daily": ("Billing Days", "Rate/Day (INR)"),
    "Monthly": ("Billed Qty (Months)", "Rate/Month (INR)"),
    # Yearly assignments are invoiced at rate/12 through the Monthly branch.
    "Yearly": ("Billed Qty (Months)", "Rate/Month (INR)"),
}


def invoice_unit_labels(db, invoice) -> tuple[str, str]:
    """Qty/Rate column labels resolved from the invoice's timesheet assignment.

    Shared by the PDF renderer AND the invoice detail API, so the on-screen
    "View Tax Invoice" and the downloaded PDF can never disagree about whether
    this project bills per hour, day, month or year. Resolved at render time
    (nothing is stored), which retroactively corrects invoices generated
    before billing-unit labelling existed. Any lookup failure falls back to
    the historical hourly wording — labels must never block an invoice.
    """
    try:
        ts_row = getattr(invoice, "timesheet", None)
        pe_id = getattr(ts_row, "project_employee_id", None) if ts_row else None
        if pe_id:
            from models import ProjectEmployee
            pe = db.get(ProjectEmployee, pe_id)
            unit = getattr(getattr(pe, "billing_unit", None), "value",
                           getattr(pe, "billing_unit", None))
            if unit in UNIT_LABELS:
                return UNIT_LABELS[unit]
    except Exception:
        pass
    return UNIT_LABELS["Hourly"]


class Totals(BaseModel):
    subtotal: float
    intra: bool
    cgst: float
    sgst: float
    igst: float
    total_gst: float
    total: float
    amount_in_words: str
    tax_in_words: str
    #: Rupee round-off added to sub-total + GST (None = not rounded).
    round_off: float | None = None


# ---------------------------------------------------------------------------
# Core numeric / tax helpers
# ---------------------------------------------------------------------------


def num(v: Any) -> float:
    try:
        if v is None or v == "":
            return 0.0
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def line_amount(it: LineItem | dict) -> float:
    """qty × rate, unless the billing engine supplied the exact amount (leave
    deduction applied) — then that figure wins so the PDF equals the invoice."""
    ov = it.get("amount_override") if isinstance(it, dict) else getattr(it, "amount_override", None)
    if ov is not None:
        return num(ov)
    if isinstance(it, dict):
        hours = num(it.get("billing_hours"))
        rate = num(it.get("rate_per_hour"))
    else:
        hours = num(it.billing_hours)
        rate = num(it.rate_per_hour)
    return hours * rate  # NO rounding


def normalize_state_code(code: Any) -> str:
    digits = re.sub(r"\D", "", str(code or ""))
    return digits[:2] if digits else ""


def buyer_state_code(buyer: Buyer | dict) -> str:
    if isinstance(buyer, dict):
        sc = buyer.get("state_code", "")
        gstn = buyer.get("gstn", "") or buyer.get("gstin", "")
    else:
        sc = buyer.state_code
        gstn = buyer.gstn
    norm = normalize_state_code(sc)
    if len(norm) == 2:
        return norm
    gst = str(gstn or "").strip().upper()
    if len(gst) >= 2 and gst[:2].isdigit():
        return gst[:2]
    return norm


def is_intra_state(buyer: Buyer | dict) -> bool:
    return buyer_state_code(buyer) == SELLER_STATE_CODE


import contextvars as _cv
from contextlib import contextmanager as _contextmanager

#: 0173 — the currency the invoice being rendered is in. Every renderer wraps
#: its work in `currency_context(inv)`, so `format_inr` prints "USD 40,000.00"
#: for a dollar invoice without each call site knowing about it.
_CURRENCY: "_cv.ContextVar[str]" = _cv.ContextVar("invoice_currency", default="INR")


@_contextmanager
def currency_context(inv_or_code):
    code = inv_or_code if isinstance(inv_or_code, str) else (getattr(inv_or_code, "currency", None) or "INR")
    token = _CURRENCY.set((code or "INR").upper())
    try:
        yield
    finally:
        _CURRENCY.reset(token)


def current_currency() -> str:
    return _CURRENCY.get()


def gst_labels(inv) -> tuple[str, str, str]:
    """(CGST, SGST, IGST) row labels — 0 % on a zero-rated invoice."""
    if getattr(inv, "zero_rated", False):
        return ("CGST @ 0%", "SGST @ 0%", "IGST @ 0%")
    return ("CGST @ 9%", "SGST @ 9%", "IGST @ 18%")


def format_inr(value: float) -> str:
    """Display currency: 'INR ' + en-IN 2dp (ASCII — ₹ tofu in PDF fonts).
    A dollar invoice (0173) prints 'USD ' + western grouping."""
    code = _CURRENCY.get()
    if code != "INR":
        v = float(value)
        return f"{code} {'-' if v < 0 else ''}{abs(v):,.2f}"
    # Force en-IN grouping for values that Python's default may miss for < 100000
    # Use locale-style manual grouping for Indian system.
    sign = "-" if value < 0 else ""
    abs_v = abs(float(value))
    whole, frac = f"{abs_v:.2f}".split(".")
    if len(whole) <= 3:
        grouped = whole
    else:
        last3 = whole[-3:]
        rest = whole[:-3]
        parts: list[str] = []
        while rest:
            parts.append(rest[-2:])
            rest = rest[:-2]
        grouped = ",".join(reversed(parts)) + "," + last3
    return f"INR {sign}{grouped}.{frac}"


# ---------------------------------------------------------------------------
# Amount in words (Indian Crore/Lakh — whole rupees only)
# ---------------------------------------------------------------------------

_ONES = [
    "", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine",
    "Ten", "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen",
    "Seventeen", "Eighteen", "Nineteen",
]
_TENS = ["", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety"]


def _two_digits(n: int) -> str:
    if n < 20:
        return _ONES[n]
    t, o = divmod(n, 10)
    return f"{_TENS[t]}{_ONES[o] and ' ' + _ONES[o] or ''}".strip()


def _three_digits(n: int) -> str:
    """Hundreds + 'and' + tens/ones when both present."""
    if n <= 0:
        return ""
    h, rest = divmod(n, 100)
    parts: list[str] = []
    if h:
        parts.append(f"{_ONES[h]} Hundred")
    if rest:
        if h:
            parts.append("and")
        parts.append(_two_digits(rest))
    return " ".join(parts)


def amount_in_words(amount: Any, code: str | None = None) -> str:
    """Round to whole rupees; ignore paise. 'Rupees … Only'. A dollar invoice
    (0173) reads 'US Dollars … and Cents … Only'."""
    code = (code or _CURRENCY.get() or "INR").upper()
    if code != "INR":
        from services.currency import amount_in_words as _foreign_words
        return _foreign_words(amount, code)
    try:
        val = float(amount)
    except (TypeError, ValueError):
        val = 0.0
    negative = val < 0
    rupees = int(round(abs(val)))  # whole rupees; paise ignored via round-to-int of absolute

    if rupees == 0:
        words = "Rupees Zero Only"
        return f"Minus {words}" if negative else words

    crore, rem = divmod(rupees, 1_00_00_000)
    lakh, rem = divmod(rem, 1_00_000)
    thousand, rem = divmod(rem, 1_000)

    parts: list[str] = []
    if crore:
        # crore may exceed 99
        if crore < 100:
            parts.append(f"{_two_digits(crore)} Crore")
        else:
            # rare; spell with three-digit chunks simply
            parts.append(f"{_three_digits(crore % 1000)} Crore" if crore < 1000 else f"{crore} Crore")
    if lakh:
        parts.append(f"{_two_digits(lakh)} Lakh")
    if thousand:
        parts.append(f"{_two_digits(thousand)} Thousand")
    if rem:
        parts.append(_three_digits(rem))

    body = " ".join(p for p in parts if p).replace("  ", " ").strip()
    words = f"Rupees {body} Only"
    return f"Minus {words}" if negative else words


# ---------------------------------------------------------------------------
# Totals
# ---------------------------------------------------------------------------


def format_round_off(value: float | None) -> str:
    """"+ INR 0.43" / "- INR 0.37" — the sign is the point of the line."""
    v = float(value or 0)
    return f"{'-' if v < 0 else '+'} {format_inr(abs(v))}"


def round_to_rupee(amount) -> tuple:
    """(exact to the paisa, nearest whole rupee) as Decimals, half up — the ONE
    rounding rule for the invoice "Round Off" line (5 Oct 2026)."""
    from decimal import Decimal, ROUND_HALF_UP

    exact = Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return exact, exact.quantize(Decimal("1"), rounding=ROUND_HALF_UP)


def fixed_totals_of(fixed: dict, intra_default: bool, code: str | None = None) -> Totals:
    """Totals exactly as Admin / CEO typed them (`invoices.amount_override`). PURE."""
    cgst, sgst, igst = num(fixed.get("cgst")), num(fixed.get("sgst")), num(fixed.get("igst"))
    total_gst = num(fixed.get("total_gst")) if fixed.get("total_gst") is not None else cgst + sgst + igst
    ro = fixed.get("round_off")
    total = num(fixed.get("grand_total"))
    return Totals(
        round_off=None if ro is None else num(ro),
        subtotal=num(fixed.get("sub_total")),
        intra=(cgst + sgst) > 0 if (cgst + sgst + igst) > 0 else intra_default,
        cgst=cgst, sgst=sgst, igst=igst, total_gst=total_gst, total=total,
        amount_in_words=amount_in_words(total, code),
        tax_in_words=amount_in_words(total_gst, code),
    )


def compute_totals(inv: Invoice | dict) -> Totals:
    if isinstance(inv, dict):
        items = inv.get("items") or []
        buyer = inv.get("buyer") or {}
        rounded = bool(inv.get("round_off"))
        fixed = inv.get("fixed_totals")
        code = inv.get("currency") or "INR"
        zero = bool(inv.get("zero_rated"))
    else:
        items = inv.items
        buyer = inv.buyer
        rounded = bool(getattr(inv, "round_off", False))
        fixed = getattr(inv, "fixed_totals", None)
        code = getattr(inv, "currency", None) or "INR"
        zero = bool(getattr(inv, "zero_rated", False))
    if fixed:
        return fixed_totals_of(fixed, is_intra_state(buyer), code)

    subtotal = sum(line_amount(it) for it in items)
    intra = is_intra_state(buyer)
    cgst = subtotal * 0.09 if intra and not zero else 0.0
    sgst = subtotal * 0.09 if intra and not zero else 0.0
    igst = 0.0 if intra or zero else subtotal * 0.18
    total_gst = cgst + sgst + igst
    total = subtotal + total_gst
    round_off = None
    if rounded:
        exact, whole = round_to_rupee(total)
        round_off, total = float(whole - exact), float(whole)
    return Totals(
        round_off=round_off,
        subtotal=subtotal,
        intra=intra,
        cgst=cgst,
        sgst=sgst,
        igst=igst,
        total_gst=total_gst,
        total=total,
        amount_in_words=amount_in_words(total, code),
        tax_in_words=amount_in_words(total_gst, code),
    )


# ---------------------------------------------------------------------------
# Line description + invoice numbering
# ---------------------------------------------------------------------------

_CSS_PREFIX_RE = re.compile(r"^contract\s+staffing\s+service\b", re.IGNORECASE)

_MONTH_ABBRS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
                "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_MONTH_FULL = (
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
)

_MONTH_IN_DESC_RE = re.compile(
    r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*[\-' ]\s*(\d{4}|\d{2})\b",
    re.IGNORECASE,
)


def _normalize_month_label(label: str | None) -> str:
    """Normalize 'Jul' / 'July' / 'Jul 2026' / 'Jul-2026' → 'Jul' or 'Jul 2026'."""
    raw = (label or "").strip()
    if not raw:
        return ""
    # Prefer full month+year match first (handles July 2026 / Jul-2026).
    m = _MONTH_IN_DESC_RE.search(raw)
    if m:
        mon = m.group(1)[:3].title()
        yr = m.group(2)
        if len(yr) == 2:
            yr = f"20{yr}"
        return f"{mon} {yr}"
    key = re.split(r"[\s\-–—]+", raw, maxsplit=1)[0].lower()
    abbr = next((a for a in _MONTH_ABBRS if a.lower() == key), "")
    if not abbr:
        try:
            abbr = _MONTH_ABBRS[_MONTH_FULL.index(key)]
        except ValueError:
            return ""
    return abbr


def line_description(employee_name: str | None, month_label: str | None = None) -> str:
    """Canonical line text: "Contract Staffing Service <Name>[ - <Mon YYYY>]".

    `month_label` (e.g. "Jul 2026" from service_month_label) is appended when
    given and not already present in the text. Single-arg callers unchanged.
    """
    raw = (employee_name or "").strip()
    mon = _normalize_month_label(month_label)

    name = raw
    if not name:
        name = ""
    elif _CSS_PREFIX_RE.match(name):
        name = re.sub(
            r"^contract\s+staffing\s+service\s*", "", name, flags=re.I,
        ).strip()
        found = month_from_line_description(name)
        if found:
            mon = mon or found
            name = _MONTH_IN_DESC_RE.sub("", name).strip(" -–—'").strip()
        # "Name - Mon YYYY" after CSS strip
        m = re.match(
            r"^(.+?)\s*[-–—]\s*([A-Za-z]+)(?:\s+(\d{4}))?\s*$", name,
        )
        if m:
            name = m.group(1).strip()
            if not mon:
                mon = _normalize_month_label(
                    f"{m.group(2)} {m.group(3)}" if m.group(3) else m.group(2)
                )
    else:
        found_m = month_from_line_description(name)
        found_n = _employee_from_line_description(name)
        is_legacy = (
            " — " in name
            or " – " in name
            or "professional services" in name.lower()
            or (found_m and found_n != name)
        )
        if is_legacy:
            name = found_n
            mon = mon or found_m

    name = (name or "").strip()
    if name and mon:
        return f"Contract Staffing Service {name} - {mon}"
    if name:
        return f"Contract Staffing Service {name}"
    if mon:
        return f"Contract Staffing Service - {mon}"
    return "Contract Staffing Service"


def service_month_label(month: int | None, year: int | None) -> str:
    """Service-period label "Jul 2026" for line descriptions ("" when unknown)."""
    try:
        m = int(month or 0)
        y = int(year or 0)
    except (TypeError, ValueError):
        return ""
    if not (1 <= m <= 12) or y <= 0:
        return ""
    return f"{_MONTH_ABBRS[m - 1]} {y}"


def month_from_line_description(desc: str | None) -> str:
    """Extract a "Mon YYYY" service-period label already present in a line."""
    m = _MONTH_IN_DESC_RE.search(desc or "")
    if not m:
        return ""
    return _normalize_month_label(m.group(0))


def employee_from_line_description(desc: str | None) -> str:
    """Public alias: employee name from a stored line description (any month
    suffix stripped so line_description(emp, mon) never duplicates it)."""
    name = _employee_from_line_description(desc)
    return _MONTH_IN_DESC_RE.sub("", name).strip(" -–—'").strip()


_NO_WITH_SUFFIX = re.compile(r"^(.*-)(\d+)(-[A-Za-z]+)$")
_NO_PLAIN = re.compile(r"^(.*-)(\d+)$")


def invoice_no_at(base: str, offset: int) -> str:
    """Increment the numeric group before optional trailing letter suffix."""
    base = (base or DEFAULT_INVOICE_NO).strip() or DEFAULT_INVOICE_NO
    offset = int(offset or 0)
    m = _NO_WITH_SUFFIX.match(base)
    if m:
        prefix, digits, suffix = m.group(1), m.group(2), m.group(3)
        n = int(digits) + offset
        return f"{prefix}{str(n).zfill(len(digits))}{suffix}"
    m = _NO_PLAIN.match(base)
    if m:
        prefix, digits = m.group(1), m.group(2)
        n = int(digits) + offset
        return f"{prefix}{str(n).zfill(len(digits))}"
    return f"{base}-{offset}"


def sanitize_filename_part(text: str, cap: int = 80) -> str:
    s = re.sub(r"[^\w\-]+", "_", str(text or ""), flags=re.UNICODE)
    s = re.sub(r"_+", "_", s).strip("_")
    return (s or "invoice")[:cap]


def file_stem(employee: str | None, number: str | None, *, proforma: bool = False,
              einvoice: bool = False) -> str:
    """ONE download name for every copy of an invoice (PDF, Word, the on-screen
    sheet's PDF): `<Employee>_<number>`, `Proforma_…` / `EInvoice_…` first."""
    prefix = "Proforma_" if proforma else ("EInvoice_" if einvoice else "")
    return f"{prefix}{sanitize_filename_part(employee or '')}_{sanitize_filename_part(number or DEFAULT_INVOICE_NO)}"


def pdf_filename(inv: Invoice | dict) -> str:
    if isinstance(inv, dict):
        items = inv.get("items") or []
        no = inv.get("invoice_no") or DEFAULT_INVOICE_NO
        emp = (items[0].get("employee_name") if items and isinstance(items[0], dict)
               else (items[0].employee_name if items else "")) or ""
        return f"{file_stem(emp, no)}.pdf"
    emp = inv.items[0].employee_name if inv.items else ""
    return f"{file_stem(emp, inv.invoice_no, proforma=inv.is_proforma, einvoice=inv.is_einvoice)}.pdf"


# ---------------------------------------------------------------------------
# Date helpers
# ---------------------------------------------------------------------------


def today_ddmmyyyy() -> str:
    return date.today().strftime("%d/%m/%Y")


def format_date_en_in(d: date | datetime | str | None) -> str:
    if d is None or d == "":
        return ""
    if isinstance(d, datetime):
        d = d.date()
    if isinstance(d, date):
        return d.strftime("%d/%m/%Y")
    s = str(d).strip()
    # Already dd/mm/yyyy?
    if re.match(r"^\d{2}/\d{2}/\d{4}$", s):
        return s
    # ISO
    try:
        if "T" in s:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).date().strftime("%d/%m/%Y")
        return date.fromisoformat(s[:10]).strftime("%d/%m/%Y")
    except ValueError:
        return s


def excel_serial_to_date(serial: Any) -> str:
    """Excel serial → dd/mm/yyyy (base 1899-12-30)."""
    try:
        n = float(serial)
    except (TypeError, ValueError):
        return str(serial or "").strip()
    if n <= 0:
        return ""
    dt = datetime(1899, 12, 30) + timedelta(days=n)
    return dt.strftime("%d/%m/%Y")


# ---------------------------------------------------------------------------
# Excel import / template / summary
# ---------------------------------------------------------------------------

_HEADER_FILL = PatternFill("solid", fgColor="263E8F")
_HEADER_FONT = Font(bold=True, color="FFFFFF")


def _norm_header(h: Any) -> str:
    s = str(h or "").lower().replace("\xa0", " ")
    s = re.sub(r"[:._\-()/]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _find_col(headers: list[str], *aliases: str) -> int | None:
    norms = [_norm_header(h) for h in headers]
    alias_norms = [_norm_header(a) for a in aliases]
    for i, h in enumerate(norms):
        if h in alias_norms:
            return i
    # partial / contains
    for i, h in enumerate(norms):
        for a in alias_norms:
            if a and (a in h or h in a):
                return i
    return None


def _sheet_by_names(wb, names: Iterable[str], fallback_index: int):
    lower = {s.title.lower(): s for s in wb.worksheets}
    for n in names:
        if n.lower() in lower:
            return lower[n.lower()]
    if fallback_index < len(wb.worksheets):
        return wb.worksheets[fallback_index]
    return wb.worksheets[0]


def _row_values(row) -> list[Any]:
    return [c.value for c in row]


def parse_excel_bulk(data: bytes, *, base_invoice_no: str = DEFAULT_INVOICE_NO,
                     invoice_date: str | None = None) -> list[Invoice]:
    """Parse multi-buyer workbook → list of Invoice (recomputed amounts)."""
    wb = load_workbook(io.BytesIO(data), data_only=True)
    buyers_ws = _sheet_by_names(
        wb, ["Sheet1", "Buyer", "Buyers", "Buyer Details"], 0,
    )
    items_ws = _sheet_by_names(
        wb, ["Sheet2", "Line Items", "Items", "Services", "Line Item"], 1,
    )

    buyer_rows = list(buyers_ws.iter_rows(values_only=False))
    if not buyer_rows:
        return []
    b_headers = [c.value for c in buyer_rows[0]]
    c_ship = _find_col(b_headers, "Shipping Details", "Shipping", "Ship To", "Ship-To")
    c_addr1 = _find_col(b_headers, "Address1", "Address 1", "Shipping Address")
    c_pan = _find_col(b_headers, "PAN", "PAN No", "PAN Number")
    c_gstn = _find_col(b_headers, "GSTN ID", "GSTIN", "GSTN", "GSTIN ID", "GST No")
    c_scode = _find_col(b_headers, "State Code", "StateCode")
    c_sname = _find_col(b_headers, "State Name", "State")
    c_buyer = _find_col(b_headers, "Buyer Details", "Buyer", "Bill To", "Bill-To")
    c_addr2 = _find_col(b_headers, "Address2", "Address 2", "Billing Address")

    buyers: list[Buyer] = []
    for row in buyer_rows[1:]:
        vals = _row_values(row)
        if not any(v not in (None, "") for v in vals):
            continue

        def cell(idx: int | None) -> str:
            if idx is None or idx >= len(vals) or vals[idx] is None:
                return ""
            return str(vals[idx]).strip()

        gstn = cell(c_gstn).upper()
        scode = normalize_state_code(cell(c_scode))
        if len(scode) != 2 and len(gstn) >= 2 and gstn[:2].isdigit():
            scode = gstn[:2]
        sname = cell(c_sname)
        if not sname and scode in _STATE_BY_CODE:
            sname = _STATE_BY_CODE[scode]
        buyers.append(Buyer(
            name=cell(c_buyer),
            address=cell(c_addr2),
            pan=cell(c_pan),
            gstn=gstn,
            state_code=scode,
            state_name=sname,
            shipping=cell(c_ship),
            shipping_address=cell(c_addr1),
        ))

    item_rows = list(items_ws.iter_rows(values_only=False))
    items: list[LineItem] = []
    po_no = None
    po_date = None
    if item_rows:
        i_headers = [c.value for c in item_rows[0]]
        c_desc = _find_col(
            i_headers, "Description Of service", "Description of Services",
            "Description", "Employee Name", "Service",
        )
        c_sac = _find_col(i_headers, "SAC Code", "SAC", "HSN", "HSN/SAC")
        c_hrs = _find_col(
            i_headers, "Billing Hours", "Billable Hours", "Hours", "Billing Hour",
        )
        c_rate = _find_col(
            i_headers, "Rate/Hour", "Rate Per Hour", "Rate", "Rate Hour",
        )
        c_po = _find_col(
            i_headers, "P.O. No", "PO No", "PO Number", "P O No", "Purchase Order",
        )
        c_pod = _find_col(
            i_headers, "P.O. Date", "PO Date", "P O Date", "Purchase Order Date",
        )
        for row in item_rows[1:]:
            vals = _row_values(row)

            def cell(idx: int | None) -> Any:
                if idx is None or idx >= len(vals):
                    return None
                return vals[idx]

            raw_desc = str(cell(c_desc) or "").strip()
            emp = re.sub(
                r"^contract\s+staffing\s+service\s*", "", raw_desc, flags=re.I,
            ).strip()
            sac = str(cell(c_sac) or DEFAULT_SAC).strip() or DEFAULT_SAC
            hours = num(cell(c_hrs))
            rate = num(cell(c_rate))
            if not (emp or hours or rate or (sac and sac != DEFAULT_SAC) or raw_desc):
                continue
            items.append(LineItem(
                employee_name=emp or raw_desc,
                sac=sac,
                billing_hours=hours,
                rate_per_hour=rate,
            ))
            if po_no is None and cell(c_po) not in (None, ""):
                po_no = str(cell(c_po)).strip()
            if po_date is None and cell(c_pod) not in (None, ""):
                raw_pod = cell(c_pod)
                if isinstance(raw_pod, (datetime, date)):
                    po_date = format_date_en_in(raw_pod)
                elif isinstance(raw_pod, (int, float)):
                    po_date = excel_serial_to_date(raw_pod)
                else:
                    po_date = str(raw_pod).strip()

    inv_date = invoice_date or today_ddmmyyyy()
    if not buyers:
        # Single invoice with items only
        return [Invoice(
            invoice_no=invoice_no_at(base_invoice_no, 0),
            invoice_date=inv_date,
            po_no=po_no,
            po_date=po_date,
            buyer=Buyer(),
            items=items,
        )] if items else []

    out: list[Invoice] = []
    for i, buyer in enumerate(buyers):
        out.append(Invoice(
            invoice_no=invoice_no_at(base_invoice_no, i),
            invoice_date=inv_date,
            po_no=po_no,
            po_date=po_date,
            buyer=buyer,
            items=list(items),
        ))
    return out


def build_template_xlsx() -> bytes:
    wb = Workbook()
    ws1 = wb.active
    ws1.title = "Sheet1"
    h1 = [
        "Shipping Details", "Address1", "PAN", "GSTN ID",
        "State Code", "State Name", "Buyer Details", "Address2",
    ]
    ws1.append(h1)
    for cell in ws1[1]:
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
        cell.alignment = Alignment(horizontal="center")
    ws1.append([
        "Acme Shipping", "Ship Addr Line", "ABCDE1234F", "27ABCDE1234F1Z5",
        "27", "Maharashtra", "Acme Buyer Pvt Ltd", "Bill Addr Line",
    ])

    ws2 = wb.create_sheet("Sheet2")
    h2 = [
        "Description Of service", "SAC Code", "Billing Hours", "Rate/Hour",
        "Amount (Rs.)", "P.O. No", "P.O. Date",
    ]
    ws2.append(h2)
    for cell in ws2[1]:
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
        cell.alignment = Alignment(horizontal="center")
    ws2.append([
        "Contract Staffing Service Rahul Sharma", DEFAULT_SAC, 176, 650,
        114400, "PO-1001", "01/04/2026",
    ])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_summary_xlsx(invoices: list[Invoice], day: date | None = None) -> bytes:
    day = day or date.today()
    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    headers = [
        "Sr No.", "Description", "Invoice No", "Sub Total",
        "C-GST", "S-GST", "I-GST", "Grand Total",
    ]
    ws.append(headers)
    for cell in ws[1]:
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
    for i, inv in enumerate(invoices, start=1):
        t = compute_totals(inv)
        desc = ""
        if inv.items:
            desc = line_description(inv.items[0].employee_name)
        ws.append([
            i,
            desc,
            inv.invoice_no,
            round(t.subtotal, 2),
            round(t.cgst, 2),
            round(t.sgst, 2),
            round(t.igst, 2),
            round(t.total, 2),
        ])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# CRM invoice → Tax Invoice model
# ---------------------------------------------------------------------------


def _employee_from_line_description(desc: str | None) -> str:
    text = (desc or "").strip()
    if not text:
        return ""
    if _CSS_PREFIX_RE.match(text):
        return re.sub(
            r"^contract\s+staffing\s+service\s*", "", text, flags=re.I,
        ).strip()
    # "Name — project professional services, …"
    for sep in (" — ", " - ", " – "):
        if sep in text:
            return text.split(sep, 1)[0].strip()
    return text


def einvoice_rows(inv: "Invoice") -> list[tuple[str, str]]:
    """PURE: the e-Invoice band — IRN, Ack No., Ack Date — in print order
    (the layout of the IRP's own e-invoice print: the three identifiers across
    the top, the QR beside them). Empty for an invoice with no IRN."""
    if not inv.is_einvoice:
        return []
    e = inv.einvoice or {}
    return [("IRN", str(e.get("irn") or "")), ("Ack No.", str(e.get("ack_no") or "—")),
            ("Ack Date", str(e.get("ack_date") or "—"))]


def map_crm_invoice_to_tax_invoice(db, invoice, *, share_base_url: str = "", einvoice: bool = False) -> Invoice:
    """Map a stored CRM Invoice ORM row → Tax Invoice model.

    `share_base_url` is the request origin, used for the "scan to view" QR link
    when no public base URL is configured in Settings."""
    from sqlalchemy import select
    from models import (
        Customer,
        CustomerBranch,
        POProjectAllocation,
        Project,
        PurchaseOrder,
    )
    from services.finance import resolve_billing_branch, resolve_buyer_state_code

    po = invoice.po
    if po is None and invoice.po_id:
        po = db.get(PurchaseOrder, invoice.po_id)

    project = invoice.project or db.get(Project, invoice.project_id)
    customer_id = po.customer_id if po else (project.customer_id if project else None)
    customer = db.get(Customer, customer_id) if customer_id else None

    billing_branch = None
    delivery_branch = None
    sac = default_sac()
    if po is not None:
        if po.delivery_branch_id:
            delivery_branch = db.get(CustomerBranch, po.delivery_branch_id)
        alloc = db.execute(
            select(POProjectAllocation).where(
                POProjectAllocation.po_id == po.id,
                POProjectAllocation.project_id == invoice.project_id,
            )
        ).scalar_one_or_none()
        if alloc is not None and alloc.hsn_sac:
            sac = effective_sac(alloc.hsn_sac)
    billing_branch = resolve_billing_branch(
        db, po=po, project=project, customer_id=customer_id,
    )
    if delivery_branch is None:
        delivery_branch = billing_branch

    # 0143 — print the buyer / shipping details the invoice was ISSUED with;
    # a later change to the customer's address never moves an issued invoice.
    from services import invoice_parties as _ip
    _snap = _ip.snapshot_of(invoice)
    if _snap is not None:
        _snap_customer, billing_branch, delivery_branch = _ip.as_namespaces(_snap)
        customer = _snap_customer or customer

    def _addr(branch, *, delivery: bool) -> str:
        return _ip.print_address(branch, delivery=delivery)

    gstn = (billing_branch.gstin if billing_branch else "") or ""
    scode, _src = resolve_buyer_state_code(
        override=getattr(invoice, "buyer_state_code", None),
        branch=billing_branch,
    )
    sname = (billing_branch.state if billing_branch else "") or _STATE_BY_CODE.get(scode, "")
    if scode in _STATE_BY_CODE:
        sname = sname or _STATE_BY_CODE[scode]
    # 24 Dec 2026: a foreign buyer (VinFast) prints its Tax Code and country, no GSTIN /
    # State — its tax ID's first digits are not an Indian state code.
    _country = ((getattr(billing_branch, "country", None) if billing_branch else None)
                or (getattr(customer, "country", None) if customer is not None else None) or "")
    _foreign, tax_code = foreign_buyer(zero_rated=bool(getattr(invoice, "zero_rated", False)),
                                       gstin=gstn, country=_country)
    if _foreign:
        gstn, scode, sname = "", "", ""

    buyer_name = ""
    if billing_branch is not None:
        buyer_name = billing_branch.branch_legal_name or billing_branch.branch_name or ""
    if not buyer_name and customer is not None:
        buyer_name = customer.legal_entity_name or customer.name or ""

    ship_name = ""
    if delivery_branch is not None:
        ship_name = delivery_branch.branch_legal_name or delivery_branch.branch_name or ""
    if not ship_name:
        ship_name = buyer_name

    # Column labels from the billing unit of the timesheet's assignment.
    qty_label, rate_label = invoice_unit_labels(db, invoice)

    # Billing breakdown (11 Sep 2026): cost basis, leave, per-day rate from the
    # figures frozen at approval — the reference invoice's column set.
    breakdown = billing_breakdown_for_invoice(db, invoice)
    columns = breakdown["columns"] if breakdown else None

    items: list[LineItem] = []
    lines = list(invoice.lines or [])
    lines.sort(key=lambda l: l.s_no or 0)
    for idx, line in enumerate(lines):
        desc = line.description
        item = LineItem(
            employee_name=employee_from_line_description(desc),
            service_month=month_from_line_description(desc),
            sac=sac,
            billing_hours=num(line.qty),
            rate_per_hour=num(line.rate),
        )
        # The stored line amount is what was invoiced — never qty × rate
        # recomputed (24 Nov 2026: a 4-decimal qty drifted totals by rupees).
        if line.amount is not None:
            item.amount_override = num(line.amount)
        if not getattr(invoice, "timesheet_id", None) and desc:
            item.description = str(desc)
        if breakdown and idx == 0:
            item.monthly_cost = breakdown["monthly_cost"]
            item.leave_days = breakdown["leave_days"]
            item.rate_per_day = breakdown["rate_per_day"]
            item.period_label = (f"{breakdown['period_label']} · {breakdown['part_label']}"
                                 if breakdown.get("part_label") and breakdown["period_label"]
                                 else breakdown["period_label"])
            item.billing_hours = breakdown["qty"]
            item.amount_override = num(line.amount) if line.amount is not None else breakdown["amount"]
        items.append(item)

    inv_no = (invoice.invoice_number or "").strip() or DEFAULT_INVOICE_NO
    po_no = po.po_number if po else None
    po_date = None
    if po is not None:
        raw = po.received_date or po.start_date
        po_date = format_date_en_in(raw) if raw else None

    # "Scan to view" QR (3 Sep 2026) — the same public link the on-screen sheet shows.
    share_url = None
    einv = None
    try:
        from services.invoice_share import share_links
        links = share_links(invoice.id, invoice.invoice_number, base_url=share_base_url)
        share_url = links["qr_target"]
        # The e-invoice (8 Oct 2026): its QR opens the PUBLIC e-invoice page,
        # which shows the invoice with its IRN / Ack No. / Ack Date.
        if einvoice and getattr(invoice, "irn_number", None):
            share_url = links["einvoice_url"]
            ack = getattr(invoice, "ack_date", None)
            einv = {"irn": invoice.irn_number, "ack_no": getattr(invoice, "ack_number", None) or "",
                    "ack_date": format_date_en_in(ack) if ack else ""}
    except Exception:
        share_url = None
    if getattr(invoice, "zero_rated", False) and einv is None:
        share_url = None   # 24 Dec 2026: no QR on an export (VinFast) invoice

    seller = seller_from_settings()
    from services.invoice_format import normalize_invoice_format
    return Invoice(
        qty_label=qty_label,
        rate_label=rate_label,
        columns=columns,
        kind=str(getattr(invoice, "kind", None) or "Tax"),
        invoice_format=normalize_invoice_format(getattr(invoice, "invoice_format", None)),
        round_off=getattr(invoice, "round_off", None) is not None,
        fixed_totals=getattr(invoice, "amount_override", None) or None,
        currency=(getattr(invoice, "currency", None) or "INR"),
        zero_rated=bool(getattr(invoice, "zero_rated", False)),
        lut_line=_lut_line_for(invoice),
        lut_number=_lut_number_for(invoice),
        einvoice=einv,
        seller=seller,
        bank=bank_from_settings(db, customer_id),
        footer_text=(seller.get("declaration") or DEFAULT_FOOTER),
        invoice_no=inv_no,
        invoice_date=format_date_en_in(invoice.invoice_date) or today_ddmmyyyy(),
        po_no=po_no,
        po_date=po_date,
        share_url=share_url,
        buyer=Buyer(
            name=buyer_name,
            address=_addr(billing_branch, delivery=False),
            pan=(billing_branch.pan if billing_branch else "") or "",
            gstn=gstn or "",
            state_code=scode,
            state_name=sname,
            shipping=ship_name,
            shipping_address=_addr(delivery_branch, delivery=True),
            tax_code=tax_code if _foreign else "",
            country=foreign_country(_country) if _foreign else "",
        ),
        items=items,
    )


def _lut_number_for(invoice) -> str:
    if not getattr(invoice, "zero_rated", False):
        return ""
    try:
        from services.currency import lut_details
        return lut_details().get("number") or ""
    except Exception:  # noqa: BLE001
        return ""


#: Printed under TAX INVOICE / PROFORMA INVOICE on a zero-rated invoice.

_CURRENCY_NAMES = {"USD": "US Dollar (USD)", "INR": "Indian Rupee (INR)"}


def export_rows(inv) -> list[tuple[str, str]]:
    """PURE — what a zero-rated (GST 0 %, export under LUT) invoice prints in
    place of the GST summary (5 Dec 2026). Reported: a VinFast Proforma printed
    CGST / SGST / IGST (0%) and "Total GST USD 0.00" twice for a customer GST
    does not apply to. Mirror of F-V2 ``GSTSummary.exportRows``."""
    code = str(getattr(inv, "currency", None) or "INR").upper()
    buyer = getattr(inv, "buyer", None)
    country = (getattr(buyer, "country", "") or "").strip() if buyer is not None else ""
    # 24 Dec 2026: the LUT ARN is printed once, in the header — not again here.
    return [("Tax treatment", "Zero-rated — no GST charged"),
            ("Place of supply", f"Outside India ({country})" if country else "Outside India"),
            ("Billing currency", _CURRENCY_NAMES.get(code, code))]


def header_meta_rows(inv, seller: dict) -> list[tuple[str, str]]:
    """PURE — the invoice-number block of every copy; an export invoice adds its LUT ARN."""
    rows = [("Invoice No.", inv.invoice_no), ("Invoice Date", inv.invoice_date),
            ("P.O. No.", inv.po_no or "—"), ("P.O. Date", inv.po_date or "—"),
            ("GSTIN No.", seller.get("gstin") or "—"), ("PAN No.", seller.get("pan") or "—")]
    number = (getattr(inv, "lut_number", "") or "").strip()
    if getattr(inv, "zero_rated", False) and number:
        rows.append(("LUT ARN", number))
    return rows


def _lut_line_for(invoice) -> str:
    if not getattr(invoice, "zero_rated", False):
        return ""
    try:
        # 24 Dec 2026: the LUT ARN prints once, in the header — the line is the note alone.
        from services.currency import lut_details
        return lut_details()["note"]
    except Exception:  # noqa: BLE001
        return ""


# ---------------------------------------------------------------------------
# PDF / HTML rendering
# ---------------------------------------------------------------------------


def _file_uri(path: Path) -> str:
    return path.resolve().as_uri() if path.exists() else ""


def _esc(s: Any) -> str:
    return (
        str(s or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _blank(v) -> bool:
    return str(v or "").strip() in ("", "—", "-")


def buyer_tax_lines(buyer) -> list[str]:
    """PURE — the PAN / GSTIN and State lines a buyer prints (5 Dec 2026). A customer
    outside India has none, so a blank line is left out instead of "GSTIN: —"."""
    out = []
    if not _blank(getattr(buyer, "tax_code", None)) or not _blank(getattr(buyer, "country", None)):
        # 24 Dec 2026 — a foreign buyer: its Tax Code and country, nothing Indian.
        bits = [f"Tax Code: {buyer.tax_code}" if not _blank(getattr(buyer, "tax_code", None)) else "",
                f"Country: {buyer.country}" if not _blank(getattr(buyer, "country", None)) else ""]
        return ["   ".join(b for b in bits if b)]
    ids = [f"PAN: {buyer.pan}" if not _blank(getattr(buyer, "pan", None)) else "",
           f"GSTIN: {buyer.gstn}" if not _blank(getattr(buyer, "gstn", None)) else ""]
    ids = "   ".join(x for x in ids if x)
    if ids:
        out.append(ids)
    name, code = getattr(buyer, "state_name", None), getattr(buyer, "state_code", None)
    if not _blank(name):
        out.append(f"State: {name}" + (f" ({code})" if not _blank(code) else ""))
    elif not _blank(code):
        out.append(f"State Code: {code}")
    return out


def _totals_html(inv, t, _gl, round_off_row: str) -> str:
    """The GST summary + totals boxes and the amount in words (HTML). A
    zero-rated invoice prints an "Export of services" box instead of the GST
    rows, no tax lines and no "Tax Amount (in Words)"."""
    if getattr(inv, "zero_rated", False):
        rows = "".join(f'<tr><td class="lab">{_esc(k)}</td><td class="val">{_esc(v)}</td></tr>'
                       for k, v in export_rows(inv))
        note = (f'<div style="margin-top:4px;font-weight:700;color:#173b7a">{_esc(inv.lut_line)}</div>'
                if inv.lut_line else "")
        return f"""<div class="gst-row">
    <div class="gst-box">
      <div style="font-weight:700;color:#173b7a;margin-bottom:3px">EXPORT OF SERVICES</div>
      <table>{rows}</table>
    </div>
    <div class="gst-box">
      <table>
        <tr><td class="lab">Sub Total</td><td class="val">{_esc(format_inr(t.subtotal))}</td></tr>
        <tr><td class="lab">GST</td><td class="val">Not applicable (LUT)</td></tr>
        {round_off_row}
        <tr class="grand"><td class="lab">TOTAL AMOUNT PAYABLE</td><td class="val">{_esc(format_inr(t.total))}</td></tr>
      </table>
    </div>
  </div>

  <div class="words">
    <div><strong>Amount Chargeable (in Words):</strong> {_esc(t.amount_in_words)}</div>
  </div>
  {note}"""
    return f"""<div class="gst-row">
    <div class="gst-box">
      <table>
        <tr><td class="lab">{_gl[0]}</td><td class="val">{_esc(format_inr(t.cgst))}</td></tr>
        <tr><td class="lab">{_gl[1]}</td><td class="val">{_esc(format_inr(t.sgst))}</td></tr>
        <tr><td class="lab">{_gl[2]}</td><td class="val">{_esc(format_inr(t.igst))}</td></tr>
        <tr><td class="lab">Total GST</td><td class="val">{_esc(format_inr(t.total_gst))}</td></tr>
      </table>
    </div>
    <div class="gst-box">
      <table>
        <tr><td class="lab">Sub Total</td><td class="val">{_esc(format_inr(t.subtotal))}</td></tr>
        <tr><td class="lab">{_gl[0]}</td><td class="val">{_esc(format_inr(t.cgst))}</td></tr>
        <tr><td class="lab">{_gl[1]}</td><td class="val">{_esc(format_inr(t.sgst))}</td></tr>
        <tr><td class="lab">{_gl[2]}</td><td class="val">{_esc(format_inr(t.igst))}</td></tr>
        <tr><td class="lab">Total GST Tax</td><td class="val">{_esc(format_inr(t.total_gst))}</td></tr>
        {round_off_row}
        <tr class="grand"><td class="lab">GRAND TOTAL</td><td class="val">{_esc(format_inr(t.total))}</td></tr>
      </table>
    </div>
  </div>

  <div class="words">
    <div><strong>Amount Chargeable (in Words):</strong> {_esc(t.amount_in_words)}</div>
    <div style="margin-top:3px"><strong>Tax Amount (in Words):</strong> {_esc(t.tax_in_words)}</div>
  </div>"""



def _buyer_tax_html(buyer) -> str:
    return "".join(f"{_esc(t)}<br/>" for t in buyer_tax_lines(buyer))


def render_invoice_html(inv: Invoice, totals: Totals | None = None) -> str:
    with currency_context(inv):
        return _render_invoice_html(inv, totals)


def _render_invoice_html(inv: Invoice, totals: Totals | None = None) -> str:
    _gl = gst_labels(inv)
    t = totals or compute_totals(inv)
    round_off_row = (f'<tr><td class="lab">Round Off</td><td class="val">{_esc(format_round_off(t.round_off))}</td></tr>'
                     if t.round_off is not None else "")
    logo = _file_uri(LOGO_PATH)
    seal = _file_uri(SEAL_PATH)

    seller = inv.seller or seller_from_settings()
    bank = inv.bank or bank_from_settings()
    columns = service_columns(inv)
    ncols = len(columns)
    _TH_CLASS = {"sno": "col-sno", "desc": "col-desc", "sac": "col-sac", "cost": "col-hrs",
                 "qty": "col-q", "leave": "col-q", "per_day": "col-rate", "hours": "col-hrs",
                 "rate": "col-rate", "amount": "col-amt"}

    def _td(it, key: str, index: int) -> str:
        if key == "desc":
            desc = _esc(service_cell(it, key, index))
            if getattr(it, "period_label", ""):
                desc = f"{desc}<br/><span class='muted'>Billing period {_esc(it.period_label)}</span>"
            return f"<td>{desc}</td>"
        align = SERVICE_COLUMN_ALIGN.get(key, "r")
        return f"<td class='{align}'>{_esc(service_cell(it, key, index))}</td>"

    rows_html = []
    for i, it in enumerate(inv.items or [], start=1):
        rows_html.append("<tr>" + "".join(_td(it, key, i) for key, _ in columns) + "</tr>")
    while len(rows_html) < 5:
        rows_html.append("<tr class='spacer'><td>&nbsp;</td>" + "<td></td>" * (ncols - 1) + "</tr>")

    head_html = "".join(f"<th class='{_TH_CLASS.get(key, 'col-q')}'>{_esc(label)}</th>"
                        for key, label in columns)
    # Description takes whatever width the other columns leave (a column the
    # customer switched off hands its share to the description).
    _PCT = {"col-sno": 6, "col-sac": 9, "col-hrs": 12, "col-q": 9, "col-rate": 15, "col-amt": 14}
    desc_pct = max(20, 100 - sum(_PCT[_TH_CLASS[key]] for key, _ in columns if key != "desc"))
    title_class = "tax-title proforma" if inv.is_proforma else "tax-title"
    meta_rows_html = "\n          ".join(
        f'<tr><td class="k">{_esc(k)}</td><td class="sep">:</td><td>{_esc(v)}</td></tr>'
        for k, v in header_meta_rows(inv, seller))

    seller_addr = ", ".join(x for x in (seller.get("address_line1"), seller.get("address_line2")) if x)
    seller_addr_html = _esc(seller_addr)
    buyer_addr_html = "<br/>".join(_esc(line) for line in (inv.buyer.address or "").split("\n") if line)
    website_url = (seller.get("footer_website_url") or "").strip()
    website_label = (seller.get("website") or website_url.replace("https://", "").replace("http://", "")).strip()
    if website_url and not website_url.lower().startswith(("http://", "https://")):
        website_url = "https://" + website_url
    footer_extra = (seller.get("footer_text") or "").strip()
    bank_addr = ", ".join(x for x in (bank.get("branch"), bank.get("bank_address")) if x)

    # "Scan to view" QR (3 Sep 2026) beside the declaration — the public link.
    qr_html = ""
    einv_html = ""
    if inv.is_einvoice:
        # e-Invoice band (8 Oct 2026): IRN · Ack No. · Ack Date across the top
        # with the QR beside them — the QR opens the public e-invoice page.
        # Compact (21 Oct 2026): IRN on its own line, Ack No. and Ack Date side
        # by side — the three-row band pushed a multi-line invoice to page 2.
        cells = dict(einvoice_rows(inv))
        rows = (f"<tr><td class='k'>IRN</td><td class='sep'>:</td><td class='v' colspan='4'>{_esc(cells.get('IRN'))}</td></tr>"
                f"<tr><td class='k'>Ack No.</td><td class='sep'>:</td><td class='v'>{_esc(cells.get('Ack No.'))}</td>"
                f"<td class='k ack-date'>Ack Date</td><td class='sep'>:</td><td class='v'>{_esc(cells.get('Ack Date'))}</td></tr>")
        band_qr = ""
        try:
            from services.invoice_share import qr_svg_data_url
            src = qr_svg_data_url(inv.share_url or "", size_px=200) if inv.share_url else None
            if src:
                band_qr = (f"<div class='einv-qr'><img src='{src}' alt='Scan to view this e-invoice' "
                           "width='64' height='64'/><div class='qr-cap'>Scan to view</div></div>")
        except Exception:
            band_qr = ""
        einv_html = (f"<div class='einv'><div class='einv-main'><div class='einv-tag'>e-Invoice</div>"
                     f"<table class='einv-table'>{rows}</table></div>{band_qr}</div>")
    elif getattr(inv, "share_url", None):
        try:
            from services.invoice_share import qr_svg_data_url
            qr_src = qr_svg_data_url(inv.share_url, size_px=160)
            if qr_src:
                qr_html = (
                    "<div class='qr'>"
                    f"<img src='{qr_src}' alt='Scan to view this invoice' width='68' height='68'/>"
                    "<div class='qr-cap'>Scan to view<br/>this invoice</div>"
                    "</div>"
                )
        except Exception:
            qr_html = ""

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<title>{inv.title} {_esc(inv.invoice_no)}</title>
<style>
@page {{ size: A4; margin: 0; }}
* {{ box-sizing: border-box; }}
html, body {{
  margin: 0; padding: 0;
  font-family: Inter, "Segoe UI", Helvetica, Arial, sans-serif;
  font-size: 9.5pt; color: #1F2937; background: #fff;
  -webkit-print-color-adjust: exact; print-color-adjust: exact;
}}
.page {{
  width: 210mm; min-height: 297mm; padding: 8mm 9mm 6mm;
  display: flex; flex-direction: column; gap: 5px;
}}
:root {{
  --navy: #173B7A; --orange: #F59E0B; --border: #D9E2EC;
  --ink: #1F2937; --muted: #64748B; --light: #F8FAFC;
}}
.header {{ display: flex; gap: 0; border: 1px solid var(--border); }}
.header-left {{ width: 52%; padding: 8px 10px; }}
.header-right {{
  width: 48%; padding: 8px 10px; border-left: 1px solid var(--border);
}}
.logo {{ height: 36px; margin-bottom: 4px; }}
.seller-name {{
  font-weight: 700; color: var(--navy); font-size: 10.5pt;
  text-transform: uppercase; margin-bottom: 2px;
}}
.seller-meta {{ color: var(--muted); font-size: 8.5pt; line-height: 1.35; margin-top: 2px; }}
.icon-line {{
  display: flex; align-items: flex-start; gap: 5px;
  color: var(--muted); font-size: 8pt; line-height: 1.35; margin-top: 2px;
}}
.icon-line svg {{
  flex-shrink: 0; width: 11px; height: 11px; margin-top: 1px; color: var(--navy);
}}
.tax-title {{
  font-family: "Playfair Display", Georgia, serif;
  font-size: 26px; font-weight: 700; letter-spacing: 0.06em;
  text-transform: uppercase; color: var(--navy); margin: 0 0 8px; text-align: left;
}}
.tax-title.proforma {{ color: {PROFORMA_COLOR}; }}
.meta-body {{ }}
.meta-table {{ width: auto; border-collapse: collapse; font-size: 8.5pt; }}
.meta-table td {{ padding: 2px 0; }}
.meta-table .k {{ color: var(--muted); white-space: nowrap; padding-right: 2px; }}
.meta-table .sep {{ color: var(--muted); padding: 0 6px 0 2px; }}
.wordmark {{ color: var(--orange); font-weight: 700; font-size: 9pt; }}
.cards {{ display: flex; gap: 6px; }}
.card {{ flex: 1; border: 1px solid var(--border); }}
.card-h {{
  background: var(--navy); color: #fff; font-weight: 700;
  font-size: 8.5pt; letter-spacing: 0.04em; padding: 4px 8px;
}}
.card-b {{ padding: 6px 8px; font-size: 8.5pt; line-height: 1.4; min-height: 72px; }}
.card-b .muted {{ color: var(--muted); }}
table.services {{
  width: 100%; border-collapse: collapse; border: 1px solid var(--border);
  table-layout: fixed;
}}
table.services th {{
  background: var(--navy); color: #fff; font-weight: 600;
  font-size: 8pt; padding: 5px 4px; text-align: left;
}}
table.services td {{
  border-top: 1px solid var(--border); padding: 4px; font-size: 8.5pt;
  vertical-align: top; height: 18px;
}}
table.services .c {{ text-align: center; }}
table.services .r {{ text-align: right; }}
table.services tr.spacer td {{ height: 16px; color: transparent; }}
.col-sno {{ width: 6%; }} .col-desc {{ width: {desc_pct}%; }} .col-sac {{ width: 9%; }}
.col-hrs {{ width: 12%; }} .col-q {{ width: 9%; }} .col-rate {{ width: 15%; }} .col-amt {{ width: 14%; }}
table.services th {{ font-size: {"7pt" if ncols > 6 else "8pt"}; line-height: 1.2; }}
.contact a {{ color: #fff; text-decoration: underline; font-weight: 600; }}
.gst-row {{ display: flex; gap: 6px; }}
.gst-box {{ flex: 1; border: 1px solid var(--border); }}
.gst-box table {{ width: 100%; border-collapse: collapse; font-size: 8.5pt; }}
.gst-box td {{ padding: 3px 8px; border-top: 1px solid var(--border); }}
.gst-box tr:first-child td {{ border-top: 0; }}
.gst-box .lab {{ color: var(--ink); }}
.gst-box .val {{ text-align: right; font-variant-numeric: tabular-nums; }}
.grand {{
  background: var(--navy); color: #fff; font-weight: 700;
}}
.grand .val, .grand .lab {{ color: #fff; }}
.words {{
  border: 1px solid var(--border); padding: 6px 8px; font-size: 8.5pt;
  background: var(--light);
}}
.words .rs {{
  display: inline-block; width: 18px; height: 18px; line-height: 18px;
  text-align: center; background: var(--navy); color: #fff;
  border-radius: 3px; font-weight: 700; margin-right: 6px;
}}
.footer2 {{ display: flex; gap: 6px; }}
.footer2 > div {{
  flex: 1; border: 1px solid var(--border); padding: 6px 8px; font-size: 8pt;
}}
.footer2 h4 {{
  margin: 0 0 4px; color: var(--navy); font-size: 8.5pt; letter-spacing: 0.03em;
}}
.seal {{ height: 40px; margin-top: 4px; }}
.qr {{ position: absolute; right: 8px; top: 6px; text-align: center; width: 72px; }}
.qr img {{ width: 68px; height: 68px; display: block; margin: 0 auto; }}
.qr-cap {{ font-size: 6.5pt; color: var(--muted, #64748B); line-height: 1.2; margin-top: 2px; }}
.einv {{ display: flex; align-items: center; justify-content: space-between; gap: 10px;
  margin: 0; padding: 4px 10px; border: 1px solid #1D4ED8; border-radius: 6px; background: #EFF6FF; }}
.einv-main {{ min-width: 0; flex: 1; }}
.einv-tag {{ display: inline-block; background: #1D4ED8; color: #fff; font-weight: 700; font-size: 7pt;
  letter-spacing: .08em; text-transform: uppercase; padding: 0 8px; border-radius: 999px; margin-bottom: 2px; }}
.einv-table {{ border-collapse: collapse; font-size: 8pt; }}
.einv-table td {{ padding: 0 4px 0 0; vertical-align: top; }}
.einv-table td.k {{ font-weight: 700; white-space: nowrap; color: #1E3A8A; }}
.einv-table td.k.ack-date {{ padding-left: 18px; }}
.einv-table td.v {{ word-break: break-all; font-family: "SFMono-Regular", Consolas, monospace; font-size: 7.5pt; }}
.einv-qr {{ text-align: center; width: 70px; flex-shrink: 0; }}
.einv-qr img {{ width: 64px; height: 64px; display: block; margin: 0 auto; }}
.contact {{
  margin-top: auto; background: var(--navy); color: #fff;
  text-align: center; padding: 5px 8px; font-size: 8pt; letter-spacing: 0.02em;
}}
.contact span {{ margin: 0 8px; }}
</style>
<link rel="preconnect" href="https://fonts.googleapis.com"/>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600;700&family=Playfair+Display:wght@700&display=swap" rel="stylesheet"/>
</head>
<body>
<div class="page">
  <div class="header">
    <div class="header-left">
      {"<img class='logo' src='" + logo + "' alt='Karnex'/>" if logo else "<div class='wordmark'>KARNEX</div>"}
      <div class="seller-name">{_esc(seller.get("name"))}</div>
      {"<div class='seller-meta'><i>" + _esc(seller.get("tagline")) + "</i></div>" if seller.get("tagline") else ""}
      <div class="icon-line">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M20 10c0 6-8 12-8 12s-8-6-8-12a8 8 0 0 1 16 0Z"/><circle cx="12" cy="10" r="3"/></svg>
        <span>{seller_addr_html}</span>
      </div>
      <div class="icon-line">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M6 22V4a2 2 0 0 1 2-2h8a2 2 0 0 1 2 2v18Z"/><path d="M6 12H4a2 2 0 0 0-2 2v6a2 2 0 0 0 2 2h2"/><path d="M18 9h2a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2h-2"/><path d="M10 6h4"/><path d="M10 10h4"/><path d="M10 14h4"/><path d="M10 18h4"/></svg>
        <span>State Name: {_esc(seller.get("state"))} &nbsp; State Code: {_esc(seller.get("state_code"))}</span>
      </div>
      <div class="icon-line">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect width="20" height="16" x="2" y="4" rx="2"/><path d="m22 7-8.97 5.7a1.94 1.94 0 0 1-2.06 0L2 7"/></svg>
        <span>Email: {_esc(seller.get("email") or seller.get("contact_email"))}</span>
      </div>
      <div class="icon-line">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M16 10h2"/><path d="M16 14h2"/><path d="M6.17 15a3 3 0 0 1 5.66 0"/><circle cx="9" cy="11" r="2"/><rect x="2" y="5" width="20" height="14" rx="2"/></svg>
        <span>CIN No.: {_esc(seller.get("cin"))}</span>
      </div>
    </div>
    <div class="header-right">
      <div class="{title_class}">{inv.title}</div>
      <div class="meta-body">
        <table class="meta-table">
          {meta_rows_html}
        </table>
      </div>
    </div>
  </div>
  {einv_html}

  <div class="cards">
    <div class="card">
      <div class="card-h">BUYER DETAILS</div>
      <div class="card-b">
        <strong>{_esc(inv.buyer.name)}</strong><br/>
        {buyer_addr_html or "—"}<br/>
        {_buyer_tax_html(inv.buyer)}
        <span class="muted">Shipping:</span> {_esc(inv.buyer.shipping or "—")}<br/>
        {_esc(inv.buyer.shipping_address or "")}
      </div>
    </div>
    <div class="card">
      <div class="card-h">SUPPLIER / BANK DETAILS</div>
      <div class="card-b">
        <span class="muted">PAN No.:</span> {_esc(seller.get("pan"))}<br/>
        <span class="muted">GSTIN No.:</span> {_esc(seller.get("gstin"))}<br/>
        <span class="muted">Bank Name &amp; Address:</span> {_esc(bank.get("bank_name"))}{(", " + _esc(bank_addr)) if bank_addr else ""}<br/>
        <span class="muted">Bank Account No.:</span> {_esc(bank.get("account_number"))}<br/>
        <span class="muted">IFSC Code:</span> {_esc(bank.get("ifsc"))}
      </div>
    </div>
  </div>

  <table class="services">
    <thead>
      <tr>{head_html}</tr>
    </thead>
    <tbody>
      {"".join(rows_html)}
    </tbody>
  </table>

  {_totals_html(inv, t, _gl, round_off_row)}

  <div class="footer2">
    <div>
      <h4>BANK DETAILS</h4>
      Bank Name: {_esc(bank.get("bank_name"))}<br/>
      Account Name: {_esc(bank.get("account_name"))}<br/>
      Account No.: {_esc(bank.get("account_number"))}<br/>
      IFSC Code: {_esc(bank.get("ifsc"))}<br/>
      Branch: {_esc(bank.get("branch") or "—")}<br/>
      Account Type: {_esc(bank.get("account_type") or "—")}
      {("<br/>SWIFT: " + _esc(bank.get("swift_code"))) if bank.get("swift_code") else ""}
      {("<br/>UPI: " + _esc(bank.get("upi_id"))) if bank.get("upi_id") else ""}
    </div>
    <div style="position:relative">
      {qr_html}
      <h4>Declaration</h4>
      {_esc(inv.footer_text)}<br/><br/>
      <strong>{_esc(seller.get("signatory_line") or "For Karnex Software Solutions Pvt. Ltd.")}</strong><br/>
      {"<img class='seal' src='" + seal + "' alt='seal'/>" if seal else ""}
      <div>Authorized Signatory</div>
    </div>
  </div>

  <div class="contact">
    {("<a href='" + _esc(website_url) + "'>" + _esc(website_label) + "</a>") if website_url else "<span>" + _esc(website_label) + "</span>"}
    {("<span>" + _esc(footer_extra) + "</span>") if footer_extra else ""}
  </div>
</div>
</body>
</html>"""


def _weasyprint_available() -> bool:
    try:
        import weasyprint  # noqa: F401
        # Import may succeed but GTK missing — probe HTML()
        from weasyprint import HTML  # noqa: F401
        return True
    except Exception:
        return False


#: One-page fit (21 Oct 2026, reported: the e-invoice printed on two pages).
#: An invoice is ONE sheet. When the layout spills, the same HTML is rendered
#: again with each tier added in turn — tighter spacing first, then smaller
#: type — and the first tier that fits on one A4 page wins. Every tier keeps
#: every printed value; only whitespace and type size change.
_FIT_TIERS = (
    # 1: drop the full-page height (the footer no longer pins to the bottom),
    #    empty filler rows and fixed minimum card heights.
    """.page { min-height: 0 !important; padding: 7mm 8mm 5mm !important; gap: 4px !important; }
    .contact { margin-top: 6px !important; }
    .card-b { min-height: 0 !important; }
    table.services tr.spacer { display: none; }""",
    # 2: smaller type and logo / seal / QR.
    """html, body { font-size: 8.5pt !important; }
    .card-b, .gst-box table, .words, table.services td, .meta-table { font-size: 7.8pt !important; }
    .footer2 > div, .icon-line, .seller-meta { font-size: 7.5pt !important; }
    .tax-title { font-size: 21px !important; margin-bottom: 4px !important; }
    .logo { height: 28px !important; } .seal { height: 30px !important; }
    .qr img, .einv-qr img { width: 54px !important; height: 54px !important; }
    .gst-box td { padding: 2px 8px !important; } .card-b, .words, .footer2 > div { padding: 4px 8px !important; }""",
    # 3: last resort for very long invoices.
    """html, body { font-size: 7.8pt !important; }
    .card-b, .gst-box table, .words, table.services td, table.services th, .meta-table,
    .footer2 > div, .icon-line { font-size: 7pt !important; line-height: 1.25 !important; }
    .page { padding: 5mm 7mm 4mm !important; gap: 3px !important; }
    .header-left, .header-right { padding: 5px 8px !important; }""",
)


def _with_fit_css(html: str, tiers: int) -> str:
    css = "\n".join(_FIT_TIERS[:tiers])
    return html.replace("</head>", f"<style>/* one-page fit */\n{css}\n</style>\n</head>", 1)


def _pdf_via_weasyprint(html: str) -> bytes:
    from weasyprint import HTML
    doc = HTML(string=html, base_url=str(STATIC_DIR)).render()
    tiers = 0
    while len(doc.pages) > 1 and tiers < len(_FIT_TIERS):
        tiers += 1
        doc = HTML(string=_with_fit_css(html, tiers), base_url=str(STATIC_DIR)).render()
    if len(doc.pages) > 1:
        logger.warning("tax invoice still %s pages after the one-page fit", len(doc.pages))
    return doc.write_pdf()


def _pdf_via_reportlab(inv: Invoice, totals: Totals) -> bytes:
    with currency_context(inv):
        return _pdf_via_reportlab_inner(inv, totals)


def _pdf_via_reportlab_inner(inv: Invoice, totals: Totals) -> bytes:
    _gl = gst_labels(inv)
    """A4 PDF fallback when WeasyPrint/GTK is unavailable (Windows)."""
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.lib.colors import HexColor, white, black
    from reportlab.platypus import (
        SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, Image,
    )
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_LEFT

    navy = HexColor("#173B7A")
    border = HexColor("#D9E2EC")
    muted = HexColor("#64748B")

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf, pagesize=A4,
        leftMargin=9 * mm, rightMargin=9 * mm,
        topMargin=8 * mm, bottomMargin=6 * mm,
    )
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="InvTitle", fontName="Times-Bold", fontSize=18,
                              textColor=HexColor(PROFORMA_COLOR) if inv.is_proforma else navy,
                              alignment=TA_LEFT, spaceAfter=4))
    styles.add(ParagraphStyle(name="InvSmall", fontSize=7.5, textColor=muted, leading=10))
    styles.add(ParagraphStyle(name="InvBody", fontSize=8, textColor=black, leading=11))
    styles.add(ParagraphStyle(name="InvHead", fontSize=9, textColor=navy, fontName="Helvetica-Bold"))
    styles.add(ParagraphStyle(name="InvWhite", fontSize=8, textColor=white, fontName="Helvetica-Bold"))

    story: list[Any] = []
    logo_flow = None
    if LOGO_PATH.exists():
        try:
            logo_flow = Image(str(LOGO_PATH), width=90, height=28)
        except Exception:
            logo_flow = None

    left_bits = []
    if logo_flow:
        left_bits.append(logo_flow)
    seller = inv.seller or seller_from_settings()
    bank = inv.bank or bank_from_settings()
    seller_addr = ", ".join(x for x in (seller.get("address_line1"), seller.get("address_line2")) if x)
    left_bits.append(Paragraph(f"<b>{_esc(seller.get('name'))}</b>", styles["InvHead"]))
    if seller.get("tagline"):
        left_bits.append(Paragraph(f"<i>{_esc(seller.get('tagline'))}</i>", styles["InvSmall"]))
    left_bits.append(Paragraph(_esc(seller_addr), styles["InvSmall"]))
    left_bits.append(Paragraph(
        f"Email: {_esc(seller.get('email') or seller.get('contact_email'))}<br/>"
        f"State: {_esc(seller.get('state'))} ({_esc(seller.get('state_code'))})"
        f"<br/>CIN: {_esc(seller.get('cin'))}",
        styles["InvSmall"],
    ))

    right_bits = [
        Paragraph(inv.title, styles["InvTitle"]),
        Paragraph(
            f"Invoice No.: <b>{_esc(inv.invoice_no)}</b><br/>"
            f"Invoice Date: {_esc(inv.invoice_date)}<br/>"
            f"P.O. No.: {_esc(inv.po_no or '—')}<br/>"
            f"P.O. Date: {_esc(inv.po_date or '—')}<br/>"
            f"Supplier PAN No. {_esc(seller.get('pan'))}<br/>"
            f"GSTIN No. {_esc(seller.get('gstin'))}"
            + (f"<br/>LUT ARN: {_esc(inv.lut_number)}"
               if getattr(inv, "zero_rated", False) and (inv.lut_number or "").strip() else ""),
            styles["InvBody"],
        ),
    ]

    # Build nested tables for header columns
    left_tbl = Table([[b] for b in left_bits], colWidths=[95 * mm])
    right_tbl = Table([[b] for b in right_bits], colWidths=[88 * mm])
    header = Table([[left_tbl, right_tbl]], colWidths=[98 * mm, 90 * mm])
    header.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.5, border),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("LINEBEFORE", (1, 0), (1, 0), 0.5, border),
    ]))
    story.append(header)
    story.append(Spacer(1, 4))
    if inv.is_einvoice:
        # e-Invoice band (8 Oct 2026) — the same three identifiers + QR.
        band_rows = [[Paragraph(f"<b>{_esc(k)}</b>", styles["InvSmall"]),
                      Paragraph(_esc(v), styles["InvSmall"])] for k, v in einvoice_rows(inv)]
        band_left = Table([[Paragraph("<b>e-Invoice</b>", styles["InvBody"]), ""]] + band_rows,
                          colWidths=[20 * mm, 140 * mm])
        band_cells = [band_left]
        if inv.share_url:
            try:
                from reportlab.graphics.barcode.qr import QrCodeWidget
                from reportlab.graphics.shapes import Drawing
                qw = QrCodeWidget(inv.share_url, barLevel="M")
                x0, y0, x1, y1 = qw.getBounds()
                side = 24 * mm
                qd = Drawing(side, side, transform=[side / ((x1 - x0) or 1), 0, 0, side / ((y1 - y0) or 1), 0, 0])
                qd.add(qw)
                band_cells.append(qd)
            except Exception:
                pass
        band = Table([band_cells], colWidths=[162 * mm, 26 * mm][:len(band_cells)])
        band.setStyle(TableStyle([
            ("BOX", (0, 0), (-1, -1), 0.6, HexColor("#1D4ED8")),
            ("BACKGROUND", (0, 0), (-1, -1), HexColor("#EFF6FF")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ]))
        story.append(band)
        story.append(Spacer(1, 4))

    buyer_p = Paragraph(
        f"<b>{_esc(inv.buyer.name)}</b><br/>{_esc(inv.buyer.address)}"
        + "".join(f"<br/>{_esc(t)}" for t in buyer_tax_lines(inv.buyer)),
        styles["InvBody"],
    )
    bank_addr = ", ".join(x for x in (bank.get("bank_name"), bank.get("branch"), bank.get("bank_address")) if x)
    bank_p = Paragraph(
        f"PAN No.: {_esc(seller.get('pan'))}<br/>GSTIN No.: {_esc(seller.get('gstin'))}<br/>"
        f"Bank Name &amp; Address: {_esc(bank_addr)}<br/>"
        f"Bank Account No.: {_esc(bank.get('account_number'))}<br/>IFSC Code: {_esc(bank.get('ifsc'))}",
        styles["InvBody"],
    )
    bh = Paragraph("BUYER DETAILS", styles["InvWhite"])
    sh = Paragraph("SUPPLIER / BANK DETAILS", styles["InvWhite"])
    cards = Table(
        [[bh, sh], [buyer_p, bank_p]],
        colWidths=[94 * mm, 94 * mm],
    )
    cards.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), navy),
        ("BOX", (0, 0), (0, -1), 0.5, border),
        ("BOX", (1, 0), (1, -1), 0.5, border),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, 0), 4),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 4),
    ]))
    story.append(cards)
    story.append(Spacer(1, 4))

    styles.add(ParagraphStyle(name="InvCell", fontSize=7.5, leading=9.5, textColor=black))
    styles.add(ParagraphStyle(name="InvTh", fontSize=6.8, leading=8.5, textColor=white, fontName="Helvetica-Bold"))

    def _p(text: str, st: str = "InvCell") -> Paragraph:
        return Paragraph(text, styles[st])

    columns = service_columns(inv)
    # Fixed widths per column; whatever is switched off is given to the
    # description so the table always spans the page (188 mm printable).
    base_w = {"sno": 11, "sac": 16, "cost": 24, "qty": 17, "leave": 16, "per_day": 27,
              "hours": 22, "rate": 28, "amount": 27}
    desc_w = 188 - sum(base_w[k] for k, _ in columns if k != "desc")
    col_w = [(desc_w if k == "desc" else base_w[k]) * mm for k, _ in columns]

    svc_data = [[_p(_esc(label), "InvTh") for _, label in columns]]
    for i, it in enumerate(inv.items or [], start=1):
        row = []
        for key, _ in columns:
            if key == "desc":
                desc = _esc(service_cell(it, key, i))
                if getattr(it, "period_label", ""):
                    desc += f"<br/><font color='#64748B'>Billing period {_esc(it.period_label)}</font>"
                row.append(_p(desc))
            else:
                row.append(service_cell(it, key, i))
        svc_data.append(row)
    while len(svc_data) < 6:
        svc_data.append([""] * len(columns))
    svc = Table(svc_data, colWidths=col_w, repeatRows=1)
    svc.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), navy),
        ("TEXTCOLOR", (0, 0), (-1, 0), white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 7.5),
        ("GRID", (0, 0), (-1, -1), 0.4, border),
        *[("ALIGN", (ci, 0), (ci, -1), {"c": "CENTER", "l": "LEFT"}.get(SERVICE_COLUMN_ALIGN.get(key, "r"), "RIGHT"))
          for ci, (key, _) in enumerate(columns)],
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    story.append(svc)
    story.append(Spacer(1, 4))

    zero = bool(getattr(inv, "zero_rated", False))
    if zero:
        # 5 Dec 2026 — export under LUT: no GST rows at all.
        left_gst = [["EXPORT OF SERVICES", ""], *[[k, v] for k, v in export_rows(inv)]]
        right_gst = [
            ["Sub Total", format_inr(totals.subtotal)],
            ["GST", "Not applicable (LUT)"],
            *([["Round Off", format_round_off(totals.round_off)]] if totals.round_off is not None else []),
            ["TOTAL AMOUNT PAYABLE", format_inr(totals.total)],
        ]
    else:
        left_gst = [
            [_gl[0], format_inr(totals.cgst)],
            [_gl[1], format_inr(totals.sgst)],
            [_gl[2], format_inr(totals.igst)],
            ["Total GST", format_inr(totals.total_gst)],
        ]
        right_gst = [
            ["Sub Total", format_inr(totals.subtotal)],
            [_gl[0], format_inr(totals.cgst)],
            [_gl[1], format_inr(totals.sgst)],
            [_gl[2], format_inr(totals.igst)],
            ["Total GST Tax", format_inr(totals.total_gst)],
            *([["Round Off", format_round_off(totals.round_off)]] if totals.round_off is not None else []),
            ["GRAND TOTAL", format_inr(totals.total)],
        ]
    lg = Table(left_gst, colWidths=[50 * mm, 40 * mm])
    rg = Table(right_gst, colWidths=[50 * mm, 40 * mm])
    for tbl in (lg, rg):
        tbl.setStyle(TableStyle([
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("ALIGN", (1, 0), (1, -1), "RIGHT"),
            ("GRID", (0, 0), (-1, -1), 0.4, border),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ]))
    rg.setStyle(TableStyle([
        ("BACKGROUND", (0, -1), (-1, -1), navy),
        ("TEXTCOLOR", (0, -1), (-1, -1), white),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
    ]))
    if zero:
        lg.setStyle(TableStyle([
            ("SPAN", (0, 0), (-1, 0)),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("TEXTCOLOR", (0, 0), (-1, 0), navy),
        ]))
    gst_row = Table([[lg, rg]], colWidths=[94 * mm, 94 * mm])
    story.append(gst_row)
    story.append(Spacer(1, 4))

    story.append(Paragraph(
        f"<b>Amount Chargeable (in Words):</b> {_esc(totals.amount_in_words)}"
        + ("" if zero else f"<br/><b>Tax Amount (in Words):</b> {_esc(totals.tax_in_words)}")
        + (f"<br/><b>{_esc(inv.lut_line)}</b>" if inv.lut_line else ""),
        styles["InvBody"],
    ))
    story.append(Spacer(1, 4))

    bank_f = Paragraph(
        f"<b>BANK DETAILS</b><br/>Bank Name: {_esc(bank.get('bank_name'))}<br/>"
        f"Account Name: {_esc(bank.get('account_name'))}<br/>"
        f"Account No.: {_esc(bank.get('account_number'))}<br/>IFSC Code: {_esc(bank.get('ifsc'))}<br/>"
        f"Branch: {_esc(bank.get('branch') or '—')}<br/>Account Type: {_esc(bank.get('account_type') or '—')}"
        + (f"<br/>SWIFT: {_esc(bank.get('swift_code'))}" if bank.get("swift_code") else "")
        + (f"<br/>UPI: {_esc(bank.get('upi_id'))}" if bank.get("upi_id") else ""),
        styles["InvBody"],
    )
    decl_bits = [
        Paragraph(f"<b>Declaration</b><br/>{_esc(inv.footer_text)}", styles["InvBody"]),
        Paragraph(f"<b>{_esc(seller.get('signatory_line') or 'For Karnex Software Solutions Pvt. Ltd.')}</b>", styles["InvBody"]),
    ]
    if SEAL_PATH.exists():
        try:
            decl_bits.append(Image(str(SEAL_PATH), width=40, height=40))
        except Exception:
            pass
    decl_bits.append(Paragraph("Authorized Signatory", styles["InvSmall"]))
    # "Scan to view" QR (3 Sep 2026) — reportlab's own QR widget, so the
    # fallback PDF carries the same code as the WeasyPrint one.
    qr_col = None
    if getattr(inv, "share_url", None) and not inv.is_einvoice:   # an e-invoice has its QR in the band
        try:
            from reportlab.graphics.barcode.qr import QrCodeWidget
            from reportlab.graphics.shapes import Drawing
            qw = QrCodeWidget(inv.share_url, barLevel="M")
            x0, y0, x1, y1 = qw.getBounds()
            side = 22 * mm
            qd = Drawing(side, side, transform=[side / ((x1 - x0) or 1), 0, 0, side / ((y1 - y0) or 1), 0, 0])
            qd.add(qw)
            qr_col = Table([[qd], [Paragraph("Scan to view this invoice", styles["InvSmall"])]],
                           colWidths=[26 * mm])
        except Exception:
            qr_col = None
    if qr_col is not None:
        decl_tbl = Table([[Table([[b] for b in decl_bits], colWidths=[64 * mm]), qr_col]],
                         colWidths=[64 * mm, 26 * mm])
        decl_tbl.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
    else:
        decl_tbl = Table([[b] for b in decl_bits], colWidths=[90 * mm])
    foot = Table([[bank_f, decl_tbl]], colWidths=[94 * mm, 94 * mm])
    foot.setStyle(TableStyle([
        ("BOX", (0, 0), (0, 0), 0.4, border),
        ("BOX", (1, 0), (1, 0), 0.4, border),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
    ]))
    story.append(foot)
    story.append(Spacer(1, 6))
    website_url = (seller.get("footer_website_url") or "").strip()
    if website_url and not website_url.lower().startswith(("http://", "https://")):
        website_url = "https://" + website_url
    website_label = (seller.get("website") or website_url.replace("https://", "").replace("http://", "")).strip()
    footer_extra = (seller.get("footer_text") or "").strip()
    styles.add(ParagraphStyle(name="InvFoot", fontSize=7.5, textColor=white, alignment=1))
    link_html = (f"<a href='{_esc(website_url)}' color='white'><u>{_esc(website_label)}</u></a>"
                 if website_url else _esc(website_label))
    contact = Table([[Paragraph(link_html + (f"  ·  {_esc(footer_extra)}" if footer_extra else ""), styles["InvFoot"])]],
                    colWidths=[188 * mm])
    contact.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), navy),
        ("TEXTCOLOR", (0, 0), (-1, -1), white),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("FONTSIZE", (0, 0), (-1, -1), 7.5),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(contact)

    doc.build(story)
    return buf.getvalue()


@dataclass
class PdfResult:
    content: bytes
    media_type: str
    filename: str
    engine: str  # weasyprint | reportlab | html


def render_pdf(inv: Invoice) -> PdfResult:
    totals = compute_totals(inv)
    html = render_invoice_html(inv, totals)
    fname = pdf_filename(inv)
    try:
        pdf = _pdf_via_weasyprint(html)
        return PdfResult(pdf, "application/pdf", fname, "weasyprint")
    except Exception:
        try:
            pdf = _pdf_via_reportlab(inv, totals)
            return PdfResult(pdf, "application/pdf", fname, "reportlab")
        except Exception:
            return PdfResult(
                html.encode("utf-8"),
                "text/html; charset=utf-8",
                fname.replace(".pdf", ".html"),
                "html",
            )


def build_bulk_zip(invoices: list[Invoice], day: date | None = None) -> bytes:
    day = day or date.today()
    day_s = day.isoformat()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for inv in invoices:
            result = render_pdf(inv)
            zf.writestr(result.filename, result.content)
        summary = build_summary_xlsx(invoices, day)
        zf.writestr(f"Invoice_Summary_{day_s}.xlsx", summary)
    # Rename is handled by Content-Disposition on the response
    return buf.getvalue()


def seller_public_dict() -> dict:
    """Seller block for the standalone generator — Settings ▸ Invoice values
    (11 Sep 2026); the module constants are the last-resort fallback."""
    sd = seller_from_settings()
    bk = bank_from_settings()
    if sd.get("name") and sd.get("cin"):
        addr = ", ".join(x for x in (sd.get("address_line1"), sd.get("address_line2")) if x)
        return {
            "name": sd.get("name"),
            "address": addr,
            "state_name": sd.get("state"),
            "state_code": sd.get("state_code"),
            "email": sd.get("email"),
            "cin": sd.get("cin"),
            "pan": sd.get("pan"),
            "gstin": sd.get("gstin"),
            "bank_name": ", ".join(x for x in (bk.get("bank_name"), bk.get("branch")) if x),
            "bank_name_short": bk.get("bank_name"),
            "bank_acc": bk.get("account_number"),
            "ifsc": bk.get("ifsc"),
            "branch": bk.get("branch"),
            "contact_web": sd.get("website"),
            "contact_email": sd.get("contact_email"),
            "contact_phone": sd.get("phone"),
            "contact_loc": ", ".join(x for x in (sd.get("city"), sd.get("state"), sd.get("country")) if x),
            "sac_code": sd.get("sac_code") or DEFAULT_SAC,
            "declaration": sd.get("declaration") or DEFAULT_FOOTER,
            "footer_website_url": sd.get("footer_website_url"),
        }
    return {
        "name": SELLER_NAME,
        "address": SELLER_ADDRESS,
        "state_name": SELLER_STATE_NAME,
        "state_code": SELLER_STATE_CODE,
        "email": SELLER_EMAIL,
        "cin": SELLER_CIN,
        "pan": SELLER_PAN,
        "gstin": SELLER_GSTIN,
        "bank_name": BANK_NAME,
        "bank_name_short": BANK_NAME_SHORT,
        "bank_acc": BANK_ACC,
        "ifsc": BANK_IFSC,
        "branch": BANK_BRANCH,
        "contact_web": CONTACT_WEB,
        "contact_email": CONTACT_EMAIL,
        "contact_phone": CONTACT_PHONE,
        "contact_loc": CONTACT_LOC,
    }
