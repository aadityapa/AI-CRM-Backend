"""The VinFast (export, zero-rated) invoice layout (24 Dec 2026).

User ask with a scan of KRSW26-27-01-VF: the same details on every copy — the buyer's
Tax Code, the SAC code, the LUT ARN printed ONCE (in the header), the LUT line under the
amount in words — and no QR code.

Run:  cd backend && python -m pytest tests/test_export_invoice_layout.py -q
"""
from __future__ import annotations

import io

from services import tax_invoice as ti


def _vf() -> ti.Invoice:
    return ti.Invoice(
        invoice_no="KRSW26-27-01-VF", invoice_date="16/12/2026", po_no="3500000033", po_date="28/09/2026",
        buyer=ti.Buyer(name="VINFAST VIETNAM JOINT STOCK COMPANY",
                       address="Dinh Vu - Cat Hai Economic Zone, Hai Phong City, Vietnam",
                       tax_code="0202357718", country="Vietnam",
                       shipping="VINFAST VIETNAM JOINT STOCK COMPANY", shipping_address=""),
        items=[ti.LineItem(description="Contract Staffing Service Samshad Ali - Oct 2026",
                           billing_hours=144, rate_per_hour=60, sac="998513")],
        currency="USD", zero_rated=True, lut_number="AD2703260012345",
        lut_line="Supply meant for export of services under LUT without payment of IGST",
        invoice_format={"sac": False, "leave": False, "per_day": False},
        share_url=None,
    )


def test_who_is_a_foreign_buyer():
    assert ti.is_indian_gstin("29AACCV3261H2Z7") and ti.is_indian_gstin("27aahck4749a1zl")
    assert not ti.is_indian_gstin("0202357718") and not ti.is_indian_gstin("")
    assert ti.foreign_buyer(zero_rated=True, gstin="0202357718", country="Vietnam") == (True, "0202357718")
    assert ti.foreign_buyer(zero_rated=True, gstin="", country="") == (True, "")
    # an SEZ unit in India keeps its GSTIN; a non-export invoice is never "foreign"
    assert ti.foreign_buyer(zero_rated=True, gstin="29AACCV3261H2Z7", country="India") == (False, "")
    assert ti.foreign_buyer(zero_rated=False, gstin="0202357718", country="Vietnam") == (False, "")
    assert ti.foreign_country("India") == "" and ti.foreign_country("Vietnam") == "Vietnam"


def test_export_rows_header_and_buyer_lines():
    inv = _vf()
    rows = dict(ti.export_rows(inv))
    assert rows == {"Tax treatment": "Zero-rated — no GST charged",
                    "Place of supply": "Outside India (Vietnam)",
                    "Billing currency": "US Dollar (USD)"}
    meta = dict(ti.header_meta_rows(inv, {"gstin": "27AAHCK4749A1ZL", "pan": "AAHCK4749A"}))
    assert meta["LUT ARN"] == "AD2703260012345" and meta["GSTIN No."] == "27AAHCK4749A1ZL"
    assert ti.buyer_tax_lines(inv.buyer) == ["Tax Code: 0202357718   Country: Vietnam"]
    # SAC prints on an export invoice even when the customer's format hides it
    assert "sac" in [k for k, _ in ti.service_columns(inv)]


def test_rendered_copies_match_the_scan():
    from docx import Document
    from services.tax_invoice_docx import build_invoice_docx
    inv = _vf()
    html = ti.render_invoice_html(inv)
    assert "Tax Code: 0202357718" in html and "Outside India (Vietnam)" in html
    assert html.count("AD2703260012345") == 1           # the LUT ARN once, in the header
    assert "998513" in html and "Scan to view" not in html and "GSTIN: " not in html
    assert "without payment of IGST" in html
    body = Document(io.BytesIO(build_invoice_docx(inv))).element.body
    text = "".join(t.text or "" for t in body.iter() if t.tag.endswith("}t"))
    assert "Tax Code: " in text and "0202357718" in text and text.count("AD2703260012345") == 1
    assert "998513" in text and "LUT ARN" in text
