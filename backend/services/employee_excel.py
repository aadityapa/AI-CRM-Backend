"""Employee Excel: export, template and bulk upload (26 Aug 2026; rebuilt 30 Nov 2026).

ONE column registry (`COLUMNS`) drives the export, the empty template and the
importer, so every field on the Employees record is in the sheet and the sheet a
person downloads is always the sheet the importer reads.

The 30 Nov 2026 flow (user ask): export → fill the blanks → Bulk upload → the
missing details land on the records.

* **Matching.** A row is an existing employee when its `Karnex ID` matches, else
  its Official Email, else its Employee Code. Anything else is a NEW employee
  (needs First Name + Official Email).
* **Fill, never erase.** A blank cell never clears anything. Mode ``fill`` (the
  default) writes a value only where the record is blank today; a different
  value already on the record is KEPT and reported. Mode ``overwrite`` also
  replaces values that differ.
* **Names, not ids.** Department / Designation are matched by name, managers by
  employee code or email — all case-insensitive. A bad value fails THAT ROW with
  a message naming the column; the rest of the file still lands.
* Headers are read BY NAME (any order, unknown columns ignored), so an older
  template and the export both import. The export has a group row above the
  headers; the reader finds the header row itself.

Caller commits (or rolls back for a preview).
"""
from __future__ import annotations

import io
import logging
from dataclasses import dataclass, field as dc_field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

logger = logging.getLogger("karnex.crm.employee_excel")

MODES = ("fill", "overwrite")
MAX_ROWS = 5000


@dataclass(frozen=True)
class Col:
    header: str
    key: str                 # unique column key
    kind: str                # see _parse / _get
    group: str
    hint: str = ""
    attr: str | None = None  # Employee attribute (or JSON column for addr / bank)
    part: str | None = None  # key inside a JSON column
    max_len: int | None = None
    choices: tuple[str, ...] = ()
    core: bool = False       # counted under "Missing details" when blank
    required_new: bool = False
    lock: str | None = None  # access-registry field key (field-level grants)
    aliases: tuple[str, ...] = ()
    width: int = 16


def _addr_cols(prefix: str, attr: str, group: str, *, core: bool) -> list[Col]:
    parts = (("Line 1", "line1", 255, core), ("Line 2", "line2", 255, False),
             ("City", "city", 120, core), ("State", "state", 120, False),
             ("Postal Code", "postal_code", 16, False), ("Country", "country", 80, False))
    out = []
    for label, part, ml, is_core in parts:
        aliases = (prefix,) if part == "line1" else ()     # the old one-cell column
        out.append(Col(f"{prefix} {label}", f"{attr}.{part}", "addr", group,
                       attr=attr, part=part, max_len=ml, core=is_core, lock="addresses",
                       aliases=aliases, width=22 if part.startswith("line") else 14))
    return out


GENDERS = ("Male", "Female", "Other")
TITLES = ("Mr", "Ms", "Mrs", "Dr")
BLOOD_GROUPS = ("A+", "A-", "B+", "B-", "AB+", "AB-", "O+", "O-")
EMPLOYMENT_LABELS = ("Full-Time", "Part-Time", "Contract / Consultant", "Intern")
PROFILE_TYPES = ("Internal", "External")
YES_NO = ("Yes", "No")

COLUMNS: list[Col] = [
    Col("Karnex ID", "id", "readonly", "Record",
        "Filled by Orbit — leave as it is. Blank for a new employee.", aliases=("ID",), width=10),
    # --- Identity
    Col("Employee Code", "employee_code", "code", "Identity", "Emp ID · unique", attr="employee_code",
        max_len=32, core=True, lock="employee_code", width=14),
    Col("Title", "title", "choice", "Identity", "Mr / Ms / Mrs / Dr", attr="title", choices=TITLES,
        lock="name", width=8),
    Col("First Name", "first_name", "text", "Identity", "Required for a new employee", attr="first_name",
        max_len=120, required_new=True, lock="name"),
    Col("Middle Name", "middle_name", "text", "Identity", attr="middle_name", max_len=120, lock="name"),
    Col("Last Name", "last_name", "text", "Identity", attr="last_name", max_len=120, lock="name"),
    Col("Display Name", "display_name", "text", "Identity", "Defaults to First + Last",
        attr="display_name", max_len=255, lock="name"),
    Col("Official Email", "email", "email", "Identity", "Required for a new employee · unique",
        attr="email", max_len=255, required_new=True, lock="email", aliases=("Email",), width=28),
    Col("Personal Email", "personal_email", "email", "Identity", attr="personal_email", max_len=255,
        core=True, lock="email", width=28),
    Col("Mobile", "phone", "phone", "Identity", attr="phone", max_len=32, core=True, lock="phone",
        aliases=("Phone",)),
    Col("Emergency Number", "emergency_number", "phone", "Identity", attr="emergency_number",
        max_len=32, core=True),
    # --- Job
    Col("Department", "department", "dept", "Job", "Pick from the list", core=True,
        lock="department_id", width=22),
    Col("Designation", "designation", "desig", "Job", "Pick from the list", core=True,
        lock="designation_id", width=24),
    Col("Role Title", "role_title", "text", "Job", attr="role_title", max_len=120, width=20),
    Col("Reporting Manager", "reporting_manager", "manager", "Job",
        "Employee code or email of an employee", attr="reporting_manager_id", core=True,
        lock="reporting", width=22),
    Col("Reporting HR", "reporting_hr", "manager", "Job", "Employee code or email of an employee",
        attr="reporting_hr_id", lock="reporting", width=22),
    Col("Employment Type", "employment_type", "employment", "Job",
        "Full-Time / Part-Time / Contract / Consultant / Intern", attr="employment_type", core=True,
        lock="employment_type", width=20),
    Col("Profile Type", "profile_type", "profile", "Job", "Internal / External",
        attr="profile_type", lock="profile_type", width=12),
    Col("Date of Joining", "date_of_joining", "date", "Job", "DD/MM/YYYY", attr="date_of_joining",
        core=True),
    Col("Trainee Joined Date", "trainee_joined_date", "date", "Job",
        "Trainees only: the day they joined as a trainee (DD/MM/YYYY)", attr="trainee_joined_date"),
    Col("Based Location", "based_location", "text", "Job", "City they are based in",
        attr="based_location", max_len=120, core=True),
    Col("Work Location", "work_location", "text", "Job", "Customer site / city",
        attr="work_location", max_len=120),
    Col("Customer Onboarding Date", "customer_onboarding_date", "date", "Job", "DD/MM/YYYY",
        attr="customer_onboarding_date", width=18),
    Col("Offer Letter Reference", "offer_letter_reference", "text", "Job",
        attr="offer_letter_reference", max_len=255, width=20),
    Col("Experience Years", "experience_years", "decimal", "Job", "Number, e.g. 4.5",
        attr="experience_years", core=True),
    Col("Skills", "skills", "skills", "Job", "Comma-separated, e.g. Java, SQL", attr="skills",
        core=True, width=30),
    Col("Current CTC", "current_ctc", "decimal", "Job", "Annual, in rupees (e.g. 1200000)",
        attr="current_ctc", lock="current_ctc"),
    # --- Personal
    Col("Gender", "gender", "choice", "Personal", "Male / Female / Other", attr="gender",
        choices=GENDERS, core=True, width=10),
    Col("Date of Birth", "date_of_birth", "date", "Personal", "DD/MM/YYYY", attr="date_of_birth",
        core=True),
    Col("Blood Group", "blood_group", "choice", "Personal", "e.g. O+", attr="blood_group",
        choices=BLOOD_GROUPS, width=10),
    Col("PAN", "pan", "pan", "Personal", "10 characters, e.g. ABCDE1234F", attr="pan", max_len=10,
        core=True, width=14),
    Col("Aadhar", "aadhar", "aadhar", "Personal", "12 digits", attr="aadhar", max_len=12, core=True,
        width=16),
    Col("Relocation Applicable", "relocation_applicable", "bool_null", "Personal", "Yes / No",
        attr="relocation_applicable", width=12),
    # --- Addresses
    *_addr_cols("Present Address", "present_address", "Present address", core=True),
    *_addr_cols("Permanent Address", "permanent_address", "Permanent address", core=False),
    # --- Bank
    Col("Bank Name", "bank.bank_name", "bank", "Bank", attr="bank_account_details", part="bank_name",
        max_len=120, lock="bank_details", width=20),
    Col("Account Holder Name", "bank.account_holder", "bank", "Bank", attr="bank_account_details",
        part="account_holder", max_len=120, lock="bank_details", width=22),
    Col("Account Number", "bank.account_number", "bank", "Bank", "Typed as text so Excel keeps every digit",
        attr="bank_account_details", part="account_number", max_len=34, lock="bank_details", width=20),
    Col("IFSC", "bank.ifsc", "ifsc", "Bank", "11 characters, e.g. HDFC0001234",
        attr="bank_account_details", part="ifsc", max_len=11, lock="bank_details", width=14),
    # --- Separation
    Col("Notice Period Days", "notice_period_days", "int", "Separation", "Whole number",
        attr="notice_period_days"),
    Col("Date of Resignation", "date_of_resignation", "date", "Separation", "DD/MM/YYYY",
        attr="date_of_resignation", lock="separation"),
    Col("Last Working Day", "last_working_day", "date", "Separation",
        "DD/MM/YYYY · a past day makes the employee Inactive", attr="last_working_day",
        lock="separation"),
    Col("Active", "is_active", "active", "Separation", "Yes / No (default Yes)", attr="is_active",
        width=8),
    # --- Attendance rule
    Col("Full Day Hours", "min_hours_full_day", "hours", "Attendance rule",
        "Hours for a full day — blank = project / customer policy", attr="min_hours_full_day"),
    Col("Half Day Hours", "min_hours_half_day", "hours", "Attendance rule",
        "Hours for a half day", attr="min_hours_half_day"),
    Col("Normal Hours Per Day", "normal_hours_per_day", "hours", "Attendance rule",
        "The working day", attr="normal_hours_per_day"),
    Col("Missing details", "missing", "readonly", "Record",
        "Filled by Orbit on export — ignored on upload", width=40),
]

_BY_KEY = {c.key: c for c in COLUMNS}
_HEADERS = [c.header for c in COLUMNS]
CORE_COLUMNS = [c for c in COLUMNS if c.core]
_TRUE = {"yes", "y", "true", "1", "active"}
_FALSE = {"no", "n", "false", "0", "inactive"}

GROUP_COLORS = {
    "Record": "475569", "Identity": "1D4ED8", "Job": "0F766E", "Personal": "7C3AED",
    "Present address": "B45309", "Permanent address": "C2410C", "Bank": "0369A1",
    "Separation": "BE123C", "Attendance rule": "4D7C0F",
}


# ------------------------------------------------------------------ cells

def _cell_str(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    if isinstance(v, (datetime, date)):
        return v.strftime("%d/%m/%Y")
    return str(v).strip()


def _parse_date(v, header: str) -> date | None:
    if v is None or _cell_str(v) == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = _cell_str(v)
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%d.%m.%Y", "%d %b %Y", "%d %B %Y", "%d-%b-%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"{header}: cannot read the date '{s}' — use DD/MM/YYYY")


def _parse_decimal(v, header: str) -> Decimal | None:
    s = _cell_str(v).replace(",", "").replace("₹", "").strip()
    if not s:
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        raise ValueError(f"{header}: '{_cell_str(v)}' is not a number")
    if d < 0:
        raise ValueError(f"{header}: must not be negative")
    return d


def _parse_bool(v, header: str) -> bool | None:
    s = _cell_str(v).lower()
    if not s:
        return None
    if s in _TRUE:
        return True
    if s in _FALSE:
        return False
    raise ValueError(f"{header}: use Yes or No, not '{_cell_str(v)}'")


def _choice(value: str, choices: Iterable[str], header: str) -> str:
    want = value.strip().rstrip(".").lower()
    for c in choices:
        if c.lower() == want:
            return c
    raise ValueError(f"{header}: use one of {' / '.join(choices)}, not '{value}'")


def _norm_text(v: Any) -> str:
    return " ".join(str(v).split()).lower() if v is not None else ""


def _blank(v: Any) -> bool:
    if v is None:
        return True
    if isinstance(v, str):
        return not v.strip()
    if isinstance(v, (list, dict)):
        return len(v) == 0
    return False


def _same(a: Any, b: Any) -> bool:
    """Do the record's value and the sheet's value say the same thing?"""
    if isinstance(a, list) or isinstance(b, list):
        return sorted(_norm_text(x) for x in (a or [])) == sorted(_norm_text(x) for x in (b or []))
    if isinstance(a, (Decimal, int, float)) and not isinstance(a, bool) and b is not None:
        try:
            return Decimal(str(a)) == Decimal(str(b))
        except InvalidOperation:
            return False
    if isinstance(a, str) or isinstance(b, str):
        return _norm_text(a) == _norm_text(b)
    return a == b


# ------------------------------------------------------------------ record access

def _enum_value(v):
    return getattr(v, "value", v)


def get_value(emp, col: Col, ctx: "_Ctx") -> Any:
    """The record's value for a column, in the sheet's own terms."""
    k = col.kind
    if col.key == "id":
        return emp.id
    if k == "dept":
        return ctx.dept_names.get(emp.department_id)
    if k == "desig":
        return ctx.desig_names.get(emp.designation_id)
    if k == "manager":
        ref = getattr(emp, col.attr)
        return ctx.manager_ref(ref) if ref else None
    if k in ("addr", "bank", "ifsc"):
        blob = getattr(emp, col.attr)
        return (blob or {}).get(col.part) if isinstance(blob, dict) else None
    if k == "profile":
        return _enum_value(emp.profile_type)
    if k == "employment":
        from services.employees import EMPLOYMENT_TYPE_LABELS
        v = emp.employment_type
        return EMPLOYMENT_TYPE_LABELS.get(v, v) if v else None
    if k == "skills":
        s = emp.skills
        return list(s) if isinstance(s, list) else ([x.strip() for x in str(s).split(",") if x.strip()] if s else None)
    return getattr(emp, col.attr) if col.attr else None


def missing_core(emp, ctx: "_Ctx") -> list[str]:
    return [c.header for c in CORE_COLUMNS if _blank(get_value(emp, c, ctx))]


# ------------------------------------------------------------------ context

@dataclass
class _Ctx:
    db: Session
    dept_names: dict[int, str]
    desig_names: dict[int, str]
    depts: dict[str, int]
    desigs: dict[str, int]
    codes: dict[int, str | None] = dc_field(default_factory=dict)
    emails: dict[int, str] = dc_field(default_factory=dict)

    def manager_ref(self, eid: int) -> str | None:
        if eid not in self.codes:
            from models import Employee
            e = self.db.get(Employee, eid)
            self.codes[eid] = e.employee_code if e else None
            self.emails[eid] = e.email if e else None
        return self.codes.get(eid) or self.emails.get(eid)


def _context(db: Session) -> _Ctx:
    from models import Department, Designation, Employee
    depts = list(db.execute(select(Department)).scalars())
    desigs = list(db.execute(select(Designation)).scalars())
    ctx = _Ctx(
        db=db,
        dept_names={d.id: d.name for d in depts},
        desig_names={d.id: d.name for d in desigs},
        depts={d.name.strip().lower(): d.id for d in depts if d.name},
        desigs={d.name.strip().lower(): d.id for d in desigs if d.name},
    )
    for eid, code, email in db.execute(select(Employee.id, Employee.employee_code, Employee.email)):
        ctx.codes[eid] = code
        ctx.emails[eid] = email
    return ctx


# ------------------------------------------------------------------ workbook

def _build(db: Session, employees: list, *, title: str) -> bytes:
    from openpyxl import Workbook
    from openpyxl.comments import Comment
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    ctx = _context(db)
    wb = Workbook()
    ws = wb.active
    ws.title = "Employees"
    white = Font(bold=True, color="FFFFFF")
    thin = Side(style="thin", color="CBD5E1")

    # Row 1 — group banners (merged), row 2 — headers with the hint as a note.
    start = 1
    for i in range(1, len(COLUMNS) + 2):
        if i == len(COLUMNS) + 1 or COLUMNS[i - 1].group != COLUMNS[start - 1].group:
            grp = COLUMNS[start - 1].group
            fill = PatternFill("solid", fgColor=GROUP_COLORS.get(grp, "334155"))
            c = ws.cell(row=1, column=start, value=grp.upper())
            c.font, c.fill = white, fill
            c.alignment = Alignment(horizontal="center", vertical="center")
            for j in range(start, i):
                ws.cell(row=1, column=j).fill = fill
            if i - 1 > start:
                ws.merge_cells(start_row=1, start_column=start, end_row=1, end_column=i - 1)
            start = i
    for idx, col in enumerate(COLUMNS, start=1):
        c = ws.cell(row=2, column=idx, value=col.header + (" *" if col.required_new else ""))
        c.font = Font(bold=True, color="0F172A")
        c.fill = PatternFill("solid", fgColor="E2E8F0" if col.kind != "readonly" else "F1F5F9")
        c.alignment = Alignment(vertical="center", wrap_text=True)
        c.border = Border(bottom=Side(style="medium", color=GROUP_COLORS.get(col.group, "334155")))
        note = col.hint or ""
        if col.core:
            note = (note + "\n" if note else "") + "Key detail — highlighted when blank."
        if note:
            c.comment = Comment(note, "Karnex Orbit")
        ws.column_dimensions[get_column_letter(idx)].width = max(col.width, len(col.header) + 3)
    ws.row_dimensions[2].height = 32
    ws.freeze_panes = "E3"

    missing_fill = PatternFill("solid", fgColor="FEF3C7")
    text_cols = {i for i, c in enumerate(COLUMNS, start=1)
                 if c.kind in ("code", "phone", "aadhar", "bank", "ifsc", "pan")}
    date_cols = {i for i, c in enumerate(COLUMNS, start=1) if c.kind == "date"}
    row = 3
    rows_missing = 0
    for e in employees:
        gaps = missing_core(e, ctx)
        rows_missing += bool(gaps)
        for idx, col in enumerate(COLUMNS, start=1):
            if col.key == "missing":
                v = ", ".join(gaps) if gaps else "Complete"
            else:
                v = get_value(e, col, ctx)
                if col.kind == "skills" and v:
                    v = ", ".join(v)
                elif col.kind in ("active", "bool_null") and v is not None:
                    v = "Yes" if v else "No"
                elif isinstance(v, Decimal):
                    v = float(v)
            c = ws.cell(row=row, column=idx, value=v if not _blank(v) else None)
            c.border = Border(bottom=thin)
            if idx in text_cols and v is not None:
                c.value = str(v)
                c.number_format = "@"
            if idx in date_cols:
                c.number_format = "DD/MM/YYYY"
            if col.core and _blank(v):
                c.fill = missing_fill
            if col.key == "missing":
                c.font = Font(color="B91C1C" if gaps else "15803D", bold=bool(gaps))
            if col.kind == "readonly":
                c.fill = PatternFill("solid", fgColor="F8FAFC") if not (col.core and _blank(v)) else c.fill
        row += 1
    # Keep text columns as text for rows people add below the data too.
    for idx in text_cols:
        for r in range(row, row + 300):
            ws.cell(row=r, column=idx).number_format = "@"

    # Hidden Lists sheet + dropdowns.
    lists = wb.create_sheet("Lists")
    named = {
        "Title": TITLES, "Gender": GENDERS, "BloodGroup": BLOOD_GROUPS,
        "EmploymentType": EMPLOYMENT_LABELS, "ProfileType": PROFILE_TYPES, "YesNo": YES_NO,
        "Departments": tuple(sorted(ctx.dept_names.values())),
        "Designations": tuple(sorted(ctx.desig_names.values())),
        "Managers": tuple(sorted({v for v in (ctx.codes.get(i) or ctx.emails.get(i) for i in ctx.codes) if v})),
    }
    ranges = {}
    for ci, (name, values) in enumerate(named.items(), start=1):
        letter = get_column_letter(ci)
        lists.cell(row=1, column=ci, value=name).font = Font(bold=True)
        for ri, v in enumerate(values, start=2):
            lists.cell(row=ri, column=ci, value=v)
        last = max(2, len(values) + 1)
        ranges[name] = f"Lists!${letter}$2:${letter}${last}"
    lists.sheet_state = "hidden"
    list_for = {"title": "Title", "gender": "Gender", "blood_group": "BloodGroup",
                "employment_type": "EmploymentType", "profile_type": "ProfileType",
                "is_active": "YesNo", "relocation_applicable": "YesNo",
                "department": "Departments", "designation": "Designations",
                "reporting_manager": "Managers", "reporting_hr": "Managers"}
    last_row = max(row + 300, 400)
    for idx, col in enumerate(COLUMNS, start=1):
        name = list_for.get(col.key)
        if not name:
            continue
        dv = DataValidation(type="list", formula1=f"={ranges[name]}", allow_blank=True)
        # Managers may also be typed as an email — a warning, never a block.
        dv.showErrorMessage = name not in ("Managers",)
        dv.errorStyle = "warning"
        dv.error = f"Pick a value from the list for {col.header}"
        letter = get_column_letter(idx)
        dv.add(f"{letter}3:{letter}{last_row}")
        ws.add_data_validation(dv)

    # How-to sheet.
    how = wb.create_sheet("How to use", 0)
    lines = [
        (title, Font(bold=True, size=14, color="0F172A")),
        ("", None),
        ("1. Go to the Employees sheet. Each row is one employee; amber cells are key details still missing.", None),
        ("2. Type the missing details into the blank cells. Leave everything else as it is.", None),
        ("3. Add new employees in empty rows at the bottom — First Name and Official Email are required.", None),
        ("4. Save, then Employees ▸ Bulk upload ▸ choose this file. Check the preview, then press Save.", None),
        ("", None),
        ("How the upload treats your cells", Font(bold=True, color="0F172A")),
        ("• A row is matched by Karnex ID, else Official Email, else Employee Code.", None),
        ("• A blank cell never clears anything on the record.", None),
        ("• By default only BLANK details on the record are filled. A different value already on the record is"
         " kept and listed — tick 'Also update details that differ' on upload to replace those too.", None),
        ("• Department, Designation and the dropdowns use the lists in the sheet; managers by employee code or email.", None),
        ("• A row with a problem fails alone with the reason; every other row still saves.", None),
        ("", None),
        (f"Exported {datetime.now():%d %b %Y %H:%M} · {len(employees)} employees · {rows_missing} with missing details",
         Font(italic=True, color="64748B")),
    ]
    for i, (text, font) in enumerate(lines, start=1):
        c = how.cell(row=i, column=1, value=text)
        if font:
            c.font = font
    how.column_dimensions["A"].width = 120
    wb.active = wb.sheetnames.index("Employees")

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_template_workbook(db: Session) -> bytes:
    """The same sheet with no rows — for adding new employees."""
    return _build(db, [], title="Karnex Orbit — new employees")


def build_export_workbook(db: Session, *, status: str = "all", missing_only: bool = False) -> bytes:
    """Every employee in the importer's own layout, blanks highlighted.
    `status` all · active · inactive; `missing_only` keeps rows with a gap."""
    from models import Employee
    stmt = select(Employee).order_by(Employee.first_name, Employee.id)
    if status == "active":
        stmt = stmt.where(Employee.is_active.is_(True))
    elif status == "inactive":
        stmt = stmt.where(Employee.is_active.is_(False))
    emps = list(db.execute(stmt).scalars())
    if missing_only:
        ctx = _context(db)
        emps = [e for e in emps if missing_core(e, ctx)]
    return _build(db, emps, title="Karnex Orbit — employees (fill the amber cells, then Bulk upload)")


# ------------------------------------------------------------------ parsing a cell

def parse_cell(col: Col, raw: Any, ctx: _Ctx, *, self_id: int | None = None) -> Any:
    """Sheet cell → the value to store (None = blank). ValueError names the column."""
    h = col.header
    s = _cell_str(raw)
    if not s:
        return None
    k = col.kind
    if k in ("text", "addr", "bank"):
        return s[: col.max_len] if col.max_len else s
    if k == "code":
        return s[:32]
    if k == "email":
        low = s.lower()
        if "@" not in low or "." not in low.split("@")[-1]:
            raise ValueError(f"{h}: '{s}' is not an email address")
        return low[:255]
    if k == "phone":
        return s[:32]
    if k == "pan":
        up = s.replace(" ", "").upper()
        if len(up) != 10 or not up[:5].isalpha() or not up[5:9].isdigit() or not up[9].isalpha():
            raise ValueError(f"{h}: '{s}' is not a PAN (e.g. ABCDE1234F)")
        return up
    if k == "aadhar":
        digits = "".join(ch for ch in s if ch.isdigit())
        if len(digits) != 12:
            raise ValueError(f"{h}: Aadhar must have 12 digits, '{s}' has {len(digits)}")
        return digits
    if k == "ifsc":
        up = s.replace(" ", "").upper()
        if len(up) != 11 or not up[:4].isalpha() or up[4] != "0":
            raise ValueError(f"{h}: '{s}' is not an IFSC code (e.g. HDFC0001234)")
        return up
    if k == "date":
        return _parse_date(raw, h)
    if k in ("decimal", "hours"):
        d = _parse_decimal(raw, h)
        if k == "hours" and d is not None and d > 24:
            raise ValueError(f"{h}: {d} is more than 24 hours")
        if col.key == "experience_years" and d is not None and d > 60:
            raise ValueError(f"{h}: {d} years looks wrong")
        return d
    if k == "int":
        d = _parse_decimal(raw, h)
        return int(d) if d is not None else None
    if k in ("active", "bool_null"):
        return _parse_bool(raw, h)
    if k == "choice":
        return _choice(s, col.choices, h)
    if k == "profile":
        return _choice(s, PROFILE_TYPES, h)
    if k == "employment":
        from services.employees import normalize_employment_type
        return normalize_employment_type(s)
    if k == "skills":
        out, seen = [], set()
        for part in s.replace(";", ",").replace("\n", ",").split(","):
            p = part.strip()
            if p and p.lower() not in seen:
                seen.add(p.lower())
                out.append(p)
        return out or None
    if k == "dept":
        dept_id = ctx.depts.get(s.lower())
        if dept_id is None:
            raise ValueError(f"Department '{s}' is not in the list — pick one from the dropdown")
        return dept_id
    if k == "desig":
        did = ctx.desigs.get(s.lower())
        if did is None:
            raise ValueError(f"Designation '{s}' is not in the list — pick one from the dropdown")
        return did
    if k == "manager":
        from models import Employee
        low = s.lower()
        hit = next((i for i, e in ctx.emails.items() if e and e.lower() == low), None)
        if hit is None:
            hit = next((i for i, c in ctx.codes.items() if c and c.lower() == low), None)
        if hit is None:
            hit = ctx.db.execute(
                select(Employee.id).where(func.lower(Employee.personal_email) == low)).scalar()
        if hit is None:
            raise ValueError(f"{h}: no employee with the code or email '{s}'")
        if self_id is not None and hit == self_id:
            raise ValueError(f"{h}: an employee cannot report to themselves")
        return hit
    return s


def _stored_value(emp, col: Col) -> Any:
    """The value as stored (ids for masters / managers) — for comparison."""
    if col.kind in ("dept",):
        return emp.department_id
    if col.kind in ("desig",):
        return emp.designation_id
    if col.kind == "manager":
        return getattr(emp, col.attr)
    if col.kind in ("addr", "bank", "ifsc"):
        blob = getattr(emp, col.attr)
        return (blob or {}).get(col.part) if isinstance(blob, dict) else None
    if col.kind == "profile":
        return _enum_value(emp.profile_type)
    if col.kind == "skills":
        s = emp.skills
        return list(s) if isinstance(s, list) else None
    return getattr(emp, col.attr)


def _store(emp, col: Col, value: Any) -> None:
    if col.kind in ("dept",):
        emp.department_id = value
    elif col.kind in ("desig",):
        emp.designation_id = value
    elif col.kind in ("addr", "bank", "ifsc"):
        blob = dict(getattr(emp, col.attr) or {}) if isinstance(getattr(emp, col.attr), dict) else {}
        blob[col.part] = value
        setattr(emp, col.attr, blob)  # new dict — JSON change tracking
    elif col.kind == "profile":
        from models import ProfileType
        emp.profile_type = ProfileType(value)
    else:
        setattr(emp, col.attr, value)


# ------------------------------------------------------------------ import

def _find_header_row(ws) -> tuple[int, dict[int, Col]] | None:
    lookup: dict[str, Col] = {}
    for c in COLUMNS:
        lookup[c.header.lower()] = c
        for a in c.aliases:
            lookup.setdefault(a.lower(), c)
    for r_idx, row in enumerate(ws.iter_rows(min_row=1, max_row=6, values_only=True), start=1):
        mapping: dict[int, Col] = {}
        for i, v in enumerate(row):
            name = _cell_str(v).rstrip("*").strip().lower()
            col = lookup.get(name)
            if col and col not in mapping.values():
                mapping[i] = col
        keys = {c.key for c in mapping.values()}
        if keys & {"email", "id", "employee_code"} and len(mapping) >= 2:
            return r_idx, mapping
    return None


def import_workbook(db: Session, file_bytes: bytes, *, mode: str = "fill",
                    can_create: bool = True, actor=None, locked_fields: Iterable[str] = ()) -> dict:
    """Update existing employees (fill blanks, or overwrite in ``overwrite``
    mode) and create new ones. Every row in its own SAVEPOINT. Caller commits
    (or rolls back for a preview)."""
    from openpyxl import load_workbook
    from models import Employee, ProfileType
    from services.employee_separation import apply_separation

    if mode not in MODES:
        raise ValueError("mode must be fill or overwrite")
    try:
        wb = load_workbook(io.BytesIO(file_bytes), data_only=True)
    except Exception:
        raise ValueError("Not a readable .xlsx file — download the Excel from Employees and fill it in")
    ws = wb["Employees"] if "Employees" in wb.sheetnames else wb.active
    found = _find_header_row(ws)
    if not found:
        raise ValueError("Could not find the header row — the sheet needs at least an "
                         "'Official Email', 'Employee Code' or 'Karnex ID' column. Download the Excel again.")
    header_row, mapping = found
    locked = set(locked_fields)
    ignored = sorted({c.header for c in mapping.values() if c.lock and c.lock in locked})
    ctx = _context(db)

    created, updated, unchanged, kept, failed, skipped = [], [], [], [], [], []
    seen_ids: set[int] = set()
    row_no = header_row
    for raw in ws.iter_rows(min_row=header_row + 1, values_only=True):
        row_no += 1
        if row_no - header_row > MAX_ROWS:
            raise ValueError(f"Too many rows — at most {MAX_ROWS} per file")
        cells = {col.key: raw[i] if i < len(raw) else None for i, col in mapping.items()}
        if all(_cell_str(v) == "" for k, v in cells.items() if k != "missing"):
            continue
        first = _cell_str(cells.get("first_name"))
        email_cell = _cell_str(cells.get("email"))
        if email_cell.lower().startswith("required") or first.lower().startswith("required"):
            continue  # the hint row of an older template
        label = " ".join(x for x in (first, _cell_str(cells.get("last_name"))) if x) or email_cell or f"row {row_no}"
        try:
            with db.begin_nested():
                emp, how = _match(db, ctx, cells)
                if emp is not None and emp.id in seen_ids:
                    skipped.append({"row": row_no, "label": label, "id": emp.id,
                                    "reason": "Same employee appears earlier in the file — this row was not used"})
                    continue
                new = emp is None
                if new:
                    if not can_create:
                        raise ValueError("Not found in Employees — your role can update employees but not add new ones")
                    if not first:
                        raise ValueError("New employee: First Name is required")
                    email = parse_cell(_BY_KEY["email"], email_cell, ctx) if email_cell else None
                    if not email:
                        raise ValueError("New employee: Official Email is required")
                    emp = Employee(first_name=first[:120], email=email, profile_type=ProfileType.INTERNAL)
                    db.add(emp)
                    db.flush()
                was_active = True if new else bool(emp.is_active)
                changes, differ = _apply_row(db, ctx, emp, cells, mapping,
                                             mode="overwrite" if new else mode,
                                             locked=locked, new=new)
                if new and emp.is_active is None:
                    emp.is_active = True
                if {"last_working_day", "date_of_resignation"} & set(changes):
                    if emp.last_working_day or emp.date_of_resignation:
                        emp.is_resigned = True
                    if not ("is_active" in changes and emp.is_active):
                        apply_separation(emp)
                db.flush()
                from services.employee_login import status_changed
                login = status_changed(db, emp, was_active, actor)
                seen_ids.add(emp.id)
                nm = " ".join(x for x in (emp.first_name, emp.last_name) if x) or emp.email
                item = {"row": row_no, "id": emp.id, "label": nm,
                        "fields": [_BY_KEY[k].header for k in changes],
                        "matched_by": how, "login": login or None}
                if new:
                    created.append(item)
                elif changes:
                    updated.append(item)
                else:
                    unchanged.append({"row": row_no, "id": emp.id, "label": nm})
                if differ:
                    kept.append({"row": row_no, "id": emp.id, "label": nm, "fields": differ})
        except ValueError as exc:
            failed.append({"row": row_no, "label": label, "error": str(exc)})
        except Exception as exc:  # DB constraint etc. — the savepoint rolled back
            logger.warning("employee import row %s failed", row_no, exc_info=True)
            failed.append({"row": row_no, "label": label, "error": f"Could not save: {exc}"})

    filled = sum(len(r["fields"]) for r in updated) + sum(len(r["fields"]) for r in created)
    parts = [f"{len(updated)} updated", f"{len(created)} added"]
    if unchanged:
        parts.append(f"{len(unchanged)} already complete")
    if failed:
        parts.append(f"{len(failed)} failed")
    if skipped:
        parts.append(f"{len(skipped)} skipped")
    return {
        "mode": mode, "created": created, "updated": updated, "unchanged": unchanged,
        "kept": kept, "failed": failed, "skipped": skipped, "ignored_columns": ignored,
        "fields_filled": filled,
        "columns": [c.header for c in mapping.values()],
        "summary": " · ".join(parts) + f" — {filled} detail(s) filled",
    }


def _match(db, ctx: _Ctx, cells: dict) -> tuple[Any, str | None]:
    from models import Employee
    rid = _cell_str(cells.get("id"))
    if rid:
        try:
            emp = db.get(Employee, int(Decimal(rid)))
        except (InvalidOperation, ValueError):
            raise ValueError(f"Karnex ID '{rid}' is not a number — leave the ID column as exported")
        if emp is None:
            raise ValueError(f"Karnex ID {rid} is not an employee any more — clear the ID to add them as new")
        return emp, "Karnex ID"
    email = _cell_str(cells.get("email")).lower()
    if email:
        emp = db.execute(select(Employee).where(func.lower(Employee.email) == email)).scalars().first()
        if emp:
            return emp, "Official Email"
    code = _cell_str(cells.get("employee_code")).lower()
    if code:
        emp = db.execute(select(Employee).where(
            func.lower(func.coalesce(Employee.employee_code, "")) == code)).scalars().first()
        if emp:
            return emp, "Employee Code"
    return None, None


def _apply_row(db, ctx: _Ctx, emp, cells: dict, mapping: dict[int, Col], *, mode: str,
               locked: set[str], new: bool) -> tuple[list[str], list[str]]:
    from models import Employee
    changes: list[str] = []
    differ: list[str] = []
    for col in mapping.values():
        if col.kind == "readonly" or col.key not in cells:
            continue
        if col.lock and col.lock in locked:
            continue
        value = parse_cell(col, cells.get(col.key), ctx, self_id=emp.id)
        if value is None:
            continue  # blank never erases
        if col.key == "email" and new:
            continue  # set when the record was made
        current = _stored_value(emp, col)
        if not _blank(current):
            if _same(current, value):
                continue
            if mode != "overwrite":
                differ.append(col.header)
                continue
        # Uniqueness for the two unique columns.
        if col.key == "email":
            clash = db.execute(select(Employee.id).where(
                func.lower(Employee.email) == value, Employee.id != emp.id)).scalar()
            if clash:
                raise ValueError(f"Official Email '{value}' belongs to another employee")
        if col.key == "employee_code":
            clash = db.execute(select(Employee.id).where(
                func.lower(func.coalesce(Employee.employee_code, "")) == value.lower(),
                Employee.id != emp.id)).scalar()
            if clash:
                raise ValueError(f"Employee Code '{value}' is already used by another employee")
            ctx.codes[emp.id] = value
        _store(emp, col, value)
        changes.append(col.key)
    return changes, differ
