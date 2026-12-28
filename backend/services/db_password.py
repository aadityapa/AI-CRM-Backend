"""The database password changes by itself (28 Dec 2026).

On the server Amazon RDS renews the master password every 7 days. The app reads
it once, when it starts, so from the next renewal every NEW connection was
refused until somebody restarted it.

`install()` wraps `psycopg2.connect` — the one call under SQLAlchemy, the login
pool and the AI-call log. When the server answers "password authentication
failed" for OUR database user, the current password is read again with the same
helper that starts the app (`/usr/local/bin/karnex-dbpass`) and the connection
is tried once more. Nothing else changes: where the helper does not exist (a
PC, the tests) `install()` does nothing. The password is never logged.
"""
from __future__ import annotations

import logging
import os
import subprocess
import threading
import time

logger = logging.getLogger("karnex.db.password")

HELPER = "/usr/local/bin/karnex-dbpass"
#: A refused password is looked up again at most this often.
RETRY_S = 10
_lock = threading.Lock()
_current: str | None = None      # the password that replaced the start-up one
_read_at = 0.0


def _helper() -> str:
    return (os.getenv("KARNEX_DBPASS_CMD") or HELPER).strip()


def _read_password() -> str:
    try:
        done = subprocess.run([_helper()], capture_output=True, text=True, timeout=15, check=False)
        return done.stdout.strip() if done.returncode == 0 else ""
    except Exception as err:  # noqa: BLE001 - the caller reports the refused login
        logger.warning("db.password_read_failed", extra={"event": "db.password_read_failed", "error": type(err).__name__})
        return ""


def _refresh(refused: str) -> str | None:
    """The password to try instead of `refused`, or None when there is no other."""
    global _current, _read_at
    with _lock:
        if _current and _current != refused:
            return _current          # another thread has already read it
        if time.monotonic() - _read_at < RETRY_S and _read_at:
            return None
        _read_at = time.monotonic()
        fresh = _read_password()
        if not fresh or fresh == refused:
            return None
        _current = fresh
        logger.warning("db.password_renewed", extra={"event": "db.password_renewed"})
        return fresh


def install() -> bool:
    """Wrap `psycopg2.connect` once. False when there is nothing to do here."""
    import psycopg2
    from psycopg2.extensions import make_dsn, parse_dsn

    if getattr(psycopg2.connect, "_karnex", False):
        return True
    if not os.path.exists(_helper()):
        return False
    real = psycopg2.connect

    def connect(dsn=None, connection_factory=None, cursor_factory=None, **kwargs):
        def go(d, kw):
            return real(d, connection_factory=connection_factory, cursor_factory=cursor_factory, **kw)

        try:
            parts = parse_dsn(make_dsn(dsn, **{k: v for k, v in kwargs.items() if k != "async_"}))
        except Exception:  # noqa: BLE001 - let the driver say what is wrong with it
            return go(dsn, kwargs)
        ours = bool(parts.get("password")) and parts.get("user") == (os.getenv("DB_USER") or "").strip() \
            and parts.get("host") == (os.getenv("DB_HOST") or "").strip()
        if not ours:
            return go(dsn, kwargs)
        used = _current or parts["password"]
        try:
            return go(dsn, {**kwargs, "password": used}) if used != parts["password"] else go(dsn, kwargs)
        except psycopg2.OperationalError as err:
            if "password authentication failed" not in str(err):
                raise
            fresh = _refresh(used)
            if not fresh:
                raise
            return go(dsn, {**kwargs, "password": fresh})

    connect._karnex = True  # type: ignore[attr-defined]
    psycopg2.connect = connect
    return True
