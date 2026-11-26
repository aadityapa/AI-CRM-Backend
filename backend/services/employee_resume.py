"""One company resume format for every employee (23 Nov 2026).

User ask: "we set one resume template; they just update the fields and the
resume is created automatically; use this format for all employees; the file
name is the person's name". The format is the one HR shared
("Abhishek Singh.docx"): A4, 1" margins, Calibri —

    Name (18 pt bold, #1F4E79)  ↵ Headline (14 pt)
    email  |  phone | location (10.5 pt)
    ───────────────────────────────── (grey rule)
    PROFESSIONAL SUMMARY   (18 pt bold #1F4E79) — text indented ½", justified
    TECHNICAL SKILLS       — "Label: items" lines, the label bold
    PROFESSIONAL EXPERIENCE— "Role | focus" 12 pt bold, then bullets
    PROJECT DETAILS        — "Project N: title (duration)" 12 pt, then bullets
    EDUCATION              — institute (bold), "Degree    Score"
    CERTIFICATIONS         — only when filled (optional extra)

The resume is DATA (`employee_resumes.data`); the Word and PDF files are drawn
from it on every download, so a fix to the format reaches every resume at once.

Data shape (every key optional; `clean_resume` is the one validator):

    {name, headline, email, phone, location, summary,
     skills:        [{label, items}],
     experience:    [{title, company, period, bullets: [str]}],
     projects:      [{title, duration, bullets: [str]}],
     education:     [{institute, degree, score, year}],
     certifications:[str]}

Everything but `load` / `save` / `prefill` is PURE.
"""
from __future__ import annotations

import io
import re
from datetime import date, datetime, timezone

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

BLUE_HEX = "1F4E79"
MAX_VERSIONS = 30
LIMITS = {"skills": 20, "experience": 15, "projects": 20, "education": 8, "certifications": 20, "bullets": 20}
TEXT_MAX = {"name": 120, "headline": 160, "email": 160, "phone": 40, "location": 120, "summary": 3000}
SUMMARY_MIN = 120          # characters before the summary counts as written

SECTIONS = ("summary", "skills", "experience", "projects", "education")


# ------------------------------------------------------------------ data

def _s(v, n: int = 400) -> str:
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(v or "")).strip()[:n]


def _lines(raw, n: int = 600) -> list[str]:
    if isinstance(raw, str):
        raw = raw.splitlines()
    out = []
    for b in raw or []:
        t = re.sub(r"^\s*(?:[-*•·▪]|\d+[.)])\s*", "", _s(b, n))
        if t:
            out.append(t)
    return out[:LIMITS["bullets"]]


def clean_resume(data: dict | None) -> dict:
    """The one shape a resume is stored in; unknown keys dropped, blanks removed. PURE."""
    d = data if isinstance(data, dict) else {}
    out = {k: _s(d.get(k), n) for k, n in TEXT_MAX.items()}
    out["skills"] = [
        {"label": _s(r.get("label"), 80), "items": _s(r.get("items"), 400)}
        for r in (d.get("skills") or []) if isinstance(r, dict) and (_s(r.get("label")) or _s(r.get("items")))
    ][:LIMITS["skills"]]
    out["experience"] = [
        {"title": _s(r.get("title"), 200), "company": _s(r.get("company"), 160),
         "period": _s(r.get("period"), 80), "bullets": _lines(r.get("bullets"))}
        for r in (d.get("experience") or []) if isinstance(r, dict)
        and (_s(r.get("title")) or _s(r.get("company")) or _lines(r.get("bullets")))
    ][:LIMITS["experience"]]
    out["projects"] = [
        {"title": _s(r.get("title"), 200), "duration": _s(r.get("duration"), 80), "bullets": _lines(r.get("bullets"))}
        for r in (d.get("projects") or []) if isinstance(r, dict) and (_s(r.get("title")) or _lines(r.get("bullets")))
    ][:LIMITS["projects"]]
    out["education"] = [
        {"institute": _s(r.get("institute"), 200), "degree": _s(r.get("degree"), 160),
         "score": _s(r.get("score"), 60), "year": _s(r.get("year"), 20)}
        for r in (d.get("education") or []) if isinstance(r, dict) and (_s(r.get("institute")) or _s(r.get("degree")))
    ][:LIMITS["education"]]
    out["certifications"] = [c for c in (_s(x, 200) for x in (d.get("certifications") or [])) if c][:LIMITS["certifications"]]
    return out


def completeness(data: dict) -> dict:
    """{percent, done, total, missing: [words]} — what a client-ready resume needs. PURE."""
    d = clean_resume(data)
    checks = [
        ("Name", bool(d["name"])),
        ("Headline (your role)", bool(d["headline"])),
        ("Email and phone", bool(d["email"] and d["phone"])),
        ("Location", bool(d["location"])),
        (f"Professional summary ({SUMMARY_MIN}+ characters)", len(d["summary"]) >= SUMMARY_MIN),
        ("Technical skills", any(r["items"] for r in d["skills"])),
        ("Experience or a project with 2+ points",
         any(len(r["bullets"]) >= 2 for r in d["experience"] + d["projects"])),
        ("Education", bool(d["education"])),
    ]
    done = sum(1 for _, ok in checks if ok)
    return {"percent": round(done * 100 / len(checks)), "done": done, "total": len(checks),
            "missing": [label for label, ok in checks if not ok]}


def file_stem(name: str | None) -> str:
    """"Abhishek Singh" → "Abhishek Singh" (characters a file name cannot hold removed). PURE."""
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", str(name or "")).strip()
    stem = re.sub(r"\s+", " ", stem)[:120]
    return stem or "Resume"


def _years(start: date | None, end: date | None, today: date) -> str:
    if not start:
        return ""
    months = max(0, ((end or today).year - start.year) * 12 + (end or today).month - start.month)
    if months < 12:
        span = f"{max(months, 1)} month{'s' if months != 1 else ''}"
    else:
        yrs = round(months / 12, 1)
        span = f"{yrs:g} year{'s' if yrs != 1 else ''}"
    return f"{span} - current" if end is None or end >= today else span


def prefill_from_records(emp, *, designation: str | None, education: list, experience: list,
                         projects: list, today: date | None = None) -> dict:
    """A first draft from what HR already keeps — the person only adds the
    words (summary, bullets). Customer names are never written in. PURE."""
    today = today or date.today()
    name = " ".join(x for x in (emp.first_name, emp.last_name) if x)
    addr = emp.present_address if isinstance(getattr(emp, "present_address", None), dict) else {}
    location = emp.work_location or ", ".join(x for x in (addr.get("city"), addr.get("country") or "India") if x)
    skills = [s for s in (emp.skills or []) if isinstance(s, str) and s.strip()]
    return clean_resume({
        "name": name,
        "headline": emp.role_title or designation or "",
        "email": emp.personal_email or emp.email,
        "phone": emp.phone,
        "location": location if (emp.work_location or addr.get("city")) else "",
        "skills": [{"label": "Skills", "items": ", ".join(skills)}] if skills else [],
        "experience": [
            {"title": x.job_title or "", "company": x.company_name,
             "period": " – ".join(p for p in (
                 x.date_of_joining.strftime("%b %Y") if x.date_of_joining else "",
                 "Present" if x.currently_working else (x.date_of_relieving.strftime("%b %Y") if x.date_of_relieving else ""),
             ) if p), "bullets": []}
            for x in experience
        ],
        "projects": [{"title": p["title"], "duration": _years(p.get("start"), p.get("end"), today), "bullets": []}
                     for p in projects if p.get("title")],
        "education": [{"institute": e.university or "", "degree": " ".join(x for x in (e.course, e.branch_specialization) if x),
                       "score": "", "year": str(e.end_date.year) if e.end_date else ""} for e in education],
    })


# ------------------------------------------------------------------ store

def load(db: Session, emp) -> dict:
    """{data, completeness, saved, updated_at, updated_by_name, versions} —
    a person with no resume yet gets the draft from their records."""
    from models import EmployeeResume, EmployeeResumeVersion

    row = db.execute(select(EmployeeResume).where(EmployeeResume.employee_id == emp.id)).scalar_one_or_none()
    data = clean_resume(row.data) if row else prefill(db, emp)
    versions = db.execute(
        select(EmployeeResumeVersion.id, EmployeeResumeVersion.saved_at, EmployeeResumeVersion.saved_by_name,
               EmployeeResumeVersion.note)
        .where(EmployeeResumeVersion.employee_id == emp.id)
        .order_by(EmployeeResumeVersion.saved_at.desc(), EmployeeResumeVersion.id.desc()).limit(10)
    ).all()
    return {
        "data": data, "completeness": completeness(data), "saved": row is not None,
        "updated_at": row.updated_at.isoformat() if row and row.updated_at else None,
        "updated_by_name": row.updated_by_name if row else None,
        "file_name": file_stem(data.get("name") or _emp_name(emp)),
        "versions": [{"id": v[0], "saved_at": v[1].isoformat() if v[1] else None, "by": v[2], "note": v[3]}
                     for v in versions],
    }


def _emp_name(emp) -> str:
    return " ".join(x for x in (emp.first_name, emp.last_name) if x)


def prefill(db: Session, emp) -> dict:
    from models import (Designation, EmployeeEducation, EmployeeExperienceDetail, Project, ProjectEmployee)

    desig = db.get(Designation, emp.designation_id) if emp.designation_id else None
    designation = desig.name if desig else None
    education = db.execute(select(EmployeeEducation).where(EmployeeEducation.employee_id == emp.id)
                           .order_by(EmployeeEducation.end_date.desc().nullslast())).scalars().all()
    experience = db.execute(select(EmployeeExperienceDetail).where(EmployeeExperienceDetail.employee_id == emp.id)
                            .order_by(EmployeeExperienceDetail.date_of_joining.desc().nullslast())).scalars().all()
    rows = db.execute(select(Project.name, ProjectEmployee.onboarding_date, ProjectEmployee.exit_date)
                      .join(Project, Project.id == ProjectEmployee.project_id)
                      .where(ProjectEmployee.employee_id == emp.id)
                      .order_by(ProjectEmployee.onboarding_date.desc().nullslast())).all()
    projects = [{"title": n, "start": s, "end": e} for n, s, e in rows]
    return prefill_from_records(emp, designation=designation, education=list(education),
                                experience=list(experience), projects=projects)


def save(db: Session, emp, data: dict, user, note: str | None = None) -> dict:
    """Store the resume and keep a version (newest `MAX_VERSIONS`). Caller commits."""
    from models import EmployeeResume, EmployeeResumeVersion

    clean = clean_resume(data)
    if not clean["name"]:
        raise HTTPException(status_code=400, detail="The resume needs the person's name")
    now = datetime.now(timezone.utc)
    by = getattr(user, "full_name", None) or getattr(user, "username", None)
    row = db.execute(select(EmployeeResume).where(EmployeeResume.employee_id == emp.id)).scalar_one_or_none()
    if row is None:
        row = EmployeeResume(employee_id=emp.id, data=clean, updated_by=getattr(user, "id", None),
                             updated_by_name=by, created_at=now, updated_at=now)
        db.add(row)
    else:
        row.data = clean
        row.updated_by, row.updated_by_name, row.updated_at = getattr(user, "id", None), by, now
    db.add(EmployeeResumeVersion(employee_id=emp.id, data=clean, note=_s(note, 300) or None,
                                 saved_by=getattr(user, "id", None), saved_by_name=by, saved_at=now))
    db.flush()
    old = db.execute(select(EmployeeResumeVersion.id).where(EmployeeResumeVersion.employee_id == emp.id)
                     .order_by(EmployeeResumeVersion.saved_at.desc(), EmployeeResumeVersion.id.desc())
                     .offset(MAX_VERSIONS)).scalars().all()
    for vid in old:
        db.delete(db.get(EmployeeResumeVersion, vid))
    return clean


# ------------------------------------------------------------------ Word

def render_docx(data: dict) -> bytes:
    """The company format as a .docx (python-docx)."""
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Inches, Pt, RGBColor

    d = clean_resume(data)
    blue = RGBColor.from_string(BLUE_HEX)
    doc = Document()
    sec = doc.sections[0]
    sec.page_width, sec.page_height = Inches(8.27), Inches(11.69)
    for side in ("left_margin", "right_margin", "top_margin", "bottom_margin"):
        setattr(sec, side, Inches(1))
    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.element.rPr.rFonts.set(qn("w:eastAsia"), "Calibri")
    normal.font.size = Pt(10.5)

    def para(space_after=5, indent=None, justify=False, keep=False):
        p = doc.add_paragraph()
        pf = p.paragraph_format
        pf.space_before, pf.space_after = Pt(0), Pt(space_after)
        if indent is not None:
            pf.left_indent = Inches(indent)
        if justify:
            p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
        if keep:
            pf.keep_with_next = True
        return p

    def run(p, text, size=10.5, bold=False, color=None):
        r = p.add_run(text)
        r.font.size, r.font.bold = Pt(size), bold
        if color is not None:
            r.font.color.rgb = color
        return r

    def rule(p):
        ppr = p._p.get_or_add_pPr()
        bdr = OxmlElement("w:pBdr")
        bottom = OxmlElement("w:bottom")
        for k, v in (("w:val", "single"), ("w:sz", "8"), ("w:space", "4"), ("w:color", "A0A0A0")):
            bottom.set(qn(k), v)
        bdr.append(bottom)
        ppr.append(bdr)

    def heading(text):
        p = para(space_after=6, keep=True)
        p.paragraph_format.space_before = Pt(14)
        run(p, text, size=18, bold=True, color=blue)

    def bullet(text, indent=0.75):
        p = doc.add_paragraph(style="List Bullet")
        pf = p.paragraph_format
        pf.left_indent, pf.first_line_indent = Inches(indent), Inches(-0.25)
        pf.space_after = Pt(2)
        p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
        run(p, text)

    p = para(space_after=2)
    run(p, d["name"], size=18, bold=True, color=blue)
    if d["headline"]:
        p = para(space_after=4)
        run(p, d["headline"], size=14)
    contact = "  |  ".join(x for x in (d["email"], d["phone"], d["location"]) if x)
    p = para(space_after=10)
    run(p, contact)
    rule(p)

    if d["summary"]:
        heading("PROFESSIONAL SUMMARY")
        p = para(indent=0.5, justify=True, space_after=2)
        p.paragraph_format.line_spacing = 1.15
        run(p, d["summary"])
    if d["skills"]:
        heading("TECHNICAL SKILLS")
        for s in d["skills"]:
            p = para(indent=0.5, space_after=5)
            if s["label"]:
                run(p, f"{s['label']}: ", bold=True)
            run(p, s["items"])
    if d["experience"]:
        heading("PROFESSIONAL EXPERIENCE")
        for x in d["experience"]:
            p = para(indent=0.25, space_after=3, keep=True)
            run(p, x["title"] or x["company"], size=12, bold=True)
            sub = " · ".join(v for v in ((x["company"] if x["title"] else ""), x["period"]) if v)
            if sub:
                p = para(indent=0.25, space_after=3, keep=True)
                run(p, sub, size=10.5, color=RGBColor(0x59, 0x59, 0x59))
            for b in x["bullets"]:
                bullet(b)
    if d["projects"]:
        heading("PROJECT DETAILS")
        for i, x in enumerate(d["projects"], 1):
            p = para(indent=0.25, space_after=3, keep=True)
            p.paragraph_format.space_before = Pt(4)
            run(p, f"Project {i}: {x['title']}", size=12, bold=True)
            if x["duration"]:
                run(p, f" ({x['duration']})", size=12)
            for b in x["bullets"]:
                bullet(b)
    if d["education"]:
        heading("EDUCATION")
        for e in d["education"]:
            if e["institute"]:
                p = para(indent=0.5, space_after=2)
                run(p, e["institute"], bold=True)
            line = "\t\t\t\t".join(x for x in (
                " ".join(v for v in (e["degree"], f"({e['year']})" if e["year"] else "") if v), e["score"]) if x)
            if line:
                p = para(indent=0.5, space_after=6)
                run(p, line)
    if d["certifications"]:
        heading("CERTIFICATIONS")
        for c in d["certifications"]:
            bullet(c, indent=0.75)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


# ------------------------------------------------------------------ PDF

def render_pdf(data: dict) -> bytes:
    """The same format as a PDF (reportlab — no Word / LibreOffice needed)."""
    from xml.sax.saxutils import escape

    from reportlab.lib import colors
    from reportlab.lib.enums import TA_JUSTIFY
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import inch
    from reportlab.platypus import (CondPageBreak, HRFlowable, KeepTogether, Paragraph,
                                    SimpleDocTemplate, Spacer)

    d = clean_resume(data)
    blue = colors.HexColor("#" + BLUE_HEX)
    base = "Helvetica"
    st = {
        "name": ParagraphStyle("n", fontName=base + "-Bold", fontSize=18, leading=22, textColor=blue),
        "head": ParagraphStyle("h", fontName=base, fontSize=13, leading=17, spaceAfter=4),
        "contact": ParagraphStyle("c", fontName=base, fontSize=9.5, leading=13),
        "sec": ParagraphStyle("s", fontName=base + "-Bold", fontSize=15, leading=19, textColor=blue,
                              spaceBefore=12, spaceAfter=6),
        "body": ParagraphStyle("b", fontName=base, fontSize=9.5, leading=13.5, leftIndent=0.5 * inch,
                               alignment=TA_JUSTIFY, spaceAfter=4),
        "role": ParagraphStyle("r", fontName=base + "-Bold", fontSize=11, leading=14, leftIndent=0.25 * inch,
                               spaceBefore=4, spaceAfter=2),
        "sub": ParagraphStyle("u", fontName=base, fontSize=9.5, leading=12, leftIndent=0.25 * inch,
                              textColor=colors.HexColor("#595959"), spaceAfter=2),
        "bullet": ParagraphStyle("l", fontName=base, fontSize=9.5, leading=13, alignment=TA_JUSTIFY,
                                 leftIndent=0.75 * inch, bulletIndent=0.55 * inch, bulletFontSize=9.5,
                                 spaceAfter=1.5),
    }
    e = lambda t: escape(t or "")  # noqa: E731

    def bullets(items):
        return [Paragraph(e(b), st["bullet"], bulletText="•") for b in items]

    story = [Paragraph(e(d["name"]), st["name"])]
    if d["headline"]:
        story.append(Paragraph(e(d["headline"]), st["head"]))
    story.append(Paragraph(e("  |  ".join(x for x in (d["email"], d["phone"], d["location"]) if x)), st["contact"]))
    story += [Spacer(1, 6), HRFlowable(width="100%", thickness=1, color=colors.HexColor("#A0A0A0"))]

    def section(title):
        story.append(CondPageBreak(1.2 * inch))
        story.append(Paragraph(title, st["sec"]))

    if d["summary"]:
        section("PROFESSIONAL SUMMARY")
        story.append(Paragraph(e(d["summary"]), st["body"]))
    if d["skills"]:
        section("TECHNICAL SKILLS")
        for s in d["skills"]:
            label = f"<b>{e(s['label'])}:</b> " if s["label"] else ""
            story.append(Paragraph(label + e(s["items"]), st["body"]))
    if d["experience"]:
        section("PROFESSIONAL EXPERIENCE")
        for x in d["experience"]:
            block = [Paragraph(e(x["title"] or x["company"]), st["role"])]
            sub = " · ".join(v for v in ((x["company"] if x["title"] else ""), x["period"]) if v)
            if sub:
                block.append(Paragraph(e(sub), st["sub"]))
            block += bullets(x["bullets"])
            story.append(KeepTogether(block[:3]))
            story += block[3:]
    if d["projects"]:
        section("PROJECT DETAILS")
        for i, x in enumerate(d["projects"], 1):
            title = f"Project {i}: {e(x['title'])}" + (f" <font name='{base}'>({e(x['duration'])})</font>" if x["duration"] else "")
            head = [Paragraph(title, st["role"])] + bullets(x["bullets"])
            story.append(KeepTogether(head[:2]))
            story += head[2:]
    if d["education"]:
        section("EDUCATION")
        for ed in d["education"]:
            if ed["institute"]:
                story.append(Paragraph(f"<b>{e(ed['institute'])}</b>", st["body"]))
            line = "&nbsp;" * 12
            line = line.join(x for x in (
                e(" ".join(v for v in (ed["degree"], f"({ed['year']})" if ed["year"] else "") if v)),
                e(ed["score"])) if x)
            if line:
                story.append(Paragraph(line, st["body"]))
    if d["certifications"]:
        section("CERTIFICATIONS")
        story += bullets(d["certifications"])

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=inch, rightMargin=inch, topMargin=inch,
                            bottomMargin=inch, title=d["name"] or "Resume", author="Karnex")
    doc.build(story)
    return buf.getvalue()
