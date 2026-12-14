"""14 Dec 2026 — stopping every email to chosen logins (services/email_block.py)."""
from services import email_block as eb


def test_clean_and_collect_read_every_mailbox():
    assert eb.clean("  Test.User@Karnex.in ") == "test.user@karnex.in"
    assert eb.clean('"Test" <qa1@karnex.in>') == "qa1@karnex.in"
    assert eb.clean("tester") == ""
    rows = [("a@x.in", "a"), (None, "B@X.IN"), ("a@x.in", None)]
    assert eb.collect(rows) == frozenset({"a@x.in", "b@x.in"})


def test_is_blocked_uses_the_cached_list(monkeypatch):
    monkeypatch.setattr(eb, "blocked_addresses", lambda db=None: frozenset({"qa1@karnex.in"}))
    assert eb.is_blocked("QA1@karnex.in")
    assert not eb.is_blocked("real.person@karnex.in")
    assert not eb.is_blocked("")


def test_a_failed_read_blocks_nothing(monkeypatch):
    eb.invalidate()

    class Broken:
        def begin_nested(self):
            raise RuntimeError("db down")

    assert eb.blocked_addresses(Broken()) == frozenset()
    assert not eb.is_blocked("qa1@karnex.in", Broken())


def test_looks_like_test():
    assert eb.looks_like_test("Test TA", None)
    assert eb.looks_like_test(None, "demo.sales@karnex.in")
    assert eb.looks_like_test("QA Account")
    assert not eb.looks_like_test("Pavan Sanap", "pavan.sanap@karnex.in")
    assert not eb.looks_like_test("Testimony Rao")
