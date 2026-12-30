"""Training videos through CloudFront + a link that stays the same (28 Dec 2026)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from services import training_cdn as cdn
from services import training_library as lib

BASE = "https://d111abcdef8.cloudfront.net"
FILES = [{"key": "v1", "name": "CAN DAY1.mp4", "kind": "video", "source": "onedrive"},
         {"key": "s1", "name": "CAN DAY2.pptx", "kind": "slides", "source": "onedrive"},
         {"key": "p1", "name": "CAN DAY3.pdf", "kind": "pdf", "source": "onedrive"}]


def _rows():
    return {r["key"]: r for r in lib.files_out(SimpleNamespace(id=3, files=FILES))}


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setenv("AUTH_SECRET", "k" * 48)
    monkeypatch.delenv("TRAINING_CDN_BASE_URL", raising=False)


def test_off_by_default_every_link_is_ours():
    row = _rows()["v1"]
    assert row["url"].startswith("/api/training-files/3/v1?exp=") and "direct_url" not in row
    assert cdn.csp_source() == ""


@pytest.mark.parametrize("bad", ["", "http://x.cloudfront.net", "d1.cloudfront.net", BASE + "/x",
                                 BASE + "; script-src *", BASE + " https://evil.example"])
def test_a_wrong_value_means_off(monkeypatch, bad):
    monkeypatch.setenv("TRAINING_CDN_BASE_URL", bad)
    assert cdn.base() == "" and cdn.csp_source() == ""


def test_only_media_goes_through_the_distribution(monkeypatch):
    monkeypatch.setenv("TRAINING_CDN_BASE_URL", BASE + "/")
    rows = _rows()
    video = rows["v1"]
    assert video["direct_url"].startswith("/api/training-files/3/v1?exp=")
    # the distribution's origin path supplies /api/training-files
    assert video["url"] == BASE + video["direct_url"][len("/api/training-files"):]
    for key in ("s1", "p1"):
        assert rows[key]["url"].startswith("/api/training-files/") and "direct_url" not in rows[key]
    assert rows["s1"]["pdf_url"].startswith("/api/training-files/")
    assert cdn.csp_source() == f" {BASE}"


def test_a_locked_video_still_gets_no_link(monkeypatch):
    monkeypatch.setenv("TRAINING_CDN_BASE_URL", BASE)
    row = lib.files_out(SimpleNamespace(id=3, files=FILES), only=set())[0]
    assert "url" not in row and "direct_url" not in row


def test_asking_again_within_the_hour_gives_the_same_link():
    t = 1_800_000_000 // 3600 * 3600
    first = lib.file_url(3, "v1", now=t + 5)
    assert first == lib.file_url(3, "v1", now=t + 15) == lib.file_url(3, "v1", now=t + 3599)
    assert first != lib.file_url(3, "v1", now=t + 3600)
    exp, sig = first.split("exp=")[1].split("&sig=")
    assert lib.verify(3, "v1", exp, sig, now=t + 3599 + lib.SIGNED_TTL_S)       # always ≥ 6 h
    assert not lib.verify(3, "v1", exp, sig, now=t + lib.SIGNED_TTL_S + 3601)


def test_the_page_may_play_from_the_distribution(monkeypatch):
    import main
    from fastapi.testclient import TestClient
    client = TestClient(main.app)
    assert "media-src 'self' blob:;" in client.get("/healthz").headers["content-security-policy"]
    monkeypatch.setenv("TRAINING_CDN_BASE_URL", BASE)
    csp = client.get("/healthz").headers["content-security-policy"]
    assert f"media-src 'self' blob: {BASE};" in csp
