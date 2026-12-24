"""22 Dec 2026 — a backup mail server (Amazon SES) behind the main one (ZeptoMail)."""
import smtplib

import pytest

import email_smtp as em


@pytest.fixture(autouse=True)
def env(monkeypatch):
    for k in ("SMTP_PREFER",):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SMTP_ENABLED", "true")
    monkeypatch.setenv("SMTP_HOST", "smtp.zeptomail.in")
    monkeypatch.setenv("SMTP_USER", "emailapikey")
    monkeypatch.setenv("SMTP_PASSWORD", "zp")
    monkeypatch.setenv("SMTP_FROM", "noreply@karnex.in")
    monkeypatch.setenv("SMTP_BACKUP_HOST", "email-smtp.ap-south-1.amazonaws.com")
    monkeypatch.setenv("SMTP_BACKUP_USER", "AKIAXX")
    monkeypatch.setenv("SMTP_BACKUP_PASSWORD", "ses")
    em._cooldown_until.clear()
    monkeypatch.setattr("services.email_block.is_blocked", lambda *_: False, raising=False)
    yield
    em._cooldown_until.clear()


class FakeSMTP:
    sent: list = []
    refuse: dict = {}

    def __init__(self, host, port, timeout=30, **_):
        self.host = host

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self, **_):
        pass

    def login(self, user, pwd):
        pass

    def sendmail(self, frm, to, body):
        err = FakeSMTP.refuse.get(self.host)
        if err:
            raise err
        FakeSMTP.sent.append((self.host, frm, to))


@pytest.fixture
def fake(monkeypatch):
    FakeSMTP.sent = []
    FakeSMTP.refuse = {}
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    return FakeSMTP


def test_routes_and_prefer(monkeypatch):
    r = em.smtp_routes()
    assert [x["name"] for x in r] == ["main", "backup"]
    assert r[1]["from"] == "noreply@karnex.in"  # backup sends as the same address
    monkeypatch.setenv("SMTP_PREFER", "backup")
    assert [x["name"] for x in em.smtp_routes()][0] == "backup"
    monkeypatch.delenv("SMTP_BACKUP_HOST")
    assert [x["name"] for x in em.smtp_routes()] == ["main"]


def test_blocked_main_falls_over_to_backup_and_cools_down(fake):
    fake.refuse["smtp.zeptomail.in"] = smtplib.SMTPDataError(554, b"5.7.1 Mail sending blocked")
    out = em.send_email("a@x.com", "Hi", "body")
    assert out == {"ok": True, "via": "backup", "fallback": True}
    assert fake.sent[-1][0] == "email-smtp.ap-south-1.amazonaws.com"
    # the next mail goes straight to the backup while the main one cools down
    fake.sent.clear()
    assert em.send_email("b@x.com", "Hi", "body")["via"] == "backup"
    assert [h for h, *_ in fake.sent] == ["email-smtp.ap-south-1.amazonaws.com"]


def test_one_bad_address_is_not_retried_on_the_backup(fake):
    fake.refuse["smtp.zeptomail.in"] = smtplib.SMTPRecipientsRefused({"bad@x.com": (550, b"5.1.1 user unknown")})
    out = em.send_email("bad@x.com", "Hi", "body")
    assert out["ok"] is False and out["via"] == "main"
    assert fake.sent == []
    assert not em.failover_worthy(smtplib.SMTPDataError(550, b"5.1.1 user unknown"))
    assert em.failover_worthy(smtplib.SMTPAuthenticationError(535, b"Authentication Failed"))


def test_main_works_normally(fake):
    assert em.send_email("a@x.com", "Hi", "body") == {"ok": True, "via": "main"}


def test_both_down_reports_both(fake):
    fake.refuse["smtp.zeptomail.in"] = smtplib.SMTPDataError(554, b"blocked")
    fake.refuse["email-smtp.ap-south-1.amazonaws.com"] = smtplib.SMTPDataError(554, b"Message rejected: Email address is not verified")
    out = em.send_email("a@x.com", "Hi", "body")
    assert out["ok"] is False and "main" in out["error"] and "backup" in out["error"]


class Capture(FakeSMTP):
    bodies: list = []

    def sendmail(self, frm, to, body):
        err = FakeSMTP.refuse.get(self.host)
        if err:
            raise err
        Capture.bodies.append((self.host, frm, body))


def test_backup_on_another_domain_sends_from_its_own_address(monkeypatch):
    monkeypatch.setattr(smtplib, "SMTP", Capture)
    Capture.bodies = []
    FakeSMTP.refuse = {"smtp.zeptomail.in": smtplib.SMTPDataError(554, b"blocked")}
    monkeypatch.setenv("SMTP_BACKUP_FROM", "noreply@karnexgroup.com")
    out = em.send_email("c@x.com", "Hi", "body", from_name="Pavan (Karnex Orbit)",
                        reply_to="pavan.sanap@karnex.in", reply_to_name="Pavan")
    assert out["via"] == "backup"
    host, frm, body = Capture.bodies[-1]
    assert frm == "noreply@karnexgroup.com"
    assert 'From: "Pavan (Karnex Orbit)" <noreply@karnexgroup.com>' in body
    assert "Reply-To: Pavan <pavan.sanap@karnex.in>" in body
