"""Read-only local OpenAI Codex SQLite store, rollout JSONL tailer, and app-server turn normalizer."""

from __future__ import annotations

import copy
import json
import logging
import os
import sqlite3
import stat
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.models import (
    TranscriptTailState,
    make_session_key,
    validate_native_session_id,
    validate_session_key,
)
from core.redactor import (
    MAX_CONTENT_CHARS,
    MAX_TOOL_OUTPUT_CHARS,
    MAX_TOOL_SUMMARY_CHARS,
    redact_text,
)

logger = logging.getLogger("bridge.codex.store")

CODEX_DIR = Path.home() / ".codex"
CODEX_STATE_DB = CODEX_DIR / "state_5.sqlite"

MAX_TAIL_READ_BYTES = 2 * 1024 * 1024
MAX_INCREMENTAL_READ_BYTES = 2 * 1024 * 1024
MAX_SYNC_SESSIONS = 50
_SCHEMA_CACHE_TTL_SEC = 300.0

_schema_cache_lock = threading.Lock()
# key: resolved db path -> (inode, schema_version, expires_at_monotonic, schema_info)
_schema_info_cache: dict[str, tuple[int, int, float, dict[str, Any]]] = {}

_rollout_line_cache_lock = threading.Lock()
# key: resolved rollout path -> (st_ino, st_mtime_ns, st_size, line_count)
_rollout_line_cache: dict[str, tuple[int, int, int, int]] = {}
_ROLLOUT_LINE_CACHE_MAX = 256


def _cached_rollout_line_count(rollout_path: str, allowed_root: Path = CODEX_DIR) -> int:
    """Return cached rollout JSONL line count (stat-only on steady-state ticks)."""
    safe_rp = validate_rollout_path(rollout_path, allowed_root=allowed_root)
    if safe_rp is None:
        return 0
    key = str(safe_rp)
    try:
        st_pre = os.lstat(key)
        if not stat.S_ISREG(st_pre.st_mode):
            return 0
    except OSError:
        return 0

    with _rollout_line_cache_lock:
        cached = _rollout_line_cache.get(key)
        if (
            cached is not None
            and cached[0] == st_pre.st_ino
            and cached[1] == st_pre.st_mtime_ns
            and cached[2] == st_pre.st_size
        ):
            return cached[3]

    try:
        fd_c, st_c = _open_rollout_ro(safe_rp)
        with os.fdopen(fd_c, "rb") as fc:
            line_cnt = _count_newlines_before(fc, st_c.st_size)
    except OSError:
        return 0

    with _rollout_line_cache_lock:
        if len(_rollout_line_cache) >= _ROLLOUT_LINE_CACHE_MAX and key not in _rollout_line_cache:
            _rollout_line_cache.pop(next(iter(_rollout_line_cache)), None)
        _rollout_line_cache[key] = (st_c.st_ino, st_c.st_mtime_ns, st_c.st_size, line_cnt)
    return line_cnt


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def normalize_timestamp(raw: Any) -> str:
    """Convert Unix seconds/milliseconds or ISO-8601 strings to clean UTC ISO-8601."""
    if raw is None or raw == "":
        return _now_iso()
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        if val <= 0:
            return _now_iso()
        # Distinguish milliseconds (>= 1e11) from seconds
        sec = val / 1000.0 if val >= 1e11 else val
        try:
            return (
                datetime.fromtimestamp(sec, tz=timezone.utc)
                .isoformat()
                .replace("+00:00", "Z")
            )
        except (OSError, OverflowError, ValueError):
            return _now_iso()
    text = str(raw).strip()
    if not text:
        return _now_iso()
    if text.isdigit():
        return normalize_timestamp(int(text))
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except ValueError:
        return _now_iso()


def _first_nonempty_line(text: str, max_len: int = 120) -> str:
    for line in text.splitlines():
        cleaned = line.strip()
        if cleaned:
            return cleaned[:max_len]
    return ""


def _open_ro_db(db_path: Path) -> sqlite3.Connection:
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=3.0)
    try:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only = ON")
        return con
    except Exception:
        con.close()
        raise


def _inspect_threads_schema(
    con: sqlite3.Connection, db_path: Path | None = None, db_inode: int = 0
) -> dict[str, Any]:
    """Inspect `threads` columns and `thread_spawn_edges` table with schema-version caching."""
    cache_key = str(db_path.resolve()) if db_path is not None else ""
    now = time.monotonic()
    sv_row = con.execute("PRAGMA schema_version").fetchone()
    schema_ver = int(sv_row[0]) if sv_row is not None else 0

    if cache_key and db_inode:
        with _schema_cache_lock:
            cached = _schema_info_cache.get(cache_key)
            if (
                cached is not None
                and cached[0] == db_inode
                and cached[1] == schema_ver
                and cached[2] > now
            ):
                return cached[3]

    has_threads = (
        con.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'threads' LIMIT 1"
        ).fetchone()
        is not None
    )
    if not has_threads:
        info = {"has_threads": False, "columns": frozenset(), "where_sql": "1 = 0", "select_sql": "", "order_sql": ""}
        if cache_key and db_inode:
            with _schema_cache_lock:
                _schema_info_cache[cache_key] = (db_inode, schema_ver, now + _SCHEMA_CACHE_TTL_SEC, info)
        return info

    cols = frozenset(
        str(row["name"]) for row in con.execute("PRAGMA table_info(threads)").fetchall()
    )

    where_clauses: list[str] = ["id IS NOT NULL AND id != ''"]
    if "archived" in cols:
        where_clauses.append("COALESCE(archived, 0) = 0")
    if "thread_source" in cols:
        where_clauses.append("COALESCE(thread_source, '') != 'subagent'")
    if "attached_thread_parent_id" in cols:
        where_clauses.append("COALESCE(attached_thread_parent_id, '') = ''")
    if "source" in cols:
        where_clauses.append(
            "(source IS NULL OR (source != 'subagent' AND source NOT LIKE '{\"subagent\"%'))"
        )
    if "agent_path" in cols:
        where_clauses.append("COALESCE(agent_path, '') = ''")
    if "agent_nickname" in cols:
        where_clauses.append("COALESCE(agent_nickname, '') = ''")

    # Exclude zero-turn blank shell threads created by IDE/TUI tabs (no text and no tokens/events)
    text_cols = [c for c in ("name", "title", "first_user_message", "preview") if c in cols]
    if text_cols:
        nonempty_parts = [f"COALESCE(TRIM({c}), '') != ''" for c in text_cols]
        if "tokens_used" in cols:
            nonempty_parts.append("COALESCE(tokens_used, 0) > 0")
        if "has_user_event" in cols:
            nonempty_parts.append("COALESCE(has_user_event, 0) > 0")
        if "is_pinned" in cols:
            nonempty_parts.append("COALESCE(is_pinned, 0) != 0")
        where_clauses.append("(" + " OR ".join(nonempty_parts) + ")")

    has_spawn_edges = (
        con.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'thread_spawn_edges' LIMIT 1"
        ).fetchone()
        is not None
    )
    if has_spawn_edges:
        edge_cols = {
            str(r["name"])
            for r in con.execute("PRAGMA table_info(thread_spawn_edges)").fetchall()
        }
        if "child_thread_id" in edge_cols:
            where_clauses.append(
                "id NOT IN (SELECT child_thread_id FROM thread_spawn_edges WHERE child_thread_id IS NOT NULL)"
            )

    def _col_or_null(name: str) -> str:
        return name if name in cols else f"NULL AS {name}"

    select_cols = [
        "id",
        _col_or_null("title"),
        _col_or_null("name"),
        _col_or_null("first_user_message"),
        _col_or_null("preview"),
        _col_or_null("cwd"),
        _col_or_null("is_pinned"),
        _col_or_null("updated_at_ms"),
        _col_or_null("updated_at"),
        _col_or_null("created_at_ms"),
        _col_or_null("created_at"),
        _col_or_null("rollout_path"),
        _col_or_null("tokens_used"),
    ]

    order_parts: list[str] = []
    if "is_pinned" in cols:
        order_parts.append("COALESCE(is_pinned, 0) DESC")
    if "updated_at_ms" in cols and "updated_at" in cols:
        order_parts.append("COALESCE(updated_at_ms, updated_at * 1000, 0) DESC")
    elif "updated_at_ms" in cols:
        order_parts.append("COALESCE(updated_at_ms, 0) DESC")
    elif "updated_at" in cols:
        order_parts.append("COALESCE(updated_at, 0) DESC")
    elif "created_at_ms" in cols:
        order_parts.append("COALESCE(created_at_ms, 0) DESC")
    elif "created_at" in cols:
        order_parts.append("COALESCE(created_at, 0) DESC")
    else:
        order_parts.append("rowid DESC")

    info = {
        "has_threads": "id" in cols,
        "columns": cols,
        "where_sql": " AND ".join(where_clauses),
        "select_sql": ", ".join(select_cols),
        "order_sql": ", ".join(order_parts),
    }
    if cache_key and db_inode:
        with _schema_cache_lock:
            _schema_info_cache[cache_key] = (
                db_inode,
                schema_ver,
                now + _SCHEMA_CACHE_TTL_SEC,
                info,
            )
    return info


def _invalidate_schema_cache(db_path: Path) -> None:
    try:
        cache_key = str(db_path.resolve())
    except OSError:
        return
    with _schema_cache_lock:
        _schema_info_cache.pop(cache_key, None)


def _query_ro_with_retry(
    db_path: Path, query_builder: Any, params: tuple[Any, ...]
) -> list[sqlite3.Row]:
    if not db_path.exists():
        return []
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            db_inode = db_path.stat().st_ino
        except OSError:
            return []
        con: sqlite3.Connection | None = None
        try:
            con = _open_ro_db(db_path)
            schema_info = _inspect_threads_schema(con, db_path, db_inode)
            if not schema_info["has_threads"]:
                return []
            query = query_builder(schema_info)
            if not query:
                return []
            return con.execute(query, params).fetchall()
        except sqlite3.OperationalError as exc:
            last_err = exc
            _invalidate_schema_cache(db_path)
            if attempt < 2:
                time.sleep(0.15 * (attempt + 1))
        finally:
            if con is not None:
                con.close()
    logger.warning("Codex SQLite query failed after retries (%s): %s", db_path, last_err)
    return []


def _row_to_summary(row: sqlite3.Row, allowed_root: Path = CODEX_DIR) -> dict[str, Any] | None:
    raw_id = str(row["id"] or "").strip()
    try:
        native_id = validate_native_session_id(raw_id)
    except ValueError:
        return None

    raw_title = (
        str(row["name"] or "").strip()
        or str(row["title"] or "").strip()
        or _first_nonempty_line(str(row["first_user_message"] or ""))
        or _first_nonempty_line(str(row["preview"] or ""))
        or "(未命名会话)"
    )
    clean_title, _ = redact_text(raw_title, max_chars=240)

    raw_cwd = str(row["cwd"] or "").strip()
    clean_workspace, _ = redact_text(raw_cwd, max_chars=480)

    raw_preview = (
        str(row["preview"] or "").strip()
        or str(row["first_user_message"] or "").strip()
    )
    clean_preview, _ = redact_text(raw_preview, max_chars=280)

    ts_raw = (
        row["updated_at_ms"]
        if row["updated_at_ms"] not in (None, 0, "")
        else (
            row["updated_at"]
            if row["updated_at"] not in (None, 0, "")
            else (
                row["created_at_ms"]
                if row["created_at_ms"] not in (None, 0, "")
                else row["created_at"]
            )
        )
    )
    rollout_path = str(row["rollout_path"] or "").strip()
    est_step_count = (
        _cached_rollout_line_count(rollout_path, allowed_root=allowed_root)
        if rollout_path
        else 0
    )
    row_keys = set(row.keys())
    has_tokens = ("tokens_used" in row_keys) and ((row["tokens_used"] or 0) > 0)
    if est_step_count <= 0 and (clean_preview or has_tokens or bool(raw_title)):
        est_step_count = 1

    return {
        "sessionId": make_session_key("codex", native_id),
        "agentType": "codex",
        "title": clean_title or "(未命名会话)",
        "workspace": clean_workspace,
        "_localWorkspace": raw_cwd,
        "_rolloutPath": rollout_path,
        "_nativeId": native_id,
        "runState": "idle",
        "isPinned": bool(row["is_pinned"]),
        "stepCount": est_step_count,
        "lastPreview": clean_preview,
        "sourceUpdatedAt": normalize_timestamp(ts_raw),
    }


def list_active_sessions(
    limit: int = 15,
    db_path: Path = CODEX_STATE_DB,
    extra_native_ids: set[str] | frozenset[str] | None = None,
    allowed_root: Path = CODEX_DIR,
) -> list[dict[str, Any]]:
    """List top-level non-archived Codex threads from `~/.codex/state_5.sqlite` (read-only)."""
    safe_limit = max(1, min(int(limit), MAX_SYNC_SESSIONS))
    rows = _query_ro_with_retry(
        db_path,
        lambda info: (
            f"SELECT {info['select_sql']} FROM threads "
            f"WHERE {info['where_sql']} ORDER BY {info['order_sql']} LIMIT ?"
        ),
        (safe_limit,),
    )

    out: list[dict[str, Any]] = []
    seen_native: set[str] = set()
    for row in rows:
        summary = _row_to_summary(row, allowed_root=allowed_root)
        if summary is None:
            continue
        nid = str(summary["_nativeId"])
        if nid not in seen_native:
            seen_native.add(nid)
            out.append(summary)

    if extra_native_ids:
        missing_extras: list[str] = []
        for candidate in sorted(extra_native_ids):
            try:
                nid = validate_native_session_id(candidate)
            except ValueError:
                continue
            if nid not in seen_native:
                missing_extras.append(nid)
        missing_extras = missing_extras[:MAX_SYNC_SESSIONS]

        if missing_extras:
            placeholders = ",".join("?" for _ in missing_extras)
            extra_rows = _query_ro_with_retry(
                db_path,
                lambda info: (
                    f"SELECT {info['select_sql']} FROM threads "
                    f"WHERE id IN ({placeholders}) AND {info['where_sql']} "
                    f"ORDER BY {info['order_sql']}"
                ),
                tuple(missing_extras),
            )
            extra_summaries = [
                s
                for s in (_row_to_summary(r, allowed_root=allowed_root) for r in extra_rows)
                if s is not None
            ]
            if extra_summaries:
                overflow = len(out) + len(extra_summaries) - MAX_SYNC_SESSIONS
                if overflow > 0:
                    protected = set(extra_native_ids)
                    trimmed: list[dict[str, Any]] = []
                    for item in reversed(out):
                        if (
                            overflow > 0
                            and item["_nativeId"] not in protected
                            and item["runState"] not in ("running", "waiting")
                        ):
                            overflow -= 1
                            continue
                        trimmed.append(item)
                    out = list(reversed(trimmed))
                room = max(0, MAX_SYNC_SESSIONS - len(out))
                out.extend(extra_summaries[:room])

    return out


def get_session_summary(
    native_id: str,
    db_path: Path = CODEX_STATE_DB,
    allowed_root: Path = CODEX_DIR,
) -> dict[str, Any] | None:
    """Fetch a single top-level non-archived Codex thread summary by native ID."""
    nid = validate_native_session_id(native_id)
    rows = _query_ro_with_retry(
        db_path,
        lambda info: (
            f"SELECT {info['select_sql']} FROM threads "
            f"WHERE id = ? AND {info['where_sql']} LIMIT 1"
        ),
        (nid,),
    )
    if not rows:
        return None
    return _row_to_summary(rows[0], allowed_root=allowed_root)


def get_thread_rollout_path(
    native_id: str,
    db_path: Path = CODEX_STATE_DB,
    allowed_root: Path = CODEX_DIR,
) -> str | None:
    summary = get_session_summary(native_id, db_path=db_path, allowed_root=allowed_root)
    if not summary:
        return None
    rp = str(summary.get("_rolloutPath") or "").strip()
    return rp or None


def validate_rollout_path(
    raw_path: str | Path | None,
    allowed_root: Path = CODEX_DIR,
) -> Path | None:
    """Verify rollout_path is a regular non-symlink file strictly inside `allowed_root`."""
    if not raw_path:
        return None
    raw_str = str(raw_path).strip()
    if not raw_str or "\x00" in raw_str:
        return None
    candidate = Path(raw_str)
    if not candidate.is_absolute():
        return None
    if ".." in candidate.parts:
        return None

    try:
        root_resolved = allowed_root.resolve()
        cand_resolved = candidate.resolve()
    except OSError:
        return None

    if not cand_resolved.is_relative_to(root_resolved):
        return None

    # Reject any symlink on any component below allowed_root (including the file itself)
    rel = cand_resolved.relative_to(root_resolved)
    cur = root_resolved
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return None

    if candidate.is_symlink():
        return None

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd: int | None = None
    try:
        fd = os.open(str(cur), flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
    except OSError:
        return None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    return cur


def _extract_text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                if item.strip():
                    parts.append(item.strip())
            elif isinstance(item, dict):
                itype = str(item.get("type") or "")
                if itype in ("text", "input_text", "output_text"):
                    txt = str(item.get("text") or "")
                    if txt:
                        parts.append(txt)
                elif itype in ("image", "input_image", "localImage"):
                    parts.append("[图片]")
                elif itype in ("mention", "skill"):
                    name = str(item.get("name") or item.get("path") or "")
                    if name:
                        parts.append(f"@{name}")
        return "\n".join(parts).strip()
    if isinstance(content, dict):
        if "text" in content:
            return str(content.get("text") or "").strip()
        if "message" in content:
            return str(content.get("message") or "").strip()
    return ""


def _summarize_function_call(
    name: str, raw_args: Any, initial_status: str = "done"
) -> dict[str, Any]:
    tool_name = str(name or "tool")[:64]
    args: Any = raw_args
    if isinstance(raw_args, str):
        try:
            args = json.loads(raw_args)
        except json.JSONDecodeError:
            args = raw_args

    summary = ""
    if isinstance(args, dict):
        if "cmd" in args:
            summary = str(args["cmd"])
        elif "command" in args:
            cmd = args["command"]
            summary = " ".join(str(x) for x in cmd) if isinstance(cmd, list) else str(cmd)
        elif "path" in args:
            summary = str(args["path"])
        elif "file_path" in args:
            summary = str(args["file_path"])
        elif "query" in args:
            summary = str(args["query"])
        elif args:
            first_key = next(iter(args.keys()))
            summary = f"{first_key}={str(args[first_key])[:100]}"
    elif isinstance(args, str):
        summary = args

    clean_sum, _ = redact_text(summary.strip(), max_chars=MAX_TOOL_SUMMARY_CHARS)
    out: dict[str, Any] = {"name": tool_name, "status": initial_status}
    if clean_sum:
        out["summary"] = clean_sum
    return out


def _summarize_local_shell_call(payload: dict[str, Any]) -> dict[str, Any]:
    action = payload.get("action") if isinstance(payload.get("action"), dict) else {}
    cmd_val = action.get("command") or payload.get("command") or ""
    if isinstance(cmd_val, list):
        cmd_str = " ".join(str(part) for part in cmd_val)
    else:
        cmd_str = str(cmd_val)
    clean_sum, _ = redact_text(cmd_str.strip(), max_chars=MAX_TOOL_SUMMARY_CHARS)
    raw_status = str(payload.get("status") or "completed").lower()
    status_map = {
        "in_progress": "running",
        "inprogress": "running",
        "completed": "done",
        "incomplete": "error",
        "failed": "error",
        "declined": "canceled",
    }
    out: dict[str, Any] = {
        "name": "shell",
        "status": status_map.get(raw_status, "done"),
    }
    if clean_sum:
        out["summary"] = clean_sum
    return out


def _parse_tool_output_text(raw_output: Any) -> tuple[str, bool]:
    """Extract output preview text and whether the output indicates an error."""
    is_error = False
    text = ""
    if isinstance(raw_output, str):
        text = raw_output
        # Codex function_call_output often encodes JSON {"output": "...", "metadata": {"exit_code": 0}}
        stripped = raw_output.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    if "output" in parsed:
                        text = str(parsed.get("output") or "")
                    meta = parsed.get("metadata")
                    if isinstance(meta, dict):
                        exit_code = meta.get("exit_code")
                        if isinstance(exit_code, int) and exit_code != 0:
                            is_error = True
                    if parsed.get("error"):
                        is_error = True
            except json.JSONDecodeError:
                pass
    elif isinstance(raw_output, list):
        text = _extract_text_from_content(raw_output)
    elif isinstance(raw_output, dict):
        if "output" in raw_output:
            text = str(raw_output.get("output") or "")
        elif "text" in raw_output:
            text = str(raw_output.get("text") or "")
        else:
            text = json.dumps(raw_output, ensure_ascii=False)
        if raw_output.get("error") or (
            isinstance(raw_output.get("exit_code"), int) and raw_output["exit_code"] != 0
        ):
            is_error = True
    return text.strip(), is_error


def _ensure_codex_session_key(session_key_or_native: str) -> str:
    raw = (session_key_or_native or "").strip()
    if ":" in raw:
        return validate_session_key(raw)
    return make_session_key("codex", raw)


def _count_newlines_before(fh: Any, byte_limit: int) -> int:
    """Count newlines in fh[0:byte_limit] in bounded chunks for invariant >2MB stepIndex anchoring."""
    if byte_limit <= 0:
        return 0
    fh.seek(0)
    remaining = byte_limit
    count = 0
    while remaining > 0:
        chunk = fh.read(min(65536, remaining))
        if not chunk:
            break
        count += chunk.count(b"\n")
        remaining -= len(chunk)
    return count


def parse_rollout_lines(
    session_key: str,
    lines: list[str],
    *,
    start_step_index: int = 0,
    carry_assistant: dict[str, Any] | None = None,
    carry_call_map: dict[str, int] | None = None,
    carry_last_role_text: tuple[str, str] | None = None,
    tail_limit: int | None = None,
    base_line_index: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, dict[str, int], tuple[str, str] | None, int]:
    """Parse Codex rollout JSONL lines into normalized bridge messages.

    When `base_line_index` is set (for >2MB tailed files), assigns file-absolute 0-based JSONL line
    indices as `stepIndex` so growing files never shift earlier step indices downward.
    """
    canonical_key = _ensure_codex_session_key(session_key)
    by_step: dict[int, dict[str, Any]] = {}
    step_order: list[int] = []
    next_step = max(0, int(start_step_index))
    cur_abs_line = base_line_index if base_line_index is not None else 0

    last_assistant = copy.deepcopy(carry_assistant) if carry_assistant else None
    call_map: dict[str, int] = dict(carry_call_map or {}) if last_assistant else {}
    last_role_text = carry_last_role_text

    def upsert_msg(msg: dict[str, Any]) -> None:
        idx = int(msg["stepIndex"])
        if idx not in by_step:
            step_order.append(idx)
        by_step[idx] = msg

    def _alloc_step() -> int:
        nonlocal next_step
        if base_line_index is not None:
            idx = max(next_step, cur_abs_line)
            next_step = idx + 1
            return idx
        idx = next_step
        next_step += 1
        return idx

    def ensure_open_assistant(created_at: str) -> dict[str, Any]:
        nonlocal last_assistant, call_map, last_role_text
        if last_assistant is None:
            last_assistant = {
                "sessionId": canonical_key,
                "stepIndex": _alloc_step(),
                "role": "assistant",
                "status": "done",
                "origin": "local",
                "contentMd": "",
                "tools": [],
                "truncated": False,
                "sourceCreatedAt": created_at,
            }
            call_map = {}
            last_role_text = None
        return last_assistant

    def emit_text_message(role: str, raw_text: str, created_at: str, status: str = "done") -> None:
        nonlocal last_assistant, call_map, last_role_text
        text_stripped = raw_text.strip()
        if not text_stripped:
            return
        clean_md, truncated = redact_text(text_stripped, max_chars=MAX_CONTENT_CHARS)
        if not clean_md:
            return

        # Deduplicate immediately repeated identical event_msg + response_item pair
        if last_role_text == (role, clean_md):
            return

        if role == "assistant" and last_assistant is not None and not last_assistant["contentMd"]:
            # Populate text onto a tool-only assistant message opened in this same turn
            last_assistant["contentMd"] = clean_md
            last_assistant["truncated"] = bool(last_assistant["truncated"]) or truncated
            last_assistant["status"] = status
            last_assistant["sourceCreatedAt"] = created_at
            upsert_msg(copy.deepcopy(last_assistant))
            last_role_text = (role, clean_md)
            return

        msg_obj = {
            "sessionId": canonical_key,
            "stepIndex": _alloc_step(),
            "role": role,
            "status": status,
            "origin": "local",
            "contentMd": clean_md,
            "tools": [],
            "truncated": truncated,
            "sourceCreatedAt": created_at,
        }
        upsert_msg(msg_obj)
        last_role_text = (role, clean_md)
        if role == "assistant":
            last_assistant = msg_obj
            call_map = {}
        else:
            last_assistant = None
            call_map = {}

    def append_tool(tool_item: dict[str, Any], call_id: str, created_at: str) -> None:
        assistant = ensure_open_assistant(created_at)
        tools: list[dict[str, Any]] = assistant["tools"]
        if len(tools) < 50:
            tool_idx = len(tools)
            tools.append(tool_item)
            if call_id:
                call_map[call_id] = tool_idx
            upsert_msg(copy.deepcopy(assistant))

    def attach_tool_output(call_id: str, raw_output: Any, created_at: str) -> None:
        if last_assistant is None or not last_assistant.get("tools"):
            return
        tools: list[dict[str, Any]] = last_assistant["tools"]
        target_idx = call_map.get(call_id) if call_id else None
        if target_idx is None or not (0 <= target_idx < len(tools)):
            target_idx = len(tools) - 1
        tool = tools[target_idx]
        out_text, is_error = _parse_tool_output_text(raw_output)
        if out_text:
            clean_out, _ = redact_text(out_text, max_chars=MAX_TOOL_OUTPUT_CHARS)
            if clean_out:
                tool["outputPreview"] = clean_out
        tool["status"] = "error" if is_error else "done"
        upsert_msg(copy.deepcopy(last_assistant))

    for raw_idx, raw_line in enumerate(lines):
        if base_line_index is not None:
            cur_abs_line = base_line_index + raw_idx
        line = raw_line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue

        top_type = str(entry.get("type") or "")
        created_at = normalize_timestamp(
            entry.get("timestamp") or entry.get("created_at") or entry.get("ts")
        )
        payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else None

        if top_type == "response_item" and payload is not None:
            ptype = str(payload.get("type") or "")
            if ptype == "message":
                role = str(payload.get("role") or "").lower()
                if role in ("user", "assistant"):
                    text = _extract_text_from_content(payload.get("content"))
                    emit_text_message(role, text, created_at)
            elif ptype == "agent_message":
                text = _extract_text_from_content(
                    payload.get("content") or payload.get("text") or payload.get("message")
                )
                emit_text_message("assistant", text, created_at)
            elif ptype in ("function_call", "custom_tool_call"):
                call_id = str(payload.get("call_id") or payload.get("id") or "")
                raw_args = (
                    payload.get("arguments")
                    if "arguments" in payload
                    else payload.get("input")
                )
                tool = _summarize_function_call(
                    str(payload.get("name") or "tool"), raw_args, initial_status="done"
                )
                append_tool(tool, call_id, created_at)
            elif ptype in ("function_call_output", "custom_tool_call_output"):
                call_id = str(payload.get("call_id") or payload.get("id") or "")
                attach_tool_output(call_id, payload.get("output"), created_at)
            elif ptype == "local_shell_call":
                call_id = str(payload.get("call_id") or payload.get("id") or "")
                tool = _summarize_local_shell_call(payload)
                append_tool(tool, call_id, created_at)
            elif ptype == "local_shell_call_output":
                call_id = str(payload.get("call_id") or payload.get("id") or "")
                attach_tool_output(call_id, payload.get("output"), created_at)
            continue

        if top_type == "event_msg" and payload is not None:
            ptype = str(payload.get("type") or "")
            if ptype == "user_message":
                text = _extract_text_from_content(
                    payload.get("message") or payload.get("text") or payload.get("content")
                )
                emit_text_message("user", text, created_at)
            elif ptype == "agent_message":
                text = _extract_text_from_content(
                    payload.get("message") or payload.get("text") or payload.get("content")
                )
                emit_text_message("assistant", text, created_at)
            elif ptype in ("error", "turn_aborted"):
                err_txt = str(
                    payload.get("message") or payload.get("reason") or payload.get("error") or ""
                ).strip()
                if err_txt:
                    emit_text_message("system", err_txt, created_at, status="error")
            continue

        # Flat / legacy rollout event lines without `payload` envelope
        if top_type == "user_message":
            text = _extract_text_from_content(
                entry.get("message") or entry.get("text") or entry.get("content")
            )
            emit_text_message("user", text, created_at)
        elif top_type == "agent_message":
            text = _extract_text_from_content(
                entry.get("message") or entry.get("text") or entry.get("content")
            )
            emit_text_message("assistant", text, created_at)
        elif top_type == "message":
            role = str(entry.get("role") or "").lower()
            if role in ("user", "assistant"):
                text = _extract_text_from_content(entry.get("content") or entry.get("text"))
                emit_text_message(role, text, created_at)
        elif top_type in ("function_call", "custom_tool_call"):
            call_id = str(entry.get("call_id") or entry.get("id") or "")
            raw_args = entry.get("arguments") if "arguments" in entry else entry.get("input")
            tool = _summarize_function_call(
                str(entry.get("name") or "tool"), raw_args, initial_status="done"
            )
            append_tool(tool, call_id, created_at)
        elif top_type in ("function_call_output", "custom_tool_call_output"):
            call_id = str(entry.get("call_id") or entry.get("id") or "")
            attach_tool_output(call_id, entry.get("output"), created_at)
        elif top_type == "local_shell_call":
            call_id = str(entry.get("call_id") or entry.get("id") or "")
            tool = _summarize_local_shell_call(entry)
            append_tool(tool, call_id, created_at)
        elif top_type == "local_shell_call_output":
            call_id = str(entry.get("call_id") or entry.get("id") or "")
            attach_tool_output(call_id, entry.get("output"), created_at)

    ordered = [by_step[idx] for idx in step_order]
    if tail_limit is not None and tail_limit > 0:
        ordered = ordered[-tail_limit:]
    return ordered, last_assistant, call_map, last_role_text, next_step


def _open_rollout_ro(path: Path) -> tuple[int, os.stat_result]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"Rollout path is not a regular file: {path}")
        return fd, st
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def read_recent_rollout_messages(
    session_key: str,
    rollout_path: str | Path,
    *,
    limit: int = 35,
    max_tail_bytes: int = MAX_TAIL_READ_BYTES,
    allowed_root: Path = CODEX_DIR,
) -> tuple[list[dict[str, Any]], TranscriptTailState, int]:
    """Read tail of a validated Codex rollout JSONL file and return (messages, tail_state, max_step)."""
    safe_limit = max(1, min(int(limit), 60))
    safe_path = validate_rollout_path(rollout_path, allowed_root=allowed_root)
    if safe_path is None:
        return [], TranscriptTailState(), -1

    try:
        fd, st = _open_rollout_ro(safe_path)
    except OSError:
        return [], TranscriptTailState(), -1

    prefix_lines = 0
    with os.fdopen(fd, "rb") as f:
        size = st.st_size
        start = max(0, size - max_tail_bytes)
        if start > 0:
            prefix_lines = _count_newlines_before(f, start)
        f.seek(start)
        raw_bytes = f.read()

    last_nl = raw_bytes.rfind(b"\n")
    if last_nl == -1:
        return (
            [],
            TranscriptTailState(
                inode=st.st_ino,
                offset=start,
                extra={"source": "rollout", "rollout_path": str(safe_path)},
            ),
            -1,
        )

    complete_bytes = raw_bytes[: last_nl + 1]
    consumed_offset = start + len(complete_bytes)
    lines = complete_bytes.decode("utf-8", errors="replace").splitlines()
    base_line: int | None = None
    if start > 0 and lines:
        lines = lines[1:]
        base_line = prefix_lines + 1
    elif start > 0:
        base_line = prefix_lines

    msgs, last_assistant, call_map, last_role_text, next_step = parse_rollout_lines(
        session_key,
        lines,
        start_step_index=base_line if base_line is not None else 0,
        tail_limit=safe_limit,
        base_line_index=base_line,
    )
    max_step = max((int(m["stepIndex"]) for m in msgs), default=(next_step - 1 if next_step > 0 else -1))
    tail_state = TranscriptTailState(
        inode=st.st_ino,
        offset=consumed_offset,
        last_assistant=last_assistant,
        last_step_index=max_step,
        extra={
            "source": "rollout",
            "rollout_path": str(safe_path),
            "next_step_index": next_step,
            "line_anchored": base_line is not None,
            "next_line_index": (base_line + len(lines)) if base_line is not None else len(lines),
            "call_map": call_map,
            "last_role_text": list(last_role_text) if last_role_text else None,
        },
    )
    return msgs, tail_state, max_step


def read_incremental_rollout_messages(
    session_key: str,
    rollout_path: str | Path,
    prev_state: TranscriptTailState,
    *,
    allowed_root: Path = CODEX_DIR,
) -> tuple[list[dict[str, Any]], TranscriptTailState, int]:
    """Incrementally read newly appended lines from a validated Codex rollout JSONL file."""
    safe_path = validate_rollout_path(rollout_path, allowed_root=allowed_root)
    if safe_path is None:
        return [], TranscriptTailState(), -1

    need_reset = False
    try:
        fd, st = _open_rollout_ro(safe_path)
    except OSError:
        return [], TranscriptTailState(), -1

    prefix_lines = 0
    with os.fdopen(fd, "rb") as f:
        size = st.st_size
        if (prev_state.inode and st.st_ino != prev_state.inode) or size < prev_state.offset:
            need_reset = True
        elif size == prev_state.offset:
            return [], prev_state, -1
        else:
            read_start = prev_state.offset
            if size - read_start > MAX_INCREMENTAL_READ_BYTES:
                read_start = size - MAX_INCREMENTAL_READ_BYTES
            if read_start > prev_state.offset:
                prefix_lines = _count_newlines_before(f, read_start)
            f.seek(read_start)
            raw_bytes = f.read(MAX_INCREMENTAL_READ_BYTES)

    if need_reset:
        return read_recent_rollout_messages(
            session_key,
            safe_path,
            limit=35,
            allowed_root=allowed_root,
        )

    last_nl = raw_bytes.rfind(b"\n")
    if last_nl == -1:
        return [], prev_state, -1

    complete_bytes = raw_bytes[: last_nl + 1]
    consumed_offset = read_start + len(complete_bytes)
    lines = complete_bytes.decode("utf-8", errors="replace").splitlines()
    if read_start > prev_state.offset and lines:
        lines = lines[1:]

    contiguous = read_start == prev_state.offset
    prev_extra = prev_state.extra or {}
    line_anchored = bool(prev_extra.get("line_anchored")) or (not contiguous)
    if line_anchored:
        inc_base_line: int | None = (
            int(prev_extra.get("next_line_index", max(0, prev_state.last_step_index + 1)))
            if contiguous
            else (prefix_lines + 1)
        )
        start_step = inc_base_line
    else:
        inc_base_line = None
        start_step = int(prev_extra.get("next_step_index", max(0, prev_state.last_step_index + 1)))
    carry_assistant = prev_state.last_assistant if contiguous else None
    carry_call_map = dict(prev_extra.get("call_map") or {}) if contiguous else {}
    raw_lrt = prev_extra.get("last_role_text") if contiguous else None
    carry_lrt = (
        (str(raw_lrt[0]), str(raw_lrt[1]))
        if isinstance(raw_lrt, (list, tuple)) and len(raw_lrt) == 2
        else None
    )

    msgs, last_assistant, call_map, last_role_text, next_step = parse_rollout_lines(
        session_key,
        lines,
        start_step_index=start_step,
        carry_assistant=carry_assistant,
        carry_call_map=carry_call_map,
        carry_last_role_text=carry_lrt,
        base_line_index=inc_base_line,
    )
    max_step = max((int(m["stepIndex"]) for m in msgs), default=-1)
    if next_step > 0 and max_step < 0:
        max_step = -1
    next_line_idx = (
        (inc_base_line + len(lines))
        if inc_base_line is not None
        else int(prev_extra.get("next_line_index", 0)) + len(lines)
    )
    new_state = TranscriptTailState(
        inode=st.st_ino,
        offset=consumed_offset,
        last_assistant=last_assistant,
        last_step_index=max(prev_state.last_step_index, next_step - 1),
        extra={
            "source": "rollout",
            "rollout_path": str(safe_path),
            "next_step_index": next_step,
            "line_anchored": line_anchored,
            "next_line_index": next_line_idx,
            "call_map": call_map,
            "last_role_text": list(last_role_text) if last_role_text else None,
        },
    )
    return msgs, new_state, max_step


def _map_codex_item_status(raw_status: Any, default: str = "done") -> str:
    val = str(raw_status or "").strip()
    mapping = {
        "inProgress": "running",
        "in_progress": "running",
        "completed": "done",
        "failed": "error",
        "declined": "canceled",
        "interrupted": "canceled",
    }
    return mapping.get(val, default)


def _map_codex_message_status(raw_status: Any, default: str = "done") -> str:
    """Map Codex Turn status to valid BridgeMessage status ('streaming'|'done'|'error'|'canceled')."""
    val = str(raw_status or "").strip()
    mapping = {
        "inProgress": "streaming",
        "in_progress": "streaming",
        "completed": "done",
        "failed": "error",
        "declined": "canceled",
        "interrupted": "canceled",
    }
    return mapping.get(val, default)


def _thread_item_to_tool(item: dict[str, Any]) -> dict[str, Any] | None:
    """Convert a Codex app-server v2 ThreadItem tool entry into a sanitized ToolCallItem."""
    itype = str(item.get("type") or "")

    if itype == "commandExecution":
        cmd = str(item.get("command") or "").strip()
        clean_sum, _ = redact_text(cmd, max_chars=MAX_TOOL_SUMMARY_CHARS)
        tool: dict[str, Any] = {
            "name": "shell",
            "status": _map_codex_item_status(item.get("status"), default="done"),
        }
        if clean_sum:
            tool["summary"] = clean_sum
        agg_out = str(item.get("aggregatedOutput") or "").strip()
        if agg_out:
            clean_out, _ = redact_text(agg_out, max_chars=MAX_TOOL_OUTPUT_CHARS)
            if clean_out:
                tool["outputPreview"] = clean_out
        elif isinstance(item.get("exitCode"), int) and item["exitCode"] != 0:
            tool["outputPreview"] = f"exit_code={item['exitCode']}"
        return tool

    if itype == "fileChange":
        changes = item.get("changes") if isinstance(item.get("changes"), list) else []
        paths = [
            os.path.basename(str(c.get("path") or ""))
            for c in changes
            if isinstance(c, dict) and c.get("path")
        ]
        summary_raw = ", ".join(p for p in paths[:5] if p) or "file change"
        clean_sum, _ = redact_text(summary_raw, max_chars=MAX_TOOL_SUMMARY_CHARS)
        tool = {
            "name": "file_change",
            "status": _map_codex_item_status(item.get("status"), default="done"),
        }
        if clean_sum:
            tool["summary"] = clean_sum
        diffs = [
            str(c.get("diff") or "").strip()
            for c in changes
            if isinstance(c, dict) and c.get("diff")
        ]
        if diffs:
            clean_out, _ = redact_text("\n".join(diffs[:2]), max_chars=MAX_TOOL_OUTPUT_CHARS)
            if clean_out:
                tool["outputPreview"] = clean_out
        return tool

    if itype == "mcpToolCall":
        server = str(item.get("server") or "mcp")
        tname = str(item.get("tool") or "call")
        tool = {
            "name": f"{server}.{tname}"[:64],
            "status": _map_codex_item_status(item.get("status"), default="done"),
        }
        args = item.get("arguments")
        if args is not None:
            args_str = (
                json.dumps(args, ensure_ascii=False)
                if isinstance(args, (dict, list))
                else str(args)
            )
            clean_sum, _ = redact_text(args_str, max_chars=MAX_TOOL_SUMMARY_CHARS)
            if clean_sum:
                tool["summary"] = clean_sum
        res_or_err = item.get("error") if item.get("error") is not None else item.get("result")
        if res_or_err is not None:
            out_str = (
                json.dumps(res_or_err, ensure_ascii=False)
                if isinstance(res_or_err, (dict, list))
                else str(res_or_err)
            )
            clean_out, _ = redact_text(out_str, max_chars=MAX_TOOL_OUTPUT_CHARS)
            if clean_out:
                tool["outputPreview"] = clean_out
        return tool

    if itype == "dynamicToolCall":
        tname = str(item.get("tool") or "tool")[:64]
        tool = {
            "name": tname,
            "status": _map_codex_item_status(item.get("status"), default="done"),
        }
        args = item.get("arguments")
        if args is not None:
            args_str = (
                json.dumps(args, ensure_ascii=False)
                if isinstance(args, (dict, list))
                else str(args)
            )
            clean_sum, _ = redact_text(args_str, max_chars=MAX_TOOL_SUMMARY_CHARS)
            if clean_sum:
                tool["summary"] = clean_sum
        citems = item.get("contentItems")
        if isinstance(citems, list):
            parts = [
                str(ci.get("text") or "")
                for ci in citems
                if isinstance(ci, dict) and ci.get("text")
            ]
            if parts:
                clean_out, _ = redact_text("\n".join(parts), max_chars=MAX_TOOL_OUTPUT_CHARS)
                if clean_out:
                    tool["outputPreview"] = clean_out
        return tool

    if itype == "webSearch":
        action = item.get("action") if isinstance(item.get("action"), dict) else {}
        q = str(item.get("query") or action.get("query") or action.get("url") or "").strip()
        clean_sum, _ = redact_text(q, max_chars=MAX_TOOL_SUMMARY_CHARS)
        tool = {"name": "web_search", "status": "done"}
        if clean_sum:
            tool["summary"] = clean_sum
        return tool

    return None


def normalize_app_server_turns(
    turns: list[dict[str, Any]],
    session_key: str,
) -> list[dict[str, Any]]:
    """Convert Codex app-server `thread/read` turns into redacted bridge messages."""
    canonical_key = _ensure_codex_session_key(session_key)
    if not isinstance(turns, list):
        return []

    messages: list[dict[str, Any]] = []
    step_idx = 0

    for turn in turns:
        if not isinstance(turn, dict):
            continue
        turn_status_raw = str(turn.get("status") or "completed")
        turn_msg_status = _map_codex_message_status(turn_status_raw, default="done")
        started_iso = normalize_timestamp(turn.get("startedAt"))
        completed_iso = (
            normalize_timestamp(turn.get("completedAt"))
            if turn.get("completedAt") not in (None, 0, "")
            else started_iso
        )

        items = turn.get("items")
        if not isinstance(items, list):
            items = []

        pending_tools: list[dict[str, Any]] = []
        last_turn_assistant: dict[str, Any] | None = None

        for item in items:
            if not isinstance(item, dict):
                continue
            itype = str(item.get("type") or "")

            if itype == "userMessage":
                raw_text = _extract_text_from_content(item.get("content"))
                clean_md, truncated = redact_text(raw_text, max_chars=MAX_CONTENT_CHARS)
                if clean_md:
                    messages.append(
                        {
                            "sessionId": canonical_key,
                            "stepIndex": step_idx,
                            "role": "user",
                            "status": "done",
                            "origin": "local",
                            "contentMd": clean_md,
                            "tools": [],
                            "truncated": truncated,
                            "sourceCreatedAt": started_iso,
                        }
                    )
                    step_idx += 1
                continue

            if itype in ("agentMessage", "plan"):
                raw_text = str(item.get("text") or "").strip()
                clean_md, truncated = redact_text(raw_text, max_chars=MAX_CONTENT_CHARS)
                if not clean_md and not pending_tools:
                    continue
                msg = {
                    "sessionId": canonical_key,
                    "stepIndex": step_idx,
                    "role": "assistant",
                    "status": turn_msg_status,
                    "origin": "local",
                    "contentMd": clean_md,
                    "tools": pending_tools[:50],
                    "truncated": truncated,
                    "sourceCreatedAt": completed_iso,
                }
                pending_tools = []
                messages.append(msg)
                last_turn_assistant = msg
                step_idx += 1
                continue

            tool_entry = _thread_item_to_tool(item)
            if tool_entry is not None and len(pending_tools) < 50:
                pending_tools.append(tool_entry)

        if pending_tools:
            if last_turn_assistant is not None and len(last_turn_assistant["tools"]) < 50:
                room = 50 - len(last_turn_assistant["tools"])
                last_turn_assistant["tools"].extend(pending_tools[:room])
            else:
                messages.append(
                    {
                        "sessionId": canonical_key,
                        "stepIndex": step_idx,
                        "role": "assistant",
                        "status": turn_msg_status,
                        "origin": "local",
                        "contentMd": "",
                        "tools": pending_tools[:50],
                        "truncated": False,
                        "sourceCreatedAt": completed_iso,
                    }
                )
                step_idx += 1

        turn_err = turn.get("error")
        if turn_status_raw == "failed" and isinstance(turn_err, dict):
            err_text = str(turn_err.get("message") or "").strip()
            if err_text:
                clean_err, truncated = redact_text(err_text, max_chars=4000)
                messages.append(
                    {
                        "sessionId": canonical_key,
                        "stepIndex": step_idx,
                        "role": "system",
                        "status": "error",
                        "origin": "local",
                        "contentMd": clean_err,
                        "tools": [],
                        "truncated": truncated,
                        "sourceCreatedAt": completed_iso,
                    }
                )
                step_idx += 1

    return messages
