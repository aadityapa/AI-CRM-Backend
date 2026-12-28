"""CRM reports — any CRM role (Admin implicit); every report supports ?format=csv."""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, Request

import rate_limit as _rl
from rate_limit import REPORT_RATE
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from crm_deps import CurrentUser, any_crm_role, gated_read, get_crm_db, not_hidden, role_required, subtab_gate
from models import AppSetting
from schemas.common import envelope
from services import reports as svc
from services.deployed_invoices import GROUPS, deployed_invoices
from services.placements_report import placements_report
from services.revenue_export import build_deployed_workbook, build_revenue_workbook, build_tracker_workbook
from services.revenue_invoice_tracker import invoice_tracker
from services.revenue_report import (
    TARGET_FY_KEY, TARGET_FY_PREFIX, TARGET_MONTH_KEY, TARGET_MONTH_PREFIX, Month, Period, fy_for,
    revenue_report,
)
from services.crm_common import rows_to_csv

router = APIRouter(prefix="/api/reports", tags=["CRM: Reports"])

#: The three operational reports follow the Reports TAB (7 Oct 2026): an
#: untemplated login of any CRM role reads them as before; a templated /
#: custom-role login needs the `reports` grant (a GM has it, an Interviewer
#: does not). The CEO revenue reports stay `role_required()`.
REPORTS_READ = gated_read("reports")

#: The money pages — Revenue report, its placements split, the Excel pack, and
#: (in dashboards.py) the Dashboard's Finance tab. 19 Oct 2026 (user decision):
#: Finance works them in full, the Sales family (Sales · Sales Head · the Sales
#: Manager, who carries Sales) reads them, Admin / CEO always. By ROLE only — a
#: template grant never widens a P&L view.
FINANCE_VIEW_ROLES = ("Finance", "Sales", "Sales_Head")
FINANCE_VIEW = role_required(*FINANCE_VIEW_ROLES)
#: Changing what the CEO is measured against (targets) — Finance + Admin / CEO.
FINANCE_EDIT = role_required("Finance")

#: Sub-tabs (22 Oct 2026): a template may switch each report on or off for its
#: logins (`crm_deps.subtab_gate`). Revenue is also what Financial Reports ▸
#: Profit reads, so either sub-tab opens it. Untemplated logins: unchanged.
REVENUE_READ = subtab_gate("reports", ("revenue", "financial"), FINANCE_VIEW)
OPP_REPORT_READ = subtab_gate("reports", "opportunities", REPORTS_READ)
PROFILE_REPORT_READ = subtab_gate("reports", "profiles", REPORTS_READ)
PRODUCTIVITY_READ = subtab_gate("reports", "productivity", REPORTS_READ)
#: The month's invoices per customer, ready to paste into a mail (23 Oct 2026):
#: Sales · Sales Manager (implied Sales) · Sales Head · Finance + Admin / CEO by
#: role; a template's "Invoice Summary" tick admits anyone else.
INVOICE_SUMMARY_READ = subtab_gate("reports", "invoice_summary", FINANCE_VIEW)
#: Candidate Billing Data (9 Dec 2026): every Sales login (Sales · Sales Manager ·
#: Sales Head) + Finance + Admin / CEO by role; a role's "Candidate Billing Data"
#: tick admits anyone else.
CANDIDATE_BILLING_READ = subtab_gate("reports", "candidate_billing", FINANCE_VIEW)


#: RMG Productivity (24 Dec 2026, user rule: "only RMG & Admin, CEO") — by ROLE;
#: no role tick widens it (a GM / Sales / TA login is refused here too).
RMG_PRODUCTIVITY = not_hidden("reports/rmg_productivity", role_required("RMG"))
#: Who may SET targets for the TA team (24 Dec 2026) — the same people, by role.
TA_TARGETS_SET = role_required("RMG")


def _respond(rows: list[dict], format: str | None, filename: str):
    if (format or "").strip().lower() == "csv":
        return rows_to_csv(rows, filename)  # csv bypasses the envelope
    return envelope(rows)


def _window(date_from: date | None, date_to: date | None) -> None:
    if date_from and date_to and date_to < date_from:
        raise HTTPException(status_code=400, detail="'to' must not be before 'from'")


@router.get("/opportunities")
def opportunities_report(
    team: str | None = Query(None, description="Sales | RMG | TA (creator holds this role)"),
    status: str | None = Query(None, description="UI group (Active/On Hold/Rejected/Closed/Archived) or exact stage"),
    customer_id: int | None = Query(None, ge=1),
    date_from: date | None = Query(None, alias="from", description="Created on or after (YYYY-MM-DD)"),
    date_to: date | None = Query(None, alias="to", description="Created on or before (YYYY-MM-DD)"),
    format: str | None = Query(None, description="csv for file download"),
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(OPP_REPORT_READ),
):
    _window(date_from, date_to)
    rows = svc.opportunities_report(db, team=team, status=status, customer_id=customer_id,
                                    date_from=date_from, date_to=date_to)
    if (format or "").strip().lower() == "csv":
        return rows_to_csv([{k: v for k, v in r.items() if k != "customer_id"} for r in rows],
                           "opportunities_report.csv")
    return envelope(rows, meta={"summary": svc.opportunities_summary(rows)})


@router.get("/candidate-profiles")
def candidate_profiles_report(
    team: str | None = Query(None, description="Sales | RMG | TA (TA = the candidacy's owner)"),
    status: str | None = Query(None, description="UI group (Active/Rejected/Joined) or exact pipeline status"),
    customer_id: int | None = Query(None, ge=1),
    date_from: date | None = Query(None, alias="from", description="Applied on or after (YYYY-MM-DD)"),
    date_to: date | None = Query(None, alias="to", description="Applied on or before (YYYY-MM-DD)"),
    format: str | None = Query(None, description="csv for file download"),
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(PROFILE_REPORT_READ),
):
    _window(date_from, date_to)
    rows = svc.candidate_profiles_report(db, team=team, status=status, customer_id=customer_id,
                                         date_from=date_from, date_to=date_to)
    if (format or "").strip().lower() == "csv":
        # A file gets the status WORDS, not the badge object.
        rows = [{**{k: v for k, v in r.items() if k not in ("candidate_status", "customer_id")},
                 "status": (r.get("candidate_status") or {}).get("label"),
                 "stage": ((r.get("candidate_status") or {}).get("stage") or {}).get("label")} for r in rows]
        return rows_to_csv(rows, "candidate_profiles_report.csv")
    return envelope(rows, meta={"summary": svc.candidate_profiles_summary(rows)})


@router.get("/recruiter-productivity")
def recruiter_productivity_report(
    date_from: date | None = Query(None, alias="from", description="Range start (YYYY-MM-DD)"),
    date_to: date | None = Query(None, alias="to", description="Range end (YYYY-MM-DD)"),
    format: str | None = Query(None, description="csv for file download"),
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(PRODUCTIVITY_READ),
):
    _window(date_from, date_to)
    rows, meta = svc.recruiter_productivity_report(db, date_from=date_from, date_to=date_to)
    if (format or "").strip().lower() == "csv":
        # The file reads like the table: names, not ids / flags.
        hidden = {"user_id", "is_ta", "username"}
        return rows_to_csv([{k: v for k, v in r.items() if k not in hidden} for r in rows],
                           "recruiter_productivity_report.csv")
    return envelope(rows, meta=meta)


# ------------------------------------------------------------ targets for the TA team

class TaTargetMonthIn(BaseModel):
    month: str = Field(pattern=r"^\d{4}-\d{2}$")
    #: {figure: {day | week | month: whole number}}
    targets: dict[str, dict[str, int | None]] = Field(default_factory=dict)


class TaTargetsIn(BaseModel):
    user_ids: list[int] = Field(min_length=1, max_length=200)
    #: One entry per month, no gap; an empty `targets` = no target that month.
    months: list[TaTargetMonthIn] = Field(min_length=1, max_length=12)
    #: True: the last month's target carries on; False: afterwards what they had before.
    until_changed: bool = True


@router.get("/ta-targets")
@_rl.limit(REPORT_RATE)
def ta_targets_board(
    request: Request,
    view: str = Query("day", description="day | week | month | quarter | year"),
    day: date | None = Query(None, description="Any day in the period; blank = today"),
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(any_crm_role),
):
    """RMG / GM / Admin / CEO: every TA. A TA: their own row. Others: 403 (in the service)."""
    from services import ta_targets
    return envelope(ta_targets.board(db, user, view, day))


@router.get("/ta-targets/mine")
def ta_targets_mine(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(any_crm_role)):
    from services import ta_targets
    return envelope(ta_targets.mine(db, user))


@router.put("/ta-targets")
def ta_targets_save(payload: TaTargetsIn, db: Session = Depends(get_crm_db),
                    user: CurrentUser = Depends(TA_TARGETS_SET)):
    from services import ta_targets
    data = ta_targets.save(db, user, payload.user_ids, [m.model_dump() for m in payload.months], payload.until_changed)
    db.commit()
    return envelope(data, message=data["message"])


# ------------------------------------------------------------ RMG productivity

class RmgEntryIn(BaseModel):
    month: str = Field(pattern=r"^\d{4}-\d{2}$")
    #: Whose report — Admin / CEO only; blank = the caller's own.
    person_id: int | None = Field(default=None, ge=1)
    numbers: dict[str, int | None] = Field(default_factory=dict)
    notes: dict[str, str | None] = Field(default_factory=dict)


@router.get("/rmg-productivity")
@_rl.limit(REPORT_RATE)
def rmg_productivity(
    request: Request,
    month: str | None = Query(None, description="YYYY-MM; blank = this month"),
    person_id: int | None = Query(None, ge=1, description="One RMG person; blank = the whole team"),
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(RMG_PRODUCTIVITY),
):
    from services import rmg_productivity as rp
    return envelope(rp.report(db, month, person_id, user))


@router.get("/rmg-productivity/details")
@_rl.limit(REPORT_RATE)
def rmg_productivity_details(
    request: Request,
    metric: str = Query(...),
    month: str | None = Query(None),
    person_id: int | None = Query(None, ge=1),
    scope: str = Query("month", description="month | previous | to_date"),
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(RMG_PRODUCTIVITY),
):
    """The records behind one figure — the same list it was counted from."""
    from services import rmg_productivity as rp
    return envelope(rp.details(db, metric, month, person_id, scope))


@router.get("/rmg-productivity/attention")
def rmg_productivity_attention(db: Session = Depends(get_crm_db),
                               user: CurrentUser = Depends(RMG_PRODUCTIVITY)):
    from services import rmg_productivity as rp
    return envelope(rp.attention(db, user))


@router.put("/rmg-productivity/entry")
def rmg_productivity_entry(payload: RmgEntryIn, db: Session = Depends(get_crm_db),
                           user: CurrentUser = Depends(RMG_PRODUCTIVITY)):
    """Figures and notes Orbit does not hold, typed by RMG for a month."""
    from services import rmg_productivity as rp
    data = rp.save_entry(db, user, payload.month, payload.person_id, payload.numbers, payload.notes)
    db.commit()
    return envelope(data, message="Saved in the report")


class RmgNamesIn(BaseModel):
    #: Logins taken out of the names list / put in beside the automatic ones.
    hidden: list[int] = Field(default_factory=list, max_length=500)
    added: list[int] = Field(default_factory=list, max_length=500)


@router.get("/rmg-productivity/names")
def rmg_productivity_names(db: Session = Depends(get_crm_db), user: CurrentUser = Depends(role_required())):
    """Whose names the report lists — Admin / CEO only."""
    from services import rmg_productivity as rp
    return envelope(rp.names_page(db))


@router.put("/rmg-productivity/names")
def rmg_productivity_save_names(payload: RmgNamesIn, db: Session = Depends(get_crm_db),
                                user: CurrentUser = Depends(role_required())):
    from services import rmg_productivity as rp
    data = rp.save_names(db, user, payload.hidden, payload.added)
    db.commit()
    return envelope(data, message="Names saved")


@router.get("/rmg-productivity/export.xlsx")
@_rl.limit(REPORT_RATE)
def rmg_productivity_export(
    request: Request,
    month: str | None = Query(None),
    person_id: int | None = Query(None, ge=1),
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(RMG_PRODUCTIVITY),
):
    from services import rmg_productivity as rp
    from services.ist import now_ist
    today = now_ist().date()
    book = rp.build(db, rp.M.parse(month, today), today=today)
    rp.check_person(book, person_id)
    return Response(rp.workbook(book, person_id),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="RMG-Productivity-{book.month.key}.xlsx"'})


@router.get("/invoice-summary")
@_rl.limit(REPORT_RATE)   # 16 Dec 2026: a looping page must not take the server down
def invoice_summary_report(
    request: Request,  # required by slowapi when the limiter is active
    month: str | None = Query(None, description="YYYY-MM; blank = current month"),
    basis: str = Query("invoice", description="invoice = dated in the month · work = for the month's work"),
    customer_id: int | None = Query(None),
    format: str | None = Query(None, description="csv for file download"),
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(INVOICE_SUMMARY_READ),
):
    """The month's tax invoices per customer — Sr · number · date · amount · tax ·
    total · "Contract Staffing Service <employee> - <Mon YYYY>" — for Sales to send
    each customer (23 Oct 2026, services/invoice_summary.py)."""
    from services.invoice_summary import invoice_summary
    try:
        data = invoice_summary(db, month=month, basis=(basis or "invoice").strip().lower(),
                               customer_id=customer_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if (format or "").strip().lower() == "csv":
        flat = [{"Customer": g["customer"], "Sr.": r["sr"], "Invoice Number": r["invoice_number"],
                 "Invoice Date": r["invoice_date"], "Invoice Amount": r["invoice_amount"],
                 "Tax Amount": r["tax_amount"], "Total Amount": r["total_amount"],
                 "Description": r["description"]} for g in data["groups"] for r in g["rows"]]
        return rows_to_csv(flat, f"invoice_summary_{data['month']}.csv")
    return envelope(data)


@router.get("/candidate-billing")
@_rl.limit(REPORT_RATE)   # 16 Dec 2026: a looping page must not take the server down
def candidate_billing_report(
    request: Request,  # required by slowapi when the limiter is active
    period: str = Query("month", description="month | quarter | fy | custom | all"),
    month: str | None = Query(None, description="YYYY-MM anchor for month / quarter / fy"),
    date_from: str | None = Query(None, description="YYYY-MM (custom)"),
    date_to: str | None = Query(None, description="YYYY-MM (custom)"),
    customer_id: int | None = Query(None, ge=1),
    branch_id: int | None = Query(None, ge=0, description="0 = no branch on record"),
    project_id: int | None = Query(None, ge=1),
    employee_id: int | None = Query(None, ge=1),
    owner_id: int | None = Query(None, ge=1, description="the Sales person who raised the deal"),
    mine: bool = Query(False, description="only deals I raised"),
    status: str | None = Query(None, description="CSV of Draft · Submitted · Approved · Rejected; blank = Approved"),
    invoiced: str | None = Query(None, description="yes | no | proforma"),
    search: str = Query(""),
    min_hours: float | None = Query(None, ge=0),
    sort: str = Query("month_desc"),
    group_by: str | None = Query(None),
    format: str | None = Query(None, description="csv | xlsx"),
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(CANDIDATE_BILLING_READ),
):
    """Emp ID · Client · Resource Name · Billing Month · Hours · Days, one row per
    timesheet (services/candidate_billing.py)."""
    from services import candidate_billing as cb
    statuses = None
    if status is not None:
        statuses = [s.strip() for s in status.split(",") if s.strip()] if status.strip().lower() != "all" \
            else list(cb.STATUSES)
    try:
        data = cb.candidate_billing(db, period=period, anchor=month, date_from=date_from, date_to=date_to,
                                    customer_id=customer_id, branch_id=branch_id, project_id=project_id,
                                    employee_id=employee_id, owner_id=(user.id if mine else owner_id),
                                    statuses=statuses, invoiced=(invoiced or None), search=search,
                                    min_hours=min_hours, sort=sort, group_by=(group_by or None))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    fmt = (format or "").strip().lower()
    stem = "candidate_billing_" + (data["window"]["label"] or "all").replace(" ", "_").replace("–", "to")
    if fmt == "csv":
        return Response(content=cb.to_csv(data["rows"]), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{stem}.csv"'})
    if fmt == "xlsx":
        return Response(content=cb.to_xlsx(data["rows"], data["window"]["label"], data["totals"]),
                        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="{stem}.xlsx"'})
    return envelope(data)


@router.get("/revenue")
@_rl.limit(REPORT_RATE)   # 16 Dec 2026: a looping page must not take the server down
def revenue(
    request: Request,  # required by slowapi when the limiter is active
    month: str | None = Query(None, description="YYYY-MM anchor; blank = current month"),
    period: str | None = Query(None, description="month | quarter | fy (default month)"),
    customer_id: int | None = Query(None, ge=1, description="Narrow the whole report to one customer"),
    project_id: int | None = Query(None, ge=1, description="Narrow the whole report to one project"),
    branch_id: int | None = Query(None, ge=0, description="Narrow to one customer branch's projects; 0 = no branch"),
    db: Session = Depends(get_crm_db),
    # CEO view (18 Sep 2026); since 19 Oct 2026 Finance + the Sales family read it
    # too (FINANCE_VIEW, by role — templates cannot widen it).
    user: CurrentUser = Depends(REVENUE_READ),
):
    """`month` is the ANCHOR at every zoom: `?month=2026-09&period=quarter` is
    the quarter containing September 2026, so existing `?month=` links (the
    month-close email, the dashboard tile) keep resolving unchanged."""
    try:
        return envelope(revenue_report(db, month, period_raw=period, customer_id=customer_id,
                                       project_id=project_id, branch_id=branch_id))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/revenue/invoice-tracker")
@_rl.limit(REPORT_RATE)   # 16 Dec 2026: a looping page must not take the server down
def revenue_invoice_tracker(
    request: Request,  # required by slowapi when the limiter is active
    month: str | None = Query(None, description="YYYY-MM anchor; blank = current month"),
    period: str | None = Query(None, description="month | quarter | fy (default month)"),
    customer_id: int | None = Query(None, ge=1),
    project_id: int | None = Query(None, ge=1),
    branch_id: int | None = Query(None, ge=0),
    format: str | None = Query(None, description="xlsx = download the table as Excel"),
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(REVENUE_READ),   # same readers as the page
):
    """Finance's invoice tracker (24 Nov 2026): one row per issued tax invoice of
    the page's period and scope — resource, billing month, days, amount, GST,
    invoice, and whether the money was received. `format=xlsx` downloads it."""
    try:
        data = invoice_tracker(db, month, period, customer_id=customer_id,
                               project_id=project_id, branch_id=branch_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if (format or "").lower() == "xlsx":
        return Response(
            content=build_tracker_workbook(data),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition":
                     f'attachment; filename="karnex-invoice-tracker-{data["period_key"]}.xlsx"'},
        )
    return envelope(data)


@router.get("/revenue/deployed-invoices")
@_rl.limit(REPORT_RATE)
def revenue_deployed_invoices(
    request: Request,  # required by slowapi when the limiter is active
    month: str | None = Query(None, description="YYYY-MM anchor; blank = current month"),
    period: str | None = Query(None, description="month | quarter | fy (default month)"),
    customer_id: int | None = Query(None, ge=1),
    project_id: int | None = Query(None, ge=1),
    branch_id: int | None = Query(None, ge=0),
    group: str | None = Query(None, description="xlsx only: invoiced | pending | not_needed"),
    format: str | None = Query(None, description="xlsx = download the table as Excel"),
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(REVENUE_READ),   # same readers as the page
):
    """Who was deployed in the period and which of them have a tax invoice for it
    (28 Dec 2026) — `services.deployed_invoices` holds the rules."""
    if group and group not in GROUPS:
        raise HTTPException(status_code=400, detail=f"group must be one of {', '.join(GROUPS)}")
    try:
        data = deployed_invoices(db, month, period, customer_id=customer_id, project_id=project_id,
                                 branch_id=branch_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if (format or "").lower() == "xlsx":
        return Response(
            content=build_deployed_workbook(data, group),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition":
                     f'attachment; filename="karnex-deployed-vs-invoices-{data["period_key"]}.xlsx"'},
        )
    return envelope(data)


@router.get("/revenue/placements")
@_rl.limit(REPORT_RATE)   # 16 Dec 2026: a looping page must not take the server down
def revenue_placements(
    request: Request,  # required by slowapi when the limiter is active
    month: str | None = Query(None, description="YYYY-MM anchor; blank = current month"),
    period: str | None = Query(None, description="month | quarter | fy (default month)"),
    date_from: str | None = Query(None, description="Custom range start YYYY-MM-DD (overrides the zoom)"),
    date_to: str | None = Query(None, description="Custom range end YYYY-MM-DD"),
    customer_id: int | None = Query(None, ge=1),
    project_id: int | None = Query(None, ge=1),
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(REVENUE_READ),   # same readers as the page
):
    """Customer placements split internal (redeployed) vs external (new hire).

    Takes the page's zoom and filters, or its own custom date range — see
    `services.placements_report` for the rules every row is labelled by."""
    try:
        return envelope(placements_report(db, month_raw=month, period_raw=period,
                                          date_from=date_from, date_to=date_to,
                                          customer_id=customer_id, project_id=project_id))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


class RevenueTargetsIn(BaseModel):
    """Targets are rupees excl. GST. `null` clears a value; omitted = unchanged.
    `month` scopes `month_target` to one month (YYYY-MM), `quarter_target` to
    the FY quarter holding it (spread evenly over its three months as
    overrides — targets are STORED per month) and `fy_target` to the financial
    year holding it; without `month` the DEFAULT monthly / FY targets are set."""
    month: str | None = None
    month_target: float | None = Field(default=None, ge=0)
    quarter_target: float | None = Field(default=None, ge=0)
    fy_target: float | None = Field(default=None, ge=0)
    clear_month_target: bool = False
    clear_quarter_target: bool = False
    clear_fy_target: bool = False


def _put_setting(db: Session, key: str, value: float | None, description: str) -> None:
    row = db.get(AppSetting, key)
    if value is None:
        if row is not None:
            db.delete(row)
        return
    text = f"{value:.2f}"
    if row is None:
        db.add(AppSetting(key=key, value=text, description=description))
    else:
        row.value = text


@router.put("/revenue/targets")
def revenue_targets(
    body: RevenueTargetsIn,
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(FINANCE_EDIT),   # Finance + Admin/CEO; Sales only reads
):
    """Set the monthly / financial-year revenue targets the report measures against."""
    from datetime import date as _date

    from services.org_settings import invalidate

    month_key: str | None = None
    if body.month:
        try:
            month_key = Month.parse(body.month, _date.today()).key
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    if body.month_target is not None or body.clear_month_target:
        key = (TARGET_MONTH_PREFIX + month_key) if month_key else TARGET_MONTH_KEY
        _put_setting(db, key, None if body.clear_month_target else body.month_target,
                     f"Revenue target (excl. GST) for {month_key or 'every month'}")
    if body.quarter_target is not None or body.clear_quarter_target:
        if not month_key:
            raise HTTPException(status_code=400, detail="A quarter target needs the month it belongs to")
        quarter = Period("quarter", Month.parse(month_key, _date.today()))
        share = None if body.clear_quarter_target else round(body.quarter_target / 3, 2)
        for i, key in enumerate(quarter.month_keys):
            value = share
            if share is not None and i == 2:          # the last month absorbs the rounding paise
                value = round(body.quarter_target - 2 * share, 2)
            _put_setting(db, TARGET_MONTH_PREFIX + key, value,
                         f"Revenue target (excl. GST) for {key} — a third of {quarter.short_label}")
    if body.fy_target is not None or body.clear_fy_target:
        value = None if body.clear_fy_target else body.fy_target
        if month_key:
            fy_first, _last, fy_label = fy_for(Month.parse(month_key, _date.today()))
            _put_setting(db, TARGET_FY_PREFIX + str(fy_first.year), value,
                         f"{fy_label} revenue target (excl. GST)")
        else:
            _put_setting(db, TARGET_FY_KEY, value, "Financial-year revenue target (excl. GST)")
    db.commit()
    invalidate()
    return envelope(revenue_report(db, month_key)["targets"], message="Revenue targets saved")


@router.get("/revenue/export.xlsx")
@_rl.limit(REPORT_RATE)   # 16 Dec 2026: a looping page must not take the server down
def revenue_export(
    request: Request,  # required by slowapi when the limiter is active
    month: str | None = Query(None, description="YYYY-MM anchor; blank = current month"),
    period: str | None = Query(None, description="month | quarter | fy (default month)"),
    customer_id: int | None = Query(None, ge=1),
    project_id: int | None = Query(None, ge=1),
    branch_id: int | None = Query(None, ge=0),
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(REVENUE_READ),   # whoever reads the page may take its workbook
):
    """Period-close workbook: every section of the report, one sheet each.

    It takes the same four parameters as the page, so the download is always the
    workbook of what is on screen — a filtered view never exports unfiltered."""
    try:
        report = revenue_report(db, month, period_raw=period, customer_id=customer_id,
                                project_id=project_id, branch_id=branch_id)
        placements = placements_report(db, month_raw=month, period_raw=period,
                                       customer_id=customer_id, project_id=project_id)
        tracker = invoice_tracker(db, month, period, customer_id=customer_id,
                                  project_id=project_id, branch_id=branch_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return Response(
        content=build_revenue_workbook(report, placements, tracker),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition":
                 f'attachment; filename="karnex-revenue-{report["period_key"]}.xlsx"'},
    )
