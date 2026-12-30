"""OpenAI Codex execution engine: shared `codex app-server proxy` JSON-RPC v2 + `codex exec resume` fallback."""

from __future__ import annotations

import base64
import collections
import hashlib
import json
import logging
import os
import queue
import re
import shutil
import signal
import socket
import stat
import struct
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from core.models import ALLOWED_MODES, make_session_key, validate_native_session_id
from core.redactor import (
    MAX_CONTENT_CHARS,
    MAX_TOOL_OUTPUT_CHARS,
    MAX_TOOL_SUMMARY_CHARS,
    redact_text,
)
from providers.codex.store import (
    CODEX_DIR,
    _thread_item_to_tool,
    normalize_app_server_turns,
)

logger = logging.getLogger("bridge.codex.app_server")

DEFAULT_CONTROL_SOCK = CODEX_DIR / "app-server-control" / "app-server-control.sock"
DEFAULT_LOCAL_BIN = Path.home() / ".local" / "bin" / "codex"

DraftUpdateFn = Callable[[str, dict[str, Any] | None], None]
InteractionFn = Callable[[str, dict[str, Any] | None], None]
TurnTickFn = Callable[[str], None]
PreCancelCheck = Callable[[], bool]

_VERSION_NUM_RE = re.compile(r"\d+")
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_WS_MESSAGE_BYTES = 32 * 1024 * 1024
_FRAMING_CACHE_TTL_SEC = 30.0
_framing_cache_lock = threading.Lock()
# key: resolved sock path -> (inode, expires_at_monotonic, framing)
_framing_cache: dict[str, tuple[int, float, str]] = {}


def _clean_env() -> dict[str, str]:
    """Strip bridge secrets and Antigravity internal vars before spawning Codex."""
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("BRIDGE_") and not k.startswith("ANTIGRAVITY_")
    }


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _is_executable_file(path: Path) -> bool:
    """Verify path exists (rejects dangling symlinks), is a regular file, and is executable."""
    try:
        if not path.exists():
            return False
        st = path.stat()
        return stat.S_ISREG(st.st_mode) and os.access(str(path), os.X_OK)
    except OSError:
        return False


def _release_sort_key(bin_path: Path) -> tuple[tuple[int, ...], float, str]:
    """Order app-server-daemon releases by semantic version numbers, then mtime."""
    # Expected layout: .../releases/<release_name>/bin/codex
    rel_name = bin_path.parent.parent.name
    nums = tuple(int(m) for m in _VERSION_NUM_RE.findall(rel_name)[:4])
    try:
        mtime = bin_path.stat().st_mtime
    except OSError:
        mtime = 0.0
    return (nums, mtime, rel_name)


def discover_codex_binary(
    codex_bin: str | None = None,
    *,
    codex_dir: Path = CODEX_DIR,
    local_bin: Path | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> str | None:
    """Discover a real executable Codex CLI binary safely (skipping dangling symlinks).

    Search order:
    1. Explicit `codex_bin` (path or custom binary name)
    2. `shutil.which("codex")`
    3. `~/.local/bin/codex` (target must exist and be executable)
    4. Newest executable `~/.codex/packages/app-server-daemon/releases/*/bin/codex`
    """
    raw = (codex_bin or "").strip()
    if raw:
        has_sep = os.path.sep in raw or (os.path.altsep is not None and os.path.altsep in raw)
        if has_sep or os.path.isabs(raw):
            cand = Path(raw)
            if _is_executable_file(cand):
                return str(cand)
        elif raw != "codex":
            found_custom = which_fn(raw)
            if found_custom and _is_executable_file(Path(found_custom)):
                return found_custom

    found_which = which_fn("codex")
    if found_which and _is_executable_file(Path(found_which)):
        return found_which

    local_target = local_bin if local_bin is not None else DEFAULT_LOCAL_BIN
    if _is_executable_file(local_target):
        return str(local_target)

    releases_dir = codex_dir / "packages" / "app-server-daemon" / "releases"
    if releases_dir.is_dir():
        candidates: list[Path] = []
        try:
            for entry in releases_dir.iterdir():
                cand = entry / "bin" / "codex"
                if _is_executable_file(cand):
                    candidates.append(cand)
        except OSError:
            candidates = []
        if candidates:
            candidates.sort(key=_release_sort_key, reverse=True)
            return str(candidates[0])

    return None


def detect_app_server_socket(sock_path: Path = DEFAULT_CONTROL_SOCK) -> Path | None:
    """Verify the shared Codex app-server control socket exists, resolves cleanly, and is a local Unix socket."""
    try:
        resolved = sock_path.resolve(strict=True)
        st = os.stat(resolved)
        if not stat.S_ISSOCK(st.st_mode):
            return None
        if st.st_uid != os.getuid():
            return None
        return resolved
    except OSError:
        return None


def _ws_expected_accept(key_b64: str) -> str:
    digest = hashlib.sha1((key_b64 + _WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def _ws_build_upgrade_request() -> tuple[bytes, str]:
    key_b64 = base64.b64encode(os.urandom(16)).decode("ascii")
    req = (
        "GET / HTTP/1.1\r\n"
        "Host: localhost\r\n"
        "Upgrade: websocket\r\n"
        "Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key_b64}\r\n"
        "Sec-WebSocket-Version: 13\r\n"
        "\r\n"
    ).encode("ascii")
    return req, _ws_expected_accept(key_b64)


def _ws_verify_upgrade_response(header_bytes: bytes, expected_accept: str) -> bool:
    lines = header_bytes.decode("latin-1", errors="replace").split("\r\n")
    if not lines or " 101 " not in lines[0]:
        return False
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return (
        headers.get("upgrade", "").lower() == "websocket"
        and headers.get("sec-websocket-accept") == expected_accept
    )


def _ws_encode_frame(payload: bytes, opcode: int = 0x1) -> bytes:
    """Encode one RFC 6455 client->server masked WebSocket frame."""
    mask = os.urandom(4)
    n = len(payload)
    header = bytearray([0x80 | (opcode & 0x0F)])
    if n < 126:
        header.append(0x80 | n)
    elif n < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", n))
    header.extend(mask)
    masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    return bytes(header) + masked


def _read_exact_bytes(stream: Any, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            raise EOFError("EOF while reading WebSocket frame")
        buf.extend(chunk)
    return bytes(buf)


def _detect_proxy_framing(sock_path: Path) -> str:
    """Probe whether `app-server-control.sock` speaks RFC 6455 WebSocket (Codex v0.180+) or JSONL."""
    resolved = detect_app_server_socket(sock_path)
    if resolved is None:
        return "jsonl"
    try:
        inode = os.stat(resolved).st_ino
    except OSError:
        return "jsonl"

    cache_key = str(resolved)
    now = time.monotonic()
    with _framing_cache_lock:
        cached = _framing_cache.get(cache_key)
        if cached is not None and cached[0] == inode and cached[1] > now:
            return cached[2]

    framing = "jsonl"
    probe_sock: socket.socket | None = None
    try:
        probe_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe_sock.settimeout(0.25)
        probe_sock.connect(str(resolved))
        upgrade_req, expected_accept = _ws_build_upgrade_request()
        probe_sock.sendall(upgrade_req)
        resp = bytearray()
        while b"\r\n\r\n" not in resp and len(resp) < 16384:
            chunk = probe_sock.recv(4096)
            if not chunk:
                break
            resp.extend(chunk)
        if b"\r\n\r\n" in resp:
            hdr = bytes(resp[: resp.index(b"\r\n\r\n")])
            if _ws_verify_upgrade_response(hdr, expected_accept):
                framing = "ws"
    except OSError:
        framing = "jsonl"
    finally:
        if probe_sock is not None:
            try:
                probe_sock.close()
            except OSError:
                pass

    with _framing_cache_lock:
        _framing_cache[cache_key] = (inode, time.monotonic() + _FRAMING_CACHE_TTL_SEC, framing)
    return framing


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


def _kill_process_group(
    proc: subprocess.Popen[Any],
    reader_threads: tuple[threading.Thread, ...] = (),
) -> None:
    """Terminate the entire process group (pgid == proc.pid) and join readers before closing pipes."""
    pgid = proc.pid
    try:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pass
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
            except (ProcessLookupError, OSError):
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
        logger.debug("Codex process group teardown error", exc_info=True)
    finally:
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


class _PendingInteractionSpec:
    """Validation specification for an active Codex approval or user-input prompt."""

    def __init__(
        self,
        request_id: str,
        valid_option_ids: set[str],
        *,
        multi_select: bool = False,
        allow_free_text: bool = False,
        writein_option_id: str | None = None,
    ) -> None:
        self.request_id = request_id
        self.valid_option_ids = set(valid_option_ids)
        self.multi_select = multi_select
        self.allow_free_text = allow_free_text
        self.writein_option_id = writein_option_id


class ActiveCodexTurn:
    """Thread-safe controller for one active Codex turn (proxy JSON-RPC or exec-resume fallback)."""

    def __init__(
        self,
        native_id: str,
        proc: subprocess.Popen[Any],
        *,
        is_app_server: bool,
        send_fn: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.native_id = native_id
        self.proc = proc
        self.is_app_server = is_app_server
        self._custom_send_fn = send_fn
        self._stdin_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._req_seq = 0
        self._turn_id: str | None = None
        self._cancelled = False
        self._detached = False
        self._closed = False
        self._interrupt_sent = False
        self._resolved_rpc_ids: set[Any] = set()
        self._pending_spec: _PendingInteractionSpec | None = None
        self._pending_rpc_id: Any = None
        self._pending_decision: dict[str, Any] | None = None
        self._pending_event = threading.Event()
        self._reaped = threading.Event()
        self.had_active_interaction = False

    def next_rpc_id(self) -> int:
        with self._state_lock:
            self._req_seq += 1
            return self._req_seq

    def set_turn_id(self, turn_id: str) -> None:
        should_interrupt = False
        with self._state_lock:
            if turn_id and not self._turn_id:
                self._turn_id = turn_id
            if self._cancelled and self._turn_id and not self._interrupt_sent and self.is_app_server:
                self._interrupt_sent = True
                should_interrupt = True
        if should_interrupt:
            self._send_turn_interrupt_async(turn_id)

    def get_turn_id(self) -> str | None:
        with self._state_lock:
            return self._turn_id

    def mark_reaped(self) -> None:
        self._reaped.set()

    def is_cancelled(self) -> bool:
        with self._state_lock:
            return self._cancelled

    def is_detached(self) -> bool:
        with self._state_lock:
            return self._detached

    def send_json(self, obj: dict[str, Any]) -> None:
        if self._custom_send_fn is not None:
            self._custom_send_fn(obj)
            return
        with self._stdin_lock:
            if self.proc.stdin is not None and self.proc.poll() is None:
                self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
                self.proc.stdin.flush()

    def begin_interaction(self, spec: _PendingInteractionSpec, rpc_id: Any = None) -> bool:
        with self._state_lock:
            if (
                self._cancelled
                or self._detached
                or self._closed
                or (rpc_id is not None and rpc_id in self._resolved_rpc_ids)
            ):
                return False
            self._pending_spec = spec
            self._pending_rpc_id = rpc_id
            self._pending_decision = None
            self._pending_event.clear()
            self.had_active_interaction = True
            return True

    def should_suppress_response(self, rpc_id: Any = None) -> bool:
        """True when we must NOT send a cancel/empty JSON-RPC reply (detached, closed, or externally resolved)."""
        with self._state_lock:
            return (
                self._detached
                or self._closed
                or (rpc_id is not None and rpc_id in self._resolved_rpc_ids)
            )

    def close(self) -> None:
        """Close the turn handle on normal completion so queued server requests cannot emit phantom popups."""
        with self._state_lock:
            self._closed = True
            if self._pending_spec is not None and self._pending_decision is None:
                self._pending_decision = {"closed": True}
            self._pending_event.set()

    def mark_resolved_externally(self, rpc_id: Any = None) -> bool:
        """Record external resolution (even before begin_interaction runs) and unblock pending waiter."""
        with self._state_lock:
            if rpc_id is not None:
                self._resolved_rpc_ids.add(rpc_id)
            if self._pending_spec is None:
                return rpc_id is not None
            if rpc_id is not None and self._pending_rpc_id is not None and self._pending_rpc_id != rpc_id:
                return True
            self._pending_decision = {"resolvedExternally": True}
            self._pending_event.set()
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
            if self._detached:
                decision["detached"] = True
            self._pending_spec = None
            self._pending_rpc_id = None
            self._pending_decision = None
            return answered, decision

    def resolve_interaction(
        self,
        request_id: str,
        option_id: str | None = None,
        text: str | None = None,
        option_ids: list[str] | None = None,
    ) -> tuple[bool, str]:
        with self._state_lock:
            if self._cancelled or self._detached:
                return False, "当前执行轮次已中止"
            spec = self._pending_spec
            if spec is None or spec.request_id != request_id:
                return False, "该交互确认已失效或已结束"

            clean_text = text.strip() if isinstance(text, str) else ""

            # Multi-select or list-based option resolution
            if option_ids is not None:
                if not isinstance(option_ids, list):
                    return False, "无效的选项列表"
                deduped: list[str] = []
                for oid in option_ids:
                    if not isinstance(oid, str) or oid not in spec.valid_option_ids:
                        return False, f"无效的选项 ID: {oid!r}"
                    if oid not in deduped:
                        deduped.append(oid)
                if not deduped and not (spec.allow_free_text and clean_text):
                    return False, "请至少选择一个有效选项"
                if len(deduped) > 1 and not spec.multi_select:
                    return False, "当前问题仅支持单选"
                if spec.writein_option_id and spec.writein_option_id in deduped and not clean_text:
                    return False, "选择自定义输入时请填写回复内容"
                self._pending_decision = {
                    "optionIds": deduped,
                    "optionId": deduped[0] if len(deduped) == 1 else None,
                    "text": clean_text if spec.allow_free_text else "",
                }
                self._pending_event.set()
                return True, ""

            # Single option resolution
            if option_id is not None and option_id != "":
                if not isinstance(option_id, str) or option_id not in spec.valid_option_ids:
                    return False, "无效的确认选项，请点选卡片中的按钮"
                if spec.writein_option_id and option_id == spec.writein_option_id:
                    if not clean_text:
                        return False, "请填写自定义回复内容"
                    self._pending_decision = {
                        "optionId": option_id,
                        "optionIds": [option_id],
                        "text": clean_text,
                    }
                    self._pending_event.set()
                    return True, ""
                self._pending_decision = {
                    "optionId": option_id,
                    "optionIds": [option_id],
                    "text": clean_text if spec.allow_free_text else "",
                }
                self._pending_event.set()
                return True, ""

            # Pure free-text answer (allowed ONLY when allow_free_text is True)
            if clean_text:
                if not spec.allow_free_text:
                    return False, "当前交互不支持自由文本输入，请点选有效按钮"
                self._pending_decision = {
                    "optionId": spec.writein_option_id,
                    "optionIds": [spec.writein_option_id] if spec.writein_option_id else [],
                    "text": clean_text,
                }
                self._pending_event.set()
                return True, ""

            return False, "缺少有效的确认选项或文本回复"

    def _send_turn_interrupt_async(self, turn_id: str) -> None:
        def _send() -> None:
            try:
                self.send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": self.next_rpc_id(),
                        "method": "turn/interrupt",
                        "params": {
                            "threadId": self.native_id,
                            "turnId": turn_id,
                        },
                    }
                )
            except Exception:
                logger.debug("turn/interrupt write failed for %s", self.native_id)

        threading.Thread(target=_send, daemon=True).start()

    def request_cancel(self) -> None:
        turn_id: str | None = None
        send_interrupt = False
        with self._state_lock:
            if self._cancelled:
                return
            self._cancelled = True
            self._pending_decision = {"cancelled": True}
            self._pending_event.set()
            if self.is_app_server and self._turn_id and not self._interrupt_sent:
                self._interrupt_sent = True
                turn_id = self._turn_id
                send_interrupt = True

        def _cancel_worker() -> None:
            if send_interrupt and turn_id:
                try:
                    self.send_json(
                        {
                            "jsonrpc": "2.0",
                            "id": self.next_rpc_id(),
                            "method": "turn/interrupt",
                            "params": {
                                "threadId": self.native_id,
                                "turnId": turn_id,
                            },
                        }
                    )
                except Exception:
                    logger.debug("turn/interrupt write failed for %s", self.native_id)
                if self._reaped.wait(timeout=3.0):
                    return
            elif self.is_app_server:
                # Wait briefly in case turn/start returns turn_id right now
                if self._reaped.wait(timeout=2.0):
                    return

            pgid = self.proc.pid
            if self.proc.poll() is None or _pgid_alive(pgid):
                try:
                    os.killpg(pgid, signal.SIGTERM)
                except (ProcessLookupError, OSError):
                    pass
            if self._reaped.wait(timeout=3.0):
                return
            if self.proc.poll() is None or _pgid_alive(pgid):
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except (ProcessLookupError, OSError):
                    pass

        threading.Thread(target=_cancel_worker, daemon=True).start()

    def request_detach(self) -> None:
        """Detach cleanly on daemon shutdown without interrupting shared app-server turns."""
        with self._state_lock:
            if self._detached:
                return
            self._detached = True
            self._pending_decision = {"detached": True}
            self._pending_event.set()

        def _detach_worker() -> None:
            if self._reaped.wait(timeout=0.5):
                return
            pgid = self.proc.pid
            if self.proc.poll() is None or _pgid_alive(pgid):
                try:
                    os.killpg(pgid, signal.SIGTERM)
                except (ProcessLookupError, OSError):
                    pass
            if self._reaped.wait(timeout=2.0):
                return
            if self.proc.poll() is None or _pgid_alive(pgid):
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except (ProcessLookupError, OSError):
                    pass

        threading.Thread(target=_detach_worker, daemon=True).start()


def _build_mode_policies(mode: str, workspace: str) -> tuple[str, dict[str, Any]]:
    """Strict fail-closed mapping from bridge mode to Codex sandbox + turn sandboxPolicy.

    NEVER permits `danger-full-access`, `dangerFullAccess`, or `approvalPolicy: never`.
    """
    if mode == "accept-edits":
        abs_ws = str(Path(workspace).resolve())
        return (
            "workspace-write",
            {
                "type": "workspaceWrite",
                "writableRoots": [abs_ws],
                "networkAccess": False,
            },
        )
    if mode == "plan":
        return (
            "read-only",
            {
                "type": "readOnly",
                "networkAccess": False,
            },
        )
    raise ValueError(f"不允许的远程执行模式: {mode!r}")


def _build_command_approval_interaction(
    params: dict[str, Any],
) -> tuple[dict[str, Any], _PendingInteractionSpec]:
    req_id = f"codex-cmd-{uuid.uuid4().hex[:14]}"
    command = str(params.get("command") or "").strip()
    cwd = str(params.get("cwd") or "").strip()
    reason = str(params.get("reason") or "").strip()
    kind = str(params.get("kind") or "command")
    net_ctx = params.get("networkApprovalContext")

    title_raw = reason or ("审批终端输入" if kind == "writeStdin" else "审批执行命令")
    detail_parts: list[str] = []
    if command:
        detail_parts.append(f"命令: {command}")
    if cwd:
        detail_parts.append(f"目录: {cwd}")
    if isinstance(net_ctx, dict) and net_ctx.get("host"):
        proto = str(net_ctx.get("protocol") or "network")
        detail_parts.append(f"网络访问: {proto}://{net_ctx['host']}")
    if reason and reason != title_raw:
        detail_parts.append(f"原因: {reason}")

    clean_title, _ = redact_text(title_raw, max_chars=240)
    clean_detail, _ = redact_text("\n".join(detail_parts), max_chars=1500)

    options: list[dict[str, Any]] = [
        {"id": "accept", "label": "允许本次执行", "kind": "allow_once"},
    ]
    # Per CommandExecutionApprovalKind schema, humanCommand only allows accept/decline/cancel
    if kind != "humanCommand":
        options.append(
            {"id": "acceptForSession", "label": "本会话允许同类命令", "kind": "allow_always"}
        )
    options.extend(
        [
            {"id": "decline", "label": "拒绝并继续", "kind": "reject_once"},
            {"id": "cancel", "label": "拒绝并中止本轮", "kind": "reject_always"},
        ]
    )

    valid_ids = {o["id"] for o in options}
    payload = {
        "requestId": req_id,
        "kind": "permission",
        "title": clean_title or "审批执行命令",
        "detail": clean_detail,
        "options": options,
        "multiSelect": False,
        "allowFreeText": False,
    }
    return payload, _PendingInteractionSpec(req_id, valid_ids)


def _build_file_change_approval_interaction(
    params: dict[str, Any],
) -> tuple[dict[str, Any], _PendingInteractionSpec]:
    req_id = f"codex-file-{uuid.uuid4().hex[:14]}"
    reason = str(params.get("reason") or "").strip()
    grant_root = str(params.get("grantRoot") or "").strip()

    title_raw = reason or "审批文件修改"
    detail_parts: list[str] = []
    if grant_root:
        detail_parts.append(f"目标路径: {grant_root}")
    if reason:
        detail_parts.append(f"说明: {reason}")

    clean_title, _ = redact_text(title_raw, max_chars=240)
    clean_detail, _ = redact_text("\n".join(detail_parts), max_chars=1500)

    options = [
        {"id": "accept", "label": "允许修改文件", "kind": "allow_once"},
        {"id": "acceptForSession", "label": "本会话允许修改", "kind": "allow_always"},
        {"id": "decline", "label": "拒绝并继续", "kind": "reject_once"},
        {"id": "cancel", "label": "拒绝并中止本轮", "kind": "reject_always"},
    ]
    valid_ids = {o["id"] for o in options}
    payload = {
        "requestId": req_id,
        "kind": "permission",
        "title": clean_title or "审批文件修改",
        "detail": clean_detail,
        "options": options,
        "multiSelect": False,
        "allowFreeText": False,
    }
    return payload, _PendingInteractionSpec(req_id, valid_ids)


def _build_permissions_approval_interaction(
    params: dict[str, Any],
) -> tuple[dict[str, Any], _PendingInteractionSpec]:
    req_id = f"codex-perm-{uuid.uuid4().hex[:14]}"
    reason = str(params.get("reason") or "").strip()
    cwd = str(params.get("cwd") or "").strip()
    perms = params.get("permissions") if isinstance(params.get("permissions"), dict) else {}

    title_raw = reason or "审批额外权限请求"
    detail_parts: list[str] = []
    if cwd:
        detail_parts.append(f"工作区: {cwd}")
    if perms:
        detail_parts.append(f"申请权限: {json.dumps(perms, ensure_ascii=False)}")
    if reason:
        detail_parts.append(f"原因: {reason}")

    clean_title, _ = redact_text(title_raw, max_chars=240)
    clean_detail, _ = redact_text("\n".join(detail_parts), max_chars=1500)

    options = [
        {"id": "grant_turn", "label": "本轮授予权限", "kind": "allow_once"},
        {"id": "grant_session", "label": "本会话授予权限", "kind": "allow_always"},
        {"id": "decline", "label": "拒绝权限请求", "kind": "reject_once"},
    ]
    valid_ids = {o["id"] for o in options}
    payload = {
        "requestId": req_id,
        "kind": "permission",
        "title": clean_title or "审批额外权限请求",
        "detail": clean_detail,
        "options": options,
        "multiSelect": False,
        "allowFreeText": False,
    }
    return payload, _PendingInteractionSpec(req_id, valid_ids)


def _build_user_input_question_interaction(
    question: dict[str, Any],
    q_index: int,
    q_total: int,
) -> tuple[dict[str, Any], _PendingInteractionSpec, dict[str, str]]:
    req_id = f"codex-q-{uuid.uuid4().hex[:14]}"
    header = str(question.get("header") or "").strip()
    q_text = str(question.get("question") or "").strip()
    raw_opts = question.get("options") if isinstance(question.get("options"), list) else []
    is_other = bool(question.get("isOther"))
    multi_select = bool(
        question.get("isMultiSelect")
        or question.get("multiSelect")
        or question.get("allowMultiple")
    )

    options_view: list[dict[str, Any]] = []
    option_label_map: dict[str, str] = {}
    detail_lines: list[str] = []
    if header and header != q_text:
        detail_lines.append(header)

    max_choices = 9 if is_other else 10
    for idx, opt in enumerate(raw_opts[:max_choices]):
        if not isinstance(opt, dict):
            continue
        raw_label = str(opt.get("label") or "").strip()
        if not raw_label:
            continue
        raw_desc = str(opt.get("description") or "").strip()
        oid = f"opt-{idx}"
        clean_label, _ = redact_text(raw_label, max_chars=220)
        options_view.append({"id": oid, "label": clean_label or raw_label[:220], "kind": "choice"})
        option_label_map[oid] = raw_label
        if raw_desc:
            detail_lines.append(f"- {raw_label}: {raw_desc}")

    allow_free_text = is_other or (len(options_view) == 0)
    writein_oid: str | None = None
    if allow_free_text and options_view and len(options_view) < 10:
        writein_oid = "other"
        options_view.append({"id": writein_oid, "label": "其他（自定义输入）", "kind": "writein"})

    valid_ids = {o["id"] for o in options_view}
    clean_title, _ = redact_text(q_text or header or "请回答 Codex 提问", max_chars=240)
    clean_detail, _ = redact_text("\n".join(detail_lines), max_chars=1500)

    payload: dict[str, Any] = {
        "requestId": req_id,
        "kind": "question",
        "title": clean_title or "请回答 Codex 提问",
        "detail": clean_detail,
        "options": options_view,
        "multiSelect": multi_select,
        "allowFreeText": allow_free_text,
    }
    if q_total > 1:
        payload["questionProgress"] = f"{q_index + 1}/{q_total}"

    spec = _PendingInteractionSpec(
        req_id,
        valid_ids,
        multi_select=multi_select,
        allow_free_text=allow_free_text,
        writein_option_id=writein_oid,
    )
    return payload, spec, option_label_map


class CodexAppServerExecutor:
    """Drives Codex sessions via shared `codex app-server proxy` (JSON-RPC v2) with `exec resume` fallback."""

    def __init__(
        self,
        *,
        codex_bin: str = "codex",
        codex_dir: Path = CODEX_DIR,
        control_sock: Path | None = None,
        local_bin: Path | None = None,
        on_draft_update: DraftUpdateFn | None = None,
        on_interaction_change: InteractionFn | None = None,
        on_turn_tick: TurnTickFn | None = None,
    ) -> None:
        self.codex_bin = codex_bin or "codex"
        self.codex_dir = codex_dir
        self.control_sock = (
            control_sock
            if control_sock is not None
            else (codex_dir / "app-server-control" / "app-server-control.sock")
        )
        self.local_bin = local_bin
        self._on_draft_update = on_draft_update
        self._on_interaction_change = on_interaction_change
        self._on_turn_tick = on_turn_tick

        self._lock = threading.Lock()
        self._active: dict[str, ActiveCodexTurn] = {}

    def resolve_binary(self) -> str | None:
        return discover_codex_binary(
            self.codex_bin,
            codex_dir=self.codex_dir,
            local_bin=self.local_bin,
        )

    def has_live_app_server(self) -> bool:
        return detect_app_server_socket(self.control_sock) is not None

    def is_running(self, native_id: str) -> bool:
        with self._lock:
            return native_id in self._active

    def active_count(self) -> int:
        with self._lock:
            return len(self._active)

    def cancel(self, native_id: str) -> bool:
        with self._lock:
            handle = self._active.get(native_id)
        if not handle:
            return False
        handle.request_cancel()
        return True

    def detach_all(self) -> None:
        with self._lock:
            handles = list(self._active.values())
        for h in handles:
            if h.is_app_server:
                h.request_detach()
            else:
                h.request_cancel()

    def resolve_interaction(
        self,
        native_id: str,
        request_id: str,
        option_id: str | None = None,
        text: str | None = None,
        option_ids: list[str] | None = None,
    ) -> tuple[bool, str]:
        with self._lock:
            handle = self._active.get(native_id)
        if not handle:
            return False, "该 Codex 会话当前没有等待中的交互确认"
        return handle.resolve_interaction(
            request_id, option_id=option_id, text=text, option_ids=option_ids
        )

    def _spawn_proxy(
        self, bin_path: str, cwd: str | None = None
    ) -> tuple[
        subprocess.Popen[bytes],
        Callable[[dict[str, Any]], None],
        queue.Queue[str | None],
        collections.deque[str],
        threading.Thread,
        threading.Thread,
        threading.Event,
        list[str],
    ]:
        framing = _detect_proxy_framing(self.control_sock)
        proc = subprocess.Popen(
            [bin_path, "app-server", "proxy"],
            cwd=cwd,
            env=_clean_env(),
            start_new_session=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        stdout_q: queue.Queue[str | None] = queue.Queue()
        stderr_tail: collections.deque[str] = collections.deque(maxlen=40)
        stdin_lock = threading.Lock()
        ready_event = threading.Event()
        handshake_err: list[str] = []

        def _write_raw(data: bytes) -> None:
            with stdin_lock:
                if proc.stdin is not None and proc.poll() is None:
                    proc.stdin.write(data)
                    proc.stdin.flush()

        def _send_json(obj: dict[str, Any]) -> None:
            encoded = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            if framing == "ws":
                _write_raw(_ws_encode_frame(encoded, opcode=0x1))
            else:
                _write_raw(encoded + b"\n")

        def _stdout_reader() -> None:
            assert proc.stdout is not None
            try:
                if framing == "ws":
                    upgrade_req, expected_accept = _ws_build_upgrade_request()
                    _write_raw(upgrade_req)
                    hdr_buf = bytearray()
                    while b"\r\n\r\n" not in hdr_buf and len(hdr_buf) < 16384:
                        b1 = proc.stdout.read(1)
                        if not b1:
                            handshake_err.append("Codex proxy WebSocket 握手前提前关闭")
                            ready_event.set()
                            return
                        hdr_buf.extend(b1)
                    if b"\r\n\r\n" not in hdr_buf:
                        handshake_err.append("Codex proxy WebSocket 响应头异常")
                        ready_event.set()
                        return
                    hdr_end = hdr_buf.index(b"\r\n\r\n")
                    if not _ws_verify_upgrade_response(bytes(hdr_buf[:hdr_end]), expected_accept):
                        handshake_err.append("Codex proxy WebSocket 握手校验失败")
                        ready_event.set()
                        return
                    ready_event.set()

                    frag_buf = bytearray()
                    in_frag = False
                    while True:
                        b1, b2 = _read_exact_bytes(proc.stdout, 2)
                        fin = bool(b1 & 0x80)
                        opcode = b1 & 0x0F
                        masked = bool(b2 & 0x80)
                        length = b2 & 0x7F
                        if length == 126:
                            length = struct.unpack("!H", _read_exact_bytes(proc.stdout, 2))[0]
                        elif length == 127:
                            length = struct.unpack("!Q", _read_exact_bytes(proc.stdout, 8))[0]
                        if length > _MAX_WS_MESSAGE_BYTES:
                            raise ValueError("WebSocket frame exceeds max size")
                        mask_key = _read_exact_bytes(proc.stdout, 4) if masked else b""
                        payload = _read_exact_bytes(proc.stdout, length)
                        if masked:
                            payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

                        if opcode == 0x8:  # CLOSE
                            try:
                                _write_raw(_ws_encode_frame(b"", opcode=0x8))
                            except Exception:
                                pass
                            break
                        if opcode == 0x9:  # PING -> PONG
                            try:
                                _write_raw(_ws_encode_frame(payload[:125], opcode=0xA))
                            except Exception:
                                pass
                            continue
                        if opcode == 0xA:  # PONG
                            continue

                        if opcode == 0x1:  # TEXT
                            if fin and not in_frag:
                                stdout_q.put(payload.decode("utf-8", errors="replace"))
                            else:
                                frag_buf = bytearray(payload)
                                in_frag = not fin
                                if fin:
                                    stdout_q.put(frag_buf.decode("utf-8", errors="replace"))
                                    frag_buf.clear()
                        elif opcode == 0x0 and in_frag:  # CONTINUATION
                            if len(frag_buf) + len(payload) > _MAX_WS_MESSAGE_BYTES:
                                raise ValueError("Fragmented WebSocket message exceeds max size")
                            frag_buf.extend(payload)
                            if fin:
                                stdout_q.put(frag_buf.decode("utf-8", errors="replace"))
                                frag_buf.clear()
                                in_frag = False
                else:
                    ready_event.set()
                    while True:
                        raw_line = proc.stdout.readline()
                        if not raw_line:
                            break
                        stdout_q.put(raw_line.decode("utf-8", errors="replace"))
            except Exception:
                pass
            finally:
                ready_event.set()
                stdout_q.put(None)

        def _stderr_drainer() -> None:
            assert proc.stderr is not None
            try:
                while True:
                    raw_line = proc.stderr.readline()
                    if not raw_line:
                        break
                    stripped = raw_line.decode("utf-8", errors="replace").rstrip()
                    if stripped:
                        stderr_tail.append(stripped)
                        logger.debug("[codex proxy stderr] %s", stripped[:300])
            except Exception:
                pass

        out_t = threading.Thread(target=_stdout_reader, daemon=True)
        err_t = threading.Thread(target=_stderr_drainer, daemon=True)
        out_t.start()
        err_t.start()
        return proc, _send_json, stdout_q, stderr_tail, out_t, err_t, ready_event, handshake_err

    @staticmethod
    def _send_handshake(
        send_fn: Callable[[dict[str, Any]], None],
        wait_fn: Callable[[int, float], dict[str, Any]],
        init_id: int,
        timeout_sec: float = 15.0,
    ) -> tuple[bool, str]:
        send_fn(
            {
                "jsonrpc": "2.0",
                "id": init_id,
                "method": "initialize",
                "params": {
                    "clientInfo": {
                        "name": "agent-session-bridge",
                        "version": "1.0.0",
                    },
                    "capabilities": {
                        "experimentalApi": True,
                    },
                },
            }
        )
        res = wait_fn(init_id, timeout_sec)
        if "error" in res:
            return False, f"Codex app-server initialize 失败: {res['error']}"
        # Per ClientNotification.json: initialized notification has no params field
        send_fn({"jsonrpc": "2.0", "method": "initialized"})
        return True, ""

    def read_thread_messages(
        self, native_id: str, timeout_sec: float = 15.0
    ) -> list[dict[str, Any]] | None:
        """Hydrate full thread message history via `codex app-server proxy` (`thread/read`)."""
        nid = validate_native_session_id(native_id)
        bin_path = self.resolve_binary()
        if not bin_path or not self.has_live_app_server():
            return None

        proc, _send, stdout_q, stderr_tail, out_t, err_t, ready_evt, ws_err = self._spawn_proxy(
            bin_path
        )

        def _wait_response(target_id: int, wait_timeout: float) -> dict[str, Any]:
            deadline = time.monotonic() + wait_timeout
            while time.monotonic() < deadline:
                remaining = min(0.25, max(0.01, deadline - time.monotonic()))
                try:
                    raw_line = stdout_q.get(timeout=remaining)
                except queue.Empty:
                    continue
                if raw_line is None:
                    rc = proc.poll()
                    tail = " | ".join(list(stderr_tail)[-3:])
                    return {"error": {"message": f"codex proxy 提前退出 (code={rc}) {tail}".strip()}}
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict) and msg.get("id") == target_id and (
                    "result" in msg or "error" in msg
                ):
                    return msg
            return {"error": {"message": "Codex app-server 请求超时"}}

        try:
            if not ready_evt.wait(timeout=min(10.0, timeout_sec)):
                logger.warning("read_thread_messages transport handshake timed out for %s", nid)
                return None
            if ws_err:
                logger.warning("read_thread_messages transport error for %s: %s", nid, ws_err[0])
                return None

            ok, err = self._send_handshake(_send, _wait_response, init_id=1, timeout_sec=min(10.0, timeout_sec))
            if not ok:
                logger.warning("read_thread_messages handshake failed for %s: %s", nid, err)
                return None

            _send(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "thread/read",
                    "params": {
                        "threadId": nid,
                        "includeTurns": True,
                    },
                }
            )
            res = _wait_response(2, timeout_sec)
            if "error" in res:
                logger.warning("thread/read failed for %s: %s", nid, res["error"])
                return None

            result = res.get("result") if isinstance(res.get("result"), dict) else {}
            thread = result.get("thread") if isinstance(result.get("thread"), dict) else {}
            turns = thread.get("turns") if isinstance(thread.get("turns"), list) else []
            return normalize_app_server_turns(turns, make_session_key("codex", nid))
        except Exception as exc:
            logger.warning("read_thread_messages error for %s: %s", nid, exc)
            return None
        finally:
            _kill_process_group(proc, reader_threads=(out_t, err_t))

    def _handle_server_request(
        self,
        handle: ActiveCodexTurn,
        native_id: str,
        msg: dict[str, Any],
    ) -> None:
        rpc_id = msg["id"]
        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        # Guard against notifications/requests for another thread on a shared proxy
        req_thread_id = str(params.get("threadId") or "")
        if req_thread_id and req_thread_id != native_id:
            if method in (
                "item/commandExecution/requestApproval",
                "item/fileChange/requestApproval",
            ):
                handle.send_json({"jsonrpc": "2.0", "id": rpc_id, "result": {"decision": "decline"}})
            elif method == "item/permissions/requestApproval":
                handle.send_json(
                    {"jsonrpc": "2.0", "id": rpc_id, "result": {"permissions": {}, "scope": "turn"}}
                )
            else:
                handle.send_json(
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "error": {"code": -32601, "message": "Request threadId mismatch"},
                    }
                )
            return

        if method == "item/commandExecution/requestApproval":
            interaction, spec = _build_command_approval_interaction(params)
            if not handle.begin_interaction(spec, rpc_id=rpc_id):
                if not handle.should_suppress_response(rpc_id):
                    handle.send_json({"jsonrpc": "2.0", "id": rpc_id, "result": {"decision": "cancel"}})
                return
            if self._on_interaction_change:
                self._on_interaction_change(native_id, interaction)
            answered, decision = handle.wait_interaction(timeout_sec=600.0)
            handle.had_active_interaction = False
            if self._on_interaction_change:
                self._on_interaction_change(native_id, None)

            if (
                decision.get("resolvedExternally")
                or decision.get("detached")
                or decision.get("closed")
                or handle.should_suppress_response(rpc_id)
            ):
                return

            opt_id = decision.get("optionId")
            if decision.get("cancelled"):
                final_decision = "cancel"
            elif (
                answered
                and isinstance(opt_id, str)
                and opt_id in spec.valid_option_ids
            ):
                final_decision = opt_id
            else:
                final_decision = "decline"
            handle.send_json(
                {"jsonrpc": "2.0", "id": rpc_id, "result": {"decision": final_decision}}
            )
            return

        if method == "item/fileChange/requestApproval":
            interaction, spec = _build_file_change_approval_interaction(params)
            if not handle.begin_interaction(spec, rpc_id=rpc_id):
                if not handle.should_suppress_response(rpc_id):
                    handle.send_json({"jsonrpc": "2.0", "id": rpc_id, "result": {"decision": "cancel"}})
                return
            if self._on_interaction_change:
                self._on_interaction_change(native_id, interaction)
            answered, decision = handle.wait_interaction(timeout_sec=600.0)
            handle.had_active_interaction = False
            if self._on_interaction_change:
                self._on_interaction_change(native_id, None)

            if (
                decision.get("resolvedExternally")
                or decision.get("detached")
                or decision.get("closed")
                or handle.should_suppress_response(rpc_id)
            ):
                return

            opt_id = decision.get("optionId")
            if decision.get("cancelled"):
                final_decision = "cancel"
            elif (
                answered
                and isinstance(opt_id, str)
                and opt_id in spec.valid_option_ids
            ):
                final_decision = opt_id
            else:
                final_decision = "decline"
            handle.send_json(
                {"jsonrpc": "2.0", "id": rpc_id, "result": {"decision": final_decision}}
            )
            return

        if method == "item/permissions/requestApproval":
            interaction, spec = _build_permissions_approval_interaction(params)
            requested_perms = (
                params.get("permissions")
                if isinstance(params.get("permissions"), dict)
                else {}
            )
            if not handle.begin_interaction(spec, rpc_id=rpc_id):
                if not handle.should_suppress_response(rpc_id):
                    handle.send_json(
                        {"jsonrpc": "2.0", "id": rpc_id, "result": {"permissions": {}, "scope": "turn"}}
                    )
                return
            if self._on_interaction_change:
                self._on_interaction_change(native_id, interaction)
            answered, decision = handle.wait_interaction(timeout_sec=600.0)
            handle.had_active_interaction = False
            if self._on_interaction_change:
                self._on_interaction_change(native_id, None)

            if (
                decision.get("resolvedExternally")
                or decision.get("detached")
                or decision.get("closed")
                or handle.should_suppress_response(rpc_id)
            ):
                return

            opt_id = decision.get("optionId")
            if (
                answered
                and not decision.get("cancelled")
                and opt_id in ("grant_turn", "grant_session")
            ):
                scope = "session" if opt_id == "grant_session" else "turn"
                granted = requested_perms
            else:
                scope = "turn"
                granted = {}
            handle.send_json(
                {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {"permissions": granted, "scope": scope},
                }
            )
            return

        if method == "item/tool/requestUserInput":
            raw_questions = params.get("questions")
            questions = [q for q in raw_questions if isinstance(q, dict)] if isinstance(raw_questions, list) else []
            answers_map: dict[str, dict[str, list[str]]] = {}
            externally_resolved = False

            for idx, q in enumerate(questions):
                qid = str(q.get("id") or f"q-{idx}")
                interaction, spec, label_map = _build_user_input_question_interaction(
                    q, idx, len(questions)
                )
                if not handle.begin_interaction(spec, rpc_id=rpc_id):
                    if handle.should_suppress_response(rpc_id):
                        externally_resolved = True
                        break
                    answers_map[qid] = {"answers": []}
                    continue
                if self._on_interaction_change:
                    self._on_interaction_change(native_id, interaction)
                answered, decision = handle.wait_interaction(timeout_sec=600.0)
                handle.had_active_interaction = False
                if self._on_interaction_change:
                    self._on_interaction_change(native_id, None)

                if (
                    decision.get("resolvedExternally")
                    or decision.get("detached")
                    or decision.get("closed")
                    or handle.should_suppress_response(rpc_id)
                ):
                    externally_resolved = True
                    break

                if not answered or decision.get("cancelled"):
                    answers_map[qid] = {"answers": []}
                    for rem_idx, rem_q in enumerate(questions[idx + 1 :], start=idx + 1):
                        rem_id = str(rem_q.get("id") or f"q-{rem_idx}")
                        answers_map[rem_id] = {"answers": []}
                    break

                selected_answers: list[str] = []
                chosen_ids = decision.get("optionIds")
                if isinstance(chosen_ids, list) and chosen_ids:
                    for oid in chosen_ids:
                        if oid == spec.writein_option_id:
                            txt = str(decision.get("text") or "").strip()
                            if txt:
                                selected_answers.append(txt)
                        elif oid in label_map:
                            selected_answers.append(label_map[oid])
                else:
                    txt = str(decision.get("text") or "").strip()
                    if txt and spec.allow_free_text:
                        selected_answers.append(txt)

                answers_map[qid] = {"answers": selected_answers}

            if externally_resolved:
                return

            handle.send_json(
                {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {"answers": answers_map},
                }
            )
            return

        # Unknown server request: return standard JSON-RPC Method Not Found so server doesn't stall
        handle.send_json(
            {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "error": {
                    "code": -32601,
                    "message": f"Unsupported client method: {method}",
                },
            }
        )

    def _run_via_app_server(
        self,
        bin_path: str,
        native_id: str,
        workspace: str,
        prompt_text: str,
        mode: str,
        command_id: str,
        timeout_sec: float,
        is_pre_cancelled: PreCancelCheck | None,
    ) -> tuple[bool, str]:
        sandbox_mode, sandbox_policy = _build_mode_policies(mode, workspace)
        proc, send_json_fn, stdout_q, stderr_tail, out_t, err_t, ready_evt, ws_err = (
            self._spawn_proxy(bin_path, cwd=workspace)
        )
        handle = ActiveCodexTurn(native_id, proc, is_app_server=True, send_fn=send_json_fn)

        with self._lock:
            self._active[native_id] = handle

        if is_pre_cancelled and is_pre_cancelled():
            handle.mark_reaped()
            with self._lock:
                self._active.pop(native_id, None)
            _kill_process_group(proc, reader_threads=(out_t, err_t))
            return False, "指令在启动前已被取消"

        early_events: list[dict[str, Any]] = []
        interaction_threads: list[threading.Thread] = []
        interaction_lock = threading.Lock()

        def wait_rpc_response(target_id: int, wait_timeout: float) -> dict[str, Any]:
            deadline = time.monotonic() + wait_timeout
            while time.monotonic() < deadline:
                if handle.is_detached():
                    return {"_detached": True}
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
                    return {"error": {"message": f"codex app-server proxy 提前退出 (code={rc}) {tail_txt}".strip()}}
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("id") == target_id and ("result" in msg or "error" in msg):
                    return msg
                # Preserve notifications/requests arriving before turn/start finishes
                early_events.append(msg)
            return {"error": {"message": "Codex app-server 握手超时"}}

        try:
            if not ready_evt.wait(timeout=10.0):
                return False, "Codex app-server WebSocket 传输握手超时"
            if handle.is_detached():
                return True, "detached_on_shutdown"
            if handle.is_cancelled():
                return False, "已取消当前轮次"
            if ws_err:
                return False, ws_err[0]

            # 1. initialize + initialized
            init_id = handle.next_rpc_id()
            ok_init, err_init = self._send_handshake(
                handle.send_json, wait_rpc_response, init_id=init_id, timeout_sec=20.0
            )
            if handle.is_detached():
                return True, "detached_on_shutdown"
            if not ok_init:
                return False, err_init

            # 2. thread/resume (strict sandbox + approvalPolicy + approvalsReviewer=user)
            resume_id = handle.next_rpc_id()
            handle.send_json(
                {
                    "jsonrpc": "2.0",
                    "id": resume_id,
                    "method": "thread/resume",
                    "params": {
                        "threadId": native_id,
                        "cwd": workspace,
                        "sandbox": sandbox_mode,
                        "approvalPolicy": "on-request",
                        "approvalsReviewer": "user",
                        "excludeTurns": True,
                    },
                }
            )
            resume_res = wait_rpc_response(resume_id, 25.0)
            if resume_res.get("_detached") or handle.is_detached():
                return True, "detached_on_shutdown"
            if "error" in resume_res:
                return False, f"无法恢复 Codex 会话 {native_id}: {resume_res['error']}"

            # 3. turn/start (strict sandboxPolicy + approvalPolicy=on-request + approvalsReviewer=user)
            start_id = handle.next_rpc_id()
            handle.send_json(
                {
                    "jsonrpc": "2.0",
                    "id": start_id,
                    "method": "turn/start",
                    "params": {
                        "threadId": native_id,
                        "cwd": workspace,
                        "input": [{"type": "text", "text": prompt_text}],
                        "approvalPolicy": "on-request",
                        "approvalsReviewer": "user",
                        "sandboxPolicy": sandbox_policy,
                    },
                }
            )
            start_res = wait_rpc_response(start_id, 25.0)
            if start_res.get("_detached") or handle.is_detached():
                return True, "detached_on_shutdown"
            if "error" in start_res:
                return False, f"启动 Codex 轮次失败: {start_res['error']}"

            result_obj = start_res.get("result") if isinstance(start_res.get("result"), dict) else {}
            turn_obj = result_obj.get("turn") if isinstance(result_obj.get("turn"), dict) else {}
            turn_id = str(turn_obj.get("id") or "")
            if turn_id:
                handle.set_turn_id(turn_id)

            # Streaming state
            clean_prompt, _ = redact_text(prompt_text, max_chars=20000)
            chunks: list[str] = []
            tools_map: dict[str, dict[str, Any]] = {}
            tools_order: list[str] = []
            tool_out_buf: dict[str, list[str]] = {}
            last_flush = 0.0
            last_tick = 0.0

            def flush_draft(status: str = "streaming") -> None:
                nonlocal last_flush
                if not self._on_draft_update:
                    last_flush = time.monotonic()
                    return
                raw_md = "".join(chunks).strip()
                clean_md, _ = redact_text(raw_md, max_chars=MAX_CONTENT_CHARS)
                tools_list = [tools_map[tid] for tid in tools_order[:50]]
                self._on_draft_update(
                    native_id,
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

            def maybe_tick() -> None:
                nonlocal last_tick
                if self._on_turn_tick and (time.monotonic() - last_tick) >= 2.0:
                    last_tick = time.monotonic()
                    try:
                        self._on_turn_tick(native_id)
                    except Exception:
                        logger.debug("on_turn_tick error for %s", native_id)

            def process_message(msg: dict[str, Any]) -> tuple[bool, str] | None:
                nonlocal turn_id

                # Incoming ServerRequest (approval or tool user input) handled off-loop so
                # `serverRequest/resolved` from desktop or `turn/completed` is observed immediately
                if "method" in msg and "id" in msg:
                    def _run_req(req_msg: dict[str, Any] = msg) -> None:
                        with interaction_lock:
                            self._handle_server_request(handle, native_id, req_msg)

                    req_worker = threading.Thread(target=_run_req, daemon=True)
                    interaction_threads.append(req_worker)
                    req_worker.start()
                    return None

                method = str(msg.get("method") or "")
                params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                ev_thread_id = str(params.get("threadId") or "")
                if ev_thread_id and ev_thread_id != native_id:
                    return None

                if method == "serverRequest/resolved":
                    resolved_rpc_id = params.get("requestId")
                    handle.mark_resolved_externally(resolved_rpc_id)
                    return None

                if method == "turn/started":
                    t = params.get("turn") if isinstance(params.get("turn"), dict) else {}
                    tid = str(t.get("id") or "")
                    if tid and not turn_id:
                        turn_id = tid
                        handle.set_turn_id(tid)
                    return None

                if method in ("item/agentMessage/delta", "item/plan/delta"):
                    ev_turn = str(params.get("turnId") or "")
                    if turn_id and ev_turn and ev_turn != turn_id:
                        return None
                    delta = str(params.get("delta") or "")
                    if delta:
                        chunks.append(delta)
                        if time.monotonic() - last_flush >= 0.5:
                            flush_draft("streaming")
                    return None

                if method in ("item/commandExecution/outputDelta", "item/fileChange/outputDelta"):
                    item_id = str(params.get("itemId") or "")
                    delta = str(params.get("delta") or "")
                    if item_id and delta and item_id in tools_map:
                        buf = tool_out_buf.setdefault(item_id, [])
                        if sum(len(x) for x in buf) < MAX_TOOL_OUTPUT_CHARS * 2:
                            buf.append(delta)
                        clean_out, _ = redact_text("".join(buf), max_chars=MAX_TOOL_OUTPUT_CHARS)
                        tools_map[item_id]["outputPreview"] = clean_out
                        if time.monotonic() - last_flush >= 0.7:
                            flush_draft("streaming")
                    return None

                if method in ("item/started", "item/completed"):
                    item = params.get("item") if isinstance(params.get("item"), dict) else {}
                    itype = str(item.get("type") or "")
                    item_id = str(item.get("id") or f"item-{len(tools_order)}")

                    if itype == "agentMessage" and method == "item/completed":
                        final_text = str(item.get("text") or "")
                        if final_text and not chunks:
                            chunks.append(final_text)
                            flush_draft("streaming")
                    else:
                        tool_obj = _thread_item_to_tool(item)
                        if tool_obj is not None:
                            if item_id not in tools_map:
                                tools_order.append(item_id)
                            tools_map[item_id] = tool_obj
                            if time.monotonic() - last_flush >= 0.5:
                                flush_draft("streaming")

                    if method == "item/completed":
                        maybe_tick()
                    return None

                if method == "turn/completed":
                    t = params.get("turn") if isinstance(params.get("turn"), dict) else {}
                    completed_tid = str(t.get("id") or "")
                    if turn_id and completed_tid and completed_tid != turn_id:
                        return None
                    status = str(t.get("status") or "completed")
                    if handle.is_cancelled() or status == "interrupted":
                        flush_draft("canceled")
                        return False, "已取消当前轮次"
                    if status == "failed":
                        err_obj = t.get("error") if isinstance(t.get("error"), dict) else {}
                        raw_err = str(err_obj.get("message") or "Codex 轮次执行失败")
                        clean_err, _ = redact_text(raw_err, max_chars=1500)
                        flush_draft("error")
                        return False, clean_err or "Codex 轮次执行失败"
                    flush_draft("done")
                    return True, status

                return None

            # Emit initial draft immediately so mobile displays user prompt + streaming indicator
            flush_draft("streaming")

            # Drain any early notifications/requests queued during handshake/start
            for early_msg in early_events:
                outcome = process_message(early_msg)
                if outcome is not None:
                    return outcome

            deadline = time.monotonic() + timeout_sec
            cancel_seen_at: float | None = None
            while time.monotonic() < deadline:
                now_mono = time.monotonic()
                if handle.is_detached():
                    return True, "detached_on_shutdown"
                if handle.is_cancelled():
                    if cancel_seen_at is None:
                        cancel_seen_at = now_mono
                    elif now_mono - cancel_seen_at >= 6.0:
                        return False, "已取消当前轮次"

                remaining = min(0.3, max(0.01, deadline - now_mono))
                try:
                    raw_line = stdout_q.get(timeout=remaining)
                except queue.Empty:
                    if chunks and (time.monotonic() - last_flush) >= 0.8:
                        flush_draft("streaming")
                    continue

                if raw_line is None:
                    if handle.is_detached():
                        return True, "detached_on_shutdown"
                    if handle.is_cancelled():
                        return False, "已取消当前轮次"
                    rc = proc.poll()
                    tail_txt = " | ".join(list(stderr_tail)[-3:])
                    return False, f"codex app-server proxy 提前退出 (code={rc}) {tail_txt}".strip()

                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue

                outcome = process_message(msg)
                if outcome is not None:
                    return outcome

            return False, "单轮执行超时"
        except Exception as exc:
            logger.exception("Codex app-server execution error for %s", native_id)
            return False, str(exc)
        finally:
            handle.close()
            for it in interaction_threads:
                it.join(timeout=2.0)
            handle.mark_reaped()
            with self._lock:
                self._active.pop(native_id, None)
            if handle.had_active_interaction:
                handle.had_active_interaction = False
                if self._on_interaction_change:
                    self._on_interaction_change(native_id, None)
            _kill_process_group(proc, reader_threads=(out_t, err_t))

    def _run_via_exec_resume(
        self,
        bin_path: str,
        native_id: str,
        workspace: str,
        prompt_text: str,
        mode: str,
        command_id: str,
        timeout_sec: float,
        is_pre_cancelled: PreCancelCheck | None,
    ) -> tuple[bool, str]:
        """Fallback when app-server control socket is unavailable: `codex exec ... resume`."""
        sandbox_mode, _ = _build_mode_policies(mode, workspace)
        argv = [
            bin_path,
            "exec",
            "-s",
            sandbox_mode,
            "-C",
            workspace,
            "resume",
            "--json",
            "--skip-git-repo-check",
            "-c",
            'approval_policy="on-request"',
            "--",
            native_id,
            prompt_text,
        ]
        proc = subprocess.Popen(
            argv,
            cwd=workspace,
            env=_clean_env(),
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        handle = ActiveCodexTurn(native_id, proc, is_app_server=False)
        with self._lock:
            self._active[native_id] = handle

        if is_pre_cancelled and is_pre_cancelled():
            handle.mark_reaped()
            with self._lock:
                self._active.pop(native_id, None)
            _kill_process_group(proc)
            return False, "指令在启动前已被取消"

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
                        stderr_tail.append(stripped)
                        logger.debug("[codex exec stderr] %s", stripped[:300])
            except Exception:
                pass

        out_t = threading.Thread(target=_stdout_reader, daemon=True)
        err_t = threading.Thread(target=_stderr_drainer, daemon=True)
        out_t.start()
        err_t.start()

        clean_prompt, _ = redact_text(prompt_text, max_chars=20000)
        chunks: list[str] = []
        tools_map: dict[str, dict[str, Any]] = {}
        tools_order: list[str] = []
        last_flush = 0.0
        turn_error = ""

        def flush_draft(status: str = "streaming") -> None:
            nonlocal last_flush
            if not self._on_draft_update:
                last_flush = time.monotonic()
                return
            clean_md, _ = redact_text("".join(chunks).strip(), max_chars=MAX_CONTENT_CHARS)
            self._on_draft_update(
                native_id,
                {
                    "commandId": command_id or None,
                    "promptText": clean_prompt,
                    "contentMd": clean_md,
                    "tools": [tools_map[tid] for tid in tools_order[:50]],
                    "status": status,
                    "updatedAt": _now_iso(),
                },
            )
            last_flush = time.monotonic()

        try:
            flush_draft("streaming")
            deadline = time.monotonic() + timeout_sec
            turn_completed_at: float | None = None
            while time.monotonic() < deadline:
                if handle.is_cancelled():
                    return False, "已取消当前轮次"
                remaining = min(0.3, max(0.01, deadline - time.monotonic()))
                try:
                    raw_line = stdout_q.get(timeout=remaining)
                except queue.Empty:
                    if chunks and (time.monotonic() - last_flush) >= 0.8:
                        flush_draft("streaming")
                    # Exit promptly if CLI exited (avoid 30m hang when a grandchild holds stdout open)
                    if proc.poll() is not None:
                        break
                    if turn_completed_at is not None and (time.monotonic() - turn_completed_at) >= 0.35:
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
                    chunks.append(line + "\n")
                    if time.monotonic() - last_flush >= 0.6:
                        flush_draft("streaming")
                    continue

                if not isinstance(ev, dict):
                    continue
                etype = str(ev.get("type") or "")
                item = ev.get("item") if isinstance(ev.get("item"), dict) else None

                if etype in ("item.completed", "item.updated", "item.started") and item is not None:
                    itype = str(item.get("type") or "")
                    iid = str(item.get("id") or f"exec-{len(tools_order)}")
                    if itype in ("agent_message", "agentMessage"):
                        txt = str(item.get("text") or "")
                        if txt:
                            if etype == "item.completed":
                                chunks = [txt]
                            else:
                                chunks.append(txt)
                    elif itype in ("command_execution", "commandExecution"):
                        cmd = str(item.get("command") or "")
                        clean_sum, _ = redact_text(cmd, max_chars=MAX_TOOL_SUMMARY_CHARS)
                        out_txt = str(item.get("aggregated_output") or item.get("aggregatedOutput") or "")
                        clean_out, _ = redact_text(out_txt, max_chars=MAX_TOOL_OUTPUT_CHARS)
                        if iid not in tools_map:
                            tools_order.append(iid)
                        t_entry: dict[str, Any] = {
                            "name": "shell",
                            "status": "running" if etype == "item.started" else "done",
                        }
                        if clean_sum:
                            t_entry["summary"] = clean_sum
                        if clean_out:
                            t_entry["outputPreview"] = clean_out
                        tools_map[iid] = t_entry
                elif etype in ("agent_message", "agent_message_delta"):
                    txt = str(ev.get("delta") or ev.get("text") or ev.get("message") or "")
                    if txt:
                        chunks.append(txt)
                elif etype == "turn.completed":
                    turn_completed_at = time.monotonic()
                elif etype in ("turn.failed", "error"):
                    err_obj = ev.get("error")
                    if isinstance(err_obj, dict):
                        turn_error = str(err_obj.get("message") or "")
                    else:
                        turn_error = str(ev.get("message") or err_obj or "Codex exec 失败")
                    turn_completed_at = time.monotonic()

                if time.monotonic() - last_flush >= 0.6:
                    flush_draft("streaming")

            if handle.is_cancelled():
                flush_draft("canceled")
                return False, "已取消当前轮次"

            try:
                rc = proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                return False, "单轮执行超时"

            if turn_error:
                clean_err, _ = redact_text(turn_error, max_chars=1500)
                flush_draft("error")
                return False, clean_err
            if rc != 0:
                tail_txt = " | ".join(list(stderr_tail)[-3:])
                clean_err, _ = redact_text(
                    f"codex exec resume 退出异常 (code={rc}) {tail_txt}".strip(),
                    max_chars=1500,
                )
                flush_draft("error")
                return False, clean_err

            flush_draft("done")
            return True, "completed"
        except Exception as exc:
            logger.exception("Codex exec resume error for %s", native_id)
            return False, str(exc)
        finally:
            handle.mark_reaped()
            with self._lock:
                self._active.pop(native_id, None)
            _kill_process_group(proc, reader_threads=(out_t, err_t))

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
        """Run a prompt via shared `app-server proxy` (primary) or `exec resume` (fallback)."""
        try:
            nid = validate_native_session_id(native_id)
        except ValueError as exc:
            return False, str(exc)

        if mode not in ALLOWED_MODES:
            return False, f"不允许的远程执行模式: {mode}"

        if not workspace or not Path(workspace).is_dir():
            return False, f"本机工作区目录不存在或不可用，已拒绝执行: {workspace!r}"

        if is_pre_cancelled and is_pre_cancelled():
            return False, "指令在启动前已被取消"

        bin_path = self.resolve_binary()
        if not bin_path:
            return False, "本机未找到可用的 codex 可执行文件"

        if self.has_live_app_server():
            return self._run_via_app_server(
                bin_path=bin_path,
                native_id=nid,
                workspace=workspace,
                prompt_text=prompt_text,
                mode=mode,
                command_id=command_id,
                timeout_sec=timeout_sec,
                is_pre_cancelled=is_pre_cancelled,
            )

        return self._run_via_exec_resume(
            bin_path=bin_path,
            native_id=nid,
            workspace=workspace,
            prompt_text=prompt_text,
            mode=mode,
            command_id=command_id,
            timeout_sec=timeout_sec,
            is_pre_cancelled=is_pre_cancelled,
        )
