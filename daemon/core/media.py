"""Safe local image compression and video keyframe extraction for mobile message previews."""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import re
import shutil
import stat
import struct
import subprocess
import threading
import time
import urllib.parse
from collections import OrderedDict
from pathlib import Path
from typing import Any

from core.models import parse_session_key

logger = logging.getLogger("bridge.media")

IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp"})
VIDEO_EXTS = frozenset({".mp4", ".webm", ".mov"})
ALL_MEDIA_EXTS = IMAGE_EXTS | VIDEO_EXTS

MAX_IMAGE_FILE_BYTES = 20 * 1024 * 1024
MAX_VIDEO_FILE_BYTES = 200 * 1024 * 1024
MAX_IMAGE_RAW_OUT_BYTES = 140 * 1024  # ~187 KB base64
MAX_VIDEO_FRAME_RAW_OUT_BYTES = 55 * 1024  # ~74 KB base64 (4 frames ~= 295 KB)
MAX_TOTAL_MEDIA_BASE64_CHARS = 420_000
MAX_MEDIA_ITEMS_PER_MESSAGE = 6
MAX_IMAGES_PER_MESSAGE = 3
MAX_VIDEO_FRAMES = 4
MAX_CANDIDATES_PER_MESSAGE = 12
MAX_IMAGE_DIM = 1280
MAX_VIDEO_FRAME_WIDTH = 960
MAX_IMAGE_PIXELS = 25_000_000
DEFAULT_MESSAGE_BUDGET_SEC = 8.0
_CACHE_MAX_ENTRIES = 64

_FORBIDDEN_PATH_PARTS = frozenset(
    {".ssh", ".gnupg", ".aws", ".kube", ".config", ".git", ".bridge-state"}
)
_OVERBROAD_ROOTS = frozenset(
    {"/", "/tmp", "/private/tmp", "/var", "/etc", "/home", "/Users", "/root", "/usr", "/opt"}
)

_FILE_URI_RE = re.compile(r"file://([^\s)\]>\"'`]{1,512})", re.IGNORECASE)
_MD_LINK_RE = re.compile(r"!?\[[^\]]{0,256}\]\(([^)\s]{1,512})\)")
_ABS_MEDIA_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_/:])((?:/|~/)[A-Za-z0-9._/\-+@%~]{3,512}\.(?:png|jpe?g|webp|mp4|webm|mov))\b",
    re.IGNORECASE,
)

_cache_lock = threading.Lock()
_pillow_lock = threading.Lock()
# key: (realpath_str, st_ino, st_mtime_ns, st_size) -> list[dict[str, Any]]
_media_cache: OrderedDict[tuple[str, int, int, int], list[dict[str, Any]]] = OrderedDict()

_PIL_AVAILABLE = False
try:
    from PIL import Image as _PIL_Image  # type: ignore[import-not-found]
    from PIL import ImageOps as _PIL_ImageOps  # type: ignore[import-not-found]

    _PIL_Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    _PIL_AVAILABLE = True
except Exception:
    _PIL_Image = None  # type: ignore[assignment]
    _PIL_ImageOps = None  # type: ignore[assignment]


class _MediaSecurityReject(Exception):
    """Raised when a file fails security validation (e.g. decompression bomb) and must NOT fall back."""


def _minimal_subprocess_env() -> dict[str, str]:
    """Strict minimal allowlist env for ffmpeg/ffprobe (zero inherited host secrets or proxies)."""
    out: dict[str, str] = {}
    for key in ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR"):
        val = os.environ.get(key)
        if val is not None:
            out[key] = val
    return out


def _is_within_root(candidate: Path, root: Path) -> bool:
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def _has_forbidden_part(path: Path) -> bool:
    for part in path.parts:
        low = part.lower()
        if part in _FORBIDDEN_PATH_PARTS or low == ".env" or low.startswith(".env."):
            return True
    return False


def _is_overbroad_root(resolved_root: Path) -> bool:
    r_str = str(resolved_root)
    if r_str in _OVERBROAD_ROOTS:
        return True
    try:
        home_resolved = Path(os.path.realpath(str(Path.home())))
    except OSError:
        return False
    # Reject $HOME itself or any ancestor of $HOME (e.g. /, /home)
    return resolved_root == home_resolved or _is_within_root(home_resolved, resolved_root)


def _normalize_allowed_roots(allowed_roots: list[Path]) -> list[Path]:
    resolved_roots: list[Path] = []
    for root in allowed_roots:
        try:
            rr = Path(os.path.realpath(str(root)))
            if rr.is_dir() and not _is_overbroad_root(rr):
                resolved_roots.append(rr)
        except OSError:
            continue
    return resolved_roots


def _verify_fd_contained(fd: int, expected_ext: str, resolved_roots: list[Path]) -> tuple[Path, os.stat_result] | None:
    """Verify an already-open O_NOFOLLOW fd is a regular file strictly inside resolved_roots."""
    try:
        st = os.fstat(fd)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
        return None

    proc_fd = f"/proc/self/fd/{fd}"
    if os.path.exists(proc_fd):
        try:
            real_fd_path = Path(os.path.realpath(proc_fd))
        except (OSError, ValueError):
            return None
        if _has_forbidden_part(real_fd_path):
            return None
        if not any(_is_within_root(real_fd_path, rr) for rr in resolved_roots):
            return None
        if real_fd_path.suffix.lower() != expected_ext:
            return None
        max_size = MAX_IMAGE_FILE_BYTES if expected_ext in IMAGE_EXTS else MAX_VIDEO_FILE_BYTES
        if st.st_size > max_size:
            return None
        return real_fd_path, st
    return None


def _open_verified_media_fd(
    raw_ref: str, allowed_roots: list[Path]
) -> tuple[int, Path, os.stat_result] | None:
    """Resolve and fd-pin a local media path strictly within allowed_roots (zero TOCTOU)."""
    cleaned = (raw_ref or "").strip().strip("'\"`<>")
    if not cleaned:
        return None
    if cleaned.lower().startswith("file://"):
        after_scheme = cleaned[7:]
        if after_scheme.startswith("~/"):
            cleaned = urllib.parse.unquote(after_scheme)
        else:
            parsed = urllib.parse.urlparse(cleaned)
            if parsed.netloc not in ("", "localhost"):
                return None
            cleaned = urllib.parse.unquote(parsed.path)
    elif "://" in cleaned:
        return None

    # Validate null bytes and traversal AFTER URL unquoting
    if "\x00" in cleaned or ".." in cleaned.split("/"):
        return None
    if cleaned.startswith("~/"):
        cleaned = str(Path.home() / cleaned[2:])
    if not cleaned.startswith("/"):
        return None

    resolved_roots = _normalize_allowed_roots(allowed_roots)
    if not resolved_roots:
        return None

    try:
        resolved = Path(os.path.realpath(cleaned))
    except (OSError, ValueError):
        return None

    # Check extension strictly AFTER realpath resolution
    ext = resolved.suffix.lower()
    if ext not in ALL_MEDIA_EXTS or _has_forbidden_part(resolved):
        return None
    if not any(_is_within_root(resolved, rr) for rr in resolved_roots):
        return None

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(resolved), flags)
    except (OSError, ValueError):
        return None

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
            os.close(fd)
            return None
        max_size = MAX_IMAGE_FILE_BYTES if ext in IMAGE_EXTS else MAX_VIDEO_FILE_BYTES
        if st.st_size > max_size:
            os.close(fd)
            return None
        # Re-verify open fd path on Linux to close any TOCTOU window
        if os.path.exists(f"/proc/self/fd/{fd}"):
            verified = _verify_fd_contained(fd, ext, resolved_roots)
            if verified is None:
                os.close(fd)
                return None
            resolved, st = verified
        return fd, resolved, st
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        return None


def resolve_safe_media_path(raw_ref: str, allowed_roots: list[Path]) -> Path | None:
    """Resolve and verify a referenced local media path strictly within allowed_roots."""
    opened = _open_verified_media_fd(raw_ref, allowed_roots)
    if opened is None:
        return None
    fd, resolved, _st = opened
    try:
        os.close(fd)
    except OSError:
        pass
    return resolved


def _has_media_extension(raw_ref: str) -> bool:
    """Fast pre-filter checking URL-unquoted suffix (stripping ?query/#fragment) against ALL_MEDIA_EXTS."""
    cleaned = raw_ref.strip().strip("\"'`<>").rstrip(".,;:!?")
    if cleaned.lower().startswith("file://"):
        try:
            parsed = urllib.parse.urlparse(cleaned)
            cleaned = urllib.parse.unquote(parsed.path)
        except ValueError:
            return False
    else:
        for sep in ("#", "?"):
            idx = cleaned.find(sep)
            if idx != -1:
                cleaned = cleaned[:idx]
        if "%" in cleaned:
            cleaned = urllib.parse.unquote(cleaned)
    dot = cleaned.rfind(".")
    if dot == -1:
        return False
    return cleaned[dot:].lower() in ALL_MEDIA_EXTS


def extract_candidate_media_refs(content_md: str) -> list[str]:
    """Extract unique candidate local image/video path references in order of appearance."""
    if not content_md:
        return []
    found: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        if len(found) >= MAX_CANDIDATES_PER_MESSAGE:
            return
        tok = val.strip().strip("\"'`<>").rstrip(".,;:!?")
        if not tok or not _has_media_extension(tok):
            return
        norm_key = tok[7:] if tok.lower().startswith("file://") else tok
        if norm_key in seen:
            return
        seen.add(norm_key)
        found.append(tok)

    for m in _FILE_URI_RE.finditer(content_md):
        _add("file://" + m.group(1))
    for m in _MD_LINK_RE.finditer(content_md):
        target = m.group(1)
        if target.startswith(("file://", "/", "~/")):
            _add(target)
    for m in _ABS_MEDIA_PATH_RE.finditer(content_md):
        _add(m.group(1))
    return found


def _sniff_image_mime(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _sniff_video_demuxer(header: bytes, ext: str) -> str | None:
    """Validate real video container magic bytes and return explicit ffmpeg demuxer name."""
    if ext in (".mp4", ".mov"):
        # ISO BMFF box header: 4-byte size + 4-byte box type (ftyp/moov/mdat/wide/free)
        if len(header) >= 12 and header[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free"):
            return "mov"
        return None
    if ext == ".webm":
        # EBML header for Matroska / WebM
        if header.startswith(b"\x1a\x45\xdf\xa3"):
            return "matroska"
        return None
    return None


def _parse_image_dimensions_header(data: bytes, mime: str) -> tuple[int, int] | None:
    """Lightweight stdlib dimension parser for raw fallback bomb protection."""
    if mime == "image/png" and len(data) >= 24 and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        return (w, h) if w > 0 and h > 0 else None
    if mime == "image/webp" and len(data) >= 30:
        chunk = data[12:16]
        if chunk == b"VP8X" and len(data) >= 30:
            w = 1 + int.from_bytes(data[24:27], "little")
            h = 1 + int.from_bytes(data[27:30], "little")
            return (w, h)
        if chunk == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
            w = struct.unpack("<H", data[26:28])[0] & 0x3FFF
            h = struct.unpack("<H", data[28:30])[0] & 0x3FFF
            return (w, h) if w > 0 and h > 0 else None
        if chunk == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
            b0, b1, b2, b3 = data[21:25]
            w = 1 + (((b1 & 0x3F) << 8) | b0)
            h = 1 + (((b3 & 0x0F) << 10) | (b2 << 2) | ((b1 & 0xC0) >> 6))
            return (w, h)
    if mime == "image/jpeg" and len(data) >= 4:
        i = 2
        n = len(data)
        while i + 4 <= n:
            if data[i] != 0xFF:
                break
            while i < n and data[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = data[i]
            i += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if i + 2 > n:
                break
            seg_len = struct.unpack(">H", data[i : i + 2])[0]
            if seg_len < 2 or i + seg_len > n:
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if seg_len >= 7:
                    h, w = struct.unpack(">HH", data[i + 3 : i + 7])
                    return (w, h) if w > 0 and h > 0 else None
                break
            i += seg_len
    return None


def _compress_image_with_pillow_bytes(
    raw_input: bytes, max_dim: int = MAX_IMAGE_DIM, max_bytes: int = MAX_IMAGE_RAW_OUT_BYTES
) -> tuple[bytes, str, int, int] | None:
    if not _PIL_AVAILABLE or _PIL_Image is None or _PIL_ImageOps is None:
        return None
    with _pillow_lock:
        _PIL_Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
        try:
            with _PIL_Image.open(io.BytesIO(raw_input)) as img:
                w0, h0 = img.size
                if w0 <= 0 or h0 <= 0 or (w0 * h0) > MAX_IMAGE_PIXELS:
                    raise _MediaSecurityReject("image exceeds pixel limit")
                img = _PIL_ImageOps.exif_transpose(img)
                if img.mode in ("RGBA", "LA", "P"):
                    bg = _PIL_Image.new("RGB", img.size, (255, 255, 255))
                    rgba = img.convert("RGBA")
                    bg.paste(rgba, mask=rgba.split()[-1])
                    img = bg
                elif img.mode != "RGB":
                    img = img.convert("RGB")

                img.thumbnail((max_dim, max_dim), _PIL_Image.Resampling.LANCZOS)
                w, h = img.size
                for quality in (82, 68, 52, 40):
                    buf = io.BytesIO()
                    img.save(buf, format="JPEG", quality=quality, optimize=True)
                    out = buf.getvalue()
                    if len(out) <= max_bytes:
                        return out, "image/jpeg", w, h

                img.thumbnail((900, 900), _PIL_Image.Resampling.LANCZOS)
                w, h = img.size
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=50, optimize=True)
                out = buf.getvalue()
                if len(out) <= max_bytes:
                    return out, "image/jpeg", w, h
                return None
        except _PIL_Image.DecompressionBombError as exc:
            raise _MediaSecurityReject(f"decompression bomb rejected: {exc}") from exc
        except _MediaSecurityReject:
            raise
        except Exception as exc:
            logger.debug("Pillow compression failed: %s", exc)
            return None


def _compress_image_with_ffmpeg_bytes(
    raw_input: bytes,
    mime: str,
    max_dim: int = MAX_IMAGE_DIM,
    max_bytes: int = MAX_IMAGE_RAW_OUT_BYTES,
) -> tuple[bytes, str, int, int] | None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    demuxer = {"image/png": "png_pipe", "image/jpeg": "mjpeg", "image/webp": "webp_pipe"}.get(mime)
    if not demuxer:
        return None
    dims = _parse_image_dimensions_header(raw_input, mime)
    if dims is None or (dims[0] * dims[1]) > MAX_IMAGE_PIXELS:
        return None
    try:
        res = subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-protocol_whitelist",
                "pipe",
                "-f",
                demuxer,
                "-i",
                "pipe:0",
                "-frames:v",
                "1",
                "-vf",
                f"scale='min({max_dim},iw)':'min({max_dim},ih)':force_original_aspect_ratio=decrease",
                "-q:v",
                "5",
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "-",
            ],
            input=raw_input,
            capture_output=True,
            timeout=6.0,
            env=_minimal_subprocess_env(),
            check=False,
        )
        if res.returncode == 0 and res.stdout and len(res.stdout) <= max_bytes:
            if _sniff_image_mime(res.stdout) == "image/jpeg":
                return res.stdout, "image/jpeg", 0, 0
    except Exception as exc:
        logger.debug("ffmpeg image compression failed: %s", exc)
    return None


def _compress_image_from_fd(fd: int, name: str) -> dict[str, Any] | None:
    """Compress an already-verified open image fd (magic-checked, bomb-protected)."""
    try:
        st = os.fstat(fd)
        if st.st_size <= 0 or st.st_size > MAX_IMAGE_FILE_BYTES:
            return None
        os.lseek(fd, 0, os.SEEK_SET)
        chunks: list[bytes] = []
        total_read = 0
        limit = MAX_IMAGE_FILE_BYTES + 1
        while total_read < limit:
            chunk = os.read(fd, min(65536, limit - total_read))
            if not chunk:
                break
            chunks.append(chunk)
            total_read += len(chunk)
        raw_input = b"".join(chunks)
    except OSError:
        return None
    if len(raw_input) > MAX_IMAGE_FILE_BYTES or len(raw_input) < 12:
        return None

    mime = _sniff_image_mime(raw_input)
    if not mime:
        return None

    # Pre-check header dimensions whenever parseable to block bombs even before Pillow/ffmpeg
    dims = _parse_image_dimensions_header(raw_input, mime)
    if dims is not None and (dims[0] * dims[1]) > MAX_IMAGE_PIXELS:
        logger.warning("Rejected oversized image dimensions (%dx%d) for %s", dims[0], dims[1], name)
        return None

    try:
        result = _compress_image_with_pillow_bytes(raw_input)
    except _MediaSecurityReject as exc:
        logger.warning("Security rejected image %s: %s", name, exc)
        return None

    if result is None and not _PIL_AVAILABLE:
        result = _compress_image_with_ffmpeg_bytes(raw_input, mime)
        if result is None and len(raw_input) <= MAX_IMAGE_RAW_OUT_BYTES:
            if dims is not None and dims[0] <= MAX_IMAGE_DIM and dims[1] <= MAX_IMAGE_DIM:
                result = (raw_input, mime, dims[0], dims[1])

    if result is None:
        return None

    raw_bytes, mime_type, width, height = result
    b64 = base64.b64encode(raw_bytes).decode("ascii")
    item: dict[str, Any] = {
        "kind": "image",
        "name": name[:160],
        "mimeType": mime_type,
        "dataUrl": f"data:{mime_type};base64,{b64}",
    }
    if width > 0 and height > 0:
        item["width"] = width
        item["height"] = height
    return item


def compress_local_image(path: Path) -> dict[str, Any] | None:
    """Compress a verified local image path into a compact base64 dataUrl preview."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        return _compress_image_from_fd(fd, path.name)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _probe_video_duration_sec(
    input_spec: str,
    demuxer: str,
    pass_fds: tuple[int, ...] = (),
    timeout_sec: float = 4.0,
) -> tuple[float | None, bool]:
    """Return `(duration_sec, timed_out)` via ffprobe."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None, False
    try:
        res = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-protocol_whitelist",
                "file",
                "-f",
                demuxer,
                "-show_entries",
                "format=duration",
                "-of",
                "json",
                "-i",
                input_spec,
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            env=_minimal_subprocess_env(),
            pass_fds=pass_fds,
            check=False,
        )
        if res.returncode != 0 or not res.stdout:
            return None, False
        parsed = json.loads(res.stdout)
        raw_dur = (parsed.get("format") or {}).get("duration")
        dur = float(raw_dur)
        if dur > 0 and dur < 86400:
            return dur, False
    except subprocess.TimeoutExpired:
        return None, True
    except Exception:
        return None, False
    return None, False


def _extract_video_keyframes_from_fd(
    fd: int,
    resolved: Path,
    max_frames: int = MAX_VIDEO_FRAMES,
    deadline: float | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Extract up to 4 evenly spaced JPEG keyframes from a magic-verified, fd-pinned video.

    Returns `(frames, cacheable)`. Transient timeouts or deadline cutoffs return `cacheable=False`
    so callers never poison `_media_cache` with empty or partial frames.
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return [], False

    try:
        os.lseek(fd, 0, os.SEEK_SET)
        header = os.read(fd, 32)
        os.lseek(fd, 0, os.SEEK_SET)
    except OSError:
        return [], False

    demuxer = _sniff_video_demuxer(header, resolved.suffix.lower())
    if not demuxer:
        logger.warning("Rejected non-video or spoofed container header for %s", resolved.name)
        return [], True

    use_proc_fd = os.path.exists(f"/proc/self/fd/{fd}")
    input_spec = f"file:/proc/self/fd/{fd}" if use_proc_fd else f"file:{resolved}"
    pass_fds: tuple[int, ...] = (fd,) if use_proc_fd else ()

    now = time.monotonic()
    if deadline is not None and now >= deadline:
        return [], False
    probe_timeout = min(4.0, max(0.5, deadline - now)) if deadline is not None else 4.0
    duration, probe_timed_out = _probe_video_duration_sec(
        input_spec, demuxer, pass_fds=pass_fds, timeout_sec=probe_timeout
    )
    if duration and duration >= 1.0:
        ratios = (0.05, 0.35, 0.65, 0.90)[:max_frames]
        timestamps = [round(duration * r, 1) for r in ratios]
    else:
        timestamps = [0.0]

    frames: list[dict[str, Any]] = []
    seen_ts: set[float] = set()
    cacheable = not probe_timed_out
    for ts in timestamps:
        if ts in seen_ts:
            continue
        seen_ts.add(ts)
        if deadline is not None and time.monotonic() >= deadline:
            cacheable = False
            break

        frame_bytes: bytes | None = None
        fatal_error = False
        for width_cap, qval in ((MAX_VIDEO_FRAME_WIDTH, "6"), (640, "10")):
            rem = (deadline - time.monotonic()) if deadline is not None else 5.0
            if rem <= 0.3:
                cacheable = False
                fatal_error = True
                break
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                res = subprocess.run(
                    [
                        ffmpeg,
                        "-nostdin",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-protocol_whitelist",
                        "file",
                        "-ss",
                        f"{ts:.2f}",
                        "-f",
                        demuxer,
                        "-i",
                        input_spec,
                        "-frames:v",
                        "1",
                        "-vf",
                        f"scale='min({width_cap},iw)':-2",
                        "-q:v",
                        qval,
                        "-f",
                        "image2pipe",
                        "-vcodec",
                        "mjpeg",
                        "-",
                    ],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=min(5.0, rem),
                    env=_minimal_subprocess_env(),
                    pass_fds=pass_fds,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                cacheable = False
                fatal_error = True
                break
            except Exception as exc:
                logger.debug("ffmpeg keyframe failed for %s@%s: %s", resolved.name, ts, exc)
                cacheable = False
                fatal_error = True
                break

            if res.returncode != 0 or not res.stdout:
                fatal_error = True
                break
            if _sniff_image_mime(res.stdout) != "image/jpeg":
                fatal_error = True
                break
            if len(res.stdout) <= MAX_VIDEO_FRAME_RAW_OUT_BYTES:
                frame_bytes = res.stdout
                break
            # Only fall through to lower quality/width when rc == 0 and JPEG was simply too big

        if frame_bytes is not None:
            b64 = base64.b64encode(frame_bytes).decode("ascii")
            frames.append(
                {
                    "kind": "video_frame",
                    "name": f"{resolved.name} @ {ts:.1f}s"[:160],
                    "mimeType": "image/jpeg",
                    "dataUrl": f"data:image/jpeg;base64,{b64}",
                    "timestampSec": ts,
                    "sourceVideo": resolved.name[:160],
                }
            )
        if fatal_error:
            break
    return frames, cacheable


def extract_video_keyframes(
    path: Path, max_frames: int = MAX_VIDEO_FRAMES
) -> list[dict[str, Any]]:
    """Extract up to 4 evenly spaced JPEG keyframes using ffmpeg."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return []
    try:
        frames, _ = _extract_video_keyframes_from_fd(fd, path, max_frames=max_frames)
        return frames
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _get_cached_or_build_fd(
    fd: int, resolved: Path, st: os.stat_result, deadline: float | None = None
) -> list[dict[str, Any]]:
    key = (str(resolved), st.st_ino, st.st_mtime_ns, st.st_size)
    with _cache_lock:
        cached = _media_cache.get(key)
        if cached is not None:
            _media_cache.move_to_end(key)
            return [dict(item) for item in cached]

    ext = resolved.suffix.lower()
    built: list[dict[str, Any]] = []
    cacheable = True
    if ext in IMAGE_EXTS:
        img_item = _compress_image_from_fd(fd, resolved.name)
        if img_item is not None:
            built.append(img_item)
    elif ext in VIDEO_EXTS:
        built, cacheable = _extract_video_keyframes_from_fd(
            fd, resolved, max_frames=MAX_VIDEO_FRAMES, deadline=deadline
        )

    if cacheable and (deadline is None or time.monotonic() < deadline):
        with _cache_lock:
            _media_cache[key] = [dict(item) for item in built]
            _media_cache.move_to_end(key)
            while len(_media_cache) > _CACHE_MAX_ENTRIES:
                _media_cache.popitem(last=False)
    return built


def allowed_media_roots_for_session(
    session_key: str, local_workspace: str = ""
) -> list[Path]:
    """Build strict allowlist roots (session workspace excluding $HOME// + agy brain dir)."""
    roots: list[Path] = []
    if local_workspace:
        try:
            ws = Path(os.path.realpath(local_workspace))
            if ws.is_dir() and not _is_overbroad_root(ws):
                roots.append(ws)
        except OSError:
            pass
    try:
        agent_type, native_id = parse_session_key(session_key)
        if agent_type == "agy":
            brain_dir = (
                Path.home() / ".gemini" / "antigravity-cli" / "brain" / native_id
            )
            if brain_dir.is_dir():
                roots.append(brain_dir)
    except ValueError:
        pass
    return roots


def extract_media_previews(
    content_md: str,
    allowed_roots: list[Path],
    max_images: int = MAX_IMAGES_PER_MESSAGE,
    max_video_frames: int = MAX_VIDEO_FRAMES,
    budget_sec: float = DEFAULT_MESSAGE_BUDGET_SEC,
) -> list[dict[str, Any]]:
    """Extract compressed image previews and video keyframe strips referenced in message Markdown."""
    if not content_md or not allowed_roots:
        return []
    candidates = extract_candidate_media_refs(content_md)
    if not candidates:
        return []

    deadline = time.monotonic() + max(0.5, float(budget_sec))
    out: list[dict[str, Any]] = []
    seen_realpaths: set[str] = set()
    images_added = 0
    videos_added = 0
    image_attempts = 0
    video_attempts = 0
    max_image_attempts = max(max_images * 2, max_images + 2)
    max_video_attempts = 3
    total_b64_chars = 0

    for ref in candidates:
        if len(out) >= MAX_MEDIA_ITEMS_PER_MESSAGE or time.monotonic() >= deadline:
            break
        opened = _open_verified_media_fd(ref, allowed_roots)
        if opened is None:
            continue
        fd, resolved, st = opened
        try:
            rp_str = str(resolved)
            if rp_str in seen_realpaths:
                continue
            seen_realpaths.add(rp_str)

            ext = resolved.suffix.lower()
            if ext in IMAGE_EXTS:
                if images_added >= max_images or image_attempts >= max_image_attempts:
                    continue
                image_attempts += 1
            elif ext in VIDEO_EXTS:
                if videos_added >= 1 or max_video_frames <= 0 or video_attempts >= max_video_attempts:
                    continue
                video_attempts += 1
            else:
                continue

            built = _get_cached_or_build_fd(fd, resolved, st, deadline=deadline)
            added_this_ref = 0
            for item in built[: (max_video_frames if ext in VIDEO_EXTS else 1)]:
                if len(out) >= MAX_MEDIA_ITEMS_PER_MESSAGE:
                    break
                dlen = len(str(item.get("dataUrl") or ""))
                if total_b64_chars + dlen > MAX_TOTAL_MEDIA_BASE64_CHARS:
                    continue
                out.append(item)
                total_b64_chars += dlen
                added_this_ref += 1
            if added_this_ref > 0:
                if ext in IMAGE_EXTS:
                    images_added += 1
                elif ext in VIDEO_EXTS:
                    videos_added += 1
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    return out


def attach_media_previews(
    messages: list[dict[str, Any]],
    session_key: str,
    local_workspace: str = "",
    max_recent_assistant_msgs: int = 5,
    total_budget_sec: float = 6.0,
) -> None:
    """Attach lightweight media previews in-place to the newest assistant messages within a time budget."""
    if not messages:
        return
    roots = allowed_media_roots_for_session(session_key, local_workspace)
    if not roots:
        return

    deadline = time.monotonic() + max(0.5, float(total_budget_sec))
    assistant_indices = [
        idx
        for idx, msg in enumerate(messages)
        if msg.get("role") == "assistant" and isinstance(msg.get("contentMd"), str)
    ]
    # Process newest first so recent messages always get priority within the budget
    for idx in reversed(assistant_indices[-max_recent_assistant_msgs:]):
        rem = deadline - time.monotonic()
        if rem <= 0.3:
            break
        msg = messages[idx]
        if msg.get("media"):
            continue
        previews = extract_media_previews(
            str(msg.get("contentMd") or ""), roots, budget_sec=rem
        )
        if previews:
            msg["media"] = previews
