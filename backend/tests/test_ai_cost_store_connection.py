"""AI Costs reads the AI-call log through the login pool; a sign-in failure is
said plainly, never with the database host (25 Nov 2026)."""
import prompt_logger
from routers.crm.ai_costs import STORE_UNREACHABLE, is_connection_failure


class _FakeConn:
    closed = 0

    def __init__(self):
        self.rolled = 0

    def rollback(self):
        self.rolled += 1

    def cursor(self):
        return "cursor"


class _FakePool:
    def __init__(self):
        self.conn = _FakeConn()
        self.given = 0
        self.back = []

    def getconn(self):
        self.given += 1
        return self.conn

    def putconn(self, conn, close=False):
        self.back.append((conn, close))


def test_postgres_connections_are_borrowed_from_the_login_pool(monkeypatch):
    pool = _FakePool()
    import auth_db
    monkeypatch.setattr(auth_db, "_get_pg_pool", lambda dsn: pool)
    conn = prompt_logger._connect("postgresql://u:p@h:5432/db")
    assert conn.cursor() == "cursor"          # behaves like the connection
    conn.close()
    assert pool.given == 1 and pool.back == [(pool.conn, False)]
    conn.close()                              # a second close is harmless
    assert len(pool.back) == 1


def test_a_sign_in_failure_is_recognised_and_worded_without_the_host():
    class OperationalError(Exception):
        pass
    exc = OperationalError('connection to server at "karnex-db.x.rds.amazonaws.com", port 5432 failed: '
                           'FATAL: password authentication failed for user "karnex_app"')
    assert is_connection_failure(exc)
    assert not is_connection_failure(OperationalError("syntax error at or near SELECT"))
    assert not is_connection_failure(ValueError("connection to server"))
    assert "amazonaws" not in STORE_UNREACHABLE and "karnex_app" not in STORE_UNREACHABLE
