"""Interview integrity — one taxonomy, one score, one summary (15 Sep 2026).

Before this module the server counted only ``tab_switch`` and
``multiple_faces`` while the candidate page reported ``visibility_hidden``,
``window_blur``, ``fullscreen_exit``, ``alt_tab`` … — so a real tab switch was
written to the log but never counted, never shown, and never moved the
server's termination counter. Everything about an integrity event now lives
here, pure and testable:

* `EVENT_TYPES`   — every type the runtime can send, with a label, a penalty
                    weight and whether it is a STRIKE (counts toward the
                    three-warning termination rule).
* `count_strikes` — the server-side strike count (the authority; the client's
                    own counter is only for the on-screen warning).
* `summarise`     — per-family counts for a row (tab switches, focus loss,
                    fullscreen exits, keyboard escapes, face events, clipboard,
                    devtools) plus the integrity score and a "needs review" flag.
* `integrity_score` — 100 minus weighted penalties, floored at 0; a terminated
                    interview is capped at `TERMINATED_CAP`.
* `dedupe_events` — the proctor channel used to re-append its whole event
                    list on every call; identical (type, timestamp) pairs are
                    collapsed.
* `shared_device_flags` — the same device id / IP across DIFFERENT candidate
                    emails (one laptop taking three people's interviews).
* `rows_to_csv`   — the export.
"""
from __future__ import annotations

import csv
import io
from collections import defaultdict
from typing import Iterable

#: type -> (label, family, penalty weight, counts as a strike)
EVENT_TYPES: dict[str, tuple[str, str, int, bool]] = {
    # tab / window
    "tab_switch": ("Tab switch", "tab", 8, True),
    "visibility_hidden": ("Tab hidden", "tab", 8, True),
    "proctor_tabSwitch": ("Tab switch (proctor)", "tab", 8, True),
    "window_blur": ("Window lost focus", "focus", 5, True),
    "focus_lost": ("Focus lost", "focus", 5, True),
    "alt_tab": ("Alt+Tab", "focus", 6, True),
    "windows_key": ("Windows key", "focus", 6, True),
    # fullscreen / keys
    "fullscreen_exit": ("Fullscreen exit", "fullscreen", 5, True),
    "key_escape": ("Escape key", "keys", 2, False),
    "key_f11": ("F11 key", "keys", 2, False),
    "ctrl_esc": ("Ctrl+Esc", "keys", 3, False),
    # camera
    "multiple_faces": ("Extra face on camera", "face", 15, True),
    "proctor_extraFace": ("Extra face (proctor)", "face", 15, True),
    "no_face": ("No face on camera", "face", 4, False),
    # new (15 Sep 2026)
    "clipboard": ("Copy / paste attempt", "clipboard", 6, True),
    "context_menu": ("Right-click menu", "clipboard", 2, False),
    "devtools": ("Developer tools attempt", "devtools", 12, True),
    # screen share (7 Oct 2026) — the candidate stopped sharing the screen the
    # recording captures; informational, the camera stream keeps recording.
    "screen_share_stopped": ("Screen sharing stopped", "focus", 4, False),
    # 7 Oct 2026 — why a recording has no screen half (not shared when the
    # interview started, an unsupported browser, or the server has it off).
    "screen_share_missing": ("Screen not recorded", "system", 0, False),
    # Phone interviews (25 Nov 2026, services/interview/device_policy.py): the
    # template allowed a phone, so the page reports it once and enforces the
    # phone rules — split screen / a floating window over the interview is a
    # strike like a tab switch; the rest is recorded for the reviewer.
    "phone_interview": ("Interview taken on a phone / tablet", "system", 0, False),
    "split_screen": ("Split screen / floating window", "focus", 8, True),
    "orientation_changed": ("Phone turned sideways", "focus", 1, False),
    "camera_interrupted": ("Camera stopped (call or another app)", "face", 4, False),
    # 24 Oct 2026 — what happened when the candidate pressed Share screen on the
    # Device Check (services/device_check.py). Informational.
    "screen_share_failed": ("Screen share failed (device check)", "system", 0, False),
    "screen_share_ok": ("Screen shared (device check)", "system", 0, False),
    # A recruiter joined the live interview (11 Oct 2026) — informational.
    "recruiter_joined": ("Recruiter opened live controls", "system", 0, False),
    "recruiter_paused": ("Recruiter paused the interview", "system", 0, False),
    "recruiter_resumed": ("Interview resumed", "system", 0, False),
    "recruiter_question": ("Recruiter queued a question", "system", 0, False),
    "recruiter_message": ("Recruiter sent a note", "system", 0, False),
    "recruiter_call": ("Recruiter call started", "system", 0, False),
    "recruiter_call_ended": ("Recruiter call ended", "system", 0, False),
    "violation_during_pause": ("Event while paused (not counted)", "system", 0, False),
    # Camera monitor (13 Oct 2026): looking away from the screen is a SOFT
    # warning — never a strike; `gaze_limit()` of them end the interview.
    "gaze_away": ("Looked away from the screen", "gaze", 2, False),
    "camera_monitor_unavailable": ("Face / eye monitor unavailable", "system", 0, False),
    # Anti-cheating checks a template can switch on (13 Nov 2026,
    # services/interview/proctoring.py). Before sign-in (the Device Check) they
    # are informational; during the interview a miss is a SOFT flag that lowers
    # the integrity score — none of them is a strike or ends the interview.
    "headphones_ok": ("Headphones check passed", "system", 0, False),
    "headphones_failed": ("Headphones check failed", "system", 0, False),
    "lighting_ok": ("Lighting check passed", "system", 0, False),
    "lighting_failed": ("Lighting check failed", "system", 0, False),
    "gesture_check_ok": ("Gesture check passed", "system", 0, False),
    "gesture_check_failed": ("Gesture check failed", "system", 0, False),
    "gaze_calibration_ok": ("Eye calibration done", "system", 0, False),
    "gaze_calibration_failed": ("Eye calibration failed", "system", 0, False),
    "gesture_prompt_ok": ("Gesture prompt passed", "system", 0, False),
    "gesture_prompt_missed": ("Gesture prompt missed", "gesture", 4, False),
    "headphones_disconnected": ("Headphones disconnected", "audio", 5, False),
    "headphones_reconnected": ("Headphones reconnected", "system", 0, False),
    "audio_device_changed": ("Audio device changed", "audio", 2, False),
    "low_light": ("Poor lighting", "light", 1, False),
    "reading_pattern": ("Eyes moved as if reading", "reading", 3, False),
    "room_scan_started": ("Room scan started", "system", 0, False),
    "room_scan_done": ("Room scan finished", "system", 0, False),
    "room_scan_skipped": ("Room scan not completed", "gesture", 3, False),
    # The recruiter on the Integrity tab (13 Nov 2026).
    "candidate_in_lobby": ("Candidate opened the link", "system", 0, False),
    "recruiter_watch": ("Recruiter started watching", "system", 0, False),
    "recruiter_watch_ended": ("Recruiter stopped watching", "system", 0, False),
    "recruiter_terminated": ("Ended by the recruiter", "system", 0, False),
    # bookkeeping
    "termination": ("Terminated", "system", 0, False),
}

FAMILIES: dict[str, str] = {
    "tab": "Tab switches", "focus": "Focus loss", "fullscreen": "Fullscreen exits",
    "keys": "Key escapes", "face": "Camera", "clipboard": "Clipboard", "devtools": "Dev tools",
    "gaze": "Looking away",
    # 13 Nov 2026 — the anti-cheating checks
    "gesture": "Gesture checks missed", "audio": "Headphones / audio", "light": "Lighting",
    "reading": "Reading pattern",
}

#: Types that count toward the three-warning termination rule.
STRIKE_TYPES: frozenset[str] = frozenset(t for t, (_, _, _, strike) in EVENT_TYPES.items() if strike)

#: Soft look-away warnings (13 Oct 2026) — counted on their own, never strikes.
GAZE_TYPES: frozenset[str] = frozenset({"gaze_away"})
DEFAULT_GAZE_LIMIT = 10


def gaze_limit() -> int:
    """How many look-away warnings end the interview (user decision 13 Oct 2026:
    warnings 1-9 are soft, the 10th ends it). `INTERVIEW_GAZE_WARNING_LIMIT`
    overrides; 0 = never end the interview for looking away."""
    import os
    raw = str(os.getenv("INTERVIEW_GAZE_WARNING_LIMIT", "") or "").strip()
    if not raw:
        return DEFAULT_GAZE_LIMIT
    try:
        return max(0, min(100, int(raw)))
    except ValueError:
        return DEFAULT_GAZE_LIMIT


def count_gaze(events: Iterable) -> int:
    return sum(1 for ev in events if event_type(ev) in GAZE_TYPES)


def gaze_limit_reached(events: Iterable, limit: int | None = None) -> bool:
    lim = gaze_limit() if limit is None else limit
    return lim > 0 and count_gaze(events) >= lim

#: A terminated interview can never score above this.
TERMINATED_CAP = 20
#: At or below this the row is flagged "needs review".
REVIEW_THRESHOLD = 70


def event_type(ev) -> str:
    return str((ev or {}).get("type") or "").strip() if isinstance(ev, dict) else ""


def label_for(t: str) -> str:
    return EVENT_TYPES.get(t, (t.replace("_", " ").title(), "other", 0, False))[0]


#: Proctor-channel copies (18 Nov 2026). The candidate page reports every
#: warning TWICE — to /interview/violation (the authority) and to
#: /proctor/violation as "proctor_tabSwitch" / "proctor_extraFace" — and the
#: proctor copies are merged into the same log when the interview ends. Counted
#: as well, one real incident read as two strikes ("6 of 3 allowed" for three
#: real events). A proctor event with a direct strike within this many seconds
#: is the SAME incident: shown, never counted.
PROCTOR_TYPES: frozenset[str] = frozenset({"proctor_tabSwitch", "proctor_extraFace"})
ECHO_WINDOW_S = 6


def _event_epoch(ev) -> float | None:
    from datetime import datetime, timedelta, timezone
    raw = str((ev or {}).get("timestamp") or (ev or {}).get("at_ist") or "").strip() if isinstance(ev, dict) else ""
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone(timedelta(hours=5, minutes=30)))
    return dt.timestamp()


def proctor_echo_indexes(events: list) -> set[int]:
    """Indexes of proctor-channel events that repeat a direct strike (PURE)."""
    direct = [t for t in (_event_epoch(ev) for ev in events
                          if event_type(ev) in STRIKE_TYPES and event_type(ev) not in PROCTOR_TYPES) if t is not None]
    if not direct:
        return set()
    out: set[int] = set()
    used: set[int] = set()
    for i, ev in enumerate(events):
        if event_type(ev) not in PROCTOR_TYPES:
            continue
        at = _event_epoch(ev)
        if at is None:
            continue
        # Each direct strike may absorb ONE proctor copy.
        best = None
        for j, d in enumerate(direct):
            if j in used or abs(d - at) > ECHO_WINDOW_S:
                continue
            if best is None or abs(d - at) < abs(direct[best] - at):
                best = j
        if best is not None:
            used.add(best)
            out.add(i)
    return out


def counted_events(events: Iterable) -> list[dict]:
    """The events that count: duplicates collapsed, proctor echoes dropped."""
    evs = dedupe_events(events)
    echoes = proctor_echo_indexes(evs)
    return [ev for i, ev in enumerate(evs) if i not in echoes]


def count_strikes(events: Iterable) -> int:
    return sum(1 for ev in counted_events(events) if event_type(ev) in STRIKE_TYPES)


def dedupe_events(events: Iterable) -> list[dict]:
    """Collapse identical (type, timestamp) pairs — keeps order, drops non-dicts."""
    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        key = (event_type(ev), str(ev.get("timestamp") or ev.get("at_ist") or ""))
        if key in seen:
            continue
        seen.add(key)
        out.append(ev)
    return out


def integrity_score(events: Iterable, *, terminated: bool = False) -> int:
    penalty = 0
    for ev in events:
        t = event_type(ev)
        penalty += EVENT_TYPES.get(t, ("", "other", 3, False))[2]
    score = max(0, 100 - penalty)
    if terminated:
        score = min(score, TERMINATED_CAP)
    return int(score)


def summarise(events: Iterable, *, session_status: str = "") -> dict:
    """Per-family counts + score + flags for one interview row."""
    evs = dedupe_events(events)
    echoes = proctor_echo_indexes(evs)
    # The timeline keeps every event; a proctor echo is marked, never counted.
    evs = [({**ev, "echo": True} if i in echoes else ev) for i, ev in enumerate(evs)]
    counted = [ev for ev in evs if not ev.get("echo")]
    by_family: dict[str, int] = defaultdict(int)
    by_type: dict[str, int] = defaultdict(int)
    for ev in counted:
        t = event_type(ev)
        if t == "termination" or not t:
            continue
        fam = EVENT_TYPES.get(t, ("", "other", 0, False))[1]
        by_family[fam] += 1
        by_type[t] += 1
    terminated = str(session_status or "").lower() == "terminated"
    score = integrity_score(counted, terminated=terminated)
    return {
        "events": evs,
        "strikes": count_strikes(counted),
        "gaze_warnings": count_gaze(evs),
        "by_family": {k: by_family.get(k, 0) for k in FAMILIES},
        "by_type": dict(by_type),
        "integrity_score": score,
        "needs_review": score <= REVIEW_THRESHOLD or terminated,
        "event_count": sum(by_type.values()),
        # Phone interviews (25 Nov 2026) — the page reports `phone_interview` once.
        "device": "phone" if by_type.get("phone_interview") else "computer",
    }


def shared_device_flags(rows: list[dict]) -> dict[str, list[str]]:
    """invite_token -> list of other candidate emails seen on the same device/IP."""
    by_device: dict[str, set[str]] = defaultdict(set)
    by_ip: dict[str, set[str]] = defaultdict(set)
    for r in rows:
        email = str(r.get("candidate_email") or "").strip().lower()
        if not email:
            continue
        dev = str(r.get("active_device_id") or "").strip()
        if dev:
            by_device[dev].add(email)
        for ev in r.get("events") or []:
            ip = str((ev or {}).get("ip") or "").strip() if isinstance(ev, dict) else ""
            if ip and ip not in ("127.0.0.1", "::1"):
                by_ip[ip].add(email)
    out: dict[str, list[str]] = {}
    for r in rows:
        email = str(r.get("candidate_email") or "").strip().lower()
        token = str(r.get("invite_token") or "")
        others: set[str] = set()
        dev = str(r.get("active_device_id") or "").strip()
        if dev:
            others |= by_device[dev] - {email}
        for ev in r.get("events") or []:
            ip = str((ev or {}).get("ip") or "").strip() if isinstance(ev, dict) else ""
            if ip and ip in by_ip:
                others |= by_ip[ip] - {email}
        if others and token:
            out[token] = sorted(others)
    return out


CSV_COLUMNS = [
    "candidate_name", "candidate_email", "customer_name", "requirement_title", "scheduled_at",
    "session_status", "integrity_score", "strikes", "tab_switches", "focus_loss", "fullscreen_exits",
    "face_events", "clipboard", "devtools", "looked_away", "reason", "interview_started_at",
    "interview_completed_at", "gesture_missed", "headphones_audio", "lighting", "reading",
]


def _csv_cell(v) -> str:
    s = "" if v is None else str(v)
    return ("'" + s) if s[:1] in ("=", "+", "-", "@") else s


def rows_to_csv(rows: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_COLUMNS)
    for r in rows:
        fam = r.get("by_family") or {}
        w.writerow([_csv_cell(x) for x in (
            r.get("candidate_name"), r.get("candidate_email"), r.get("customer_name"),
            r.get("requirement_title"), r.get("scheduled_at"), r.get("session_status"),
            r.get("integrity_score"), r.get("strikes"), fam.get("tab", 0), fam.get("focus", 0),
            fam.get("fullscreen", 0), fam.get("face", 0), fam.get("clipboard", 0), fam.get("devtools", 0),
            fam.get("gaze", 0), r.get("reason"), r.get("interview_started_at"), r.get("interview_completed_at"),
            fam.get("gesture", 0), fam.get("audio", 0), fam.get("light", 0), fam.get("reading", 0),
        )])
    return buf.getvalue()
