"""Stdlib HTTP/HTTPS Keep-Alive client for Miaoda /openapi/bridge/* with TLS & no-redirect guards."""

from __future__ import annotations

import http.client
import json
import queue
import re
import ssl
import threading
import time
import urllib.parse
from typing import Any

MAX_BATCH_BYTES = 240_000
MAX_BATCH_MESSAGES = 15
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_POOL_MAX_SIZE = 4
_POOL_IDLE_TTL_SEC = 20.0
_CTRL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")

_STALE_CONN_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.CannotSendRequest,
    http.client.BadStatusLine,
    http.client.ResponseNotReady,
    ssl.SSLEOFError,
    ssl.SSLZeroReturnError,
    BrokenPipeError,
    ConnectionResetError,
    ConnectionAbortedError,
)


class BridgeApiError(RuntimeError):
    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"HTTP {status}: {body[:400]}")
        self.status = status
        self.body = body


class MiaodaBridgeClient:
    def __init__(
        self,
        api_base: str,
        api_key: str,
        timeout: float = 15.0,
        allow_insecure_loopback: bool = False,
    ) -> None:
        raw = api_base.strip(" \t")
        if _CTRL_CHAR_RE.search(raw):
            raise ValueError("BRIDGE_API_BASE must not contain control characters")
        base = raw.rstrip("/")
        parsed = urllib.parse.urlparse(base)
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError(
                "BRIDGE_API_BASE must not contain credentials, query parameters, or fragments"
            )
        host = (parsed.hostname or "").strip()
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError(f"Invalid port in BRIDGE_API_BASE: {exc}") from exc
        if parsed.scheme == "https" and host:
            self._use_https = True
        elif (
            allow_insecure_loopback
            and parsed.scheme == "http"
            and host.lower() in _LOOPBACK_HOSTS
        ):
            self._use_https = False
        else:
            raise ValueError(
                f"BRIDGE_API_BASE must use https:// (got scheme={parsed.scheme!r}, host={parsed.hostname!r})"
            )

        self._base_path = parsed.path.rstrip("/")
        self.api_base = f"{parsed.scheme}://{parsed.netloc}{self._base_path}"
        self.api_key = api_key.strip()
        self.timeout = timeout
        self._host = host
        self._port = port or (443 if self._use_https else 80)
        self._ssl_ctx = ssl.create_default_context() if self._use_https else None
        self._pool: queue.LifoQueue[tuple[http.client.HTTPConnection, float]] = (
            queue.LifoQueue(maxsize=_POOL_MAX_SIZE)
        )
        self._notify_lock = threading.Lock()
        self._last_notify_enabled_session_ids: frozenset[str] | None = None
        self._last_notify_server_time: str = ""

    @property
    def last_notify_enabled_session_ids(self) -> frozenset[str] | None:
        with self._notify_lock:
            return self._last_notify_enabled_session_ids

    def _capture_notify_ids(self, parsed: dict[str, Any]) -> None:
        raw_ids = parsed.get("notifyEnabledSessionIds")
        if not isinstance(raw_ids, list):
            return
        cleaned = frozenset(
            str(item).strip()
            for item in raw_ids
            if isinstance(item, str) and item.strip()
        )
        raw_server_time = parsed.get("serverTime")
        server_time = raw_server_time.strip() if isinstance(raw_server_time, str) else ""
        with self._notify_lock:
            if server_time:
                if self._last_notify_server_time and server_time < self._last_notify_server_time:
                    return
                self._last_notify_server_time = server_time
            self._last_notify_enabled_session_ids = cleaned

    def _new_conn(self) -> http.client.HTTPConnection:
        if self._use_https:
            return http.client.HTTPSConnection(
                self._host,
                self._port,
                timeout=self.timeout,
                context=self._ssl_ctx,
            )
        return http.client.HTTPConnection(
            self._host,
            self._port,
            timeout=self.timeout,
        )

    def _acquire_conn(self) -> tuple[http.client.HTTPConnection, bool]:
        now = time.monotonic()
        while True:
            try:
                conn, last_used = self._pool.get_nowait()
            except queue.Empty:
                return self._new_conn(), False
            if (now - last_used) <= _POOL_IDLE_TTL_SEC:
                return conn, True
            try:
                conn.close()
            except Exception:
                pass

    def _release_conn(self, conn: http.client.HTTPConnection) -> None:
        try:
            self._pool.put_nowait((conn, time.monotonic()))
        except queue.Full:
            try:
                conn.close()
            except Exception:
                pass

    def close(self) -> None:
        """Close all pooled Keep-Alive sockets cleanly."""
        while True:
            try:
                conn, _ = self._pool.get_nowait()
            except queue.Empty:
                break
            try:
                conn.close()
            except Exception:
                pass

    def _post(
        self, path: str, payload: dict[str, Any], retry_on_stale: bool = True
    ) -> dict[str, Any]:
        req_path = f"{self._base_path}{path}"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {self.api_key}",
            "Connection": "keep-alive",
            "Content-Length": str(len(data)),
        }

        for attempt in range(2):
            conn, reused = self._acquire_conn()
            keep_conn = False
            got_response = False
            try:
                conn.request("POST", req_path, body=data, headers=headers)
                resp = conn.getresponse()
                got_response = True
                status = resp.status
                raw_bytes = resp.read(MAX_RESPONSE_BYTES + 1)
                if len(raw_bytes) > MAX_RESPONSE_BYTES:
                    raise BridgeApiError(
                        status,
                        f"Response body exceeded {MAX_RESPONSE_BYTES} bytes limit",
                    )
                conn_hdr = (resp.getheader("Connection") or "").lower()
                keep_conn = (
                    200 <= status < 300
                    and (not resp.will_close)
                    and ("close" not in conn_hdr)
                    and resp.isclosed()
                )
            except _STALE_CONN_ERRORS:
                try:
                    conn.close()
                except Exception:
                    pass
                if retry_on_stale and reused and attempt == 0 and not got_response:
                    continue
                raise
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                raise

            if keep_conn:
                self._release_conn(conn)
            else:
                try:
                    conn.close()
                except Exception:
                    pass

            raw = raw_bytes.decode("utf-8", errors="replace")
            # Never follow 3xx redirects so Authorization: Bearer cannot leak to another origin
            if 300 <= status < 400:
                raise BridgeApiError(
                    status,
                    f"Refused HTTP redirect ({status}) to prevent Authorization header leak",
                )
            if status >= 400:
                raise BridgeApiError(status, raw)
            if not raw.strip():
                return {}
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise BridgeApiError(
                    status,
                    f"Expected JSON response but got non-JSON body: {raw[:200]}",
                ) from exc
            if not isinstance(parsed, dict):
                raise BridgeApiError(
                    status, f"Unexpected JSON root type: {type(parsed).__name__}"
                )
            return parsed

        raise RuntimeError("Unreachable HTTP retry state")

    def sync(
        self,
        host_id: str,
        host_name: str,
        active_turns: int,
        sessions: list[dict[str, Any]] | None = None,
        messages: list[dict[str, Any]] | None = None,
        meta: dict[str, Any] | None = None,
        replace_sessions: bool = False,
        active_command_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "hostId": host_id[:128],
            "hostName": host_name[:128],
            "activeTurns": max(0, int(active_turns)),
        }
        if meta is not None:
            payload["meta"] = meta
        if active_command_ids is not None:
            payload["activeCommandIds"] = list(active_command_ids)[:50]
        if sessions is not None:
            payload["sessions"] = sessions
        if replace_sessions:
            payload["replaceSessions"] = True
        if messages is not None:
            payload["messages"] = messages
        res = self._post("/openapi/bridge/sync", payload, retry_on_stale=True)
        self._capture_notify_ids(res)
        return res

    def sync_messages_batched(
        self,
        host_id: str,
        host_name: str,
        active_turns: int,
        messages: list[dict[str, Any]],
        max_batch_bytes: int = MAX_BATCH_BYTES,
        max_batch_items: int = MAX_BATCH_MESSAGES,
    ) -> int:
        """Split messages into bounded UTF-8 JSON batches to stay well below server 1MB body limit."""
        if not messages:
            return 0
        total_synced = 0
        batch: list[dict[str, Any]] = []
        batch_bytes = 0

        for msg in messages:
            encoded_len = len(json.dumps(msg, ensure_ascii=False).encode("utf-8")) + 2
            if batch and (
                len(batch) >= max_batch_items
                or batch_bytes + encoded_len > max_batch_bytes
            ):
                self.sync(
                    host_id=host_id,
                    host_name=host_name,
                    active_turns=active_turns,
                    messages=batch,
                )
                total_synced += len(batch)
                batch = []
                batch_bytes = 0
            batch.append(msg)
            batch_bytes += encoded_len

        if batch:
            self.sync(
                host_id=host_id,
                host_name=host_name,
                active_turns=active_turns,
                messages=batch,
            )
            total_synced += len(batch)

        return total_synced

    def claim_commands(self, host_id: str, limit: int = 5) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 20))
        res = self._post(
            "/openapi/bridge/commands/claim",
            {"hostId": host_id[:128], "limit": safe_limit},
            retry_on_stale=False,
        )
        self._capture_notify_ids(res)
        cmds = res.get("commands")
        return cmds if isinstance(cmds, list) else []

    def ack_command(
        self,
        host_id: str,
        command_id: str,
        status: str,
        error_msg: str = "",
    ) -> dict[str, Any]:
        return self._post(
            "/openapi/bridge/commands/ack",
            {
                "hostId": host_id[:128],
                "commandId": command_id,
                "status": status,
                "errorMsg": error_msg[:4000],
            },
            retry_on_stale=True,
        )
