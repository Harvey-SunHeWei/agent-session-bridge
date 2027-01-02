"""Read-only local Claude Code session discovery, live-lock detection, and JSONL parser."""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import stat
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.models import TranscriptTailState, validate_native_session_id
from core.redactor import (
    MAX_CONTENT_CHARS,
    MAX_TOOL_OUTPUT_CHARS,
    MAX_TOOL_SUMMARY_CHARS,
    redact_text,
)

logger = logging.getLogger("bridge.claude.store")

CLAUDE_DIR = Path.home() / ".claude"
PROJECTS_DIR = CLAUDE_DIR / "projects"
SESSIONS_DIR = CLAUDE_DIR / "sessions"

MAX_SYNC_SESSIONS = 50
MAX_TAIL_READ_BYTES = 2 * 1024 * 1024
MAX_INCREMENTAL_READ_BYTES = 2 * 1024 * 1024
MAX_SUMMARY_SCAN_BYTES = 8 * 1024 * 1024
MAX_SESSION_REG_BYTES = 16384
MAX_SUMMARY_CACHE_ENTRIES = 256

_CLAUDE_COMM_NAMES = frozenset({"claude", "claude.exe"})
_NODE_COMM_NAMES = frozenset({"node", "nodejs", "bun"})
_SESSION_FLAG_NAMES = frozenset({"--resume", "-r", "--session-id"})
_SESSION_EQ_PREFIXES = ("--resume=", "-r=", "--session-id=")
_FD_SESSION_RE = re.compile(
    r"/([A-Za-z0-9][A-Za-z0-9._-]{3,111})\.(?:jsonl(?:\.lock)?|lock)$"
)
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]{0,32}[ -/]{0,4}[@-~]")
_TASK_STATUS_ZH: dict[str, str] = {
    "completed": "已完成",
    "failed": "执行失败",
    "error": "执行失败",
    "killed": "已中止",
    "canceled": "已取消",
    "cancelled": "已取消",
    "timed_out": "已超时",
    "timeout": "已超时",
}
_AUTH_STUB_REPLIES = frozenset(
    {
        "not logged in · please run /login",
        "invalid api key · please run /login",
    }
)


def _split_jsonl_lines(raw_text: str) -> list[str]:
    """Split JSONL strictly on '\\n' (matching byte newline counts; never splits on \\u2028/\\u2029)."""
    if not raw_text:
        return []
    body = raw_text[:-1] if raw_text.endswith("\n") else raw_text
    return [ln.rstrip("\r") for ln in body.split("\n")]


def _extract_xml_tag(text: str, tag: str) -> str:
    """Linear-time substring XML tag extractor (ReDoS-free)."""
    open_tok = f"<{tag}>"
    close_tok = f"</{tag}>"
    start = text.find(open_tok)
    if start == -1:
        return ""
    val_start = start + len(open_tok)
    end = text.find(close_tok, val_start)
    if end == -1:
        return ""
    return text[val_start:end].strip()


def _format_one_task_notification(block: str) -> str:
    summary = _extract_xml_tag(block, "summary")
    status_raw = _extract_xml_tag(block, "status").lower()[:32]
    task_id = _extract_xml_tag(block, "task-id")[:64]
    status_zh = _TASK_STATUS_ZH.get(status_raw, status_raw)
    if summary:
        prefix = f"后台任务{status_zh}" if status_zh else "后台任务通知"
        return f"{prefix}：{summary}"
    if task_id:
        prefix = f"后台任务{status_zh}" if status_zh else "后台任务通知"
        return f"{prefix} ({task_id})"
    return "后台任务状态已更新"


def _parse_full_task_notifications(stripped: str) -> list[str] | None:
    """Parse one or more complete <task-notification>...</task-notification> envelopes with no trailing text."""
    open_tok = "<task-notification>"
    close_tok = "</task-notification>"
    pos = 0
    n = len(stripped)
    formatted: list[str] = []
    while pos < n:
        while pos < n and stripped[pos].isspace():
            pos += 1
        if pos >= n:
            break
        if not stripped.startswith(open_tok, pos):
            return None
        val_start = pos + len(open_tok)
        end = stripped.find(close_tok, val_start)
        if end == -1:
            return None
        formatted.append(_format_one_task_notification(stripped[val_start:end]))
        pos = end + len(close_tok)
    return formatted if formatted else None


def _parse_command_envelope(stripped: str) -> dict[str, str] | None:
    """Single-pass O(N) cursor parser for <command-name/message/args> envelopes.

    Allows only whitespace between recognized tags, rejects duplicate tags, and fails closed
    on any trailing/unrecognized text (zero string re-concatenation, zero splicing).
    """
    allowed_tags = ("command-name", "command-message", "command-args")
    pos = 0
    n = len(stripped)
    values: dict[str, str] = {}
    while pos < n:
        while pos < n and stripped[pos].isspace():
            pos += 1
        if pos >= n:
            break
        matched_tag: str | None = None
        for tag in allowed_tags:
            open_tok = f"<{tag}>"
            if stripped.startswith(open_tok, pos):
                matched_tag = tag
                break
        if matched_tag is None or matched_tag in values:
            return None
        val_start = pos + len(matched_tag) + 2
        close_tok = f"</{matched_tag}>"
        end = stripped.find(close_tok, val_start)
        if end == -1:
            return None
        values[matched_tag] = stripped[val_start:end].strip()
        pos = end + len(close_tok)
    return values if values else None


def _classify_claude_user_text(
    entry: dict[str, Any], raw_text: str
) -> tuple[str, str] | None:
    """Normalize Claude internal XML user entries into clean `(role, text)` or `None`.

    Enforces strict full-envelope matching so real user prompt text trailing a spoofed/pasted XML
    snippet is never silently dropped or promoted to role='system'.
    """
    stripped = raw_text.strip()
    if not stripped:
        return None

    origin = entry.get("origin")
    origin_kind = str(origin.get("kind") or "") if isinstance(origin, dict) else ""
    has_task_origin = origin_kind == "task-notification"

    if has_task_origin or stripped.startswith("<task-notification>"):
        blocks = _parse_full_task_notifications(stripped)
        if blocks is not None:
            return "system", "\n".join(blocks)
        if has_task_origin:
            # Genuine Claude-origin notification with truncated/unclosed XML
            return "system", _format_one_task_notification(stripped)
        return "user", raw_text

    if stripped.startswith(("<command-name>", "<command-message>")):
        cmd_fields = _parse_command_envelope(stripped)
        if cmd_fields is not None:
            cmd_name = cmd_fields.get("command-name", "")
            cmd_msg = cmd_fields.get("command-message", "")
            cmd_args = cmd_fields.get("command-args", "")
            label = cmd_name or (
                f"/{cmd_msg}" if cmd_msg and not cmd_msg.startswith("/") else cmd_msg
            )
            if label:
                return "user", f"{label} {cmd_args}".strip() if cmd_args else label
            return None
        return "user", raw_text

    if stripped.startswith("<local-command-stdout>") and stripped.endswith("</local-command-stdout>"):
        open_len = len("<local-command-stdout>")
        close_pos = stripped.find("</local-command-stdout>", open_len)
        if close_pos == len(stripped) - len("</local-command-stdout>"):
            inner = stripped[open_len:close_pos].strip()
            cleaned = _ANSI_CSI_RE.sub("", inner)
            lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
            if not lines:
                return None
            return "system", "\n".join(lines)
        return "user", raw_text

    return "user", raw_text


def _is_internal_plugin_project(proj_dir_name: str = "", raw_cwd: str = "") -> bool:
    """Return True if a Claude project dir or cwd belongs to background plugin observers."""
    name_low = proj_dir_name.lower()
    if (
        "--claude-mem-" in name_low
        or name_low.endswith("--claude-mem")
        or "--claude-plugins-" in name_low
        or name_low.endswith("--claude-plugins")
    ):
        return True
    cwd_norm = raw_cwd.replace("\\", "/").lower()
    if (
        "/.claude-mem/" in cwd_norm
        or cwd_norm.endswith("/.claude-mem")
        or "/.claude/plugins/" in cwd_norm
        or cwd_norm.endswith("/.claude/plugins")
    ):
        return True
    return False

_summary_cache_lock = threading.Lock()
# key: (resolved_path_str, inode, size, mtime_ns, allow_auth_stub) -> parsed raw summary dict or None
_summary_cache: dict[tuple[str, int, int, int, bool], dict[str, Any] | None] = {}


def validate_session_id(native_id: str) -> str:
    """Validate safe Claude session id, rejecting traversal, slashes, and invalid chars."""
    return validate_native_session_id(native_id)


def normalize_timestamp(raw: Any, fallback_mtime: float | None = None) -> str:
    """Normalize ISO-8601 string or epoch timestamp to clean ISO-8601 UTC (`...Z`)."""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
        ts = float(raw) / 1000.0 if float(raw) > 1e12 else float(raw)
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        except (OSError, OverflowError, ValueError):
            pass
    if isinstance(raw, str) and raw.strip():
        text = raw.strip()
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        except ValueError:
            pass
    if fallback_mtime is not None:
        try:
            return (
                datetime.fromtimestamp(fallback_mtime, tz=timezone.utc)
                .isoformat()
                .replace("+00:00", "Z")
            )
        except (OSError, OverflowError, ValueError):
            pass
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _open_regular_nofollow(path: Path) -> tuple[int, os.stat_result]:
    """Open a regular file without following symlinks and without blocking on FIFOs."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(str(path), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Not a regular file: {path}")
        return fd, st
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _ensure_safe_projects_root(projects_dir: Path) -> Path | None:
    """Return resolved projects_dir if it exists as a non-symlink directory, else None."""
    if not projects_dir.exists():
        return None
    if projects_dir.is_symlink():
        raise ValueError(f"Symlink projects_dir rejected: {projects_dir}")
    if not projects_dir.is_dir():
        return None
    return projects_dir.resolve()


def resolve_session_path(
    native_id: str, projects_dir: Path = PROJECTS_DIR
) -> Path | None:
    """Locate `<projects_dir>/<encoded-cwd>/<native_id>.jsonl`, rejecting traversal and symlinks."""
    sid = validate_session_id(native_id)
    root = _ensure_safe_projects_root(projects_dir)
    if root is None:
        return None

    target_name = f"{sid}.jsonl"
    best_path: Path | None = None
    best_mtime = -1.0
    symlink_violation: Path | None = None

    try:
        proj_entries = list(os.scandir(root))
    except OSError:
        return None

    for proj_entry in proj_entries:
        proj_path = Path(proj_entry.path)
        if proj_entry.is_symlink():
            # Reject if attacker placed target session inside a symlinked project directory
            try:
                if (proj_path / target_name).exists():
                    symlink_violation = proj_path
            except OSError:
                pass
            continue
        if not proj_entry.is_dir(follow_symlinks=False):
            continue

        candidate = proj_path / target_name
        if candidate.is_symlink():
            symlink_violation = candidate
            continue
        if not candidate.exists():
            continue

        resolved = candidate.resolve()
        if not resolved.is_relative_to(root):
            raise ValueError(f"Session path escaped projects_dir: {resolved}")
        try:
            st = candidate.stat(follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if st.st_mtime >= best_mtime:
            best_mtime = st.st_mtime
            best_path = resolved

    if best_path is None and symlink_violation is not None:
        raise ValueError(f"Symlink component rejected in Claude session path: {symlink_violation}")
    return best_path


def _is_zombie_proc(proc_dir: Path) -> bool:
    try:
        status_txt = (proc_dir / "status").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    for line in status_txt.splitlines():
        if line.startswith("State:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "Z":
                return True
            break
    return False


def _read_proc_comm_and_argv(proc_dir: Path) -> tuple[str, list[str]]:
    comm = ""
    try:
        comm = (proc_dir / "comm").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        pass
    argv: list[str] = []
    try:
        raw_cmd = (proc_dir / "cmdline").read_bytes()
        if raw_cmd:
            argv = [
                part.decode("utf-8", errors="replace")
                for part in raw_cmd.split(b"\x00")
                if part
            ]
    except OSError:
        pass
    return comm, argv


def _is_claude_process_identity(comm: str, argv: list[str]) -> bool:
    """Return True if process comm/cmdline represents Claude Code (native or node/bun build)."""
    comm_low = comm.lower()
    if comm_low in _CLAUDE_COMM_NAMES:
        return True
    exe_base = os.path.basename(argv[0]).lower() if argv else ""
    if exe_base in _CLAUDE_COMM_NAMES:
        return True
    if comm_low in _NODE_COMM_NAMES or exe_base in _NODE_COMM_NAMES:
        for arg in argv[1:6]:
            low = arg.lower()
            base = os.path.basename(low)
            if (
                base in ("claude", "claude.js", "claude.mjs", "claude.cjs")
                or "claude-code" in low
                or "/claude/" in low
                or low.endswith("/claude")
            ):
                return True
    return False


def _pid_is_live_claude(
    pid: int,
    proc_root: Path = Path("/proc"),
    exclude_pids: set[int] | frozenset[int] | None = None,
) -> tuple[bool, list[str]]:
    """Verify PID is a live non-zombie Claude Code process owned by the current user."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
        return False, []
    if pid == os.getpid():
        return False, []
    if exclude_pids and pid in exclude_pids:
        return False, []

    is_real_proc = proc_root == Path("/proc")
    proc_dir = proc_root / str(pid)

    if is_real_proc:
        try:
            os.kill(pid, 0)
        except OSError:
            return False, []
        try:
            if proc_dir.stat().st_uid != os.getuid():
                return False, []
        except OSError:
            return False, []
    else:
        if not proc_dir.is_dir():
            return False, []

    if _is_zombie_proc(proc_dir):
        return False, []

    comm, argv = _read_proc_comm_and_argv(proc_dir)
    if not _is_claude_process_identity(comm, argv):
        return False, []
    return True, argv


def _extract_session_ids_from_argv(argv: list[str]) -> set[str]:
    """Extract explicit `--resume`/`-r`/`--session-id` session IDs from process argv."""
    found: set[str] = set()
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            break
        if tok in _SESSION_FLAG_NAMES:
            if i + 1 < len(argv):
                cand = argv[i + 1].strip()
                if cand and not cand.startswith("-"):
                    try:
                        found.add(validate_session_id(cand))
                    except ValueError:
                        pass
                i += 2
                continue
        else:
            for prefix in _SESSION_EQ_PREFIXES:
                if tok.startswith(prefix):
                    cand = tok[len(prefix) :].strip()
                    if cand:
                        try:
                            found.add(validate_session_id(cand))
                        except ValueError:
                            pass
                    break
        i += 1
    return found


def _extract_session_ids_from_fds(proc_dir: Path) -> set[str]:
    """Inspect `/proc/<pid>/fd/*` of a confirmed Claude process for open session/lock files."""
    found: set[str] = set()
    fd_dir = proc_dir / "fd"
    try:
        with os.scandir(fd_dir) as it:
            for entry in it:
                try:
                    target = os.readlink(entry.path)
                except OSError:
                    continue
                m = _FD_SESSION_RE.search(target)
                if m:
                    try:
                        found.add(validate_session_id(m.group(1)))
                    except ValueError:
                        continue
    except OSError:
        pass
    return found


def detect_active_claude_sessions(
    sessions_dir: Path = SESSIONS_DIR,
    proc_root: Path = Path("/proc"),
    exclude_pids: set[int] | frozenset[int] | None = None,
) -> dict[str, int]:
    """Return mapping `{native_id: pid}` for live Claude Code processes via sessions dir & /proc."""
    active: dict[str, int] = {}

    # 1. Inspect ~/.claude/sessions/*.json (Claude Code v2.1+ live session registry)
    if sessions_dir.exists() and not sessions_dir.is_symlink() and sessions_dir.is_dir():
        check_uid = sessions_dir == SESSIONS_DIR
        try:
            entries = list(os.scandir(sessions_dir))
        except OSError:
            entries = []
        for entry in entries:
            if not entry.name.endswith(".json") or entry.is_symlink():
                continue
            fpath = Path(entry.path)
            fd: int | None = None
            try:
                fd, st = _open_regular_nofollow(fpath)
                if check_uid and st.st_uid != os.getuid():
                    continue
                with os.fdopen(fd, "rb") as fh:
                    fd = None
                    raw = fh.read(MAX_SESSION_REG_BYTES)
                data = json.loads(raw.decode("utf-8", errors="replace"))
            except (OSError, ValueError, json.JSONDecodeError):
                continue
            finally:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

            if not isinstance(data, dict):
                continue
            raw_sid = data.get("sessionId") or data.get("session_id")
            if not isinstance(raw_sid, str) or not raw_sid.strip():
                continue
            try:
                sid = validate_session_id(raw_sid)
            except ValueError:
                continue

            raw_pid = data.get("pid")
            if isinstance(raw_pid, bool) or not isinstance(raw_pid, int):
                stem = fpath.stem
                raw_pid = int(stem) if stem.isdigit() else -1
            is_live, _ = _pid_is_live_claude(
                raw_pid, proc_root=proc_root, exclude_pids=exclude_pids
            )
            if is_live:
                active.setdefault(sid, raw_pid)

    # 2. Scan /proc/<pid> (pre-filtered by comm/cmdline identity) for cmdline & open fd locks
    my_pid = os.getpid()
    is_real_proc = proc_root == Path("/proc")
    my_uid = os.getuid()
    try:
        proc_entries = list(os.scandir(proc_root))
    except OSError:
        proc_entries = []

    for entry in proc_entries:
        name = entry.name
        if not name.isdigit():
            continue
        pid = int(name)
        if pid <= 1 or pid == my_pid or (exclude_pids and pid in exclude_pids):
            continue

        proc_dir = Path(entry.path)
        if is_real_proc:
            try:
                if proc_dir.stat().st_uid != my_uid:
                    continue
            except OSError:
                continue

        # Fast pre-filter on comm before reading cmdline/fd
        try:
            comm = (proc_dir / "comm").read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        comm_low = comm.lower()
        if comm_low not in _CLAUDE_COMM_NAMES and comm_low not in _NODE_COMM_NAMES:
            continue

        if _is_zombie_proc(proc_dir):
            continue

        _, argv = _read_proc_comm_and_argv(proc_dir)
        if not _is_claude_process_identity(comm, argv):
            continue

        if is_real_proc:
            try:
                os.kill(pid, 0)
            except OSError:
                continue

        for sid in _extract_session_ids_from_argv(argv):
            active.setdefault(sid, pid)
        for sid in _extract_session_ids_from_fds(proc_dir):
            active.setdefault(sid, pid)

    return active


def find_active_claude_pid(
    native_id: str,
    sessions_dir: Path = SESSIONS_DIR,
    proc_root: Path = Path("/proc"),
    exclude_pids: set[int] | frozenset[int] | None = None,
) -> int | None:
    """Return PID of a live Claude process currently using `native_id`, or None."""
    sid = validate_session_id(native_id)
    active = detect_active_claude_sessions(
        sessions_dir=sessions_dir,
        proc_root=proc_root,
        exclude_pids=exclude_pids,
    )
    return active.get(sid)


def summarize_tool_use(block: dict[str, Any], initial_status: str = "running") -> dict[str, Any]:
    """Convert a Claude `tool_use` content block into a redacted bridge tool item."""
    name = str(block.get("name") or "tool")[:64]
    inp = block.get("input") if isinstance(block.get("input"), dict) else {}
    summary = ""

    lname = name.lower()
    if lname in ("bash", "shell", "run_command"):
        summary = str(inp.get("description") or inp.get("command") or "")
    elif lname in ("read", "edit", "write", "multiedit", "notebookedit"):
        raw_path = str(
            inp.get("file_path") or inp.get("path") or inp.get("notebook_path") or ""
        )
        summary = os.path.basename(raw_path) if raw_path else ""
    elif lname == "glob":
        summary = str(inp.get("pattern") or "")
    elif lname == "grep":
        pat = str(inp.get("pattern") or "")
        path_val = str(inp.get("path") or "")
        summary = f"{pat} ({os.path.basename(path_val)})" if pat and path_val else pat
    elif lname == "webfetch":
        summary = str(inp.get("url") or "")
    elif lname == "websearch":
        summary = str(inp.get("query") or "")
    elif lname in ("task", "agent"):
        summary = str(inp.get("description") or inp.get("subagent_type") or "")
    elif lname == "todowrite":
        todos = inp.get("todos")
        if isinstance(todos, list):
            done_cnt = sum(
                1 for t in todos if isinstance(t, dict) and t.get("status") == "completed"
            )
            in_prog = [
                str(t.get("content") or "")
                for t in todos
                if isinstance(t, dict) and t.get("status") == "in_progress"
            ]
            summary = f"进度 {done_cnt}/{len(todos)}" + (
                f" · {in_prog[0]}" if in_prog and in_prog[0] else ""
            )
    elif inp:
        first_key = next(iter(inp.keys()))
        first_val = inp[first_key]
        if isinstance(first_val, (dict, list)):
            summary = f"{first_key}={json.dumps(first_val, ensure_ascii=False)[:80]}"
        else:
            summary = f"{first_key}={str(first_val)[:80]}"

    clean_summary, _ = redact_text(summary.strip(), max_chars=MAX_TOOL_SUMMARY_CHARS)
    item: dict[str, Any] = {"name": name, "status": initial_status}
    if clean_summary:
        item["summary"] = clean_summary
    return item


def _extract_tool_result_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str) and item.strip():
                parts.append(item.strip())
            elif isinstance(item, dict):
                if item.get("type") == "text":
                    txt = str(item.get("text") or "").strip()
                    if txt:
                        parts.append(txt)
                elif "content" in item and isinstance(item["content"], str):
                    txt = item["content"].strip()
                    if txt:
                        parts.append(txt)
        return "\n".join(parts).strip()
    if content is not None:
        return str(content).strip()
    return ""


def _extract_user_blocks(entry: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """Return `(plain_user_text, tool_result_blocks)` from a `type == 'user'` entry."""
    msg = entry.get("message")
    content = msg.get("content") if isinstance(msg, dict) else entry.get("content")

    if isinstance(content, str):
        return content.strip(), []

    if isinstance(content, list):
        text_parts: list[str] = []
        tool_results: list[dict[str, Any]] = []
        for block in content:
            if isinstance(block, str):
                if block.strip():
                    text_parts.append(block.strip())
                continue
            if not isinstance(block, dict):
                continue
            btype = str(block.get("type") or "")
            if btype == "tool_result":
                tool_results.append(block)
            elif btype == "text":
                txt = str(block.get("text") or "").strip()
                if txt:
                    text_parts.append(txt)
        return "\n\n".join(text_parts).strip(), tool_results

    return "", []


def _extract_assistant_blocks(
    entry: dict[str, Any],
) -> tuple[str, str, list[dict[str, Any]]]:
    """Return `(message_id, text_content, tool_use_blocks)` from a `type == 'assistant'` entry."""
    msg = entry.get("message")
    msg_id = str(msg.get("id") or "") if isinstance(msg, dict) else ""
    content = msg.get("content") if isinstance(msg, dict) else entry.get("content")

    if isinstance(content, str):
        return msg_id, content.strip(), []

    if isinstance(content, list):
        text_parts: list[str] = []
        tool_uses: list[dict[str, Any]] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = str(block.get("type") or "")
            if btype == "text":
                txt = str(block.get("text") or "").strip()
                if txt:
                    text_parts.append(txt)
            elif btype == "tool_use":
                tool_uses.append(block)
            # Pure thinking / redacted_thinking blocks are intentionally ignored
        return msg_id, "\n\n".join(text_parts).strip(), tool_uses

    return msg_id, "", []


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


def parse_claude_lines(
    native_id: str,
    lines: list[str],
    carry_assistant: dict[str, Any] | None = None,
    carry_tool_cursor: int = 0,
    carry_last_step_index: int = -1,
    carry_assistant_msg_id: str = "",
    carry_assistant_tool_ids: list[str] | None = None,
    tail_limit: int | None = None,
    fallback_mtime: float | None = None,
    base_line_index: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, int, int, str, list[str]]:
    """
    Parse Claude Code JSONL lines into normalized bridge messages.

    Returns:
        `(messages, last_assistant, tool_cursor, max_step_index, last_asst_msg_id, last_asst_tool_ids)`

    When `base_line_index` is provided (for >2MB tailed transcripts), each new message uses its
    file-absolute 0-based JSONL line index as `stepIndex` so growing files never shift indices.
    """
    parsed_entries: list[tuple[int, dict[str, Any]]] = []
    for raw_idx, raw_line in enumerate(lines):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("isSidechain") is True:
            continue
        abs_idx = (base_line_index + raw_idx) if base_line_index is not None else raw_idx
        parsed_entries.append((abs_idx, obj))

    start_pos = 0
    initial_next_step = carry_last_step_index + 1

    if tail_limit is not None and tail_limit > 0 and carry_assistant is None and parsed_entries:
        first_pos_by_step: dict[int, int] = {}
        step_seq: list[int] = []
        sim_next_step = initial_next_step
        sim_asst_step: int | None = None
        sim_asst_msg_id = ""

        for i, (abs_idx, entry) in enumerate(parsed_entries):
            etype = str(entry.get("type") or "")
            if etype == "user":
                if entry.get("isMeta") is True:
                    continue
                user_text, _ = _extract_user_blocks(entry)
                classified = _classify_claude_user_text(entry, user_text) if user_text else None
                if classified is not None:
                    step_idx = abs_idx if base_line_index is not None else sim_next_step
                    sim_next_step += 1
                    first_pos_by_step[step_idx] = i
                    step_seq.append(step_idx)
                    sim_asst_step = None
                    sim_asst_msg_id = ""
            elif etype == "assistant":
                msg_id, asst_text, tool_uses = _extract_assistant_blocks(entry)
                if not asst_text and not tool_uses:
                    continue
                if msg_id and sim_asst_step is not None and msg_id == sim_asst_msg_id:
                    continue
                step_idx = abs_idx if base_line_index is not None else sim_next_step
                sim_next_step += 1
                first_pos_by_step[step_idx] = i
                step_seq.append(step_idx)
                sim_asst_step = step_idx
                sim_asst_msg_id = msg_id

        if not step_seq:
            return [], None, 0, -1, "", []

        keep_steps = step_seq[-tail_limit:]
        start_step = keep_steps[0]
        start_pos = first_pos_by_step[start_step]
        initial_next_step = start_step

    by_step: dict[int, dict[str, Any]] = {}
    step_order: list[int] = []
    next_step_index = initial_next_step
    max_emitted_step = -1

    last_assistant = copy.deepcopy(carry_assistant) if carry_assistant else None
    tool_cursor = carry_tool_cursor if carry_assistant else 0
    last_asst_msg_id = carry_assistant_msg_id if carry_assistant else ""
    last_asst_tool_ids = (
        list(carry_assistant_tool_ids)
        if (carry_assistant and carry_assistant_tool_ids is not None)
        else []
    )

    def upsert_msg(msg: dict[str, Any]) -> None:
        nonlocal max_emitted_step
        idx = int(msg["stepIndex"])
        if idx not in by_step:
            step_order.append(idx)
        by_step[idx] = msg
        if idx > max_emitted_step:
            max_emitted_step = idx

    for abs_idx, entry in parsed_entries[start_pos:]:
        etype = str(entry.get("type") or "")
        created_at = normalize_timestamp(entry.get("timestamp"), fallback_mtime=fallback_mtime)

        if etype == "user":
            if entry.get("isMeta") is True:
                continue
            user_text, tool_results = _extract_user_blocks(entry)

            if tool_results and last_assistant and last_assistant.get("tools"):
                tools_list = last_assistant["tools"]
                changed = False
                for tr in tool_results:
                    tu_id = str(tr.get("tool_use_id") or "")
                    is_err = bool(tr.get("is_error"))
                    raw_out = _extract_tool_result_text(tr.get("content"))

                    target_idx: int | None = None
                    if tu_id and tu_id in last_asst_tool_ids:
                        target_idx = last_asst_tool_ids.index(tu_id)
                    elif tools_list and (not tu_id or not any(last_asst_tool_ids)):
                        target_idx = min(tool_cursor, len(tools_list) - 1)

                    if target_idx is None or target_idx >= len(tools_list):
                        continue

                    tool = tools_list[target_idx]
                    tool["status"] = "error" if is_err else "done"
                    if raw_out:
                        out_clean, _ = redact_text(raw_out, max_chars=MAX_TOOL_OUTPUT_CHARS)
                        if out_clean:
                            tool["outputPreview"] = out_clean
                    if target_idx >= tool_cursor and tool_cursor < len(tools_list) - 1:
                        tool_cursor = min(target_idx + 1, len(tools_list) - 1)
                    changed = True

                if changed:
                    upsert_msg(copy.deepcopy(last_assistant))

            if user_text:
                classified = _classify_claude_user_text(entry, user_text)
                if classified is not None:
                    msg_role, norm_text = classified
                    clean_text, truncated = redact_text(norm_text, max_chars=MAX_CONTENT_CHARS)
                    step_idx = abs_idx if base_line_index is not None else next_step_index
                    next_step_index += 1
                    last_assistant = None
                    tool_cursor = 0
                    last_asst_msg_id = ""
                    last_asst_tool_ids = []
                    upsert_msg(
                        {
                            "sessionId": native_id,
                            "stepIndex": step_idx,
                            "role": msg_role,
                            "status": "done",
                            "origin": "local",
                            "contentMd": clean_text,
                            "tools": [],
                            "truncated": truncated,
                            "sourceCreatedAt": created_at,
                        }
                    )
            continue

        if etype == "assistant":
            msg_id, asst_text, tool_uses = _extract_assistant_blocks(entry)
            if not asst_text and not tool_uses:
                continue

            new_tools: list[dict[str, Any]] = []
            new_tool_ids: list[str] = []
            for tu in tool_uses[:50]:
                new_tools.append(summarize_tool_use(tu, initial_status="running"))
                new_tool_ids.append(str(tu.get("id") or ""))

            clean_text, truncated = redact_text(asst_text, max_chars=MAX_CONTENT_CHARS)

            if msg_id and last_assistant is not None and msg_id == last_asst_msg_id:
                # Merge multi-chunk Claude assistant blocks sharing the same message.id
                if clean_text:
                    prev_md = str(last_assistant.get("contentMd") or "")
                    if not prev_md:
                        last_assistant["contentMd"] = clean_text
                        last_assistant["truncated"] = bool(last_assistant.get("truncated")) or truncated
                    elif clean_text != prev_md and clean_text not in prev_md:
                        merged_md, merged_trunc = redact_text(
                            f"{prev_md}\n\n{clean_text}", max_chars=MAX_CONTENT_CHARS
                        )
                        last_assistant["contentMd"] = merged_md
                        last_assistant["truncated"] = (
                            bool(last_assistant.get("truncated")) or truncated or merged_trunc
                        )
                existing_tools = last_assistant.setdefault("tools", [])
                for t_item, t_id in zip(new_tools, new_tool_ids):
                    if len(existing_tools) >= 50:
                        break
                    if t_id and t_id in last_asst_tool_ids:
                        continue
                    existing_tools.append(t_item)
                    last_asst_tool_ids.append(t_id)
                if entry.get("timestamp"):
                    last_assistant["sourceCreatedAt"] = created_at
                upsert_msg(copy.deepcopy(last_assistant))
            else:
                step_idx = abs_idx if base_line_index is not None else next_step_index
                next_step_index += 1
                msg_obj: dict[str, Any] = {
                    "sessionId": native_id,
                    "stepIndex": step_idx,
                    "role": "assistant",
                    "status": "done",
                    "origin": "local",
                    "contentMd": clean_text,
                    "tools": new_tools,
                    "truncated": truncated,
                    "sourceCreatedAt": created_at,
                }
                upsert_msg(copy.deepcopy(msg_obj))
                if new_tools or msg_id:
                    last_assistant = msg_obj
                    tool_cursor = 0
                    last_asst_msg_id = msg_id
                    last_asst_tool_ids = new_tool_ids
                else:
                    last_assistant = None
                    tool_cursor = 0
                    last_asst_msg_id = ""
                    last_asst_tool_ids = []
            continue

    ordered = [by_step[idx] for idx in step_order]
    if tail_limit is not None and tail_limit > 0:
        ordered = ordered[-tail_limit:]

    final_max_step = max_emitted_step
    if next_step_index - 1 > final_max_step and ordered:
        final_max_step = next_step_index - 1
    return (
        ordered,
        last_assistant,
        tool_cursor,
        final_max_step,
        last_asst_msg_id,
        last_asst_tool_ids,
    )


def _inspect_session_file(
    path: Path, native_id: str, *, allow_auth_stub: bool = False
) -> dict[str, Any] | None:
    """Parse lightweight session metadata for summary listing; returns None for sidechains/empty/plugin noise."""
    if _is_internal_plugin_project(path.parent.name):
        return None
    fd: int | None = None
    try:
        fd, st = _open_regular_nofollow(path)
        size = st.st_size
        if size <= 0:
            return None
        cache_key = (str(path), st.st_ino, size, st.st_mtime_ns, allow_auth_stub)
        with _summary_cache_lock:
            if cache_key in _summary_cache:
                cached = _summary_cache[cache_key]
                return copy.deepcopy(cached) if cached is not None else None

        with os.fdopen(fd, "rb") as fh:
            fd = None
            if size > MAX_SUMMARY_SCAN_BYTES:
                # Read head (for cwd/first user text) + tail (for ai-title/last-prompt/preview)
                head_bytes = fh.read(256 * 1024)
                fh.seek(max(0, size - (MAX_SUMMARY_SCAN_BYTES - 256 * 1024)))
                tail_bytes = fh.read()
                head_nl = head_bytes.rfind(b"\n")
                head_str = (
                    head_bytes[: head_nl + 1].decode("utf-8", errors="replace")
                    if head_nl != -1
                    else ""
                )
                tail_first_nl = tail_bytes.find(b"\n")
                tail_str = (
                    tail_bytes[tail_first_nl + 1 :].decode("utf-8", errors="replace")
                    if tail_first_nl != -1
                    else ""
                )
                raw_text = head_str + "\n" + tail_str
            else:
                raw_text = fh.read().decode("utf-8", errors="replace")
    except (OSError, ValueError):
        return None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    raw_cwd = ""
    latest_ai_title = ""
    latest_last_prompt = ""
    first_user_text = ""
    last_preview_raw = ""
    last_asst_text_raw = ""
    has_any_tool_use = False
    latest_ts_raw: Any = None
    visible_step_count = 0
    last_asst_msg_id = ""

    for raw_line in _split_jsonl_lines(raw_text):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue

        etype = str(obj.get("type") or "")
        if obj.get("isSidechain") is True:
            continue

        cwd_val = obj.get("cwd")
        if isinstance(cwd_val, str) and cwd_val.strip():
            raw_cwd = cwd_val.strip()

        ts_val = obj.get("timestamp")
        if ts_val:
            latest_ts_raw = ts_val

        if etype == "ai-title":
            ai_t = str(obj.get("aiTitle") or "").strip()
            if ai_t:
                latest_ai_title = ai_t
            continue

        if etype == "last-prompt":
            lp = str(obj.get("lastPrompt") or "").strip()
            if lp:
                lp_cls = _classify_claude_user_text({}, lp)
                if lp_cls is not None and lp_cls[0] == "user" and lp_cls[1].strip():
                    latest_last_prompt = lp_cls[1].strip()
            continue

        if etype == "user":
            if obj.get("isMeta") is True:
                continue
            user_text, _ = _extract_user_blocks(obj)
            if user_text:
                classified = _classify_claude_user_text(obj, user_text)
                if classified is not None:
                    msg_role, norm_text = classified
                    visible_step_count += 1
                    last_asst_msg_id = ""
                    if msg_role == "user" and not first_user_text:
                        for fl in norm_text.splitlines():
                            fl_s = fl.strip()
                            if fl_s:
                                first_user_text = fl_s[:120]
                                break
                    last_preview_raw = norm_text
            continue

        if etype == "assistant":
            msg_id, asst_text, tool_uses = _extract_assistant_blocks(obj)
            if not asst_text and not tool_uses:
                continue
            if tool_uses:
                has_any_tool_use = True
            if not (msg_id and msg_id == last_asst_msg_id):
                visible_step_count += 1
                last_asst_msg_id = msg_id
            if asst_text:
                last_preview_raw = asst_text
                last_asst_text_raw = asst_text
            elif tool_uses:
                names = [str(tu.get("name") or "tool") for tu in tool_uses[:3]]
                last_preview_raw = f"[工具: {', '.join(names)}]"
            continue

    # Filter out plugin observer directories, unauthenticated shell stubs (unless active/opted-in), and empty files
    result: dict[str, Any] | None
    if visible_step_count <= 0:
        result = None
    elif _is_internal_plugin_project(path.parent.name, raw_cwd):
        result = None
    elif (
        not allow_auth_stub
        and visible_step_count <= 2
        and not has_any_tool_use
        and last_asst_text_raw.strip().lower() in _AUTH_STUB_REPLIES
    ):
        result = None
    else:
        raw_title = (
            latest_ai_title
            or latest_last_prompt
            or first_user_text
            or "(未命名会话)"
        )
        # Keep title single-line and redacted
        title_line = next((ln.strip() for ln in raw_title.splitlines() if ln.strip()), "(未命名会话)")
        clean_title, _ = redact_text(title_line, max_chars=240)
        display_workspace, _ = redact_text(raw_cwd, max_chars=480)
        clean_preview, _ = redact_text(last_preview_raw.strip(), max_chars=280)
        updated_at = normalize_timestamp(latest_ts_raw, fallback_mtime=st.st_mtime)

        result = {
            "sessionId": native_id,
            "agentType": "claude",
            "title": clean_title or "(未命名会话)",
            "workspace": display_workspace,
            "_localWorkspace": raw_cwd,
            "runState": "idle",
            "isPinned": False,
            "stepCount": visible_step_count,
            "lastPreview": clean_preview,
            "sourceUpdatedAt": updated_at,
        }

    with _summary_cache_lock:
        if len(_summary_cache) >= MAX_SUMMARY_CACHE_ENTRIES:
            _summary_cache.clear()
        _summary_cache[cache_key] = copy.deepcopy(result) if result is not None else None
    return result


def list_active_sessions(
    limit: int = 15,
    projects_dir: Path = PROJECTS_DIR,
    sessions_dir: Path = SESSIONS_DIR,
    proc_root: Path = Path("/proc"),
    extra_native_ids: set[str] | frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    """Discover recent top-level Claude Code sessions across `~/.claude/projects/*/*.jsonl`."""
    safe_limit = max(1, min(int(limit), MAX_SYNC_SESSIONS))
    try:
        root = _ensure_safe_projects_root(projects_dir)
    except ValueError:
        return []
    if root is None:
        return []

    active_pids = detect_active_claude_sessions(
        sessions_dir=sessions_dir, proc_root=proc_root
    )
    valid_extras: set[str] = set()
    for raw_id in extra_native_ids or set():
        try:
            valid_extras.add(validate_session_id(raw_id))
        except ValueError:
            continue

    candidates: list[tuple[float, str, Path]] = []
    try:
        proj_entries = list(os.scandir(root))
    except OSError:
        return []

    for proj_entry in proj_entries:
        if proj_entry.is_symlink() or not proj_entry.is_dir(follow_symlinks=False):
            continue
        if _is_internal_plugin_project(proj_entry.name):
            continue
        try:
            file_entries = list(os.scandir(proj_entry.path))
        except OSError:
            continue
        for f_entry in file_entries:
            if f_entry.is_symlink() or not f_entry.is_file(follow_symlinks=False):
                continue
            fname = f_entry.name
            if not fname.endswith(".jsonl"):
                continue
            stem = fname[:-6]
            try:
                sid = validate_session_id(stem)
            except ValueError:
                continue
            fpath = Path(f_entry.path)
            resolved = fpath.resolve()
            if not resolved.is_relative_to(root):
                continue
            try:
                st = f_entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
                continue
            candidates.append((st.st_mtime, sid, resolved))

    # Deduplicate by session id keeping most recent mtime; prioritize active/extra sessions
    candidates.sort(key=lambda item: item[0], reverse=True)
    unique_candidates: list[tuple[float, str, Path]] = []
    seen_sids: set[str] = set()
    for item in candidates:
        if item[1] not in seen_sids:
            seen_sids.add(item[1])
            unique_candidates.append(item)

    priority_ids = set(active_pids.keys()) | valid_extras
    priority_cands = [c for c in unique_candidates if c[1] in priority_ids]
    regular_cands = [c for c in unique_candidates if c[1] not in priority_ids]

    summaries: list[dict[str, Any]] = []
    # Scan priority candidates + enough regular candidates (extra buffer for sidechains/empty files)
    scan_quota = max(safe_limit * 2, safe_limit + 10)
    inspected_regular = 0

    for _, sid, fpath in priority_cands:
        summary = _inspect_session_file(
            fpath, sid, allow_auth_stub=(sid in active_pids)
        )
        if summary is not None:
            if sid in active_pids:
                summary["runState"] = "running"
            summaries.append(summary)

    for _, sid, fpath in regular_cands:
        if len(summaries) >= safe_limit and inspected_regular >= scan_quota:
            break
        summary = _inspect_session_file(fpath, sid)
        inspected_regular += 1
        if summary is not None:
            summaries.append(summary)
            if len(summaries) >= safe_limit + len(priority_ids):
                break

    summaries.sort(
        key=lambda item: (
            1 if item.get("runState") == "running" else 0,
            str(item.get("sourceUpdatedAt") or ""),
        ),
        reverse=True,
    )

    if len(summaries) <= safe_limit:
        return summaries

    selected = summaries[:safe_limit]
    selected_ids = {s["sessionId"] for s in selected}
    for item in summaries[safe_limit:]:
        if item["sessionId"] in priority_ids and item["sessionId"] not in selected_ids:
            selected.append(item)
            selected_ids.add(item["sessionId"])
            if len(selected) >= MAX_SYNC_SESSIONS:
                break
    return selected[:MAX_SYNC_SESSIONS]


def get_session_summary(
    native_id: str,
    projects_dir: Path = PROJECTS_DIR,
    sessions_dir: Path = SESSIONS_DIR,
    proc_root: Path = Path("/proc"),
) -> dict[str, Any] | None:
    """Return one top-level Claude session summary, or None if missing/sidechain/empty."""
    sid = validate_session_id(native_id)
    try:
        path = resolve_session_path(sid, projects_dir=projects_dir)
    except ValueError:
        return None
    if path is None:
        return None

    is_active = (
        find_active_claude_pid(sid, sessions_dir=sessions_dir, proc_root=proc_root)
        is not None
    )
    summary = _inspect_session_file(path, sid, allow_auth_stub=is_active)
    if summary is None:
        return None

    if is_active:
        summary["runState"] = "running"
    return summary


def read_recent_messages(
    native_id: str,
    limit: int = 35,
    max_tail_bytes: int = MAX_TAIL_READ_BYTES,
    projects_dir: Path = PROJECTS_DIR,
) -> tuple[list[dict[str, Any]], TranscriptTailState, int]:
    """Read latest `limit` normalized messages plus incremental tail state and max step."""
    safe_limit = max(1, min(int(limit), 60))
    sid = validate_session_id(native_id)
    path = resolve_session_path(sid, projects_dir=projects_dir)
    if path is None:
        return [], TranscriptTailState(), -1

    fd: int | None = None
    prefix_lines = 0
    try:
        fd, st = _open_regular_nofollow(path)
        size = st.st_size
        start = max(0, size - max_tail_bytes)
        with os.fdopen(fd, "rb") as fh:
            fd = None
            if start > 0:
                prefix_lines = _count_newlines_before(fh, start)
            fh.seek(start)
            raw_bytes = fh.read()
    except (FileNotFoundError, OSError, ValueError):
        return [], TranscriptTailState(), -1
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    last_nl = raw_bytes.rfind(b"\n")
    if last_nl == -1:
        return [], TranscriptTailState(inode=st.st_ino, offset=start), -1

    complete_bytes = raw_bytes[: last_nl + 1]
    consumed_offset = start + len(complete_bytes)
    lines = _split_jsonl_lines(complete_bytes.decode("utf-8", errors="replace"))
    base_line: int | None = None
    if start > 0 and lines:
        lines = lines[1:]
        base_line = prefix_lines + 1
    elif start > 0:
        base_line = prefix_lines

    (
        msgs,
        last_assistant,
        tool_cursor,
        max_step,
        last_asst_msg_id,
        last_asst_tool_ids,
    ) = parse_claude_lines(
        sid,
        lines,
        tail_limit=safe_limit,
        fallback_mtime=st.st_mtime,
        base_line_index=base_line,
    )
    tail_state = TranscriptTailState(
        inode=st.st_ino,
        offset=consumed_offset,
        last_assistant=last_assistant,
        tool_cursor=tool_cursor,
        last_step_index=max_step,
        extra={
            "last_assistant_msg_id": last_asst_msg_id,
            "last_assistant_tool_ids": last_asst_tool_ids,
            "line_anchored": base_line is not None,
            "next_line_index": (base_line + len(lines)) if base_line is not None else len(lines),
        },
    )
    return msgs, tail_state, max_step


def read_incremental_messages(
    native_id: str,
    prev_state: TranscriptTailState,
    projects_dir: Path = PROJECTS_DIR,
) -> tuple[list[dict[str, Any]], TranscriptTailState, int]:
    """Read newly appended JSONL lines safely; resets on inode change or same-inode truncation."""
    sid = validate_session_id(native_id)
    path = resolve_session_path(sid, projects_dir=projects_dir)
    if path is None:
        return [], TranscriptTailState(), -1

    need_reset = False
    fd: int | None = None
    prefix_lines = 0
    try:
        fd, st = _open_regular_nofollow(path)
        size = st.st_size
        if (prev_state.inode and st.st_ino != prev_state.inode) or size < prev_state.offset:
            need_reset = True
            os.close(fd)
            fd = None
        elif size == prev_state.offset:
            os.close(fd)
            fd = None
            return [], prev_state, -1
        else:
            read_start = prev_state.offset
            if size - read_start > MAX_INCREMENTAL_READ_BYTES:
                read_start = size - MAX_INCREMENTAL_READ_BYTES
            with os.fdopen(fd, "rb") as fh:
                fd = None
                if read_start > prev_state.offset:
                    prefix_lines = _count_newlines_before(fh, read_start)
                fh.seek(read_start)
                raw_bytes = fh.read(MAX_INCREMENTAL_READ_BYTES)
    except (FileNotFoundError, OSError, ValueError):
        return [], TranscriptTailState(), -1
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    if need_reset:
        return read_recent_messages(sid, limit=35, projects_dir=projects_dir)

    last_nl = raw_bytes.rfind(b"\n")
    if last_nl == -1:
        return [], prev_state, -1

    complete_bytes = raw_bytes[: last_nl + 1]
    consumed_offset = read_start + len(complete_bytes)
    lines = _split_jsonl_lines(complete_bytes.decode("utf-8", errors="replace"))
    skipped_gap = read_start > prev_state.offset
    if skipped_gap and lines:
        lines = lines[1:]

    carry_msg = prev_state.last_assistant if not skipped_gap else None
    carry_cursor = prev_state.tool_cursor if not skipped_gap else 0
    extra = prev_state.extra if isinstance(prev_state.extra, dict) else {}
    carry_msg_id = str(extra.get("last_assistant_msg_id") or "") if not skipped_gap else ""
    raw_tids = extra.get("last_assistant_tool_ids")
    carry_tool_ids = (
        [str(x) for x in raw_tids]
        if (not skipped_gap and isinstance(raw_tids, list))
        else []
    )
    carry_step = prev_state.last_step_index
    line_anchored = bool(extra.get("line_anchored")) or skipped_gap
    if line_anchored:
        if skipped_gap:
            inc_base_line: int | None = prefix_lines + 1
        else:
            inc_base_line = int(extra.get("next_line_index", max(0, carry_step + 1)))
    else:
        inc_base_line = None

    (
        msgs,
        last_assistant,
        tool_cursor,
        emitted_max_step,
        last_asst_msg_id,
        last_asst_tool_ids,
    ) = parse_claude_lines(
        sid,
        lines,
        carry_assistant=carry_msg,
        carry_tool_cursor=carry_cursor,
        carry_last_step_index=carry_step,
        carry_assistant_msg_id=carry_msg_id,
        carry_assistant_tool_ids=carry_tool_ids,
        fallback_mtime=st.st_mtime,
        base_line_index=inc_base_line,
    )

    updated_step_watermark = max(carry_step, emitted_max_step)
    next_line_idx = (
        (inc_base_line + len(lines))
        if inc_base_line is not None
        else int(extra.get("next_line_index", 0)) + len(lines)
    )
    new_state = TranscriptTailState(
        inode=st.st_ino,
        offset=consumed_offset,
        last_assistant=last_assistant,
        tool_cursor=tool_cursor,
        last_step_index=updated_step_watermark,
        extra={
            "last_assistant_msg_id": last_asst_msg_id,
            "last_assistant_tool_ids": last_asst_tool_ids,
            "line_anchored": line_anchored,
            "next_line_index": next_line_idx,
        },
    )
    return msgs, new_state, emitted_max_step
