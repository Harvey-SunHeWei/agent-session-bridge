"""Subprocess executor for Cursor CLI (`cursor-agent --resume ... --print --output-format stream-json`)."""

from __future__ import annotations

import collections
import json
import logging
import os
import queue
import shutil
import signal
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from core.models import ALLOWED_MODES
from core.redactor import (
    MAX_CONTENT_CHARS,
    MAX_TOOL_OUTPUT_CHARS,
    MAX_TOOL_SUMMARY_CHARS,
    redact_text,
)
from providers.cursor.store import summarize_tool_use, validate_session_id

logger = logging.getLogger("bridge.provider.cursor.executor")

MISSING_CLI_DETAIL = "未安装可用的 cursor-agent CLI（仅支持浏览已有 CLI 记录）"

DraftUpdateFn = Callable[[str, dict[str, Any] | None], None]
TurnTickFn = Callable[[str], None]
PreCancelFn = Callable[[], bool]


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _clean_env() -> dict[str, str]:
    """Strip BRIDGE_* and ANTIGRAVITY_* vars so child agent/tools never see daemon secrets."""
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("BRIDGE_") and not k.startswith("ANTIGRAVITY_")
    }


def _is_valid_executable(candidate: str | Path | None) -> str | None:
    """Return path only if realpath is an existing regular file and executable (rejects dangling symlinks)."""
    if not candidate:
        return None
    path_str = str(candidate).strip()
    if not path_str:
        return None
    try:
        real = os.path.realpath(path_str)
    except OSError:
        return None
    if not os.path.isfile(real):
        return None
    if not os.access(path_str, os.X_OK) or not os.access(real, os.X_OK):
        return None
    return path_str


def resolve_cursor_bin(
    cursor_bin: str = "cursor-agent",
    home_dir: Path | None = None,
    search_path: str | None = None,
) -> str | None:
    """Resolve an executable `cursor-agent` binary while rejecting dangling symlinks.

    Resolution order:
    1. If `cursor_bin` is an explicit path (contains separator), validate ONLY that path.
    2. Otherwise probe:
       - `shutil.which(cursor_bin)`
       - `shutil.which("cursor-agent")`
       - `shutil.which("agent")`
       - `~/.local/bin/cursor-agent`
       - `~/.local/bin/agent`
       - newest executable `~/.local/share/cursor-agent/versions/*/cursor-agent`
    """
    raw = (cursor_bin or "cursor-agent").strip()
    if os.path.isabs(raw) or "/" in raw or "\\" in raw:
        return _is_valid_executable(raw)

    home = home_dir if home_dir is not None else Path.home()
    path_env = search_path if search_path is not None else os.environ.get("PATH")

    seen: set[str] = set()
    which_names: list[str] = []
    for name in (raw, "cursor-agent", "agent"):
        if name and name not in seen:
            seen.add(name)
            which_names.append(name)

    for name in which_names:
        found = shutil.which(name, path=path_env)
        valid = _is_valid_executable(found)
        if valid:
            return valid

    for candidate in (
        home / ".local" / "bin" / "cursor-agent",
        home / ".local" / "bin" / "agent",
    ):
        valid = _is_valid_executable(candidate)
        if valid:
            return valid

    versions_dir = home / ".local" / "share" / "cursor-agent" / "versions"
    if versions_dir.is_dir():
        candidates: list[tuple[int, str, str]] = []
        try:
            for ver_entry in os.scandir(versions_dir):
                bin_cand = Path(ver_entry.path) / "cursor-agent"
                valid = _is_valid_executable(bin_cand)
                if not valid:
                    continue
                try:
                    mtime_ns = os.stat(os.path.realpath(valid)).st_mtime_ns
                except OSError:
                    mtime_ns = 0
                candidates.append((mtime_ns, ver_entry.name, valid))
        except OSError:
            pass
        if candidates:
            candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
            return candidates[0][2]

    return None


def _pgid_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _kill_process_group(
    proc: subprocess.Popen[str],
    reader_threads: tuple[threading.Thread, ...] = (),
) -> None:
    """Terminate the entire process group safely and close pipes only after reader threads exit."""
    pgid = proc.pid
    try:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if proc.poll() is not None and not _pgid_alive(pgid):
                break
            time.sleep(0.05)

        if proc.poll() is None or _pgid_alive(pgid):
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                pass
        else:
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
    except Exception:
        logger.debug("Cursor process group teardown error", exc_info=True)
    finally:
        for t in reader_threads:
            t.join(timeout=2.0)
        alive_readers = any(t.is_alive() for t in reader_threads)
        if not alive_readers:
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass


class _ActiveCursorTurn:
    def __init__(self, native_id: str, proc: subprocess.Popen[str]) -> None:
        self.native_id = native_id
        self.proc = proc
        self._lock = threading.Lock()
        self._cancelled = False
        self._reaped = threading.Event()

    def mark_reaped(self) -> None:
        self._reaped.set()

    def is_cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def request_cancel(self) -> None:
        with self._lock:
            if self._cancelled:
                return
            self._cancelled = True

        def _escalate() -> None:
            pgid = self.proc.pid
            if self._reaped.is_set():
                return
            try:
                os.killpg(pgid, signal.SIGTERM)
            except ProcessLookupError:
                return
            if self._reaped.wait(timeout=3.0):
                return
            if self.proc.poll() is None or _pgid_alive(pgid):
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

        threading.Thread(target=_escalate, daemon=True).start()


def build_cursor_argv(
    bin_path: str,
    native_id: str,
    prompt_text: str,
    mode: str = "accept-edits",
) -> list[str]:
    """Build strict allowlisted argv for Cursor CLI (NEVER passes --force/--yolo/skip flags)."""
    uid = validate_session_id(native_id)
    if mode not in ALLOWED_MODES:
        raise ValueError(f"不允许的远程执行模式: {mode}")
    argv = [
        bin_path,
        "--resume",
        uid,
        "--print",
        "--output-format",
        "stream-json",
    ]
    if mode == "plan":
        argv.extend(["--mode", "plan"])
    argv.extend(["--", prompt_text])
    return argv


def _extract_stream_tool_call(event: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """Normalize Cursor CLI `type == 'tool_call'` stream-json events into bridge ToolCallItem."""
    call_id = str(event.get("call_id") or event.get("id") or "")
    subtype = str(event.get("subtype") or "").lower()
    raw_tc = event.get("tool_call")

    status = "running" if subtype == "started" else "done"
    name = str(event.get("name") or "")
    summary = ""
    output_preview = ""

    if isinstance(raw_tc, dict) and raw_tc:
        # Cursor stream-json uses typed wrapper keys like shellToolCall / readToolCall / editToolCall
        tc_key = next(iter(raw_tc.keys()))
        tc_body = raw_tc.get(tc_key)
        if not name:
            name = tc_key[:-8] if tc_key.endswith("ToolCall") and len(tc_key) > 8 else tc_key
        if isinstance(tc_body, dict):
            args = tc_body.get("args") if isinstance(tc_body.get("args"), dict) else {}
            if not args and isinstance(tc_body.get("input"), dict):
                args = tc_body["input"]
            summarized = summarize_tool_use({"name": name, "input": args}, initial_status=status)
            name = summarized["name"]
            summary = str(summarized.get("summary") or "")

            result = tc_body.get("result")
            if isinstance(result, dict):
                if "error" in result or result.get("rejected"):
                    status = "error"
                    err_val = result.get("error") or result.get("rejected")
                    output_preview = (
                        json.dumps(err_val, ensure_ascii=False)
                        if isinstance(err_val, (dict, list))
                        else str(err_val)
                    )
                elif "success" in result:
                    status = "done"
                    succ = result.get("success")
                    if isinstance(succ, dict):
                        txt = succ.get("stdout") or succ.get("output") or succ.get("content") or ""
                        output_preview = str(txt) if txt else ""
                    elif isinstance(succ, str):
                        output_preview = succ
            elif isinstance(result, str) and result:
                output_preview = result
    else:
        inp = event.get("input") if isinstance(event.get("input"), dict) else {}
        if not inp and isinstance(event.get("args"), dict):
            inp = event["args"]
        summarized = summarize_tool_use(
            {"name": name or "tool", "input": inp},
            initial_status=status,
        )
        name = summarized["name"]
        summary = str(summarized.get("summary") or "")
        if event.get("status"):
            status = str(event["status"])[:24]
        raw_out = event.get("output") or event.get("result")
        if raw_out is not None:
            output_preview = (
                json.dumps(raw_out, ensure_ascii=False)
                if isinstance(raw_out, (dict, list))
                else str(raw_out)
            )

    if not name:
        return None
    item: dict[str, Any] = {"name": name[:64], "status": status[:24]}
    if summary:
        clean_sum, _ = redact_text(summary, max_chars=MAX_TOOL_SUMMARY_CHARS)
        if clean_sum:
            item["summary"] = clean_sum
    if output_preview:
        clean_out, _ = redact_text(output_preview, max_chars=MAX_TOOL_OUTPUT_CHARS)
        if clean_out:
            item["outputPreview"] = clean_out
    return call_id or f"tc-{name}", item


class CursorSessionExecutor:
    """Manages Cursor CLI subprocess runs with live draft streaming and process-group cancellation."""

    def __init__(
        self,
        cursor_bin: str = "cursor-agent",
        home_dir: Path | None = None,
        search_path: str | None = None,
        on_draft_update: DraftUpdateFn | None = None,
        on_turn_tick: TurnTickFn | None = None,
    ) -> None:
        self.cursor_bin = cursor_bin or "cursor-agent"
        self._home_dir = home_dir
        self._search_path = search_path
        self._on_draft_update = on_draft_update
        self._on_turn_tick = on_turn_tick
        self._lock = threading.Lock()
        self._active: dict[str, _ActiveCursorTurn] = {}

    def resolve_bin(self) -> str | None:
        return resolve_cursor_bin(
            cursor_bin=self.cursor_bin,
            home_dir=self._home_dir,
            search_path=self._search_path,
        )

    def is_running(self, native_id: str) -> bool:
        with self._lock:
            return native_id in self._active

    def active_count(self) -> int:
        with self._lock:
            return len(self._active)

    def cancel(self, native_id: str) -> bool:
        with self._lock:
            handle = self._active.get(native_id)
        if handle is None:
            return False
        handle.request_cancel()
        return True

    def detach_all(self) -> None:
        with self._lock:
            handles = list(self._active.values())
        for h in handles:
            h.request_cancel()

    def run_prompt(
        self,
        native_id: str,
        workspace: str,
        prompt_text: str,
        mode: str = "accept-edits",
        command_id: str = "",
        timeout_sec: float = 1800.0,
        is_pre_cancelled: PreCancelFn | None = None,
    ) -> tuple[bool, str]:
        """Resume an existing Cursor CLI session via `--print --output-format stream-json`."""
        try:
            uid = validate_session_id(native_id)
        except ValueError as exc:
            return False, str(exc)

        if mode not in ALLOWED_MODES:
            return False, f"不允许的远程执行模式: {mode}"

        bin_path = self.resolve_bin()
        if not bin_path:
            return False, MISSING_CLI_DETAIL

        if is_pre_cancelled and is_pre_cancelled():
            return False, "指令在启动前已被取消"

        try:
            argv = build_cursor_argv(bin_path, uid, prompt_text, mode=mode)
        except ValueError as exc:
            return False, str(exc)

        run_cwd = workspace if (workspace and Path(workspace).is_dir()) else None

        try:
            proc = subprocess.Popen(
                argv,
                cwd=run_cwd,
                env=_clean_env(),
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        except OSError as exc:
            return False, f"启动 cursor-agent 失败: {exc}"

        handle = _ActiveCursorTurn(uid, proc)
        with self._lock:
            self._active[uid] = handle

        # Close pre-cancel race window immediately after registration
        if is_pre_cancelled and is_pre_cancelled():
            handle.mark_reaped()
            with self._lock:
                self._active.pop(uid, None)
            _kill_process_group(proc)
            return False, "指令在启动前已被取消"

        stdout_q: queue.Queue[str | None] = queue.Queue()
        stderr_tail: collections.deque[str] = collections.deque(maxlen=30)

        def _stdout_reader() -> None:
            assert proc.stdout is not None
            try:
                for line in proc.stdout:
                    stdout_q.put(line)
            except Exception:
                pass
            finally:
                stdout_q.put(None)

        def _stderr_drainer() -> None:
            assert proc.stderr is not None
            try:
                for line in proc.stderr:
                    stripped = line.rstrip()
                    if stripped:
                        stderr_tail.append(stripped)
                        logger.debug("[cursor-agent stderr] %s", stripped[:300])
            except Exception:
                pass

        out_thread = threading.Thread(target=_stdout_reader, daemon=True)
        err_thread = threading.Thread(target=_stderr_drainer, daemon=True)
        out_thread.start()
        err_thread.start()

        clean_prompt, _ = redact_text(prompt_text, max_chars=20000)
        chunks: list[str] = []
        tools_map: dict[str, dict[str, Any]] = {}
        tools_order: list[str] = []
        last_flush = 0.0
        last_tick = time.monotonic()
        dirty = False

        def flush_draft(status: str = "streaming") -> None:
            nonlocal last_flush, dirty
            if self._on_draft_update is None:
                dirty = False
                last_flush = time.monotonic()
                return
            raw_md = "".join(chunks).strip()
            clean_md, _ = redact_text(raw_md, max_chars=MAX_CONTENT_CHARS)
            tools_list = [tools_map[tid] for tid in tools_order[:50]]
            self._on_draft_update(
                uid,
                {
                    "commandId": command_id or None,
                    "promptText": clean_prompt,
                    "contentMd": clean_md,
                    "tools": tools_list,
                    "status": status,
                    "updatedAt": _now_iso(),
                },
            )
            dirty = False
            last_flush = time.monotonic()

        flush_draft("streaming")

        result_error = ""
        result_seen = False
        result_seen_at: float | None = None
        result_ok = True
        deadline = time.monotonic() + timeout_sec
        cancel_seen_at: float | None = None

        try:
            while time.monotonic() < deadline:
                now_mono = time.monotonic()
                if handle.is_cancelled():
                    if cancel_seen_at is None:
                        cancel_seen_at = now_mono
                    elif now_mono - cancel_seen_at >= 5.0:
                        return False, "已取消当前轮次"

                remaining = min(0.3, max(0.01, deadline - now_mono))
                try:
                    raw_line = stdout_q.get(timeout=remaining)
                except queue.Empty:
                    if dirty and (time.monotonic() - last_flush) >= 0.5:
                        flush_draft("streaming")
                    if self._on_turn_tick and (time.monotonic() - last_tick) >= 3.0:
                        last_tick = time.monotonic()
                        try:
                            self._on_turn_tick(uid)
                        except Exception:
                            logger.debug("Cursor mid-turn tick failed", exc_info=True)
                    # Break promptly if CLI exited or terminal result drained (prevent 30m grandchild stdout hang)
                    if proc.poll() is not None:
                        break
                    if result_seen and result_seen_at is not None and (time.monotonic() - result_seen_at) >= 0.35:
                        break
                    continue

                if raw_line is None:
                    break

                line = raw_line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict):
                    continue

                ev_type = str(ev.get("type") or "").lower()
                if ev_type == "assistant":
                    msg = ev.get("message") if isinstance(ev.get("message"), dict) else ev
                    content = msg.get("content")
                    text_segs: list[str] = []
                    if isinstance(content, str) and content:
                        text_segs.append(content)
                    elif isinstance(content, list):
                        for blk in content:
                            if not isinstance(blk, dict):
                                continue
                            btype = str(blk.get("type") or "").lower()
                            if btype == "text" and isinstance(blk.get("text"), str):
                                text_segs.append(blk["text"])
                            elif btype == "tool_use":
                                tc_id = str(blk.get("id") or f"tc-{len(tools_order)}")
                                item = summarize_tool_use(blk, initial_status="running")
                                if tc_id not in tools_map:
                                    tools_order.append(tc_id)
                                tools_map[tc_id] = item
                                dirty = True
                    if text_segs:
                        piece = "".join(text_segs)
                        current_all = "".join(chunks)
                        if current_all and piece.startswith(current_all):
                            chunks = [piece]
                        elif piece and piece != current_all:
                            chunks.append(piece)
                        dirty = True

                elif ev_type in ("content_block_delta", "delta"):
                    delta_obj = ev.get("delta") if isinstance(ev.get("delta"), dict) else ev
                    delta_txt = str(delta_obj.get("text") or "")
                    if delta_txt:
                        chunks.append(delta_txt)
                        dirty = True

                elif ev_type == "tool_call":
                    parsed_tc = _extract_stream_tool_call(ev)
                    if parsed_tc is not None:
                        tc_id, item = parsed_tc
                        if tc_id not in tools_map:
                            tools_order.append(tc_id)
                            tools_map[tc_id] = item
                        else:
                            tools_map[tc_id].update(item)
                        dirty = True

                elif ev_type == "result":
                    result_seen = True
                    result_seen_at = time.monotonic()
                    subtype = str(ev.get("subtype") or "").lower()
                    is_err = bool(ev.get("is_error")) or subtype == "error"
                    if is_err:
                        result_ok = False
                        err_msg = ev.get("error") or ev.get("result") or "cursor-agent 返回错误"
                        result_error = str(err_msg)
                    else:
                        result_ok = True
                        res_text = ev.get("result")
                        if isinstance(res_text, str) and res_text.strip() and not chunks:
                            chunks.append(res_text)
                            dirty = True

                elif ev_type == "error":
                    result_seen = True
                    result_seen_at = time.monotonic()
                    result_ok = False
                    err_obj = ev.get("error")
                    if isinstance(err_obj, dict):
                        result_error = str(err_obj.get("message") or err_obj)
                    else:
                        result_error = str(err_obj or ev.get("message") or "cursor-agent 执行出错")

                if dirty and (time.monotonic() - last_flush) >= 0.5:
                    flush_draft("streaming")
            else:
                return False, "单轮执行超时"

            if dirty:
                flush_draft("done" if (result_ok and not handle.is_cancelled()) else "error")

            if handle.is_cancelled():
                return False, "已取消当前轮次"

            try:
                rc = proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                rc = proc.poll()

            if handle.is_cancelled():
                return False, "已取消当前轮次"

            if result_seen and not result_ok:
                clean_err, _ = redact_text(result_error or "cursor-agent 返回错误", max_chars=800)
                return False, clean_err

            if rc != 0:
                tail_txt = " | ".join(list(stderr_tail)[-3:])
                err_detail = f"cursor-agent 退出异常 (code={rc}) {tail_txt}".strip()
                clean_err, _ = redact_text(err_detail, max_chars=800)
                return False, clean_err

            return True, "end_turn"
        except Exception as exc:
            logger.exception("Cursor CLI execution error for session %s", uid)
            return False, str(exc)
        finally:
            handle.mark_reaped()
            with self._lock:
                self._active.pop(uid, None)
            _kill_process_group(proc, reader_threads=(out_thread, err_thread))
