"""A renewed database password is picked up without a restart (services/db_password)."""
import psycopg2
import pytest

from services import db_password as dp


class _Server:
    """Stands in for psycopg2.connect: refuses every password but the live one."""

    def __init__(self, live):
        self.live, self.tried = live, []

    def __call__(self, dsn=None, connection_factory=None, cursor_factory=None, **kw):
        from psycopg2.extensions import make_dsn, parse_dsn
        parts = parse_dsn(make_dsn(dsn, **kw))
        self.tried.append(parts["password"])
        if parts["password"] != self.live:
            raise psycopg2.OperationalError('FATAL:  password authentication failed for user "app"')
        return "connected"


@pytest.fixture
def server(monkeypatch, tmp_path):
    helper = tmp_path / "helper"
    helper.write_text("")
    monkeypatch.setenv("KARNEX_DBPASS_CMD", str(helper))
    monkeypatch.setenv("DB_USER", "app")
    monkeypatch.setenv("DB_HOST", "db")
    srv = _Server("old")
    monkeypatch.setattr(psycopg2, "connect", srv)
    monkeypatch.setattr(dp, "_current", None)
    monkeypatch.setattr(dp, "_read_at", 0.0)
    monkeypatch.setattr(dp, "_read_password", lambda: srv.live)
    assert dp.install() and dp.install()  # wrapping twice is harmless
    return srv


DSN = "postgresql://app:old@db:5432/x"


def test_new_password_is_used_after_a_refusal_and_remembered(server):
    assert psycopg2.connect(DSN) == "connected"
    server.live = "n[e#w@2"
    assert psycopg2.connect(DSN) == "connected"
    server.tried.clear()
    assert psycopg2.connect(dsn=DSN) == "connected"
    assert psycopg2.connect(host="db", user="app", password="old", dbname="x") == "connected"
    assert server.tried == ["n[e#w@2", "n[e#w@2"]


def test_another_user_or_another_error_is_left_alone(server, monkeypatch):
    server.live = "new"
    monkeypatch.setattr(dp, "_read_password", lambda: pytest.fail("must not be read"))
    with pytest.raises(psycopg2.OperationalError):
        psycopg2.connect("postgresql://someone:old@db:5432/x")


def test_nothing_is_wrapped_without_the_helper(monkeypatch):
    monkeypatch.setenv("KARNEX_DBPASS_CMD", "/no/such/file")
    plain = lambda *a, **k: None  # noqa: E731
    monkeypatch.setattr(psycopg2, "connect", plain)
    assert dp.install() is False and psycopg2.connect is plain


def test_interview_page_modules_are_rechecked_after_a_deploy():
    """/js/*.js is asked for again each time — an old module never runs beside new ones."""
    from fastapi.testclient import TestClient

    import main
    r = TestClient(main.app).get("/js/candidate.js")
    assert r.headers.get("cache-control") == "no-cache"
