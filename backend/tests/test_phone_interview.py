"""Phone / tablet interviews allowed per template (25 Nov 2026).

`services/interview/device_policy.py` + `services/device_class.handheld_block`
(`allow_phone`) + the phone integrity events.
"""
from services import device_class
from services.interview import device_policy
from services.interview_integrity import EVENT_TYPES, STRIKE_TYPES, summarise

PHONE_UA = "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 Chrome/131.0 Mobile Safari/537.36"
PC_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"


def test_the_template_switch_is_off_unless_ticked():
    assert device_policy.allow_phone({}) is False
    assert device_policy.allow_phone({"devices": {"allowPhone": False}}) is False
    assert device_policy.allow_phone({"devices": {"allowPhone": "true"}}) is True
    assert device_policy.clean_config({"allowPhone": 1, "junk": 3}) == {"allowPhone": True}
    off = device_policy.public_config({})
    assert off == {"allow_phone": False, "phone_rules": []}
    on = device_policy.public_config({"devices": {"allowPhone": True}})
    assert on["allow_phone"] is True and len(on["phone_rules"]) >= 3


def test_a_phone_is_refused_unless_the_template_allows_it(monkeypatch):
    monkeypatch.delenv("INTERVIEW_ALLOW_MOBILE", raising=False)
    phone = {"user-agent": PHONE_UA}
    assert device_class.handheld_block(phone)["code"] == device_class.DESKTOP_REQUIRED_CODE
    assert device_class.handheld_block(phone, allow_phone=True) is None
    assert device_class.handheld_block({"user-agent": PC_UA}) is None
    assert device_class.handheld_block({"user-agent": PC_UA, "sec-ch-ua-mobile": "?1"})  # client hint
    assert device_class.device_kind(phone) == "phone"
    assert device_class.device_kind({"user-agent": PC_UA}) == "computer"


def test_phone_events_and_the_integrity_row():
    for t in ("phone_interview", "split_screen", "orientation_changed", "camera_interrupted"):
        assert t in EVENT_TYPES
    assert "split_screen" in STRIKE_TYPES  # a floating window over the interview = a tab switch
    assert "phone_interview" not in STRIKE_TYPES and "orientation_changed" not in STRIKE_TYPES
    events = [{"type": "phone_interview", "timestamp": "2026-11-25T10:00:00"},
              {"type": "split_screen", "timestamp": "2026-11-25T10:02:00"}]
    s = summarise(events)
    assert s["device"] == "phone"
    assert s["strikes"] == 1
    assert summarise([])["device"] == "computer"
