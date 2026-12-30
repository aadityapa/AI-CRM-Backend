"""The training library — courses and modules from the OneDrive folder (3 Dec 2026).

Folder rule (what RMG keeps in OneDrive):

    Karnex Orbit – Training            ← the folder Settings point at
    ├── Embedded C                     ← a course
    │   ├── 01 - Basics of C           ← module 1 (its files are the material)
    │   └── 02 - Pointers
    └── AUTOSAR …

`sync_library` reads that tree and keeps one `training_courses` row per course folder
and one `training_modules` row per sub-folder (matched by the OneDrive item id, so a
rename keeps the module, its test and everyone's progress). A folder that disappears
is switched off, never deleted. A course folder with files but no sub-folders becomes
one module "Course material". Files one level deeper are listed as "Sub folder/file".

Courses RMG makes by hand (source "upload") keep their files under crm_uploads and are
never touched by a sync — they work before OneDrive is connected.

Files are opened through ONE signed route (`/api/training-files/{module}/{key}`): the
listing that hands out a URL decides who may see it; the URL itself carries an HMAC
(AUTH_SECRET) and an expiry, so a `<video>` / `<iframe>` can load it without a bearer
and a copied link dies after `SIGNED_TTL_S`.
"""
from __future__ import annotations

import hashlib
import hmac
import io
import logging
import re
import time
import zipfile
from datetime import datetime, timezone
from urllib.parse import quote

from fastapi import HTTPException, UploadFile
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from models.training_library import (
    TrainingAssessment, TrainingAssignment, TrainingCourse, TrainingModule, TrainingProgress,
)
from services import ms_graph, training_cdn

log = logging.getLogger("karnex.training.library")

SIGNED_TTL_S = 6 * 3600
#: A link's expiry is rounded up to the hour, so asking again gives the SAME link: the page
#: re-reads a module every 10 s while a test is being written, and a new link each time
#: restarted the video from the beginning (28 Dec 2026).
SIGNED_STEP_S = 3600
MAX_FILE_MB = 300
TEXT_LIMIT = 24000
COURSE_MATERIAL = "Course material"

_POS = re.compile(r"^\s*(\d{1,3})\s*[-–—._)\]:]*\s*(.*)$")
_EXT_KIND = {
    "pdf": "pdf",
    "mp4": "video", "webm": "video", "mov": "video", "m4v": "video", "mkv": "video",
    "mp3": "audio", "m4a": "audio", "wav": "audio",
    "png": "image", "jpg": "image", "jpeg": "image", "gif": "image", "webp": "image",
    "ppt": "slides", "pptx": "slides", "doc": "word", "docx": "word",
    "xls": "sheet", "xlsx": "sheet", "csv": "text", "txt": "text", "md": "text",
}
OFFICE_KINDS = ("slides", "word", "sheet")
MEDIA_EXTENSIONS = {".mp4", ".webm", ".mov", ".m4v", ".mp3", ".m4a", ".wav", ".md"}


# ------------------------------------------------------------------ pure helpers
def _now():
    return datetime.now(timezone.utc)


def _iso(v):
    return v.isoformat() if v else None


def module_folder(name: str) -> tuple[int | None, str]:
    """"01 - Basics of C" → (1, "Basics of C"); "Intro" → (None, "Intro")."""
    m = _POS.match(name or "")
    if m and m.group(2).strip():
        return int(m.group(1)), m.group(2).strip()
    return None, (name or "").strip()


def file_kind(name: str, mime: str | None = None) -> str:
    ext = (name or "").rsplit(".", 1)[-1].lower() if "." in (name or "") else ""
    if ext in _EXT_KIND:
        return _EXT_KIND[ext]
    m = (mime or "").lower()
    for prefix, kind in (("video/", "video"), ("audio/", "audio"), ("image/", "image"), ("text/", "text")):
        if m.startswith(prefix):
            return kind
    return "pdf" if m == "application/pdf" else "other"


def natural_key(name: str) -> tuple:
    """"CAN DAY2.mp4" before "CAN DAY10.mp4" — numbers compare as numbers."""
    return tuple((0, int(p), "") if p.isdigit() else (1, 0, p)
                 for p in re.split(r"(\d+)", (name or "").lower()) if p != "")


def ordered_files(files: list[dict] | None) -> list[dict]:
    """A module's files in the order the employee works through them."""
    return sorted(files or [], key=lambda f: natural_key(f.get("name") or ""))


def file_key(source: str, ident: str) -> str:
    """Short stable key for a file inside a module (the URL segment)."""
    return hashlib.sha1(f"{source}:{ident}".encode("utf-8")).hexdigest()[:16]


def _secret() -> bytes:
    from auth_secret import auth_secret
    return auth_secret().encode("utf-8")


def sign(module_id: int, key: str, exp: int) -> str:
    return hmac.new(_secret(), f"trn|{int(module_id)}|{key}|{int(exp)}".encode("utf-8"),
                    hashlib.sha256).hexdigest()[:40]


def verify(module_id: int, key: str, exp, sig: str, now: float | None = None) -> bool:
    try:
        exp_i = int(exp)
    except (TypeError, ValueError):
        return False
    if exp_i < int(now if now is not None else time.time()):
        return False
    try:
        return hmac.compare_digest(sign(module_id, key, exp_i), str(sig or ""))
    except Exception:  # noqa: BLE001
        return False


def file_url(module_id: int, key: str, *, preview: bool = False, pdf: bool = False,
             now: float | None = None) -> str:
    at = int(now if now is not None else time.time())
    exp = (at // SIGNED_STEP_S + 1) * SIGNED_STEP_S + SIGNED_TTL_S
    tail = "/preview" if preview else ("/pdf" if pdf else "")
    return f"/api/training-files/{int(module_id)}/{quote(key)}{tail}?exp={exp}&sig={sign(module_id, key, exp)}"


def files_out(module: TrainingModule, *, signed: bool = True, only: set[str] | None = None) -> list[dict]:
    """The module's files in order. `only` = the keys that get a signed URL (the files
    the employee has reached); the rest are listed without one."""
    out = []
    for f in ordered_files(module.files):
        row = {k: f.get(k) for k in ("key", "name", "size", "mime", "kind", "source", "modified")}
        if signed and (only is None or f.get("key") in only):
            row["url"] = file_url(module.id, f["key"])
            via_cdn = training_cdn.media_url(row["url"], f.get("kind"))
            if via_cdn:  # our own link stays beside it — the player falls back to it
                row["direct_url"], row["url"] = row["url"], via_cdn
            if f.get("kind") in OFFICE_KINDS and f.get("source") == "onedrive":
                row["preview_url"] = file_url(module.id, f["key"], preview=True)
                if pdf_convertible(f):
                    # 9 Dec 2026: Office files are shown as a PDF OneDrive makes — the Office
                    # preview iframe answered 404 for app sign-ins and is cramped on a phone.
                    row["pdf_url"] = file_url(module.id, f["key"], pdf=True)
        out.append(row)
    return out


def pdf_convertible(f: dict) -> bool:
    name = (f or {}).get("name") or ""
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return (f or {}).get("source") == "onedrive" and ext in ms_graph.PDF_CONVERTIBLE


# ------------------------------------------------------------------ Office → PDF cache
def _pdf_dir():
    from pathlib import Path
    from services.crm_common import CRM_UPLOAD_DIR
    d = Path(CRM_UPLOAD_DIR) / "training_pdf"
    d.mkdir(parents=True, exist_ok=True)
    return d


def pdf_cache_path(f: dict):
    """One cached PDF per OneDrive item and version (its `modified` stamp)."""
    h = hashlib.sha1(f"{f.get('item_id')}|{f.get('modified') or ''}".encode()).hexdigest()[:20]
    return _pdf_dir() / f"{h}.pdf"


def pdf_for(f: dict):
    """The file as a PDF on disk — converted by OneDrive once per version. Raises GraphError."""
    p = pdf_cache_path(f)
    if p.exists() and p.stat().st_size > 0:
        return p
    data = ms_graph.pdf_bytes(f["drive_id"], f["item_id"])
    tmp = p.with_suffix(".part")
    tmp.write_bytes(data)
    tmp.replace(p)
    return p


# ------------------------------------------------------------------ keep in step with OneDrive
#: A read of the library or of someone's courses starts a background sync when the
#: last one is older than this — changes in the OneDrive folder show within minutes.
SYNC_STALE_S = 120
_sync_state = {"running": False, "last_start": 0.0}
_sync_lock = __import__("threading").Lock()
_SYNC_ADVISORY_KEY = 7310911


def _locked_sync(db: Session, user=None) -> dict | None:
    """sync_library under a Postgres advisory lock, so two app processes never sync at
    once (the second one skips). SQLite: no lock."""
    from sqlalchemy import text
    if db.get_bind().dialect.name == "postgresql":
        got = db.execute(text("SELECT pg_try_advisory_xact_lock(:k)"), {"k": _SYNC_ADVISORY_KEY}).scalar()
        if not got:
            db.rollback()
            return None
    return sync_library(db, user)


def sync_soon(*, force: bool = False) -> bool:
    """Start a background OneDrive sync when the last one is stale. Never raises."""
    if not ms_graph.configured():
        return False
    s = onedrive_settings()
    if not (s["link"] or s["owner"]):
        return False
    now = time.time()
    with _sync_lock:
        if _sync_state["running"] or (not force and now - _sync_state["last_start"] < SYNC_STALE_S):
            return False
        _sync_state["running"], _sync_state["last_start"] = True, now

    def run():
        try:
            from crm_db import get_session_factory
            db = get_session_factory()()
            try:
                if not force:
                    last = db.execute(select(func.max(TrainingCourse.last_synced_at))
                                      .where(TrainingCourse.source == "onedrive")).scalar()
                    if last is not None:
                        if last.tzinfo is None:
                            last = last.replace(tzinfo=timezone.utc)
                        if (_now() - last).total_seconds() < SYNC_STALE_S:
                            return
                out = _locked_sync(db)
                if out:
                    log.info("training.onedrive_sync auto %s", out)
            finally:
                db.close()
        except Exception as exc:  # noqa: BLE001
            log.warning("training.onedrive_sync auto failed: %s", exc)
        finally:
            with _sync_lock:
                _sync_state["running"] = False

    __import__("threading").Thread(target=run, name="training-onedrive-sync", daemon=True).start()
    return True


def run_sync_job(db: Session) -> dict:
    """Scheduler job (every pass): read the OneDrive folder again."""
    if not ms_graph.configured():
        return {"skipped": "OneDrive not connected"}
    s = onedrive_settings()
    if not (s["link"] or s["owner"]):
        return {"skipped": "no folder set"}
    out = _locked_sync(db)
    return out or {"skipped": "another process is syncing"}


# ------------------------------------------------------------------ settings / status
def onedrive_settings() -> dict:
    from services.org_settings import setting
    return {"owner": setting("training.onedrive_owner").strip(),
            "folder": setting("training.onedrive_folder").strip(),
            "link": setting("training.onedrive_link").strip()}


def save_settings(db: Session, *, owner: str | None, folder: str | None, link: str | None) -> dict:
    from models import AppSetting
    from services.org_settings import invalidate

    for key, value in (("training.onedrive_owner", owner), ("training.onedrive_folder", folder),
                       ("training.onedrive_link", link)):
        if value is None:
            continue
        value = value.strip()
        if len(value) > 255:
            raise HTTPException(status_code=400, detail="That value is too long (255 characters at most).")
        if key == "training.onedrive_owner" and value and "@" not in value:
            raise HTTPException(status_code=400, detail="The OneDrive owner must be an email address.")
        if key == "training.onedrive_link" and value and not value.lower().startswith("https://"):
            raise HTTPException(status_code=400, detail="A share link starts with https://")
        row = db.get(AppSetting, key)
        if row is None and value:
            db.add(AppSetting(key=key, value=value, description="Training library (OneDrive)"))
        elif row is not None and value:
            row.value = value
        elif row is not None:
            db.delete(row)
    db.commit()
    invalidate()
    return onedrive_settings()


def status(db: Session) -> dict:
    s = onedrive_settings()
    last = db.execute(select(func.max(TrainingCourse.last_synced_at))
                      .where(TrainingCourse.source == "onedrive")).scalar()
    return {"configured": ms_graph.configured(), "missing_env": ms_graph.missing_env(),
            "settings": s, "ready": ms_graph.configured() and bool(s["link"] or s["owner"]),
            "last_synced_at": _iso(last)}


# ------------------------------------------------------------------ sync
def _file_entry(item: dict, drive_id: str, prefix: str = "") -> dict:
    name = (prefix + item["name"]) if prefix else item["name"]
    return {"key": file_key("onedrive", item["id"]), "name": name, "size": item.get("size"),
            "mime": item.get("mime"), "kind": file_kind(item["name"], item.get("mime")),
            "source": "onedrive", "item_id": item["id"], "drive_id": drive_id,
            "modified": item.get("modified")}


def _folder_files(drive_id: str, folder_id: str) -> list[dict]:
    files: list[dict] = []
    for it in ms_graph.children(drive_id, folder_id):
        if it["folder"]:
            for sub in ms_graph.children(drive_id, it["id"]):
                if not sub["folder"]:
                    files.append(_file_entry(sub, drive_id, prefix=f"{it['name']}/"))
        elif not it["name"].startswith("~$"):
            files.append(_file_entry(it, drive_id))
    return ordered_files(files)


def sync_library(db: Session, user=None) -> dict:
    """Read the OneDrive training folder into courses and modules. Raises GraphError."""
    s = onedrive_settings()
    root = ms_graph.root_folder(owner=s["owner"], folder=s["folder"], link=s["link"])
    drive_id = root["drive_id"]
    now = _now()
    seen_courses: set[int] = set()
    counts = {"courses": 0, "modules": 0, "files": 0, "new_courses": 0, "new_modules": 0}
    existing = {c.item_id: c for c in db.execute(
        select(TrainingCourse).where(TrainingCourse.source == "onedrive")).scalars()}
    for folder in sorted((c for c in ms_graph.children(drive_id, root["item_id"]) if c["folder"]),
                         key=lambda c: c["name"].lower()):
        course = existing.get(folder["id"])
        if course is None:
            course = TrainingCourse(title=folder["name"][:200], source="onedrive", drive_id=drive_id,
                                    item_id=folder["id"], created_by_name=getattr(user, "full_name", None))
            db.add(course); db.flush()
            counts["new_courses"] += 1
        course.title = folder["name"][:200]
        course.drive_id = drive_id
        course.folder_path = f"{root.get('name') or ''}/{folder['name']}"[:500]
        course.active = True
        course.last_synced_at = now
        course.updated_at = now
        seen_courses.add(course.id)
        counts["courses"] += 1

        mods = {m.item_id: m for m in db.execute(
            select(TrainingModule).where(TrainingModule.course_id == course.id)).scalars()}
        # An order fixed by hand (0181) survives a sync; new folders go to the end.
        keep_order = bool(course.custom_order)
        next_pos = max((m.position or 0 for m in mods.values()), default=0)
        items = ms_graph.children(drive_id, folder["id"])
        subfolders = [i for i in items if i["folder"]]
        seen_mods: set[int] = set()
        if subfolders:
            ordered = sorted(subfolders, key=lambda i: (module_folder(i["name"])[0] or 999, i["name"].lower()))
            for idx, sub in enumerate(ordered, start=1):
                pos, title = module_folder(sub["name"])
                mod = mods.get(sub["id"])
                is_new = mod is None
                if mod is None:
                    mod = TrainingModule(course_id=course.id, item_id=sub["id"], title=title[:200])
                    db.add(mod)
                    counts["new_modules"] += 1
                mod.title = title[:200] or sub["name"][:200]
                mod.folder_name = sub["name"][:255]
                if not keep_order:
                    mod.position = pos or idx
                elif is_new:
                    next_pos += 1
                    mod.position = next_pos
                mod.files = _folder_files(drive_id, sub["id"])
                mod.active = True
                mod.updated_at = now
                db.flush()
                seen_mods.add(mod.id)
                counts["modules"] += 1
                counts["files"] += len(mod.files)
        else:
            loose = ordered_files([_file_entry(i, drive_id) for i in items if not i["name"].startswith("~$")])
            if loose:
                mod = mods.get(folder["id"])
                if mod is None:
                    mod = TrainingModule(course_id=course.id, item_id=folder["id"], title=COURSE_MATERIAL)
                    db.add(mod)
                    counts["new_modules"] += 1
                mod.position, mod.folder_name, mod.files, mod.active = 1, folder["name"][:255], loose, True
                mod.updated_at = now
                db.flush()
                seen_mods.add(mod.id)
                counts["modules"] += 1
                counts["files"] += len(loose)
        for m in mods.values():
            if m.id not in seen_mods and m.active:
                m.active = False
                m.updated_at = now
    for c in existing.values():
        if c.id not in seen_courses and c.active:
            c.active = False
            c.updated_at = now
    db.commit()
    return {"folder": root.get("name"), "web_url": root.get("web_url"), **counts}


# ------------------------------------------------------------------ hand-made courses
def create_course(db: Session, user, *, title: str, description: str | None = None) -> TrainingCourse:
    title = (title or "").strip()
    if len(title) < 2:
        raise HTTPException(status_code=400, detail="Give the course a name.")
    c = TrainingCourse(title=title[:200], description=(description or "").strip() or None, source="upload",
                       created_by_name=getattr(user, "full_name", None) or getattr(user, "username", None))
    db.add(c); db.commit()
    return c


def course_or_404(db: Session, course_id: int) -> TrainingCourse:
    c = db.get(TrainingCourse, course_id)
    if not c:
        raise HTTPException(status_code=404, detail="Course not found")
    return c


def module_or_404(db: Session, module_id: int) -> TrainingModule:
    m = db.get(TrainingModule, module_id)
    if not m:
        raise HTTPException(status_code=404, detail="Module not found")
    return m


def update_course(db: Session, course: TrainingCourse, *, title=None, description=None) -> TrainingCourse:
    if title is not None:
        if course.source == "onedrive":
            raise HTTPException(status_code=400, detail="Rename the folder in OneDrive and sync — the course "
                                                        "takes the folder's name.")
        if len(title.strip()) < 2:
            raise HTTPException(status_code=400, detail="Give the course a name.")
        course.title = title.strip()[:200]
    if description is not None:
        course.description = description.strip() or None
    course.updated_at = _now()
    db.commit()
    return course


def delete_course(db: Session, course: TrainingCourse) -> None:
    if course.source == "onedrive":
        raise HTTPException(status_code=400, detail="This course comes from OneDrive — remove the folder there "
                                                    "and sync; it is then switched off.")
    used = db.execute(select(func.count()).select_from(TrainingAssignment)
                      .where(TrainingAssignment.course_id == course.id)).scalar() or 0
    if used:
        raise HTTPException(status_code=409, detail=f"{used} employee(s) were given this course — it cannot be "
                                                    "deleted. Cancel their training first.")
    db.delete(course); db.commit()


def add_module(db: Session, course: TrainingCourse, *, title: str, position: int | None = None) -> TrainingModule:
    if course.source == "onedrive":
        raise HTTPException(status_code=400, detail="Add a numbered folder in OneDrive and sync.")
    title = (title or "").strip()
    if len(title) < 2:
        raise HTTPException(status_code=400, detail="Give the module a name.")
    if position is None:
        position = (db.execute(select(func.max(TrainingModule.position))
                               .where(TrainingModule.course_id == course.id)).scalar() or 0) + 1
    m = TrainingModule(course_id=course.id, title=title[:200], position=int(position), files=[])
    db.add(m); db.commit()
    return m


def update_module(db: Session, module: TrainingModule, **changes) -> TrainingModule:
    course = db.get(TrainingCourse, module.course_id)
    for field in ("description", "key_points"):
        if changes.get(field) is not None:
            setattr(module, field, changes[field].strip() or None)
    if changes.get("minutes") is not None:
        module.minutes = max(0, min(10000, int(changes["minutes"]))) or None
    if course and course.source == "upload":
        if changes.get("title") is not None and len(changes["title"].strip()) >= 2:
            module.title = changes["title"].strip()[:200]
        if changes.get("position") is not None:
            module.position = max(1, int(changes["position"]))
    module.updated_at = _now()
    db.commit()
    return module


def delete_module(db: Session, module: TrainingModule) -> None:
    course = db.get(TrainingCourse, module.course_id)
    if course and course.source == "onedrive":
        raise HTTPException(status_code=400, detail="Remove the folder in OneDrive and sync.")
    used = db.execute(select(func.count()).select_from(TrainingProgress)
                      .where(TrainingProgress.module_id == module.id)).scalar() or 0
    if used:
        raise HTTPException(status_code=409, detail="Employees are already on this module — it cannot be deleted.")
    db.delete(module); db.commit()


def upload_file(db: Session, module: TrainingModule, upload: UploadFile) -> TrainingModule:
    import uuid
    from pathlib import Path

    from services.crm_common import ALLOWED_UPLOAD_EXTENSIONS, CRM_UPLOAD_DIR, read_upload_capped

    course = db.get(TrainingCourse, module.course_id)
    if course and course.source == "onedrive":
        raise HTTPException(status_code=400, detail="Put the file in the module's OneDrive folder and sync.")
    name = (upload.filename or "file").replace("\\", "/").rsplit("/", 1)[-1][:200]
    ext = Path(name).suffix.lower()[:10]
    if ext not in ALLOWED_UPLOAD_EXTENSIONS | MEDIA_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"File type '{ext or 'unknown'}' is not accepted for training.")
    data = read_upload_capped(upload, MAX_FILE_MB * 1024 * 1024)
    folder = CRM_UPLOAD_DIR / "training" / str(module.id)
    folder.mkdir(parents=True, exist_ok=True)
    stored = f"{uuid.uuid4().hex}{ext}"
    (folder / stored).write_bytes(data)
    url, size = f"/api/crm-files/training/{module.id}/{stored}", len(data)
    entry = {"key": file_key("local", url), "name": name, "size": size, "mime": upload.content_type,
             "kind": file_kind(name, upload.content_type), "source": "local", "url": url,
             "modified": _now().isoformat()}
    module.files = [*(module.files or []), entry]
    module.updated_at = _now()
    db.commit()
    return module


def remove_file(db: Session, module: TrainingModule, key: str) -> TrainingModule:
    files = module.files or []
    hit = next((f for f in files if f.get("key") == key), None)
    if not hit:
        raise HTTPException(status_code=404, detail="File not found")
    if hit.get("source") == "onedrive":
        raise HTTPException(status_code=400, detail="Remove the file in OneDrive and sync.")
    module.files = [f for f in files if f.get("key") != key]
    module.updated_at = _now()
    db.commit()
    return module


def find_file(module: TrainingModule, key: str) -> dict:
    hit = next((f for f in module.files or [] if f.get("key") == key), None)
    if not hit:
        raise HTTPException(status_code=404, detail="File not found")
    return hit


# ------------------------------------------------------------------ library read
def assessments_by_module(db: Session, module_ids) -> dict[int, dict]:
    """{module id: {None: final test, file key: that file's test}}."""
    ids = list(module_ids)
    if not ids:
        return {}
    out: dict[int, dict] = {}
    for a in db.execute(select(TrainingAssessment).where(TrainingAssessment.module_id.in_(ids))).scalars():
        out.setdefault(a.module_id, {})[a.file_key] = a
    return out


def is_approved(a: TrainingAssessment | None) -> bool:
    return bool(a and a.status == "approved" and a.questions)


def assessment_brief(a: TrainingAssessment | None) -> dict | None:
    if a is None:
        return None
    return {"id": a.id, "status": a.status, "questions": len(a.questions or []), "pass_mark": a.pass_mark,
            "drafted_by": a.drafted_by, "approved_by_name": a.approved_by_name, "approved_at": _iso(a.approved_at),
            "file_key": a.file_key, "has_key_points": bool(a.key_points)}


def module_out(m: TrainingModule, tests_of: dict | None = None, *, signed: bool = False) -> dict:
    """`tests_of` = {None: final test, file key: file test} for this module."""
    tests_of = tests_of or {}
    files = files_out(m, signed=signed)
    for f in files:
        f["test"] = assessment_brief(tests_of.get(f["key"]))
    briefs = [assessment_brief(a) for a in tests_of.values() if a is not None]
    return {"id": m.id, "course_id": m.course_id, "position": m.position, "title": m.title,
            "folder_name": m.folder_name, "description": m.description, "key_points": m.key_points,
            "minutes": m.minutes, "active": bool(m.active),
            "files": files, "file_count": len(m.files or []),
            "assessment": assessment_brief(tests_of.get(None)),
            "module_test_required": len(m.files or []) >= 2,
            "module_test_missing": len(m.files or []) >= 2 and not is_approved(tests_of.get(None)),
            "file_tests_approved": sum(1 for f in files if (f["test"] or {}).get("status") == "approved"),
            "tests_total": len(briefs),
            "tests_approved": sum(1 for b in briefs if b["status"] == "approved"),
            "tests_to_approve": sum(1 for b in briefs if b["status"] != "approved" and b["questions"])}


def library(db: Session, *, include_inactive: bool = False) -> list[dict]:
    q = select(TrainingCourse).order_by(TrainingCourse.active.desc(), TrainingCourse.title)
    if not include_inactive:
        q = q.where(TrainingCourse.active.is_(True))
    courses = list(db.execute(q).scalars())
    if not courses:
        return []
    mods = list(db.execute(select(TrainingModule).where(TrainingModule.course_id.in_([c.id for c in courses]))
                           .order_by(TrainingModule.position, TrainingModule.id)).scalars())
    tests = assessments_by_module(db, [m.id for m in mods])
    learners = dict(db.execute(
        select(TrainingAssignment.course_id, func.count(TrainingAssignment.id))
        .where(TrainingAssignment.status == "Active").group_by(TrainingAssignment.course_id)).all())
    by_course: dict[int, list] = {}
    for m in mods:
        if m.active or include_inactive:
            by_course.setdefault(m.course_id, []).append(module_out(m, tests.get(m.id)))
    out = []
    for c in courses:
        ms = by_course.get(c.id, [])
        out.append({
            "id": c.id, "title": c.title, "description": c.description, "source": c.source,
            "folder_path": c.folder_path, "active": bool(c.active), "last_synced_at": _iso(c.last_synced_at),
            "custom_order": bool(getattr(c, "custom_order", False)),
            "order_set_by_name": getattr(c, "order_set_by_name", None),
            "order_set_at": _iso(getattr(c, "order_set_at", None)),
            "modules": ms, "module_count": len(ms),
            "tests_approved": sum(m["tests_approved"] for m in ms),
            "tests_to_approve": sum(m["tests_to_approve"] for m in ms),
            "module_tests_missing": sum(1 for m in ms if m["module_test_missing"]),
            "file_count": sum(m["file_count"] for m in ms),
            "learners": int(learners.get(c.id, 0)),
        })
    return out


# ------------------------------------------------------------------ module order (21 Dec 2026)
def set_course_order(db: Session, course: TrainingCourse, module_ids: list[int], *, user=None) -> list[TrainingModule]:
    """Make `module_ids` the course's default order (Admin / RMG). Every active module
    must be listed once; switched-off modules keep a place after them. A OneDrive sync
    keeps this order (`custom_order`). Trainees already learning keep their own order."""
    mods = list(db.execute(select(TrainingModule).where(TrainingModule.course_id == course.id)
                           .order_by(TrainingModule.position, TrainingModule.id)).scalars())
    active = {m.id: m for m in mods if m.active}
    wanted = [int(i) for i in module_ids]
    if len(set(wanted)) != len(wanted) or set(wanted) != set(active):
        raise HTTPException(status_code=400, detail="List every module of the course once, in the new order.")
    for pos, mid in enumerate(wanted, start=1):
        active[mid].position = pos
    rest = [m for m in mods if not m.active]
    for pos, m in enumerate(rest, start=len(wanted) + 1):
        m.position = pos
    course.custom_order = True
    course.order_set_by_name = (getattr(user, "full_name", None) or getattr(user, "username", None) or None)
    course.order_set_at = datetime.now(timezone.utc)
    course.updated_at = course.order_set_at
    db.commit()
    return [active[i] for i in wanted]


def reset_course_order(db: Session, course: TrainingCourse) -> None:
    """Back to the OneDrive folder numbers ("03 - CAN-TP" → 3); the next sync keeps it in step."""
    for m in db.execute(select(TrainingModule).where(TrainingModule.course_id == course.id)).scalars():
        pos, _ = module_folder(m.folder_name or "")
        if pos:                                  # a hand-made course keeps its own order
            m.position = pos
    course.custom_order = False
    course.order_set_by_name = None
    course.order_set_at = None
    course.updated_at = datetime.now(timezone.utc)
    db.commit()


# ------------------------------------------------------------------ text for the AI
def _pdf_text(data: bytes) -> str:
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    return "\n".join((p.extract_text() or "") for p in reader.pages[:80])


def _docx_text(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        xml = z.read("word/document.xml").decode("utf-8", "ignore")
    return re.sub(r"\s+", " ", " ".join(re.findall(r"<w:t[^>]*>([^<]*)</w:t>", xml)))


def _pptx_text(data: bytes) -> str:
    parts = []
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        slides = sorted((n for n in z.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)),
                        key=lambda n: int(re.findall(r"\d+", n)[-1]))
        for i, n in enumerate(slides, start=1):
            xml = z.read(n).decode("utf-8", "ignore")
            words = " ".join(re.findall(r"<a:t>([^<]*)</a:t>", xml)).strip()
            if words:
                parts.append(f"[Slide {i}] {words}")
    return "\n".join(parts)


def text_from_bytes(name: str, data: bytes) -> str:
    ext = (name or "").rsplit(".", 1)[-1].lower()
    try:
        if ext == "pdf":
            return _pdf_text(data)
        if ext == "docx":
            return _docx_text(data)
        if ext == "pptx":
            return _pptx_text(data)
        if ext in ("txt", "md", "csv"):
            return data.decode("utf-8", "ignore")
    except Exception:  # noqa: BLE001
        log.info("training: could not read text from %s", name, exc_info=True)
    return ""


def _file_bytes(f: dict) -> bytes:
    if f.get("source") == "local":
        from services.crm_common import resolve_crm_file
        rel = (f.get("url") or "").replace("/api/crm-files/", "", 1)
        path = resolve_crm_file(rel)
        return path.read_bytes() if path else b""
    return ms_graph.download_bytes(f["drive_id"], f["item_id"])


def file_text(module: TrainingModule, key: str, key_points: str | None,
              limit: int = TEXT_LIMIT) -> tuple[str, list[str]]:
    """What the AI drafts ONE file's test from: RMG's key points for that file + the
    file's own text (a PDF / Word / PowerPoint; a video has none)."""
    f = find_file(module, key)
    chunks, used = [], []
    if key_points:
        chunks.append(f"KEY POINTS OF {f['name']} FROM RMG:\n{key_points}")
    if f.get("kind") in ("pdf", "word", "slides", "text"):
        try:
            text = text_from_bytes(f["name"], _file_bytes(f))
        except Exception:  # noqa: BLE001
            log.info("training: could not fetch %s", f.get("name"), exc_info=True)
            text = ""
        if text.strip():
            chunks.append(f"FILE {f['name']}:\n{text.strip()}")
            used.append(f["name"])
    if f.get("kind") in ("video", "audio"):            # what the video says (7 Dec 2026)
        from services.training_media_text import cached
        spoken = cached(module.id, key)
        if spoken.strip():
            chunks.append(f"WHAT {f['name']} SAYS (transcribed from its audio):\n{spoken.strip()}")
            used.append(f["name"])
    return "\n\n".join(chunks)[:limit], used


def module_text(module: TrainingModule, limit: int = TEXT_LIMIT) -> tuple[str, list[str]]:
    """What the AI drafts the test from: RMG's key points + the readable files."""
    chunks, used = [], []
    if module.key_points:
        chunks.append("KEY POINTS FROM RMG:\n" + module.key_points)
    if module.description:
        chunks.append("ABOUT THE MODULE:\n" + module.description)
    for f in module.files or []:
        if sum(len(c) for c in chunks) >= limit:
            break
        if f.get("kind") not in ("pdf", "word", "slides", "text"):
            continue
        try:
            text = text_from_bytes(f["name"], _file_bytes(f))
        except Exception:  # noqa: BLE001
            log.info("training: could not fetch %s", f.get("name"), exc_info=True)
            text = ""
        if text.strip():
            chunks.append(f"FILE {f['name']}:\n{text.strip()}")
            used.append(f["name"])
    return "\n\n".join(chunks)[:limit], used
