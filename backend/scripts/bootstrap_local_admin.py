"""Create the first Admin / CEO login on an EMPTY local database.

Production never needs this: its accounts exist. On a fresh local Postgres the
``registration_data`` table has nobody in it, HR self-registration is off, and
every CRM page needs a role — so there is no way in. This script, run ONCE after
``alembic upgrade head``, creates one legacy ``hr`` login the way ``/auth/register``
would and gives it the CRM roles Admin + CEO.

    cd backend
    python scripts/bootstrap_local_admin.py --username karan --email karan.singh@karnex.in --name "Karan Singh"

The password is asked for on the terminal (never on the command line). It refuses
to run when KARNEX_ENV / ENV is production.
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))


def _load_env() -> None:
    env = ROOT / ".env"
    if not env.exists():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        os.environ.setdefault(key.strip(), value)


def main() -> int:
    _load_env()
    env = (os.getenv("KARNEX_ENV") or os.getenv("ENV") or "").strip().lower()
    if env in {"production", "prod"}:
        print("Refusing: KARNEX_ENV is production. This script is for a local database only.")
        return 2

    parser = argparse.ArgumentParser()
    parser.add_argument("--username", required=True)
    parser.add_argument("--email", required=True)
    parser.add_argument("--name", required=True, help="Full name shown in the app")
    args = parser.parse_args()

    import auth_db
    from sqlalchemy import create_engine, text

    from crm_db import crm_database_url

    target = auth_db.default_db_target()
    print(f"Database: {auth_db.describe_db_target(target)}")
    auth_db.init_auth_db(target)

    password = getpass.getpass("Password for the new login: ")
    again = getpass.getpass("Type it again: ")
    if password != again:
        print("The two passwords differ. Nothing was created.")
        return 1

    try:
        user = auth_db.register_user(
            target,
            full_name=args.name,
            email=args.email,
            username=args.username,
            password=password,
            role="hr",
        )
    except ValueError as exc:
        print(f"Could not create the login: {exc}")
        return 1
    user_id = int(user["id"])
    print(f"Login created: {args.username} (id {user_id})")

    engine = create_engine(crm_database_url())
    with engine.begin() as conn:
        for role_name in ("Admin", "CEO"):
            role_id = conn.execute(
                text("SELECT id FROM roles WHERE name::text = :n"), {"n": role_name}
            ).scalar()
            if role_id is None:
                print(f"Role {role_name} is missing — did `alembic upgrade head` run?")
                return 1
            conn.execute(
                text(
                    "INSERT INTO user_roles (user_id, role_id) VALUES (:u, :r) "
                    "ON CONFLICT (user_id, role_id) DO NOTHING"
                ),
                {"u": user_id, "r": role_id},
            )
            print(f"Role given: {role_name}")
    print("Done. Start the app and sign in with that username and password.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
