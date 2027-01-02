"""Read-only local agy session discovery and incremental transcript.jsonl parser."""

from __future__ import annotations

import contextlib
import copy
import json
import os
import re
import sqlite3
import stat
import threading
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from core.redactor import (
    MAX_CONTENT_CHARS,
    MAX_TOOL_OUTPUT_CHARS,
    MAX_TOOL_SUMMARY_CHARS,
    redact_text,
)

AGY_DIR = Path.home() / ".gemini" / "antigravity-cli"
SUMMARIES_DB = AGY_DIR / "conversation_summaries.db"
BRAIN_DIR = AGY_DIR / "brain"

_SESSION_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_GO_TS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})?$"
)

MAX_TAIL_READ_BYTES = 2 * 1024 * 1024
MAX_INCREMENTAL_READ_BYTES = 2 * 1024 * 1024
MAX_SYNC_SESSIONS = 50
_SCHEMA_CACHE_TTL_SEC = 300.0

_schema_cache_lock = threading.Lock()
# key: resolved db path -> (inode, schema_version, expires_at_monotonic, where_clause)
_schema_where_cache: dict[str, tuple[int, int, float, str]] = {}


@dataclass
class TranscriptTailState:
    inode: int = 0
    offset: int = 0
    last_assistant_msg: dict[str, Any] | None = None
    last_assistant_tool_cursor: int = 0


def validate_session_id(session_id: str) -> str:
    """Validate strict UUID format to prevent path traversal or injection."""
    if not isinstance(session_id, str) or not _SESSION_UUID_RE.fullmatch(session_id):
        raise ValueError(f"Invalid agy session_id: {session_id!r}")
    return session_id


def normalize_timestamp(raw: str | None) -> str:
    """Convert Go/SQLite nanosecond timestamp strings to clean ISO-8601 UTC."""
    if not raw:
        return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    text = raw.strip()
    m = _GO_TS_RE.match(text)
    if m:
        date_part, time_part, frac, tz_part = m.groups()
        ms = (frac or "000")[:3].ljust(3, "0")
        tz = tz_part or "Z"
        if tz == "+00:00":
            tz = "Z"
        return f"{date_part}T{time_part}.{ms}{tz}"
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except ValueError:
        return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_workspace_uris(raw: str | None) -> str:
    if not raw:
        return ""
    candidate = raw
    try:
        arr = json.loads(raw)
        if isinstance(arr, list) and arr:
            candidate = str(arr[0])
    except json.JSONDecodeError:
        pass
    if candidate.startswith("file://"):
        parsed = urllib.parse.urlparse(candidate)
        return urllib.parse.unquote(parsed.path)
    return candidate


def extract_user_text(raw_content: str) -> str:
    """Linear-time extraction of <USER_REQUEST>...</USER_REQUEST> (ReDoS-free)."""
    open_tok = "<USER_REQUEST>"
    close_tok = "</USER_REQUEST>"
    start = raw_content.find(open_tok)
    if start != -1:
        val_start = start + len(open_tok)
        end = raw_content.find(close_tok, val_start)
        if end != -1:
            return raw_content[val_start:end].strip()
    return raw_content.strip()


@contextlib.contextmanager
def _open_ro_regular(path: Path) -> Iterator[tuple[Any, os.stat_result]]:
    """Open regular file with O_NOFOLLOW | O_NONBLOCK to prevent symlink TOCTOU and FIFO blocking."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Transcript path is not a regular file: {path}")
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    with os.fdopen(fd, "rb") as fh:
        yield fh, st


def summarize_tool_call(tc: dict[str, Any], initial_status: str = "done") -> dict[str, Any]:
    name = str(tc.get("name") or tc.get("tool") or "tool")[:128]
    args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
    summary = ""
    if name == "run_command":
        summary = str(args.get("toolSummary") or args.get("CommandLine") or "")
    elif name in ("read_file", "edit_file", "write_file"):
        path = str(args.get("Path") or "")
        summary = os.path.basename(path) if path else ""
    elif name == "update_steps":
        steps = args.get("steps") if isinstance(args.get("steps"), list) else []
        in_prog = [
            s.get("title", "")
            for s in steps
            if isinstance(s, dict) and s.get("status") == "in_progress"
        ]
        done_cnt = sum(
            1 for s in steps if isinstance(s, dict) and s.get("status") == "done"
        )
        summary = f"进度 {done_cnt}/{len(steps)}" + (f" · {in_prog[0]}" if in_prog else "")
    elif name == "search_web":
        summary = str(args.get("query") or "")
    elif name == "invoke_subagent":
        summary = str(args.get("Role") or args.get("TypeName") or "")
    elif args:
        first_key = next(iter(args.keys()))
        summary = f"{first_key}={str(args[first_key])[:80]}"

    clean_summary, _ = redact_text(summary, max_chars=MAX_TOOL_SUMMARY_CHARS)
    return {"name": name, "summary": clean_summary, "status": initial_status}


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


def _build_top_level_where_clause(
    con: sqlite3.Connection, db_path: Path | None = None, db_inode: int = 0
) -> str:
    cache_key = str(db_path.resolve()) if db_path is not None else ""
    now = time.monotonic()
    sv_row = con.execute("PRAGMA schema_version").fetchone()
    schema_ver = int(sv_row[0]) if sv_row is not None else 0
    if cache_key and db_inode:
        with _schema_cache_lock:
            cached = _schema_where_cache.get(cache_key)
            if (
                cached is not None
                and cached[0] == db_inode
                and cached[1] == schema_ver
                and cached[2] > now
            ):
                return cached[3]

    cols = {
        str(row["name"])
        for row in con.execute("PRAGMA table_info(conversation_summaries)").fetchall()
    }
    clauses = [
        "COALESCE(non_top_level, 0) = 0",
        "COALESCE(killed, 0) = 0",
    ]
    if "parent_conversation_id" in cols:
        clauses.append("COALESCE(parent_conversation_id, '') = ''")
    if "spawner_conversation_id" in cols:
        clauses.append("COALESCE(spawner_conversation_id, '') = ''")
    if "nesting_depth" in cols:
        clauses.append("COALESCE(nesting_depth, 0) = 0")
    has_parents_tbl = (
        con.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'conversation_parents' LIMIT 1"
        ).fetchone()
        is not None
    )
    if has_parents_tbl:
        clauses.append(
            "conversation_id NOT IN (SELECT conversation_id FROM conversation_parents)"
        )
    where_sql = " AND ".join(clauses)
    if cache_key and db_inode:
        with _schema_cache_lock:
            _schema_where_cache[cache_key] = (
                db_inode,
                schema_ver,
                now + _SCHEMA_CACHE_TTL_SEC,
                where_sql,
            )
    return where_sql


def _invalidate_schema_cache(db_path: Path) -> None:
    cache_key = str(db_path.resolve())
    with _schema_cache_lock:
        _schema_where_cache.pop(cache_key, None)


def _query_ro_with_retry(
    db_path: Path, query_builder: Any, params: tuple[Any, ...]
) -> list[sqlite3.Row]:
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            db_inode = db_path.stat().st_ino
        except OSError:
            return []
        con: sqlite3.Connection | None = None
        try:
            con = _open_ro_db(db_path)
            if callable(query_builder):
                query = query_builder(con, db_path, db_inode)
            else:
                query = query_builder
            return con.execute(query, params).fetchall()
        except sqlite3.OperationalError as exc:
            last_err = exc
            _invalidate_schema_cache(db_path)
            if attempt < 2:
                time.sleep(0.15 * (attempt + 1))
        finally:
            if con is not None:
                con.close()
    assert last_err is not None
    raise last_err


def _row_to_summary(row: sqlite3.Row) -> dict[str, Any]:
    status_raw = str(row["status"] or "")
    not_idle = bool(row["not_fully_idle"])
    has_waiting = bool(row["has_waiting_steps"])
    if has_waiting:
        run_state = "waiting"
    elif not_idle or "RUNNING" in status_raw:
        run_state = "running"
    elif "ERROR" in status_raw:
        run_state = "error"
    else:
        run_state = "idle"

    raw_preview = str(row["preview"] or "").strip()
    fallback_title = raw_preview.splitlines()[0].strip()[:80] if raw_preview else ""
    raw_title = str(row["title"] or "").strip() or fallback_title or "(未命名会话)"
    clean_title, _ = redact_text(raw_title, max_chars=255)
    raw_workspace = parse_workspace_uris(row["workspace_uris"])
    display_workspace, _ = redact_text(raw_workspace, max_chars=512)
    preview_clean, _ = redact_text(raw_preview, max_chars=280)

    return {
        "sessionId": str(row["conversation_id"]),
        "title": clean_title or "(未命名会话)",
        "workspace": display_workspace,
        "_localWorkspace": raw_workspace,
        "runState": run_state,
        "isPinned": bool(row["pinned"]),
        "stepCount": int(row["step_count"] or 0),
        "lastPreview": preview_clean,
        "sourceUpdatedAt": normalize_timestamp(row["last_modified_time"]),
    }


def list_active_sessions(
    limit: int = 15,
    db_path: Path = SUMMARIES_DB,
    extra_session_ids: set[str] | frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    """Read top active/recent top-level agy sessions from local SQLite (read-only).

    When ``extra_session_ids`` is supplied (e.g. sessions with mobile reminder opt-in),
    any still-existing top-level sessions in that set are retained even if they age past
    the top-N recency window, while enforcing ``len(result) <= MAX_SYNC_SESSIONS``.
    """
    safe_limit = max(1, min(int(limit), MAX_SYNC_SESSIONS))
    rows = _query_ro_with_retry(
        db_path,
        lambda con, p, ino: f"""
        SELECT conversation_id, title, preview, step_count, last_modified_time,
               workspace_uris, status, not_fully_idle, has_waiting_steps, pinned
        FROM conversation_summaries
        WHERE {_build_top_level_where_clause(con, p, ino)}
        ORDER BY (not_fully_idle = 1 OR has_waiting_steps = 1) DESC,
                 pinned DESC,
                 last_modified_time DESC
        LIMIT ?
        """,
        (safe_limit,),
    )
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for row in rows:
        sid = str(row["conversation_id"])
        if _SESSION_UUID_RE.fullmatch(sid) and sid not in seen_ids:
            seen_ids.add(sid)
            out.append(_row_to_summary(row))

    if extra_session_ids:
        missing_extras = sorted(
            sid
            for sid in extra_session_ids
            if isinstance(sid, str) and _SESSION_UUID_RE.fullmatch(sid) and sid not in seen_ids
        )[:MAX_SYNC_SESSIONS]
        if missing_extras:
            placeholders = ",".join("?" for _ in missing_extras)
            extra_rows = _query_ro_with_retry(
                db_path,
                lambda con, p, ino: f"""
                SELECT conversation_id, title, preview, step_count, last_modified_time,
                       workspace_uris, status, not_fully_idle, has_waiting_steps, pinned
                FROM conversation_summaries
                WHERE conversation_id IN ({placeholders})
                  AND {_build_top_level_where_clause(con, p, ino)}
                ORDER BY last_modified_time DESC
                """,
                tuple(missing_extras),
            )
            extra_summaries = [
                _row_to_summary(r)
                for r in extra_rows
                if _SESSION_UUID_RE.fullmatch(str(r["conversation_id"]))
            ]
            if extra_summaries:
                # Guarantee total <= MAX_SYNC_SESSIONS without dropping opted-in or active rows
                overflow = len(out) + len(extra_summaries) - MAX_SYNC_SESSIONS
                if overflow > 0:
                    protected = set(extra_session_ids)
                    trimmed: list[dict[str, Any]] = []
                    for item in reversed(out):
                        if (
                            overflow > 0
                            and item["sessionId"] not in protected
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
    session_id: str, db_path: Path = SUMMARIES_DB
) -> dict[str, Any] | None:
    validate_session_id(session_id)
    rows = _query_ro_with_retry(
        db_path,
        lambda con, p, ino: f"""
        SELECT conversation_id, title, preview, step_count, last_modified_time,
               workspace_uris, status, not_fully_idle, has_waiting_steps, pinned
        FROM conversation_summaries
        WHERE conversation_id = ? AND {_build_top_level_where_clause(con, p, ino)}
        LIMIT 1
        """,
        (session_id,),
    )
    if not rows:
        return None
    return _row_to_summary(rows[0])


def transcript_path_for(session_id: str, brain_dir: Path = BRAIN_DIR) -> Path:
    """Resolve transcript.jsonl path safely within brain_dir, rejecting traversal and symlinks."""
    sid = validate_session_id(session_id)
    root = brain_dir.resolve()
    rel_parts = (sid, ".system_generated", "logs", "transcript.jsonl")
    cur = root
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Symlink component rejected in transcript path: {cur}")
    resolved = cur.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError(f"Transcript path escaped brain_dir: {resolved}")
    return resolved


def read_pending_ask_question(
    session_id: str, brain_dir: Path = BRAIN_DIR, max_tail_bytes: int = 131072
) -> list[dict[str, Any]] | None:
    """Return structured ask_question definitions if the latest unanswered tool call is ask_question."""
    try:
        path = transcript_path_for(session_id, brain_dir=brain_dir)
        with _open_ro_regular(path) as (f, st):
            start = max(0, st.st_size - max_tail_bytes)
            f.seek(start)
            raw = f.read()
    except (OSError, ValueError):
        return None

    last_nl = raw.rfind(b"\n")
    if last_nl == -1:
        return None
    lines = raw[: last_nl + 1].decode("utf-8", errors="replace").splitlines()
    if start > 0 and lines:
        lines = lines[1:]

    completed_generic_steps: set[int] = set()
    completed_generic_anon = 0
    for raw_line in reversed(lines):
        line = raw_line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        source = str(entry.get("source") or "")
        etype = str(entry.get("type") or "")
        status = str(entry.get("status") or "").upper()

        # Count distinct completed GENERIC tool results (a sibling tool may complete before ask_question)
        if source == "MODEL" and etype == "GENERIC":
            if status in ("DONE", "ERROR", "CANCELED"):
                s_idx = entry.get("step_index")
                if isinstance(s_idx, int) and s_idx >= 0:
                    completed_generic_steps.add(s_idx)
                else:
                    completed_generic_anon += 1
            continue
        if source == "USER_EXPLICIT" and etype == "USER_INPUT":
            return None
        if source == "MODEL" and etype == "PLANNER_RESPONSE":
            tcs = entry.get("tool_calls")
            if not isinstance(tcs, list):
                return None
            completed_generics = len(completed_generic_steps) + completed_generic_anon
            tc_pos = 0
            for tc in tcs:
                if not isinstance(tc, dict):
                    continue
                if tc.get("name") == "ask_question":
                    if completed_generics > tc_pos:
                        return None
                    args = tc.get("args")
                    if not isinstance(args, dict):
                        return None
                    raw_qs = args.get("questions")
                    if isinstance(raw_qs, str):
                        try:
                            raw_qs = json.loads(raw_qs)
                        except json.JSONDecodeError:
                            return None
                    if not isinstance(raw_qs, list):
                        return None
                    normalized: list[dict[str, Any]] = []
                    for q in raw_qs[:10]:
                        if not isinstance(q, dict):
                            continue
                        q_text = str(q.get("question") or "").strip()
                        raw_opts = q.get("options")
                        opts = (
                            [str(o).strip() for o in raw_opts if str(o).strip()]
                            if isinstance(raw_opts, list)
                            else []
                        )
                        if q_text and opts:
                            normalized.append(
                                {
                                    "question": q_text,
                                    "options": opts,
                                    "is_multi_select": bool(q.get("is_multi_select")),
                                }
                            )
                    return normalized or None
                tc_pos += 1
            return None
    return None


def parse_transcript_lines(
    session_id: str,
    lines: list[str],
    carry_assistant: dict[str, Any] | None = None,
    carry_tool_cursor: int = 0,
    tail_limit: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, int, int]:
    """
    Parse raw JSONL lines into compact bridge messages.
    Returns (messages, latest_assistant_with_tools, tool_cursor, max_raw_step_index).

    When ``tail_limit`` is set (and ``carry_assistant`` is None), performs a fast
    pre-pass to determine the exact starting entry for the final ``tail_limit``
    messages (plus any active trailing ``last_assistant``), skipping expensive regex
    redaction on historical entries that would be immediately discarded.
    """
    parsed_entries: list[dict[str, Any]] = []
    max_raw_step = -1

    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        step_index = entry.get("step_index")
        if not isinstance(step_index, int) or step_index < 0:
            continue
        if step_index > max_raw_step:
            max_raw_step = step_index
        parsed_entries.append(entry)

    start_pos = 0
    if tail_limit is not None and tail_limit > 0 and carry_assistant is None and parsed_entries:
        first_pos_by_step: dict[int, int] = {}
        step_seq: list[int] = []
        last_assistant_pos: int | None = None

        for i, entry in enumerate(parsed_entries):
            source = str(entry.get("source") or "")
            etype = str(entry.get("type") or "")
            step_index = int(entry["step_index"])

            if source == "USER_EXPLICIT" and etype == "USER_INPUT":
                if step_index not in first_pos_by_step:
                    first_pos_by_step[step_index] = i
                    step_seq.append(step_index)
                last_assistant_pos = None
            elif source == "MODEL" and etype == "PLANNER_RESPONSE":
                raw_tc = entry.get("tool_calls")
                has_tools = isinstance(raw_tc, list) and any(
                    isinstance(tc, dict) for tc in raw_tc[:50]
                )
                has_text = bool(str(entry.get("content") or "").strip())
                if not has_text and not has_tools:
                    continue
                if step_index not in first_pos_by_step:
                    first_pos_by_step[step_index] = i
                    step_seq.append(step_index)
                last_assistant_pos = i if has_tools else None
            elif source == "SYSTEM" and etype == "ERROR_MESSAGE":
                if str(entry.get("content") or "").strip():
                    if step_index not in first_pos_by_step:
                        first_pos_by_step[step_index] = i
                        step_seq.append(step_index)

        if not step_seq:
            return [], None, 0, max_raw_step

        keep_steps = step_seq[-tail_limit:]
        start_pos = min(first_pos_by_step[s] for s in keep_steps)
        if last_assistant_pos is not None and last_assistant_pos < start_pos:
            start_pos = last_assistant_pos

    by_step: dict[int, dict[str, Any]] = {}
    step_order: list[int] = []

    last_assistant = copy.deepcopy(carry_assistant) if carry_assistant else None
    tool_cursor = carry_tool_cursor if carry_assistant else 0

    def upsert_msg(msg: dict[str, Any]) -> None:
        idx = int(msg["stepIndex"])
        if idx not in by_step:
            step_order.append(idx)
        by_step[idx] = msg

    for entry in parsed_entries[start_pos:]:
        step_index = int(entry["step_index"])
        source = str(entry.get("source") or "")
        etype = str(entry.get("type") or "")
        raw_status = str(entry.get("status") or "DONE").upper()
        created_at = normalize_timestamp(entry.get("created_at"))
        raw_content = str(entry.get("content") or "")

        if source == "USER_EXPLICIT" and etype == "USER_INPUT":
            user_text = extract_user_text(raw_content)
            clean_text, truncated = redact_text(user_text, max_chars=MAX_CONTENT_CHARS)
            last_assistant = None
            tool_cursor = 0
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

        if source == "MODEL" and etype == "PLANNER_RESPONSE":
            tool_calls_raw = entry.get("tool_calls")
            tools: list[dict[str, Any]] = []
            initial_tool_status = "running" if raw_status == "RUNNING" else "done"
            if isinstance(tool_calls_raw, list):
                for tc in tool_calls_raw[:50]:
                    if isinstance(tc, dict):
                        tools.append(summarize_tool_call(tc, initial_status=initial_tool_status))

            clean_text, truncated = redact_text(raw_content.strip(), max_chars=MAX_CONTENT_CHARS)
            if not clean_text and not tools:
                continue

            status_map = {
                "DONE": "done",
                "RUNNING": "streaming",
                "CANCELED": "canceled",
                "ERROR": "error",
            }
            msg_obj = {
                "sessionId": session_id,
                "stepIndex": step_index,
                "role": "assistant",
                "status": status_map.get(raw_status, "done"),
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
            else:
                last_assistant = None
                tool_cursor = 0
            continue

        if source == "MODEL" and etype == "GENERIC":
            if last_assistant and last_assistant["tools"]:
                tools_list = last_assistant["tools"]
                target_idx = min(tool_cursor, len(tools_list) - 1)
                tool = tools_list[target_idx]
                preview_clean, _ = redact_text(
                    raw_content.strip(), max_chars=MAX_TOOL_OUTPUT_CHARS
                )
                if preview_clean:
                    tool["outputPreview"] = preview_clean
                if raw_status == "ERROR":
                    tool["status"] = "error"
                elif raw_status == "RUNNING":
                    tool["status"] = "running"
                elif raw_status == "CANCELED":
                    tool["status"] = "canceled"
                else:
                    tool["status"] = "done"

                # Advance cursor only when this tool call finishes (avoid shifting on RUNNING -> DONE update)
                if raw_status != "RUNNING" and tool_cursor < len(tools_list) - 1:
                    tool_cursor += 1

                # Re-emit updated assistant message even when GENERIC arrived in a later incremental chunk
                upsert_msg(copy.deepcopy(last_assistant))
            continue

        if source == "SYSTEM" and etype == "ERROR_MESSAGE":
            clean_err, truncated = redact_text(raw_content.strip(), max_chars=4000)
            if clean_err:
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

    ordered = [by_step[idx] for idx in step_order]
    if tail_limit is not None and tail_limit > 0:
        ordered = ordered[-tail_limit:]
    return ordered, last_assistant, tool_cursor, max_raw_step


def read_recent_messages(
    session_id: str,
    limit: int = 35,
    max_tail_bytes: int = MAX_TAIL_READ_BYTES,
    brain_dir: Path = BRAIN_DIR,
) -> tuple[list[dict[str, Any]], TranscriptTailState, int]:
    """Read tail of transcript.jsonl aligned to newline and return (last N messages, tail_state, max_raw_step)."""
    safe_limit = max(1, min(int(limit), 60))
    path = transcript_path_for(session_id, brain_dir=brain_dir)
    try:
        with _open_ro_regular(path) as (f, st):
            size = st.st_size
            start = max(0, size - max_tail_bytes)
            f.seek(start)
            raw_bytes = f.read()
    except (FileNotFoundError, OSError, ValueError):
        return [], TranscriptTailState(), -1

    # Align consumed offset strictly to the last complete newline so half-written lines wait for next tick
    last_nl = raw_bytes.rfind(b"\n")
    if last_nl == -1:
        return [], TranscriptTailState(inode=st.st_ino, offset=start), -1

    complete_bytes = raw_bytes[: last_nl + 1]
    consumed_offset = start + len(complete_bytes)
    lines = complete_bytes.decode("utf-8", errors="replace").splitlines()
    if start > 0 and lines:
        lines = lines[1:]

    parsed, last_assistant, tool_cursor, max_raw_step = parse_transcript_lines(
        session_id,
        lines,
        tail_limit=safe_limit,
    )
    tail_state = TranscriptTailState(
        inode=st.st_ino,
        offset=consumed_offset,
        last_assistant_msg=last_assistant,
        last_assistant_tool_cursor=tool_cursor,
    )
    return parsed, tail_state, max_raw_step


def read_incremental_messages(
    session_id: str,
    state: TranscriptTailState,
    brain_dir: Path = BRAIN_DIR,
) -> tuple[list[dict[str, Any]], TranscriptTailState, int]:
    """Read newly appended lines safely; detects file truncation/compaction or atomic replacement."""
    path = transcript_path_for(session_id, brain_dir=brain_dir)
    need_reset = False
    try:
        with _open_ro_regular(path) as (f, st):
            size = st.st_size

            # Detect file compaction/truncation or atomic rename replacement
            if (state.inode and st.st_ino != state.inode) or size < state.offset:
                need_reset = True
            elif size == state.offset:
                return [], state, -1
            else:
                read_start = state.offset
                if size - read_start > MAX_INCREMENTAL_READ_BYTES:
                    read_start = size - MAX_INCREMENTAL_READ_BYTES
                f.seek(read_start)
                raw_bytes = f.read(MAX_INCREMENTAL_READ_BYTES)
    except (FileNotFoundError, OSError, ValueError):
        return [], TranscriptTailState(), -1

    if need_reset:
        return read_recent_messages(
            session_id,
            limit=35,
            brain_dir=brain_dir,
        )

    last_nl = raw_bytes.rfind(b"\n")
    if last_nl == -1:
        return [], state, -1

    complete_bytes = raw_bytes[: last_nl + 1]
    consumed_offset = read_start + len(complete_bytes)
    lines = complete_bytes.decode("utf-8", errors="replace").splitlines()
    if read_start > state.offset and lines:
        lines = lines[1:]

    carry_msg = state.last_assistant_msg if read_start == state.offset else None
    carry_cursor = state.last_assistant_tool_cursor if read_start == state.offset else 0

    parsed, last_assistant, tool_cursor, max_raw_step = parse_transcript_lines(
        session_id,
        lines,
        carry_assistant=carry_msg,
        carry_tool_cursor=carry_cursor,
    )
    new_state = TranscriptTailState(
        inode=st.st_ino,
        offset=consumed_offset,
        last_assistant_msg=last_assistant,
        last_assistant_tool_cursor=tool_cursor,
    )
    return parsed, new_state, max_raw_step
