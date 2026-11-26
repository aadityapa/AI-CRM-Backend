"""Failed sign-ins answer a real HTTP status (26 Nov 2026).

/auth/login and /auth/register used to answer 200 with {"error": ...} on every
failure, which read as success to anything that judges by the status code.
"""
from __future__ import annotations

import importlib
import json


def _main():
    return importlib.import_module("main")


class _Req:
    class client:  # noqa: N801 - mimics starlette's request.client
        host = "127.0.0.1"


def _body(resp):
    return json.loads(resp.body.decode("utf-8"))


def _login(main, monkeypatch, result):
    monkeypatch.setattr(main, "verify_login", lambda *a, **k: result)
    fn = getattr(main.auth_login, "__wrapped__", main.auth_login)
    return fn(_Req(), username="someone", password="x")


def test_wrong_password_is_401_with_the_same_message(monkeypatch):
    main = _main()
    out = _login(main, monkeypatch, {"success": False, "message": "Invalid username or password."})
    assert out.status_code == 401
    assert _body(out) == {"error": "Invalid username or password.", "code": "invalid_credentials"}


def test_missing_fields_is_400_and_deactivated_is_403(monkeypatch):
    main = _main()
    out = _login(main, monkeypatch, {"success": False, "message": "Username and password are required."})
    assert out.status_code == 400 and _body(out)["code"] == "missing_credentials"
    out = _login(main, monkeypatch, {"success": False,
                                     "message": "This account has been deactivated. Contact an Admin."})
    assert out.status_code == 403 and _body(out)["code"] == "account_inactive"


def test_a_good_login_is_still_200(monkeypatch):
    main = _main()
    monkeypatch.setattr(main, "_issue_access_token", lambda user: ("tok", "2026-11-26T20:00:00+05:30"))
    out = _login(main, monkeypatch, {"success": True, "user": {"username": "hr1", "role": "hr"}})
    assert isinstance(out, dict) and out["status"] == "ok" and out["access_token"] == "tok"


def test_duplicate_registration_is_409_and_bad_input_400(monkeypatch):
    main = _main()

    def dup(*a, **k):
        raise ValueError("Username already exists.")

    monkeypatch.setattr(main, "register_user", dup)
    out = main.auth_register(full_name="A", email="a@x.in", username="a", password="p", role="candidate")
    assert out.status_code == 409
    assert _body(out) == {"error": "Username already exists.", "code": "already_exists"}

    def bad(*a, **k):
        raise ValueError("Email is required.")

    monkeypatch.setattr(main, "register_user", bad)
    out = main.auth_register(full_name="A", email="", username="a", password="p", role="candidate")
    assert out.status_code == 400 and _body(out)["code"] == "invalid_registration"


def test_failure_mapping_is_pure():
    main = _main()
    assert main._login_failure_status("Invalid username or password.") == (401, "invalid_credentials")
    assert main._login_failure_status("") == (401, "invalid_credentials")
    assert main._register_failure_status("Registration failed due to duplicate data.") == (409, "already_exists")
