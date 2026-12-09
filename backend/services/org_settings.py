"""Organisation settings: DB-first configuration with env + code fallbacks.

The rule that makes this safe to sprinkle anywhere: **a lookup can never fail
and can never be slow**. Values come from the `app_settings` table when a row
exists, else the historical environment variable, else the code default — so
an empty table, a dead database or an un-migrated install all behave exactly
like before this module existed.

Reads are cached for a short TTL because several consumers (the email From
header, link building) run on hot paths without a session of their own; a
60-second staleness window after an admin edit is an acceptable price for
never opening a session per email header. The admin PUT endpoint calls
`invalidate()` so the editing admin sees their change take effect immediately.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time

logger = logging.getLogger("karnex.org_settings")

#: setting key -> (env fallback, code default)
KEYS: dict[str, tuple[str, str]] = {
    "org.company_name": ("COMPANY_NAME", "Karnex Software Solutions PVT LTD"),
    "org.company_short_name": ("COMPANY_SHORT_NAME", "Karnex"),
    "org.company_phone": ("COMPANY_PHONE", ""),
    "org.company_email": ("COMPANY_EMAIL", "info@karnex.in"),
    "org.company_website": ("COMPANY_WEBSITE", "https://karnex.in/"),
    "email.public_base_url": ("PUBLIC_BASE_URL", ""),
    "email.sender_domains": ("EMAIL_SENDER_DOMAINS", ""),
    "interview.default_duration": ("INTERVIEW_DEFAULT_DURATION", ""),
    "interview.autosend": ("AI_INTERVIEW_AUTOSEND", "false"),
    # RMG screening gate (25 Aug 2026): TA applies → RMG clears → AI L1 unlocks.
    # Off = no gating, no Pending stamping, no RMG notifications — lets an org
    # roll the workflow out (or back) without a deploy.
    "hiring.rmg_screening_gate": ("RMG_SCREENING_GATE", "true"),
    # Hours a profile may sit in RMG Pending before the daily SLA nudge fires.
    "scheduler.rmg_screening_sla_hours": ("RMG_SCREENING_SLA_HOURS", "48"),
    # Daily background jobs (services/scheduler.py). Each is admin-editable so
    # a noisy job can be turned off without a deploy.
    "scheduler.enabled": ("SCHEDULER_ENABLED", "true"),
    "scheduler.run_hour": ("SCHEDULER_RUN_HOUR", "8"),
    "scheduler.timesheet_reminders": ("", "true"),
    "scheduler.rmg_screening_sla": ("", "true"),
    "scheduler.timesheet_reminder_days": ("", "1,3,5,7"),
    "scheduler.po_expiry": ("", "true"),
    "scheduler.po_expiry_days": ("", "45,30,15,5,1,0"),
    "scheduler.po_expiry_overdue_days": ("", "1,7,14,30,60,90"),
    "scheduler.recurring_invoices": ("", "true"),
    "scheduler.pe_leave_credit": ("", "true"),
    "scheduler.pe_leave_credit_lookback": ("", "12"),
    # Closed projects: team moves to the bench after the last working day (25 Sep 2026).
    "scheduler.project_closures": ("", "true"),
    "scheduler.employee_separations": ("", "true"),
    "scheduler.release_reminders": ("", "true"),
    "scheduler.talent_pool_freshness": ("", "true"),
    "scheduler.bench_escalation": ("", "true"),
    "scheduler.training_onedrive_sync": ("", "true"),
    "scheduler.prompt_log_retention": ("", "true"),
    "scheduler.interview_feedback_due": ("", "true"),
    "scheduler.ai_interview_reminders": ("", "true"),
    # Talent Pool (17 Oct 2026): the skill index refresh (every pass), the daily
    # saved-search alerts, and the daily retention pass.
    "scheduler.talent_pool_index": ("", "true"),
    "scheduler.talent_pool_alerts": ("", "true"),
    "scheduler.talent_pool_retention": ("", "true"),
    # Months after a candidate's last activity they stay in the Talent Pool
    # (user left it open; 24 = the common recruitment norm). 6..120.
    "talent_pool.retention_months": ("TALENT_POOL_RETENTION_MONTHS", "24"),
    # Emails to EMPLOYEES on the HR master (timesheet-due reminders, leave
    # decisions, approvals) — OFF by default since 1 Oct 2026 (user decision: a
    # project employee deployed at a customer must receive nothing from this
    # application; Sales fills their timesheet). Bell notifications to a linked
    # login are unaffected. Candidate / login / role mail is a different path.
    "notify.employee_emails": ("EMPLOYEE_EMAILS", "false"),
    # CEO revenue close mail on the 1st (catches up until the 7th) — 18 Sep 2026.
    "scheduler.revenue_month_close": ("", "true"),
    # Finance — an office move or a bank change must not be a code deploy.
    "finance.tds_rate_percent": ("TDS_RATE_PERCENT", "10"),
    # 0174 — a $ project's predicted revenue in ₹ before it has an invoice.
    "finance.usd_inr_rate": ("FINANCE_USD_INR_RATE", "84"),
    # Billing one timesheet on several POs (0141, 20 Oct 2026). Admin switches:
    # the split itself, how many parts one sheet may have (2..10), and whether a
    # PO past its end date that still has balance may be drawn (with a warning).
    # 3 Dec 2026 — the OneDrive training folder Orbit reads (the app's secret lives
    # only in the server env: MS_GRAPH_TENANT_ID / _CLIENT_ID / _CLIENT_SECRET).
    "training.onedrive_owner": ("MS_GRAPH_DRIVE_OWNER", ""),
    "training.onedrive_folder": ("MS_GRAPH_TRAINING_FOLDER", "Karnex Orbit – Training"),
    "training.onedrive_link": ("MS_GRAPH_TRAINING_LINK", ""),
    "billing.split_po_enabled": ("", "true"),
    "billing.split_po_max_parts": ("", "10"),
    "billing.allow_expired_po": ("", "true"),
    # 8 Nov 2026 (user: "we do not track expense"): people cost (CTC) is not kept
    # up to date yet, so gross margin, net profit, the people-cost side of the cash
    # flow and every loss-making / short-of-cost alert are hidden until this is on.
    # The figures are still computed; the switch only decides whether they show.
    "finance.track_people_cost": ("FINANCE_TRACK_PEOPLE_COST", "false"),
    # The first work month the application works with (23 Oct 2026, user: "we
    # only need data from FY 2026-27 — March 2026 onwards"). Timesheets due,
    # billing queues, the billing tracker and the "awaiting" lists start here;
    # older rows stay in the database and in reports. YYYY-MM.
    "billing.data_start_month": ("BILLING_DATA_START_MONTH", "2026-03"),
    # AI spend (28 Sep 2026): OpenAI bills in USD; the CEO page prints rupees too.
    "ai.usd_inr_rate": ("USD_INR_RATE", "84"),
    # Seller (company) block on the Tax Invoice. DB row -> INVOICE_* env -> default.
    "invoice.seller_name": ("INVOICE_SELLER_NAME", "KARNEX SOFTWARE SOLUTIONS PRIVATE LIMITED"),
    "invoice.seller_address_line1": (
        "INVOICE_SELLER_ADDRESS_LINE1",
        "103, Pride Purple Accord, Opp- RMZ Icon, Near Nanakbawdi Flyover, Baner"),
    "invoice.seller_address_line2": ("INVOICE_SELLER_ADDRESS_LINE2", "Pune, MH, India - 411045"),
    "invoice.seller_city": ("INVOICE_SELLER_CITY", "Pune"),
    "invoice.seller_state": ("INVOICE_SELLER_STATE", "Maharashtra"),
    "invoice.seller_state_code": ("INVOICE_SELLER_STATE_CODE", "27"),
    "invoice.seller_pincode": ("INVOICE_SELLER_PINCODE", "411045"),
    "invoice.seller_country": ("INVOICE_SELLER_COUNTRY", "India"),
    "invoice.seller_phone": ("INVOICE_SELLER_PHONE", "+91 1234 5678"),
    "invoice.seller_email": ("INVOICE_SELLER_EMAIL", "karnex.singh@karnex.in"),
    "invoice.seller_contact_email": ("INVOICE_SELLER_CONTACT_EMAIL", "info@karnex.in"),
    "invoice.seller_website": ("INVOICE_SELLER_WEBSITE", "www.karnex.in"),
    "invoice.seller_gstin": ("INVOICE_SELLER_GSTIN", "27AAHCK4749A1ZL"),
    "invoice.seller_pan": ("INVOICE_SELLER_PAN", "AAHCK4749A"),
    "invoice.seller_cin": ("INVOICE_SELLER_CIN", "U72900RJ2018PTC638288"),
    "invoice.seller_logo_url": ("INVOICE_SELLER_LOGO_URL", "/admin/assets/karnex-logo-invoice.png"),
    "invoice.seller_seal_url": ("INVOICE_SELLER_SEAL_URL", "/admin/assets/karnex-seal-sign.png"),
    "invoice.seller_declaration": (
        "INVOICE_SELLER_DECLARATION",
        "Certified that all the particulars given above are true and correct. "
        "The amount indicated represents the price actually charged and there is "
        "no flow of additional consideration directly or indirectly from the "
        "Service Recipient."),
    # Service line defaults (11 Sep 2026). SAC 998513 = contract staffing
    # services; the old 998314 (IT design) was wrong for what Karnex bills.
    "invoice.sac_code": ("INVOICE_SAC_CODE", "998513"),
    "invoice.service_description": ("INVOICE_SERVICE_DESCRIPTION", "Contract Staffing Service"),
    "invoice.signatory_line": ("INVOICE_SIGNATORY_LINE", "For Karnex Software Solutions Pvt. Ltd."),
    # Footer strip: ONLY the website, printed as a clickable link.
    "invoice.footer_website_url": ("INVOICE_FOOTER_WEBSITE_URL", "https://www.karnex.in"),
    "invoice.footer_text": ("INVOICE_FOOTER_TEXT", ""),
    # GST 0 % invoices (export of services under LUT, 4 Dec 2026).
    "invoice.lut_number": ("INVOICE_LUT_NUMBER", ""),
    "invoice.lut_note": ("INVOICE_LUT_NOTE",
                         "Supply meant for export of services under LUT without payment of IGST"),
    # Receivable bank account on the Tax Invoice.
    "invoice.bank_name": ("INVOICE_BANK_NAME", "HDFC Bank"),
    "invoice.bank_account_name": (
        "INVOICE_BANK_ACCOUNT_NAME", "KARNEX SOFTWARE SOLUTIONS PRIVATE LIMITED"),
    "invoice.bank_account_number": ("INVOICE_BANK_ACCOUNT_NUMBER", "50200075368143"),
    "invoice.bank_ifsc": ("INVOICE_BANK_IFSC", "HDFC0001784"),
    "invoice.bank_branch": ("INVOICE_BANK_BRANCH", "Baner, Pune"),
    "invoice.bank_account_type": ("INVOICE_BANK_ACCOUNT_TYPE", "Current"),
    # "Scan to view" QR on the Tax Invoice (3 Sep 2026). Where the QR sends the
    # phone. Blank = this app's own public invoice page. To use the hosted
    # Karnex Invoice Viewer (Vercel) instead, set its URL with placeholders:
    #   {view_url}  this app's public HTML page   {pdf_url}  public PDF
    #   {data_url}  public invoice JSON            {token}    signed token
    #   {invoice_number} {id}
    # e.g. https://karnex-invoice-viewer.vercel.app/?src={data_url}
    "invoice.qr_viewer_url": ("INVOICE_QR_VIEWER_URL", ""),
    # Which OpenAI model runs AI interviews (9 Oct 2026, Settings ▸ AI engine).
    # Applies to interviews that START after a change; the allowed values are
    # `ai_models.SUPPORTED_INTERVIEW_MODELS` (lower-case — never in _FORMATS,
    # whose values are upper-cased). Blank = fall back to the environment.
    "ai.interview_model": ("INTERVIEW_OPENAI_MODEL", "gpt-6-astra"),
    # The calls the candidate waits on between answers; blank = automatic
    # (GPT-5.5 — 13 Oct 2026: GPT-6 Astra and GPT-5.5 are the only text models).
    "ai.interview_fast_model": ("INTERVIEW_FAST_MODEL", ""),
    "ui.show_ai_model_to_candidates": ("SHOW_AI_MODEL_TO_CANDIDATES", "true"),
}

#: Keys whose every change is written to the access audit log (who, from, to).
AUDITED_KEYS = ("ai.interview_model", "ai.interview_fast_model", "ui.show_ai_model_to_candidates")

#: Shape checks for values that print on a tax document (5 Oct 2026, user
#: report: the GSTIN and PAN had been saved into each other's boxes and the Tax
#: Invoice printed them swapped). GSTIN = state code + PAN + entity + Z + check.
_FORMATS: dict[str, tuple[re.Pattern, str]] = {
    "invoice.seller_gstin": (
        re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]$"),
        "GSTIN must be 15 characters, e.g. 27AAHCK4749A1ZL"),
    "invoice.seller_pan": (
        re.compile(r"^[A-Z]{5}\d{4}[A-Z]$"),
        "PAN must be 10 characters, e.g. AAHCK4749A"),
}


#: On / off switches whose value must read as a boolean.
_BOOL_KEYS = ("billing.split_po_enabled", "billing.allow_expired_po", "finance.track_people_cost")


def track_people_cost() -> bool:
    """Whether the dashboards show people cost, gross margin and net profit
    (Settings ▸ Organisation ▸ Billing). Off by default; never raises."""
    try:
        return setting_bool("finance.track_people_cost")
    except Exception:  # noqa: BLE001 — a settings read must never break a report
        return False
_BOOL_WORDS = ("1", "0", "true", "false", "yes", "no", "on", "off")
#: The schema caps a split at 10 parts (`GenerateInvoiceIn.splits`).
MAX_SPLIT_PARTS = 10


def split_po_rules() -> dict:
    """The admin's split-PO rules as the server enforces them and the Raise
    Proforma dialog shows them. Never raises; a bad stored number falls back."""
    try:
        parts = int(setting("billing.split_po_max_parts") or MAX_SPLIT_PARTS)
    except ValueError:
        parts = MAX_SPLIT_PARTS
    return {
        "enabled": setting_bool("billing.split_po_enabled"),
        "max_parts": max(2, min(MAX_SPLIT_PARTS, parts)),
        "allow_expired_po": setting_bool("billing.allow_expired_po"),
    }


def normalize_value(key: str, value: str) -> str:
    """Trim; tax identifiers are upper-cased (they are printed as such)."""
    value = (value or "").strip()
    return value.upper() if key in _FORMATS else value


def validation_error(key: str, value: str) -> str | None:
    """Why `value` cannot be saved for `key`, or None. Blank is always allowed
    (it means "fall back to the environment / default")."""
    if key.startswith("ai.interview_"):
        from services.ai_models import validation_error as model_error

        return model_error(key, value)
    if key == "talent_pool.retention_months":
        from services.talent_retention import validate_months

        return validate_months(value)
    if key in _BOOL_KEYS and value and value.strip().lower() not in _BOOL_WORDS:
        return "Use true or false"
    if key == "billing.data_start_month" and value:
        if not re.match(r"^(19|20)\d{2}-(0[1-9]|1[0-2])$", value.strip()):
            return "Use YYYY-MM, e.g. 2026-03"
    if key == "billing.split_po_max_parts" and value:
        try:
            n = int(value)
        except ValueError:
            return "Enter a whole number from 2 to 10"
        if not 2 <= n <= MAX_SPLIT_PARTS:
            return "Enter a whole number from 2 to 10"
    fmt = _FORMATS.get(key)
    if not fmt or not value:
        return None
    pattern, message = fmt
    return None if pattern.match(value) else message


_TTL_SECONDS = 60.0
_lock = threading.Lock()
_cache: dict[str, str] = {}
_cache_at: float = 0.0


def invalidate() -> None:
    """Drop the cache — called by the admin PUT so edits apply immediately."""
    global _cache_at
    with _lock:
        _cache_at = 0.0


def _load_rows() -> dict[str, str]:
    """One short-lived session, one SELECT, never raises."""
    try:
        from sqlalchemy import text

        from crm_db import get_session_factory

        session = get_session_factory()()
        try:
            rows = session.execute(
                text("SELECT key, value FROM app_settings WHERE key = ANY(:keys)"),
                {"keys": list(KEYS)},
            ).all()
            return {k: (v if v is not None else "") for k, v in rows}
        finally:
            session.close()
    except Exception as exc:
        logger.debug("org_settings load failed (falling back to env): %s", exc)
        return {}


def setting(key: str, default: str | None = None) -> str:
    """Effective value for one key: DB row -> env var -> code default."""
    global _cache, _cache_at
    env_key, code_default = KEYS.get(key, ("", ""))
    if default is None:
        default = code_default
    now = time.monotonic()
    with _lock:
        stale = now - _cache_at > _TTL_SECONDS
    if stale:
        try:
            rows = _load_rows()
        except Exception:  # belt over _load_rows' own braces: never raise here
            rows = {}
        with _lock:
            _cache = rows
            _cache_at = now
    with _lock:
        if key in _cache and str(_cache[key]).strip():
            return str(_cache[key]).strip()
    if env_key:
        env_val = (os.getenv(env_key) or "").strip()
        if env_val:
            return env_val
    return default


def setting_bool(key: str) -> bool:
    return setting(key).strip().lower() in ("1", "true", "yes", "on")


def effective(db) -> list[dict]:
    """All keys with value + provenance, for the admin screen. Uses the
    caller's session for the DB half so the admin always sees fresh rows."""
    from sqlalchemy import text

    try:
        rows = dict(db.execute(
            text("SELECT key, value FROM app_settings WHERE key = ANY(:keys)"),
            {"keys": list(KEYS)},
        ).all())
    except Exception:
        rows = {}
    out = []
    for key, (env_key, code_default) in KEYS.items():
        db_val = str(rows.get(key) or "").strip()
        env_val = (os.getenv(env_key) or "").strip() if env_key else ""
        value = db_val or env_val or code_default
        source = "settings" if db_val else ("environment" if env_val else "default")
        out.append({"key": key, "value": value, "source": source,
                    "env_key": env_key, "default": code_default})
    return out


def stored_values(db, keys) -> dict[str, str]:
    """The Settings-page rows for `keys` (blank when none), read on the
    caller's session — the "before" half of an audited change."""
    from sqlalchemy import bindparam, text

    keys = list(keys)
    if not keys:
        return {}
    try:
        with db.begin_nested():
            rows = dict(db.execute(
                text("SELECT key, value FROM app_settings WHERE key IN :keys").bindparams(
                    bindparam("keys", expanding=True)),
                {"keys": keys},
            ).all())
    except Exception:
        rows = {}
    return {k: str(rows.get(k) or "").strip() for k in keys}


def audit_changes(db, user, before: dict[str, str], after: dict[str, str]) -> None:
    """Record who changed an `AUDITED_KEYS` setting and from what to what
    (access audit log, action `settings.ai_engine`). Never raises."""
    changed = {k: (before.get(k, ""), after.get(k, "")) for k in after
               if k in AUDITED_KEYS and before.get(k, "") != after.get(k, "")}
    if not changed:
        return
    words = "; ".join(f"{k}: {old or '(default)'} -> {new or '(default)'}" for k, (old, new) in changed.items())
    logger.warning("AI engine setting changed by %s: %s", getattr(user, "username", "?"), words)
    try:
        from services.access_audit import record

        record(db, actor=user, action="settings.ai_engine", subject_type="setting",
               subject_id=",".join(changed), subject_name="AI engine",
               before={k: v[0] for k, v in changed.items()},
               after={k: v[1] for k, v in changed.items()},
               summary=f"AI engine changed — {words}", commit=False)
    except Exception:
        logger.exception("could not audit the AI engine change")
