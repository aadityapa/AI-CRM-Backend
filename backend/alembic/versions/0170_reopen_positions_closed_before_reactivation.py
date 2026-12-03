"""Positions closed by hand, then the deal reactivated (2 Dec 2026, later).

User report (again): C-2026-00054 reads Active on the Opportunities list but its
position still says "Closed". 0169 reopened the positions of live deals but LEFT ALONE
any position whose latest close note was a manual Close / Cancel on the position page —
and that is exactly this case: the position was closed by hand, and only afterwards did
Admin reactivate the deal. Reactivating a deal means "hire again", so a manual close that
happened BEFORE the deal's latest move to Active / New no longer stands.

Scope: requirements in Closed / Cancelled whose opportunity is New or Active, and either
  * there is no manual CLOSED / CANCELLED note (0169 did not run, or missed it), or
  * the latest manual close is OLDER than the deal's latest "Stage changed: … -> Active"
    (or "-> New") row on the opportunity's activity log.
A position closed by hand AFTER the deal was last made Active is left as it is (that close
is the newer decision). Target = the same rule as `services.opportunities.reopen_status`:
closed_from_status → the status named by the latest close note ("(was X)" / "sourcing
status X → Closed") → In_Progress when candidates applied → Open_For_Sourcing when RMG
approved it → Pending_Engineering_Review. Each move writes an OPPORTUNITY_STAGE row.
Postgres only; downgrade is a no-op. Prints one `[0170]` line per position.
"""
import re

import sqlalchemy as sa
from alembic import op

revision = "0170"
down_revision = "0169"
branch_labels = None
depends_on = None

_VALID = {
    "Draft", "Pending_Sales_Head_Approval", "Sales_Head_Rejected", "Pending_Engineering_Review",
    "Engineering_Rejected", "Pending_HM_Review", "Open_For_Sourcing", "Posted_On_Portals", "In_Progress",
}
_WAS = re.compile(r"sourcing status (?P<a>[A-Za-z _]+?) → (?:Closed|Cancelled)|\(was (?P<b>[A-Za-z_ ]+)\)")
_LIVE_MOVE = re.compile(r"->\s*(Active|New)\b")


def _reactivated_at(bind, opportunity_id):
    rows = bind.execute(sa.text(
        "SELECT comment, timestamp FROM opportunity_activity_log "
        "WHERE opportunity_id = :oid AND action_type = 'Stage_Transition' "
        "ORDER BY timestamp DESC, id DESC LIMIT 50"
    ), {"oid": opportunity_id}).mappings().all()
    for r in rows:
        if _LIVE_MOVE.search(r["comment"] or ""):
            return r["timestamp"]
    return None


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
            "SELECT action_type, comment, timestamp FROM requirement_activity_log "
            "WHERE requirement_id = :rid AND action_type IN ('OPPORTUNITY_STAGE', 'CLOSED', 'CANCELLED') "
            "ORDER BY timestamp DESC, id DESC LIMIT 10"
        ), {"rid": r["id"]}).mappings().all()
        manual = next((n for n in notes if n["action_type"] in ("CLOSED", "CANCELLED")), None)
        if manual is not None and notes and notes[0]["action_type"] in ("CLOSED", "CANCELLED"):
            live_at = _reactivated_at(bind, r["opportunity_id"])
            if live_at is None or manual["timestamp"] is None or manual["timestamp"] >= live_at:
                print(f"[0170] {r['opp_id']} REQ#{r['id']}: closed by hand after the deal was made "
                      f"live — left as {r['status']}")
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
                 f"{r['status']} → {target.replace('_', ' ')} (repaired: the deal was reactivated "
                 f"after the position was closed)"})
        moved += 1
        print(f"[0170] {r['opp_id']} REQ#{r['id']}: {r['status']} → {target}")
    print(f"[0170] {moved} position(s) of live deals reopened")


def downgrade():
    pass
