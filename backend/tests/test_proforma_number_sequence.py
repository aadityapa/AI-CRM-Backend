"""A converted Proforma's PI number is never handed out again (26 Nov 2026).

Conversion moves the PI number from `invoice_number` to `proforma_number`;
the counter only scanned `invoice_number`, so the next Proforma got
PI-2026-001 again and the duplicate-number check refused the raise.
"""
from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Session, declarative_base

from services.crm_common import next_sequence_number

Base = declarative_base()


class Inv(Base):
    __tablename__ = "inv"
    id = sa.Column(sa.Integer, primary_key=True)
    invoice_number = sa.Column(sa.String)
    proforma_number = sa.Column(sa.String)


def _db():
    eng = sa.create_engine("sqlite://")
    Base.metadata.create_all(eng)
    return Session(eng)


def test_converted_proforma_numbers_are_counted():
    y = datetime.now().year
    db = _db()
    db.add(Inv(invoice_number="KRNX26-27-06-DT", proforma_number=f"PI-{y}-001"))  # converted
    db.add(Inv(invoice_number=f"PI-{y}-002", proforma_number=f"PI-{y}-002"))      # still a Proforma
    db.commit()
    assert next_sequence_number(db, Inv, Inv.invoice_number, "PI", Inv.proforma_number) == f"PI-{y}-003"


def test_only_converted_ones_left():
    y = datetime.now().year
    db = _db()
    db.add(Inv(invoice_number="KRNX26-27-06-DT", proforma_number=f"PI-{y}-001"))
    db.commit()
    assert next_sequence_number(db, Inv, Inv.invoice_number, "PI", Inv.proforma_number) == f"PI-{y}-002"
    # The old call shape (one column) is unchanged for other counters.
    assert next_sequence_number(db, Inv, Inv.invoice_number, "INV") == f"INV-{y}-001"


def test_team_load_counts_only_active_positions():
    """27 Nov 2026: a held / closed position drops out of a TA's load and comes back
    when the deal is active again."""
    from services.team_workload import position_is_active
    assert position_is_active("In_Progress", "Active")
    assert position_is_active("Open_For_Sourcing", "New")
    assert not position_is_active("On_Hold", "On_Hold")
    assert not position_is_active("In_Progress", "Sales_Hold")      # deal parked, requirement not yet
    assert not position_is_active("Closed", "Closed_Won")
    assert not position_is_active("Cancelled", "Closed_Lost")
    assert position_is_active("In_Progress", None)                  # no deal on record
