"""Bench & Deployed insights (25 Nov 2026).

* **Bench cost** — what the bench costs a day: Σ annual CTC ÷ 365 of everyone in
  the bench pool (`bench_desk.people`, the Bench tab's own rule), and what each
  person's current bench spell has cost so far. People with no CTC are counted,
  never treated as free.
* **Bench 30+ days** — listed here and escalated to RMG / GM once a week
  (`run_bench_escalation`, deduped per ISO week).
* **Upcoming roll-offs** — deployed people whose planned release is within the next
  `ROLLOFF_DAYS`, each matched to open positions (`position_match`), so they are
  placed before they reach the bench.
* **Skill gap** — the skills open positions ask for (open heads, mandatory first)
  against the bench people who hold them; what to train next.
* **Share resume with Sales** — `share_resume`: the company-format resume as a
  signed link (no login needed to download, valid `SHARE_TTL_DAYS`) sent to Sales /
  Sales Head / Sales Manager (bell + email), optionally for one position.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import time
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from models import Employee

log = logging.getLogger("karnex.bench.insights")

ESCALATE_DAYS = 30
ROLLOFF_DAYS = 60
SHARE_TTL_DAYS = 14
SALES_ROLES = ("Sales", "Sales_Head", "Sales Manager")


def per_day(ctc) -> float | None:
    """PURE: annual CTC (rupees) → cost a day."""
    if ctc is None:
        return None
    try:
        v = float(ctc)
    except (TypeError, ValueError):
        return None
    return round(v / 365, 2) if v > 0 else None


def insights(db: Session, *, rolloff_days: int = ROLLOFF_DAYS, today: date | None = None) -> dict:
    from services import bench_desk
    from services.position_match import best_positions, open_positions
    from services.talent_pool import skill_matches, synonym_map

    today = today or bench_desk.today_ist()
    bench = bench_desk.people(db, "bench", today=today)["rows"]
    deployed = bench_desk.people(db, "deployed", today=today)["rows"]
    ids = [r["id"] for r in bench]
    ctc = dict(db.execute(select(Employee.id, Employee.current_ctc).where(Employee.id.in_(ids))).all()) if ids else {}
    people, total_day, so_far, no_ctc = [], 0.0, 0.0, 0
    for r in bench:
        d = per_day(ctc.get(r["id"]))
        if d is None:
            no_ctc += 1
        else:
            total_day += d
            so_far += d * (r["bench_days"] or 0)
        people.append({"id": r["id"], "name": r["name"], "employee_code": r["employee_code"],
                       "designation": r["designation"], "skills": r["skills"], "bench_days": r["bench_days"],
                       "bench_since": r["bench_since"], "per_day": d,
                       "spell_cost": round(d * (r["bench_days"] or 0), 2) if d is not None else None,
                       "training": r.get("training"), "experience_years": r.get("experience_years")})
    people.sort(key=lambda p: -(p["bench_days"] or 0))
    over = [p for p in people if (p["bench_days"] or 0) > ESCALATE_DAYS]

    positions = open_positions(db)
    syn = synonym_map(db)
    horizon = (today + timedelta(days=max(1, min(int(rolloff_days or ROLLOFF_DAYS), 180)))).isoformat()
    rolloffs = []
    for r in deployed:
        rel = sorted(c["release_date"] for c in r["current"] if c.get("release_date"))
        if not rel or rel[0] > horizon:
            continue
        cur = next(c for c in r["current"] if c.get("release_date") == rel[0])
        rolloffs.append({"id": r["id"], "name": r["name"], "employee_code": r["employee_code"],
                         "designation": r["designation"], "skills": r["skills"], "release_date": rel[0],
                         "days_left": (date.fromisoformat(rel[0]) - today).days,
                         "project": cur.get("project"), "customer": cur.get("customer"),
                         "positions": best_positions(r["skills"], positions, experience=r.get("experience_years"),
                                                     synonyms=syn, top=3)})
    rolloffs.sort(key=lambda x: x["release_date"])

    demand: dict[str, dict] = {}
    for p in positions:
        for s in p["skills"]:
            k = s["name"].lower()
            d = demand.setdefault(k, {"skill": s["name"], "positions": 0, "open_heads": 0, "must": 0,
                                      "position_titles": []})
            d["positions"] += 1
            d["open_heads"] += p["open"]
            d["must"] += 1 if s["must"] else 0
            if len(d["position_titles"]) < 4:
                d["position_titles"].append(f"{p['title']} ({p['opp_id']})")
    gaps = []
    for d in demand.values():
        holders = [b for b in people if any(skill_matches(d["skill"], n, syn) for n in b["skills"])]
        gaps.append({**d, "bench_holders": len(holders), "holder_names": [h["name"] for h in holders[:5]],
                     "gap": max(d["open_heads"] - len(holders), 0)})
    gaps.sort(key=lambda g: (-g["gap"], -g["must"], -g["open_heads"]))
    return {
        "today": today.isoformat(),
        "cost": {"per_day": round(total_day, 2), "per_month": round(total_day * 30, 2),
                 "spells_so_far": round(so_far, 2), "people": len(people), "no_ctc": no_ctc,
                 "over_30": len(over), "over_30_per_day": round(sum(p["per_day"] or 0 for p in over), 2)},
        "bench": people, "over_30": over, "rolloffs": rolloffs, "rolloff_days": rolloff_days,
        "skill_gap": gaps[:30], "open_positions": len(positions),
    }


def run_bench_escalation(db: Session, today: date | None = None) -> dict:
    """Weekly: tell RMG and every screener (GM) who has been on the bench 30+ days."""
    from services import bench_desk
    from services.notify import notify_roles
    today = today or bench_desk.today_ist()
    bench = bench_desk.people(db, "bench", today=today)["rows"]
    over = sorted([r for r in bench if (r["bench_days"] or 0) > ESCALATE_DAYS], key=lambda r: -(r["bench_days"] or 0))
    if not over:
        return {"over_30": 0, "told": 0}
    try:
        from services.action_permissions import user_ids_who_may
        extra = user_ids_who_may(db, "profile.rmg_screening")
    except Exception:  # noqa: BLE001
        extra = set()
    week = today.isocalendar()
    rows = [(r["name"], f"{r['bench_days']} days · {', '.join(r['skills'][:4]) or 'no skills on record'}")
            for r in over[:20]]
    told = notify_roles(db, ["RMG"], f"{len(over)} people on the bench for more than {ESCALATE_DAYS} days",
                        "Place them, start a training plan, or move them to a group.",
                        "/admin/?view=crm&p=bench&tab=insights", event="bench.escalation", rows=rows,
                        dedupe_prefix=f"bench_escalation:{week[0]}w{week[1]}", user_ids=extra)
    db.commit()
    return {"over_30": len(over), "told": told}


# ------------------------------------------------------------------ share resume

def _secret() -> bytes:
    from auth_secret import auth_secret
    return auth_secret().encode("utf-8")


def sign(employee_id: int, exp: int) -> str:
    return hmac.new(_secret(), f"karnex-resume:{employee_id}:{exp}".encode(), hashlib.sha256).hexdigest()[:40]


def share_token(employee_id: int, *, now: float | None = None) -> str:
    exp = int((now or time.time()) + SHARE_TTL_DAYS * 86400)
    return f"{employee_id}.{exp}.{sign(employee_id, exp)}"


def verify_token(token: str, *, now: float | None = None) -> int | None:
    """The employee id of a valid, unexpired share token, else None."""
    try:
        eid, exp, sig = str(token).split(".")
        eid_i, exp_i = int(eid), int(exp)
    except (ValueError, TypeError):
        return None
    if exp_i < (now or time.time()):
        return None
    return eid_i if hmac.compare_digest(sign(eid_i, exp_i), sig) else None


def sales_people(db: Session) -> list[dict]:
    """Every login holding a Sales-family role, for the picker."""
    from services.notify import _user_ids_in_role
    from services.revenue_report import _user_names
    ids: set[int] = set()
    for role in SALES_ROLES:
        try:
            with db.begin_nested():
                ids |= set(_user_ids_in_role(db, role))
        except Exception:  # noqa: BLE001
            continue
    names = _user_names(db, ids)
    return sorted(({"id": i, "name": names.get(i, f"User #{i}")} for i in ids), key=lambda r: r["name"].lower())


def share_resume(db: Session, employee_id: int, user, *, user_ids: list[int] | None = None,
                 requirement_id: int | None = None, note: str | None = None, request=None) -> dict:
    from services import employee_resume as er
    from services.invite_links import resolve_invite_base
    from services.notify import notify_user
    emp = db.get(Employee, employee_id)
    if emp is None:
        raise HTTPException(status_code=404, detail="Employee not found")
    data = er.load(db, emp)["data"]
    pct = er.completeness(data)["percent"]
    base = resolve_invite_base(request) or ""
    token = share_token(emp.id)
    docx = f"{base}/api/public/resume/{token}.docx"
    pdf = f"{base}/api/public/resume/{token}.pdf"
    targets = [int(i) for i in user_ids or [] if i] or [p["id"] for p in sales_people(db)]
    targets = [t for t in dict.fromkeys(targets) if t != getattr(user, "id", None)]
    if not targets:
        raise HTTPException(status_code=400, detail="Nobody to send it to — pick a Sales person")
    title = ""
    if requirement_id:
        from models import Requirement
        req = db.get(Requirement, requirement_id)
        title = f" for {req.title} ({req.req_number})" if req else ""
    name = data.get("name") or " ".join(x for x in (emp.first_name, emp.last_name) if x)
    by = getattr(user, "full_name", None) or getattr(user, "username", None) or "RMG"
    msg = (f"{by} shared {name}'s resume{title}. "
           + (f"{note.strip()} " if note and note.strip() else "")
           + f"Word: {docx}  ·  PDF: {pdf}  (link valid {SHARE_TTL_DAYS} days)")
    sent = 0
    for uid in targets:
        try:
            with db.begin_nested():
                notify_user(db, uid, f"Resume to share with the customer: {name}{title}", msg, docx,
                            event="bench.resume_shared", dedupe_key=f"resume_share:{emp.id}:{uid}:{requirement_id or 0}:{date.today()}",
                            related_type="employee", related_id=emp.id)
            sent += 1
        except Exception:  # noqa: BLE001
            log.warning("resume share notice failed", exc_info=True)
    return {"sent": sent, "docx_url": docx, "pdf_url": pdf, "resume_percent": pct,
            "valid_days": SHARE_TTL_DAYS}
