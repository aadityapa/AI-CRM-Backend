"""Microsoft Graph — read the OneDrive training folder (3 Dec 2026).

Orbit reads ONE folder (Settings ▸ Organisation ▸ Training: the OneDrive owner's
email + the folder path, or a share link) with an app registration that has the
application permission Files.Read.All (or Sites.Selected). Three env lines on the
server, never in the database or the chat:

    MS_GRAPH_TENANT_ID      Directory (tenant) ID
    MS_GRAPH_CLIENT_ID      Application (client) ID
    MS_GRAPH_CLIENT_SECRET  the secret's Value

Everything here is a thin, explicit wrapper around four Graph calls (folder by path /
by share link, list children, one item with its short-lived download URL, the Office
preview URL). Failures raise `GraphError` with a plain reason the library page prints.
The token is cached per process until a minute before it expires.
"""
from __future__ import annotations

import base64
import logging
import os
import threading
import time
from urllib.parse import quote

log = logging.getLogger("karnex.training.graph")

GRAPH = "https://graph.microsoft.com/v1.0"
TIMEOUT_S = 20
ENV_KEYS = ("MS_GRAPH_TENANT_ID", "MS_GRAPH_CLIENT_ID", "MS_GRAPH_CLIENT_SECRET")

_lock = threading.Lock()
_token: dict = {"value": "", "exp": 0.0}


class GraphError(RuntimeError):
    """A Graph call failed; the message is safe to show on the page."""


class NotFound(GraphError):
    """The item is gone from OneDrive (deleted, moved or replaced since the last sync)."""


def missing_env() -> list[str]:
    return [k for k in ENV_KEYS if not (os.environ.get(k) or "").strip()]


def configured() -> bool:
    return not missing_env()


def _http():
    import httpx
    return httpx


def token() -> str:
    if not configured():
        raise GraphError("OneDrive is not connected yet — the server needs " + ", ".join(missing_env()) + ".")
    now = time.time()
    with _lock:
        if _token["value"] and _token["exp"] - 60 > now:
            return _token["value"]
    tenant = os.environ["MS_GRAPH_TENANT_ID"].strip()
    data = {
        "client_id": os.environ["MS_GRAPH_CLIENT_ID"].strip(),
        "client_secret": os.environ["MS_GRAPH_CLIENT_SECRET"].strip(),
        "scope": "https://graph.microsoft.com/.default",
        "grant_type": "client_credentials",
    }
    try:
        r = _http().post(f"https://login.microsoftonline.com/{quote(tenant)}/oauth2/v2.0/token",
                         data=data, timeout=TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001
        raise GraphError(f"Could not reach Microsoft sign-in ({type(exc).__name__}).") from exc
    if r.status_code != 200:
        try:
            body = r.json()
            why = body.get("error_description") or body.get("error") or ""
        except Exception:  # noqa: BLE001
            why = ""
        why = (why.splitlines() or [""])[0][:200]
        raise GraphError(f"Microsoft refused the app sign-in ({r.status_code}). {why} "
                         "Check the tenant ID, client ID and secret on the server.")
    body = r.json()
    with _lock:
        _token["value"] = body.get("access_token") or ""
        _token["exp"] = now + int(body.get("expires_in") or 3600)
        return _token["value"]


def _get(path_or_url: str, params: dict | None = None) -> dict:
    url = path_or_url if path_or_url.startswith("http") else GRAPH + path_or_url
    try:
        r = _http().get(url, params=params, headers={"Authorization": f"Bearer {token()}"}, timeout=TIMEOUT_S)
    except GraphError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise GraphError(f"Could not reach OneDrive ({type(exc).__name__}).") from exc
    if r.status_code == 404:
        raise NotFound("OneDrive says the folder or file was not found — check the owner email and folder path.")
    if r.status_code in (401, 403):
        raise GraphError("OneDrive refused access (" + str(r.status_code) + ") — the app needs Files.Read.All "
                         "(or Sites.Selected on this site) with admin consent granted.")
    if r.status_code >= 400:
        raise GraphError(f"OneDrive answered {r.status_code}.")
    return r.json()


def share_id(link: str) -> str:
    """The Graph id of a sharing link (`u!` + base64url, no padding)."""
    b = base64.urlsafe_b64encode(link.strip().encode("utf-8")).decode("ascii").rstrip("=")
    return "u!" + b


def root_folder(*, owner: str = "", folder: str = "", link: str = "") -> dict:
    """The training folder as {drive_id, item_id, name, web_url}."""
    if link:
        item = _get(f"/shares/{share_id(link)}/driveItem")
    else:
        if not owner:
            raise GraphError("Set the OneDrive owner's email (or a share link to the folder) first.")
        path = "/".join(quote(p) for p in folder.strip("/").split("/") if p)
        item = _get(f"/users/{quote(owner.strip())}/drive/root:/{path}" if path
                    else f"/users/{quote(owner.strip())}/drive/root")
    if "folder" not in item:
        raise GraphError("That OneDrive address is a file, not a folder.")
    return {"drive_id": (item.get("parentReference") or {}).get("driveId") or item.get("driveId") or "",
            "item_id": item.get("id"), "name": item.get("name"), "web_url": item.get("webUrl")}


def children(drive_id: str, item_id: str) -> list[dict]:
    """Every child of a folder (pages followed), trimmed to what the library keeps."""
    out: list[dict] = []
    url = f"/drives/{quote(drive_id)}/items/{quote(item_id)}/children"
    params: dict | None = {"$top": "200"}
    for _ in range(50):
        body = _get(url, params)
        for it in body.get("value") or []:
            out.append({
                "id": it.get("id"), "name": it.get("name") or "", "size": it.get("size"),
                "folder": "folder" in it,
                "mime": ((it.get("file") or {}).get("mimeType")) or None,
                "modified": it.get("lastModifiedDateTime"),
            })
        nxt = body.get("@odata.nextLink")
        if not nxt:
            break
        url, params = nxt, None
    return out


def download_url(drive_id: str, item_id: str) -> str:
    """A pre-authenticated URL Microsoft keeps valid for a few minutes."""
    item = _get(f"/drives/{quote(drive_id)}/items/{quote(item_id)}")
    url = item.get("@microsoft.graph.downloadUrl")
    if not url:
        raise GraphError("OneDrive gave no download address for that file.")
    return url


def preview_url(drive_id: str, item_id: str) -> str:
    """An embeddable viewer for Office files (PowerPoint, Word, Excel)."""
    try:
        r = _http().post(f"{GRAPH}/drives/{quote(drive_id)}/items/{quote(item_id)}/preview",
                         headers={"Authorization": f"Bearer {token()}"}, json={}, timeout=TIMEOUT_S)
    except GraphError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise GraphError(f"Could not reach OneDrive ({type(exc).__name__}).") from exc
    if r.status_code == 404:
        raise NotFound("This file was changed or moved in OneDrive — Orbit is refreshing the list, reopen it in a moment.")
    if r.status_code >= 400:
        raise GraphError(f"OneDrive could not make a preview ({r.status_code}).")
    url = (r.json() or {}).get("getUrl")
    if not url:
        raise GraphError("OneDrive gave no preview for that file.")
    return url


#: Office files Graph can turn into a PDF (GET …/content?format=pdf).
PDF_CONVERTIBLE = {"doc", "docx", "ppt", "pptx", "pps", "ppsx", "xls", "xlsx", "rtf", "odt", "odp", "ods"}


def pdf_bytes(drive_id: str, item_id: str, limit: int = 120 * 1024 * 1024) -> bytes:
    """The file converted to PDF by OneDrive — the same pages on a phone and a laptop."""
    try:
        r = _http().get(f"{GRAPH}/drives/{quote(drive_id)}/items/{quote(item_id)}/content",
                        params={"format": "pdf"}, headers={"Authorization": f"Bearer {token()}"},
                        timeout=120, follow_redirects=True)
    except GraphError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise GraphError(f"Could not reach OneDrive ({type(exc).__name__}).") from exc
    if r.status_code == 404:
        raise NotFound("This file was changed or moved in OneDrive — Orbit is refreshing the list, reopen it in a moment.")
    if r.status_code >= 400:
        raise GraphError(f"OneDrive could not turn this file into a PDF ({r.status_code}).")
    if not r.content.startswith(b"%PDF"):
        raise GraphError("OneDrive did not send a PDF for this file.")
    return r.content[:limit]


def download_bytes(drive_id: str, item_id: str, limit: int = 40 * 1024 * 1024) -> bytes:
    url = download_url(drive_id, item_id)
    r = _http().get(url, timeout=60, follow_redirects=True)
    if r.status_code == 404:
        raise NotFound("This file was changed or moved in OneDrive.")
    if r.status_code >= 400:
        raise GraphError(f"OneDrive download failed ({r.status_code}).")
    return r.content[:limit]
