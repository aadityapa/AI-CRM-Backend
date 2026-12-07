"""What a training VIDEO / audio file says, as text (7 Dec 2026).

User rule: every file ends with its test, and the test must be there at once — no
waiting for RMG to type key points for a video. So the server listens to the file:
the audio is pulled out with ffmpeg (mono 16 kHz MP3, 5-minute pieces — each well under
the transcription upload limit), each piece is transcribed (`ai.transcribe_speech_bytes`,
priced in AI Costs) and the joined text is cached on disk per file, so a file is only
ever transcribed once (`crm_uploads/training_transcripts/<module>-<hash>.txt`).
`training_library.file_text` reads the cache, so the ordinary test draft works from it.
"""
from __future__ import annotations

import hashlib
import logging
import os
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

log = logging.getLogger("karnex.training.media")

MEDIA_KINDS = ("video", "audio")
SEGMENT_S = 300                       # 5-minute pieces
PARALLEL = 3
MAX_MINUTES = 240                     # a 4-hour file is the most we listen to


def is_media(f: dict) -> bool:
    return (f or {}).get("kind") in MEDIA_KINDS


def _dir() -> Path:
    from services.crm_common import CRM_UPLOAD_DIR
    d = Path(CRM_UPLOAD_DIR) / "training_transcripts"
    d.mkdir(parents=True, exist_ok=True)
    return d


def cache_path(module_id: int, key: str) -> Path:
    h = hashlib.sha1(f"{module_id}:{key}".encode()).hexdigest()[:16]
    return _dir() / f"{module_id}-{h}.txt"


def cached(module_id: int, key: str) -> str:
    try:
        p = cache_path(module_id, key)
        return p.read_text("utf-8") if p.exists() else ""
    except Exception:  # noqa: BLE001
        return ""


def _download(f: dict, dest: Path) -> None:
    """The media file onto local disk (streamed — a video can be 600 MB)."""
    if f.get("source") == "local":
        from services.crm_common import resolve_crm_file
        rel = (f.get("url") or "").replace("/api/crm-files/", "", 1)
        src = resolve_crm_file(rel)
        if not src:
            raise RuntimeError("the uploaded file is missing")
        shutil.copyfile(src, dest)
        return
    import httpx

    from services import ms_graph
    url = ms_graph.download_url(f["drive_id"], f["item_id"])
    with httpx.stream("GET", url, timeout=httpx.Timeout(60, read=300), follow_redirects=True) as r:
        if r.status_code >= 400:
            raise RuntimeError(f"OneDrive download failed ({r.status_code})")
        with open(dest, "wb") as out:
            for chunk in r.iter_bytes(1024 * 1024):
                out.write(chunk)


def audio_command(ffmpeg: str, src: str, pattern: str) -> list[str]:
    """PURE: the audio only, mono 16 kHz MP3 at 32 kbps, cut into SEGMENT_S pieces."""
    return [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", src, "-t", str(MAX_MINUTES * 60),
            "-vn", "-ac", "1", "-ar", "16000", "-c:a", "libmp3lame", "-b:a", "32k",
            "-f", "segment", "-segment_time", str(SEGMENT_S), "-reset_timestamps", "1", pattern]


def transcribe_file(module_id: int, f: dict) -> str:
    """Listen to the file once and cache the words; '' when it cannot be done."""
    have = cached(module_id, f["key"])
    if have.strip():
        return have
    from services.recording_stream import ffmpeg_path
    ffmpeg = ffmpeg_path()
    if not ffmpeg:
        log.warning("training: no ffmpeg — cannot read %s", f.get("name"))
        return ""
    work = Path(tempfile.mkdtemp(prefix="kx-train-"))
    try:
        src = work / ("in" + os.path.splitext(f.get("name") or "")[1].lower())
        _download(f, src)
        subprocess.run(audio_command(ffmpeg, str(src), str(work / "part%03d.mp3")),
                       check=True, timeout=1800, capture_output=True)
        src.unlink(missing_ok=True)
        parts = sorted(work.glob("part*.mp3"))
        if not parts:
            return ""
        from ai import transcribe_speech_bytes

        def one(p: Path) -> str:
            try:
                return transcribe_speech_bytes(p.read_bytes(), p.name, "audio/mpeg", duration_s=float(SEGMENT_S))
            except Exception:  # noqa: BLE001
                log.info("training: a piece of %s could not be transcribed", f.get("name"), exc_info=True)
                return ""

        with ThreadPoolExecutor(max_workers=PARALLEL) as pool:
            text = "\n".join(t for t in pool.map(one, parts) if t).strip()
        if text:
            cache_path(module_id, f["key"]).write_text(text, "utf-8")
            log.info("training: transcribed %s (%s pieces, %s chars)", f.get("name"), len(parts), len(text))
        return text
    except Exception:  # noqa: BLE001
        log.warning("training: could not transcribe %s", f.get("name"), exc_info=True)
        return ""
    finally:
        shutil.rmtree(work, ignore_errors=True)
