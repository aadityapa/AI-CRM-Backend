"""Reports ▸ RMG Productivity (24 Dec 2026) — the RMG's monthly status report,
counted by Orbit instead of typed into Excel.

User ask, with the "Monthly Status & Progress Report" workbook: the same rows
(this month · previous month · change · total to date), a graph view like
Recruiter Productivity, only for RMG · Admin · CEO, from the data Orbit already
holds.

HOW IT IS BUILT — every count is `len()` / `sum()` over a list of RECORDS
(`Rec`), and the list behind a number (`details`) is the very same records, so a
figure and its list can never disagree. Nothing is stored for the report.

Rules that must not drift (they are printed on the page as `hint`):
  * a month is the calendar month in IST; the running month stops at now
  * positions are counted in OPENINGS (`no_of_positions`, user decision 24 Dec
    2026); the number of positions is shown beside it
  * a position's state on a past day is replayed from its activity log
    (`state_at`), and its openings from approved headcount changes, so a closed
    month does not change when the position is reopened later
  * one candidacy counts once in a month for one metric
  * "total to date" = the sum of the months since April (the financial year of
    the month shown); month-end rows show the month's own figure; averages are
    taken over every record, never an average of monthly averages
  * a person's own view = what they decided themselves (screening, interviews)
    and, further down the road, the candidates THEY cleared at screening
  * a login whose name starts with Test / Demo / Dummy never counts as a screener

MANUAL FIGURES — customer visits, online meetings and escalations have no home in
Orbit, and some interviews / customer shortlists are never recorded. RMG types
them (`save_entry`): the counts are ADDED to Orbit's and always shown apart
("15 in Orbit + 25 added by Amit"). They live in the existing
`user_table_preferences` JSON store under `rmg_month:<YYYY-MM>` (one row per
person and month) — no new table, no migration.
"""
from __future__ import annotations

import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from models import (
    Candidate, CandidateProfile, CandidateProfileActivityLog, Customer, Employee, InterviewEvent,
    OfferHistory, OfferStatus, Opportunity, POProjectAllocation, PurchaseOrder, Requirement,
    RequirementActivityLog, RequirementPositionRequest, UserTablePreference,
)
from services.ist import IST, now_ist

logger = logging.getLogger("karnex.crm.rmg_productivity")

TREND_MONTHS = 12
LONG_BENCH_DAYS = 60
ENDING_DAYS = 90
ENTRY_PREFIX = "rmg_month:"
MAX_COUNT = 9999
MAX_NOTE = 2000

SECTIONS = [
    {"key": "positions", "label": "Positions"},
    {"key": "funnel", "label": "Hiring funnel"},
    {"key": "speed", "label": "Speed"},
    {"key": "resources", "label": "Resources"},
    {"key": "customers", "label": "Customers"},
]

#: rule: sum (to date = Σ months) · end (month-end figure) · avg (over records)
#: log: the record the metric reads — before that record's first day there is
#:      nothing to count, so the figure is None ("not available"), never 0.
#: good: up | down | flat — which direction is an improvement.
#: add: RMG may add what Orbit does not hold · team: not split by person.
METRICS: list[dict] = [
    {"key": "new_positions", "section": "positions", "label": "New positions received", "rule": "sum", "good": "up", "log": "requirement",
     "hint": "Openings on the positions created in the month."},
    {"key": "worked_on", "section": "positions", "label": "Positions worked on", "rule": "end", "good": "up", "log": "moves",
     "hint": "Openings on the positions where RMG screened, interviewed or sent at least one candidate to Sales in the month."},
    {"key": "closed", "section": "positions", "label": "Positions closed", "rule": "sum", "good": "up", "log": "requirement",
     "hint": "Openings on the positions that became Fulfilled or Closed in the month and were still so at its end."},
    {"key": "held", "section": "positions", "label": "Positions on hold / cancelled", "rule": "sum", "good": "down", "log": "requirement",
     "hint": "Openings on the positions that went on hold or were cancelled in the month and were still so at its end."},
    {"key": "open_end", "section": "positions", "label": "Open positions at month end", "rule": "end", "good": "flat", "log": "requirement",
     "hint": "Openings still to fill on the last day (openings minus candidates joined) on positions open for sourcing. Positions waiting for RMG approval are not in it."},

    {"key": "screened", "section": "funnel", "label": "Profiles screened", "rule": "sum", "good": "up", "log": "moves",
     "hint": "Candidates RMG / GM shortlisted or rejected at Technical Screening. The same candidate on the same position counts once a month."},
    {"key": "interviews", "section": "funnel", "label": "Interviews taken", "rule": "sum", "good": "up", "log": "rounds", "add": True,
     "hint": "Technical interviews (L1 to L4) whose time has passed and that were not cancelled or a no-show. For one person: the interviews they took themselves."},
    {"key": "submitted", "section": "funnel", "label": "Profiles submitted to customer", "rule": "sum", "good": "up", "log": "submitted",
     "hint": "Candidates submitted to the customer, by the customer submission date."},
    {"key": "shortlisted", "section": "funnel", "label": "Profiles shortlisted by customer", "rule": "sum", "good": "up", "log": "moves", "add": True,
     "hint": "Submitted candidates the customer accepted for interview (moved on from Customer Screening)."},
    {"key": "customer_interviews", "section": "funnel", "label": "Customer interviews held", "rule": "sum", "good": "up", "log": "customer_rounds", "add": True,
     "hint": "Customer L1 / L2 interviews whose time has passed and that were not cancelled or a no-show. When only the customer's result was recorded, the day it was recorded is used."},
    {"key": "selected", "section": "funnel", "label": "Candidates selected", "rule": "sum", "good": "up", "log": "moves",
     "hint": "Candidates the customer selected (Customer Shortlisted). A candidate selected twice in a month counts once."},
    {"key": "offers", "section": "funnel", "label": "Offers released", "rule": "sum", "good": "up", "log": "moves",
     "hint": "Candidates whose offer terms Sales Head approved, on the day of the approval (or, when there was none, the day of the accepted offer or of the offered CTC HR recorded). A candidate counts once."},
    {"key": "onboarded", "section": "funnel", "label": "Candidates onboarded", "rule": "sum", "good": "up", "log": "moves",
     "hint": "Candidates who joined."},
    {"key": "dropouts", "section": "funnel", "label": "Offer dropouts", "rule": "sum", "good": "down", "log": "moves",
     "hint": "Candidates who withdrew or were dropped after the offer terms were approved (HR stages, Pre-Onboarding or after joining)."},
    {"key": "rejected", "section": "funnel", "label": "Profiles rejected", "rule": "sum", "good": "down", "log": "moves",
     "hint": "Candidates rejected by RMG, Sales, HR or the customer. TA's own rejections before screening and candidates who withdrew are not in it."},

    {"key": "days_to_submit", "section": "speed", "label": "Average days to first submission", "rule": "avg", "good": "down", "log": "submitted", "unit": "days",
     "hint": "From the day a position was created to the first candidate submitted to the customer, for positions whose first submission was in the month."},
    {"key": "days_to_fill", "section": "speed", "label": "Average days to fill a position", "rule": "avg", "good": "down", "log": "moves", "unit": "days",
     "hint": "From the day a position was created to the day the candidate joined, for every candidate who joined in the month."},

    {"key": "deployed", "section": "resources", "label": "Deployed headcount", "rule": "end", "good": "up", "team": True,
     "hint": "Employees working on a customer project on the last day of the month. Someone who left without a last working day on record cannot be counted in a past month."},
    {"key": "bench", "section": "resources", "label": "Bench count", "rule": "end", "good": "down", "team": True,
     "hint": "Employees with no project on the last day. Management, internal staff and other groups that do not count as bench are left out."},
    {"key": "bench_long", "section": "resources", "label": "Bench for over 60 days", "rule": "end", "good": "down", "team": True,
     "hint": "Of the bench, those without a project for more than 60 days."},
    {"key": "exits", "section": "resources", "label": "Resource exits", "rule": "sum", "good": "down", "team": True,
     "hint": "Employees whose last working day with Karnex was in the month."},
    {"key": "ending", "section": "resources", "label": "Resources with project ending in 90 days", "rule": "end", "good": "down", "team": True,
     "hint": "Deployed employees whose project, planned release or exit date falls within 90 days of the last day. A purchase order that ends is shown beside it, not counted: it is usually renewed."},

    {"key": "visits", "section": "customers", "label": "Customers visited", "rule": "sum", "good": "up", "add": True, "manual": True,
     "hint": "Typed by RMG. Orbit does not record customer visits."},
    {"key": "meetings", "section": "customers", "label": "Customer meetings (online)", "rule": "sum", "good": "up", "add": True, "manual": True,
     "hint": "Typed by RMG. Orbit does not record online customer meetings."},
    {"key": "new_customers", "section": "customers", "label": "New customers added", "rule": "sum", "good": "up", "team": True,
     "hint": "Customers created in Orbit in the month."},
    {"key": "escalations", "section": "customers", "label": "Customer escalations", "rule": "sum", "good": "down", "add": True, "manual": True,
     "hint": "Typed by RMG. Orbit does not record customer escalations."},
]
BY_KEY = {m["key"]: m for m in METRICS}
ADDABLE = tuple(m["key"] for m in METRICS if m.get("add"))

RATIOS = [
    {"key": "shortlist_rate", "label": "Shortlisted / submitted", "num": "shortlisted", "den": "submitted"},
    {"key": "selection_rate", "label": "Selected / submitted", "num": "selected", "den": "submitted"},
    {"key": "joining_rate", "label": "Onboarded / offers released", "num": "onboarded", "den": "offers"},
]
NOTE_FIELDS = [
    {"key": "rejections", "label": "Main rejection reasons"},
    {"key": "achievements", "label": "Key achievements"},
    {"key": "challenges", "label": "Challenges"},
    {"key": "plan", "label": "Plan for next month"},
    {"key": "support", "label": "Support needed from CEO"},
]
TREND_KEYS = ("screened", "submitted", "shortlisted", "customer_interviews", "selected", "offers", "onboarded",
              "deployed", "bench")
PERSON_KEYS = ("screened", "interviews", "submitted", "shortlisted", "customer_interviews", "selected", "offers",
               "onboarded", "rejected", "visits", "meetings", "escalations")


# ------------------------------------------------------------------ months (PURE)

@dataclass(frozen=True, order=True)
class M:
    year: int
    month: int

    @classmethod
    def parse(cls, raw: str | None, today: date) -> "M":
        if not raw:
            return cls(today.year, today.month)
        m = re.fullmatch(r"(\d{4})-(\d{2})", raw.strip())
        if not m or not 1 <= int(m.group(2)) <= 12 or not 2000 <= int(m.group(1)) <= 2100:
            raise HTTPException(status_code=400, detail="month must look like 2026-11")
        out = cls(int(m.group(1)), int(m.group(2)))
        if out.start > today:
            raise HTTPException(status_code=400, detail="That month has not started yet")
        return out

    @classmethod
    def of(cls, d: date) -> "M":
        return cls(d.year, d.month)

    @property
    def key(self) -> str:
        return f"{self.year:04d}-{self.month:02d}"

    @property
    def start(self) -> date:
        return date(self.year, self.month, 1)

    @property
    def last(self) -> date:
        return self.shift(1).start - timedelta(days=1)

    @property
    def label(self) -> str:
        return self.start.strftime("%b %Y")

    def shift(self, n: int) -> "M":
        i = self.year * 12 + self.month - 1 + n
        return M(i // 12, i % 12 + 1)

    @property
    def fy_start(self) -> "M":
        return M(self.year if self.month >= 4 else self.year - 1, 4)


def months_between(a: M, b: M) -> list[M]:
    out = []
    while a <= b:
        out.append(a)
        a = a.shift(1)
    return out


def day_of(value) -> date | None:
    """The IST day of a timestamp (a naive one is UTC, as the database stores
    it); a plain date is itself. PURE."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(IST).date()
    return value


# ------------------------------------------------------------------ records

@dataclass
class Rec:
    on: date
    kind: str                       # p candidacy · r position · e employee · c customer
    id: int
    n: int = 1                      # what it adds to the count (openings for a position)
    uids: frozenset = frozenset()   # whose work it is
    note: str = ""
    value: float | None = None      # averages
    by: int | None = None           # who did it (shown in the list)


# ------------------------------------------------------------------ position states (PURE)

_STATE = {
    "Open_For_Sourcing": "open", "Posted_On_Portals": "open", "In_Progress": "open",
    "Pending_HM_Review": "open",   # RMG has approved it
    "On_Hold": "held", "Cancelled": "cancelled", "Closed": "closed", "Fulfilled": "closed",
    "Sales_Head_Rejected": "rejected", "Engineering_Rejected": "rejected",
}
_STAGE_NOTE = re.compile(r"sourcing status\s+(?P<a>[A-Za-z_ ]+?)\s*→\s*(?P<b>[A-Za-z_ ]+?)\s*(?::|\(|\.|$)")
_WAS = re.compile(r"\(was (?P<a>[A-Za-z_ ]+)\)")
#: action → (state before, state after); None = read it from the comment
_ACTIONS: dict[str, tuple[str | None, str | None]] = {
    "ENGINEERING_APPROVED": ("pending", "open"), "ENGINEERING_REJECTED": ("pending", "rejected"),
    "ON_HOLD": ("open", "held"), "RESUMED": ("held", "open"),
    "CLOSED": ("open", "closed"), "CANCELLED": ("open", "cancelled"),
    "FULFILLED": ("open", "closed"), "REOPENED": ("closed", "open"),
    "OPPORTUNITY_STAGE": (None, None),
}


def state_of(status: str | None) -> str:
    return _STATE.get(str(status or "").strip().replace(" ", "_"), "pending")


def event_states(action: str, comment: str | None) -> tuple[str, str] | None:
    """(before, after) of one position log row; None when it moved nothing."""
    pair = _ACTIONS.get(action)
    if pair is None:
        return None
    before, after = pair
    if action == "OPPORTUNITY_STAGE":
        m = _STAGE_NOTE.search(comment or "")
        return (state_of(m.group("a")), state_of(m.group("b"))) if m else None
    was = _WAS.search(comment or "")
    if was:
        before = state_of(was.group("a"))
    return before, after


def state_at(created: date, current: str, events: list[tuple[date, str, str]], d: date) -> str | None:
    """The position's state at the end of day `d`. `events` oldest first as
    (day, before, after). Nothing after `d` → today's state; else the last move up
    to `d`; else the state the next move started from. None = not created yet."""
    if created > d:
        return None
    if not any(e[0] > d for e in events):
        return current
    past = [e for e in events if e[0] <= d]
    if past:
        return past[-1][2]
    return next(e for e in events if e[0] > d)[1]


def openings_at(current: int, changes: list[tuple[date, int]], d: date) -> int:
    """`changes` = (day applied, openings BEFORE it), oldest first."""
    for on, before in changes:
        if on > d:
            return before
    return current


# ------------------------------------------------------------------ rejection reasons (PURE)

REASONS: list[tuple[str, tuple[str, ...]]] = [
    ("Budget / CTC", ("ctc", "budget", "salary", "expect", "package", "cost", "lpa", "hike")),
    ("Notice period / availability", ("notice", "immediate", "availab", "joining time", "lwd", "last working")),
    ("Location", ("locat", "relocat", "remote", "wfh", "onsite", "work from")),
    ("Did not attend / no response", ("no show", "no-show", "not attend", "did not join", "not respond", "no response",
                                      "not reachable", "unreachable", "not picking", "not answering", "absent")),
    ("Candidate not interested", ("not interest", "another offer", "other offer", "accepted offer", "declin", "backed out", "withdr")),
    ("Position closed / on hold", ("position closed", "on hold", "requirement closed", "position filled", "already filled", "closed by customer")),
    ("Duplicate profile", ("duplicate", "already applied", "already submitted", "already in process", "same profile")),
    ("Communication", ("communicat", "english", "fluen")),
    ("Skills do not match", ("skill", "technical", "knowledge", "hands on", "hands-on", "domain", "match", "suitable",
                             "relevant", "jd", "fit", "concept", "basics", "autosar", "can ", "embedded", "c++", "coding", "tool")),
    ("Experience", ("experience", " exp", "years", "yrs", "junior", "fresher", "overqualified", "senior")),
]


def reason_of(text: str | None) -> str:
    t = f" {' '.join(str(text or '').lower().split())} "
    if len(t.strip()) < 3:
        return "No reason written"
    for label, words in REASONS:
        if any(w in t for w in words):
            return label
    return "Other"


def pct(a, b) -> float | None:
    return round(100.0 * a / b, 1) if a is not None and b else None


# ------------------------------------------------------------------ the book

_RMG_STAGES_PRE = {"Sourcing", "Technical_Screening"}
_CUSTOMER_FORWARD = {"Customer_Interview", "L1_Feedback", "L2_Feedback", "Shortlisted", "Customer_Approval"}
_AFTER_OFFER = {"HR_Screening", "HR_Interviewing", "Preboarding", "Joined"}
_SCREEN_NOTE = re.compile(r"RMG screening:\s*(\w+).*?(?:—\s*(.*))?$", re.S)
_TECH_KINDS = ("L1_Interview", "L2_F2F", "L3_Interview", "L4_Interview")


@dataclass
class Book:
    month: M
    today: date
    now: datetime
    months: list[M]                                   # everything collected, oldest first
    recs: dict[str, dict[M, list[Rec]]] = field(default_factory=dict)
    first_log: dict[str, date | None] = field(default_factory=dict)
    names: dict[int, str] = field(default_factory=dict)
    people: list[dict] = field(default_factory=list)
    entries: dict[M, dict[int, dict]] = field(default_factory=dict)
    pending_openings: dict[M, tuple[int, int]] = field(default_factory=dict)
    po_ending: dict[M, int] = field(default_factory=lambda: defaultdict(int))
    #: Everyone Orbit puts in the list by itself, and the RMG role among them.
    auto_ids: set[int] = field(default_factory=set)
    rmg_ids: set[int] = field(default_factory=set)

    def end_of(self, m: M) -> date:
        return min(m.last, self.today)

    def add(self, metric: str, m: M, rec: Rec) -> None:
        self.recs[metric][m].append(rec)

    def known(self, metric: str, m: M) -> bool:
        """False = before the log this metric reads began: no figure, not 0."""
        need = BY_KEY[metric].get("log")
        if not need:
            return True
        first = self.first_log.get(need)
        return first is not None and m.last >= first

    def partial_from(self, metric: str, m: M) -> date | None:
        need = BY_KEY[metric].get("log")
        first = self.first_log.get(need) if need else None
        return first if first and m.start < first <= m.last else None

    def list(self, metric: str, m: M, person: int | None) -> list[Rec]:
        rows = self.recs.get(metric, {}).get(m, [])
        if person is None or BY_KEY[metric].get("team"):
            return rows
        return [r for r in rows if person in r.uids]

    def added(self, metric: str, m: M, person: int | None) -> list[tuple[int, int]]:
        """(who, how many) RMG typed on top of Orbit's count."""
        if not BY_KEY[metric].get("add"):
            return []
        return [(uid, int(e["numbers"].get(metric) or 0)) for uid, e in sorted(self.entries.get(m, {}).items())
                if (person is None or uid == person) and e["numbers"].get(metric)]

    def value(self, metric: str, m: M, person: int | None):
        spec = BY_KEY[metric]
        if not self.known(metric, m):
            return None
        rows = self.list(metric, m, person)
        if spec["rule"] == "avg":
            vals = [r.value for r in rows if r.value is not None]
            return round(sum(vals) / len(vals), 1) if vals else None
        extra = self.added(metric, m, person)
        if spec.get("manual") and not extra and not self._typed(metric, m, person):
            return None                       # nothing typed yet — not a zero
        return sum(r.n for r in rows) + sum(n for _, n in extra)

    def _typed(self, metric: str, m: M, person: int | None) -> bool:
        return any(metric in e["numbers"] for uid, e in self.entries.get(m, {}).items()
                   if person is None or uid == person)

    def to_date(self, metric: str, upto: M, person: int | None):
        spec = BY_KEY[metric]
        if spec["rule"] == "end":
            return self.value(metric, upto, person)
        span = [m for m in months_between(upto.fy_start, upto) if m in self.recs[metric]]
        if spec["rule"] == "avg":
            vals = [r.value for m in span for r in self.list(metric, m, person) if r.value is not None]
            return round(sum(vals) / len(vals), 1) if vals else None
        vals = [v for v in (self.value(metric, m, person) for m in span) if v is not None]
        return sum(vals) if vals else None


def _users(db: Session) -> dict[int, dict]:
    """id → {name, email} of every login (raw SQL — the users table is not mapped;
    the test stub only has `id`)."""
    try:
        with db.begin_nested():
            rows = db.execute(sa.text("SELECT id, full_name, username, email FROM registration_data")).all()
        return {int(r[0]): {"name": (r[1] or r[2] or f"User #{r[0]}").strip(), "email": (r[3] or "").strip().lower()}
                for r in rows}
    except Exception:  # noqa: BLE001 — the stub table of the tests
        return {}


def _norm(name: str | None) -> str:
    return " ".join(str(name or "").lower().split())


def _is_test(name: str | None) -> bool:
    from services.requirement_assignments import is_test_login
    return is_test_login(name)


def _entries(db: Session, months: set[str]) -> dict[M, dict[int, dict]]:
    out: dict[M, dict[int, dict]] = defaultdict(dict)
    rows = db.execute(select(UserTablePreference).where(
        UserTablePreference.table_key.in_([ENTRY_PREFIX + k for k in months]))).scalars().all()
    for r in rows:
        cfg = r.config if isinstance(r.config, dict) else {}
        y, mth = r.table_key[len(ENTRY_PREFIX):].split("-")
        numbers = {k: int(v) for k, v in (cfg.get("numbers") or {}).items() if k in ADDABLE and v is not None}
        notes = {k: str(v) for k, v in (cfg.get("notes") or {}).items() if v}
        if numbers or notes:
            out[M(int(y), int(mth))][int(r.user_id)] = {
                "numbers": numbers, "notes": notes, "saved_by": cfg.get("saved_by"), "saved_at": cfg.get("saved_at")}
    return out


def build(db: Session, month: M, *, today: date | None = None, now: datetime | None = None) -> Book:
    """Collect the records of every month the page shows: the 12-month chart and
    the financial year to date. One pass over each table, no query per row."""
    now = now or datetime.now(timezone.utc)
    today = today or (now_ist().date() if now is None else day_of(now))
    first = min(month.shift(-(TREND_MONTHS - 1)), month.fy_start, month.shift(-1))
    book = Book(month=month, today=today, now=now, months=months_between(first, month))
    book.recs = {m["key"]: {x: [] for x in book.months} for m in METRICS}
    inside = set(book.months)
    lo = datetime.combine(first.start, time.min, tzinfo=IST)
    end = min(month.last, today)
    hi = datetime.combine(end + timedelta(days=1), time.min, tzinfo=IST)

    from services.interview_rounds import CUSTOMER_ROUND_KINDS
    Log, when = CandidateProfileActivityLog, sa.func.coalesce(InterviewEvent.scheduled_at, InterviewEvent.created_at)
    firsts = {
        "moves": select(sa.func.min(Log.timestamp)).where(Log.action_type.in_(("STATUS_CHANGE", "RMG_SCREENING"))),
        "requirement": select(sa.func.min(RequirementActivityLog.timestamp)),
        "submitted": select(sa.func.min(CandidateProfile.customer_submission_date)),
        "rounds": select(sa.func.min(when)).where(InterviewEvent.kind.in_(_TECH_KINDS)),
        "customer_rounds": select(sa.func.min(when)).where(InterviewEvent.kind.in_(CUSTOMER_ROUND_KINDS)),
    }
    begun = [d for d in ((k, day_of(db.execute(q).scalar())) for k, q in firsts.items())]
    book.first_log = dict(begun)
    # Once Orbit is in use a record nobody has written yet is a real 0.
    start = book.first_log["moves"] or book.first_log["requirement"]
    book.first_log = {k: min((x for x in (d, start) if x), default=None) for k, d in begun}

    users = _users(db)
    book.names = {i: u["name"] for i, u in users.items()}
    tests = {i for i, n in book.names.items() if _is_test(n)}
    book.entries = _entries(db, {m.key for m in book.months})

    ctx = _Ctx(db=db, book=book, inside=inside, lo=lo, hi=hi, end=end, users=users, tests=tests)
    ctx.load_profiles()
    _candidate_metrics(ctx)
    _interview_metrics(ctx)
    _position_metrics(ctx)
    _resource_metrics(ctx)
    for cid, created in db.execute(select(Customer.id, Customer.created_at).where(
            Customer.created_at >= lo, Customer.created_at < hi)).all():
        d = day_of(created)
        if d and M.of(d) in inside:
            book.add("new_customers", M.of(d), Rec(on=d, kind="c", id=int(cid)))
    for rows in book.recs.values():
        for lst in rows.values():
            lst.sort(key=lambda r: (r.on, r.id), reverse=True)
    book.people = _people(ctx)
    return book


@dataclass
class _Ctx:
    db: Session
    book: Book
    inside: set
    lo: datetime
    hi: datetime
    end: date
    users: dict
    tests: set
    opp_of: dict = field(default_factory=dict)        # profile → opportunity
    screener: dict = field(default_factory=dict)      # profile → who cleared it
    profiles: list = field(default_factory=list)
    moves: list = field(default_factory=list)         # (profile, uid, from, to, reason, day)
    touched: dict = field(default_factory=lambda: defaultdict(set))   # (month, opportunity) → uids

    def month_of(self, d: date | None) -> M | None:
        if d is None or d > self.end:
            return None
        m = M.of(d)
        return m if m in self.inside else None

    def owner(self, pid: int) -> frozenset:
        uid = self.screener.get(pid)
        return frozenset([uid]) if uid else frozenset()

    def load_profiles(self) -> None:
        from services.candidate_status import _STATUS_CHANGE_RE
        P, Log = CandidateProfile, CandidateProfileActivityLog
        self.profiles = self.db.execute(select(
            P.id, P.opportunity_id, P.rmg_screening_status, P.rmg_screening_by, P.rmg_screening_at,
            P.rmg_screening_note, P.customer_submission_date, P.hr_offered_at)).all()
        for r in self.profiles:
            self.opp_of[int(r[0])] = r[1]
        for pid, uid, comment, at in self.db.execute(
                select(Log.profile_id, Log.user_id, Log.comment, Log.timestamp)
                .where(Log.action_type == "STATUS_CHANGE", Log.timestamp < self.hi).order_by(Log.id)).all():
            m = _STATUS_CHANGE_RE.match(comment or "")
            if not m:
                continue
            self.moves.append((int(pid), uid, m.group(1), m.group(2), (m.group(3) or "").strip(), day_of(at)))
            if m.group(2) == "Sales_Screening" and uid:
                self.screener[int(pid)] = int(uid)
        # The screening decision is the stronger claim.
        for r in self.profiles:
            if r[3]:
                self.screener[int(r[0])] = int(r[3])


def _candidate_metrics(c: _Ctx) -> None:
    from services.candidate_profiles import REJECTED_BUCKET
    from services.hiring_dashboard import _joined_rows
    book, db = c.book, c.db
    once: set[tuple[str, M, int]] = set()

    def put(metric: str, d: date | None, pid: int, *, uids=None, note: str = "", by: int | None = None) -> bool:
        m = c.month_of(d)
        if m is None or (metric, m, pid) in once:
            return False
        once.add((metric, m, pid))
        book.add(metric, m, Rec(on=d, kind="p", id=pid, uids=c.owner(pid) if uids is None else uids, note=note, by=by))
        return True

    # ---- screening: the log keeps a decision that a later re-apply cleared; the
    # columns keep the ones no log row was written for (RMG's own add, fast-track).
    Log = CandidateProfileActivityLog
    decisions = []
    for pid, uid, comment, at in db.execute(
            select(Log.profile_id, Log.user_id, Log.comment, Log.timestamp)
            .where(Log.action_type == "RMG_SCREENING", Log.timestamp >= c.lo, Log.timestamp < c.hi)
            .order_by(Log.id)).all():
        m = _SCREEN_NOTE.search(comment or "")
        decisions.append((day_of(at), int(pid), uid, m.group(1) if m else "", (m.group(2) or "") if m else ""))
    logged = {(M.of(d), pid) for d, pid, *_ in decisions if d}
    for r in c.profiles:
        d = day_of(r[4])
        if d and r[2] in ("Shortlisted", "Rejected") and (M.of(d), int(r[0])) not in logged:
            decisions.append((d, int(r[0]), r[3], r[2], r[5] or ""))
    last: dict[tuple[M, int], tuple] = {}
    for d, pid, uid, verdict, note in sorted(decisions, key=lambda x: x[0]):
        m = c.month_of(d)
        if m and not (uid and int(uid) in c.tests):
            last[(m, pid)] = (d, uid, verdict, note)
    for (m, pid), (d, uid, verdict, note) in last.items():
        who = frozenset([int(uid)]) if uid else frozenset()
        put("screened", d, pid, uids=who, by=uid, note=verdict + (f" — {note.strip()}" if note.strip() else ""))
        if verdict == "Rejected":
            put("rejected", d, pid, uids=who, by=uid, note=f"RMG — {note.strip()}")
        if uid and c.opp_of.get(pid):
            c.touched[(m, c.opp_of[pid])].add(int(uid))

    # ---- stage moves
    drop = {getattr(s, "value", s) for s in REJECTED_BUCKET}
    for pid, uid, frm, to, reason, d in c.moves:
        if to in _CUSTOMER_FORWARD and frm == "Customer_Screening":
            put("shortlisted", d, pid, by=uid, note=reason)
        if to == "Shortlisted":
            put("selected", d, pid, by=uid, note=reason)
        if to == "Sales_Screening" and uid and int(uid) not in c.tests:
            m = c.month_of(d)
            if m and c.opp_of.get(pid):
                c.touched[(m, c.opp_of[pid])].add(int(uid))
        if to in drop and frm in _AFTER_OFFER:
            put("dropouts", d, pid, by=uid, note=reason)
        if to in drop and to != "Self_Withdrawn":
            if to == "RMG_Rejected":
                side = "RMG"
            elif to == "Sales_Rejected" or frm == "Sales_Screening":
                side = "Sales"
            elif to.startswith("Customer") or frm.startswith("Customer") or frm in ("L1_Feedback", "L2_Feedback", "Shortlisted"):
                side = "Customer"
            elif frm in _AFTER_OFFER:
                side = "HR"
            elif frm in _RMG_STAGES_PRE:
                continue                      # TA's call before RMG cleared them
            else:
                side = "RMG"
            who = frozenset([int(uid)]) if side == "RMG" and uid else None
            put("rejected", d, pid, uids=who, by=uid, note=f"{side} — {reason}")

    for r in c.profiles:
        put("submitted", r[6], int(r[0]))
    # One candidacy, one offer: the day the terms were approved; else the offer row
    # (kept Pending in Orbit until the person JOINS, so only an accepted one
    # proves anything on its own); else the day HR recorded the offered CTC.
    offers: dict[int, tuple[date, str]] = {}
    for pid, _uid, frm, to, _reason, d in c.moves:
        if frm == "Customer_Approval" and to in _AFTER_OFFER and d:
            offers.setdefault(pid, (d, "Offer terms approved by Sales Head"))
    O = OfferHistory
    for pid, offered, accepted in db.execute(
            select(O.profile_id, O.offer_date, O.acceptance_date)
            .where(O.status == OfferStatus.ACCEPTED).order_by(O.id)).all():
        if offered or accepted:
            offers.setdefault(int(pid), (offered or accepted, "Offer accepted"))
    for r in c.profiles:
        if r[7]:
            offers.setdefault(int(r[0]), (day_of(r[7]), "Offered CTC recorded by HR"))
    for pid, (d, note) in offers.items():
        put("offers", d, pid, note=note)
    for j in _joined_rows(db):
        put("onboarded", j.joined_on, int(j.profile_id))


def _interview_metrics(c: _Ctx) -> None:
    from services.interview_rounds import CUSTOMER_ROUND_KINDS, NOT_HELD_STATUSES
    E = InterviewEvent
    rows = c.db.execute(select(
        E.id, E.profile_id, E.kind, E.scheduled_at, E.created_at, E.status, E.result, E.interviewer, E.employee_id,
        E.created_by, E.user_role).where(E.kind.in_((*_TECH_KINDS, *CUSTOMER_ROUND_KINDS)))).all()
    by_email = {u["email"]: i for i, u in c.users.items() if u["email"]}
    by_name = {_norm(u["name"]): i for i, u in c.users.items()}
    emp_ids = {r[8] for r in rows if r[8]}
    emp_user: dict[int, int] = {}
    for e in c.db.execute(select(Employee).where(Employee.id.in_(emp_ids or [-1]))).scalars():
        uid = e.user_id or by_email.get((e.email or "").strip().lower()) \
            or by_name.get(_norm(f"{e.first_name} {e.last_name or ''}"))
        if uid:
            emp_user[e.id] = int(uid)
    for _id, pid, kind, at, created, status, result, interviewer, emp, created_by, role in rows:
        if status in NOT_HELD_STATUSES:
            continue
        when = at or (created if result else None)
        if when is None:
            continue
        aware = when if when.tzinfo else when.replace(tzinfo=timezone.utc)
        if aware > c.book.now:
            continue
        d = day_of(when)
        m = c.month_of(d)
        if m is None:
            continue
        who = f" · {' '.join(interviewer.split())}" if interviewer else ""
        verdict = result or "feedback not recorded"
        if kind in CUSTOMER_ROUND_KINDS:
            c.book.add("customer_interviews", m, Rec(on=d, kind="p", id=int(pid), uids=c.owner(int(pid)),
                       note=f"{'Customer L2' if kind == 'Customer_L2' else 'Customer L1'}{who} · {verdict}"))
            continue
        uid = emp_user.get(emp) or by_name.get(_norm(interviewer))
        if uid is None and not (interviewer or "").strip() and created_by and (role or "") == "RMG":
            uid = int(created_by)             # RMG booked it with no name = themselves
        c.book.add("interviews", m, Rec(on=d, kind="p", id=int(pid), uids=frozenset([uid]) if uid else frozenset(), by=uid,
                   note=f"Technical {kind[:2]}{who} · {verdict}"))
        if uid and uid not in c.tests and c.opp_of.get(int(pid)):
            c.touched[(m, c.opp_of[int(pid)])].add(uid)


def _position_metrics(c: _Ctx) -> None:
    from services.hiring_dashboard import _joined_rows
    book, db = c.book, c.db
    R, L, Q = Requirement, RequirementActivityLog, RequirementPositionRequest
    reqs = db.execute(select(R.id, R.opportunity_id, R.no_of_positions, R.status, R.created_at,
                             R.engineering_reviewed_by).order_by(R.id)).all()
    events: dict[int, list] = defaultdict(list)
    for rid, action, comment, at in db.execute(
            select(L.requirement_id, L.action_type, L.comment, L.timestamp)
            .where(L.action_type.in_(tuple(_ACTIONS))).order_by(L.timestamp, L.id)).all():
        pair = event_states(action, comment)
        if pair and pair[0] != pair[1]:
            events[int(rid)].append((day_of(at), *pair))
    changes: dict[int, list] = defaultdict(list)
    for rid, before, at in db.execute(select(Q.requirement_id, Q.from_positions, Q.decided_at)
                                      .where(Q.status == "Approved", Q.decided_at.is_not(None))
                                      .order_by(Q.decided_at)).all():
        changes[int(rid)].append((day_of(at), int(before)))
    joined: dict[int, list[date]] = defaultdict(list)
    fills = []
    for j in _joined_rows(db):
        joined[j.opportunity_id].append(j.joined_on)
        fills.append(j)
    latest = {r[1]: r for r in reqs if r[1]}
    created_on = {r[1]: day_of(r[4]) for r in latest.values()}

    pending: dict[M, list[int]] = defaultdict(lambda: [0, 0])
    for rid, opp, heads, status, created, reviewer in reqs:
        rid, born = int(rid), day_of(created) or date(2000, 1, 1)
        now_state = state_of(getattr(status, "value", status))
        ev, ch = events.get(rid, []), changes.get(rid, [])
        who = frozenset([int(reviewer)]) if reviewer else frozenset()
        prev = state_at(born, now_state, ev, book.months[0].start - timedelta(days=1))
        for m in book.months:
            d = book.end_of(m)
            st = state_at(born, now_state, ev, d)
            if st is None:
                continue
            n = openings_at(int(heads or 1), ch, d)
            moved = max((e[0] for e in ev if e[2] == st and m.start <= e[0] <= d), default=d)
            if m.start <= born <= d:
                book.add("new_positions", m, Rec(on=born, kind="r", id=rid, n=n, uids=who))
            if book.known("closed", m):
                if st == "closed" and prev != "closed":
                    book.add("closed", m, Rec(on=moved, kind="r", id=rid, n=n, uids=who))
                if st in ("held", "cancelled") and prev not in ("held", "cancelled"):
                    book.add("held", m, Rec(on=moved, kind="r", id=rid, n=n, uids=who,
                                            note="On hold" if st == "held" else "Cancelled"))
            if st == "open":
                left = n - sum(1 for x in joined.get(opp, ()) if x <= d)
                if left > 0:
                    book.add("open_end", m, Rec(on=born, kind="r", id=rid, n=left, uids=who,
                                                note=f"{left} of {n} still to fill"))
            elif st == "pending":
                pending[m][0] += n
                pending[m][1] += 1
            prev = st
    book.pending_openings = {m: (v[0], v[1]) for m, v in pending.items()}

    for (m, opp), uids in c.touched.items():
        r = latest.get(opp)
        if r:
            book.add("worked_on", m, Rec(on=book.end_of(m), kind="r", id=int(r[0]), uids=frozenset(uids),
                                         n=openings_at(int(r[2] or 1), changes.get(int(r[0]), []), book.end_of(m))))

    firsts: dict[int, tuple[date, int]] = {}
    for p in c.profiles:
        if p[6] and p[1] and (p[1] not in firsts or p[6] < firsts[p[1]][0]):
            firsts[p[1]] = (p[6], int(p[0]))
    for opp, (d, pid) in firsts.items():
        born, m = created_on.get(opp), c.month_of(d)
        if born and m and d >= born:
            book.add("days_to_submit", m, Rec(on=d, kind="p", id=pid, uids=c.owner(pid), value=float((d - born).days),
                                              note=f"{(d - born).days} days from the position's creation"))
    for j in fills:
        born, m = created_on.get(j.opportunity_id), c.month_of(j.joined_on)
        if born and m and j.joined_on >= born:
            days = (j.joined_on - born).days
            book.add("days_to_fill", m, Rec(on=j.joined_on, kind="p", id=int(j.profile_id), uids=c.owner(int(j.profile_id)),
                                            value=float(days), note=f"{days} days from the position's creation"))


# ------------------------------------------------------------------ resources

def _resource_metrics(c: _Ctx) -> None:
    from services import bench_desk
    book, db = c.book, c.db
    emps = list(db.execute(select(Employee)).scalars().all())
    ids = [e.id for e in emps]
    assigns = bench_desk._assignments(db, ids)
    own = bench_desk._own_projects(db, ids)
    groups = bench_desk.memberships(db, ids)
    po_end = dict(db.execute(
        select(POProjectAllocation.project_id, sa.func.max(PurchaseOrder.end_date))
        .join(PurchaseOrder, PurchaseOrder.id == POProjectAllocation.po_id)
        .where(PurchaseOrder.end_date.is_not(None)).group_by(POProjectAllocation.project_id)).all())

    for e in emps:
        lwd = e.last_working_day
        m = c.month_of(lwd)
        if m:
            book.add("exits", m, Rec(on=lwd, kind="e", id=e.id, note="Last working day"))

    for m in book.months:
        d = book.end_of(m)
        for e in emps:
            start = bench_desk.karnex_start(e)
            if start and start > d and d < book.today:
                continue
            here = (e.last_working_day >= d) if e.last_working_day else bool(e.is_active)
            if not here or (d >= book.today and not e.is_active):
                continue
            mine = assigns.get(e.id, [])
            live = [a for a in mine if (a["start"] is None or a["start"] <= d) and (a["end"] is None or a["end"] >= d)]
            if d >= book.today:
                # Today: exactly the Bench & Deployed rule (`live_assignment_filter`).
                live = [a for a in mine if a["active"] and not a["exited"] and (a["exit_date"] is None or a["exit_date"] >= d)]
            if live:
                where = " · ".join(sorted({" / ".join(x for x in (a["customer"], a["project"]) if x) for a in live}))
                book.add("deployed", m, Rec(on=d, kind="e", id=e.id, note=where))
                limit = d + timedelta(days=ENDING_DAYS)

                def cover(*dates):
                    """The day this person's LAST project ends (None = runs on)."""
                    ends = []
                    for a in live:
                        known = [x for x in dates_of(a, *dates) if x and x >= d]
                        if not known:
                            return None
                        ends.append(min(known))
                    return max(ends)

                def dates_of(a, *keys):
                    return [po_end.get(a["project_id"]) if k == "po" else a[k] for k in keys]

                own_end = cover("end", "release_date")
                if own_end and own_end <= limit:
                    book.add("ending", m, Rec(on=own_end, kind="e", id=e.id, note=where))
                else:
                    with_po = cover("end", "release_date", "po")
                    if with_po and with_po <= limit:
                        book.po_ending[m] += 1
                continue
            g = groups.get(e.id)
            if g is not None and not g["counts_as_bench"]:
                continue
            spans = [(a["start"], a["end"]) for a in mine if a["start"] is None or a["start"] <= d]
            spans += [s for s in bench_desk.own_spans(own.get(e.id)) if s[0] is None or s[0] <= d]
            spans = [(s, None if x is None or x >= d else x) for s, x in spans]
            periods = bench_desk.bench_periods(start, spans, d)
            days = periods[-1]["days"] if periods and periods[-1]["end"] is None else None
            note = f"{days} days on the bench" if days else "On the bench"
            book.add("bench", m, Rec(on=d, kind="e", id=e.id, note=note, value=days))
            if (days or 0) > LONG_BENCH_DAYS:
                book.add("bench_long", m, Rec(on=d, kind="e", id=e.id, note=note, value=days))


# ------------------------------------------------------------------ people

def rmg_user_ids(db: Session) -> set[int]:
    from services.notify import _user_ids_in_role
    from services.requirement_assignments import inactive_user_ids
    return {int(i) for i in _user_ids_in_role(db, "RMG")} - inactive_user_ids(db)


#: One row per login Admin decided about: config {"show": true | false}.
NAME_KEY = "rmg_productivity_name"


def names_setting(db: Session) -> dict[str, set[int]]:
    """Admin's own changes to the list: names taken out, names put in."""
    out: dict[str, set[int]] = {"hidden": set(), "added": set()}
    for uid, cfg in db.execute(select(UserTablePreference.user_id, UserTablePreference.config)
                               .where(UserTablePreference.table_key == NAME_KEY)).all():
        show = cfg.get("show") if isinstance(cfg, dict) else None
        if show is not None:
            out["added" if show else "hidden"].add(int(uid))
    return out


def _people(c: _Ctx) -> list[dict]:
    """Every RMG login, plus anyone else who screened in the window (GM …),
    less the names Admin took out, plus the ones Admin put in. A name taken out
    only leaves the LIST: the work stays in the team's figures."""
    book = c.book
    role = rmg_user_ids(c.db)
    # Anyone who ever screened, not only in the months shown: a person picked in
    # one month must still open in another.
    seen = {int(r[3]) for r in c.profiles if r[3]}
    seen |= {u for rows in book.recs["screened"].values() for r in rows for u in r.uids}
    seen |= {u for e in book.entries.values() for u in e}
    book.auto_ids, book.rmg_ids = (role | seen) - c.tests, role
    own = names_setting(c.db)
    out = []
    for uid in (book.auto_ids | own["added"]) - own["hidden"] - c.tests:
        name = book.names.get(uid) or f"User #{uid}"
        out.append({"user_id": uid, "name": name, "is_rmg": uid in role, "put_in": uid in own["added"],
                    "figures": {k: book.value(k, book.month, uid) for k in PERSON_KEYS}})
    out.sort(key=lambda p: (-(p["figures"].get("screened") or 0), p["name"].lower()))
    return out


# ------------------------------------------------------------------ whose names are shown (Admin / CEO)

def names_page(db: Session, *, today: date | None = None, now: datetime | None = None) -> dict:
    """Every name that can be in the list, shown or taken out, and the other
    active logins Admin may put in."""
    from services.requirement_assignments import inactive_user_ids
    today = today or now_ist().date()
    book = build(db, M.of(today), today=today, now=now)
    own, off, users = names_setting(db), inactive_user_ids(db), _users(db)
    name = {i: u["name"] for i, u in users.items()}

    def row(uid: int) -> dict:
        return {"user_id": uid, "name": name.get(uid) or f"User #{uid}", "is_rmg": uid in book.rmg_ids,
                "login_off": uid in off, "automatic": uid in book.auto_ids, "shown": uid not in own["hidden"],
                "screened": book.to_date("screened", book.month, uid) or 0}
    listed = book.auto_ids | {i for i in own["added"] | own["hidden"] if i in name}
    rows = sorted((row(i) for i in listed), key=lambda r: (not r["shown"], not r["is_rmg"], r["name"].lower()))
    others = [{"user_id": i, "name": n} for i, n in name.items()
              if i not in listed and i not in off and not _is_test(n)]
    return {"people": rows, "others": sorted(others, key=lambda r: r["name"].lower()), "since": book.month.fy_start.label}


def save_names(db: Session, user, hidden: list[int], added: list[int]) -> dict:
    """Admin / CEO choose the names. Caller commits."""
    name = {i: u["name"] for i, u in _users(db).items()}
    out, inn = set(hidden or []), set(added or [])
    if (out | inn) - set(name):
        raise HTTPException(status_code=400, detail="One of these logins no longer exists. Open the list again.")
    if out & inn:
        raise HTTPException(status_code=400, detail="A name cannot be taken out and put in together")
    old = names_setting(db)
    rows = {int(r.user_id): r for r in db.execute(select(UserTablePreference).where(
        UserTablePreference.table_key == NAME_KEY)).scalars()}
    for uid, r in rows.items():
        if uid not in out | inn:
            db.delete(r)
    for uid in out | inn:
        cfg = {"show": uid in inn}
        if uid in rows:
            rows[uid].config = cfg
        else:
            db.add(UserTablePreference(user_id=uid, table_key=NAME_KEY, config=cfg))
    db.flush()
    words = lambda ids: ", ".join(sorted(name[i] for i in ids if i in name))  # noqa: E731
    changes = [f"{w}: {words(ids)}" for w, ids in (
        ("taken out", out - old["hidden"]), ("back in", (old["hidden"] - out) | (inn - old["added"])),
        ("no longer added", old["added"] - inn - out)) if ids]
    if changes:
        from services import access_audit
        access_audit.record(db, actor=user, action="settings.rmg_names", subject_type="setting",
                            subject_name="RMG Productivity names", summary="; ".join(changes), commit=False)
    return {"hidden": sorted(out), "added": sorted(inn)}


# ------------------------------------------------------------------ the page

def _row(book: Book, spec: dict, person: int | None) -> dict:
    key, m, p = spec["key"], book.month, book.month.shift(-1)
    value, previous = book.value(key, m, person), book.value(key, p, person)
    rows = book.list(key, m, person) if book.known(key, m) else []
    added = [{"user_id": u, "name": book.names.get(u) or f"User #{u}", "n": n} for u, n in book.added(key, m, person)]
    partial = book.partial_from(key, m)
    first = book.first_log.get(spec["log"]) if spec.get("log") else None
    sub = None
    if spec["section"] == "positions" and value is not None:
        sub = f"in {len(rows)} position{'' if len(rows) == 1 else 's'}"
        if key == "open_end":
            heads, count = book.pending_openings.get(m, (0, 0))
            if heads and person is None:
                sub += f" · {heads} more waiting for RMG approval ({count} position{'' if count == 1 else 's'})"
    elif key in ("interviews", "customer_interviews"):
        missing = sum(1 for r in rows if r.note.endswith("feedback not recorded"))
        sub = f"{missing} without feedback" if missing else None
    elif key == "ending" and value is not None and book.po_ending.get(m):
        n = book.po_ending[m]
        sub = f"{n} more where only the purchase order ends"
    elif spec["rule"] == "avg" and rows:
        sub = f"over {len(rows)} {'position' if key == 'days_to_submit' else 'candidate'}{'' if len(rows) == 1 else 's'}"
    elif spec.get("manual") and value is None:
        sub = "Not added yet"
    if person is not None and spec.get("team"):
        sub = "whole team" + (f" · {sub}" if sub else "")
    return {
        "key": key, "section": spec["section"], "label": spec["label"], "hint": spec["hint"], "rule": spec["rule"],
        "good": spec["good"], "unit": spec.get("unit"), "manual": bool(spec.get("manual")), "can_add": bool(spec.get("add")),
        "team_only": bool(spec.get("team")),
        "value": value, "previous": previous,
        "change": round(value - previous, 1) if value is not None and previous is not None else None,
        "to_date": book.to_date(key, m, person),
        "in_orbit": None if spec.get("manual") or spec["rule"] == "avg" or value is None else sum(r.n for r in rows),
        "added": added, "rows": len(rows), "sub": sub,
        "from": partial.isoformat() if partial else None,
        "available": book.known(key, m),
        # "To date" is meant from April; say so when the record began later.
        "since": first.isoformat() if first and first > m.fy_start.start and spec["rule"] != "end" else None,
    }


def _ratios(book: Book, person: int | None) -> list[dict]:
    m, p = book.month, book.month.shift(-1)

    def so_far(num: str, den: str) -> float | None:
        """Only the months both figures exist for, else the ratio is skewed."""
        both = [(book.value(num, x, person), book.value(den, x, person))
                for x in months_between(m.fy_start, m)]
        both = [b for b in both if None not in b]
        return pct(sum(a for a, _ in both), sum(b for _, b in both))
    out = []
    for r in RATIOS:
        now_, before = (pct(book.value(r["num"], x, person), book.value(r["den"], x, person)) for x in (m, p))
        out.append({**r, "value": now_, "previous": before,
                    "change": round(now_ - before, 1) if now_ is not None and before is not None else None,
                    "to_date": so_far(r["num"], r["den"]),
                    "of": [book.value(r["num"], m, person), book.value(r["den"], m, person)]})
    return out


def _reasons(book: Book, person: int | None) -> dict:
    by: dict[str, dict] = {}
    sides: dict[str, int] = defaultdict(int)
    rows = book.list("rejected", book.month, person)
    for r in rows:
        side, _, text = r.note.partition(" — ")
        sides[side] += 1
        slot = by.setdefault(reason_of(text), {"count": 0, "sides": defaultdict(int)})
        slot["count"] += 1
        slot["sides"][side] += 1
    items = [{"reason": k, "count": v["count"], "sides": dict(v["sides"]), "share": pct(v["count"], len(rows))}
             for k, v in by.items()]
    items.sort(key=lambda x: (x["reason"] in ("Other", "No reason written"), -x["count"], x["reason"]))
    return {"total": len(rows), "sides": dict(sides), "items": items}


def _entry_out(book: Book, uid: int, e: dict) -> dict:
    return {"user_id": uid, "name": book.names.get(uid) or f"User #{uid}", "numbers": e["numbers"], "notes": e["notes"],
            "saved_by": e.get("saved_by"), "saved_at": e.get("saved_at")}


def check_person(book: Book, person: int | None) -> int | None:
    if person is None:
        return None
    if person not in {p["user_id"] for p in book.people}:
        raise HTTPException(status_code=404, detail="That person is not in the RMG team")
    return person


def report(db: Session, month: str | None, person: int | None, user, *, today: date | None = None,
           now: datetime | None = None) -> dict:
    today = today or now_ist().date()
    book = build(db, M.parse(month, today), today=today, now=now)
    check_person(book, person)
    return payload(book, person, user)


def payload(book: Book, person: int | None, user) -> dict:
    m = book.month
    admin = bool(getattr(user, "is_admin", False))
    me = getattr(user, "id", None)
    trend = [{"month": x.key, "label": x.label, **{k: book.value(k, x, person) for k in TREND_KEYS}}
             for x in book.months if x >= m.shift(-(TREND_MONTHS - 1))]
    entries = [_entry_out(book, u, e) for u, e in sorted(book.entries.get(m, {}).items())
               if person is None or u == person]
    return {
        "month": m.key, "label": m.label, "previous_label": m.shift(-1).label, "since_label": m.fy_start.label,
        "running": m.last >= book.today, "as_of": book.end_of(m).isoformat(), "current_month": M.of(book.today).key,
        "person_id": person, "person": book.names.get(person) if person else None,
        "sections": SECTIONS, "metrics": [_row(book, s, person) for s in METRICS], "ratios": _ratios(book, person),
        "trend": trend, "people": book.people, "reasons": _reasons(book, person),
        "note_fields": NOTE_FIELDS, "entries": entries,
        "can_manage_names": admin,
        "can_add_for": [p["user_id"] for p in book.people if admin or p["user_id"] == me],
        "log_starts": {k: v.isoformat() if v else None for k, v in book.first_log.items()},
    }


# ------------------------------------------------------------------ the list behind a number

def details(db: Session, metric: str, month: str | None, person: int | None, scope: str = "month",
            *, today: date | None = None, now: datetime | None = None) -> dict:
    """The records behind one figure. `scope` month | previous | to_date."""
    if metric not in BY_KEY:
        raise HTTPException(status_code=400, detail="Unknown figure")
    if scope not in ("month", "previous", "to_date"):
        raise HTTPException(status_code=400, detail="scope must be month, previous or to_date")
    today = today or now_ist().date()
    book = build(db, M.parse(month, today), today=today, now=now)
    check_person(book, person)
    spec, m = BY_KEY[metric], book.month
    if scope == "previous":
        span = [m.shift(-1)]
    elif scope == "to_date" and spec["rule"] != "end":
        span = months_between(m.fy_start, m)
    else:
        span = [m]
    span = [x for x in span if book.known(metric, x)]
    rows = [r for x in reversed(span) for r in book.list(metric, x, person)]
    total = (book.to_date(metric, m, person) if scope == "to_date" else book.value(metric, span[0], person)) if span else None
    return {
        "metric": metric, "label": spec["label"], "hint": spec["hint"], "scope": scope, "rule": spec["rule"],
        "unit": spec.get("unit"), "total": total, "openings": spec["section"] == "positions",
        "period": span[0].label if len(span) == 1 else f"{span[0].label} to {span[-1].label}" if span else m.label,
        "added": [{"month": x.label, "name": book.names.get(u) or f"User #{u}", "n": n}
                  for x in span for u, n in book.added(metric, x, person)],
        "rows": _dress(db, book, rows),
    }


def _dress(db: Session, book: Book, rows: list[Rec]) -> list[dict]:
    from services.candidate_names import full_name
    pids, rids = {r.id for r in rows if r.kind == "p"}, {r.id for r in rows if r.kind == "r"}
    eids, cids = {r.id for r in rows if r.kind == "e"}, {r.id for r in rows if r.kind == "c"}
    P: dict[int, dict] = {}
    if pids:
        for pid, cand, opp_id, title, cust in db.execute(
                select(CandidateProfile.id, Candidate, Opportunity.opp_id, Opportunity.title, Customer.name)
                .outerjoin(Candidate, Candidate.id == CandidateProfile.candidate_id)
                .outerjoin(Opportunity, Opportunity.id == CandidateProfile.opportunity_id)
                .outerjoin(Customer, Customer.id == Opportunity.customer_id)
                .where(CandidateProfile.id.in_(pids))).all():
            P[int(pid)] = {"title": full_name(cand) if cand else f"Candidate #{pid}", "path": f"profiles/{pid}",
                           "position": " · ".join(x for x in (opp_id, title) if x), "customer": cust}
    R: dict[int, dict] = {}
    if rids:
        for rid, title, opp_pk, opp_id, cust in db.execute(
                select(Requirement.id, Requirement.title, Opportunity.id, Opportunity.opp_id, Customer.name)
                .outerjoin(Opportunity, Opportunity.id == Requirement.opportunity_id)
                .outerjoin(Customer, Customer.id == Requirement.customer_id).where(Requirement.id.in_(rids))).all():
            R[int(rid)] = {"title": title or f"Position #{rid}", "path": f"opportunities/{opp_pk}" if opp_pk else f"requirements/{rid}",
                           "position": opp_id, "customer": cust}
    E = {e.id: {"title": f"{e.first_name} {e.last_name or ''}".strip(), "path": f"employees/{e.id}",
                "position": e.employee_code, "customer": None}
         for e in db.execute(select(Employee).where(Employee.id.in_(eids or [-1]))).scalars()}
    C = {i: {"title": n, "path": f"customers/{i}", "position": None, "customer": None}
         for i, n in db.execute(select(Customer.id, Customer.name).where(Customer.id.in_(cids or [-1]))).all()}
    maps = {"p": P, "r": R, "e": E, "c": C}
    return [{**maps[r.kind].get(r.id, {"title": f"#{r.id}", "path": None, "position": None, "customer": None}),
             "id": r.id, "kind": r.kind, "on": r.on.isoformat(), "n": r.n, "note": r.note or None,
             "by": book.names.get(int(r.by)) if r.by else None} for r in rows]


# ------------------------------------------------------------------ what RMG types

def save_entry(db: Session, user, month: str, person: int | None, numbers: dict, notes: dict,
               *, today: date | None = None) -> dict:
    """RMG saves their own month; Admin / CEO may correct any RMG person's.
    Caller commits. A blank number removes it; 0 is kept ("we had none")."""
    today = today or now_ist().date()
    if not month:
        raise HTTPException(status_code=400, detail="Pick the month")
    m = M.parse(month, today)
    admin = bool(getattr(user, "is_admin", False))
    uid = int(person or user.id)
    if uid != user.id and not admin:
        raise HTTPException(status_code=403, detail="You can add figures to your own report only")
    if uid not in rmg_user_ids(db) and not (admin and uid != user.id and uid in _users(db)):
        raise HTTPException(status_code=400, detail="Pick the RMG person whose report this is")
    clean: dict[str, int] = {}
    for k, v in (numbers or {}).items():
        if k not in ADDABLE:
            raise HTTPException(status_code=400, detail=f"'{k}' cannot be added by hand")
        if v is None or v == "":
            continue
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= MAX_COUNT:
            raise HTTPException(status_code=400, detail=f"{BY_KEY[k]['label']}: type a whole number from 0 to {MAX_COUNT}")
        clean[k] = v
    labels = {f["key"]: f["label"] for f in NOTE_FIELDS}
    text: dict[str, str] = {}
    for k, v in (notes or {}).items():
        if k not in labels:
            raise HTTPException(status_code=400, detail="Unknown note")
        s = str(v or "").strip()
        if len(s) > MAX_NOTE:
            raise HTTPException(status_code=400, detail=f"{labels[k]}: keep it under {MAX_NOTE} characters")
        if s:
            text[k] = s
    key = ENTRY_PREFIX + m.key
    row = db.execute(select(UserTablePreference).where(
        UserTablePreference.user_id == uid, UserTablePreference.table_key == key)).scalar_one_or_none()
    cfg = {"numbers": clean, "notes": text, "saved_by": getattr(user, "full_name", None) or getattr(user, "username", None),
           "saved_at": datetime.now(timezone.utc).isoformat()}
    if row is None:
        db.add(UserTablePreference(user_id=uid, table_key=key, config=cfg))
    else:
        row.config = cfg
    db.flush()
    return {"month": m.key, "user_id": uid, **cfg}


# ------------------------------------------------------------------ Excel, in the sheet's layout

def workbook(book: Book, person: int | None) -> bytes:
    from io import BytesIO

    from openpyxl.worksheet.properties import PageSetupProperties
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, Reference
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    navy, soft = PatternFill("solid", fgColor="1E3A8A"), PatternFill("solid", fgColor="DBEAFE")
    white, bold = Font(bold=True, color="FFFFFF"), Font(bold=True)
    line = Side(style="thin", color="CBD5E1")
    box = Border(left=line, right=line, top=line, bottom=line)
    m, who = book.month, book.names.get(person) if person else "RMG team"

    def safe(v):
        # openpyxl reads only a leading "=" as a formula; "- close 5" stays as typed.
        return "'" + v if isinstance(v, str) and v[:1] == "=" else v

    wb = Workbook()
    ws = wb.active
    ws.title = "Dashboard"
    ws["A1"], ws["A2"] = "Monthly Status & Progress Report", who
    ws["A3"] = f"Month: {m.label}" + (f" (up to {book.end_of(m):%d %b})" if m.last > book.today else "")
    ws["A1"].font, ws["A2"].font = Font(bold=True, size=16, color="1E3A8A"), Font(bold=True, size=12)
    row = 5

    def header(cells):
        nonlocal row
        for i, t in enumerate(cells, 1):
            cell = ws.cell(row=row, column=i, value=t)
            cell.fill, cell.font, cell.border = navy, white, box
            cell.alignment = Alignment(horizontal="left" if i in (1, 6) else "center", vertical="center", wrap_text=True)
        row += 1

    def line_out(cells, fmt="0"):
        nonlocal row
        for i, v in enumerate(cells, 1):
            cell = ws.cell(row=row, column=i, value=safe(v) if v is not None else "—")
            cell.border = box
            cell.alignment = Alignment(horizontal="left" if i in (1, 6) else "center", vertical="top", wrap_text=True)
            if isinstance(v, (int, float)):
                cell.number_format = fmt
        row += 1

    header(["Metric", m.label, m.shift(-1).label, "Change", f"To date (since {m.fy_start.label})", "Remarks"])
    lines = {s["key"]: _row(book, s, person) for s in METRICS}
    for sec in SECTIONS:
        ws.cell(row=row, column=1, value=sec["label"])
        for i in range(1, 7):
            ws.cell(row=row, column=i).fill, ws.cell(row=row, column=i).font = soft, bold
        row += 1
        for s in METRICS:
            if s["section"] != sec["key"]:
                continue
            r = lines[s["key"]]
            remark = [r["sub"]] if r["sub"] and r["sub"] != "Not added yet" else []
            if r["added"] and not r["manual"]:
                remark.append(f"{r['in_orbit']} in Orbit + " + ", ".join(f"{a['n']} added by {a['name']}" for a in r["added"]))
            if not r["available"]:
                remark.append("No history in Orbit for this month")
            name = "Open positions today" if s["key"] == "open_end" and m.last > book.today else r["label"]
            line_out([name, r["value"], r["previous"], r["change"], r["to_date"], " · ".join(remark) or ""],
                     "0.0" if s["rule"] == "avg" else "0")
    ws.cell(row=row, column=1, value="Conversion ratios (%)")
    for i in range(1, 7):
        ws.cell(row=row, column=i).fill, ws.cell(row=row, column=i).font = soft, bold
    row += 1
    for r in _ratios(book, person):
        line_out([r["label"], r["value"], r["previous"], r["change"], r["to_date"], ""], "0.0")

    row += 1
    header(["Main rejection reasons", "Profiles"])
    for it in _reasons(book, person)["items"]:
        line_out([it["reason"], it["count"]])
    row += 1
    header(["Notes", ""])
    for f in NOTE_FIELDS:
        texts = [(book.names.get(u) or f"User #{u}", e["notes"].get(f["key"])) for u, e in book.entries.get(m, {}).items()
                 if (person is None or u == person) and e["notes"].get(f["key"])]
        ws.cell(row=row, column=1, value=f["label"]).font = bold
        ws.cell(row=row, column=1).alignment = Alignment(vertical="top")
        ws.merge_cells(start_row=row, start_column=2, end_row=row, end_column=6)
        body = "\n".join(f"{n}: {t}" if person is None else t for n, t in texts)
        cell = ws.cell(row=row, column=2, value=safe(body))
        cell.alignment = Alignment(wrap_text=True, vertical="top")
        ws.row_dimensions[row].height = max(30, 15 * (body.count("\n") + 1 + len(body) // 90))
        row += 1
    for col, w in zip("ABCDEF", (40, 14, 14, 12, 18, 52)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "B6"

    # ---- every month of the chart, as the sheet's "Monthly Data"
    md = wb.create_sheet("Monthly Data")
    span = [x for x in book.months if x >= m.shift(-(TREND_MONTHS - 1))]
    md.append(["Metric", *[x.label for x in span]])
    at = {}
    for s in METRICS:
        md.append([s["label"], *[book.value(s["key"], x, person) for x in span]])
        at[s["key"]] = md.max_row
    for cell in md[1]:
        cell.fill, cell.font = navy, white
    md.column_dimensions["A"].width = 40
    for i in range(2, len(span) + 2):
        md.column_dimensions[get_column_letter(i)].width = 11
    md.freeze_panes = "B2"

    chart = BarChart()
    chart.type, chart.title, chart.height, chart.width = "col", "Monthly trend (last 12 months)", 9, 24
    for k in ("submitted", "selected", "onboarded"):
        chart.add_data(Reference(md, min_col=1, max_col=len(span) + 1, min_row=at[k]), from_rows=True, titles_from_data=True)
    chart.set_categories(Reference(md, min_col=2, max_col=len(span) + 1, min_row=1))
    for s, color in zip(chart.series, ("3B82F6", "D97706", "0D9488")):
        s.graphicalProperties.solidFill = color
    chart.x_axis.delete = chart.y_axis.delete = False
    ws.add_chart(chart, "H5")

    if person is None:
        pp = wb.create_sheet("Person by person")
        pp.append(["Name", *[BY_KEY[k]["label"] for k in PERSON_KEYS]])
        for p in book.people:
            pp.append([safe(p["name"]), *[p["figures"][k] for k in PERSON_KEYS]])
        for cell in pp[1]:
            cell.fill, cell.font = navy, white
            cell.alignment = Alignment(wrap_text=True, vertical="center", horizontal=None if cell.column == 1 else "right")
        for i in range(1, len(PERSON_KEYS) + 2):
            pp.column_dimensions[get_column_letter(i)].width = 26 if i == 1 else 15

    how = wb.create_sheet("How it is counted")
    how.append(["Metric", "How it is counted"])
    for s in METRICS:
        how.append([s["label"], s["hint"]])
    for cell in how[1]:
        cell.fill, cell.font = navy, white
    how.column_dimensions["A"].width, how.column_dimensions["B"].width = 40, 110
    for r in how.iter_rows(min_row=2):
        r[0].alignment = Alignment(vertical="top")
        r[1].alignment = Alignment(wrap_text=True, vertical="top")
    buf = BytesIO()
    for sheet in wb.worksheets:  # one page wide when printed or saved as PDF
        sheet.page_setup.orientation, sheet.page_setup.paperSize = "landscape", 9
        sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight = 1, 0
        sheet.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    wb.save(buf)
    return buf.getvalue()


# ------------------------------------------------------------------ needs action now

ATTENTION = ("screening", "results", "feedback", "decide", "ai_failed", "route", "approvals", "jd")


def attention(db: Session, user) -> list[dict]:
    """What is waiting for RMG today — the RMG Desk's own task list, so the two
    screens cannot disagree."""
    from services.rmg_tasks import screener_tasks
    cats = {c["key"]: c for c in screener_tasks(db, user)["categories"]}
    out = [{"key": k, "label": cats[k]["label"], "hint": cats[k]["hint"], "count": cats[k]["count"],
            "path": f"screening-desk?task={k}"} for k in ATTENTION if k in cats]
    return out
