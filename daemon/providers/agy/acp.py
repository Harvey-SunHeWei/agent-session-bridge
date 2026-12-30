"""Controller for driving existing local agy sessions via `agy acp` (JSON-RPC stdio)."""

from __future__ import annotations

import collections
import json
import logging
import os
import queue
import signal
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from providers.agy.store import validate_session_id
from core.redactor import (
    MAX_CONTENT_CHARS,
    MAX_TOOL_OUTPUT_CHARS,
    MAX_TOOL_SUMMARY_CHARS,
    redact_text,
)

logger = logging.getLogger("bridge.acp")

ALLOWED_REMOTE_MODES = frozenset({"accept-edits", "plan"})

DraftUpdateFn = Callable[[str, dict[str, Any] | None], None]
InteractionFn = Callable[[str, dict[str, Any] | None], None]


def _clean_env() -> dict[str, str]:
    """Strip Antigravity internal vars and bridge secrets so agent/tools cannot read BRIDGE_API_KEY."""
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("ANTIGRAVITY_") and not k.startswith("BRIDGE_")
    }


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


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
    """
    Always terminate the entire process group (pgid == proc.pid due to start_new_session=True),
    even when the direct child already exited while grandchildren still hold stdout/stderr pipes.
    Never call TextIOWrapper.close() across threads while a reader thread is still blocked.
    """
    pgid = proc.pid
    try:
        # 1. Always signal entire process group with SIGTERM (covers grandchildren after parent exit)
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass

        # 2. Wait up to 3s for both direct child and any grandchildren in the process group to exit
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if proc.poll() is not None and not _pgid_alive(pgid):
                break
            time.sleep(0.05)

        # 3. Escalate to SIGKILL if direct child or any grandchild is still alive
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
        logger.debug("Process group teardown error", exc_info=True)
    finally:
        # Join reader threads AFTER process group is gone so pipes hit EOF cleanly
        for t in reader_threads:
            t.join(timeout=2.0)
        alive_readers = any(t.is_alive() for t in reader_threads)
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except Exception:
                pass
        if not alive_readers:
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass


class ActiveTurnHandle:
    """Thread-safe controller for one active ACP turn (cancel & permission callbacks)."""

    def __init__(self, session_id: str, proc: subprocess.Popen[str]) -> None:
        self.session_id = session_id
        self.proc = proc
        self._stdin_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._cancelled = False
        self._pending_request_id: str | None = None
        self._pending_option_ids: set[str] = set()
        self._pending_decision: dict[str, Any] | None = None
        self._pending_event = threading.Event()
        self._reaped = threading.Event()
        self.had_active_interaction = False

    def mark_reaped(self) -> None:
        self._reaped.set()

    def is_cancelled(self) -> bool:
        with self._state_lock:
            return self._cancelled

    def send_json(self, obj: dict[str, Any]) -> None:
        with self._stdin_lock:
            if self.proc.stdin is not None and self.proc.poll() is None:
                self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
                self.proc.stdin.flush()

    def begin_interaction(self, request_id: str, option_ids: set[str]) -> bool:
        """Register pending permission request atomically; returns False if already cancelled."""
        with self._state_lock:
            if self._cancelled:
                return False
            self._pending_request_id = request_id
            self._pending_option_ids = set(option_ids)
            self._pending_decision = None
            self._pending_event.clear()
            self.had_active_interaction = True
            return True

    def wait_interaction(self, timeout_sec: float = 600.0) -> tuple[bool, dict[str, Any]]:
        deadline = time.monotonic() + timeout_sec
        answered = False
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if self._pending_event.wait(timeout=min(0.5, remaining)):
                answered = True
                break
            if self.proc.poll() is not None:
                break
        with self._state_lock:
            decision = dict(self._pending_decision or {})
            if self._cancelled:
                decision["cancelled"] = True
            self._pending_request_id = None
            self._pending_option_ids = set()
            self._pending_decision = None
            return answered, decision

    def resolve_interaction(
        self, request_id: str, option_id: str | None, _text: str | None
    ) -> tuple[bool, str]:
        with self._state_lock:
            if self._cancelled:
                return False, "当前执行轮次已中止"
            if self._pending_request_id != request_id:
                return False, "该交互确认已失效或已结束"
            if not isinstance(option_id, str) or option_id not in self._pending_option_ids:
                return False, "无效的权限确认选项，请点选卡片中的按钮"
            self._pending_decision = {"optionId": option_id}
            self._pending_event.set()
            return True, ""

    def request_cancel(self) -> None:
        with self._state_lock:
            if self._cancelled:
                return
            self._cancelled = True
            self._pending_decision = {"cancelled": True}
            self._pending_event.set()

        # Dispatch JSON-RPC cancel + escalation off the caller thread so main loop never blocks;
        # exit immediately once teardown claims the process group to prevent signaling a recycled PGID.
        def _cancel_worker() -> None:
            try:
                self.send_json(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/cancel",
                        "params": {"sessionId": self.session_id},
                    }
                )
            except Exception:
                logger.debug("session/cancel write failed for %s", self.session_id)
            if self._reaped.wait(timeout=3.0):
                return
            pgid = self.proc.pid
            if self.proc.poll() is None or _pgid_alive(pgid):
                logger.warning(
                    "ACP process group did not exit after session/cancel for %s; escalating SIGTERM",
                    self.session_id,
                )
                try:
                    os.killpg(pgid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            if self._reaped.wait(timeout=3.0):
                return
            if self.proc.poll() is None or _pgid_alive(pgid):
                logger.warning(
                    "ACP process group ignored SIGTERM for %s; escalating SIGKILL",
                    self.session_id,
                )
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

        threading.Thread(target=_cancel_worker, daemon=True).start()


class AcpSessionExecutor:
    """Runs remote prompt/cancel/permission commands against existing agy sessions via ACP."""

    def __init__(
        self,
        on_draft_update: DraftUpdateFn,
        on_interaction_change: InteractionFn,
        command_argv: list[str] | None = None,
    ) -> None:
        self._on_draft_update = on_draft_update
        self._on_interaction_change = on_interaction_change
        self._command_argv = command_argv or ["agy", "acp"]
        self._lock = threading.Lock()
        self._active: dict[str, ActiveTurnHandle] = {}

    def is_running(self, session_id: str) -> bool:
        with self._lock:
            return session_id in self._active

    def active_count(self) -> int:
        with self._lock:
            return len(self._active)

    def cancel(self, session_id: str) -> bool:
        with self._lock:
            handle = self._active.get(session_id)
        if not handle:
            return False
        handle.request_cancel()
        return True

    def cancel_all(self) -> None:
        with self._lock:
            handles = list(self._active.values())
        for h in handles:
            h.request_cancel()

    def resolve_interaction(
        self,
        session_id: str,
        request_id: str,
        option_id: str | None,
        text: str | None,
    ) -> tuple[bool, str]:
        with self._lock:
            handle = self._active.get(session_id)
        if not handle:
            return False, "该会话当前没有等待中的交互确认"
        return handle.resolve_interaction(request_id, option_id, text)

    def _build_interaction_payload(
        self, request_id: str, params: dict[str, Any]
    ) -> tuple[dict[str, Any], set[str]]:
        tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        raw_title = str(tool_call.get("title") or params.get("title") or "工具权限确认")
        raw_input = tool_call.get("rawInput") or params.get("detail") or ""
        detail_str = (
            json.dumps(raw_input, ensure_ascii=False, indent=2)
            if isinstance(raw_input, (dict, list))
            else str(raw_input)
        )
        clean_title, _ = redact_text(raw_title, max_chars=200)
        clean_detail, _ = redact_text(detail_str, max_chars=800)

        options: list[dict[str, Any]] = []
        valid_ids: set[str] = set()
        raw_opts = params.get("options") if isinstance(params.get("options"), list) else []
        for opt in raw_opts[:10]:
            if not isinstance(opt, dict):
                continue
            oid = str(opt.get("optionId") or opt.get("id") or "")
            raw_label = str(opt.get("name") or opt.get("label") or oid)
            label, _ = redact_text(raw_label, max_chars=120)
            kind = str(opt.get("kind") or "")
            if oid:
                valid_ids.add(oid)
                options.append({"id": oid, "label": label, "kind": kind})

        payload = {
            "requestId": request_id,
            "kind": "permission",
            "title": clean_title,
            "detail": clean_detail,
            "options": options,
        }
        return payload, valid_ids

    def run_prompt(
        self,
        session_id: str,
        workspace: str,
        prompt_text: str,
        mode: str = "accept-edits",
        command_id: str = "",
        timeout_sec: float = 1800.0,
        is_pre_cancelled: Callable[[], bool] | None = None,
        command_argv: list[str] | None = None,
    ) -> tuple[bool, str]:
        """Resume an existing agy session via ACP, enforce mode fail-closed, and stream drafts."""
        try:
            validate_session_id(session_id)
        except ValueError as exc:
            return False, str(exc)

        if mode not in ALLOWED_REMOTE_MODES:
            return False, f"不允许的远程执行模式: {mode}"

        if not workspace or not Path(workspace).is_dir():
            return False, f"本机工作区目录不存在或不可用，已拒绝执行: {workspace!r}"

        if is_pre_cancelled and is_pre_cancelled():
            return False, "指令在启动前已被取消"

        argv = list(command_argv) if command_argv else list(self._command_argv)
        proc = subprocess.Popen(
            argv,
            cwd=workspace,
            env=_clean_env(),
            start_new_session=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        handle = ActiveTurnHandle(session_id, proc)
        with self._lock:
            self._active[session_id] = handle

        # Re-check cancel right AFTER registering handle to close the race window cleanly
        if is_pre_cancelled and is_pre_cancelled():
            handle.mark_reaped()
            with self._lock:
                self._active.pop(session_id, None)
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
                        logger.debug("[acp stderr] %s", stripped[:300])
            except Exception:
                pass

        out_thread = threading.Thread(target=_stdout_reader, daemon=True)
        err_thread = threading.Thread(target=_stderr_drainer, daemon=True)
        out_thread.start()
        err_thread.start()

        req_seq = 0

        def next_id() -> int:
            nonlocal req_seq
            req_seq += 1
            return req_seq

        def wait_rpc_response(target_id: int, wait_timeout: float) -> dict[str, Any]:
            deadline = time.monotonic() + wait_timeout
            while time.monotonic() < deadline:
                if handle.is_cancelled():
                    return {"error": {"message": "已取消当前轮次"}}
                remaining = min(0.25, max(0.01, deadline - time.monotonic()))
                try:
                    raw_line = stdout_q.get(timeout=remaining)
                except queue.Empty:
                    continue
                if raw_line is None:
                    rc = proc.poll()
                    tail_txt = " | ".join(list(stderr_tail)[-3:])
                    return {"error": {"message": f"agy acp 提前退出 (code={rc}) {tail_txt}".strip()}}
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if msg.get("id") == target_id and ("result" in msg or "error" in msg):
                    return msg
            return {"error": {"message": "ACP 握手超时"}}

        try:
            # 1. initialize
            init_id = next_id()
            handle.send_json(
                {
                    "jsonrpc": "2.0",
                    "id": init_id,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": 1,
                        "clientCapabilities": {},
                        "clientInfo": {"name": "agent-session-bridge", "version": "0.2.0"},
                    },
                }
            )
            init_res = wait_rpc_response(init_id, 20.0)
            if "error" in init_res:
                return False, f"ACP initialize 失败: {init_res['error']}"

            # 2. session/resume (fallback session/load)
            resume_id = next_id()
            handle.send_json(
                {
                    "jsonrpc": "2.0",
                    "id": resume_id,
                    "method": "session/resume",
                    "params": {"sessionId": session_id, "cwd": workspace, "mcpServers": []},
                }
            )
            resume_res = wait_rpc_response(resume_id, 25.0)
            if "error" in resume_res:
                load_id = next_id()
                handle.send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": load_id,
                        "method": "session/load",
                        "params": {"sessionId": session_id, "cwd": workspace, "mcpServers": []},
                    }
                )
                load_res = wait_rpc_response(load_id, 30.0)
                if "error" in load_res:
                    return False, f"无法恢复会话 {session_id}: {load_res['error']}"

            # 3. session/set_mode (fail-closed: never run prompt if mode enforcement fails)
            set_mode_id = next_id()
            handle.send_json(
                {
                    "jsonrpc": "2.0",
                    "id": set_mode_id,
                    "method": "session/set_mode",
                    "params": {"sessionId": session_id, "modeId": mode},
                }
            )
            set_mode_res = wait_rpc_response(set_mode_id, 10.0)
            if "error" in set_mode_res:
                return False, f"设置执行模式 {mode} 失败，已中止执行: {set_mode_res['error']}"

            # 4. session/prompt + queue-driven streaming loop
            prompt_id = next_id()
            handle.send_json(
                {
                    "jsonrpc": "2.0",
                    "id": prompt_id,
                    "method": "session/prompt",
                    "params": {
                        "sessionId": session_id,
                        "prompt": [{"type": "text", "text": prompt_text}],
                    },
                }
            )

            clean_prompt, _ = redact_text(prompt_text, max_chars=20000)
            chunks: list[str] = []
            tools_map: dict[str, dict[str, Any]] = {}
            tools_order: list[str] = []
            last_flush = 0.0

            def flush_draft(status: str = "streaming") -> None:
                nonlocal last_flush
                raw_md = "".join(chunks).strip()
                clean_md, _ = redact_text(raw_md, max_chars=MAX_CONTENT_CHARS)
                tools_list = [tools_map[tid] for tid in tools_order[:50]]
                self._on_draft_update(
                    session_id,
                    {
                        "commandId": command_id or None,
                        "promptText": clean_prompt,
                        "contentMd": clean_md,
                        "tools": tools_list,
                        "status": status,
                        "updatedAt": _now_iso(),
                    },
                )
                last_flush = time.monotonic()

            # Push initial draft immediately so mobile shows prompt + streaming bubble in exact order
            flush_draft("streaming")

            deadline = time.monotonic() + timeout_sec
            cancel_seen_at: float | None = None
            while time.monotonic() < deadline:
                now_mono = time.monotonic()
                if handle.is_cancelled():
                    if cancel_seen_at is None:
                        cancel_seen_at = now_mono
                    elif now_mono - cancel_seen_at >= 7.0:
                        return False, "已取消当前轮次"

                remaining = min(0.3, max(0.01, deadline - now_mono))
                try:
                    raw_line = stdout_q.get(timeout=remaining)
                except queue.Empty:
                    if chunks and (time.monotonic() - last_flush) >= 0.8:
                        flush_draft("streaming")
                    continue

                if raw_line is None:
                    rc = proc.poll()
                    tail_txt = " | ".join(list(stderr_tail)[-3:])
                    if handle.is_cancelled():
                        return False, "已取消当前轮次"
                    return False, f"agy acp 进程提前退出 (code={rc}) {tail_txt}".strip()

                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue

                if msg.get("id") == prompt_id and ("result" in msg or "error" in msg):
                    if handle.is_cancelled():
                        return False, "已取消当前轮次"
                    if "error" in msg:
                        return False, str(msg["error"])
                    stop_reason = str(msg.get("result", {}).get("stopReason") or "end_turn")
                    return True, stop_reason

                if "method" in msg and "id" in msg:
                    req_method = str(msg["method"])
                    if req_method == "session/request_permission":
                        req_uuid = str(uuid.uuid4())
                        interaction, valid_option_ids = self._build_interaction_payload(
                            req_uuid, msg.get("params") or {}
                        )
                        if not handle.begin_interaction(req_uuid, valid_option_ids):
                            handle.send_json(
                                {
                                    "jsonrpc": "2.0",
                                    "id": msg["id"],
                                    "result": {"outcome": {"outcome": "cancelled"}},
                                }
                            )
                            continue

                        self._on_interaction_change(session_id, interaction)
                        answered, decision = handle.wait_interaction(timeout_sec=600.0)
                        handle.had_active_interaction = False
                        self._on_interaction_change(session_id, None)

                        opt_id = decision.get("optionId")
                        if (
                            not answered
                            or decision.get("cancelled")
                            or not isinstance(opt_id, str)
                            or opt_id not in valid_option_ids
                        ):
                            handle.send_json(
                                {
                                    "jsonrpc": "2.0",
                                    "id": msg["id"],
                                    "result": {"outcome": {"outcome": "cancelled"}},
                                }
                            )
                        else:
                            handle.send_json(
                                {
                                    "jsonrpc": "2.0",
                                    "id": msg["id"],
                                    "result": {
                                        "outcome": {
                                            "outcome": "selected",
                                            "optionId": opt_id,
                                        }
                                    },
                                }
                            )
                    else:
                        handle.send_json(
                            {
                                "jsonrpc": "2.0",
                                "id": msg["id"],
                                "error": {
                                    "code": -32601,
                                    "message": f"Unsupported client method {req_method}",
                                },
                            }
                        )
                    continue

                if msg.get("method") == "session/update":
                    update = (msg.get("params") or {}).get("update") or {}
                    kind = str(update.get("sessionUpdate") or "")
                    if kind == "agent_message_chunk":
                        content = update.get("content") or {}
                        delta = str(content.get("text") or "")
                        if delta:
                            chunks.append(delta)
                    elif kind in ("tool_call", "tool_call_update"):
                        tc_id = str(update.get("toolCallId") or f"tc-{len(tools_order)}")
                        title = str(update.get("title") or update.get("kind") or "tool")
                        status_val = str(update.get("status") or "running")
                        clean_sum, _ = redact_text(title, max_chars=MAX_TOOL_SUMMARY_CHARS)
                        if tc_id not in tools_map:
                            tools_order.append(tc_id)
                            tools_map[tc_id] = {
                                "name": str(update.get("kind") or "tool")[:128],
                                "summary": clean_sum,
                                "status": status_val[:32],
                            }
                        else:
                            tools_map[tc_id]["status"] = status_val[:32]
                            if clean_sum:
                                tools_map[tc_id]["summary"] = clean_sum
                        raw_out = update.get("rawOutput")
                        if raw_out is not None:
                            out_str = (
                                json.dumps(raw_out, ensure_ascii=False)
                                if isinstance(raw_out, (dict, list))
                                else str(raw_out)
                            )
                            clean_out, _ = redact_text(out_str, max_chars=MAX_TOOL_OUTPUT_CHARS)
                            tools_map[tc_id]["outputPreview"] = clean_out

                    if time.monotonic() - last_flush >= 0.7:
                        flush_draft("streaming")

            return False, "单轮执行超时"
        except Exception as exc:
            logger.exception("ACP execution error for session %s", session_id)
            return False, str(exc)
        finally:
            handle.mark_reaped()
            with self._lock:
                self._active.pop(session_id, None)
            if handle.had_active_interaction:
                handle.had_active_interaction = False
                self._on_interaction_change(session_id, None)
            _kill_process_group(proc, reader_threads=(out_thread, err_thread))
