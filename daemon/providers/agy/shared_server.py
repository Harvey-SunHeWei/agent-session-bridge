"""Shared agy server PTY executor with zero-fork discovery and detach-after-submit RAM savings."""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import pty
import re
import select
import shutil
import signal
import sqlite3
import stat
import struct
import subprocess
import termios
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from providers.agy.store import (
    AGY_DIR,
    BRAIN_DIR,
    SUMMARIES_DB,
    read_pending_ask_question,
    validate_session_id,
)
from core.redactor import redact_text

logger = logging.getLogger("bridge.shared_server")

ALLOWED_MODES = frozenset({"accept-edits", "plan"})
PRESENCE_DIR = AGY_DIR / "presence"
CLI_SERVER_JSON = AGY_DIR / "daemon" / "cli-server.json"
DEFAULT_LOCK_COMM_FILTER = frozenset({"agy"})

_ANSI_RE = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]"
)
_CTRL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_SERVER_PID_RE = re.compile(r"(?m)^PID:\s*(\d+)\s*$")
_SERVER_STATUS_RE = re.compile(r"(?m)^Status:\s*(\S+)\s*$")
_NUMBERED_CHECKBOX_RE = re.compile(
    r"^([ \t]*)(?:(>)[ \t]*)?(\d+)\.[ \t]+\[([ xX✓])\][ \t]+(.+?)[ \t]*$"
)
_DIFF_CHECKBOX_RE = re.compile(
    r"^([ \t]*)(?:(>)[ \t]*)?(?:(\d+)\.[ \t]+)?\[([ xX✓])\][ \t]+(.+?)[ \t]*$"
)
_NUMBERED_OPT_RE = re.compile(r"^([ \t]*)(?:(>)[ \t]*)?(\d+)\.[ \t]+(.+?)[ \t]*$")
_UNNUMBERED_CURSOR_RE = re.compile(r"^([ \t]*)>[ \t]+(.+?)[ \t]*$")
_QUESTION_PROGRESS_RE = re.compile(r"(?:Question\s+)?(\d+)/(\d+)\s*:\s*(.+)")
_TRUST_PROMPT_MARKER = "Do you trust the contents of this project?"
_NAV_HINT_MARKERS = (
    "↑/↓ Navigate",
    "enter Select",
    "enter Confirm",
    "enter Submit",
    "enter Submit All",
    "space Toggle",
)
MAX_INTERACTION_OPTIONS = 9  # +1 explicit cancel option => <= 10 (matches DTO @ArrayMaxSize(10))

MAX_PTY_BUFFER_BYTES = 65536
MAX_SERVER_JSON_BYTES = 16384
SERVER_STATUS_CACHE_TTL_SEC = 5.0
FALLBACK_PROBE_TTL_SEC = 60.0
STARTUP_TIMEOUT_SEC = 25.0
CANCEL_GRACE_SEC = 8.0
IDLE_CONFIRM_SEC = 0.7
ATTACHED_DB_POLL_SEC = 0.35
DETACHED_POLL_SEC = 0.6
TURN_TICK_INTERVAL_SEC = 2.0
OBSERVER_IDLE_DETACH_SEC = 15.0
OBSERVER_MAX_WAIT_SEC = 3600.0
OBSERVER_REATTACH_TIMEOUT_SEC = 6.0
RESOLVED_REQ_COOLDOWN_SEC = 2.5
MAX_CONCURRENT_OBSERVER_PTYS = 2
MAX_ACTIVE_OBSERVERS = 8

_server_cache_lock = threading.Lock()
_server_cache_ts: float = float("-inf")
_server_cache_pid: int | None = None
_fallback_probe_ts: float = float("-inf")
_DB_READ_ERROR = object()
_TUI_QUIESCENCE_SEC = 0.2
_TUI_NAV_BOTTOM_WINDOW = 8


def strip_ansi(raw: bytes | str) -> str:
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    text = _ANSI_RE.sub("", text)
    return re.sub(r"\r+\n", "\n", text).replace("\r", "\n")


def sanitize_pty_text(text: str, max_len: int = 1000) -> str:
    """Strip all ASCII control characters so mobile text can never inject terminal escape keys."""
    cleaned = _CTRL_CHAR_RE.sub(" ", text).strip()
    return cleaned[:max_len]


def _build_sanitized_pty_env() -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("ANTIGRAVITY_") and not k.startswith("BRIDGE_")
    }
    env["TERM"] = "xterm-256color"
    return env


def _pid_is_live_agy(pid: int, proc_root: Path = Path("/proc")) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False

    proc_dir = proc_root / str(pid)
    if proc_root.exists():
        try:
            if proc_dir.stat().st_uid != os.getuid():
                return False
        except OSError:
            return False

    is_agy = False
    try:
        comm = (proc_dir / "comm").read_text(encoding="utf-8", errors="replace").strip()
        if comm == "agy":
            is_agy = True
    except OSError:
        pass

    argv: list[str] = []
    try:
        cmdline = (proc_dir / "cmdline").read_bytes()
        argv = [
            part.decode("utf-8", errors="replace")
            for part in cmdline.split(b"\x00")
            if part
        ]
        if argv and os.path.basename(argv[0]) == "agy":
            is_agy = True
    except OSError:
        if not proc_root.exists():
            return True

    if not is_agy:
        return False
    # When cmdline is present, confirm the process is running the shared server subcommand
    # (e.g. `agy remote-control serve` or `agy server start`), not an interactive TUI or ACP client.
    if argv:
        return any(tok in ("server", "serve") for tok in argv[1:])
    return True


def _read_server_pid_from_json(
    server_json: Path = CLI_SERVER_JSON, proc_root: Path = Path("/proc")
) -> int | None:
    """Read shared agy server PID from cli-server.json in ~0.1ms without forking a 200MB Go binary."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd: int | None = None
    try:
        fd = os.open(str(server_json), flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return None
        with os.fdopen(fd, "rb") as f:
            fd = None
            raw = f.read(MAX_SERVER_JSON_BYTES)
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    if not isinstance(data, dict):
        return None
    raw_pid = data.get("pid")
    if isinstance(raw_pid, bool) or not isinstance(raw_pid, int):
        return None
    if _pid_is_live_agy(raw_pid, proc_root=proc_root):
        return raw_pid
    return None


def get_shared_server_pid(
    agy_bin: str = "agy",
    force_refresh: bool = False,
    server_json: Path = CLI_SERVER_JSON,
    proc_root: Path = Path("/proc"),
) -> int | None:
    """Return PID of the running shared local agy server, preferring zero-fork cli-server.json."""
    global _server_cache_ts, _server_cache_pid, _fallback_probe_ts
    use_default_cache = server_json == CLI_SERVER_JSON and proc_root == Path("/proc")
    now = time.monotonic()

    if use_default_cache and not force_refresh:
        with _server_cache_lock:
            cached_pid = _server_cache_pid
            cache_fresh = (now - _server_cache_ts) < SERVER_STATUS_CACHE_TTL_SEC
        # Never return a cached None without trying the 0.1ms JSON fast path;
        # verify cached PID identity to prevent PID-reuse false positives.
        if cache_fresh and cached_pid is not None:
            if _pid_is_live_agy(cached_pid, proc_root=proc_root):
                return cached_pid

    # Fast path (~0.1ms, zero fork): inspect cli-server.json + verify live agy PID
    pid = _read_server_pid_from_json(server_json=server_json, proc_root=proc_root)

    # Slow fallback (`agy server status`): only when json missing/stale AND fallback cooldown elapsed
    if pid is None:
        allow_fallback = force_refresh or not use_default_cache
        if use_default_cache:
            with _server_cache_lock:
                if force_refresh or (now - _fallback_probe_ts) >= FALLBACK_PROBE_TTL_SEC:
                    # Atomically reserve cooldown slot before forking to prevent concurrent stampedes
                    _fallback_probe_ts = now
                    allow_fallback = True
                else:
                    allow_fallback = False
        if allow_fallback:
            resolved = shutil.which(agy_bin)
            if resolved:
                try:
                    res = subprocess.run(
                        [resolved, "server", "status"],
                        capture_output=True,
                        text=True,
                        timeout=3.0,
                        env=_build_sanitized_pty_env(),
                        check=False,
                    )
                    out = (res.stdout or "") + "\n" + (res.stderr or "")
                    st_m = _SERVER_STATUS_RE.search(out)
                    pid_m = _SERVER_PID_RE.search(out)
                    if st_m and st_m.group(1).lower() == "running" and pid_m:
                        candidate = int(pid_m.group(1))
                        if _pid_is_live_agy(candidate, proc_root=proc_root):
                            pid = candidate
                except Exception as exc:
                    logger.debug("agy server status probe failed: %s", exc)
            if use_default_cache:
                with _server_cache_lock:
                    _fallback_probe_ts = time.monotonic()

    if use_default_cache:
        with _server_cache_lock:
            _server_cache_ts = time.monotonic()
            _server_cache_pid = pid
    return pid


def get_session_lock_holder_pid(
    session_id: str,
    presence_dir: Path = PRESENCE_DIR,
    proc_root: Path = Path("/proc"),
    comm_filter: frozenset[str] | None = DEFAULT_LOCK_COMM_FILTER,
) -> int | None:
    """Inspect /proc/<pid>/fd/* (pre-filtered by /proc/<pid>/comm) to locate presence/<sid>.lock holder."""
    sid = validate_session_id(session_id)
    lock_file = presence_dir / f"{sid}.lock"
    if lock_file.is_symlink() or not lock_file.exists():
        return None
    lock_path = str(lock_file.resolve())
    my_pid = os.getpid()

    try:
        proc_entries = list(os.scandir(proc_root))
    except OSError:
        return None

    for entry in proc_entries:
        name = entry.name
        if not name.isdigit():
            continue
        pid = int(name)
        if pid == my_pid:
            continue

        if comm_filter is not None:
            try:
                with open(os.path.join(entry.path, "comm"), "r", encoding="utf-8", errors="replace") as f:
                    comm = f.read(64).strip()
            except OSError:
                continue
            if comm not in comm_filter:
                continue

        fd_dir = os.path.join(entry.path, "fd")
        try:
            with os.scandir(fd_dir) as fd_it:
                for fd_entry in fd_it:
                    try:
                        if os.readlink(fd_entry.path) == lock_path:
                            return pid
                    except OSError:
                        continue
        except OSError:
            continue
    return None


def _read_session_db_state(
    session_id: str, db_path: Path = SUMMARIES_DB
) -> dict[str, Any] | None | object:
    """Return session row dict, None if absent, or _DB_READ_ERROR on transient SQLite failures."""
    if not db_path.exists():
        return None
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    for attempt in range(3):
        con: sqlite3.Connection | None = None
        try:
            con = sqlite3.connect(uri, uri=True, timeout=2.0)
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA query_only = ON")
            row = con.execute(
                """
                SELECT status, not_fully_idle, has_waiting_steps, step_count, last_modified_time
                FROM conversation_summaries
                WHERE conversation_id = ?
                LIMIT 1
                """,
                (session_id,),
            ).fetchone()
            if not row:
                return None
            return {
                "status": str(row["status"] or ""),
                "not_fully_idle": bool(row["not_fully_idle"]),
                "has_waiting_steps": bool(row["has_waiting_steps"]),
                "step_count": int(row["step_count"] or 0),
                "last_modified_time": str(row["last_modified_time"] or ""),
            }
        except sqlite3.OperationalError:
            if attempt < 2:
                time.sleep(0.05 * (attempt + 1))
        finally:
            if con is not None:
                con.close()
    return _DB_READ_ERROR


@dataclass
class ParsedTuiInteraction:
    request_id: str
    interaction: dict[str, Any]
    option_indices: dict[str, int]
    selected_index: int
    writein_index: int | None
    multi_select: bool = False
    checked_indices: frozenset[int] = frozenset()
    question_progress: str | None = None


def _is_writein_label(label: str) -> bool:
    lower = label.lower()
    return "write-in" in lower or "custom" in lower or "输入" in label


def _extract_question_progress(lines: list[str]) -> tuple[int, int, int, str] | None:
    for idx in range(len(lines) - 1, -1, -1):
        m = _QUESTION_PROGRESS_RE.search(lines[idx].strip())
        if m:
            cur_q = int(m.group(1))
            tot_q = int(m.group(2))
            if 1 <= cur_q <= tot_q <= 20:
                return idx, cur_q, tot_q, m.group(3).strip()
    return None


def _match_diff_option_index(
    q_opts: list[str], explicit_num: int | None, raw_label: str
) -> int | None:
    """Match a differential-redraw option line to q_opts index.

    Returns 0-based index on exact/unique match, None if unrecognized, or -1 on ambiguity/mismatch
    so the caller fails closed.
    """
    lbl = raw_label.strip().rstrip("…").rstrip(".").strip()
    if explicit_num is not None:
        if not (1 <= explicit_num <= len(q_opts)):
            return -1
        idx = explicit_num - 1
        target = q_opts[idx]
        if lbl and not (target.startswith(lbl) or lbl.startswith(target)):
            return -1
        return idx

    if not lbl:
        return None
    exact = [i for i, o in enumerate(q_opts) if o == raw_label.strip() or o == lbl]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        return -1

    prefix = [i for i, o in enumerate(q_opts) if o.startswith(lbl) or lbl.startswith(o)]
    if len(prefix) == 1:
        return prefix[0]
    if len(prefix) > 1:
        return -1
    return None


def parse_tui_interaction(
    raw_pty_bytes: bytes,
    session_id: str,
    step_count: int = 0,
    ask_questions: list[dict[str, Any]] | None = None,
) -> ParsedTuiInteraction | None:
    """Parse an active agy TUI permission/question (single- or multi-select) prompt from PTY output.

    Combines live PTY frame inspection with optional structured ``ask_questions`` metadata from
    ``transcript.jsonl`` so Bubble Tea differential redraws (e.g. Question 1/2 -> 2/2) and wrapped
    multi-line Chinese labels parse accurately while remaining strictly fail-closed on ambiguity.
    """
    text = strip_ansi(raw_pty_bytes)
    lines = [line.rstrip()[:2048] for line in text.splitlines()]

    # Anchor navigation hint strictly within the bottom-most non-empty lines so
    # earlier tool stdout scrollback containing fake menu text cannot spoof a prompt.
    non_empty_indices = [idx for idx, ln in enumerate(lines) if ln.strip()]
    nav_idx = -1
    for idx in reversed(non_empty_indices[-_TUI_NAV_BOTTOM_WINDOW:]):
        if any(marker in lines[idx] for marker in _NAV_HINT_MARKERS):
            nav_idx = idx
            break

    if nav_idx < 0:
        return None

    nav_line = lines[nav_idx]
    block_start = max(0, nav_idx - 35)
    # Isolate strictly to the most recent TUI frame by stopping at any prior nav-hint line
    for prev_idx in range(nav_idx - 1, block_start - 1, -1):
        if any(marker in lines[prev_idx] for marker in _NAV_HINT_MARKERS):
            block_start = prev_idx + 1
            break

    block = lines[block_start:nav_idx]
    q_prog_info = _extract_question_progress(block)
    nav_is_multi = "space Toggle" in nav_line or "Toggle" in nav_line

    matched_q_def: dict[str, Any] | None = None
    question_progress: str | None = None
    opt_slice_start = 0
    if q_prog_info is not None:
        q_prog_line_idx, cur_q, tot_q, _ = q_prog_info
        opt_slice_start = q_prog_line_idx + 1
        if tot_q > 1:
            question_progress = f"{cur_q}/{tot_q}"
        if ask_questions and tot_q == len(ask_questions) and 1 <= cur_q <= len(ask_questions):
            matched_q_def = ask_questions[cur_q - 1]
    elif ask_questions and len(ask_questions) == 1:
        q0 = ask_questions[0]
        q0_title = str(q0.get("question") or "")
        block_joined = "\n".join(block)
        if q0_title and q0_title[:16] in block_joined:
            matched_q_def = q0

    # raw_options entries: (is_selected, is_checked, label)
    raw_options: list[tuple[bool, bool, str]] = []
    opt_start = opt_slice_start
    multi_select = nav_is_multi

    cursor_indices = [
        idx
        for idx in range(opt_slice_start, len(block))
        if block[idx].strip().startswith(">")
        and not block[idx].strip().startswith("> Accept-edits mode")
    ]

    if cursor_indices:
        cursor_pos = cursor_indices[-1]
        cursor_line = block[cursor_pos]

        cb_cursor = _NUMBERED_CHECKBOX_RE.match(cursor_line)
        num_cursor = _NUMBERED_OPT_RE.match(cursor_line)
        if cb_cursor or num_cursor:
            menu_top = opt_slice_start
            for idx in range(cursor_pos - 1, opt_slice_start - 1, -1):
                s = block[idx].strip()
                if (s and set(s) <= {"─", "━", "-", "="}) or (
                    "│" in s and ("ctx [" in s or "Gemini" in s)
                ):
                    menu_top = idx + 1
                    break

            # Support both plain numbered (`> 1. Alpha`) and checkbox numbered (`> 1. [ ] Red` + `4. Write-in...`)
            numbered_hits: list[tuple[int, int, bool, bool, str]] = []
            saw_checkbox = False
            for idx in range(menu_top, len(block)):
                m_cb = _NUMBERED_CHECKBOX_RE.match(block[idx])
                if m_cb:
                    saw_checkbox = True
                    lbl = m_cb.group(5).strip()
                    if not lbl or lbl.startswith("Accept-edits mode"):
                        continue
                    checked = m_cb.group(4) in ("x", "X", "✓")
                    numbered_hits.append(
                        (idx, int(m_cb.group(3)), m_cb.group(2) == ">", checked, lbl)
                    )
                    continue
                m_num = _NUMBERED_OPT_RE.match(block[idx])
                if m_num:
                    lbl = m_num.group(4).strip()
                    if not lbl or lbl.startswith("Accept-edits mode"):
                        continue
                    numbered_hits.append(
                        (idx, int(m_num.group(3)), m_num.group(2) == ">", False, lbl)
                    )

            if numbered_hits:
                expected_nums = list(range(1, len(numbered_hits) + 1))
                actual_nums = [h[1] for h in numbered_hits]
                selected_count = sum(1 for h in numbered_hits if h[2])
                if actual_nums == expected_nums and selected_count == 1:
                    opt_start = numbered_hits[0][0]
                    raw_options = [(h[2], h[3], h[4]) for h in numbered_hits]
                    if saw_checkbox:
                        multi_select = True
        elif not multi_select and not _DIFF_CHECKBOX_RE.match(cursor_line):
            un_cursor = _UNNUMBERED_CURSOR_RE.match(cursor_line)
            if un_cursor:
                cursor_indent = len(un_cursor.group(1))
                sibling_indent = cursor_indent + 2

                def _match_unnumbered(ln: str) -> tuple[bool, str] | None:
                    s = ln.strip()
                    if not s or set(s) <= {"─", "━", "-", "="}:
                        return None
                    cm = _UNNUMBERED_CURSOR_RE.match(ln)
                    if cm and len(cm.group(1)) == cursor_indent:
                        lbl = cm.group(2).strip()
                        if lbl and not lbl.startswith("Accept-edits mode"):
                            return (True, lbl)
                        return None
                    leading = len(ln) - len(ln.lstrip(" "))
                    if leading == sibling_indent and not s.startswith(">"):
                        return (False, s)
                    return None

                menu_top = opt_slice_start
                for idx in range(cursor_pos - 1, opt_slice_start - 1, -1):
                    s = block[idx].strip()
                    if not s:
                        if idx > opt_slice_start and _match_unnumbered(block[idx - 1]) is not None:
                            continue
                        menu_top = idx + 1
                        break
                    if set(s) <= {"─", "━", "-", "="} or (
                        "│" in s and ("ctx [" in s or "Gemini" in s)
                    ):
                        menu_top = idx + 1
                        break
                    if _match_unnumbered(block[idx]) is None:
                        leading = len(block[idx]) - len(block[idx].lstrip(" "))
                        if leading > sibling_indent:
                            continue
                        menu_top = idx + 1
                        break

                hits: list[tuple[int, bool, str]] = []
                for idx in range(menu_top, len(block)):
                    matched = _match_unnumbered(block[idx])
                    if matched is not None:
                        hits.append((idx, matched[0], matched[1]))

                if hits and sum(1 for h in hits if h[1]) == 1:
                    opt_start = hits[0][0]
                    raw_options = [(h[1], False, h[2]) for h in hits]

    # Differential Bubble Tea redraw fallback (e.g. Question 1/2 -> 2/2 omits `> 1. ` prefix
    # and prints `[ ] Red`, `[ ] Green`, `[ ] Blue`, `4. Write-in...`, or partial numbered updates).
    if not raw_options and matched_q_def is not None:
        q_opts = [str(o).strip() for o in (matched_q_def.get("options") or []) if str(o).strip()]
        opt_block = block[opt_slice_start:]
        opt_block_joined = "\n".join(opt_block)
        # Confirm at least one real option label from matched_q_def actually appears in live opt_block
        if q_opts and any(opt[:12] in opt_block_joined for opt in q_opts):
            multi_select = bool(matched_q_def.get("is_multi_select")) or nav_is_multi
            checked_map: set[int] = set()
            selected_idx_diff: int | None = None
            saw_any_cursor = False
            saw_writein = False
            ambiguous = False

            for ln in opt_block:
                m_dc = _DIFF_CHECKBOX_RE.match(ln)
                if m_dc:
                    exp_num = int(m_dc.group(3)) if m_dc.group(3) else None
                    lbl_d = m_dc.group(5).strip()
                    is_cur = m_dc.group(2) == ">"
                    is_chk = m_dc.group(4) in ("x", "X", "✓")
                    o_i = _match_diff_option_index(q_opts, exp_num, lbl_d)
                    if o_i == -1:
                        ambiguous = True
                        break
                    if o_i is not None:
                        if is_chk:
                            checked_map.add(o_i)
                        else:
                            checked_map.discard(o_i)
                        if is_cur:
                            selected_idx_diff = o_i
                            saw_any_cursor = True
                    continue

                m_no = _NUMBERED_OPT_RE.match(ln)
                if m_no:
                    exp_num = int(m_no.group(3))
                    lbl_n = m_no.group(4).strip()
                    is_cur = m_no.group(2) == ">"
                    if _is_writein_label(lbl_n):
                        if exp_num != len(q_opts) + 1:
                            ambiguous = True
                            break
                        saw_writein = True
                        if is_cur:
                            selected_idx_diff = len(q_opts)
                            saw_any_cursor = True
                        continue
                    o_i = _match_diff_option_index(q_opts, exp_num, lbl_n)
                    if o_i == -1:
                        ambiguous = True
                        break
                    if o_i is not None and is_cur:
                        selected_idx_diff = o_i
                        saw_any_cursor = True
                    continue

                s_ln = ln.strip()
                if _is_writein_label(s_ln):
                    saw_writein = True
                    if s_ln.startswith(">"):
                        selected_idx_diff = len(q_opts)
                        saw_any_cursor = True

            if ambiguous:
                return None

            # Fail closed on cursor position: only default to index 0 for a fresh unchecked
            # multi-select differential transition; never guess cursor on single-select or
            # partially toggled multi-select redraws lacking an explicit '>' marker.
            if saw_any_cursor and selected_idx_diff is not None:
                if selected_idx_diff == len(q_opts) and not saw_writein:
                    return None
            elif multi_select and not checked_map:
                selected_idx_diff = 0
            else:
                return None

            raw_options = [
                (i == selected_idx_diff, i in checked_map, o_lbl)
                for i, o_lbl in enumerate(q_opts)
            ]
            if saw_writein or "write-in" in opt_block_joined.lower():
                raw_options.append((selected_idx_diff == len(q_opts), False, "Write-in..."))
            opt_start = opt_slice_start

    if not raw_options:
        return None

    # When structured ask_question metadata matches this screen, enrich truncated/wrapped labels
    if matched_q_def is not None:
        q_opts = [str(o).strip() for o in (matched_q_def.get("options") or []) if str(o).strip()]
        non_writein_count = sum(1 for _, _, lbl in raw_options if not _is_writein_label(lbl))
        if len(q_opts) == non_writein_count:
            enriched: list[tuple[bool, bool, str]] = []
            q_cursor = 0
            for is_sel, is_chk, lbl in raw_options:
                if _is_writein_label(lbl):
                    enriched.append((is_sel, is_chk, lbl))
                else:
                    enriched.append((is_sel, is_chk, q_opts[q_cursor]))
                    q_cursor += 1
            raw_options = enriched
            if matched_q_def.get("is_multi_select"):
                multi_select = True

    prompt_lines: list[str] = []
    for line in reversed(block[:opt_start]):
        stripped = line.strip()
        if not stripped or set(stripped) <= {"─", "━", "-", "="}:
            continue
        if "│" in stripped and ("ctx [" in stripped or "Gemini" in stripped):
            break
        prompt_lines.append(stripped)
        if len(prompt_lines) >= 6:
            break
    prompt_lines.reverse()

    selected_index = 0
    writein_index: int | None = None
    checked_set: set[int] = set()
    options_view: list[dict[str, Any]] = []
    option_indices: dict[str, int] = {}

    for idx, (is_selected, is_checked, label) in enumerate(raw_options):
        if is_selected:
            selected_index = idx
        if is_checked:
            checked_set.add(idx)
        clean_label, _ = redact_text(label, max_chars=120)
        if _is_writein_label(label):
            writein_index = idx
            continue
        opt_id = f"idx:{idx}"
        lower = label.lower()
        kind = "allow"
        if not multi_select and any(
            w in lower for w in ("no", "deny", "reject", "cancel", "skip", "拒绝", "取消")
        ):
            kind = "reject"
        options_view.append({"id": opt_id, "label": clean_label, "kind": kind})
        option_indices[opt_id] = idx

    # Fail closed if parsed options exceed server DTO @ArrayMaxSize(10) budget
    if len(options_view) > MAX_INTERACTION_OPTIONS:
        return None

    # Always provide an explicit Escape cancel/skip option
    options_view.append({"id": "cancel", "label": "跳过 / 拒绝 (Esc)", "kind": "reject"})

    header_text = " ".join(prompt_lines).strip()
    is_question = (
        multi_select
        or matched_q_def is not None
        or writein_index is not None
        or q_prog_info is not None
        or "Question" in header_text
        or any(l.startswith("?") for l in prompt_lines)
    )
    title_raw = ""
    if matched_q_def is not None and str(matched_q_def.get("question") or "").strip():
        title_raw = str(matched_q_def["question"]).strip()
    else:
        for pl in prompt_lines:
            if pl.startswith("Question ") or pl.startswith("? "):
                title_raw = pl.lstrip("? ").strip()
                break
        if not title_raw and q_prog_info is not None:
            title_raw = q_prog_info[3]
        if not title_raw:
            title_raw = (
                prompt_lines[-1]
                if prompt_lines
                else ("请回复提问" if is_question else "需要确认操作权限")
            )
    detail_raw = (
        "\n".join(prompt_lines)
        if (matched_q_def is None and len(prompt_lines) > 1)
        else ""
    )

    clean_title, _ = redact_text(title_raw, max_chars=240)
    clean_detail, _ = redact_text(detail_raw, max_chars=1500)
    sig_src = (
        f"{session_id}|{step_count}|{question_progress or ''}|{int(multi_select)}|"
        f"{clean_title}|{'|'.join(o['label'] for o in options_view)}"
    )
    req_id = "tui-" + hashlib.sha256(sig_src.encode("utf-8")).hexdigest()[:16]

    interaction: dict[str, Any] = {
        "requestId": req_id,
        "kind": "question" if is_question else "permission",
        "title": clean_title or "需要确认操作",
        "detail": clean_detail,
        "options": options_view,
        "multiSelect": multi_select,
        "allowFreeText": writein_index is not None,
    }
    if question_progress:
        interaction["questionProgress"] = question_progress
    return ParsedTuiInteraction(
        request_id=req_id,
        interaction=interaction,
        option_indices=option_indices,
        selected_index=selected_index,
        writein_index=writein_index,
        multi_select=multi_select,
        checked_indices=frozenset(checked_set),
        question_progress=question_progress,
    )


def _pgid_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _terminate_pty_process(proc: subprocess.Popen[bytes], master_fd: int | None) -> None:
    pgid = proc.pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        pass
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if proc.poll() is not None and not _pgid_alive(pgid):
            break
        time.sleep(0.05)
    if proc.poll() is None or _pgid_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass
    if master_fd is not None:
        try:
            os.close(master_fd)
        except OSError:
            pass


def _spawn_pty_client(argv: list[str], workspace: str) -> tuple[subprocess.Popen[bytes], int]:
    master_fd, slave_fd = pty.openpty()
    try:
        fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        proc = subprocess.Popen(
            argv,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            cwd=workspace,
            env=_build_sanitized_pty_env(),
            start_new_session=True,
            close_fds=True,
        )
    except Exception:
        try:
            os.close(master_fd)
        except OSError:
            pass
        raise
    finally:
        try:
            os.close(slave_fd)
        except OSError:
            pass
    return proc, master_fd


@dataclass
class _SharedTurnHandle:
    session_id: str
    cancel_event: threading.Event = field(default_factory=threading.Event)
    shutdown_event: threading.Event = field(default_factory=threading.Event)
    wakeup_event: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    pending_parsed: ParsedTuiInteraction | None = None
    interaction_event: threading.Event = field(default_factory=threading.Event)
    # (option_id, option_ids, reply_text)
    interaction_choice: tuple[str | None, list[str], str] | None = None


class SharedServerExecutor:
    """Executes prompts through the running shared `agy server` with detach-after-submit RAM savings.

    Once the shared server accepts a prompt (`not_fully_idle=1` with no active waiting popup),
    the temporary `agy --server` PTY client (and its duplicate MCP child processes, ~730MB) is
    terminated immediately while we monitor SQLite + transcript.jsonl at ~0 extra RAM.
    If the turn later requests permission/input (`has_waiting_steps=1`) or the user clicks cancel,
    we re-attach `agy --server -r <sid>` on demand, deliver the keystroke, and detach again.
    Also supports on-demand passive observation of desktop-initiated waiting prompts with
    detach-after-parse so mobile users can view & answer desktop single/multi-select dialogs too.
    """

    def __init__(
        self,
        agy_bin: str = "agy",
        db_path: Path = SUMMARIES_DB,
        brain_dir: Path = BRAIN_DIR,
        startup_timeout_sec: float = STARTUP_TIMEOUT_SEC,
        turn_timeout_sec: float = 900.0,
        detach_after_submit: bool = True,
        observer_idle_detach_sec: float = OBSERVER_IDLE_DETACH_SEC,
        max_concurrent_observers: int = MAX_CONCURRENT_OBSERVER_PTYS,
        max_active_observers: int = MAX_ACTIVE_OBSERVERS,
    ) -> None:
        self.agy_bin = agy_bin
        self.db_path = db_path
        self.brain_dir = brain_dir
        self.startup_timeout_sec = startup_timeout_sec
        self.turn_timeout_sec = turn_timeout_sec
        self.detach_after_submit = detach_after_submit
        self.observer_idle_detach_sec = observer_idle_detach_sec
        self.max_active_observers = max(1, int(max_active_observers))
        self._observer_pty_sem = threading.BoundedSemaphore(max(1, int(max_concurrent_observers)))
        self._lock = threading.Lock()
        self._active: dict[str, _SharedTurnHandle] = {}
        self._observers: dict[str, _SharedTurnHandle] = {}
        self._observer_backoff_until: dict[str, float] = {}

    def clear_observer_backoff(self, session_id: str) -> None:
        with self._lock:
            self._observer_backoff_until.pop(session_id, None)

    def is_running(self, session_id: str) -> bool:
        with self._lock:
            return session_id in self._active

    def is_observing_waiting(self, session_id: str) -> bool:
        with self._lock:
            return session_id in self._observers

    def active_count(self) -> int:
        with self._lock:
            return len(self._active)

    def cancel(self, session_id: str) -> bool:
        """Explicit user-requested cancel: sends Escape to abort the running turn."""
        with self._lock:
            handle = self._active.get(session_id)
        if not handle:
            return False
        with handle.lock:
            handle.cancel_event.set()
            handle.pending_parsed = None
            handle.interaction_choice = None
            handle.interaction_event.set()
            handle.wakeup_event.set()
        return True

    def stop_waiting_observer(self, session_id: str) -> None:
        with self._lock:
            handle = self._observers.get(session_id)
        if handle is not None:
            with handle.lock:
                handle.shutdown_event.set()
                handle.pending_parsed = None
                handle.interaction_choice = None
                handle.interaction_event.set()
                handle.wakeup_event.set()

    def detach_all(self) -> None:
        """Graceful daemon shutdown: stop monitoring & close temporary PTYs WITHOUT cancelling turns."""
        with self._lock:
            handles = list(self._active.values()) + list(self._observers.values())
        for handle in handles:
            with handle.lock:
                handle.shutdown_event.set()
                handle.pending_parsed = None
                handle.interaction_choice = None
                handle.interaction_event.set()
                handle.wakeup_event.set()

    def resolve_interaction(
        self,
        session_id: str,
        request_id: str,
        option_id: str | None = None,
        text: str | None = None,
        option_ids: list[str] | None = None,
    ) -> tuple[bool, str]:
        with self._lock:
            handle = self._active.get(session_id) or self._observers.get(session_id)
        if not handle:
            return False, "当前会话没有待确认的共享终端交互请求"

        with handle.lock:
            if handle.cancel_event.is_set() or handle.shutdown_event.is_set():
                return False, "当前执行轮次已中止"
            parsed = handle.pending_parsed
            if parsed is None or parsed.request_id != request_id:
                return False, "该确认请求已过期或已在电脑端处理"

            clean_opt = (option_id or "").strip() or None
            clean_opt_ids: list[str] = []
            if isinstance(option_ids, list):
                seen_oid: set[str] = set()
                for raw_oid in option_ids:
                    if not isinstance(raw_oid, str):
                        continue
                    s_oid = raw_oid.strip()
                    if s_oid and s_oid not in seen_oid:
                        seen_oid.add(s_oid)
                        clean_opt_ids.append(s_oid)
            clean_text = sanitize_pty_text(text or "")

            if parsed.multi_select:
                if clean_opt == "cancel":
                    clean_opt_ids = []
                    clean_text = ""
                elif clean_opt is not None:
                    return False, "多选问题请通过选项集合提交"
                else:
                    for oid in clean_opt_ids:
                        if oid not in parsed.option_indices:
                            return False, f"无效的多选选项: {oid}"
                    if clean_text and parsed.writein_index is None:
                        return False, "当前多选弹窗不支持自由文本回复，请勾选选项"
                    if not clean_opt_ids and not clean_text:
                        return False, "请至少勾选一个选项或输入回复内容"
            else:
                if clean_opt is not None:
                    valid_opts = set(parsed.option_indices.keys()) | {"cancel"}
                    if clean_opt not in valid_opts:
                        return False, f"无效的交互选项: {clean_opt}"
                    clean_opt_ids = []
                elif clean_text:
                    if parsed.writein_index is None:
                        return False, "当前确认弹窗不支持自由文本回复，请点选按钮选项"
                else:
                    return False, "必须选择选项或输入回复内容"

            handle.interaction_choice = (clean_opt, clean_opt_ids, clean_text)
            handle.interaction_event.set()
            handle.wakeup_event.set()
            return True, ""

    def _write_keystrokes(
        self,
        master_fd: int,
        parsed: ParsedTuiInteraction,
        opt_id: str | None,
        text: str,
        opt_ids: list[str] | None = None,
    ) -> None:
        if opt_id == "cancel":
            os.write(master_fd, b"\x1b")
            return

        if parsed.multi_select:
            desired: set[int] = {
                parsed.option_indices[oid]
                for oid in (opt_ids or [])
                if oid in parsed.option_indices
            }
            to_toggle = sorted(desired ^ set(parsed.checked_indices))
            cur = parsed.selected_index
            for target_idx in to_toggle:
                delta = target_idx - cur
                if delta > 0:
                    os.write(master_fd, b"\x1b[B" * delta)
                    time.sleep(0.04)
                elif delta < 0:
                    os.write(master_fd, b"\x1b[A" * (-delta))
                    time.sleep(0.04)
                os.write(master_fd, b" ")
                time.sleep(0.06)
                cur = target_idx
            if text and parsed.writein_index is not None:
                delta = parsed.writein_index - cur
                if delta > 0:
                    os.write(master_fd, b"\x1b[B" * delta)
                    time.sleep(0.04)
                elif delta < 0:
                    os.write(master_fd, b"\x1b[A" * (-delta))
                    time.sleep(0.04)
                os.write(master_fd, b"\r")
                time.sleep(0.25)
                # Empirically verified: Enter inside multi-select Write-in immediately submits
                # checked options + custom text; do NOT send an extra trailing Enter.
                os.write(master_fd, text.encode("utf-8") + b"\r")
                return
            # Avoid accidentally opening Write-in... when submitting checkboxes with cursor on Write-in
            if (
                parsed.writein_index is not None
                and cur == parsed.writein_index
                and parsed.option_indices
            ):
                safe_idx = min(parsed.option_indices.values())
                delta = safe_idx - cur
                if delta > 0:
                    os.write(master_fd, b"\x1b[B" * delta)
                elif delta < 0:
                    os.write(master_fd, b"\x1b[A" * (-delta))
                time.sleep(0.04)
                cur = safe_idx
            os.write(master_fd, b"\r")
            return

        if opt_id is None and text and parsed.writein_index is not None:
            delta = parsed.writein_index - parsed.selected_index
            seq = (b"\x1b[B" * delta) if delta > 0 else (b"\x1b[A" * (-delta))
            os.write(master_fd, seq + b"\r")
            time.sleep(0.25)
            os.write(master_fd, text.encode("utf-8") + b"\r")
            return

        if opt_id is not None and opt_id in parsed.option_indices:
            target_idx = parsed.option_indices[opt_id]
            delta = target_idx - parsed.selected_index
            seq = (b"\x1b[B" * delta) if delta > 0 else (b"\x1b[A" * (-delta))
            os.write(master_fd, seq + b"\r")

    def start_waiting_observer(
        self,
        session_id: str,
        workspace: str,
        on_interaction_change: Callable[[str, dict[str, Any] | None], None] | None = None,
    ) -> bool:
        """Start an on-demand background observer for a desktop-initiated waiting session.

        Attaches a temporary PTY long enough to parse the exact prompt (single/multi-select/permission),
        detaches after ``observer_idle_detach_sec`` to free RAM, and re-attaches automatically if the
        user responds from mobile later.
        """
        sid = validate_session_id(session_id)
        if not workspace or not os.path.isdir(workspace):
            return False
        agy_path = shutil.which(self.agy_bin)
        if not agy_path:
            return False

        handle = _SharedTurnHandle(session_id=sid)
        now = time.monotonic()
        with self._lock:
            if sid in self._active or sid in self._observers:
                return False
            if len(self._observers) >= self.max_active_observers:
                return False
            if self._observer_backoff_until.get(sid, 0.0) > now:
                return False
            self._observers[sid] = handle

        t = threading.Thread(
            target=self._observe_waiting_loop,
            args=(sid, workspace, agy_path, handle, on_interaction_change),
            name=f"bridge-wait-{sid[:8]}",
            daemon=True,
        )
        t.start()
        return True

    def _observe_waiting_loop(
        self,
        sid: str,
        workspace: str,
        agy_path: str,
        handle: _SharedTurnHandle,
        on_interaction_change: Callable[[str, dict[str, Any] | None], None] | None,
    ) -> None:
        master_fd: int | None = None
        proc: subprocess.Popen[bytes] | None = None
        pty_buf = bytearray()
        last_emitted_req_id: str | None = None
        last_emitted_step: int | None = None
        active_parsed: ParsedTuiInteraction | None = None
        resolved_req_until: dict[str, float] = {}
        backoff_sec: float | None = None
        parse_attach_attempts = 0
        cached_ask_step: int | None = None
        cached_ask_qs: list[dict[str, Any]] | None = None
        pty_slot_held = False
        pty_dirty = False

        def get_ask_questions(cur_step: int, force: bool = False) -> list[dict[str, Any]] | None:
            nonlocal cached_ask_step, cached_ask_qs
            if force or cached_ask_step != cur_step:
                cached_ask_qs = read_pending_ask_question(sid, brain_dir=self.brain_dir)
                cached_ask_step = cur_step
            return cached_ask_qs

        def detach_pty() -> None:
            nonlocal proc, master_fd, pty_slot_held, pty_dirty
            if proc is not None:
                _terminate_pty_process(proc, master_fd)
                proc = None
                master_fd = None
            elif master_fd is not None:
                try:
                    os.close(master_fd)
                except OSError:
                    pass
                master_fd = None
            pty_buf.clear()
            pty_dirty = False
            if pty_slot_held:
                pty_slot_held = False
                try:
                    self._observer_pty_sem.release()
                except ValueError:
                    pass

        def attach_pty(max_wait_sec: float = 30.0) -> bool:
            nonlocal proc, master_fd, pty_slot_held, pty_dirty
            detach_pty()
            wait_deadline = time.monotonic() + max_wait_sec
            while not handle.shutdown_event.is_set() and time.monotonic() < wait_deadline:
                if self._observer_pty_sem.acquire(timeout=0.4):
                    pty_slot_held = True
                    break
            if not pty_slot_held:
                return False
            try:
                proc, master_fd = _spawn_pty_client([agy_path, "--server", "-r", sid], workspace)
                pty_dirty = True
                return True
            except Exception:
                detach_pty()
                raise

        try:
            start_ts = time.monotonic()
            if not attach_pty():
                backoff_sec = 10.0
                return
            parse_attach_attempts = 1
            attached_since = time.monotonic()
            waiting_since: float | None = attached_since
            last_pty_data_ts = attached_since
            last_db_ts = float("-inf")
            row: dict[str, Any] | None = None
            cleared_since: float | None = None

            while not handle.shutdown_event.is_set():
                now = time.monotonic()
                if now - start_ts > OBSERVER_MAX_WAIT_SEC:
                    backoff_sec = 60.0
                    break

                if master_fd is not None:
                    try:
                        ready, _, _ = select.select([master_fd], [], [], 0.2)
                    except (OSError, ValueError):
                        ready = []
                    if ready:
                        try:
                            chunk = os.read(master_fd, 65536)
                            if chunk:
                                pty_buf.extend(chunk)
                                last_pty_data_ts = time.monotonic()
                                pty_dirty = True
                                if len(pty_buf) > MAX_PTY_BUFFER_BYTES:
                                    del pty_buf[: len(pty_buf) - MAX_PTY_BUFFER_BYTES]
                        except OSError:
                            pass
                    if pty_buf and _TRUST_PROMPT_MARKER in strip_ansi(bytes(pty_buf)):
                        logger.warning(
                            "Desktop waiting observer hit untrusted workspace prompt for %s; detaching with 300s backoff",
                            sid,
                        )
                        backoff_sec = 300.0
                        break
                    if proc is not None and proc.poll() is not None:
                        detach_pty()
                else:
                    handle.wakeup_event.wait(DETACHED_POLL_SEC)
                    handle.wakeup_event.clear()
                    if handle.shutdown_event.is_set():
                        break

                now = time.monotonic()

                # Poll SQLite state
                if proc is None or (now - last_db_ts) >= ATTACHED_DB_POLL_SEC:
                    polled = _read_session_db_state(sid, db_path=self.db_path)
                    last_db_ts = now
                    if polled is not _DB_READ_ERROR:
                        row = polled if isinstance(polled, dict) else None

                if row is None or not row["has_waiting_steps"]:
                    if cleared_since is None:
                        cleared_since = now
                    elif (now - cleared_since) >= IDLE_CONFIRM_SEC:
                        break
                    continue
                cleared_since = None

                cur_step = int(row.get("step_count", 0))

                # Detect step advancement while waiting (e.g. desktop answered one prompt & entered another)
                if (
                    last_emitted_req_id is not None
                    and last_emitted_step is not None
                    and cur_step != last_emitted_step
                ):
                    with handle.lock:
                        handle.pending_parsed = None
                        handle.interaction_choice = None
                        handle.interaction_event.clear()
                    last_emitted_req_id = None
                    last_emitted_step = None
                    active_parsed = None
                    waiting_since = now
                    parse_attach_attempts = 0
                    pty_dirty = True
                    if on_interaction_change:
                        on_interaction_change(sid, None)

                # Deliver queued mobile reply (re-attaching PTY on demand if detached for RAM savings)
                if handle.interaction_event.is_set() and active_parsed is not None:
                    with handle.lock:
                        if handle.shutdown_event.is_set():
                            break
                        choice = handle.interaction_choice
                        handle.interaction_choice = None
                        handle.pending_parsed = None
                        handle.interaction_event.clear()
                    if choice is not None:
                        opt_id, opt_ids, reply_text = choice
                        target_parsed = active_parsed
                        ask_qs = get_ask_questions(cur_step, force=True)
                        if proc is None or proc.poll() is not None:
                            logger.info(
                                "Re-attaching PTY on demand to deliver mobile reply for desktop waiting session=%s",
                                sid,
                            )
                            if not attach_pty(max_wait_sec=OBSERVER_REATTACH_TIMEOUT_SEC):
                                logger.warning(
                                    "Timed out acquiring observer PTY slot to deliver reply for %s",
                                    sid,
                                )
                                last_emitted_req_id = None
                                last_emitted_step = None
                                active_parsed = None
                                waiting_since = time.monotonic()
                                if on_interaction_change:
                                    on_interaction_change(sid, None)
                                continue
                            attached_since = time.monotonic()
                            reattach_deadline = attached_since + OBSERVER_REATTACH_TIMEOUT_SEC
                            while time.monotonic() < reattach_deadline and not handle.shutdown_event.is_set():
                                if master_fd is None:
                                    break
                                r_list, _, _ = select.select([master_fd], [], [], 0.2)
                                if r_list:
                                    try:
                                        ch = os.read(master_fd, 65536)
                                        if ch:
                                            pty_buf.extend(ch)
                                    except OSError:
                                        break
                                if opt_id == "cancel":
                                    if strip_ansi(bytes(pty_buf)).strip():
                                        break
                                else:
                                    probe_latest = parse_tui_interaction(
                                        bytes(pty_buf),
                                        sid,
                                        step_count=cur_step,
                                        ask_questions=ask_qs,
                                    )
                                    if (
                                        probe_latest is not None
                                        and probe_latest.request_id == target_parsed.request_id
                                    ):
                                        break

                        if handle.shutdown_event.is_set() or master_fd is None:
                            break

                        if (
                            opt_id != "cancel"
                            and not target_parsed.request_id.startswith("tui-fallback-")
                        ):
                            latest = parse_tui_interaction(
                                bytes(pty_buf),
                                sid,
                                step_count=cur_step,
                                ask_questions=ask_qs,
                            )
                            if latest is None or latest.request_id != target_parsed.request_id:
                                logger.warning(
                                    "Desktop observer prompt changed/unparseable before write for %s (%s -> %s); aborting",
                                    sid,
                                    target_parsed.request_id,
                                    latest.request_id if latest is not None else None,
                                )
                                last_emitted_req_id = None
                                last_emitted_step = None
                                active_parsed = None
                                waiting_since = time.monotonic()
                                pty_dirty = True
                                if latest is None and on_interaction_change:
                                    on_interaction_change(sid, None)
                                continue
                            target_parsed = latest

                        try:
                            self._write_keystrokes(
                                master_fd, target_parsed, opt_id, reply_text, opt_ids=opt_ids
                            )
                        except OSError as exc:
                            logger.warning("Desktop observer write failed for %s: %s", sid, exc)
                            backoff_sec = 30.0
                            break
                        resolved_req_until[target_parsed.request_id] = (
                            time.monotonic() + RESOLVED_REQ_COOLDOWN_SEC
                        )
                        last_emitted_req_id = None
                        last_emitted_step = None
                        active_parsed = None
                        parse_attach_attempts = 0
                        waiting_since = time.monotonic()
                        attached_since = waiting_since
                        pty_buf.clear()
                        pty_dirty = True
                        if on_interaction_change:
                            on_interaction_change(sid, None)
                        time.sleep(0.3)
                    continue

                # Ensure PTY is attached when no prompt is emitted yet
                if last_emitted_req_id is None and (proc is None or proc.poll() is not None):
                    if parse_attach_attempts >= 2:
                        logger.warning(
                            "Desktop waiting observer PTY exited repeatedly for %s; backing off 60s",
                            sid,
                        )
                        backoff_sec = 60.0
                        break
                    if not attach_pty():
                        backoff_sec = 15.0
                        break
                    parse_attach_attempts += 1
                    attached_since = time.monotonic()
                    waiting_since = attached_since
                    last_pty_data_ts = attached_since
                    continue

                # Parse while attached: initial emission, upgrade out of tui-fallback-*, or live desktop transitions
                if proc is not None and (
                    last_emitted_req_id is None
                    or last_emitted_req_id.startswith("tui-fallback-")
                    or pty_dirty
                ):
                    if waiting_since is None:
                        waiting_since = now
                    pty_quiescent = (
                        (now - last_pty_data_ts) >= _TUI_QUIESCENCE_SEC
                        or (now - waiting_since) >= 1.0
                    )
                    if pty_quiescent:
                        parsed = parse_tui_interaction(
                            bytes(pty_buf),
                            sid,
                            step_count=cur_step,
                            ask_questions=get_ask_questions(cur_step),
                        )
                        pty_dirty = False
                        if (
                            parsed is None
                            and last_emitted_req_id is None
                            and (now - waiting_since) >= 3.0
                        ):
                            fallback_id = f"tui-fallback-{cur_step}-{int(waiting_since)}"
                            parsed = ParsedTuiInteraction(
                                request_id=fallback_id,
                                interaction={
                                    "requestId": fallback_id,
                                    "kind": "permission",
                                    "title": "本机 agy 终端正在等待确认",
                                    "detail": "未能安全解析具体选项，为防止误批高危操作，请到电脑终端手动确认，或在此点击跳过/拒绝。",
                                    "options": [
                                        {"id": "cancel", "label": "跳过 / 拒绝 (Esc)", "kind": "reject"},
                                    ],
                                },
                                option_indices={},
                                selected_index=0,
                                writein_index=None,
                            )
                        if parsed is not None and resolved_req_until.get(parsed.request_id, 0.0) <= now:
                            is_new_card = parsed.request_id != last_emitted_req_id
                            state_changed = (
                                active_parsed is None
                                or parsed.checked_indices != active_parsed.checked_indices
                                or parsed.selected_index != active_parsed.selected_index
                            )
                            if is_new_card or state_changed:
                                with handle.lock:
                                    if handle.shutdown_event.is_set() or handle.interaction_event.is_set():
                                        continue
                                    handle.pending_parsed = parsed
                                    if is_new_card:
                                        handle.interaction_choice = None
                                        handle.interaction_event.clear()
                                active_parsed = parsed
                                if is_new_card:
                                    last_emitted_req_id = parsed.request_id
                                    last_emitted_step = cur_step
                                    parse_attach_attempts = 0
                                    attached_since = now
                                    if on_interaction_change:
                                        on_interaction_change(sid, parsed.interaction)

                # Unconditional Detach-After-Parse / Idle RAM guard: NEVER keep temporary PTY alive indefinitely
                if self.detach_after_submit and proc is not None:
                    idle_attached = now - attached_since
                    if last_emitted_req_id is not None and idle_attached >= self.observer_idle_detach_sec:
                        logger.info(
                            "Detached passive waiting observer PTY for session=%s after %.1fs idle (keeping prompt cached)",
                            sid,
                            idle_attached,
                        )
                        detach_pty()
                    elif last_emitted_req_id is None and idle_attached >= max(
                        self.observer_idle_detach_sec, 15.0
                    ):
                        logger.warning(
                            "Detaching unparsed/suppressed passive observer PTY for %s after %.1fs; backing off 30s",
                            sid,
                            idle_attached,
                        )
                        detach_pty()
                        backoff_sec = 30.0
                        break
        except Exception as exc:
            logger.debug("Desktop waiting observer exited with error for %s: %s", sid, exc)
            backoff_sec = 60.0
        finally:
            detach_pty()
            with self._lock:
                if self._observers.get(sid) is handle:
                    self._observers.pop(sid, None)
                if backoff_sec is not None:
                    self._observer_backoff_until[sid] = time.monotonic() + backoff_sec
                elif not handle.shutdown_event.is_set():
                    self._observer_backoff_until.pop(sid, None)
                skip_clear = handle.shutdown_event.is_set() or (sid in self._active)
            if last_emitted_req_id is not None and on_interaction_change and not skip_clear:
                try:
                    on_interaction_change(sid, None)
                except Exception:
                    pass

    def run_prompt(
        self,
        session_id: str,
        workspace: str,
        prompt: str,
        mode: str = "accept-edits",
        on_interaction_change: Callable[[str, dict[str, Any] | None], None] | None = None,
        on_turn_tick: Callable[[str], None] | None = None,
        is_pre_cancelled: Callable[[], bool] | None = None,
    ) -> tuple[bool, str]:
        sid = validate_session_id(session_id)
        if mode not in ALLOWED_MODES:
            return False, f"不允许的执行模式: {mode!r}（仅允许 accept-edits 或 plan）"
        if not workspace or not os.path.isdir(workspace):
            return False, f"会话工作目录不存在或不可访问: {workspace!r}"

        agy_path = shutil.which(self.agy_bin)
        if not agy_path:
            return False, f"未在 PATH 中找到 {self.agy_bin} 可执行文件"

        # Abort BEFORE spawning PTY if cancel arrived during server/lock discovery
        if is_pre_cancelled is not None and is_pre_cancelled():
            return False, "指令在启动前已被取消"

        # Stop any passive desktop waiting observer before taking active ownership of sid
        self.stop_waiting_observer(sid)

        raw_before = _read_session_db_state(sid, db_path=self.db_path)
        before_state = raw_before if isinstance(raw_before, dict) else {}
        initial_steps = int(before_state.get("step_count", 0))
        initial_mod = str(before_state.get("last_modified_time", ""))

        master_fd: int | None = None
        proc: subprocess.Popen[bytes] | None = None
        handle: _SharedTurnHandle | None = None
        last_emitted_req_id: str | None = None
        active_parsed: ParsedTuiInteraction | None = None
        pty_buf = bytearray()

        def detach_pty() -> None:
            nonlocal proc, master_fd
            if proc is not None:
                _terminate_pty_process(proc, master_fd)
                proc = None
                master_fd = None
            elif master_fd is not None:
                try:
                    os.close(master_fd)
                except OSError:
                    pass
                master_fd = None
            pty_buf.clear()

        def attach_pty(argv: list[str]) -> None:
            nonlocal proc, master_fd
            detach_pty()
            proc, master_fd = _spawn_pty_client(argv, workspace)

        try:
            handle = _SharedTurnHandle(session_id=sid)
            with self._lock:
                if sid in self._active:
                    return False, "该会话已有正在执行的远程指令"
                self._active[sid] = handle

            if is_pre_cancelled is not None and is_pre_cancelled():
                handle.cancel_event.set()
                return False, "指令在启动前已被取消"

            submit_argv = [
                agy_path,
                "--server",
                "-r",
                sid,
                "--mode",
                mode,
                f"--prompt-interactive={prompt}",
            ]
            reattach_argv = [agy_path, "--server", "-r", sid, "--mode", mode]
            attach_pty(submit_argv)

            start_ts = time.monotonic()
            saw_started = False
            idle_since: float | None = None
            cancel_sent_ts: float | None = None
            cancel_attach_ts: float | None = None
            last_esc_ts: float | None = None
            last_tick_ts = start_ts
            last_db_ts = float("-inf")
            last_pty_data_ts = start_ts
            row: dict[str, Any] | None = None
            waiting_since: float | None = None
            resolved_req_until: dict[str, float] = {}
            cached_ask_step: int | None = None
            cached_ask_qs: list[dict[str, Any]] | None = None

            while True:
                now = time.monotonic()
                if now - start_ts > self.turn_timeout_sec:
                    return False, "共享终端会话轮次执行超时"

                # Graceful daemon shutdown: detach cleanly without cancelling running shared-server turn,
                # unless the user explicitly requested cancel before shutdown.
                if handle.shutdown_event.is_set():
                    detach_pty()
                    if handle.cancel_event.is_set():
                        return False, "已取消当前轮次"
                    return (
                        (True, "detached_on_shutdown")
                        if saw_started
                        else (False, "bridge_shutdown")
                    )

                # Drain available PTY bytes when attached, or sleep interruptibly when detached
                if master_fd is not None:
                    try:
                        ready, _, _ = select.select([master_fd], [], [], 0.2)
                    except (OSError, ValueError):
                        ready = []
                    if ready:
                        try:
                            chunk = os.read(master_fd, 65536)
                            if chunk:
                                pty_buf.extend(chunk)
                                last_pty_data_ts = time.monotonic()
                                if len(pty_buf) > MAX_PTY_BUFFER_BYTES:
                                    del pty_buf[: len(pty_buf) - MAX_PTY_BUFFER_BYTES]
                        except OSError:
                            pass

                    # Check workspace trust block unconditionally whenever PTY is attached
                    if pty_buf and _TRUST_PROMPT_MARKER in strip_ansi(bytes(pty_buf)):
                        return (
                            False,
                            "该工作目录尚未在本机 agy 中设为信任目录，请先在电脑终端执行一次 agy 确认信任后再从移动端操作",
                        )
                else:
                    handle.wakeup_event.wait(DETACHED_POLL_SEC)
                    handle.wakeup_event.clear()
                    if handle.shutdown_event.is_set():
                        if handle.cancel_event.is_set():
                            return False, "已取消当前轮次"
                        return (
                            (True, "detached_on_shutdown")
                            if saw_started
                            else (False, "bridge_shutdown")
                        )

                now = time.monotonic()

                # Handle explicit user cancellation (re-attach on demand if currently detached)
                if handle.cancel_event.is_set():
                    polled_cancel = _read_session_db_state(sid, db_path=self.db_path)
                    if polled_cancel is not _DB_READ_ERROR:
                        row = polled_cancel if isinstance(polled_cancel, dict) else None
                    if not saw_started or (
                        row and not row["not_fully_idle"] and not row["has_waiting_steps"]
                    ):
                        return False, "已取消当前轮次"

                    if proc is None or proc.poll() is not None:
                        attach_pty(reattach_argv)
                        cancel_attach_ts = now
                        cancel_sent_ts = None
                        last_esc_ts = None
                        continue

                    # Wait for visible TUI screen output (or 1.0s fallback) before sending first Esc
                    ready_for_esc = (
                        cancel_attach_ts is None
                        or bool(strip_ansi(bytes(pty_buf)).strip())
                        or (now - cancel_attach_ts) >= 1.0
                    )
                    if ready_for_esc and master_fd is not None:
                        if last_esc_ts is None or (now - last_esc_ts) >= 1.2:
                            if cancel_sent_ts is None:
                                cancel_sent_ts = now
                            last_esc_ts = now
                            try:
                                os.write(master_fd, b"\x1b")
                            except OSError:
                                pass

                    if cancel_sent_ts is not None and (now - cancel_sent_ts) >= CANCEL_GRACE_SEC:
                        return False, "已取消当前轮次"
                    continue

                # Poll SQLite state (throttled while PTY is attached, every wake when detached)
                if proc is None or (now - last_db_ts) >= ATTACHED_DB_POLL_SEC:
                    polled = _read_session_db_state(sid, db_path=self.db_path)
                    last_db_ts = now
                    if polled is not _DB_READ_ERROR:
                        row = polled if isinstance(polled, dict) else None
                        if row and (
                            row["not_fully_idle"]
                            or row["has_waiting_steps"]
                            or row["step_count"] > initial_steps
                            or (initial_mod and row["last_modified_time"] != initial_mod)
                        ):
                            saw_started = True

                # Process exited while attached
                if proc is not None and proc.poll() is not None:
                    polled_exit = _read_session_db_state(sid, db_path=self.db_path)
                    if polled_exit is not _DB_READ_ERROR:
                        row = polled_exit if isinstance(polled_exit, dict) else None
                    if saw_started and row and not row["not_fully_idle"] and not row["has_waiting_steps"]:
                        return True, "end_turn"
                    if saw_started and row and row["not_fully_idle"] and not row["has_waiting_steps"]:
                        # Shared server is still running fine; transition smoothly to detached monitoring
                        detach_pty()
                    else:
                        tail_clean, _ = redact_text(strip_ansi(bytes(pty_buf))[-400:], max_chars=300)
                        return False, f"共享 agy 客户端提前退出 (code={proc.returncode}): {tail_clean}"

                if not saw_started:
                    if now - start_ts > self.startup_timeout_sec:
                        return False, "等待共享 agy server 启动会话轮次超时"
                    continue

                # Periodic mid-turn tick to stream completed transcript steps to mobile UI
                if on_turn_tick is not None and (now - last_tick_ts) >= TURN_TICK_INTERVAL_SEC:
                    last_tick_ts = now
                    try:
                        on_turn_tick(sid)
                    except Exception as exc:
                        logger.debug("on_turn_tick failed for %s: %s", sid, exc)

                # Waiting step (permission or ask_question): ensure PTY is attached on demand
                if row and row["has_waiting_steps"]:
                    idle_since = None
                    if waiting_since is None:
                        waiting_since = now

                    if proc is None:
                        logger.info(
                            "Session %s entered waiting state; re-attaching temporary PTY on demand",
                            sid,
                        )
                        attach_pty(reattach_argv)
                        waiting_since = now
                        last_pty_data_ts = now
                        continue

                    # Consume any already-submitted mobile choice BEFORE reparsing/overwriting pending_parsed
                    cur_step = int(row.get("step_count", 0))
                    if handle.interaction_event.is_set() and active_parsed is not None:
                        ask_qs = read_pending_ask_question(sid, brain_dir=self.brain_dir)
                        cached_ask_step = cur_step
                        cached_ask_qs = ask_qs
                        with handle.lock:
                            if handle.cancel_event.is_set() or handle.shutdown_event.is_set():
                                continue
                            choice = handle.interaction_choice
                            handle.interaction_choice = None
                            handle.pending_parsed = None
                            handle.interaction_event.clear()
                        if choice is not None and master_fd is not None:
                            opt_id, opt_ids, reply_text = choice
                            target_parsed = active_parsed
                            # Re-verify current PTY prompt immediately before writing non-Esc keystrokes (fail-closed)
                            if (
                                opt_id != "cancel"
                                and not target_parsed.request_id.startswith("tui-fallback-")
                            ):
                                latest = parse_tui_interaction(
                                    bytes(pty_buf),
                                    sid,
                                    step_count=cur_step,
                                    ask_questions=ask_qs,
                                )
                                if latest is None or latest.request_id != target_parsed.request_id:
                                    logger.warning(
                                        "TUI prompt changed or became unparseable before keystroke write for %s (%s -> %s); aborting write",
                                        sid,
                                        target_parsed.request_id,
                                        latest.request_id if latest is not None else None,
                                    )
                                    last_emitted_req_id = None
                                    active_parsed = None
                                    if latest is None and on_interaction_change:
                                        on_interaction_change(sid, None)
                                    continue
                                target_parsed = latest
                            try:
                                self._write_keystrokes(
                                    master_fd, target_parsed, opt_id, reply_text, opt_ids=opt_ids
                                )
                            except OSError as exc:
                                return False, f"写入共享终端交互响应失败: {exc}"
                            resolved_req_until[target_parsed.request_id] = (
                                time.monotonic() + RESOLVED_REQ_COOLDOWN_SEC
                            )
                            last_emitted_req_id = None
                            active_parsed = None
                            waiting_since = None
                            pty_buf.clear()
                            if on_interaction_change:
                                on_interaction_change(sid, None)
                            time.sleep(0.3)
                        continue

                    # Wait briefly for PTY redraw quiescence so half-rendered TUI frames aren't emitted
                    pty_quiescent = (
                        (now - last_pty_data_ts) >= _TUI_QUIESCENCE_SEC
                        or (now - waiting_since) >= 1.0
                    )
                    if pty_quiescent and cached_ask_step != cur_step:
                        cached_ask_qs = read_pending_ask_question(sid, brain_dir=self.brain_dir)
                        cached_ask_step = cur_step
                    parsed = (
                        parse_tui_interaction(
                            bytes(pty_buf),
                            sid,
                            step_count=cur_step,
                            ask_questions=cached_ask_qs,
                        )
                        if pty_quiescent
                        else None
                    )
                    if parsed is None and (now - waiting_since) >= 3.0:
                        # Fail-closed fallback: NEVER synthesize a blind Enter/Allow button
                        fallback_id = f"tui-fallback-{int(row.get('step_count', 0))}-{int(waiting_since)}"
                        parsed = ParsedTuiInteraction(
                            request_id=fallback_id,
                            interaction={
                                "requestId": fallback_id,
                                "kind": "permission",
                                "title": "本机 agy 终端正在等待确认",
                                "detail": "未能安全解析具体选项，为防止误批高危操作，请到电脑终端手动确认，或在此点击跳过/拒绝。",
                                "options": [
                                    {"id": "cancel", "label": "跳过 / 拒绝 (Esc)", "kind": "reject"},
                                ],
                            },
                            option_indices={},
                            selected_index=0,
                            writein_index=None,
                        )

                    if parsed is not None and resolved_req_until.get(parsed.request_id, 0.0) <= now:
                        if last_emitted_req_id != parsed.request_id:
                            with handle.lock:
                                if (
                                    handle.cancel_event.is_set()
                                    or handle.shutdown_event.is_set()
                                    or handle.interaction_event.is_set()
                                ):
                                    continue
                                handle.pending_parsed = parsed
                                handle.interaction_choice = None
                                handle.interaction_event.clear()
                            last_emitted_req_id = parsed.request_id
                            active_parsed = parsed
                            if on_interaction_change:
                                on_interaction_change(sid, parsed.interaction)
                    continue

                # Waiting step cleared (either answered from mobile or directly in local terminal)
                if resolved_req_until:
                    resolved_req_until.clear()
                if last_emitted_req_id is not None or active_parsed is not None:
                    with handle.lock:
                        handle.pending_parsed = None
                        handle.interaction_choice = None
                        handle.interaction_event.clear()
                    last_emitted_req_id = None
                    active_parsed = None
                    waiting_since = None
                    if on_interaction_change:
                        on_interaction_change(sid, None)

                # Key RAM optimization: once server accepted turn and no waiting prompt is active,
                # detach temporary PTY + duplicate MCP child processes immediately!
                if (
                    self.detach_after_submit
                    and proc is not None
                    and row is not None
                    and row["not_fully_idle"]
                    and not row["has_waiting_steps"]
                ):
                    logger.info(
                        "Detached temporary agy PTY for session=%s after %.2fs; monitoring shared server",
                        sid,
                        now - start_ts,
                    )
                    detach_pty()
                    continue

                # Turn completion check with short stability window
                if row and not row["not_fully_idle"] and not row["has_waiting_steps"]:
                    if idle_since is None:
                        idle_since = now
                    elif (now - idle_since) >= IDLE_CONFIRM_SEC:
                        return True, "end_turn"
                else:
                    idle_since = None
        except Exception as exc:
            logger.exception("SharedServerExecutor run_prompt failed for %s", sid)
            return False, str(exc)
        finally:
            if handle is not None:
                with self._lock:
                    if self._active.get(sid) is handle:
                        self._active.pop(sid, None)
            if last_emitted_req_id is not None and on_interaction_change:
                try:
                    on_interaction_change(sid, None)
                except Exception:
                    pass
            detach_pty()
