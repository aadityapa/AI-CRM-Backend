"""Stop every email to chosen logins (14 Dec 2026).

User ask: "we have some logins — test accounts — we need to stop the ZeptoMail
email for them; give one thing in Admin where I can choose which login stops
emails."

The switch is the existing per-login flag `user_notify_prefs.email_paused`
(Access Control ▸ Users ▸ Emails). Until now it only stopped mail that went
through `services/notify` with the login's id; mail addressed by plain email
(direct `queue_email` calls, candidate mail, password reset, interview invites)
still reached the mailbox. This module makes the flag airtight by ADDRESS:

* `blocked_addresses(db)` — lower-cased mailboxes of every stopped login: its
  login email / username-as-email, and the official + personal mailbox of the
  Employees record linked to it (`employees.user_id`). Cached `CACHE_S`
  seconds per process; `invalidate()` after a change.
* `is_blocked(address, db=None)` — checked by `email_outbox.queue_email`
  (nothing is queued), `email_outbox.drain_once` (a message queued before the
  stop is marked skipped) and `email_smtp.send_email` (the last door every
  message passes, inline sends included).

Never raises; a failure to read the list blocks nothing (a mail problem must
never stop the application, and a bad read must never silence everyone).
"""
from __future__ import annotations

import logging
import re
import threading
import time

import sqlalchemy as sa

log = logging.getLogger("karnex.email_block")

CACHE_S = 30
_LOCK = threading.Lock()
_CACHE: dict = {"at": 0.0, "addrs": frozenset()}

#: Names / addresses that look like a test login — offered first in the dialog.
TEST_HINT = re.compile(r"(^|[^a-z])(test|demo|dummy|sample|qa)([^a-z]|$)", re.IGNORECASE)

_SQL = sa.text(
    "SELECT lower(r.email), lower(r.username) FROM user_notify_prefs p "
    "JOIN registration_data r ON r.id = p.user_id WHERE p.email_paused = :t"
)
_SQL_EMP = sa.text(
    "SELECT lower(e.email), lower(e.personal_email) FROM employees e "
    "JOIN user_notify_prefs p ON p.user_id = e.user_id WHERE p.email_paused = :t"
)


def clean(address: str | None) -> str:
    """One mailbox, trimmed and lower-cased; '' when it is not an address. PURE."""
    a = (address or "").strip().lower()
    if "<" in a and ">" in a:               # "Name <a@b.c>"
        a = a[a.rfind("<") + 1:a.rfind(">")].strip()
    return a if "@" in a else ""


def collect(rows) -> frozenset[str]:
    """Every address in the query rows (any column). PURE."""
    out = set()
    for row in rows or []:
        for v in row:
            a = clean(v)
            if a:
                out.add(a)
    return frozenset(out)


def looks_like_test(*values: str | None) -> bool:
    """A name or address that reads like a test / demo account. PURE."""
    return any(v and TEST_HINT.search(str(v)) for v in values)


def _read(db) -> frozenset[str]:
    with db.begin_nested():
        rows = list(db.execute(_SQL, {"t": True}).all())
        try:
            with db.begin_nested():
                rows += list(db.execute(_SQL_EMP, {"t": True}).all())
        except Exception:  # noqa: BLE001 — an older database without employees.user_id
            log.debug("email_block: employee mailboxes not read", exc_info=True)
    return collect(rows)


def blocked_addresses(db=None) -> frozenset[str]:
    now = time.monotonic()
    with _LOCK:
        if now - _CACHE["at"] < CACHE_S:
            return _CACHE["addrs"]
    addrs: frozenset[str] = frozenset()
    try:
        if db is not None:
            addrs = _read(db)
        else:
            from crm_db import get_session_factory
            session = get_session_factory()()
            try:
                addrs = _read(session)
                session.rollback()
            finally:
                session.close()
    except Exception:  # noqa: BLE001
        log.warning("email_block: could not read the stopped logins — nothing blocked", exc_info=True)
        return frozenset()
    with _LOCK:
        _CACHE.update(at=now, addrs=addrs)
    return addrs


def invalidate() -> None:
    with _LOCK:
        _CACHE.update(at=0.0, addrs=frozenset())


def is_blocked(address: str | None, db=None) -> bool:
    a = clean(address)
    if not a:
        return False
    try:
        return a in blocked_addresses(db)
    except Exception:  # noqa: BLE001
        return False
