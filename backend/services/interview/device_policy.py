"""Which devices a candidate may sit the interview on — chosen per template
(25 Nov 2026).

Interviews are laptop / PC only by default (12 Oct 2026). Some candidates have
no laptop, so RMG / GM can now tick **"Allow a phone or tablet"** on the
interview template (``weights.devices.allowPhone``). With it on:

* the invite link opens on a phone and the candidate page switches to its phone
  layout (one column, big buttons, the camera small at the top);
* the server no longer refuses a phone User-Agent at verify / login;
* the anti-cheating rules change to what a phone can enforce — the screen
  cannot be shared or recorded on a phone browser, so the page leans on the
  front camera (face, extra faces, look-away), the microphone, and app-switch /
  split-screen / call detection. Every rule is listed in ``PHONE_RULES`` and is
  printed on the candidate's rules page.

A template without the key behaves exactly as before. Everything here is PURE.
"""
from __future__ import annotations

from typing import Any

WEIGHTS_KEY = "devices"

#: What the candidate is told (rules page) and what the page enforces on a phone.
PHONE_RULES = (
    "Keep the front camera on your face all the time — prop the phone up at eye level.",
    "Stay in this app: leaving it, opening another app, a call or notification panel, "
    "split screen or a floating window counts as a warning.",
    "Keep the phone in portrait and the screen on — locking the screen is a warning.",
    "Use the phone's microphone or wired earphones; no one else may speak to you.",
    "Typed questions (pseudo-code, coding) are answered on the phone's keyboard.",
)


def _flag(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    return str(raw or "").strip().lower() in ("true", "1", "yes", "on")


def _raw(weights: Any) -> dict:
    if not isinstance(weights, dict):
        return {}
    raw = weights.get(WEIGHTS_KEY)
    return raw if isinstance(raw, dict) else {}


def clean_config(raw: Any) -> dict:
    """The stored shape (camelCase like the other template weights). Lenient."""
    src = raw if isinstance(raw, dict) else {}
    return {"allowPhone": _flag(src.get("allowPhone"))}


def allow_phone(weights: Any) -> bool:
    """True when this template lets the candidate join from a phone / tablet."""
    return clean_config(_raw(weights))["allowPhone"]


def public_config(weights: Any) -> dict:
    """What the candidate page reads before sign-in (the welcome screen decides
    whether to show "use a laptop" or the phone layout)."""
    on = allow_phone(weights)
    return {
        "allow_phone": on,
        "phone_rules": list(PHONE_RULES) if on else [],
    }
