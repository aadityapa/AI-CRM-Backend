"""CEO dashboard drill-down pages (27 Oct 2026) — `services.ceo_drilldown`.

Reuses the small book of `test_executive_dashboard` (two customers, Tax +
Proforma invoices, payments, a PO, people, requirements). Pins that every page
adds up to the tile it opens, carries the shared shape, and the route gate.
"""
from __future__ import annotations

import inspect
import json

import pytest

from tests.test_executive_dashboard import TODAY, book, db  # noqa: F401 — fixtures
from services import ceo_drilldown as cd
from services import executive_dashboard as ed


def _page(db, metric, **kw):
    return cd.drilldown(db, metric, "2026-09", kw.pop("period", "fy"), today=TODAY, **kw)


def test_every_metric_answers_with_the_shared_shape_and_is_json_safe(book):
    for metric in cd.METRICS:
        page = _page(book, metric)
        for key in ("metric", "tab", "title", "question", "period", "kpis", "charts", "tables",
                    "segments", "related", "notes"):
            assert key in page, (metric, key)
        assert page["tables"] and page["tables"][0]["columns"], metric
        json.dumps(page, allow_nan=False, default=str)


def test_every_metric_answers_on_an_empty_book(db):
    for metric in cd.METRICS:
        assert _page(db, metric)["metric"] == metric


def test_unknown_metric_is_a_value_error(book):
    with pytest.raises(ValueError):
        cd.drilldown(book, "nope", today=TODAY)


def test_billed_adds_up_to_the_tile_and_says_where_each_invoice_stands(book):
    tile = ed.executive_dashboard(book, "finance", "2026-09", "fy", today=TODAY)["data"]["headline"]["billed"]
    page = _page(book, "billed")
    rows = page["tables"][0]["rows"]
    assert round(sum(r["sub_total"] for r in rows), 2) == tile
    assert {r["invoice"] for r in rows} == {"INV-1", "INV-2", "INV-3"}      # no Proforma, no previous FY
    by = {r["invoice"]: r for r in rows}
    assert by["INV-2"]["stage"] == "paid"
    assert by["INV-1"]["stage"] == "partially_paid" and by["INV-1"]["balance"] == 136_000
    assert by["INV-3"]["days_late"] > 0 and by["INV-3"]["link"].startswith("invoices/")
    segs = {s["key"]: s["count"] for s in page["segments"]}
    assert segs["paid"] == 1 and segs["partially_paid"] == 1
    # 15 Dec 2026 (user ask): a Finance tile opens its invoices — no charts on the page.
    assert page["charts"] == []
    # 20 Nov 2026 — Received + Due (Ex. Tax) add up to Revenue (Ex. Tax), invoice by invoice.
    for r in rows:
        # 15 Dec 2026: an invoice the customer has not approved yet is "awaiting", not due.
            assert (r["received_ex"] + r["due_ex"] + (r.get("awaiting_approval_ex") or 0)
                    == pytest.approx(r["revenue_ex"], abs=0.05))
    assert round(sum(r["revenue_ex"] for r in rows), 2) == tile
    # The page matches the dashboard's own split (services/money_split) to the rupee.
    dash = ed.executive_dashboard(book, "finance", "2026-09", "fy", today=TODAY)["data"]["money"]
    for k in ("revenue_ex", "revenue_inc", "received_ex", "due_ex", "receivable_bank", "receivable_tds", "received_bank",
              "received_tds", "due_bank", "due_tds", "total_due"):
        assert page["money"][k] == pytest.approx(dash[k], abs=0.05), k
    # Per invoice: receivable = bank + TDS; due = receivable − received, never negative.
    for r in rows:
        assert r["receivable_bank"] + r["receivable_tds"] == pytest.approx(r["revenue_inc"], abs=0.02)
        assert r["total_due"] == pytest.approx(r["due_bank"] + r["due_tds"], abs=0.02)
        assert min(r["due_bank"], r["due_tds"]) >= 0
    assert by["INV-2"]["total_due"] == 0                                   # paid in full
    cols = {c["key"]: c for c in page["tables"][0]["columns"]}
    assert {"revenue_ex", "revenue_inc", "received_bank", "received_tds", "total_due"} <= set(cols)
    assert cols["receivable_bank"].get("hidden") and not cols["total_due"].get("hidden")
    # Every tile says which rows it stands for — and those rows add up to it.
    kpis = {k["key"]: k for k in page["kpis"]}
    assert all(k.get("go") for k in kpis.values())
    for key in ("receivable_bank", "receivable_tds", "received_bank", "received_tds",
                "due_bank", "due_tds", "total_due"):
        go = kpis[key]["go"]
        assert go["where"] == key
        assert round(sum(float(r[key]) for r in rows if float(r.get(key) or 0) != 0), 2) == kpis[key]["value"], key
    assert kpis["revenue_ex"]["value"] == tile
    assert kpis["paid"]["go"]["segments"] == ["paid"]
    assert len([r for r in rows if r["segment"] == "paid"]) == kpis["paid"]["value"]


def test_before_gst_split_never_reads_above_billed():
    from services.billing_rules import before_gst_split
    # ₹1,00,000 + 18% GST, fully paid with GST: received before GST = billed, nothing due.
    assert before_gst_split(100_000, 118_000, 118_000, 0) == {"received_ex": 100_000.0, "balance_ex": 0.0}
    # Half paid: half of billed received, half due.
    assert before_gst_split(100_000, 118_000, 59_000, 59_000) == {"received_ex": 50_000.0, "balance_ex": 50_000.0}
    # Over-recorded receipt (data slip): capped at billed.
    assert before_gst_split(100_000, 118_000, 130_000, 0)["received_ex"] == 100_000.0
    # No grand total on record: falls back to the figures as they are.
    assert before_gst_split(0, 0, 0, 0) == {"received_ex": 0.0, "balance_ex": 0.0}


def test_collected_lists_every_payment_with_its_po_and_timing(book):
    page = _page(book, "collected")
    pays = page["tables"][0]["rows"]
    assert round(sum(p["amount"] for p in pays), 2) == 288_800
    assert all(p["segment"] in ("on_time", "late") for p in pays)
    assert page["tables"][1]["key"] == "pos"


def test_outstanding_and_overdue_scope(book):
    page = _page(book, "outstanding")
    assert {r["invoice"] for r in page["tables"][0]["rows"]} == {"INV-1", "INV-3"}
    overdue = _page(book, "overdue")
    assert overdue["title"] == "Overdue"
    # 15 Dec 2026: ONLY the invoices past their due date — the table adds up to the tile.
    orows = overdue["tables"][0]["rows"]
    assert orows and all(r["days_late"] > 0 for r in orows)
    assert "not_due" not in {sg["key"] for sg in overdue["segments"]}
    tile = ed.executive_dashboard(book, "finance", "2026-09", "fy", today=TODAY)["data"]["ageing"]["overdue_total"]
    assert round(sum(r["balance"] for r in orows), 2) == pytest.approx(tile, abs=0.05)


def test_people_and_sales_pages_scope(book):
    bench = _page(book, "headcount", scope="bench")
    assert bench["default_segment"] == "bench"
    assert any(r["employee"] == "Chitra" and r["segment"] == "bench" for r in bench["tables"][0]["rows"])
    pos = _page(book, "positions", scope="open")
    assert pos["default_segment"] == "open"
    joined = _page(book, "onboarded")
    assert {r["segment"] for r in joined["tables"][0]["rows"]} <= {"internal", "external", "unknown"}


def test_month_bars_carry_their_key_and_headcount_reads_as_of_the_period(book):
    """29 Oct 2026 — a clicked month bar opens its page at that month."""
    for metric in ("margin", "positions", "headcount", "joiners", "exits", "target"):
        page = _page(book, metric)
        for c in page["charts"]:
            if c["key"] == "monthly":
                assert all("key" in r for r in c["rows"]), (metric, c["key"])
    past = cd.drilldown(book, "headcount", "2025-04", "month", today=TODAY)
    assert "on 30 Apr 2025" in past["title"] + past["question"]
    today_page = _page(book, "headcount")
    assert "today" in today_page["question"]


def test_route_keeps_the_ceo_gate():
    from routers.crm import dashboards
    src = inspect.getsource(dashboards.ceo_drilldown)
    assert 'role_required("Finance", "Sales", "Sales_Head")' in src
    assert "key not in FINANCE_METRICS and not user.is_admin" in src
    assert cd.FINANCE_METRICS == {"billed", "collected", "outstanding", "overdue", "margin", "target", "dso", "po", "ready",
                                  "predicted"}


def test_billing_tracker_summary_counts_the_same_rows():
    from services.billing_tracker import tracker_summary
    rows = [
        {"stage": "awaiting_proforma", "month": "2026-08", "customer": "A"},
        {"stage": "unpaid", "month": "2026-08", "customer": "A", "balance": 100.0, "grand_total": 100.0,
         "overdue": True, "late_bucket": "late_1_30", "waiting_days": 4},
        {"stage": "paid", "month": "2026-09", "customer": "B", "balance": 0.0, "grand_total": 50.0},
    ]
    s = tracker_summary(rows)
    assert s["tiles"]["to_raise"] == 1 and s["tiles"]["due_amount"] == 100.0
    assert s["tiles"]["overdue_amount"] == 100.0 and s["tiles"]["paid_amount"] == 50.0
    assert [m["label"] for m in s["by_month"]] == ["Aug 26", "Sep 26"]
    assert s["by_month"][0]["to_raise"] == 1 and s["by_month"][0]["due"] == 1
    assert next(b for b in s["late"] if b["key"] == "late_1_30")["balance"] == 100.0


def test_received_and_overdue_pages_carry_no_charts(book):
    """15 Dec 2026 (user ask): the Received / Collected and Outstanding / Overdue drill
    pages show tiles and tables only — no bar charts — for every login."""
    for metric in ("collected", "outstanding", "overdue"):
        page = _page(book, metric)
        assert page["charts"] == [], metric
        assert page["tables"] and page["kpis"], metric
        assert all(r["metric"] not in ("dso", "po") for r in page["related"]), metric


def test_every_finance_tile_opens_a_list_that_adds_up_to_it(book):
    """15 Dec 2026 (user ask): clicking a Finance tile shows no graph — just the records
    behind it, and they add up to the tile's figure."""
    for metric in ("billed", "collected", "outstanding", "overdue", "margin", "target", "dso", "po", "ready", "predicted"):
        assert _page(book, metric)["charts"] == [], metric
    money = ed.executive_dashboard(book, "finance", "2026-09", "fy", today=TODAY)["data"]["money"]
    rec = _page(book, "billed", scope="received")
    rrows = rec["tables"][0]["rows"]
    assert rec["title"] == "Received (Ex. Tax)" and rrows
    assert round(sum(r["received_ex"] for r in rrows), 2) == pytest.approx(money["received_ex"], abs=0.05)
    assert {k["key"]: k for k in rec["kpis"]}["received_ex"]["value"] == pytest.approx(money["received_ex"], abs=0.05)
    due = _page(book, "billed", scope="due")
    drows = due["tables"][0]["rows"]
    # 18 Dec 2026: Due = the Customer Ledger's balance (cash still to collect); an invoice
    # with only its TDS certificate pending is in its own table, not in Due.
    assert due["title"] == "Due" and all(r["due_balance"] > 0 for r in drows)
    assert round(sum(r["due_balance"] for r in drows), 2) == pytest.approx(money["due_balance"], abs=0.05)
    assert money["due_balance"] + money["tds_cert_pending"] == pytest.approx(money["total_due"], abs=0.05)
    certs = next(t for t in due["tables"] if t["key"] == "tds_certificates")["rows"]
    assert round(sum(r["tds_cert_pending"] for r in certs), 2) == pytest.approx(money["tds_cert_pending"], abs=0.05)
    assert due["tables"][2]["key"] == "on_account"


def test_ready_to_bill_lists_the_sheets_behind_the_tile(book):
    data = ed.executive_dashboard(book, "finance", "2026-09", "fy", today=TODAY)["data"]
    ready = data["pipeline"]["approved_uninvoiced"]
    page = _page(book, "ready")
    rows = page["tables"][0]["rows"]
    assert len(rows) == ready["count"]
    assert round(sum(r["amount"] for r in rows), 2) == pytest.approx(ready["amount"], abs=0.05)
    assert all(r["link"].startswith("timesheets/") for r in rows)


def test_predicted_lists_the_people_and_projects_behind_the_card(book):
    """16 Dec 2026 (user ask): the Predicted revenue card opens the projects and people the
    prediction comes from, and the Predicted column adds up to the dashboard's figure."""
    data = ed.executive_dashboard(book, "finance", "2026-09", "fy", today=TODAY)["data"]
    want = round(sum(float(m.get("predicted") or 0) for m in data["monthly"]), 2)
    page = _page(book, "predicted")
    people = page["tables"][0]["rows"]
    projects = page["tables"][1]["rows"]
    assert page["charts"] == [] and page["title"] == "Predicted revenue"
    assert round(sum(r["predicted"] for r in people), 2) == pytest.approx(want, abs=0.5)
    assert round(sum(r["predicted"] for r in projects), 2) == pytest.approx(want, abs=0.5)
    assert {k["key"]: k for k in page["kpis"]}["predicted"]["value"] == pytest.approx(want, abs=0.5)
    for r in people:
        assert r["predicted"] == pytest.approx(r["predicted_done"] + r["predicted_ahead"], abs=0.02)


def test_every_metric_answers_for_a_date_range_18_dec(book):
    """18 Dec 2026 — "Date wise": the drill pages take the same From – To range."""
    import json
    for metric in cd.METRICS:
        r = cd.drilldown(book, metric, "2026-04-01:2026-09-30", "custom", today=TODAY)
        assert r["period"]["kind"] == "custom" and r["period"]["anchor_month"] == "2026-04-01:2026-09-30"
        json.dumps(r, default=str)
    billed = cd.drilldown(book, "billed", "2026-04-01:2026-09-30", "custom", today=TODAY)
    assert billed["filters"]["basis"] == "invoice", "a date range counts by the invoice date"


def test_customer_approved_revenue_card_and_its_page_18_dec(book):
    """18 Dec 2026 (CEO ask): the Dashboard carries the revenue of customer-approved
    invoices with the invoice counts, and the card opens exactly those invoices."""
    money = ed.executive_dashboard(book, "finance", "2026-09", "fy", today=TODAY)["data"]["money"]
    assert money["invoices"] >= money["approved_invoices"] >= 0
    assert money["approved_ex"] <= money["revenue_ex"] + 0.01
    page = _page(book, "billed", scope="approved")
    assert page["charts"] == [] and page["title"] == "Customer approved revenue"
    rows = page["tables"][0]["rows"]
    assert len(rows) == money["approved_invoices"]
    assert round(sum(r["revenue_ex"] for r in rows), 2) == pytest.approx(money["approved_ex"], abs=0.05)
    assert all(r.get("customer_approved") is not False for r in rows)
