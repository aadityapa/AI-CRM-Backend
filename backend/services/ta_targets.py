"""Targets for the TA team, set by RMG (24 Dec 2026).

User ask: "can RMG set target for TA … we need day wise, week wise, month wise".

* **Who.** RMG (and Admin / CEO) set them. RMG, GM, Admin and CEO see the whole
  team; a TA sees only their own.
* **What.** Profiles SENT TO RMG only (user rule, 24 Dec 2026: "RMG just want profile
  sent to RMG"). `TARGET_KEYS` is the one place to add another figure of Recruiter
  Productivity. A number per day, per week and / or per month; a blank one is worked
  out from the others (`target_for`): up by working days, down only while it is still
  at least 1 — "2 a month" is never turned into "0.1 a day".
* **For which months.** This month and the 11 after it, the same number for all or
  one per month; either up to a last month (then what they had before counts again)
  or until RMG changes it. Months that are over keep the target they had.
* **Counted by** `services.reports.productivity_events`, the report's own rule.
* **Working day** = Monday to Friday, less the company holidays of every office.
  A TA's own leave is not taken off.
* **Stored** in `user_table_preferences` (the TA's row, key ``ta_targets``): no
  new table. The generic table-preferences API refuses that key, so a TA cannot
  write their own.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from models.masters import UserTablePreference
from services import reports as rep
from services.ist import now_ist

logger = logging.getLogger("karnex.crm.ta_targets")

STORE_KEY = "ta_targets"
EVENT = "ta.targets_set"
VIEWS = ("day", "week", "month", "quarter", "year")
UNITS = ("day", "week", "month")
MAX_TARGET = 5000
#: How far ahead a target can be set, this month included.
MONTHS_AHEAD = 12
#: The figures that can have a target.
TARGET_KEYS = ("sent_for_screening",)
FIGURES = [{k: c[k] for k in ("key", "label", "hint")} for c in rep.PRODUCTIVITY_COLUMNS if c["key"] in TARGET_KEYS]
LABELS = {f["key"]: f["label"] for f in FIGURES}


# ------------------------------------------------------------------ days (PURE)

def month_start(d: date) -> date:
    return d.replace(day=1)


def next_month(d: date) -> date:
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1)


def month_key(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def month_end(d: date) -> date:
    return next_month(d) - timedelta(days=1)


def ahead(today: date, n: int = MONTHS_AHEAD) -> list[date]:
    """This month and the ones after it: the months a target can be set for."""
    out = [month_start(today)]
    while len(out) < n:
        out.append(next_month(out[-1]))
    return out


def range_label(a: date, b: date | None = None) -> str:
    """"Jan 2027" · "Jan – Jun 2027" · "Dec 2026 – Mar 2027"."""
    if b is None or b == a:
        return f"{a:%b %Y}"
    return f"{a:%b} – {b:%b %Y}" if a.year == b.year else f"{a:%b %Y} – {b:%b %Y}"


def span(view: str, day: date) -> tuple[date, date]:
    """First and last day of the period that holds ``day`` (Indian financial year)."""
    if view == "day":
        return day, day
    if view == "week":
        first = day - timedelta(days=day.weekday())
        return first, first + timedelta(days=6)
    if view == "month":
        return month_start(day), month_end(day)
    if view == "quarter":
        first = date(day.year, (day.month - 1) // 3 * 3 + 1, 1)
        return first, month_end(next_month(next_month(first)))
    first = date(day.year if day.month >= 4 else day.year - 1, 4, 1)
    return first, date(first.year + 1, 3, 31)


def months_in(a: date, b: date) -> list[date]:
    out, d = [], month_start(a)
    while d <= b:
        out.append(d)
        d = next_month(d)
    return out


def buckets(view: str, a: date, b: date) -> list[tuple[date, date, str]]:
    """The smaller periods inside one: a week by day, a month by week, longer by month."""
    if view == "day":
        return []
    if view == "week":
        return [(d, d, f"{d:%a} {d.day}") for d in (a + timedelta(days=i) for i in range(7))]
    if view == "month":
        out, d = [], a
        while d <= b:
            last = min(d + timedelta(days=6 - d.weekday()), b)
            out.append((d, last, f"{d.day}–{last.day} {d:%b}" if last != d else f"{d.day} {d:%b}"))
            d = last + timedelta(days=1)
        return out
    return [(m, month_end(m), f"{m:%b}") for m in months_in(a, b)]


def period_label(view: str, a: date, b: date) -> str:
    if view == "day":
        return f"{a:%A}, {a.day} {a:%b %Y}"
    if view == "week":
        return f"{a.day} {a:%b} – {b.day} {b:%b %Y}"
    if view == "month":
        return f"{a:%B %Y}"
    if view == "quarter":
        return f"{a:%b} – {b:%b %Y}"
    return f"FY {a.year}-{b.year % 100:02d}"


@dataclass(frozen=True)
class Calendar:
    holidays: frozenset

    def works(self, d: date) -> bool:
        return d.weekday() < 5 and d not in self.holidays

    def days(self, a: date, b: date) -> int:
        return sum(1 for i in range((b - a).days + 1) if self.works(a + timedelta(days=i))) if b >= a else 0


# ------------------------------------------------------------------ the target of a period (PURE)

def _round(x: float) -> int:
    return int(math.floor(x + 0.5))


def version_for(cfg: dict | None, d: date) -> dict | None:
    """The target set in force in the month of ``d``."""
    best = None
    for v in (cfg or {}).get("versions") or []:
        if v.get("from", "9999") <= month_key(d) and (best is None or v["from"] > best["from"]):
            best = v
    return best


def targets_in(cfg: dict | None, d: date) -> dict:
    return (version_for(cfg, d) or {}).get("targets") or {}


def _steps(versions: list[dict]) -> list[tuple[str, dict]]:
    """The versions that really change something, oldest first."""
    out, last = [], {}
    for v in sorted(versions, key=lambda v: v["from"]):
        if (v.get("targets") or {}) != last:
            last = v.get("targets") or {}
            out.append((v["from"], last))
    return out


def with_plan(cfg: dict | None, plan: list[tuple[date, dict]], until_changed: bool, stamp: dict) -> list[dict]:
    """The person's versions once ``plan`` (month by month, no gap) is set.

    Months before it are untouched. With an end, the month after it goes back to what
    was in force there; without one the last month's number carries on."""
    old = (cfg or {}).get("versions") or []
    first = month_key(plan[0][0])
    out = [v for v in old if v["from"] < first]
    now = targets_in({"versions": out}, plan[0][0])
    for m, targets in plan:
        if targets != now:
            out.append({"from": month_key(m), "targets": targets, **stamp})
            now = targets
    if not until_changed:
        after = next_month(plan[-1][0])
        back = version_for(cfg, after)
        if ((back or {}).get("targets") or {}) != now:
            out.append({**(back or {"targets": {}, **stamp}), "from": month_key(after)})
        out += [v for v in old if v["from"] > month_key(after)]
    return out


def month_target(t: dict | None, m: date, cal: Calendar) -> int | None:
    if not t:
        return None
    if t.get("month"):
        return int(t["month"])
    days = cal.days(m, month_end(m))
    if t.get("week"):
        return _round(t["week"] * days / 5)
    return int(t["day"]) * days if t.get("day") else None


def target_for(t: dict | None, view: str, a: date, b: date, cal: Calendar) -> int | None:
    """One figure's target for a day, a week, a month or a part of one.
    None = no target there (never 0: nothing to reach is not a target)."""
    if not t:
        return None
    if view == "month":
        return month_target(t, a, cal)
    days = cal.days(a, b)
    if not days:
        return None                                   # a weekend or a holiday
    if view == "day" and t.get("day"):
        return int(t["day"])
    if t.get("week") and view == "week":
        # A week cut by the month's edge carries its share; a holiday does not lower a weekly target.
        monday = a - timedelta(days=a.weekday())
        share = 1 if (b - a).days == 6 else days / max(cal.days(monday, monday + timedelta(days=6)), 1)
        got = t["week"] * share
    elif t.get("day"):
        got = t["day"] * days
    elif t.get("week"):
        got = t["week"] * days / 5
    else:
        m = month_start(b)
        got = t["month"] * days / max(cal.days(m, month_end(m)), 1)
    return _round(got) if got >= 1 else None


def progress(actual: int, target: int | None, a: date, b: date, today: date, cal: Calendar) -> dict:
    """How it stands. A running period is judged on the working days already OVER,
    so nobody is "behind" at 9 in the morning."""
    if target is None:
        return {"target": None, "actual": actual, "pct": None, "state": None, "to_go": None, "per_day": None}
    to_go = max(target - actual, 0)
    left = cal.days(max(a, today), b)
    if not to_go:
        state = "done"
    elif b < today:
        state = "missed"
    elif a > today:
        state = "ahead"
    else:
        expected = target * cal.days(a, today - timedelta(days=1)) / max(cal.days(a, b), 1)
        state = "on_track" if actual >= expected else "behind"
    return {"target": target, "actual": actual, "pct": round(actual / target * 100) if target else None, "state": state,
            "to_go": to_go, "per_day": math.ceil(to_go / left) if to_go and left > 1 and b >= today else None}


# ------------------------------------------------------------------ reading

def _calendar(db: Session, a: date, b: date) -> Calendar:
    from services.company_holidays import holidays_for
    a, b = month_start(a) - timedelta(days=7), month_end(b) + timedelta(days=7)
    return Calendar(frozenset(h.holiday_date for h in holidays_for(db, a, b, mandatory_only=True) if not h.locations))


def team(db: Session) -> dict[int, str]:
    """Active TA logins, test logins left out — the people who can have a target."""
    from services.requirement_assignments import ta_options
    return {o["id"]: o["name"] for o in ta_options(db)}


def _own_figures(cfg: dict | None) -> dict:
    """Only figures that can have a target today; anything else saved earlier is ignored."""
    return {"versions": [{**v, "targets": {k: t for k, t in (v.get("targets") or {}).items() if k in LABELS}}
                         for v in (cfg or {}).get("versions") or []]}


def _configs(db: Session, ids) -> dict[int, dict]:
    ids = list(ids)
    if not ids:
        return {}
    return {int(u): _own_figures(c) for u, c in db.execute(
        select(UserTablePreference.user_id, UserTablePreference.config)
        .where(UserTablePreference.table_key == STORE_KEY, UserTablePreference.user_id.in_(ids))).all()}


def _count(events, uid: int, a: date, b: date) -> dict:
    return rep.count_events(e for e in events if e[2] is not None and a <= e[2] <= b).get(uid, {})


def _person(events, cfg: dict | None, uid: int, view: str, a: date, b: date, today: date, cal: Calendar,
            with_buckets: bool = True) -> dict:
    """One TA in one period: every figure with its target, and the smaller periods inside."""
    events = [e for e in events if e[0] == uid]
    inner = buckets(view, a, b) if with_buckets else []
    inner_view = {"week": "day", "month": "week"}.get(view, "month")
    counted = [(x, y, _count(events, uid, x, y)) for x, y, _l in inner]
    whole = _count(events, uid, a, b)
    by_months: dict[tuple, dict] = {}

    def over(months):
        key = tuple(months)
        if key not in by_months:
            by_months[key] = rep.count_events(e for e in events if e[2] and month_start(e[2]) in months).get(uid, {})
        return by_months[key]
    figures = {}
    for f in FIGURES:
        k = f["key"]

        def entry(d):
            return targets_in(cfg, d).get(k)
        if view in ("quarter", "year"):
            # Only the months that had a target are measured: work done before the
            # target existed must not make it look reached.
            months = [m for m in months_in(a, b) if month_target(entry(m), m, cal)]
            target = sum(month_target(entry(m), m, cal) for m in months) if months else None
            actual = over(months).get(k, 0) if months else whole.get(k, 0)
            cell = progress(actual, target, months[0] if months else a, b, today, cal)
            cell["since"] = f"{months[0]:%b %Y}" if months and months[0] > a else None
        else:
            # The month that holds the period's last working day decides for a week.
            anchor = min(b, a + timedelta(days=4)) if view == "week" else a
            cell = progress(whole.get(k, 0), target_for(entry(anchor), view, a, b, cal), a, b, today, cal)
            cell["since"] = None
        cell["parts"] = [progress(c.get(k, 0), target_for(entry(min(y, x + timedelta(days=4))), inner_view, x, y, cal), x, y, today, cal)
                         for x, y, c in counted]
        figures[k] = cell
    return figures


def _plan(cfg: dict | None, today: date, cal: Calendar) -> list[dict]:
    """This month and the 11 after it: what is set, and what it makes for the month."""
    out = []
    for m in ahead(today):
        targets = targets_in(cfg, m)
        out.append({"month": month_key(m), "targets": targets,
                    "totals": {k: month_target(t, m, cal) for k, t in targets.items()}})
    return out


def can_set(user) -> bool:
    return bool(user.is_admin or "RMG" in user.roles)


def board(db: Session, user, view: str = "day", day: date | None = None, *, today: date | None = None) -> dict:
    today = today or now_ist().date()
    if view not in VIEWS:
        raise HTTPException(status_code=400, detail="Pick day, week, month, quarter or year")
    a, b = span(view, min(day or today, today))
    if b.year < 2020:
        raise HTTPException(status_code=400, detail="Pick a later date")
    from services.action_permissions import screens_as_rmg
    people = team(db)
    everyone = can_set(user) or screens_as_rmg(db, user)
    if not everyone:
        if int(user.id) not in people:
            raise HTTPException(status_code=403, detail="Targets are for the RMG and TA teams")
        people = {int(user.id): people[int(user.id)]}
    months = ahead(today)
    cal = _calendar(db, min(a, months[0]), max(b, months[-1]))
    events = rep.productivity_events(db, a, min(b, today))
    configs = _configs(db, people)
    rows = []
    for uid, name in people.items():
        cfg = configs.get(uid)
        figures = _person(events, cfg, uid, view, a, b, today, cal)
        targeted = [c for c in figures.values() if c["target"] is not None]
        rows.append({"user_id": uid, "name": name, "figures": figures, "plan": _plan(cfg, today, cal),
                     "with_target": len(targeted), "done": sum(c["state"] == "done" for c in targeted),
                     "behind": sum(c["state"] in ("behind", "missed") for c in targeted)})
    rows.sort(key=lambda r: (not r["with_target"], r["name"].lower()))
    totals = {}
    for f in FIGURES:
        cells = [r["figures"][f["key"]] for r in rows if r["figures"][f["key"]]["target"] is not None]
        totals[f["key"]] = {"target": sum(c["target"] for c in cells) if cells else None,
                            "actual": sum(c["actual"] for c in cells) if cells else None, "people": len(cells)}
    before = a - timedelta(days=1)
    return {
        "view": view, "from": a.isoformat(), "to": b.isoformat(), "label": period_label(view, a, b),
        "running": a <= today <= b, "today": today.isoformat(),
        "previous": before.isoformat(), "next": (b + timedelta(days=1)).isoformat() if b < today else None,
        "working_days": cal.days(a, b), "working_days_left": cal.days(max(a, today), b) if b >= today else 0,
        "parts": [{"label": lab, "off": not cal.days(x, y), "running": x <= today <= y, "future": x > today}
                  for x, y, lab in buckets(view, a, b)],
        "figures": FIGURES, "rows": rows, "totals": totals, "whole_team": everyone, "can_set": can_set(user),
        "months": [{"key": month_key(m), "label": range_label(m), "days": cal.days(m, month_end(m))} for m in months],
    }


def mine(db: Session, user, *, today: date | None = None) -> dict:
    """The TA's own card: today, this week, this month — only figures with a target."""
    today = today or now_ist().date()
    uid = int(user.id)
    cfg = _configs(db, [uid]).get(uid)
    now = version_for(cfg, today)
    coming = [{"label": lab, "words": words(t)} for lab, t in runs([(m, targets_in(cfg, m)) for m in ahead(today)[1:]])
              if t and t != targets_in(cfg, today)]
    if not (now or {}).get("targets"):
        return {"has_targets": False, "figures": [], "coming": coming}
    ranges = {v: span(v, today) for v in UNITS}
    start = min(a for a, _b in ranges.values())
    cal = _calendar(db, start, today)
    events = rep.productivity_events(db, start, today)
    got = {v: _person(events, cfg, uid, v, a, b, today, cal, with_buckets=False) for v, (a, b) in ranges.items()}
    figures = [{"key": f["key"], "label": f["label"], "hint": f["hint"], **{v: got[v][f["key"]] for v in UNITS}}
               for f in FIGURES if f["key"] in now["targets"]]
    return {"has_targets": bool(figures), "figures": figures, "set_by": now.get("by"), "since": now.get("from"), "coming": coming,
            "works_today": cal.works(today), "labels": {v: period_label(v, *ranges[v]) for v in UNITS}}


# ------------------------------------------------------------------ writing

def clean_targets(raw: dict) -> dict:
    """{figure: {day|week|month: whole number}} — PURE, 400 in plain words."""
    out: dict[str, dict] = {}
    for k, units in (raw or {}).items():
        if k not in LABELS:
            raise HTTPException(status_code=400, detail=f"'{k}' cannot have a target")
        one = {}
        for u, n in (units or {}).items():
            if u not in UNITS:
                raise HTTPException(status_code=400, detail="A target is per day, per week or per month")
            if n is None or n == "":
                continue
            if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= MAX_TARGET:
                raise HTTPException(status_code=400, detail=f"{LABELS[k]}: type a whole number from 1 to {MAX_TARGET}, or leave it blank")
            one[u] = n
        for small, big in (("day", "week"), ("week", "month"), ("day", "month")):
            if one.get(small) and one.get(big) and one[small] > one[big]:
                raise HTTPException(status_code=400, detail=f"{LABELS[k]}: the target per {small} is more than the target per {big}")
        if one:
            out[k] = one
    return out


def words(targets: dict) -> str:
    """"10 a day, 40 a week"; the figure is named only when there is more than one."""
    return "; ".join((f"{LABELS[k]}: " if len(LABELS) > 1 else "") + ", ".join(f"{t[u]} a {u}" for u in UNITS if t.get(u))
                     for k, t in targets.items())


def runs(plan: list[tuple[date, dict]]) -> list[tuple[str, dict]]:
    """Neighbouring months with the same target as one line: ("Jan – Mar 2027", {...})."""
    out: list[list] = []
    for m, t in plan:
        if out and out[-1][2] == t:
            out[-1][1] = m
        else:
            out.append([m, m, t])
    return [(range_label(a, b), t) for a, b, t in out]


def clean_plan(raw: list[dict], today: date) -> list[tuple[date, dict]]:
    """[(month, targets)] in order, no gap, none that is over — PURE, 400 in plain words."""
    allowed = {month_key(m): m for m in ahead(today)}
    plan = []
    for one in raw or []:
        m = allowed.get(str((one or {}).get("month")))
        if m is None:
            raise HTTPException(status_code=400, detail=f"Pick months from {range_label(month_start(today))} to {range_label(ahead(today)[-1])}")
        plan.append((m, clean_targets(one.get("targets") or {})))
    if not plan:
        raise HTTPException(status_code=400, detail="Pick at least one month")
    plan.sort(key=lambda x: x[0])
    if any(next_month(a) != b for (a, _), (b, _) in zip(plan, plan[1:])):
        raise HTTPException(status_code=400, detail="The months must follow each other, each one once")
    return plan


def save(db: Session, user, user_ids: list[int], months: list[dict], until_changed: bool = True,
         *, today: date | None = None) -> dict:
    """The same plan for every person named; it REPLACES theirs in those months
    (and everything after them when it runs until changed). Caller commits."""
    if not can_set(user):
        raise HTTPException(status_code=403, detail="Only RMG, Admin or CEO can set targets")
    today = today or now_ist().date()
    people, ids = team(db), list(dict.fromkeys(int(i) for i in user_ids or []))
    if not ids:
        raise HTTPException(status_code=400, detail="Pick at least one TA")
    if any(i not in people for i in ids):
        raise HTTPException(status_code=400, detail="Targets are for active TA logins only")
    plan, who = clean_plan(months, today), getattr(user, "full_name", None) or user.username
    stamp = {"by": who, "at": datetime.now(timezone.utc).isoformat()}
    stored = {r.user_id: r for r in db.execute(select(UserTablePreference).where(
        UserTablePreference.table_key == STORE_KEY, UserTablePreference.user_id.in_(ids))).scalars()}
    changed = []
    for uid in ids:
        row = stored.get(uid)
        cfg = _own_figures(row.config if row is not None else None)
        versions = with_plan(cfg, plan, until_changed, stamp)
        if _steps(versions) == _steps(cfg["versions"]):
            continue
        if row is None:
            db.add(UserTablePreference(user_id=uid, table_key=STORE_KEY, config={"versions": versions}))
        else:
            row.config = {"versions": versions}
        changed.append(uid)
    db.flush()
    when = f"from {range_label(plan[0][0])}" if until_changed else f"for {range_label(plan[0][0], plan[-1][0])}"
    some = any(t for _, t in plan)
    for uid in changed:
        _tell(db, uid, user, when, plan, who)
    names = [people[i] for i in changed]
    if not names:
        message = "Nothing changed"
    else:
        head = ", ".join(names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")
        message = f"Targets {'saved' if some else 'removed'} for {head}, {when}"
    return {"changed": changed, "message": message}


def _tell(db: Session, uid: int, user, when: str, plan: list[tuple[date, dict]], who: str) -> None:
    """Bell + mail to the TA. Best effort: a mail problem never loses the target."""
    if uid == getattr(user, "id", None):
        return
    lines = runs(plan)
    if not any(t for _, t in plan):
        title, text = f"Your target is removed {when}", f"{who} removed your target."
    else:
        title = f"Your target {when}"
        text = f"{who} set your target for profiles sent to RMG. " + (f"{words(lines[0][1])}." if len(lines) == 1 else
               " · ".join(f"{lab}: {words(t) if t else 'no target'}" for lab, t in lines) + ".")
    try:
        from services.notify import notify_user
        with db.begin_nested():
            notify_user(db, uid, title, text, "/admin/?view=crm&p=", actor=user, event=EVENT)
    except Exception:  # noqa: BLE001
        logger.warning("Could not tell TA %s about the targets", uid, exc_info=True)
