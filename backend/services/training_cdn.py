"""Training videos through CloudFront (28 Dec 2026).

Almost all the data that leaves the server is training video. AWS bills it from EC2 after
100 GB a month; EC2 → CloudFront is free and CloudFront's pay-as-you-go tier gives the
first 1 TB a month free. So a video / audio file's link may point at a CloudFront
distribution whose origin is this server.

* `TRAINING_CDN_BASE_URL` — `https://<id>.cloudfront.net` (or our own host name). Blank or
  not a plain https origin = off, and every link is ours as before.
* The distribution's ORIGIN PATH is `/api/training-files`, so it can reach nothing else:
  `/api/training-files/3/abc?exp=…&sig=…` becomes `<base>/3/abc?exp=…&sig=…`. The signature
  is still checked here on every request (the distribution must not cache, and must pass
  the query string on).
* Only video and audio: everything else is read with fetch(), which would need CORS.
"""
from __future__ import annotations

import os
import re

PREFIX = "/api/training-files"
MEDIA_KINDS = ("video", "audio")
_ORIGIN = re.compile(r"https://[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:\d{1,5})?", re.I)


def base() -> str:
    raw = (os.getenv("TRAINING_CDN_BASE_URL") or "").strip().rstrip("/")
    return raw if _ORIGIN.fullmatch(raw) else ""


def csp_source() -> str:
    """What `media-src` needs so the page may play from the distribution ("" = nothing)."""
    b = base()
    return f" {b}" if b else ""


def media_url(path: str, kind: str | None) -> str | None:
    """The CloudFront link of one of OUR signed training links, or None when it stays ours."""
    b = base()
    if not b or kind not in MEDIA_KINDS or not path.startswith(PREFIX + "/"):
        return None
    return b + path[len(PREFIX):]
