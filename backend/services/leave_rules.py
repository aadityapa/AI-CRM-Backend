"""Company leave — the PURE rules (11 Dec 2026).

No database and no third-party imports, so every rule here is testable on its own
(`tests/test_leave_rules.py`). `services/company_leave.py` reads the database and
calls these.

* Which policy covers a person — `match_policy`. HR applies a policy to targets:
  an employee, a designation (Engineer…), a department, every trainee, or an
  employment type (Intern…). The most specific target wins:
  employee > designation > department > trainee > employment type > the default policy.
* How many days a request takes — `leave_days` / `days_by_month`: weekends and the
  company holidays are not counted unless the policy says so; a half day is 0.5.
* When credits are due — `credit_months`: on the 1st of every month (monthly), of
  every quarter (quarterly) or of January (yearly), never before the person joined
  or the policy started.
* What survives the year end — `carry_amount`: lapse (nothing), carry everything,
  or carry up to a cap.
* The monthly cap — `monthly_cap_problem` ("1 Leave a month at most").
* Who decides — `approval_stage` / `decision_problem`: either the reporting manager
  or HR approves (mode "any", the default), or the reporting manager first and then
  HR (mode "both"). A rejection by either ends it.
"""
from __future__ import annotations

from calendar import monthrange
from datetime import date, timedelta

TARGET_KINDS = ("employee", "designation", "department", "trainee", "employment_type")
TARGET_PRIORITY = {"employee": 50, "designation": 40, "department": 30, "trainee": 20, "employment_type": 10}
TARGET_LABELS = {"employee": "Employee", "designation": "Designation", "department": "Department",
                 "trainee": "Every trainee", "employment_type": "Employment type"}

CREDIT_FREQUENCIES = ("monthly", "quarterly", "yearly", "none")
YEAR_END_RULES = ("lapse", "carry_all", "carry_upto")
APPROVAL_MODES = ("any", "both")
PERIODS = ("Full_Day", "Half_Day", "Multi_Day")


def _lower(v) -> str:
    return str(v or "").strip().lower()


def is_trainee(designation_name: str | None, role_title: str | None = None) -> bool:
    """The trainee rule used across Orbit: the designation or the role title says Trainee."""
    return "trainee" in _lower(designation_name) or "trainee" in _lower(role_title)


def clean_targets(raw) -> list[dict]:
    """[{kind, value}] with unknown kinds dropped and repeats removed; trainee needs no value."""
    out: list[dict] = []
    seen: set[tuple] = set()
    for t in raw or []:
        if not isinstance(t, dict):
            continue
        kind = _lower(t.get("kind"))
        if kind not in TARGET_KINDS:
            continue
        value = "" if kind == "trainee" else str(t.get("value") or "").strip()
        if kind != "trainee" and not value:
            continue
        key = (kind, value.lower())
        if key in seen:
            continue
        seen.add(key)
        out.append({"kind": kind, "value": value})
    return out


def target_matches(target: dict, facts: dict) -> bool:
    """facts: {employee_id, designation_id, department_id, trainee, employment_type}."""
    kind, value = target.get("kind"), str(target.get("value") or "")
    if kind == "trainee":
        return bool(facts.get("trainee"))
    if kind == "employment_type":
        return _lower(value) == _lower(facts.get("employment_type"))
    key = {"employee": "employee_id", "designation": "designation_id", "department": "department_id"}.get(kind)
    if not key or facts.get(key) in (None, ""):
        return False
    return str(facts.get(key)) == value


def policy_rank(policy: dict, facts: dict) -> int:
    """How specifically a policy names this person: the best matching target's
    priority, 1 for the default policy, 0 when it does not cover them."""
    best = 0
    for t in policy.get("targets") or []:
        if target_matches(t, facts):
            best = max(best, TARGET_PRIORITY.get(t.get("kind"), 0))
    if best == 0 and policy.get("is_default"):
        best = 1
    return best


def match_policy(policies: list[dict], facts: dict, today: date | None = None):
    """The id of the active policy that covers the person, else None. Ties go to the
    lowest id (the policy created first). A policy with `effective_from` in the
    future does not cover anyone yet."""
    best_id, best_rank = None, 0
    for p in sorted(policies, key=lambda x: x.get("id") or 0):
        if not p.get("is_active", True):
            continue
        eff = p.get("effective_from")
        if eff and today and eff > today:
            continue
        rank = policy_rank(p, facts)
        if rank > best_rank:
            best_id, best_rank = p.get("id"), rank
    return best_id


def _days(start: date, end: date):
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)


def counted(d: date, count_weekends: bool, holidays) -> bool:
    if not count_weekends and d.weekday() >= 5:
        return False
    return d not in (holidays or ())


def days_by_month(from_date: date, to_date: date | None, period: str = "Multi_Day", *,
                  count_weekends: bool = False, holidays=None) -> dict[str, float]:
    """{"YYYY-MM": days} for one request. A half day is 0.5 on its date (0 when that
    date is a weekend / holiday). Full / half day requests are single-day."""
    to_date = to_date or from_date
    if period in ("Full_Day", "Half_Day"):
        to_date = from_date
    out: dict[str, float] = {}
    if to_date < from_date:
        return out
    for d in _days(from_date, to_date):
        if not counted(d, count_weekends, holidays):
            continue
        k = f"{d.year:04d}-{d.month:02d}"
        out[k] = out.get(k, 0.0) + (0.5 if period == "Half_Day" else 1.0)
    return out


def leave_days(from_date: date, to_date: date | None, period: str = "Multi_Day", *,
               count_weekends: bool = False, holidays=None) -> float:
    return float(sum(days_by_month(from_date, to_date, period, count_weekends=count_weekends,
                                   holidays=holidays).values()))


def _month_start(y: int, m: int) -> date:
    return date(y, m, 1)


def credit_months(year: int, today: date, frequency: str, *, joined: date | None = None,
                  effective_from: date | None = None) -> list[str]:
    """Months of `year` (up to today) whose credit is due, as "YYYY-MM".

    Credit lands on the 1st of the month. Someone who joins mid-month still gets that
    month's credit (they are with us that month). Nothing before they joined or before
    the policy started; a quarterly / yearly policy also credits in the joining month
    when it falls inside a quarter / year already under way."""
    if frequency not in ("monthly", "quarterly", "yearly") or year > today.year:
        return []
    start = _month_start(year, 1)
    for d in (joined, effective_from):
        if d and _month_start(d.year, d.month) > start:
            start = _month_start(d.year, d.month)
    if start.year > year:
        return []
    last_month = 12 if year < today.year else today.month
    out: list[str] = []
    first = True
    for m in range(start.month if start.year == year else 1, last_month + 1):
        due = (frequency == "monthly"
               or (frequency == "quarterly" and m in (1, 4, 7, 10))
               or (frequency == "yearly" and m == 1)
               or first)
        first = False
        if due:
            out.append(f"{year:04d}-{m:02d}")
    return out


def carry_amount(prev_balance: float, year_end: str, carry_max: float | None) -> float:
    """What moves from the year just ended into the new year."""
    bal = max(0.0, float(prev_balance or 0))
    if year_end == "carry_all":
        return bal
    if year_end == "carry_upto":
        return min(bal, max(0.0, float(carry_max or 0)))
    return 0.0


def cap_credit(amount: float, balance_now: float, max_balance: float | None) -> float:
    """A credit never lifts the balance above `max_balance` (when set)."""
    amount = max(0.0, float(amount or 0))
    if max_balance is None:
        return amount
    return max(0.0, min(amount, float(max_balance) - float(balance_now or 0)))


def _month_words(key: str) -> str:
    y, m = key.split("-")
    return date(int(y), int(m), 1).strftime("%b %Y")


def monthly_cap_problem(requested: dict[str, float], taken: dict[str, float], cap: float | None,
                        type_name: str = "this leave") -> str | None:
    """None when every month stays within the cap, else the reason in words."""
    if cap is None:
        return None
    cap = float(cap)
    for k in sorted(requested):
        used = float(taken.get(k, 0))
        if used + float(requested[k]) > cap + 1e-9:
            left = max(0.0, cap - used)
            return (f"{type_name} is limited to {cap:g} day(s) a month. In {_month_words(k)} you "
                    f"already have {used:g} day(s) applied or taken — {left:g} left that month.")
    return None


def month_bounds(key: str) -> tuple[date, date]:
    y, m = (int(x) for x in key.split("-"))
    return date(y, m, 1), date(y, m, monthrange(y, m)[1])


# ------------------------------------------------------------------ the approval flow

def approval_stage(mode: str, *, has_rm: bool, rm_decision: str | None, hr_decision: str | None,
                   status: str = "Pending") -> dict:
    """Where a request stands, in words. Keys: key, label, waiting_for ("rm" | "hr" |
    "rm_or_hr" | None)."""
    if status == "Approved":
        return {"key": "approved", "label": "Approved", "waiting_for": None}
    if status == "Rejected":
        return {"key": "rejected", "label": "Rejected", "waiting_for": None}
    if status == "Cancelled":
        return {"key": "cancelled", "label": "Cancelled", "waiting_for": None}
    if mode == "both" and has_rm:
        if rm_decision == "Approved":
            return {"key": "waiting_hr", "label": "Approved by manager · waiting for HR", "waiting_for": "hr"}
        return {"key": "waiting_rm", "label": "Waiting for the reporting manager", "waiting_for": "rm"}
    if has_rm:
        return {"key": "waiting", "label": "Waiting for the reporting manager or HR", "waiting_for": "rm_or_hr"}
    return {"key": "waiting_hr", "label": "Waiting for HR", "waiting_for": "hr"}


def decision_problem(mode: str, as_: str, *, has_rm: bool, rm_decision: str | None,
                     override: bool = False) -> str | None:
    """None when `as_` ("rm" | "hr") may decide now, else why not.

    Mode "both": HR decides after the reporting manager approved — unless there is no
    reporting manager with a login, or the person deciding is Admin / CEO (override)."""
    if as_ == "rm":
        if not has_rm:
            return "This person has no reporting manager on record."
        if rm_decision:
            return "You already decided on this request."
        return None
    if mode == "both" and has_rm and rm_decision != "Approved" and not override:
        return "The reporting manager approves first — HR decides after that."
    return None


def finalises(mode: str, as_: str, approve: bool, *, has_rm: bool) -> bool:
    """Does this decision settle the request? A rejection always does; an approval does
    unless mode is "both" and it is the reporting manager's (HR still has to approve)."""
    if not approve:
        return True
    if mode == "both" and has_rm and as_ == "rm":
        return False
    return True
