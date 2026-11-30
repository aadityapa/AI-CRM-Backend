"""Employee Excel import/export (services/employee_excel.py, 26 Aug 2026).

Pins the round trip (rebuilt 30 Nov 2026): export → fill the blanks → upload
fills the missing details; a value already on the record is kept unless
overwrite; a blank never erases; new rows are created; bad rows fail alone.

Run:  cd backend && python -m pytest tests/test_employee_excel.py -q
"""
from __future__ import annotations

import importlib
import io

import pytest
from sqlalchemy import create_engine, select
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
from models import Department, Designation, Employee  # noqa: E402
from services.employee_excel import (  # noqa: E402
    COLUMNS, _HEADERS, build_export_workbook, build_template_workbook, import_workbook,
)


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    Base.metadata.create_all(engine)
    s = Session(bind=engine, future=True)
    from models.base import users_table_stub
    s.execute(users_table_stub.insert().values(id=1))
    s.commit()
    try:
        yield s
    finally:
        s.close()


def _seed_masters(db):
    db.add(Department(name="Engineering"))
    db.add(Designation(name="Software Engineer"))
    db.flush()


def _sheet(rows: list[dict], headers: list[str] | None = None) -> bytes:
    from openpyxl import Workbook
    headers = headers or _HEADERS
    wb = Workbook()
    ws = wb.active
    ws.title = "Employees"
    ws.append(headers)
    for r in rows:
        ws.append([r.get(h) for h in headers])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _rows_of(data: bytes) -> tuple[list[str], list[list]]:
    from openpyxl import load_workbook
    ws = load_workbook(io.BytesIO(data))["Employees"]
    headers = [str(c.value).rstrip(" *") for c in ws[2]]
    return headers, [list(r) for r in ws.iter_rows(min_row=3, values_only=True) if any(v is not None for v in r)]


def test_every_employee_field_is_a_column(db):
    """The export carries every field on the Employees record (user ask)."""
    keys = {c.attr for c in COLUMNS if c.attr}
    for f in ("based_location", "offer_letter_reference", "customer_onboarding_date",
              "relocation_applicable", "date_of_resignation", "bank_account_details",
              "min_hours_full_day", "normal_hours_per_day", "present_address", "permanent_address",
              "date_of_birth", "pan", "aadhar", "emergency_number", "current_ctc"):
        assert f in keys, f
    _seed_masters(db)
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(build_template_workbook(db)))
    assert wb.sheetnames[:2] == ["How to use", "Employees"]
    headers, rows = _rows_of(build_template_workbook(db))
    assert headers == _HEADERS and rows == []
    assert wb["Lists"].sheet_state == "hidden"


def test_new_rows_are_created_with_names_resolved(db):
    _seed_masters(db)
    data = _sheet([{
        "First Name": "Asha", "Last Name": "Verma", "Official Email": "Asha@karnex.in",
        "Department": "engineering", "Designation": "Software Engineer",
        "Profile Type": "external", "Employment Type": "Full Time", "Skills": "Java, SQL, java",
        "Date of Joining": "01/09/2026", "Present Address City": "Pune",
        "IFSC": "hdfc0001234", "Account Number": "001234567890",
    }])
    result = import_workbook(db, data)
    db.commit()
    assert result["failed"] == [] and len(result["created"]) == 1
    emp = db.execute(select(Employee)).scalars().one()
    assert emp.email == "asha@karnex.in" and emp.department_id and emp.designation_id
    assert emp.skills == ["Java", "SQL"] and emp.employment_type == "Full_Time"
    assert str(emp.date_of_joining) == "2026-09-01"
    assert getattr(emp.profile_type, "value", emp.profile_type) == "External"
    assert emp.present_address == {"city": "Pune"}
    assert emp.bank_account_details == {"ifsc": "HDFC0001234", "account_number": "001234567890"}


def test_export_fill_upload_fills_only_the_blanks(db):
    _seed_masters(db)
    db.add(Employee(first_name="Avinash", email="avinash@karnex.in", employee_code="136",
                    phone="9000000001"))
    db.commit()
    exported = build_export_workbook(db)
    headers, rows = _rows_of(exported)
    row = dict(zip(headers, rows[0]))
    assert row["Karnex ID"] and "Date of Birth" in row["Missing details"]
    # HR fills two blanks and (wrongly) types a different phone.
    row.update({"Date of Birth": "12/05/1995", "PAN": "abcde1234f", "Mobile": "9999999999",
                "Department": "Engineering"})
    result = import_workbook(db, _sheet([row], headers))
    db.commit()
    assert result["failed"] == [] and len(result["updated"]) == 1
    assert set(result["updated"][0]["fields"]) == {"Date of Birth", "PAN", "Department"}
    assert result["kept"][0]["fields"] == ["Mobile"]
    emp = db.execute(select(Employee)).scalars().one()
    assert str(emp.date_of_birth) == "1995-05-12" and emp.pan == "ABCDE1234F"
    assert emp.phone == "9000000001"           # kept — fill mode never replaces


def test_overwrite_replaces_differences_and_blank_never_erases(db):
    db.add(Employee(first_name="Mohan", email="mohan@karnex.in", phone="1", work_location="Pune"))
    db.commit()
    data = _sheet([{"Official Email": "mohan@karnex.in", "Mobile": "9888888888", "Work Location": ""}])
    result = import_workbook(db, data, mode="overwrite")
    db.commit()
    emp = db.execute(select(Employee)).scalars().one()
    assert emp.phone == "9888888888" and emp.work_location == "Pune"
    assert result["updated"][0]["matched_by"] == "Official Email"


def test_bad_row_fails_alone_and_locked_columns_are_ignored(db):
    _seed_masters(db)
    db.add(Employee(first_name="Old", email="old@karnex.in"))
    db.commit()
    data = _sheet([
        {"First Name": "Good", "Official Email": "good@karnex.in", "Current CTC": "1200000"},
        {"First Name": "Bad", "Official Email": "bad@karnex.in", "Department": "No Such Dept"},
        {"Official Email": "old@karnex.in", "PAN": "12345"},
        {"Karnex ID": 999, "First Name": "Ghost"},
    ])
    result = import_workbook(db, data, locked_fields=["current_ctc"])
    db.commit()
    assert [r["label"] for r in result["created"]] == ["Good"]
    errs = " | ".join(r["error"] for r in result["failed"])
    assert "No Such Dept" in errs and "PAN" in errs and "999" in errs
    good = db.execute(select(Employee).where(Employee.email == "good@karnex.in")).scalars().one()
    assert good.current_ctc is None and result["ignored_columns"] == ["Current CTC"]


def test_old_template_headers_still_import(db):
    """An Excel downloaded before 30 Nov (Email / Phone / Present Address, hint row)."""
    data = _sheet([
        {"First Name": "Required", "Email": "Required · must be unique"},
        {"First Name": "Lata", "Email": "lata@karnex.in", "Phone": "9111111111",
         "Present Address": "12 MG Road"},
    ], headers=["First Name", "Last Name", "Email", "Phone", "Present Address"])
    result = import_workbook(db, data)
    db.commit()
    assert len(result["created"]) == 1 and result["failed"] == []
    emp = db.execute(select(Employee)).scalars().one()
    assert emp.phone == "9111111111" and emp.present_address == {"line1": "12 MG Road"}


def test_update_only_role_cannot_add_people_and_missing_only_export(db):
    db.add(Employee(first_name="Full", email="full@karnex.in"))
    db.commit()
    result = import_workbook(db, _sheet([{"First Name": "New", "Official Email": "new@karnex.in"}]),
                             can_create=False)
    assert result["created"] == [] and "not add new ones" in result["failed"][0]["error"]
    _, rows = _rows_of(build_export_workbook(db, missing_only=True))
    assert len(rows) == 1
