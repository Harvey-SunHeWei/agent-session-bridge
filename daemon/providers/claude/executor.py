"""Claude Code headless `-p --resume --output-format stream-json` executor with conflict guard."""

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

from core.models import make_session_key
from core.redactor import (
    MAX_CONTENT_CHARS,
    MAX_TOOL_OUTPUT_CHARS,
    redact_text,
)
from providers.claude.store import (
    SESSIONS_DIR,
    find_active_claude_pid,
    summarize_tool_use,
    validate_session_id,
)

logger = logging.getLogger("bridge.claude.executor")

# Strict fail-closed mode allowlist — NEVER allow bypassPermissions / dangerously-skip-permissions / auto
MODE_TO_PERMISSION_MODE: dict[str, str] = {
    "accept-edits": "acceptEdits",
    "plan": "plan",
}

DraftUpdateFn = Callable[[str, dict[str, Any] | None], None]
TurnTickFn = Callable[[str], None]
PreCancelCheck = Callable[[], bool]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _clean_env() -> dict[str, str]:
    """Strip bridge/antigravity secrets so claude and spawned tools cannot read BRIDGE_API_KEY."""
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("BRIDGE_")
        and not k.startswith("ANTIGRAVITY_")
        and k != "CLAUDECODE"
    }


def resolve_claude_bin(claude_bin: str = "claude") -> str | None:
    """Resolve executable `claude` binary cleanly without shell expansion."""
    raw = (claude_bin or "claude").strip()
    if not raw:
        raw = "claude"

    # Explicit path (absolute or containing separator): verify directly, never fallback silently
    if os.path.isabs(raw) or os.sep in raw or (os.altsep and os.altsep in raw):
        p = Path(raw)
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        return None

    found = shutil.which(raw)
    if found and os.access(found, os.X_OK):
        return found

    if raw == "claude":
        for candidate in (
            Path("/usr/bin/claude"),
            Path.home() / ".local" / "bin" / "claude",
            Path("/usr/local/bin/claude"),
        ):
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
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
    grace_sec: float = 3.0,
) -> None:
    """
    Terminate the entire process group (pgid == proc.pid via start_new_session=True),
    even if direct child exited while grandchildren still hold stdout/stderr pipes.
    """
    pgid = proc.pid
    try:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass

        deadline = time.monotonic() + max(0.2, grace_sec)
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
        logger.debug("Claude process group teardown error", exc_info=True)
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


class _ActiveClaudeTurn:
    """Thread-safe cancellation & process-group handle for one active Claude turn."""

    def __init__(self, native_id: str, proc: subprocess.Popen[str], grace_sec: float = 3.0) -> None:
        self.native_id = native_id
        self.proc = proc
        self.pid = proc.pid
        self._grace_sec = max(0.2, grace_sec)
        self._lock = threading.Lock()
        self._cancelled = False
        self._reaped = threading.Event()

    def is_cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def mark_reaped(self) -> None:
        self._reaped.set()

    def request_cancel(self) -> None:
        with self._lock:
            if self._cancelled:
                return
            self._cancelled = True

        def _cancel_worker() -> None:
            pgid = self.proc.pid
            if self._reaped.is_set():
                return
            try:
                os.killpg(pgid, signal.SIGTERM)
            except ProcessLookupError:
                return
            except Exception:
                logger.debug("SIGTERM failed for claude pgid=%d", pgid, exc_info=True)

            if self._reaped.wait(timeout=self._grace_sec):
                return
            if self.proc.poll() is None or _pgid_alive(pgid):
                logger.warning(
                    "Claude process group %d ignored SIGTERM for session=%s; escalating SIGKILL",
                    pgid,
                    self.native_id,
                )
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

        threading.Thread(target=_cancel_worker, daemon=True).start()


def _extract_tool_result_preview(content: Any) -> str:
    if isinstance(content, str):
        raw = content.strip()
    elif isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str) and item.strip():
                parts.append(item.strip())
            elif isinstance(item, dict) and item.get("type") == "text":
                txt = str(item.get("text") or "").strip()
                if txt:
                    parts.append(txt)
        raw = "\n".join(parts).strip()
    elif content is not None:
        raw = str(content).strip()
    else:
        raw = ""
    if not raw:
        return ""
    clean, _ = redact_text(raw, max_chars=MAX_TOOL_OUTPUT_CHARS)
    return clean


class ClaudeExecutor:
    """Executes prompts against existing Claude Code sessions via `-p --resume --output-format stream-json`."""

    def __init__(
        self,
        claude_bin: str = "claude",
        on_draft_update: DraftUpdateFn | None = None,
        on_turn_tick: TurnTickFn | None = None,
        sessions_dir: Path = SESSIONS_DIR,
        proc_root: Path = Path("/proc"),
        draft_interval_sec: float = 0.7,
        turn_tick_interval_sec: float = 2.5,
        cancel_grace_sec: float = 3.0,
    ) -> None:
        self.claude_bin = claude_bin or "claude"
        self._on_draft_update = on_draft_update
        self._on_turn_tick = on_turn_tick
        self.sessions_dir = sessions_dir
        self.proc_root = proc_root
        self.draft_interval_sec = max(0.05, float(draft_interval_sec))
        self.turn_tick_interval_sec = max(0.2, float(turn_tick_interval_sec))
        self.cancel_grace_sec = max(0.2, float(cancel_grace_sec))

        self._lock = threading.Lock()
        self._active: dict[str, _ActiveClaudeTurn] = {}

    def resolve_bin(self) -> str | None:
        return resolve_claude_bin(self.claude_bin)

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

    def find_conflicting_pid(self, native_id: str) -> int | None:
        """Detect an active external Claude process holding/running `native_id`."""
        with self._lock:
            managed_pids = {h.pid for h in self._active.values()}
        return find_active_claude_pid(
            native_id,
            sessions_dir=self.sessions_dir,
            proc_root=self.proc_root,
            exclude_pids=managed_pids,
        )

    def run_prompt(
        self,
        native_id: str,
        workspace: str,
        prompt_text: str,
        mode: str = "accept-edits",
        command_id: str = "",
        timeout_sec: float = 1800.0,
        is_pre_cancelled: PreCancelCheck | None = None,
    ) -> tuple[bool, str]:
        """Resume an existing Claude session in non-interactive stream-json mode (fail-closed)."""
        try:
            sid = validate_session_id(native_id)
        except ValueError as exc:
            return False, str(exc)

        mapped_mode = MODE_TO_PERMISSION_MODE.get(mode)
        if mapped_mode is None:
            return False, f"不允许的远程执行模式: {mode!r}（仅支持 accept-edits / plan）"

        if not prompt_text or not prompt_text.strip():
            return False, "指令内容为空"

        if not workspace or not Path(workspace).is_dir():
            return False, f"会话工作区目录不存在或不可访问，已拒绝执行: {workspace!r}"

        bin_path = self.resolve_bin()
        if not bin_path:
            return False, "本机未找到 claude 可执行文件"

        if is_pre_cancelled and is_pre_cancelled():
            return False, "指令在启动前已取消"

        if self.is_running(sid):
            return False, "该 Claude 会话已有正在执行的远程轮次"

        # Active-session conflict guard: prevent history fork when desktop Claude owns this session
        conflict_pid = self.find_conflicting_pid(sid)
        if conflict_pid is not None:
            logger.warning(
                "Refusing remote prompt on claude session=%s locked by active PID=%d",
                sid,
                conflict_pid,
            )
            return (
                False,
                f"检测到本机 Claude Code 进程 (PID {conflict_pid}) 正在活跃占用会话 {sid}，"
                f"为避免历史分叉已拒绝远程续写。请先退出桌面端对应 Claude 终端后再重试。",
            )

        argv = [
            bin_path,
            "-p",
            "--resume",
            sid,
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--permission-mode",
            mapped_mode,
            "--",
            prompt_text,
        ]

        try:
            proc = subprocess.Popen(
                argv,
                cwd=workspace,
                env=_clean_env(),
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError as exc:
            clean_err, _ = redact_text(str(exc), max_chars=400)
            return False, f"启动 claude 进程失败: {clean_err}"

        handle = _ActiveClaudeTurn(sid, proc, grace_sec=self.cancel_grace_sec)
        with self._lock:
            if sid in self._active:
                handle.mark_reaped()
                _kill_process_group(proc, grace_sec=self.cancel_grace_sec)
                return False, "该 Claude 会话已有正在执行的远程轮次"
            self._active[sid] = handle

        # Close race window if cancelled right before registration completed
        if is_pre_cancelled and is_pre_cancelled():
            handle.mark_reaped()
            with self._lock:
                self._active.pop(sid, None)
            _kill_process_group(proc, grace_sec=self.cancel_grace_sec)
            return False, "指令在启动前已取消"

        stdout_q: queue.Queue[str | None] = queue.Queue()
        stderr_tail: collections.deque[str] = collections.deque(maxlen=40)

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
                        stderr_tail.append(stripped[:500])
                        logger.debug("[claude stderr] %s", stripped[:300])
            except Exception:
                pass

        out_thread = threading.Thread(target=_stdout_reader, daemon=True)
        err_thread = threading.Thread(target=_stderr_drainer, daemon=True)
        out_thread.start()
        err_thread.start()

        session_key = make_session_key("claude", sid)
        clean_prompt, _ = redact_text(prompt_text.strip(), max_chars=20000)

        committed_turns: list[str] = []
        committed_msg_ids: dict[str, int] = {}
        current_delta: list[str] = []
        current_stream_msg_id = ""
        tools_map: dict[str, dict[str, Any]] = {}
        tools_order: list[str] = []
        last_flush = 0.0
        last_tick = time.monotonic()
        dirty = False
        seen_error_msg = ""

        def build_current_md() -> str:
            parts = [p for p in committed_turns if p]
            delta_txt = "".join(current_delta).strip()
            if delta_txt:
                parts.append(delta_txt)
            return "\n\n".join(parts).strip()

        def flush_draft(status: str = "streaming", force: bool = False) -> None:
            nonlocal last_flush, dirty
            if self._on_draft_update is None:
                dirty = False
                return
            now_mono = time.monotonic()
            if not force and (now_mono - last_flush) < self.draft_interval_sec:
                return
            clean_md, _ = redact_text(build_current_md(), max_chars=MAX_CONTENT_CHARS)
            tools_list = [dict(tools_map[tid]) for tid in tools_order[:50]]
            self._on_draft_update(
                session_key,
                {
                    "commandId": command_id or None,
                    "promptText": clean_prompt,
                    "contentMd": clean_md,
                    "tools": tools_list,
                    "status": status,
                    "updatedAt": _now_iso(),
                },
            )
            last_flush = now_mono
            dirty = False

        def register_tool(tu_id: str, item: dict[str, Any]) -> None:
            key = tu_id or f"tc-{len(tools_order)}"
            if key not in tools_map:
                tools_order.append(key)
                tools_map[key] = item
            else:
                existing = tools_map[key]
                existing["name"] = item.get("name") or existing.get("name") or "tool"
                if item.get("summary"):
                    existing["summary"] = item["summary"]
                if existing.get("status") not in ("done", "error"):
                    existing["status"] = item.get("status") or "running"

        def commit_text_turn(msg_id: str, full_text: str) -> None:
            nonlocal current_delta, current_stream_msg_id
            delta_txt = "".join(current_delta).strip()
            chosen = full_text.strip() or delta_txt
            current_delta = []
            if msg_id:
                current_stream_msg_id = msg_id
            if not chosen:
                return
            if msg_id and msg_id in committed_msg_ids:
                idx = committed_msg_ids[msg_id]
                prev = committed_turns[idx]
                if chosen != prev and chosen not in prev:
                    committed_turns[idx] = f"{prev}\n\n{chosen}"
                elif len(chosen) > len(prev):
                    committed_turns[idx] = chosen
            else:
                if msg_id:
                    committed_msg_ids[msg_id] = len(committed_turns)
                committed_turns.append(chosen)

        try:
            # Push initial streaming draft immediately so mobile shows prompt + live indicator
            flush_draft("streaming", force=True)

            deadline = time.monotonic() + timeout_sec
            cancel_seen_at: float | None = None

            while time.monotonic() < deadline:
                now_mono = time.monotonic()
                if handle.is_cancelled():
                    if cancel_seen_at is None:
                        cancel_seen_at = now_mono
                    elif now_mono - cancel_seen_at >= self.cancel_grace_sec + 2.0:
                        return False, "已取消当前轮次"

                if (
                    self._on_turn_tick is not None
                    and (now_mono - last_tick) >= self.turn_tick_interval_sec
                ):
                    last_tick = now_mono
                    try:
                        self._on_turn_tick(session_key)
                    except Exception:
                        logger.debug("on_turn_tick failed for %s", session_key, exc_info=True)

                remaining = min(0.2, max(0.01, deadline - now_mono))
                try:
                    raw_line = stdout_q.get(timeout=remaining)
                except queue.Empty:
                    if dirty:
                        flush_draft("streaming")
                    continue

                if raw_line is None:
                    rc = proc.poll()
                    if rc is None:
                        try:
                            rc = proc.wait(timeout=2.0)
                        except subprocess.TimeoutExpired:
                            rc = -1
                    if handle.is_cancelled():
                        return False, "已取消当前轮次"
                    if seen_error_msg:
                        clean_err, _ = redact_text(seen_error_msg, max_chars=800)
                        return False, clean_err
                    if rc == 0:
                        if dirty:
                            flush_draft("streaming", force=True)
                        return True, "end_turn"
                    tail_txt = " | ".join(list(stderr_tail)[-3:])
                    clean_tail, _ = redact_text(tail_txt, max_chars=600)
                    return False, f"claude 进程异常退出 (code={rc}) {clean_tail}".strip()

                line = raw_line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict):
                    continue

                ev_type = str(ev.get("type") or "")

                if ev_type == "stream_event":
                    inner = ev.get("event")
                    if not isinstance(inner, dict):
                        continue
                    itype = str(inner.get("type") or "")
                    if itype == "message_start":
                        msg_meta = inner.get("message")
                        new_mid = str(msg_meta.get("id") or "") if isinstance(msg_meta, dict) else ""
                        if current_delta and new_mid != current_stream_msg_id:
                            commit_text_turn(current_stream_msg_id, "")
                        current_stream_msg_id = new_mid
                    elif itype == "content_block_start":
                        cblock = inner.get("content_block")
                        if isinstance(cblock, dict):
                            btype = str(cblock.get("type") or "")
                            if btype == "tool_use":
                                tu_id = str(cblock.get("id") or "")
                                register_tool(tu_id, summarize_tool_use(cblock, initial_status="running"))
                                dirty = True
                            elif btype == "text":
                                init_txt = str(cblock.get("text") or "")
                                if init_txt:
                                    current_delta.append(init_txt)
                                    dirty = True
                    elif itype == "content_block_delta":
                        delta = inner.get("delta")
                        if isinstance(delta, dict) and delta.get("type") == "text_delta":
                            chunk = str(delta.get("text") or "")
                            if chunk:
                                current_delta.append(chunk)
                                dirty = True

                elif ev_type == "assistant":
                    msg_obj = ev.get("message")
                    if isinstance(msg_obj, dict):
                        mid = str(msg_obj.get("id") or "")
                        content = msg_obj.get("content")
                        text_parts: list[str] = []
                        if isinstance(content, str) and content.strip():
                            text_parts.append(content.strip())
                        elif isinstance(content, list):
                            for blk in content:
                                if not isinstance(blk, dict):
                                    continue
                                btype = str(blk.get("type") or "")
                                if btype == "text":
                                    txt = str(blk.get("text") or "").strip()
                                    if txt:
                                        text_parts.append(txt)
                                elif btype == "tool_use":
                                    tu_id = str(blk.get("id") or "")
                                    register_tool(tu_id, summarize_tool_use(blk, initial_status="running"))
                                    dirty = True
                        if text_parts:
                            commit_text_turn(mid, "\n\n".join(text_parts))
                            dirty = True

                elif ev_type == "user":
                    msg_obj = ev.get("message")
                    content = msg_obj.get("content") if isinstance(msg_obj, dict) else None
                    if isinstance(content, list):
                        for blk in content:
                            if not isinstance(blk, dict) or blk.get("type") != "tool_result":
                                continue
                            tu_id = str(blk.get("tool_use_id") or "")
                            is_err = bool(blk.get("is_error"))
                            preview = _extract_tool_result_preview(blk.get("content"))
                            target = tools_map.get(tu_id)
                            if target is None and tools_order:
                                # Fallback to earliest still-running tool
                                for tid in tools_order:
                                    if tools_map[tid].get("status") == "running":
                                        target = tools_map[tid]
                                        break
                            if target is not None:
                                target["status"] = "error" if is_err else "done"
                                if preview:
                                    target["outputPreview"] = preview
                                dirty = True

                elif ev_type == "error":
                    err_obj = ev.get("error")
                    if isinstance(err_obj, dict):
                        seen_error_msg = str(
                            err_obj.get("message") or err_obj.get("type") or "Claude 执行错误"
                        )
                    else:
                        seen_error_msg = str(ev.get("message") or err_obj or "Claude 执行错误")

                elif ev_type == "result":
                    if handle.is_cancelled():
                        return False, "已取消当前轮次"
                    subtype = str(ev.get("subtype") or "success")
                    is_err = bool(ev.get("is_error")) or subtype.startswith("error")
                    res_text = ev.get("result")
                    if isinstance(res_text, str) and res_text.strip() and not build_current_md():
                        commit_text_turn("", res_text.strip())
                        dirty = True
                    if is_err:
                        err_parts: list[str] = []
                        if isinstance(res_text, str) and res_text.strip():
                            err_parts.append(res_text.strip())
                        raw_errs = ev.get("errors")
                        if isinstance(raw_errs, list):
                            err_parts.extend(str(e).strip() for e in raw_errs if str(e).strip())
                        err_msg = " | ".join(err_parts) or seen_error_msg or f"Claude 执行失败 ({subtype})"
                        clean_err, _ = redact_text(err_msg, max_chars=800)
                        return False, clean_err
                    if dirty:
                        flush_draft("streaming", force=True)
                    # Allow Claude Code to finish flushing JSONL, Stop hooks, MCP shutdown,
                    # and removing ~/.claude/sessions/<pid>.json before process-group cleanup.
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
                    return True, subtype

                if dirty:
                    flush_draft("streaming")

            return False, "单轮执行超时"
        except Exception as exc:
            logger.exception("Claude execution error for session %s", sid)
            clean_err, _ = redact_text(str(exc), max_chars=600)
            return False, clean_err
        finally:
            handle.mark_reaped()
            with self._lock:
                self._active.pop(sid, None)
            _kill_process_group(
                proc,
                reader_threads=(out_thread, err_thread),
                grace_sec=self.cancel_grace_sec,
            )
