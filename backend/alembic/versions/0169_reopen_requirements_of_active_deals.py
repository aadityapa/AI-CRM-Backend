"""Live deals get their position back (2 Dec 2026).

User report: C-2026-00054 was reactivated by Admin, the deal read Active, but its
position stayed "Closed" on every list ("Hiring here is Closed — reopen it before
changing the headcount"). The requirement had been closed before the 4 Nov
`closed_from_status` bookkeeping (or by migration 0114, which wrote no note), so
Reactivate had nothing to resume to. `services.opportunities.reopen_status` now
works it out on every Reactivate; this repairs the deals ALREADY reactivated.

Scope: requirements in Closed / Cancelled whose opportunity is New or Active. A
requirement closed BY HAND (its latest close note is a manual CLOSED / CANCELLED row)
is left alone. Target = a frozen copy of `reopen_status`: closed_from_status → the
status named by the latest close note → In_Progress when candidates applied →
Open_For_Sourcing when RMG approved it → Pending_Engineering_Review. Each move writes
an OPPORTUNITY_STAGE row on the requirement's log. Postgres only; downgrade no-op.
"""
import re

import sqlalchemy as sa
from alembic import op

revision = "0169"
down_revision = "0168"
branch_labels = None
depends_on = None

_VALID = {
    "Draft", "Pending_Sales_Head_Approval", "Sales_Head_Rejected", "Pending_Engineering_Review",
    "Engineering_Rejected", "Pending_HM_Review", "Open_For_Sourcing", "Posted_On_Portals", "In_Progress",
}
_WAS = re.compile(r"sourcing status (?P<a>[A-Za-z _]+?) → (?:Closed|Cancelled)|\(was (?P<b>[A-Za-z_ ]+)\)")


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    rows = bind.execute(sa.text(
        "SELECT r.id, r.opportunity_id, r.closed_from_status, r.engineering_reviewed_at, r.created_by, "
        "       CAST(r.status AS TEXT) AS status, o.opp_id "
        "FROM requirements r JOIN opportunities o ON o.id = r.opportunity_id "
        "WHERE CAST(r.status AS TEXT) IN ('Closed', 'Cancelled') "
        "  AND CAST(o.pipeline_stage AS TEXT) IN ('New', 'Active')"
    )).mappings().all()
    moved = 0
    for r in rows:
        notes = bind.execute(sa.text(
            "SELECT action_type, comment FROM requirement_activity_log "
            "WHERE requirement_id = :rid AND action_type IN ('OPPORTUNITY_STAGE', 'CLOSED', 'CANCELLED') "
            "ORDER BY timestamp DESC, id DESC LIMIT 10"
        ), {"rid": r["id"]}).mappings().all()
        if notes and notes[0]["action_type"] in ("CLOSED", "CANCELLED"):
            print(f"[0169] {r['opp_id']} REQ#{r['id']}: closed by hand — left as {r['status']}")
            continue
        target = r["closed_from_status"] if r["closed_from_status"] in _VALID else None
        if not target:
            for n in notes:
                m = _WAS.search(n["comment"] or "")
                was = ((m.group("a") or m.group("b") or "").strip().replace(" ", "_")) if m else ""
                if was in _VALID:
                    target = was
                    break
        if not target:
            applied = bind.execute(sa.text(
                "SELECT 1 FROM candidate_profiles WHERE opportunity_id = :oid LIMIT 1"
            ), {"oid": r["opportunity_id"]}).first()
            target = ("In_Progress" if applied else
                      "Open_For_Sourcing" if r["engineering_reviewed_at"] is not None else
                      "Pending_Engineering_Review")
        bind.execute(sa.text(
            "UPDATE requirements SET status = CAST(:s AS requirement_status), closed_from_status = NULL "
            "WHERE id = :rid"
        ), {"s": target, "rid": r["id"]})
        bind.execute(sa.text(
            "INSERT INTO requirement_activity_log (requirement_id, user_id, action_type, comment, timestamp) "
            "VALUES (:rid, :uid, 'OPPORTUNITY_STAGE', :c, now())"
        ), {"rid": r["id"], "uid": r["created_by"],
            "c": f"Opportunity {r['opp_id']} is Active — sourcing status "
                 f"{r['status']} → {target.replace('_', ' ')} (repaired: the deal was reopened)"})
        moved += 1
        print(f"[0169] {r['opp_id']} REQ#{r['id']}: {r['status']} → {target}")
    print(f"[0169] {moved} position(s) of live deals reopened")


def downgrade():
    pass
