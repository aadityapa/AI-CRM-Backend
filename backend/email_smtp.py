"""Optional SMTP email sending for invite links."""
from __future__ import annotations

import logging
import os
import smtplib
import ssl
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any

from config import APP_NAME

logger = logging.getLogger("karnex.smtp")


def smtp_enabled() -> bool:
    return (os.getenv("SMTP_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"})


# ---------------------------------------------------------------- routes
# 22 Dec 2026: a BACKUP mail server. ZeptoMail blocked the account for bounces and
# every mail failed; now the app tries the main server (SMTP_*) and, when that
# refuses or cannot be reached, the backup (SMTP_BACKUP_*, e.g. Amazon SES).
#   SMTP_BACKUP_HOST / _PORT / _USER / _PASSWORD / _USE_TLS / _FROM (FROM defaults to SMTP_FROM)
#   SMTP_PREFER=backup   → try the backup first (while the main one is blocked)
# After the main server fails for the provider's own reasons (blocked, login
# refused, unreachable) it is skipped for PRIMARY_COOLDOWN_S so every mail does not
# wait on a server that will refuse it. A refusal of ONE address (no such
# mailbox) is never retried on the backup: sending it again would only bounce.
PRIMARY_COOLDOWN_S = 600
_cooldown_until: dict[str, float] = {}

# 24 Dec 2026: mail goes out FROM the person who is logged in (pavan.sanap@karnex.in),
# on EVERY server. A provider accepts that only once the person's domain is verified
# with it, so: try the person's address; when the server refuses it, send the same mail
# from the server's own address (person on Reply-To) and stop trying that domain there
# for SEND_AS_RETRY_S. The day the domain is verified it starts working by itself.
SEND_AS_RETRY_S = 900
_send_as_refused_until: dict[tuple[str, str], float] = {}


def _domain_of(addr: str) -> str:
    return addr.rsplit("@", 1)[-1].strip().lower() if "@" in (addr or "") else ""


def sender_refused(err: BaseException) -> bool:
    """The server refused the FROM address (not the recipient, not the account)."""
    detail = str(getattr(err, "smtp_error", b"") or err).lower()
    return any(w in detail for w in ("5.7.60", "sendas", "send as", "not verified"))


def _truthy(v: str | None, default: str = "true") -> bool:
    return (v if v is not None else default).strip().lower() in {"1", "true", "yes", "on"}


def smtp_routes() -> list[dict]:
    """The configured mail servers, in the order to try them. PURE apart from env."""
    def route(prefix: str, name: str) -> dict | None:
        host = (os.getenv(f"{prefix}HOST") or "").strip()
        user = (os.getenv(f"{prefix}USER") or "").strip()
        pwd = (os.getenv(f"{prefix}PASSWORD") or "").strip()
        if not (host and user and pwd):
            return None
        port = int((os.getenv(f"{prefix}PORT") or "587").strip() or "587")
        main_from = (os.getenv("SMTP_FROM") or os.getenv("SMTP_USER") or "").strip()
        from_addr = (os.getenv(f"{prefix}FROM") or main_from or user).strip()
        return {"name": name, "host": host, "port": port, "user": user, "password": pwd,
                "from": from_addr, "tls": _truthy(os.getenv(f"{prefix}USE_TLS"))}
    out = [r for r in (route("SMTP_", "main"), route("SMTP_BACKUP_", "backup")) if r]
    if (os.getenv("SMTP_PREFER") or "").strip().lower() == "backup":
        out.sort(key=lambda r: 0 if r["name"] == "backup" else 1)
    return out


def failover_worthy(err: BaseException) -> bool:
    """True when the SERVER refused us (blocked account, login, outage) — worth
    trying the backup. False when the server refused only this recipient."""
    if isinstance(err, smtplib.SMTPRecipientsRefused):
        return False
    if isinstance(err, smtplib.SMTPResponseException):
        detail = str(getattr(err, "smtp_error", b"") or "").lower()
        code = int(getattr(err, "smtp_code", 0) or 0)
        # 550 5.1.1 / "user unknown" / "mailbox unavailable" = this address only.
        if code in (550, 551, 553) and any(w in detail for w in (
                "5.1.1", "5.1.10", "user unknown", "no such user", "does not exist",
                "mailbox unavailable", "invalid recipient", "recipient address rejected")):
            return False
    return True


def _usable(routes: list[dict], now: float) -> list[dict]:
    """Routes in order, a cooling-down one moved to the end (never dropped)."""
    ready = [r for r in routes if _cooldown_until.get(r["name"], 0) <= now]
    cooling = [r for r in routes if _cooldown_until.get(r["name"], 0) > now]
    return ready + cooling


def smtp_configured() -> bool:
    if not smtp_enabled():
        return False
    return bool(smtp_routes())


def send_email(to_address: str, subject: str, body_text: str, body_html: str | None = None,
               attachments: list[tuple[str, bytes, str]] | None = None,
               from_name: str | None = None, reply_to: str | None = None,
               reply_to_name: str | None = None) -> dict[str, Any]:
    """`attachments`: optional list of (filename, content_bytes, mime_type) —
    e.g. ("invite.ics", b"BEGIN:VCALENDAR...", "text/calendar").

    `from_name` / `reply_to` shape the HEADERS only; the envelope sender stays the
    server's own address, so bounces land in one place. A mail someone triggers goes out as
        From: "Pavan Sanap (Karnex Orbit)" <pavan.sanap@karnex.in>
    when the server accepts that address (its domain is verified there), else as
        From:     "Pavan Sanap (Karnex Orbit)" <noreply@...>
        Reply-To: pavan.sanap@karnex.in
    """
    if not smtp_configured():
        return {"ok": False, "error": "SMTP not configured (set SMTP_HOST, SMTP_USER, SMTP_PASSWORD)."}
    # 14 Dec 2026: Admin stopped all email to this login — the last door every
    # message passes (outbox worker, password reset, invites, candidate mail).
    try:
        from services.email_block import is_blocked
        if is_blocked(to_address):
            logger.info("smtp: %s is a stopped login — not sent (%s)", to_address, subject)
            return {"ok": False, "error": "email stopped for this login", "stopped": True}
    except Exception:  # noqa: BLE001 — never let the check stop mail
        logger.debug("smtp: stopped-login check failed", exc_info=True)

    routes = smtp_routes()
    from_addr = routes[0]["from"]

    if attachments:
        # mixed container wrapping the alternative body + file parts
        msg = MIMEMultipart("mixed")
        alt = MIMEMultipart("alternative")
        alt.attach(MIMEText(body_text, "plain", "utf-8"))
        if body_html:
            alt.attach(MIMEText(body_html, "html", "utf-8"))
        msg.attach(alt)
        from email.mime.base import MIMEBase
        from email import encoders
        for fname, content, mime in attachments:
            main, _, sub = (mime or "application/octet-stream").partition("/")
            part = MIMEBase(main or "application", sub or "octet-stream")
            part.set_payload(content)
            encoders.encode_base64(part)
            part.add_header("Content-Disposition", f'attachment; filename="{fname}"')
            msg.attach(part)
    else:
        msg = MIMEMultipart("alternative")
        msg.attach(MIMEText(body_text, "plain", "utf-8"))
        if body_html:
            msg.attach(MIMEText(body_html, "html", "utf-8"))
    msg["Subject"] = subject

    # Send AS the person whose action triggered this, when their address sits on
    # a domain the provider has verified for us.
    #
    # This only became possible on ZeptoMail. Office 365 rejects a From: of
    # another mailbox with "5.7.60 Client does not have permissions to send as
    # this sender" unless an admin grants SendAs per mailbox; a provider that
    # verifies a whole DOMAIN accepts any address on it, with no per-user setup.
    #
    # The ENVELOPE sender deliberately stays SMTP_FROM. Only the visible From
    # header changes. That keeps bounces and complaints landing on one monitored
    # address instead of scattering across every recruiter's mailbox, and it is
    # the ordinary arrangement for application mail.
    #
    # EMAIL_SENDER_DOMAINS is the guard. An address outside it falls back to
    # SMTP_FROM rather than attempting a send the provider would refuse — so an
    # external or malformed address degrades quietly instead of bouncing.
    from email.utils import formataddr

    # Settings-page value first (Admin-editable), EMAIL_SENDER_DOMAINS env as
    # the fallback — same list either way: domains we may put in From.
    try:
        from services.org_settings import setting as _org_setting

        _domains_raw = _org_setting("email.sender_domains")
    except Exception:
        _domains_raw = (os.getenv("EMAIL_SENDER_DOMAINS") or "")
    allowed_domains = {
        d.strip().lower().lstrip("@")
        for d in (_domains_raw or "").split(",")
        if d.strip()
    }
    # Nothing configured → the tenant's own domain (8 Sep 2026, user request:
    # every mail must come from whoever is logged in, not noreply@). SMTP_FROM
    # is on the verified domain by definition, so colleagues on it are safe to
    # send as; a refusal is caught below and retried from SMTP_FROM.
    if not allowed_domains:
        allowed_domains = {_domain_of(r["from"]) for r in routes} - {""}
    actor = (reply_to or "").strip()
    actor_domain = _domain_of(actor)
    personal = bool(actor and actor_domain in allowed_domains)

    display = (from_name or "").strip()
    msg["To"] = to_address

    def _set_sender(sender: str) -> None:
        """From = `sender`; Reply-To = the person (or the main address) when that differs."""
        for h in ("From", "Reply-To"):
            del msg[h]
        msg["From"] = formataddr((display, sender)) if display else sender
        # Reply-To is redundant once From IS the actor; only add it when they differ.
        reply = actor or (from_addr if _domain_of(from_addr) != _domain_of(sender) else "")
        if reply and reply.lower() != sender.lower():
            rname = (reply_to_name or "").strip() if actor else ""
            msg["Reply-To"] = formataddr((rname, reply)) if rname else reply

    def _deliver(message, r: dict) -> None:
        if r["tls"] and r["port"] == 465:
            context = ssl.create_default_context()
            with smtplib.SMTP_SSL(r["host"], r["port"], context=context, timeout=30) as server:
                server.login(r["user"], r["password"])
                server.sendmail(r["from"], [to_address], message.as_string())
        else:
            with smtplib.SMTP(r["host"], r["port"], timeout=30) as server:
                if r["tls"]:
                    server.starttls(context=ssl.create_default_context())
                server.login(r["user"], r["password"])
                server.sendmail(r["from"], [to_address], message.as_string())

    import time as _time

    def _send_via(r: dict) -> str:
        """Send through one server; returns the address the mail went out from."""
        key = (r["name"], actor_domain)
        if personal and actor.lower() != r["from"].lower() \
                and _send_as_refused_until.get(key, 0) <= _time.time():
            _set_sender(actor)
            try:
                _deliver(msg, r)
                _send_as_refused_until.pop(key, None)
                return actor
            except smtplib.SMTPResponseException as err:
                if not sender_refused(err):
                    raise
                logger.warning("smtp.send_as_refused", extra={
                    "event": "smtp.send_as_refused", "actor": actor, "via": r["name"],
                    "error": str(getattr(err, "smtp_error", b"") or err)[:200]})
                _send_as_refused_until[key] = _time.time() + SEND_AS_RETRY_S
        # The server's own address, always accepted; replies still reach the person.
        _set_sender(r["from"])
        _deliver(msg, r)
        return r["from"]

    errors: list[str] = []
    ordered = _usable(routes, _time.time())
    for i, r in enumerate(ordered):
        try:
            sent_from = _send_via(r)
            _cooldown_until.pop(r["name"], None)
            logger.info("smtp.sent", extra={"event": "smtp.sent", "to": to_address, "subject": subject[:80],
                                            "from": sent_from, "via": r["name"], "host": r["host"]})
            out: dict[str, Any] = {"ok": True, "via": r["name"]}
            if i:
                out["fallback"] = True
            return out
        except Exception as err:  # noqa: BLE001 — try the next server, else report
            errors.append(f"{r['name']} ({r['host']}): {err}")
            more = i + 1 < len(ordered)
            if not failover_worthy(err):
                logger.warning("smtp.failed", extra={"event": "smtp.failed", "to": to_address,
                                                     "via": r["name"], "error": str(err)})
                return {"ok": False, "error": str(err), "via": r["name"]}
            if more:
                _cooldown_until[r["name"]] = _time.time() + PRIMARY_COOLDOWN_S
                logger.warning("smtp.failover", extra={"event": "smtp.failover", "to": to_address,
                                                       "from_route": r["name"], "error": str(err)[:300]})
    logger.warning("smtp.failed", extra={"event": "smtp.failed", "to": to_address, "error": " | ".join(errors)})
    return {"ok": False, "error": " | ".join(errors)}


def smtp_login_test() -> dict[str, Any]:
    """Connect + authenticate only, no mail sent. Returns the server's exact
    answer so an operator can distinguish "wrong token" from "host unreachable"
    without digging through worker logs. Added 26 Aug 2026, when a revoked
    ZeptoMail token failed every queued mail with (535, Authentication Failed)
    and the only symptom in the UI was mails stuck at Queued.
    22 Dec 2026: tests EVERY configured server (main + backup); ok when one answers."""
    if not smtp_enabled():
        return {"ok": False, "error": "SMTP_ENABLED is not true"}
    routes = smtp_routes()
    if not routes:
        return {"ok": False, "error": "SMTP not configured (set SMTP_HOST, SMTP_USER, SMTP_PASSWORD)."}
    results = []
    for r in routes:
        try:
            if r["tls"] and r["port"] == 465:
                context = ssl.create_default_context()
                with smtplib.SMTP_SSL(r["host"], r["port"], context=context, timeout=15) as server:
                    server.login(r["user"], r["password"])
            else:
                with smtplib.SMTP(r["host"], r["port"], timeout=15) as server:
                    if r["tls"]:
                        server.starttls(context=ssl.create_default_context())
                    server.login(r["user"], r["password"])
            results.append({"route": r["name"], "ok": True, "detail": f"Login accepted by {r['host']}:{r['port']}"})
        except Exception as err:  # noqa: BLE001
            results.append({"route": r["name"], "ok": False, "error": f"{r['host']}:{r['port']} — {err}"})
    ok = any(x["ok"] for x in results)
    words = " · ".join(f"{x['route']}: {x.get('detail') or x.get('error')}" for x in results)
    return {"ok": ok, "detail" if ok else "error": words, "routes": results}


def send_password_reset_email(to_email: str, full_name: str, reset_url: str) -> dict[str, Any]:
    subject = f"Reset your {APP_NAME} password"
    display_name = (full_name or "").strip() or "there"
    text = (
        f"Hello {display_name},\n\n"
        f"We received a request to reset the password for your {APP_NAME} account.\n\n"
        f"Open this link to choose a new password (valid for 45 minutes, single use):\n{reset_url}\n\n"
        f"If you didn't request a password reset, you can safely ignore this email — "
        f"your password will stay unchanged.\n\n"
        f"— {APP_NAME}\n"
    )
    html = f"""
    <div style="font-family:Segoe UI,Arial,sans-serif;line-height:1.6;color:#1e293b;">
      <p>Hello <strong>{display_name}</strong>,</p>
      <p>We received a request to reset the password for your <strong>{APP_NAME}</strong> account.</p>
      <p><a href="{reset_url}" style="display:inline-block;padding:12px 18px;background:#2563eb;color:#fff;border-radius:10px;text-decoration:none;font-weight:700;">Reset password</a></p>
      <p style="word-break:break-all;font-size:13px;color:#64748b;">{reset_url}</p>
      <p style="font-size:13px;color:#64748b;">This link is valid for <strong>45 minutes</strong> and can be used once.</p>
      <p style="font-size:13px;color:#64748b;">If you didn't request a password reset, you can safely ignore this email — your password will stay unchanged.</p>
      <p>— {APP_NAME}</p>
    </div>
    """
    # Durable-first: queue on the email outbox so the reset gets the same
    # retries and Email Outbox audit row as every other application email —
    # a transient SMTP failure no longer means a silently lost reset link.
    # Any problem with queueing (outbox not migrated, DB down) falls back to
    # the original inline send; a reset must never be stopped by plumbing.
    try:
        from crm_db import get_session_factory
        from services.email_outbox import queue_email

        session = get_session_factory()()
        try:
            row = queue_email(
                session,
                to_email=to_email,
                to_name=(full_name or "").strip(),
                subject=subject,
                body_text=text,
                body_html=html,
                event="auth.password_reset",
            )
            if row is not None:
                session.commit()
                return {"ok": True, "queued": True}
        finally:
            session.close()
    except Exception:
        pass
    return send_email(to_email, subject, text, html)


def send_interview_invite_email(
    to_email: str,
    candidate_name: str,
    invite_url: str,
    scheduled_at_local: str,
    notes: str = "",
    access_key: str = "",
) -> dict[str, Any]:
    subject = f"Your {APP_NAME} AI Interview — interview link"
    text = (
        f"Hello {candidate_name},\n\n"
        f"Your AI interview is scheduled.\n"
        f"When: {scheduled_at_local or 'See HR'}\n\n"
        f"Open this link to start (same Wi‑Fi/LAN as HR if applicable):\n{invite_url}\n\n"
    )
    if access_key:
        text += f"Your Secure Access Key: {access_key}\n"
        text += f"Your Registered Email: {to_email}\n\n"
        text += "You will need both your email and access key to enter the interview.\nDo NOT share these credentials with anyone.\n\n"
    if notes:
        text += f"Notes: {notes}\n\n"
    text += f"— {APP_NAME}\n"

    access_key_html = ""
    if access_key:
        access_key_html = f"""
      <div style="margin:16px 0;padding:16px 20px;background:#f1f5f9;border:2px dashed #6366f1;border-radius:12px;">
        <p style="margin:0 0 4px;font-size:12px;text-transform:uppercase;letter-spacing:0.05em;color:#64748b;font-weight:700;">Secure Access Key</p>
        <p style="margin:0;font-size:22px;font-weight:900;letter-spacing:0.15em;color:#1e293b;font-family:monospace;">{access_key}</p>
        <p style="margin:8px 0 0;font-size:12px;color:#64748b;">Registered email: <strong>{to_email}</strong></p>
      </div>
      <p style="font-size:13px;color:#ef4444;font-weight:600;">⚠ Do NOT share your access key or interview link with anyone.</p>
"""

    html = f"""
    <div style="font-family:Segoe UI,Arial,sans-serif;line-height:1.6;color:#1e293b;">
      <p>Hello <strong>{candidate_name}</strong>,</p>
      <p>Your <strong>{APP_NAME} AI interview</strong> is scheduled.</p>
      <p><strong>When:</strong> {scheduled_at_local or "See HR"}</p>
      {access_key_html}
      <p><a href="{invite_url}" style="display:inline-block;padding:12px 18px;background:#2563eb;color:#fff;border-radius:10px;text-decoration:none;font-weight:700;">Open interview</a></p>
      <p style="word-break:break-all;font-size:13px;color:#64748b;">{invite_url}</p>
      {"<p><strong>Notes:</strong> " + notes + "</p>" if notes else ""}
      <p>— {APP_NAME}</p>
    </div>
    """
    return send_email(to_email, subject, text, html)
