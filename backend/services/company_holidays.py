"""Karnex's holiday calendar for its employees (11 Dec 2026, table `company_holidays`).

HR keeps it on the Leave Desk ▸ Holiday calendar: add / edit / remove a day, upload an
Excel or CSV list (checked first, then saved), and attach the official calendar file
(PDF / image) for the year. Every employee reads it on their Leave tab.

Rules:
* A holiday is National · Festival · Regional. `locations` = the office cities it applies
  to; empty = every office. An employee's office is `employees.based_location`.
* An OPTIONAL holiday is listed but never taken off a leave request (people pick it).
* Leave counting (`company_leave`) skips the mandatory holidays of the person's office.
* The year's calendar file is an `app_settings` row `leave.holiday_doc.<year>`
  (JSON {url, name, by, at}); the file itself is an ordinary CRM upload.
"""
from __future__ import annotations

import csv
import io
import json
import re
from datetime import date, datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from models import AppSetting, CompanyHoliday

KINDS = ("National", "Festival", "Regional")
MAX_IMPORT_ROWS = 200
DOC_KEY = "leave.holiday_doc.{year}"

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
_OPTIONAL_WORDS = {"optional", "yes", "y", "true", "1", "restricted", "rh", "floating", "flexi", "flexible", "o"}
_KIND_WORDS = {"national": "National", "gazetted": "National", "public": "National", "festival": "Festival",
               "religious": "Festival", "regional": "Regional", "state": "Regional", "local": "Regional"}


# ------------------------------------------------------------------ pure helpers

def clean_kind(raw) -> str:
    k = str(raw or "").strip().lower()
    for word, kind in _KIND_WORDS.items():
        if word in k:
            return kind
    return "National"


def clean_locations(raw) -> list[str]:
    """['Pune', 'Bangalore'] from a list or "Pune, Bangalore / Chennai"; 'all' → []."""
    items = raw if isinstance(raw, (list, tuple)) else re.split(r"[,/;|]+", str(raw or ""))
    out: list[str] = []
    for it in items:
        v = re.sub(r"\s+", " ", str(it or "")).strip()
        if not v or v.lower() in ("all", "all offices", "every office", "everywhere", "-", "—", "pan india", "india"):
            continue
        v = v[:60]
        if v.lower() not in [o.lower() for o in out]:
            out.append(v.title() if v.islower() else v)
    return out[:12]


def applies_to(locations, office: str | None) -> bool:
    """True when a holiday with these `locations` applies to an office (empty = all)."""
    locs = clean_locations(locations)
    if not locs:
        return True
    o = (office or "").strip().lower()
    if not o:
        return False
    return any(l.lower() in o or o in l.lower() for l in locs)


def parse_day(raw, year_hint: int | None = None) -> date | None:
    """A date from a cell: a date / datetime, an Excel serial, '26-01-2027', '26/01/2027',
    '2027-01-26', '26 Jan 2027', 'Jan 26, 2027', '26-Jan-27', '26 January' (+ year hint)."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if isinstance(raw, (int, float)) and 20000 < float(raw) < 80000:      # Excel serial
        return date(1899, 12, 30) + timedelta(days=int(raw))
    s = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", str(raw).strip(), flags=re.I)
    s = re.sub(r"^[A-Za-z]+day[, ]+", "", s).strip()                       # "Monday, 26 Jan 2027"
    m = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", s)
    try:
        if m:
            return date(int(m[1]), int(m[2]), int(m[3]))
        m = re.match(r"^(\d{1,2})[-/. ](\d{1,2})[-/. ](\d{2,4})$", s)
        if m:
            y = int(m[3]) + (2000 if len(m[3]) == 2 else 0)
            return date(y, int(m[2]), int(m[1]))
        m = re.match(r"^(\d{1,2})[-/ ]?([A-Za-z]{3,9})[-/ ,]*(\d{2,4})?$", s)
        if m and m[2][:3].lower() in _MONTHS:
            y = int(m[3]) + (2000 if m[3] and len(m[3]) == 2 else 0) if m[3] else year_hint
            return date(y, _MONTHS[m[2][:3].lower()], int(m[1])) if y else None
        m = re.match(r"^([A-Za-z]{3,9})[-/ ]?(\d{1,2})[-/ ,]*(\d{2,4})?$", s)
        if m and m[1][:3].lower() in _MONTHS:
            y = int(m[3]) + (2000 if m[3] and len(m[3]) == 2 else 0) if m[3] else year_hint
            return date(y, _MONTHS[m[1][:3].lower()], int(m[2])) if y else None
    except ValueError:
        return None
    return None


def _header_index(cells: list[str]) -> dict[str, int] | None:
    low = [re.sub(r"[^a-z]", "", str(c or "").lower()) for c in cells]
    idx: dict[str, int] = {}
    for i, c in enumerate(low):
        if not c:
            continue
        if "date" in c and "date" not in idx:
            idx["date"] = i
        elif ("optional" in c or "restricted" in c or c in ("observance", "mandatory")) and "optional" not in idx:
            idx["optional"] = i
        elif ("location" in c or "office" in c or "city" in c or "region" in c or "state" in c) and "locations" not in idx:
            idx["locations"] = i
        elif ("type" in c or "kind" in c or "category" in c) and "kind" not in idx:
            idx["kind"] = i
        elif ("note" in c or "remark" in c or "comment" in c) and "note" not in idx:
            idx["note"] = i
        elif ("holiday" in c or "name" in c or "occasion" in c or "festival" in c or "description" in c
              or "event" in c) and "name" not in idx:
            idx["name"] = i
    return idx if "date" in idx and "name" in idx else None


def parse_rows(rows: list[list], year_hint: int | None = None) -> tuple[list[dict], list[dict]]:
    """(holidays, problems) from a sheet's rows. The header row is found by its words
    (Date + Holiday/Name/Occasion…); without one, column 1 = date, column 2 = name.
    Each holiday: {row, date, name, kind, optional, locations, note}."""
    header_at, idx = None, None
    for i, r in enumerate(rows[:10]):
        found = _header_index([str(c or "") for c in r])
        if found:
            header_at, idx = i, found
            break
    if idx is None:
        idx = {"date": 0, "name": 1}
        header_at = -1
    out: list[dict] = []
    problems: list[dict] = []
    seen: set[tuple] = set()
    for n, r in enumerate(rows[header_at + 1:], start=header_at + 2):
        cells = list(r) + [None] * 8

        def cell(key):
            return cells[idx[key]] if key in idx else None

        name = re.sub(r"\s+", " ", str(cell("name") or "")).strip()
        raw_day = cell("date")
        if not name and (raw_day is None or str(raw_day).strip() == ""):
            continue                                       # blank line
        day = parse_day(raw_day, year_hint)
        if day is None:
            problems.append({"row": n, "problem": f"Could not read the date “{raw_day or ''}”", "name": name})
            continue
        if not name:
            problems.append({"row": n, "problem": "No holiday name", "name": ""})
            continue
        key = (day, name.lower())
        if key in seen:
            problems.append({"row": n, "problem": "Listed twice in the file", "name": name})
            continue
        seen.add(key)
        opt_raw = str(cell("optional") or "").strip().lower()
        kind_raw = cell("kind")
        optional = opt_raw in _OPTIONAL_WORDS or "optional" in opt_raw or "restricted" in opt_raw \
            or "optional" in str(kind_raw or "").lower() or "restricted" in str(kind_raw or "").lower()
        out.append({"row": n, "date": day.isoformat(), "name": name[:120], "kind": clean_kind(kind_raw),
                    "optional": bool(optional), "locations": clean_locations(cell("locations")),
                    "note": (str(cell("note") or "").strip()[:255] or None)})
        if len(out) >= MAX_IMPORT_ROWS:
            break
    return out, problems


def read_sheet(filename: str, data: bytes) -> list[list]:
    """Rows of the first sheet of an .xlsx, or of a .csv."""
    name = (filename or "").lower()
    if name.endswith(".csv") or name.endswith(".txt"):
        text = data.decode("utf-8-sig", errors="replace")
        return [row for row in csv.reader(io.StringIO(text))]
    if name.endswith(".xlsx") or name.endswith(".xlsm"):
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        ws = wb.worksheets[0]
        return [list(r) for r in ws.iter_rows(values_only=True)]
    raise HTTPException(status_code=400, detail="Upload an Excel (.xlsx) or CSV file.")


def standard_days(year: int) -> list[dict]:
    """India's fixed-date national days — the quick start HR can add in one click."""
    return [
        {"date": date(year, 1, 26).isoformat(), "name": "Republic Day", "kind": "National"},
        {"date": date(year, 5, 1).isoformat(), "name": "Maharashtra Day / Labour Day", "kind": "Regional"},
        {"date": date(year, 8, 15).isoformat(), "name": "Independence Day", "kind": "National"},
        {"date": date(year, 10, 2).isoformat(), "name": "Gandhi Jayanti", "kind": "National"},
        {"date": date(year, 12, 25).isoformat(), "name": "Christmas", "kind": "Festival"},
    ]


# ------------------------------------------------------------------ database

def serialize(h: CompanyHoliday, today: date | None = None, office: str | None = None) -> dict:
    today = today or date.today()
    d = h.holiday_date
    return {
        "id": h.id, "date": d.isoformat(), "year": h.year, "name": h.name, "kind": h.kind or "National",
        "optional": bool(h.optional), "locations": clean_locations(h.locations), "note": h.note,
        "weekday": d.strftime("%A"), "past": d < today, "days_away": (d - today).days,
        "long_weekend": d.weekday() in (0, 4),            # a Monday or a Friday
        "mine": applies_to(h.locations, office) if office is not None else True,
        "updated_by": h.updated_by_name or h.created_by_name,
    }


def holidays_for(db: Session, start: date, end: date, office: str | None = None, *,
                 mandatory_only: bool = False) -> list[CompanyHoliday]:
    try:
        with db.begin_nested():
            rows = db.execute(select(CompanyHoliday).where(
                CompanyHoliday.is_active.is_(True), CompanyHoliday.holiday_date >= start,
                CompanyHoliday.holiday_date <= end).order_by(CompanyHoliday.holiday_date)).scalars().all()
    except Exception:  # noqa: BLE001  (a database before 0178)
        return []
    out = []
    for h in rows:
        if mandatory_only and h.optional:
            continue
        if office is not None and not applies_to(h.locations, office):
            continue
        out.append(h)
    return out


def years(db: Session) -> list[dict]:
    from sqlalchemy import func
    try:
        with db.begin_nested():
            rows = db.execute(select(CompanyHoliday.year, func.count()).where(CompanyHoliday.is_active.is_(True))
                              .group_by(CompanyHoliday.year).order_by(CompanyHoliday.year)).all()
    except Exception:  # noqa: BLE001
        return []
    return [{"year": int(y), "count": int(c)} for y, c in rows]


def offices(db: Session) -> list[str]:
    """Every office city on record: employees' based locations + holiday locations."""
    from models import Employee
    names: list[str] = []
    try:
        with db.begin_nested():
            for (v,) in db.execute(select(Employee.based_location).where(
                    Employee.is_active.is_(True), Employee.based_location.isnot(None)).distinct()).all():
                names += clean_locations(v)
            for (v,) in db.execute(select(CompanyHoliday.locations)).all():
                names += clean_locations(v)
    except Exception:  # noqa: BLE001
        pass
    seen: dict[str, str] = {}
    for n in names:
        seen.setdefault(n.lower(), n)
    return sorted(seen.values(), key=str.lower)


def get_doc(db: Session, year: int) -> dict | None:
    row = db.get(AppSetting, DOC_KEY.format(year=year))
    if row is None or not row.value:
        return None
    try:
        doc = json.loads(row.value)
    except ValueError:
        return None
    return doc if isinstance(doc, dict) and doc.get("url") else None


def set_doc(db: Session, year: int, url: str, name: str, by: str) -> dict:
    doc = {"url": url, "name": (name or "Holiday calendar")[:80], "by": (by or "")[:40],
           "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M")}
    text = json.dumps(doc, separators=(",", ":"))
    if len(text) > 255:
        doc["name"] = doc["name"][:30]
        text = json.dumps(doc, separators=(",", ":"))[:255]
    key = DOC_KEY.format(year=year)
    row = db.get(AppSetting, key)
    if row is None:
        db.add(AppSetting(key=key, value=text, description=f"Holiday calendar file {year}"))
    else:
        row.value = text
    return doc


def clear_doc(db: Session, year: int) -> bool:
    row = db.get(AppSetting, DOC_KEY.format(year=year))
    if row is None:
        return False
    db.delete(row)
    return True


def holiday_problem(day: date | None, name: str) -> str | None:
    if day is None:
        return "Pick the date."
    if not (name or "").strip():
        return "Type the holiday's name."
    if not 2000 <= day.year <= 2100:
        return "That date looks wrong."
    return None


def find_same(db: Session, day: date, name: str, exclude_id: int | None = None) -> CompanyHoliday | None:
    for h in db.execute(select(CompanyHoliday).where(CompanyHoliday.holiday_date == day)).scalars():
        if h.id != exclude_id and h.name.strip().lower() == name.strip().lower():
            return h
    return None


def save(db: Session, h: CompanyHoliday | None, *, day: date, name: str, kind: str, optional: bool,
         locations, note: str | None, by: str) -> CompanyHoliday:
    problem = holiday_problem(day, name)
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    name = re.sub(r"\s+", " ", name).strip()[:120]
    other = find_same(db, day, name, exclude_id=h.id if h else None)
    if other is not None:
        if other.is_active:
            raise HTTPException(status_code=409, detail=f"“{name}” on {day:%d %b %Y} is already on the calendar.")
        db.delete(other)                                   # an old removed copy — replace it
        db.flush()
    if h is None:
        h = CompanyHoliday(created_by_name=by)
        db.add(h)
    h.holiday_date, h.year, h.name = day, day.year, name
    h.kind = kind if kind in KINDS else "National"
    h.optional = bool(optional)
    h.locations = clean_locations(locations) or None
    h.note = (note or "").strip()[:255] or None
    h.is_active = True
    h.updated_by_name = by
    h.updated_at = datetime.now(timezone.utc)
    return h


def import_items(db: Session, items: list[dict], *, year: int | None, replace: bool, by: str,
                 dry_run: bool) -> dict:
    """Add the file's holidays. Same date + name → its type / optional / offices / note are
    updated; with `replace`, the year's holidays not in the file are removed."""
    created, updated, same = [], [], []
    keep_ids: set[int] = set()
    for it in items:
        day = date.fromisoformat(it["date"])
        hit = find_same(db, day, it["name"])
        if hit is not None and hit.is_active:
            keep_ids.add(hit.id)
            changed = (hit.kind != it["kind"] or bool(hit.optional) != it["optional"]
                       or clean_locations(hit.locations) != it["locations"] or (hit.note or None) != it.get("note"))
            if changed:
                updated.append(it)
                if not dry_run:
                    save(db, hit, day=day, name=hit.name, kind=it["kind"], optional=it["optional"],
                         locations=it["locations"], note=it.get("note"), by=by)
            else:
                same.append(it)
        else:
            created.append(it)
            if not dry_run:
                h = save(db, None, day=day, name=it["name"], kind=it["kind"], optional=it["optional"],
                         locations=it["locations"], note=it.get("note"), by=by)
                db.flush()
                keep_ids.add(h.id)
    removed: list[dict] = []
    if replace:
        file_years = {date.fromisoformat(i["date"]).year for i in items}
        if year is not None:
            file_years = {year}
        for y in file_years:
            for h in db.execute(select(CompanyHoliday).where(CompanyHoliday.year == y,
                                                             CompanyHoliday.is_active.is_(True))).scalars():
                if h.id not in keep_ids and not any(
                        i["date"] == h.holiday_date.isoformat() and i["name"].lower() == h.name.lower() for i in items):
                    removed.append({"date": h.holiday_date.isoformat(), "name": h.name})
                    if not dry_run:
                        db.delete(h)
    return {"created": created, "updated": updated, "unchanged": same, "removed": removed}
