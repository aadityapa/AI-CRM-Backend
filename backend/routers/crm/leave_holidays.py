"""Holiday calendar API (/api/leave/holidays) — 11 Dec 2026.

Karnex's own office calendar (`company_holidays`), kept by HR on the Leave Desk and
read by every employee on their Leave tab. NOT the customer holiday calendar
(`/api/holidays`), which feeds customer timesheets and billing.

* `GET  /api/leave/holidays?year=`          — anyone signed in: the year's holidays, the
  years on record, the calendar file, the offices, `my_office`, `can_edit`.
* `POST /api/leave/holidays`                — HR: add one.  `PUT|DELETE /{id}` — change / remove.
* `POST /api/leave/holidays/standard`       — HR: add India's fixed-date national days.
* `POST /api/leave/holidays/import`         — HR: an Excel / CSV list (`dry_run` checks it first).
* `GET  /api/leave/holidays/template.xlsx`  — HR: an empty list to fill in.
* `POST|DELETE /api/leave/holidays/document` — HR: the year's official calendar (PDF / image).
Literal paths are declared before `/{holiday_id}`.
"""
from __future__ import annotations

import io
from datetime import date

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from crm_deps import CurrentUser, gated_read, gated_write, get_crm_db, get_current_user, page_granted
from models import CompanyHoliday, Employee
from schemas.common import envelope
from services import company_holidays as svc
from services.crm_common import read_upload_capped, save_upload

router = APIRouter(prefix="/api/leave/holidays", tags=["CRM: Holiday calendar"])

HR_READ = gated_read("leave-applications", "HR")
HR_WRITE = gated_write("leave-applications", "HR")

DOC_EXTENSIONS = (".pdf", ".png", ".jpg", ".jpeg", ".webp", ".xlsx", ".xls", ".docx", ".doc")
DOC_MAX_BYTES = 15 * 1024 * 1024


class HolidayIn(BaseModel):
    date: date
    name: str = Field(min_length=1, max_length=120)
    kind: str = "National"
    optional: bool = False
    locations: list[str] = Field(default_factory=list)
    note: str | None = Field(default=None, max_length=255)


def _who(user: CurrentUser) -> str:
    return (user.full_name or user.username or "HR")[:160]


def _can_edit(db: Session, user: CurrentUser) -> bool:
    if user.is_admin or "HR" in user.roles:
        return True
    return page_granted(db, user, ("leave-applications",), "edit")


def _my_office(db: Session, user: CurrentUser) -> str | None:
    try:
        from routers.crm.my_workspace import _me
        emp: Employee = _me(db, user)
    except Exception:  # noqa: BLE001  (a login with no Employees record)
        return None
    return (emp.based_location or emp.work_location or "") or ""


def _year(year: int | None) -> int:
    y = year or date.today().year
    if not 2000 <= y <= 2100:
        raise HTTPException(status_code=400, detail="Pick a year between 2000 and 2100.")
    return y


@router.get("")
def holiday_calendar(year: int | None = None, db: Session = Depends(get_crm_db),
                     user: CurrentUser = Depends(get_current_user)):
    y = _year(year)
    office = _my_office(db, user)
    rows = svc.holidays_for(db, date(y, 1, 1), date(y, 12, 31))
    today = date.today()
    items = [svc.serialize(h, today, office) for h in rows]
    years = svc.years(db)
    if not any(r["year"] == y for r in years):
        years.append({"year": y, "count": 0})
    for extra in (today.year, today.year + 1):
        if not any(r["year"] == extra for r in years):
            years.append({"year": extra, "count": 0})
    years.sort(key=lambda r: r["year"])
    return envelope(data={
        "year": y, "holidays": items, "years": years, "document": svc.get_doc(db, y),
        "offices": svc.offices(db), "my_office": office, "kinds": list(svc.KINDS),
        "can_edit": _can_edit(db, user),
        "counts": {"total": len(items), "mandatory": sum(1 for i in items if not i["optional"]),
                   "optional": sum(1 for i in items if i["optional"]),
                   "upcoming": sum(1 for i in items if not i["past"])},
    })


@router.get("/template.xlsx")
def holiday_template(year: int | None = None, user: CurrentUser = Depends(HR_READ)):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    y = _year(year)
    wb = Workbook()
    ws = wb.active
    ws.title = f"Holidays {y}"
    head = ["Date", "Holiday", "Type", "Optional", "Offices", "Note"]
    ws.append(head)
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="0F766E")
        c.alignment = Alignment(vertical="center")
    for d in svc.standard_days(y):
        ws.append([date.fromisoformat(d["date"]), d["name"], d["kind"], "No",
                   "Pune" if d["kind"] == "Regional" else "", ""])
    ws.append([date(y, 11, 8), "Diwali (example — change the date)", "Festival", "No", "", ""])
    ws.append([date(y, 3, 30), "Holi (example — an optional holiday)", "Festival", "Yes", "", ""])
    for row in ws.iter_rows(min_row=2, max_col=1):
        for c in row:
            c.number_format = "DD-MM-YYYY"
    for col, w in zip("ABCDEF", (14, 38, 12, 10, 26, 30)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A2"
    help_ws = wb.create_sheet("How to fill")
    for line in (
        "One row per holiday. Date as DD-MM-YYYY (26-01-2027) or 26 Jan 2027.",
        "Type: National, Festival or Regional.",
        "Optional: Yes for a holiday people may choose to take (it is never taken off a leave request).",
        "Offices: the office cities it applies to (Pune, Bangalore). Leave blank for every office.",
        "Upload it on Leave Desk ▸ Holiday calendar ▸ Upload Excel. You see what will change before saving.",
    ):
        help_ws.append([line])
    help_ws.column_dimensions["A"].width = 110
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return StreamingResponse(buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f'attachment; filename="Karnex holiday calendar {y}.xlsx"'})


@router.post("/standard")
def add_standard_days(year: int | None = None, db: Session = Depends(get_crm_db),
                      user: CurrentUser = Depends(HR_WRITE)):
    y = _year(year)
    items = [{**d, "optional": False, "locations": [], "note": None} for d in svc.standard_days(y)
             if d["kind"] != "Regional"]
    res = svc.import_items(db, items, year=y, replace=False, by=_who(user), dry_run=False)
    db.commit()
    n = len(res["created"])
    return envelope(data=res, message=(f"Added {n} national day(s) for {y}" if n
                                       else f"The national days of {y} are already on the calendar"))


@router.post("/import")
def import_holidays(
    file: UploadFile = File(...),
    year: int | None = Form(default=None),
    replace: bool = Form(default=False),
    dry_run: bool = Form(default=True),
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(HR_WRITE),
):
    y = _year(year) if year else None
    data = read_upload_capped(file, max_bytes=5 * 1024 * 1024)
    try:
        rows = svc.read_sheet(file.filename or "", data)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"Could not read the file ({type(exc).__name__}).") from exc
    items, problems = svc.parse_rows(rows, year_hint=y)
    if y is not None:
        other = [i for i in items if not i["date"].startswith(f"{y}-")]
        problems += [{"row": i["row"], "name": i["name"], "problem": f"Not in {y} ({i['date']})"} for i in other]
        items = [i for i in items if i["date"].startswith(f"{y}-")]
    if not items:
        raise HTTPException(status_code=400, detail=(
            "No holidays could be read. The sheet needs a Date column and a Holiday (name) column — "
            "download the template to see the layout."))
    res = svc.import_items(db, items, year=y, replace=replace, by=_who(user), dry_run=dry_run)
    if dry_run:
        db.rollback()
    else:
        db.commit()
    res["problems"] = problems
    res["read"] = len(items)
    res["dry_run"] = dry_run
    words = (f"{len(res['created'])} new · {len(res['updated'])} updated · {len(res['unchanged'])} already there"
             + (f" · {len(res['removed'])} removed" if res["removed"] else "")
             + (f" · {len(problems)} row(s) skipped" if problems else ""))
    return envelope(data=res, message=("Checked: " if dry_run else "Saved: ") + words)


@router.post("/document")
def upload_document(
    file: UploadFile = File(...),
    year: int = Form(...),
    db: Session = Depends(get_crm_db),
    user: CurrentUser = Depends(HR_WRITE),
):
    y = _year(year)
    name = file.filename or "Holiday calendar"
    if not name.lower().endswith(DOC_EXTENSIONS):
        raise HTTPException(status_code=400, detail="Upload a PDF, an image, a Word or an Excel file.")
    if file.size is not None and file.size > DOC_MAX_BYTES:
        raise HTTPException(status_code=400, detail="The file is larger than 15 MB.")
    url = save_upload(file, "holiday_calendar")
    doc = svc.set_doc(db, y, url, name, _who(user))
    db.commit()
    return envelope(data=doc, message=f"Holiday calendar file for {y} saved")


@router.delete("/document")
def remove_document(year: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(HR_WRITE)):
    y = _year(year)
    gone = svc.clear_doc(db, y)
    db.commit()
    return envelope(data={"removed": gone}, message=f"Holiday calendar file for {y} removed" if gone
                    else "There was no file")


@router.post("")
def add_holiday(body: HolidayIn, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(HR_WRITE)):
    h = svc.save(db, None, day=body.date, name=body.name, kind=body.kind, optional=body.optional,
                 locations=body.locations, note=body.note, by=_who(user))
    db.commit()
    db.refresh(h)
    return envelope(data=svc.serialize(h), message=f"“{h.name}” added on {h.holiday_date:%d %b %Y}")


@router.put("/{holiday_id}")
def change_holiday(holiday_id: int, body: HolidayIn, db: Session = Depends(get_crm_db),
                   user: CurrentUser = Depends(HR_WRITE)):
    h = db.get(CompanyHoliday, holiday_id)
    if h is None or not h.is_active:
        raise HTTPException(status_code=404, detail="Holiday not found")
    svc.save(db, h, day=body.date, name=body.name, kind=body.kind, optional=body.optional,
             locations=body.locations, note=body.note, by=_who(user))
    db.commit()
    db.refresh(h)
    return envelope(data=svc.serialize(h), message=f"“{h.name}” saved")


@router.delete("/{holiday_id}")
def remove_holiday(holiday_id: int, db: Session = Depends(get_crm_db), user: CurrentUser = Depends(HR_WRITE)):
    h = db.get(CompanyHoliday, holiday_id)
    if h is None:
        raise HTTPException(status_code=404, detail="Holiday not found")
    name, day = h.name, h.holiday_date
    db.delete(h)
    db.commit()
    return envelope(data={"id": holiday_id}, message=f"“{name}” on {day:%d %b %Y} removed")
