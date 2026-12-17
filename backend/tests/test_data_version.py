"""17 Dec 2026 — the dashboard data fingerprint changes when the money does."""
import sqlalchemy as sa
from sqlalchemy.orm import Session

from services.data_version import money_version


def test_fingerprint_changes_with_the_money_and_survives_missing_tables():
    eng = sa.create_engine("sqlite://")
    with eng.begin() as c:
        c.execute(sa.text("CREATE TABLE invoice_payments (id INTEGER PRIMARY KEY, amount NUMERIC)"))
    with Session(eng) as db:
        v1 = money_version(db)          # every other table is missing: still a version
        assert len(v1) == 16
        assert money_version(db) == v1  # nothing changed, same version
        db.execute(sa.text("INSERT INTO invoice_payments (amount) VALUES (100)"))
        v2 = money_version(db)
        assert v2 != v1
        db.execute(sa.text("UPDATE invoice_payments SET amount = 150"))
        assert money_version(db) != v2
