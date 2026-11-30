"""Bug-scan fixes (26 Nov 2026).

1. /hr/database never returns the DB password and is Admin / CEO only.
2. A CRM login (every one is also a legacy 'hr' user) passes the Interview
   Platform's staff endpoints only with a staff role / grant.
3. An employee-only login cannot read candidates.
4. Undoing "TDS received" gives the money back to its Received TDS entry.
5. A scheduled project close caps the timesheet window before the exit runs.
6. A clash while creating the Joined employee never fails the Joined save.
7. An invoice number exists once — case, spaces and dashes ignored.

Run:  cd backend && python -m pytest tests/test_nov26_security_and_billing_fixes.py -q
"""
from __future__ import annotations

import importlib
import inspect
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import ARRAY, INET, JSONB, UUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool


@compiles(JSONB, "sqlite")
def _j(e, c, **k):  # noqa: ANN001
    return "JSON"


@compiles(ARRAY, "sqlite")
def _a(e, c, **k):  # noqa: ANN001
    return "JSON"


@compiles(UUID, "sqlite")
def _u(e, c, **k):  # noqa: ANN001
    return "VARCHAR(36)"


@compiles(INET, "sqlite")
def _i(e, c, **k):  # noqa: ANN001
    return "VARCHAR(64)"


for _m in [
    "base", "rbac", "customers", "opportunities", "projects", "leave", "timesheets",
    "finance", "hr", "candidates", "masters", "requirements", "profiles", "resumes",
    "ai_links", "scheduling", "user_profiles", "template_requests", "access_templates",
]:
    importlib.import_module(f"models.{_m}")

from models.base import Base  # noqa: E402


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    s = Session(bind=engine, future=True)
    from models.base import users_table_stub
    s.execute(users_table_stub.insert().values(id=1))
    s.commit()
    try:
        yield s
    finally:
        s.close()


# --------------------------------------------------------------------------- 1


def test_the_db_target_label_never_carries_the_password():
    from auth_db import describe_db_target
    label = describe_db_target("postgresql://karnex_app:S3cr3t%40pw@db.rds.amazonaws.com:5432/karnex")
    assert label == "postgresql · karnex"
    assert "S3cr3t" not in label and "rds" not in label and "karnex_app" not in label
    assert describe_db_target("/srv/data/karnex.db") == "sqlite · karnex.db"
    src = inspect.getsource(importlib.import_module("auth_db").get_database_snapshot)
    assert '"target": describe_db_target(db_target)' in src


def test_hr_database_and_diagnostics_are_admin_only():
    import main
    for fn in (main.hr_database, main.hr_answer_integrity_diagnostics):
        src = inspect.getsource(fn)
        assert "_require_hr_staff(request, roles=(), legacy_ok=False, screener_ok=False)" in src


# --------------------------------------------------------------------------- 2


@pytest.fixture()
def gate(monkeypatch):
    """Drive `main._require_hr_staff` with a chosen bearer and CRM roles."""
    import crm_deps
    import main

    state = {"payload": {"sub": "u1", "role": "hr"}, "roles": set(), "tab_mode": None, "screener": False,
             "crm": True}
    monkeypatch.setattr(main, "_decode_token_from_header", lambda request: dict(state["payload"]))
    monkeypatch.setattr(main, "_is_employee_only_username", lambda u: False)
    monkeypatch.setattr(main, "_screens_as_rmg_for_request", lambda request: state["screener"])

    def access(username, tab=None):
        if not state["crm"]:
            return None
        mode = state["tab_mode"].get(tab) if isinstance(state["tab_mode"], dict) else state["tab_mode"]
        return 9, set(state["roles"]), (mode if tab else None)

    monkeypatch.setattr(crm_deps, "_user_access_for_username", access)

    def check(*tabs, **kw):
        payload, err = main._require_hr_staff(SimpleNamespace(), *tabs, **kw)
        return err is None

    return state, check


def test_sales_finance_gm_hm_and_interviewer_logins_are_refused(gate):
    state, ok = gate
    for roles in ({"Sales"}, {"Finance"}, {"Sales", "Sales Manager"}, {"Hiring Manager"},
                  {"Interviewer"}, {"Employee", "Interviewer"}):
        state["roles"] = roles
        assert not ok("iv:candidates"), roles


def test_staff_roles_admin_and_a_screener_pass(gate):
    state, ok = gate
    for roles in ({"TA"}, {"HR"}, {"RMG"}, {"Admin"}, {"CEO"}):
        state["roles"] = roles
        assert ok("iv:candidates"), roles
    state["roles"] = {"GM"}
    state["screener"] = True
    assert ok("iv:candidates")                        # takes the RMG screening decision
    assert not ok("iv:candidates", roles=("TA", "HR"), screener_ok=False)   # delete is TA / HR only


def test_a_role_with_platform_grants_is_judged_by_them(gate):
    state, ok = gate
    state["roles"] = {"Sales"}
    state["tab_mode"] = {"iv:candidates": "view", "iv:dashboard": ""}
    assert ok("iv:candidates")
    assert not ok("iv:candidates", mode="edit")
    assert ok("iv:dashboard", "iv:candidates")        # any of the tabs
    state["roles"] = {"TA"}
    state["tab_mode"] = {"iv:candidates": ""}
    assert not ok("iv:candidates")                    # granted nothing → refused, whatever the role


def test_admin_only_endpoints_refuse_staff_and_legacy_logins(gate):
    state, ok = gate
    state["roles"] = {"TA"}
    assert not ok(roles=(), legacy_ok=False, screener_ok=False)
    state["roles"] = {"CEO"}
    assert ok(roles=(), legacy_ok=False, screener_ok=False)
    state["roles"] = set()                            # a classic HR platform login
    assert ok("iv:candidates")
    assert not ok(roles=(), legacy_ok=False, screener_ok=False)


def test_invite_tokens_and_crm_outage(gate):
    state, ok = gate
    state["payload"] = {"sub": "invite-abc", "role": "candidate", "invite_token": "abc"}
    state["roles"] = {"TA"}
    assert not ok("iv:candidates")
    state["payload"] = {"sub": "u1", "role": "hr"}
    state["crm"] = False                              # CRM unreachable → the legacy rule
    assert ok("iv:candidates")
    state["payload"] = {"sub": "u1", "role": "candidate"}
    assert not ok("iv:candidates")


def test_every_transcript_and_report_endpoint_uses_the_staff_gate():
    import main
    for name in ("report", "hr_records", "hr_dashboard", "hr_interview_detail", "hr_patch_interview_status",
                 "hr_interview_delete", "hr_exclude_question_from_score", "hr_candidate_delete",
                 "proctor_report", "hr_record", "hr_record_download", "hr_schedules", "hr_schedule_delete",
                 "hr_schedule_interview", "_integrity_auth", "job_configs", "master_customers"):
        src = inspect.getsource(getattr(main, name))
        assert "_require_hr_staff(" in src, name
        assert '_require_user(request, {"hr"})' not in src, name
    # Deleting a report is TA / HR (+ Admin / CEO) only, at Edit.
    src = inspect.getsource(main.hr_interview_delete)
    assert 'roles=("TA", "HR"), mode="edit"' in src


# --------------------------------------------------------------------------- 3


def test_candidate_routes_refuse_an_employee_only_login():
    from crm_deps import staff_crm_role
    emp = SimpleNamespace(held_roles={"Employee", "Interviewer"}, roles={"Employee", "Interviewer"},
                          is_admin=False, id=3)
    with pytest.raises(HTTPException) as e:
        staff_crm_role(emp)
    assert e.value.status_code == 403
    ta = SimpleNamespace(held_roles={"TA"}, roles={"TA"}, is_admin=False, id=4)
    assert staff_crm_role(ta) is ta
    from routers.crm import candidate_profiles, candidates
    for mod in (candidates, candidate_profiles):
        src = inspect.getsource(mod)
        assert "Depends(any_crm_role)" not in src
        assert "Depends(staff_crm_role)" in src
    assert "staff_crm_role" in inspect.getsource(candidates.candidate_emails)


# --------------------------------------------------------------------------- 4


def _invoice_with_received_tds(db):
    from models import Customer, Invoice, Project
    from models.finance import TdsPayment, TdsReceipt
    from services import tax, tds
    cust = Customer(name="Uno Minda")
    db.add(cust)
    db.flush()
    p = Project(name="CREAT", customer_id=cust.id)
    db.add(p)
    db.flush()
    inv = Invoice(invoice_number="INV-2026-001", kind="Tax", project_id=p.id, invoice_date=date(2026, 10, 5),
                  sub_total=Decimal("100000"), tax_amount=Decimal("18000"), grand_total=Decimal("118000"),
                  balance_amount=Decimal("118000"))
    db.add(inv)
    db.flush()
    tr = TdsReceipt(customer_id=cust.id, received_date=date(2026, 11, 1), amount=Decimal("10000"),
                    unallocated_amount=Decimal("10000"))
    db.add(tr)
    db.flush()
    rec = tds.book(db, inv, tds.work_out(inv, amount=Decimal("10000")))
    db.flush()
    db.add(TdsPayment(tds_record_id=rec.id, payment_date=tr.received_date, amount=Decimal("10000"),
                      tds_receipt_id=tr.id))
    tax.apply_tds_payment(rec, Decimal("10000"))
    tr.unallocated_amount = Decimal("0")
    db.commit()
    db.refresh(rec)
    return inv, rec, tr


def test_undoing_received_tds_gives_the_money_back_to_received_tds(db):
    from services import tds
    inv, rec, tr = _invoice_with_received_tds(db)
    tds.undo_received(db, rec, reason="Wrong certificate mapped", require_reason=True)
    db.commit()
    db.refresh(tr)
    assert Decimal(str(tr.unallocated_amount)) == Decimal("10000.00")


def test_admin_unbook_and_invoice_delete_give_it_back_too(db):
    from services import tds
    from services.crm_delete import undo_invoice_admin
    inv, rec, tr = _invoice_with_received_tds(db)
    tds.unbook(db, rec, force=True)
    db.commit()
    db.refresh(tr)
    assert Decimal(str(tr.unallocated_amount)) == Decimal("10000.00")

    inv2, rec2, tr2 = _invoice_with_received_tds_again(db)
    out = undo_invoice_admin(db, inv2)
    db.commit()
    db.refresh(tr2)
    assert Decimal(str(tr2.unallocated_amount)) == Decimal("5000.00")
    assert out["tds_back_to_received_tds"] == 5000.0


def _invoice_with_received_tds_again(db):
    from models import Invoice, Project
    from models.finance import TdsPayment, TdsReceipt
    from services import tax, tds
    p = db.query(Project).first()
    inv = Invoice(invoice_number="INV-2026-002", kind="Tax", project_id=p.id, invoice_date=date(2026, 10, 6),
                  sub_total=Decimal("50000"), tax_amount=Decimal("9000"), grand_total=Decimal("59000"),
                  balance_amount=Decimal("59000"))
    db.add(inv)
    db.flush()
    tr = TdsReceipt(customer_id=p.customer_id, received_date=date(2026, 11, 2), amount=Decimal("5000"),
                    unallocated_amount=Decimal("0"))
    db.add(tr)
    db.flush()
    rec = tds.book(db, inv, tds.work_out(inv, amount=Decimal("5000")))
    db.flush()
    db.add(TdsPayment(tds_record_id=rec.id, payment_date=tr.received_date, amount=Decimal("5000"),
                      tds_receipt_id=tr.id))
    tax.apply_tds_payment(rec, Decimal("5000"))
    db.commit()
    return inv, rec, tr


# --------------------------------------------------------------------------- 5


def test_a_scheduled_close_caps_the_window_before_the_exit_runs():
    from services.timesheets import pe_period_bounds
    project = SimpleNamespace(end_date=date(2026, 11, 14))
    pe = SimpleNamespace(onboarding_date=date(2026, 1, 1), exit_date=date(2026, 11, 14), is_exit=False,
                         project=project)
    assert pe_period_bounds(2026, 11, pe) == (date(2026, 11, 1), date(2026, 11, 14))
    # The project's last working day alone caps it as well.
    pe2 = SimpleNamespace(onboarding_date=None, exit_date=None, is_exit=False,
                          project=SimpleNamespace(end_date=date(2026, 11, 20)))
    assert pe_period_bounds(2026, 11, pe2)[1] == date(2026, 11, 20)
    # An open assignment still owes the whole month.
    pe3 = SimpleNamespace(onboarding_date=None, exit_date=None, is_exit=False, project=None)
    assert pe_period_bounds(2026, 11, pe3) == (date(2026, 11, 1), date(2026, 11, 30))


# --------------------------------------------------------------------------- 6


def test_the_joined_employee_step_runs_in_a_flushed_savepoint():
    from services import candidate_profiles as cp
    src = inspect.getsource(cp.ensure_employee_for_joined_profile)
    assert "db.begin_nested()" in src and "db.flush()" in src
    assert "return None" in src


def test_a_clash_rolls_back_only_the_employee_step(db, monkeypatch):
    from services import candidate_profiles as cp

    def boom(_db, _profile):
        raise RuntimeError("duplicate key value violates unique constraint employees_email_key")

    monkeypatch.setattr(cp, "_employee_for_joined_profile", boom)
    assert cp.ensure_employee_for_joined_profile(db, SimpleNamespace(id=1)) is None
    # The outer transaction still works.
    from models import Customer
    db.add(Customer(name="After the clash"))
    db.commit()


# --------------------------------------------------------------------------- 7


def test_invoice_number_keys():
    from services.finance import invoice_number_key, normalize_invoice_number
    assert normalize_invoice_number("  KRSW26–27-65  -VS ") == "KRSW26-27-65 -VS"
    assert invoice_number_key("krsw26-27-65-vs") == invoice_number_key(" KRSW26 – 27-65-VS")
    assert invoice_number_key("") == ""


def test_a_number_already_in_the_tool_is_refused(db):
    from models import Customer, Invoice, Project
    from services.finance import ensure_unique_invoice_number, find_invoice_number
    cust = Customer(name="Uno Minda")
    db.add(cust)
    db.flush()
    p = Project(name="CREAT", customer_id=cust.id)
    db.add(p)
    db.flush()
    taken = Invoice(invoice_number="KRSW26-27-65-VS", kind="Tax", project_id=p.id, invoice_date=date(2026, 9, 5),
                    sub_total=1, tax_amount=0, grand_total=1)
    pi = Invoice(invoice_number="KRSW26-27-70-VS", proforma_number="PI-2026-010", kind="Tax", project_id=p.id,
                 invoice_date=date(2026, 9, 6), sub_total=1, tax_amount=0, grand_total=1)
    db.add_all([taken, pi])
    db.commit()
    for typed in ("KRSW26-27-65-VS", "krsw26-27-65-vs", " KRSW26–27-65-VS ", "KRSW26 -27-65-VS"):
        with pytest.raises(HTTPException) as e:
            ensure_unique_invoice_number(db, typed)
        assert e.value.status_code == 409
        assert "already present in the tool" in e.value.detail and "KRSW26-27-65-VS" in e.value.detail
    with pytest.raises(HTTPException):
        ensure_unique_invoice_number(db, "pi-2026-010")          # a Proforma number counts too
    assert ensure_unique_invoice_number(db, " KRSW26–27-66-VS ") == "KRSW26-27-66-VS"
    # Renumbering an invoice to (a case variant of) its own number is allowed.
    assert ensure_unique_invoice_number(db, "krsw26-27-65-vs", exclude_id=taken.id) == "krsw26-27-65-vs"
    assert find_invoice_number(db, "KRSW26-27-65-VS").id == taken.id
    with pytest.raises(HTTPException) as e:
        ensure_unique_invoice_number(db, "   ")
    assert e.value.status_code == 400


def test_every_numbering_path_uses_the_one_check():
    from routers.crm import finance, invoice_revisions
    from services import proforma
    assert "ensure_unique_invoice_number(db, number, exclude_id=invoice.id)" in \
        inspect.getsource(proforma.convert_to_tax_invoice)
    assert "exclude_id=inv.id" in inspect.getsource(invoice_revisions._apply)
    src = inspect.getsource(finance)
    assert '"/invoices/number-check"' in src
    assert src.index('"/invoices/number-check"') < src.index('@router.get("/invoices/{invoice_id}")')
    # 30 Nov 2026: the hand-raised invoice moved to services/manual_invoice (shared
    # with the PO billing plan) — the one check is there now.
    from services import manual_invoice
    assert "create_manual_invoice" in inspect.getsource(finance.create_invoice)
    assert "number = ensure_unique_invoice_number(db, number)" in inspect.getsource(
        manual_invoice.create_manual_invoice)
