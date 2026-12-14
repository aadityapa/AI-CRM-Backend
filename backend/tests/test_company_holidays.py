"""Holiday calendar (11 Dec 2026): reading HR's Excel / CSV list and the office rule."""
from datetime import date, datetime

from services.company_holidays import applies_to, clean_kind, clean_locations, parse_day, parse_rows


def test_parse_day_reads_the_usual_ways_of_writing_a_date():
    want = date(2027, 1, 26)
    for raw in ("26-01-2027", "26/1/2027", "2027-01-26", "26 Jan 2027", "Jan 26, 2027", "26-Jan-27",
                "Monday, 26th January 2027", 46413, datetime(2027, 1, 26)):
        assert parse_day(raw) == want, raw
    assert parse_day("26 January", 2027) == want
    assert parse_day("xx") is None and parse_day("31-02-2027") is None


def test_parse_rows_finds_the_header_and_skips_bad_rows():
    rows = [["Karnex holidays 2027"],
            ["S.No", "Date", "Day", "Occasion", "Optional Holiday", "Location"],
            [1, "26-01-2027", "Tue", "Republic Day", "", ""],
            [2, "08 Mar 2027", "Mon", "Holi", "Yes", "Pune, Bangalore"],
            [3, "xx", "", "Bad", "", ""],
            [4, "", "", "", ""],
            [5, "26-01-2027", "", "Republic Day", "", ""]]
    items, problems = parse_rows(rows, 2027)
    assert [i["name"] for i in items] == ["Republic Day", "Holi"]
    assert items[1]["optional"] is True and items[1]["locations"] == ["Pune", "Bangalore"]
    assert [p["row"] for p in problems] == [5, 7]


def test_office_rule_and_cleaning():
    assert applies_to([], "") and applies_to(None, "Pune")
    assert applies_to(["Pune"], "Pune, Maharashtra") and not applies_to(["Pune"], "Bangalore")
    assert not applies_to(["Pune"], "")
    assert clean_locations("all offices") == [] and clean_locations("pune / Pune; Chennai") == ["Pune", "Chennai"]
    assert clean_kind("Gazetted") == "National" and clean_kind("religious") == "Festival"
