"""Read-only local Cursor CLI session discovery and incremental JSONL transcript parser.

Strictly reads Cursor CLI transcripts under ``~/.cursor/projects/<slug>/agent-transcripts/<uuid>/<uuid>.jsonl``.
Never reads or mutates Cursor IDE GUI ``state.vscdb`` databases.
"""

from __future__ import annotations

import contextlib
import copy
import json
import os
import re
import stat
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from core.models import TranscriptTailState
from core.redactor import (
    MAX_CONTENT_CHARS,
    MAX_TOOL_OUTPUT_CHARS,
    MAX_TOOL_SUMMARY_CHARS,
    redact_text,
)

CURSOR_PROJECTS_DIR = Path.home() / ".cursor" / "projects"

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_SLUG_SAFE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$")
_SLUG_NORM_RE = re.compile(r"[^A-Za-z0-9]+")

MAX_TAIL_READ_BYTES = 2 * 1024 * 1024
MAX_INCREMENTAL_READ_BYTES = 2 * 1024 * 1024
MAX_SUMMARY_HEAD_BYTES = 64 * 1024
MAX_SUMMARY_TAIL_BYTES = 64 * 1024
MAX_SYNC_SESSIONS = 50
_SUMMARY_CACHE_MAX = 256
_SLUG_FS_BUDGET = 256
_SLUG_SCANDIR_LIMIT = 1000

_summary_cache_lock = threading.Lock()
# key: (resolved_path_str, fs_root_str, st_ino, st_mtime_ns, st_size) -> summary_dict
_summary_cache: dict[tuple[str, str, int, int, int], dict[str, Any]] = {}


def validate_session_id(session_id: str) -> str:
    """Validate strict UUID format to prevent path traversal or injection."""
    if not isinstance(session_id, str) or not _UUID_RE.fullmatch(session_id.strip()):
        raise ValueError(f"Invalid cursor session_id: {session_id!r}")
    return session_id.strip()


def _mtime_to_iso(mtime: float) -> str:
    return (
        datetime.fromtimestamp(mtime, tz=timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _normalize_timestamp(raw: Any, fallback_iso: str) -> str:
    if raw is None or raw == "":
        return fallback_iso
    if isinstance(raw, (int, float)):
        ts = float(raw)
        if ts > 1e12:
            ts /= 1000.0
        try:
            return _mtime_to_iso(ts)
        except (OSError, OverflowError, ValueError):
            return fallback_iso
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return fallback_iso
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return (
                dt.astimezone(timezone.utc)
                .isoformat(timespec="milliseconds")
                .replace("+00:00", "Z")
            )
        except ValueError:
            return fallback_iso
    return fallback_iso


def _ensure_safe_root(projects_dir: Path) -> Path | None:
    """Return resolved projects_dir only if it exists, is a directory, and is NOT a symlink."""
    try:
        if projects_dir.is_symlink():
            return None
        if not projects_dir.is_dir():
            return None
        return projects_dir.resolve()
    except OSError:
        return None


def _safe_join_no_symlink(root: Path, *parts: str) -> Path:
    """Join relative path components under root, rejecting symlinks and path traversal."""
    cur = root
    for part in parts:
        if not part or part in (".", "..") or "/" in part or "\\" in part or "\x00" in part:
            raise ValueError(f"Unsafe path component rejected: {part!r}")
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Symlink component rejected in cursor path: {cur}")
    resolved = cur.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"Cursor path escaped projects_dir: {resolved}")
    return resolved


@contextlib.contextmanager
def _open_ro_regular(path: Path) -> Iterator[tuple[Any, os.stat_result]]:
    """Safely open a regular file with O_NOFOLLOW | O_NONBLOCK to prevent TOCTOU and FIFO blocking."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Cursor transcript is not a regular file: {path}")
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise

    with os.fdopen(fd, "rb") as fp:
        yield fp, st


def _normalize_dir_token(name: str) -> str:
    return _SLUG_NORM_RE.sub("-", name).strip("-")


def infer_workspace_from_slug(
    slug: str,
    fs_root: Path | None = None,
) -> tuple[str, str]:
    """Infer workspace from Cursor `<project-slug>` safely.

    Returns ``(display_workspace, local_workspace)``:
    - If the full slug resolves to an existing directory on disk, ``local_workspace`` is
      that exact directory path and ``display_workspace`` is its redacted form.
    - If only an existing directory prefix resolves, ``display_workspace`` shows the
      resolved prefix plus remaining slug (redacted), while ``local_workspace`` is ``""``
      so command execution fails closed instead of running in a wrong parent directory.
    - Otherwise returns ``(clean_slug, "")``.
    """
    cleaned = (slug or "").strip()
    if not cleaned or ".." in cleaned or "/" in cleaned or "\\" in cleaned or "\x00" in cleaned:
        return "", ""
    if cleaned == "empty-window":
        return "empty-window", ""

    root = fs_root if fs_root is not None else Path("/")
    parts = [p for p in cleaned.split("-") if p]
    if not parts:
        display, _ = redact_text(cleaned, max_chars=480)
        return display, ""

    budget = [_SLUG_FS_BUDGET]
    visited: set[tuple[str, int]] = set()
    best_dir: Path = root
    best_idx = 0

    def _search(cur_dir: Path, idx: int) -> Path | None:
        nonlocal best_dir, best_idx
        if idx == len(parts):
            return cur_dir
        if budget[0] <= 0:
            return None
        state_key = (str(cur_dir), idx)
        if state_key in visited:
            return None
        visited.add(state_key)

        # 1. Direct hyphenated directory name matches (longest segment first so
        #    repo names like `agent-session-bridge` match before `agent/`).
        tried_direct: set[str] = set()
        for j in range(len(parts), idx, -1):
            if budget[0] <= 0:
                break
            seg = "-".join(parts[idx:j])
            if not seg or seg in (".", "..") or "/" in seg or "\\" in seg:
                continue
            tried_direct.add(seg)
            budget[0] -= 1
            cand = cur_dir / seg
            try:
                is_dir = cand.is_dir()
            except OSError:
                is_dir = False
            if is_dir:
                if j > best_idx:
                    best_dir = cand
                    best_idx = j
                res = _search(cand, j)
                if res is not None:
                    return res

        # 2. Fallback: match directory entries whose non-alnum chars (e.g. `_` or `.`)
        #    were normalized to `-` by Cursor when generating the project slug.
        if budget[0] > 0:
            norm_candidates: list[tuple[int, Path]] = []
            try:
                with os.scandir(cur_dir) as it:
                    scanned = 0
                    for entry in it:
                        scanned += 1
                        if scanned > _SLUG_SCANDIR_LIMIT or budget[0] <= 0:
                            break
                        if entry.name in tried_direct or entry.name in (".", ".."):
                            continue
                        norm = _normalize_dir_token(entry.name)
                        if not norm:
                            continue
                        norm_parts = norm.split("-")
                        end_idx = idx + len(norm_parts)
                        if end_idx <= len(parts) and parts[idx:end_idx] == norm_parts:
                            budget[0] -= 1
                            try:
                                if entry.is_dir(follow_symlinks=True):
                                    norm_candidates.append((end_idx, Path(entry.path)))
                            except OSError:
                                continue
            except OSError:
                pass

            norm_candidates.sort(key=lambda item: item[0], reverse=True)
            for end_idx, cand in norm_candidates:
                if end_idx > best_idx:
                    best_dir = cand
                    best_idx = end_idx
                res = _search(cand, end_idx)
                if res is not None:
                    return res

        return None

    exact = _search(root, 0)
    if exact is not None:
        local_ws = str(exact)
        display_ws, _ = redact_text(local_ws, max_chars=480)
        return display_ws, local_ws

    if best_idx > 0 and best_dir != root:
        remaining = "-".join(parts[best_idx:])
        prefix_str = str(best_dir / remaining) if remaining else str(best_dir)
        display_ws, _ = redact_text(prefix_str, max_chars=480)
        return display_ws, ""

    display_ws, _ = redact_text(cleaned, max_chars=480)
    return display_ws, ""


def iter_transcript_entries(
    projects_dir: Path = CURSOR_PROJECTS_DIR,
) -> list[tuple[str, str, Path, os.stat_result]]:
    """Safely discover all valid Cursor CLI JSONL transcript files (rejecting symlinks/traversal)."""
    root = _ensure_safe_root(projects_dir)
    if root is None:
        return []

    found: list[tuple[str, str, Path, os.stat_result]] = []
    try:
        proj_entries = list(os.scandir(root))
    except OSError:
        return []

    for proj_entry in proj_entries:
        slug = proj_entry.name
        if slug.startswith(".") or not _SLUG_SAFE_RE.fullmatch(slug):
            continue
        try:
            if proj_entry.is_symlink() or not proj_entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue

        try:
            transcripts_dir = _safe_join_no_symlink(root, slug, "agent-transcripts")
        except ValueError:
            continue
        if not transcripts_dir.is_dir():
            continue

        try:
            uuid_entries = list(os.scandir(transcripts_dir))
        except OSError:
            continue

        for uuid_entry in uuid_entries:
            uid = uuid_entry.name
            if not _UUID_RE.fullmatch(uid):
                continue
            try:
                if uuid_entry.is_symlink() or not uuid_entry.is_dir(follow_symlinks=False):
                    continue
                jsonl_path = _safe_join_no_symlink(
                    root, slug, "agent-transcripts", uid, f"{uid}.jsonl"
                )
                lst = os.lstat(jsonl_path)
                if not stat.S_ISREG(lst.st_mode):
                    continue
            except (OSError, ValueError):
                continue
            found.append((uid, slug, jsonl_path, lst))

    return found


def has_cursor_transcripts(projects_dir: Path = CURSOR_PROJECTS_DIR) -> bool:
    """Fast check whether at least one valid Cursor CLI transcript exists."""
    return bool(iter_transcript_entries(projects_dir=projects_dir))


def find_transcript_entry(
    native_id: str,
    projects_dir: Path = CURSOR_PROJECTS_DIR,
) -> tuple[str, Path, os.stat_result] | None:
    """Locate the JSONL transcript for `native_id` safely within `projects_dir`."""
    uid = validate_session_id(native_id)
    root = _ensure_safe_root(projects_dir)
    if root is None:
        return None

    best: tuple[str, Path, os.stat_result] | None = None
    try:
        proj_entries = list(os.scandir(root))
    except OSError:
        return None

    for proj_entry in proj_entries:
        slug = proj_entry.name
        if slug.startswith(".") or not _SLUG_SAFE_RE.fullmatch(slug):
            continue
        try:
            if proj_entry.is_symlink() or not proj_entry.is_dir(follow_symlinks=False):
                continue
            jsonl_path = _safe_join_no_symlink(
                root, slug, "agent-transcripts", uid, f"{uid}.jsonl"
            )
            lst = os.lstat(jsonl_path)
            if not stat.S_ISREG(lst.st_mode):
                continue
        except (OSError, ValueError):
            continue
        if best is None or lst.st_mtime_ns > best[2].st_mtime_ns:
            best = (slug, jsonl_path, lst)

    return best


def _extract_user_text(raw: str) -> str:
    """Linear-time extraction of <user_query>...</user_query> (ReDoS-free)."""
    open_tok = "<user_query>"
    close_tok = "</user_query>"
    start = raw.find(open_tok)
    if start != -1:
        val_start = start + len(open_tok)
        end = raw.find(close_tok, val_start)
        if end != -1:
            return raw[val_start:end].strip()
    return raw.strip()


def _extract_tool_result_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str) and item.strip():
                parts.append(item.strip())
            elif isinstance(item, dict):
                txt = item.get("text")
                if isinstance(txt, str) and txt.strip():
                    parts.append(txt.strip())
        return "\n".join(parts).strip()
    if isinstance(content, dict):
        try:
            return json.dumps(content, ensure_ascii=False)
        except (TypeError, ValueError):
            return str(content)
    return ""


def summarize_tool_use(block: dict[str, Any], initial_status: str = "done") -> dict[str, Any]:
    name = str(block.get("name") or block.get("tool") or "tool")[:64]
    inp = block.get("input") if isinstance(block.get("input"), dict) else {}
    summary = ""

    if "command" in inp or "cmd" in inp:
        summary = str(inp.get("command") or inp.get("cmd") or "")
    else:
        for path_key in ("path", "file_path", "target_file", "filepath", "filename"):
            if inp.get(path_key):
                raw_p = str(inp[path_key])
                summary = os.path.basename(raw_p) or raw_p
                break
        if not summary:
            for key in ("pattern", "query", "glob_pattern", "url", "description"):
                if inp.get(key):
                    summary = str(inp[key])
                    break
        if not summary and inp:
            first_key = next(iter(inp.keys()))
            summary = f"{first_key}={str(inp[first_key])[:80]}"

    clean_summary, _ = redact_text(summary, max_chars=MAX_TOOL_SUMMARY_CHARS)
    out: dict[str, Any] = {"name": name, "status": initial_status[:24]}
    if clean_summary:
        out["summary"] = clean_summary
    return out


def _normalize_content_blocks(raw_content: Any) -> list[dict[str, Any]]:
    if isinstance(raw_content, str):
        return [{"type": "text", "text": raw_content}] if raw_content else []
    if isinstance(raw_content, list):
        out: list[dict[str, Any]] = []
        for item in raw_content:
            if isinstance(item, dict):
                out.append(item)
            elif isinstance(item, str) and item:
                out.append({"type": "text", "text": item})
        return out
    return []


def _extract_preview_from_entry(entry: dict[str, Any]) -> str:
    etype = str(entry.get("type") or "").lower()
    if etype == "turn_ended":
        err = str(entry.get("error") or "").strip()
        return err if err else ""
    role = str(entry.get("role") or "").lower()
    if role not in ("user", "assistant", "system"):
        return ""
    msg = entry.get("message") if isinstance(entry.get("message"), dict) else entry
    blocks = _normalize_content_blocks(msg.get("content"))
    texts: list[str] = []
    tool_names: list[str] = []
    for blk in blocks:
        btype = str(blk.get("type") or "").lower()
        if btype in ("text", "input_text", "output_text") and isinstance(blk.get("text"), str):
            raw_t = blk["text"]
            txt = _extract_user_text(raw_t) if role == "user" else raw_t.strip()
            if txt:
                texts.append(txt)
        elif btype == "tool_use" and blk.get("name"):
            tool_names.append(str(blk["name"]))
    if texts:
        return " ".join(texts[-1].splitlines()).strip()
    if tool_names:
        return f"[工具调用] {', '.join(tool_names[:3])}"
    return ""


def _build_session_summary(
    native_id: str,
    slug: str,
    jsonl_path: Path,
    fs_root: Path | None = None,
) -> dict[str, Any] | None:
    try:
        with _open_ro_regular(jsonl_path) as (fp, st):
            cache_key = (str(jsonl_path), str(fs_root or ""), st.st_ino, st.st_mtime_ns, st.st_size)
            with _summary_cache_lock:
                cached = _summary_cache.get(cache_key)
                if cached is not None:
                    return copy.deepcopy(cached)

            size = st.st_size
            mtime_iso = _mtime_to_iso(st.st_mtime)

            # Fast head + tail + line count without loading multi-MB files into RAM
            if size <= MAX_SUMMARY_HEAD_BYTES + MAX_SUMMARY_TAIL_BYTES:
                raw_all = fp.read()
                head_bytes = raw_all
                tail_bytes = raw_all
                tail_starts_midline = False
                line_count = raw_all.count(b"\n")
            else:
                head_bytes = fp.read(MAX_SUMMARY_HEAD_BYTES)
                line_count = head_bytes.count(b"\n")
                # Count newlines across middle chunks cleanly
                pos = len(head_bytes)
                tail_start = max(0, size - MAX_SUMMARY_TAIL_BYTES)
                while pos < tail_start:
                    chunk = fp.read(min(256 * 1024, tail_start - pos))
                    if not chunk:
                        break
                    line_count += chunk.count(b"\n")
                    pos += len(chunk)
                fp.seek(tail_start)
                tail_bytes = fp.read()
                line_count += tail_bytes.count(b"\n")
                tail_starts_midline = tail_start > 0
    except (OSError, ValueError):
        return None

    # 1. Extract title from first user message in head
    raw_title = ""
    head_last_nl = head_bytes.rfind(b"\n")
    head_slice = head_bytes[: head_last_nl + 1] if head_last_nl != -1 else head_bytes
    for line in head_slice.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict) or str(obj.get("role") or "").lower() != "user":
            continue
        msg = obj.get("message") if isinstance(obj.get("message"), dict) else obj
        for blk in _normalize_content_blocks(msg.get("content")):
            btype = str(blk.get("type") or "").lower()
            if btype in ("text", "input_text") and isinstance(blk.get("text"), str):
                candidate = _extract_user_text(blk["text"])
                if candidate:
                    first_line = next((ln.strip() for ln in candidate.splitlines() if ln.strip()), "")
                    if first_line:
                        raw_title = first_line[:160]
                        break
        if raw_title:
            break

    # 2. Extract lastPreview, runState, and optional explicit timestamp from tail
    tail_last_nl = tail_bytes.rfind(b"\n")
    tail_slice = tail_bytes[: tail_last_nl + 1] if tail_last_nl != -1 else tail_bytes
    tail_lines = tail_slice.decode("utf-8", errors="replace").splitlines()
    if tail_starts_midline and tail_lines:
        tail_lines = tail_lines[1:]

    raw_preview = ""
    run_state = "idle"
    source_updated_at = mtime_iso
    saw_last_entry = False

    for line in reversed(tail_lines):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue

        if not saw_last_entry:
            saw_last_entry = True
            explicit_ts = obj.get("timestamp") or obj.get("created_at")
            if explicit_ts:
                source_updated_at = _normalize_timestamp(explicit_ts, mtime_iso)
            if (
                str(obj.get("type") or "").lower() == "turn_ended"
                and str(obj.get("status") or "").lower() == "error"
            ):
                run_state = "error"

        if not raw_preview:
            candidate_prev = _extract_preview_from_entry(obj)
            if candidate_prev:
                raw_preview = candidate_prev

        if saw_last_entry and raw_preview:
            break

    clean_title, _ = redact_text(raw_title or "(未命名会话)", max_chars=240)
    clean_preview, _ = redact_text(raw_preview, max_chars=280)
    display_ws, local_ws = infer_workspace_from_slug(slug, fs_root=fs_root)

    summary = {
        "sessionId": native_id,
        "title": clean_title or "(未命名会话)",
        "workspace": display_ws,
        "_localWorkspace": local_ws,
        "runState": run_state,
        "isPinned": False,
        "stepCount": int(line_count),
        "lastPreview": clean_preview,
        "sourceUpdatedAt": source_updated_at,
    }

    with _summary_cache_lock:
        if len(_summary_cache) >= _SUMMARY_CACHE_MAX:
            _summary_cache.clear()
        _summary_cache[cache_key] = copy.deepcopy(summary)

    return summary


def list_active_sessions(
    limit: int = 15,
    projects_dir: Path = CURSOR_PROJECTS_DIR,
    extra_session_ids: set[str] | frozenset[str] | None = None,
    fs_root: Path | None = None,
) -> list[dict[str, Any]]:
    """List recent Cursor CLI sessions ordered by latest mtime descending."""
    safe_limit = max(1, min(int(limit), MAX_SYNC_SESSIONS))
    entries = iter_transcript_entries(projects_dir=projects_dir)
    if not entries:
        return []

    # Deduplicate by UUID (keeping newest mtime if duplicated across project slugs)
    by_uid: dict[str, tuple[str, Path, os.stat_result]] = {}
    for uid, slug, path, lst in entries:
        prev = by_uid.get(uid)
        if prev is None or lst.st_mtime_ns > prev[2].st_mtime_ns:
            by_uid[uid] = (slug, path, lst)

    ordered_uids = sorted(
        by_uid.keys(),
        key=lambda u: by_uid[u][2].st_mtime_ns,
        reverse=True,
    )

    extra_valid: set[str] = set()
    for raw_eid in extra_session_ids or set():
        if isinstance(raw_eid, str) and _UUID_RE.fullmatch(raw_eid.strip()):
            extra_valid.add(raw_eid.strip())

    chosen_uids = ordered_uids[:safe_limit]
    chosen_set = set(chosen_uids)
    for uid in ordered_uids[safe_limit:]:
        if uid in extra_valid and uid not in chosen_set and len(chosen_uids) < MAX_SYNC_SESSIONS:
            chosen_uids.append(uid)
            chosen_set.add(uid)

    out: list[dict[str, Any]] = []
    for uid in chosen_uids:
        slug, path, _ = by_uid[uid]
        summary = _build_session_summary(uid, slug, path, fs_root=fs_root)
        if summary is not None:
            out.append(summary)
    return out


def get_session_summary(
    native_id: str,
    projects_dir: Path = CURSOR_PROJECTS_DIR,
    fs_root: Path | None = None,
) -> dict[str, Any] | None:
    """Fetch one Cursor CLI session summary (or None if missing/invalid/symlink)."""
    try:
        found = find_transcript_entry(native_id, projects_dir=projects_dir)
    except ValueError:
        return None
    if found is None:
        return None
    slug, path, _ = found
    return _build_session_summary(validate_session_id(native_id), slug, path, fs_root=fs_root)


def parse_transcript_lines(
    session_id: str,
    lines: list[str],
    start_line_index: int = 0,
    fallback_ts_iso: str = "",
    carry_assistant: dict[str, Any] | None = None,
    carry_tool_cursor: int = 0,
    carry_tool_ids: dict[str, int] | None = None,
    tail_limit: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, int, dict[str, int], int, int]:
    """Parse Cursor CLI JSONL lines into normalized, redacted bridge messages.

    Returns ``(messages, last_assistant, tool_cursor, tool_ids, max_raw_step, next_line_index)``.
    """
    default_ts = fallback_ts_iso or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    by_step: dict[int, dict[str, Any]] = {}
    step_order: list[int] = []
    max_raw_step = -1

    last_assistant = copy.deepcopy(carry_assistant) if carry_assistant else None
    tool_cursor = carry_tool_cursor if carry_assistant else 0
    tool_ids: dict[str, int] = dict(carry_tool_ids) if (carry_assistant and carry_tool_ids) else {}

    def upsert_msg(msg: dict[str, Any]) -> None:
        idx = int(msg["stepIndex"])
        if idx not in by_step:
            step_order.append(idx)
        by_step[idx] = msg

    for offset_idx, raw_line in enumerate(lines):
        step_index = start_line_index + offset_idx
        line = raw_line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue

        if step_index > max_raw_step:
            max_raw_step = step_index

        created_at = _normalize_timestamp(
            entry.get("timestamp") or entry.get("created_at"),
            default_ts,
        )
        etype = str(entry.get("type") or "").lower()

        if etype == "turn_ended":
            status = str(entry.get("status") or "success").lower()
            raw_err = str(entry.get("error") or "").strip()
            if status == "error":
                last_assistant = None
                tool_cursor = 0
                tool_ids = {}
                clean_err, truncated = redact_text(
                    raw_err or "Cursor CLI 执行异常", max_chars=4000
                )
                upsert_msg(
                    {
                        "sessionId": session_id,
                        "stepIndex": step_index,
                        "role": "system",
                        "status": "error",
                        "origin": "local",
                        "contentMd": clean_err,
                        "tools": [],
                        "truncated": truncated,
                        "sourceCreatedAt": created_at,
                    }
                )
            elif status == "aborted":
                if last_assistant and last_assistant.get("tools"):
                    changed = False
                    for t in last_assistant["tools"]:
                        if t.get("status") == "running":
                            t["status"] = "canceled"
                            changed = True
                    if changed:
                        upsert_msg(copy.deepcopy(last_assistant))
                last_assistant = None
                tool_cursor = 0
                tool_ids = {}
                if raw_err:
                    clean_err, truncated = redact_text(raw_err, max_chars=4000)
                    if clean_err:
                        upsert_msg(
                            {
                                "sessionId": session_id,
                                "stepIndex": step_index,
                                "role": "system",
                                "status": "canceled",
                                "origin": "local",
                                "contentMd": clean_err,
                                "tools": [],
                                "truncated": truncated,
                                "sourceCreatedAt": created_at,
                            }
                        )
            else:
                last_assistant = None
                tool_cursor = 0
                tool_ids = {}
            continue

        role = str(entry.get("role") or "").lower()
        if role not in ("user", "assistant", "system", "tool"):
            continue

        msg_container = entry.get("message") if isinstance(entry.get("message"), dict) else entry
        blocks = _normalize_content_blocks(msg_container.get("content"))

        text_parts: list[str] = []
        tool_use_blocks: list[dict[str, Any]] = []
        tool_result_blocks: list[dict[str, Any]] = []

        for blk in blocks:
            btype = str(blk.get("type") or "").lower()
            if btype in ("text", "input_text", "output_text") and isinstance(blk.get("text"), str):
                if blk["text"].strip():
                    text_parts.append(blk["text"])
            elif btype == "tool_use":
                tool_use_blocks.append(blk)
            elif btype == "tool_result":
                tool_result_blocks.append(blk)

        # Attach tool_result blocks to previous assistant tool_use entries
        if tool_result_blocks and last_assistant and last_assistant.get("tools"):
            tools_list = last_assistant["tools"]
            updated_tool = False
            for tr in tool_result_blocks:
                tuid = str(tr.get("tool_use_id") or "").strip()
                if tuid and tuid in tool_ids:
                    target_idx = tool_ids[tuid]
                else:
                    target_idx = min(tool_cursor, len(tools_list) - 1)
                    if tool_cursor < len(tools_list) - 1:
                        tool_cursor += 1
                if 0 <= target_idx < len(tools_list):
                    tool = tools_list[target_idx]
                    out_raw = _extract_tool_result_text(tr.get("content"))
                    if out_raw:
                        preview_clean, _ = redact_text(out_raw, max_chars=MAX_TOOL_OUTPUT_CHARS)
                        if preview_clean:
                            tool["outputPreview"] = preview_clean
                    tool["status"] = "error" if bool(tr.get("is_error")) else "done"
                    updated_tool = True
            if updated_tool:
                upsert_msg(copy.deepcopy(last_assistant))

        if role == "user":
            if not text_parts:
                continue
            combined_raw = "\n\n".join(text_parts)
            extracted = _extract_user_text(combined_raw)
            clean_text, truncated = redact_text(extracted, max_chars=MAX_CONTENT_CHARS)
            if not clean_text:
                continue
            last_assistant = None
            tool_cursor = 0
            tool_ids = {}
            upsert_msg(
                {
                    "sessionId": session_id,
                    "stepIndex": step_index,
                    "role": "user",
                    "status": "done",
                    "origin": "local",
                    "contentMd": clean_text,
                    "tools": [],
                    "truncated": truncated,
                    "sourceCreatedAt": created_at,
                }
            )
            continue

        if role == "assistant":
            tools: list[dict[str, Any]] = []
            new_tool_ids: dict[str, int] = {}
            for tc in tool_use_blocks[:50]:
                idx_pos = len(tools)
                tools.append(summarize_tool_use(tc, initial_status="done"))
                tuid = str(tc.get("id") or "").strip()
                if tuid:
                    new_tool_ids[tuid] = idx_pos

            combined_raw = "\n\n".join(p.strip() for p in text_parts if p.strip())
            clean_text, truncated = redact_text(combined_raw, max_chars=MAX_CONTENT_CHARS)
            if not clean_text and not tools:
                continue

            msg_obj = {
                "sessionId": session_id,
                "stepIndex": step_index,
                "role": "assistant",
                "status": "done",
                "origin": "local",
                "contentMd": clean_text,
                "tools": tools,
                "truncated": truncated,
                "sourceCreatedAt": created_at,
            }
            upsert_msg(msg_obj)
            if tools:
                last_assistant = msg_obj
                tool_cursor = 0
                tool_ids = new_tool_ids
            else:
                last_assistant = None
                tool_cursor = 0
                tool_ids = {}
            continue

        if role == "system":
            combined_raw = "\n\n".join(p.strip() for p in text_parts if p.strip())
            clean_text, truncated = redact_text(combined_raw, max_chars=4000)
            if clean_text:
                upsert_msg(
                    {
                        "sessionId": session_id,
                        "stepIndex": step_index,
                        "role": "system",
                        "status": "done",
                        "origin": "local",
                        "contentMd": clean_text,
                        "tools": [],
                        "truncated": truncated,
                        "sourceCreatedAt": created_at,
                    }
                )

    ordered = [by_step[idx] for idx in step_order]
    if tail_limit is not None and tail_limit > 0:
        ordered = ordered[-tail_limit:]
    next_line_index = start_line_index + len(lines)
    return ordered, last_assistant, tool_cursor, tool_ids, max_raw_step, next_line_index


def _count_newlines_before(fp: Any, end_offset: int) -> tuple[int, bool]:
    """Count newlines in `[0, end_offset)` and return `(count, ends_with_newline)`."""
    if end_offset <= 0:
        return 0, True
    fp.seek(0)
    remaining = end_offset
    count = 0
    last_byte = b""
    while remaining > 0:
        chunk = fp.read(min(256 * 1024, remaining))
        if not chunk:
            break
        count += chunk.count(b"\n")
        last_byte = chunk[-1:]
        remaining -= len(chunk)
    return count, last_byte == b"\n"


def read_recent_messages(
    native_id: str,
    limit: int = 35,
    max_tail_bytes: int = MAX_TAIL_READ_BYTES,
    projects_dir: Path = CURSOR_PROJECTS_DIR,
) -> tuple[list[dict[str, Any]], TranscriptTailState, int]:
    """Read tail of Cursor CLI JSONL transcript aligned to newline with stable line stepIndex."""
    safe_limit = max(1, min(int(limit), 60))
    uid = validate_session_id(native_id)
    found = find_transcript_entry(uid, projects_dir=projects_dir)
    if found is None:
        return [], TranscriptTailState(), -1
    _, path, _ = found

    try:
        with _open_ro_regular(path) as (fp, st):
            size = st.st_size
            mtime_iso = _mtime_to_iso(st.st_mtime)
            if size == 0:
                return (
                    [],
                    TranscriptTailState(
                        inode=st.st_ino,
                        offset=0,
                        last_step_index=-1,
                        extra={"next_line_index": 0, "last_tool_ids": {}},
                    ),
                    -1,
                )

            start = max(0, size - max_tail_bytes)
            base_line_index = 0
            start_aligned = True
            if start > 0:
                base_line_index, start_aligned = _count_newlines_before(fp, start)
            fp.seek(start)
            raw_bytes = fp.read()
    except (OSError, ValueError):
        return [], TranscriptTailState(), -1

    last_nl = raw_bytes.rfind(b"\n")
    if last_nl == -1:
        return (
            [],
            TranscriptTailState(
                inode=st.st_ino,
                offset=start,
                last_step_index=-1,
                extra={"next_line_index": base_line_index, "last_tool_ids": {}},
            ),
            -1,
        )

    complete_bytes = raw_bytes[: last_nl + 1]
    consumed_offset = start + len(complete_bytes)
    lines = complete_bytes.decode("utf-8", errors="replace").splitlines()
    if start > 0 and not start_aligned and lines:
        lines = lines[1:]
        base_line_index += 1

    parsed, last_assistant, tool_cursor, tool_ids, max_raw_step, next_line_index = (
        parse_transcript_lines(
            session_id=uid,
            lines=lines,
            start_line_index=base_line_index,
            fallback_ts_iso=mtime_iso,
            tail_limit=safe_limit,
        )
    )
    tail_state = TranscriptTailState(
        inode=st.st_ino,
        offset=consumed_offset,
        last_assistant=last_assistant,
        tool_cursor=tool_cursor,
        last_step_index=max_raw_step,
        extra={
            "next_line_index": next_line_index,
            "last_tool_ids": tool_ids,
        },
    )
    return parsed, tail_state, max_raw_step


def read_incremental_messages(
    native_id: str,
    prev_state: TranscriptTailState,
    projects_dir: Path = CURSOR_PROJECTS_DIR,
) -> tuple[list[dict[str, Any]], TranscriptTailState, int]:
    """Read newly appended JSONL lines; detects atomic replacement and same-inode truncation."""
    uid = validate_session_id(native_id)
    found = find_transcript_entry(uid, projects_dir=projects_dir)
    if found is None:
        return [], TranscriptTailState(), -1
    _, path, _ = found

    need_reset = False
    try:
        with _open_ro_regular(path) as (fp, st):
            size = st.st_size
            mtime_iso = _mtime_to_iso(st.st_mtime)

            # Detect atomic rename replacement OR same-inode truncation/compaction
            if (prev_state.inode and st.st_ino != prev_state.inode) or size < prev_state.offset:
                need_reset = True
            elif size == prev_state.offset:
                return [], prev_state, -1
            else:
                read_start = prev_state.offset
                jumped = False
                start_aligned = True
                if size - read_start > MAX_INCREMENTAL_READ_BYTES:
                    read_start = size - MAX_INCREMENTAL_READ_BYTES
                    jumped = True
                    base_line_index, start_aligned = _count_newlines_before(fp, read_start)
                else:
                    base_line_index = int(prev_state.extra.get("next_line_index", 0))
                fp.seek(read_start)
                raw_bytes = fp.read(MAX_INCREMENTAL_READ_BYTES)
    except (OSError, ValueError):
        return [], TranscriptTailState(), -1

    if need_reset:
        return read_recent_messages(uid, limit=35, projects_dir=projects_dir)

    last_nl = raw_bytes.rfind(b"\n")
    if last_nl == -1:
        return [], prev_state, -1

    complete_bytes = raw_bytes[: last_nl + 1]
    consumed_offset = read_start + len(complete_bytes)
    lines = complete_bytes.decode("utf-8", errors="replace").splitlines()
    if jumped and not start_aligned and lines:
        lines = lines[1:]
        base_line_index += 1

    carry_msg = prev_state.last_assistant if not jumped else None
    carry_cursor = prev_state.tool_cursor if not jumped else 0
    raw_tool_ids = prev_state.extra.get("last_tool_ids") if not jumped else None
    carry_tool_ids = raw_tool_ids if isinstance(raw_tool_ids, dict) else None

    parsed, last_assistant, tool_cursor, tool_ids, max_raw_step, next_line_index = (
        parse_transcript_lines(
            session_id=uid,
            lines=lines,
            start_line_index=base_line_index,
            fallback_ts_iso=mtime_iso,
            carry_assistant=carry_msg,
            carry_tool_cursor=carry_cursor,
            carry_tool_ids=carry_tool_ids,
        )
    )
    new_state = TranscriptTailState(
        inode=st.st_ino,
        offset=consumed_offset,
        last_assistant=last_assistant,
        tool_cursor=tool_cursor,
        last_step_index=max(prev_state.last_step_index, max_raw_step),
        extra={
            "next_line_index": next_line_index,
            "last_tool_ids": tool_ids,
        },
    )
    return parsed, new_state, max_raw_step
