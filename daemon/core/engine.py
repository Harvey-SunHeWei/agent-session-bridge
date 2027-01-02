#!/usr/bin/env python3
"""Multi-agent local session-bridge daemon engine (agy, claude, codex, cursor -> Feishu Miaoda)."""

from __future__ import annotations

import concurrent.futures
import hashlib
import logging
import os
import signal
import socket
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Any

from core.client import BridgeApiError, MiaodaBridgeClient
from core.media import attach_media_previews
from core.models import (
    TranscriptTailState,
    validate_session_key,
)
from core.notifier import SessionAttentionMonitor, extract_closing_prose_tail
from core.redactor import MAX_CONTENT_CHARS, redact_text
from providers.agy.provider import AgyProvider
from providers.claude.provider import ClaudeProvider
from providers.codex.provider import CodexProvider
from providers.cursor.provider import CursorProvider
from providers.registry import ProviderRegistry, parse_enabled_agents

logging.basicConfig(
    level=os.environ.get("BRIDGE_LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("bridge.engine")

DEFAULT_ENV_FILE = Path.home() / ".config" / "agent-session-bridge" / ".env"

ALLOWED_ENV_KEYS = frozenset(
    {
        "BRIDGE_API_BASE",
        "BRIDGE_API_KEY",
        "BRIDGE_HOST_ID",
        "BRIDGE_HOST_NAME",
        "BRIDGE_SESSION_LIMIT",
        "BRIDGE_ALLOW_INSECURE_LOOPBACK",
        "BRIDGE_LOG_LEVEL",
        "BRIDGE_APP_URL",
        "BRIDGE_NOTIFY_USER_OPEN_ID",
        "BRIDGE_NOTIFY_AS",
        "BRIDGE_NOTIFY_WEBHOOK_URL",
        "BRIDGE_NOTIFY_WEBHOOK_SECRET",
        "BRIDGE_NOTIFY_LONG_TURN_SEC",
        "BRIDGE_NOTIFY_COOLDOWN_SEC",
        "BRIDGE_WATCHDOG_SEC",
        "BRIDGE_MEDIA_PREVIEW",
        "BRIDGE_NOTIFY_DESKTOP",
        "BRIDGE_ENABLED_AGENTS",
        "BRIDGE_AGY_BIN",
        "BRIDGE_CLAUDE_BIN",
        "BRIDGE_CODEX_BIN",
        "BRIDGE_CURSOR_AGENT_BIN",
    }
)


def _unquote_env_value(raw: str) -> str:
    val = raw.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1]
    return val


def load_env_file(path: Path, strict_permissions: bool = True) -> dict[str, str]:
    """Safely read whitelisted BRIDGE_* keys from a 0600 regular file using O_NOFOLLOW."""
    if not path.exists():
        return {}

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise RuntimeError(f"无法安全打开配置文件 {path}（禁止软链接）: {exc}") from exc

    fd_owned = True
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise RuntimeError(f"配置文件 {path} 必须是常规文件")
        if strict_permissions:
            if st.st_uid != os.getuid():
                raise RuntimeError(f"配置文件 {path} 属主与当前用户不一致")
            if (st.st_mode & 0o077) != 0:
                raise RuntimeError(
                    f"配置文件 {path} 权限过宽 ({oct(st.st_mode & 0o777)})，必须为 0600"
                )
        fd_owned = False
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            content = f.read()
    except Exception:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        raise

    parsed: dict[str, str] = {}
    for raw_line in content.split("\n"):
        line = raw_line.rstrip("\r").strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if key not in ALLOWED_ENV_KEYS:
            continue
        parsed[key] = _unquote_env_value(val)
    return parsed


def _strip_internal_fields(summary: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in summary.items() if not k.startswith("_")}


class SessionBridgeDaemon:
    def __init__(
        self,
        client: MiaodaBridgeClient,
        host_id: str,
        host_name: str,
        session_limit: int = 20,
        max_workers: int = 4,
        notifier: SessionAttentionMonitor | None = None,
        registry: ProviderRegistry | None = None,
        enabled_agents_raw: str | None = None,
        agent_bins: dict[str, str] | None = None,
        enable_media_preview: bool = True,
    ) -> None:
        self.client = client
        self.host_id = host_id[:128]
        self.host_name = host_name[:128]
        self.session_limit = max(1, min(int(session_limit), 50))
        self.notifier = notifier
        self.enable_media_preview = bool(enable_media_preview)

        self._stop_event = threading.Event()
        self._state_lock = threading.Lock()
        self._tail_states: dict[str, TranscriptTailState] = {}
        self._watched_until: dict[str, float] = {}
        self._mobile_prompt_digests: dict[str, dict[str, float]] = {}
        self._pending_interactions: dict[str, dict[str, Any] | None] = {}
        self._streaming_drafts: dict[str, dict[str, Any] | None] = {}
        self._session_locks: dict[str, threading.Lock] = {}
        self._tail_locks: dict[str, threading.Lock] = {}
        self._queued_prompts: dict[str, set[str]] = {}
        self._active_command_ids: set[str] = set()
        self._cancelled_command_ids: set[str] = set()
        self._last_assistant_tails: dict[str, str] = {}
        self._prev_run_states: dict[str, str] = {}
        self._session_workspaces: dict[str, str] = {}
        self._last_activity_ts = time.monotonic()
        self._last_snapshot_digest = ""
        self._last_full_sessions_sync_ts = float("-inf")
        self._prompt_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=max(2, max_workers),
            thread_name_prefix="bridge-prompt",
        )
        self._short_pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=2,
            thread_name_prefix="bridge-short",
        )

        if registry is not None:
            self.registry = registry
        else:
            bins = agent_bins or {}
            providers = [
                AgyProvider(
                    agy_bin=bins.get("agy") or "agy",
                    on_draft_update=self._handle_draft_update,
                    on_interaction_change=self._handle_interaction_change,
                    on_turn_tick=self._sync_mid_turn_transcript,
                ),
                ClaudeProvider(
                    claude_bin=bins.get("claude") or "claude",
                    on_draft_update=self._handle_draft_update,
                    on_interaction_change=self._handle_interaction_change,
                    on_turn_tick=self._sync_mid_turn_transcript,
                ),
                CodexProvider(
                    codex_bin=bins.get("codex") or "codex",
                    on_draft_update=self._handle_draft_update,
                    on_interaction_change=self._handle_interaction_change,
                    on_turn_tick=self._sync_mid_turn_transcript,
                ),
                CursorProvider(
                    cursor_bin=bins.get("cursor") or "cursor-agent",
                    on_draft_update=self._handle_draft_update,
                    on_interaction_change=self._handle_interaction_change,
                    on_turn_tick=self._sync_mid_turn_transcript,
                ),
            ]
            self.registry = ProviderRegistry(
                providers=providers,
                enabled_filter=parse_enabled_agents(enabled_agents_raw),
            )

    def _get_session_lock(self, session_key: str) -> threading.Lock:
        with self._state_lock:
            lock = self._session_locks.get(session_key)
            if lock is None:
                lock = threading.Lock()
                self._session_locks[session_key] = lock
            return lock

    def _get_tail_lock(self, session_key: str) -> threading.Lock:
        with self._state_lock:
            lock = self._tail_locks.get(session_key)
            if lock is None:
                lock = threading.Lock()
                self._tail_locks[session_key] = lock
            return lock

    def _commit_tail_state(self, session_key: str, new_state: TranscriptTailState) -> None:
        with self._state_lock:
            self._tail_states[session_key] = new_state

    def _mark_watched(self, session_key: str, duration_sec: float = 900.0) -> None:
        now = time.monotonic()
        with self._state_lock:
            self._watched_until[session_key] = max(
                self._watched_until.get(session_key, 0.0),
                now + duration_sec,
            )
            self._last_activity_ts = now

    def _record_mobile_prompt(self, session_key: str, text: str) -> None:
        clean_text, _ = redact_text(text.strip(), max_chars=MAX_CONTENT_CHARS)
        digest = hashlib.sha256(clean_text.strip().encode("utf-8")).hexdigest()
        with self._state_lock:
            bucket = self._mobile_prompt_digests.setdefault(session_key, {})
            bucket[digest] = time.monotonic() + 1800.0

    def _tag_mobile_origin(
        self, session_key: str, messages: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        now = time.monotonic()
        with self._state_lock:
            bucket = self._mobile_prompt_digests.get(session_key)
            if not bucket:
                return messages
            expired = [k for k, exp in bucket.items() if exp <= now]
            for k in expired:
                bucket.pop(k, None)
            if not bucket:
                return messages
            for msg in messages:
                if msg.get("role") != "user":
                    continue
                digest = hashlib.sha256(
                    str(msg.get("contentMd") or "").strip().encode("utf-8")
                ).hexdigest()
                if digest in bucket:
                    msg["origin"] = "mobile"
        return messages

    def _safe_ack_command(self, command_id: str, status: str, error_msg: str = "") -> str:
        clean_err = ""
        if error_msg:
            clean_err, _ = redact_text(error_msg, max_chars=2000)
        for attempt in range(3):
            try:
                self.client.ack_command(self.host_id, command_id, status, clean_err)
                return "ok"
            except BridgeApiError as exc:
                if exc.status in (400, 404, 409):
                    logger.warning(
                        "ack_command rejected HTTP %d id=%s status=%s: %s",
                        exc.status,
                        command_id,
                        status,
                        exc,
                    )
                    return "conflict" if exc.status == 409 else "error"
                logger.warning(
                    "ack_command HTTP %d (attempt %d/3) id=%s status=%s: %s",
                    exc.status,
                    attempt + 1,
                    command_id,
                    status,
                    exc,
                )
            except Exception as exc:
                logger.warning(
                    "ack_command failed (attempt %d/3) id=%s status=%s: %s",
                    attempt + 1,
                    command_id,
                    status,
                    exc,
                )
            if attempt < 2:
                delay = 0.8 * (attempt + 1)
                if self._stop_event.is_set():
                    time.sleep(delay)
                else:
                    self._stop_event.wait(delay)
        return "error"

    def _build_session_patch(
        self,
        session_key: str,
        raw_summary: dict[str, Any] | None = None,
        last_synced_step: int | None = None,
    ) -> dict[str, Any] | None:
        summary = raw_summary
        if summary is None:
            try:
                summary = self.registry.get_session_summary(session_key)
            except Exception as exc:
                logger.warning("get_session_summary failed for %s: %s", session_key, exc)
                return None
        if summary is None:
            return None

        patch = _strip_internal_fields(summary)
        is_managed = self.registry.is_running(session_key)
        is_observing = self.registry.is_observing_waiting(session_key)
        with self._state_lock:
            interaction = self._pending_interactions.get(session_key)
            draft = self._streaming_drafts.get(session_key)

        if is_managed:
            patch["runState"] = "waiting" if interaction is not None else "running"
            patch["pendingInteraction"] = interaction
            patch["streamingDraft"] = draft
        elif is_observing and patch.get("runState") == "waiting":
            patch["pendingInteraction"] = interaction
            patch["streamingDraft"] = None
        else:
            patch["pendingInteraction"] = None
            patch["streamingDraft"] = None

        if last_synced_step is not None and last_synced_step >= 0:
            patch["lastSyncedStep"] = last_synced_step
        return patch

    def _handle_draft_update(self, session_key: str, draft: dict[str, Any] | None) -> None:
        with self._state_lock:
            self._streaming_drafts[session_key] = draft
            self._last_activity_ts = time.monotonic()
        try:
            patch = self._build_session_patch(session_key)
            if not patch:
                return
            self.client.sync(
                host_id=self.host_id,
                host_name=self.host_name,
                active_turns=max(1, self.registry.active_count()),
                sessions=[patch],
            )
        except Exception:
            logger.exception("Failed pushing streaming draft for session %s", session_key)

    def _handle_interaction_change(
        self, session_key: str, interaction: dict[str, Any] | None
    ) -> None:
        with self._state_lock:
            self._pending_interactions[session_key] = interaction
            self._last_activity_ts = time.monotonic()

        synced_patch: dict[str, Any] | None = None
        for attempt in range(3):
            try:
                patch = self._build_session_patch(session_key)
                if not patch:
                    if interaction is None:
                        return
                    with self._state_lock:
                        draft_snapshot = self._streaming_drafts.get(session_key)
                    agent_type = session_key.split(":", 1)[0] if ":" in session_key else "agy"
                    patch = {
                        "sessionId": session_key,
                        "agentType": agent_type,
                        "title": "(活跃会话)",
                        "workspace": "",
                        "runState": "waiting",
                        "pendingInteraction": interaction,
                        "streamingDraft": draft_snapshot,
                        "sourceUpdatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    }
                synced_patch = patch
                self.client.sync(
                    host_id=self.host_id,
                    host_name=self.host_name,
                    active_turns=max(1, self.registry.active_count()),
                    sessions=[patch],
                )
                self._refresh_notifier_allowlist()
                break
            except Exception as exc:
                logger.warning(
                    "Failed syncing interaction state (attempt %d/3) for %s: %s",
                    attempt + 1,
                    session_key,
                    exc,
                )
                if attempt < 2:
                    self._stop_event.wait(0.5 * (attempt + 1))

        if interaction is not None and self.notifier is not None:
            self.notifier.observe_interaction(
                session_id=session_key,
                session_title=str((synced_patch or {}).get("title") or "(活跃会话)"),
                workspace=str((synced_patch or {}).get("workspace") or ""),
                interaction=interaction,
            )

    def _prune_stale_session_state(self, now: float) -> list[str]:
        with self._state_lock:
            active_watches: list[str] = []
            for sk in list(self._watched_until.keys()):
                if self._watched_until[sk] > now or self.registry.is_running(sk):
                    active_watches.append(sk)
                else:
                    self._watched_until.pop(sk, None)
                    self._tail_states.pop(sk, None)
                    self._pending_interactions.pop(sk, None)
                    self._streaming_drafts.pop(sk, None)
                    self._mobile_prompt_digests.pop(sk, None)
                    self._last_assistant_tails.pop(sk, None)
                    if sk not in self._queued_prompts:
                        self._session_locks.pop(sk, None)
                        self._tail_locks.pop(sk, None)
            return active_watches

    def _sync_mid_turn_transcript(self, session_key: str) -> None:
        tail_lock = self._get_tail_lock(session_key)
        if not tail_lock.acquire(blocking=False):
            return
        try:
            with self._state_lock:
                prev_state = self._tail_states.get(session_key)
            try:
                if prev_state is None:
                    msgs, new_state, max_raw_step = self.registry.read_recent_messages(
                        session_key, limit=25
                    )
                else:
                    msgs, new_state, max_raw_step = self.registry.read_incremental_messages(
                        session_key, prev_state
                    )
            except Exception as exc:
                logger.debug("Mid-turn transcript read failed for %s: %s", session_key, exc)
                return

            if not msgs and max_raw_step < 0:
                if new_state != prev_state:
                    self._commit_tail_state(session_key, new_state)
                return

            self._tag_mobile_origin(session_key, msgs)
            self._prepare_messages_for_sync(session_key, msgs, attach_media=False)
            try:
                active_turns = max(1, self.registry.active_count())
                if msgs:
                    self.client.sync_messages_batched(
                        host_id=self.host_id,
                        host_name=self.host_name,
                        active_turns=active_turns,
                        messages=msgs,
                    )
                if max_raw_step >= 0:
                    summary = self.registry.get_session_summary(session_key)
                    watermark = max(
                        max_raw_step,
                        (int(summary["stepCount"]) - 1) if summary else -1,
                    )
                    patch = self._build_session_patch(
                        session_key, raw_summary=summary, last_synced_step=watermark
                    )
                    if patch:
                        self.client.sync(
                            host_id=self.host_id,
                            host_name=self.host_name,
                            active_turns=active_turns,
                            sessions=[patch],
                        )
                self._commit_tail_state(session_key, new_state)
            except Exception as exc:
                logger.debug("Mid-turn message sync failed for %s: %s", session_key, exc)
        finally:
            tail_lock.release()

    def _refresh_notifier_allowlist(self) -> None:
        if self.notifier is None:
            return
        allowed = getattr(self.client, "last_notify_enabled_session_ids", None)
        if allowed is not None:
            self.notifier.set_allowed_sessions(allowed)

    def _compute_snapshot_digest(
        self, session_patches: list[dict[str, Any]], agents_health: dict[str, Any]
    ) -> str:
        h = hashlib.blake2b(digest_size=16)
        for atype in sorted(agents_health.keys()):
            ah = agents_health[atype]
            h.update(f"{atype}:{ah.get('ready')}:{ah.get('transport')}\n".encode("utf-8"))
        for p in session_patches:
            inter = p.get("pendingInteraction")
            inter_id = str(inter.get("requestId") or "") if isinstance(inter, dict) else ""
            row_sig = (
                f"{p.get('sessionId')}|{p.get('agentType')}|{p.get('runState')}|"
                f"{p.get('stepCount')}|{p.get('sourceUpdatedAt')}|{p.get('title')}|"
                f"{p.get('isPinned')}|{p.get('lastPreview')}|{inter_id}\n"
            )
            h.update(row_sig.encode("utf-8", errors="replace"))
        return h.hexdigest()

    def _sync_once(self) -> int:
        extra_keys = (
            self.notifier.get_allowed_sessions() if self.notifier is not None else None
        )
        raw_sessions = self.registry.list_active_sessions(
            limit=self.session_limit,
            extra_session_keys=extra_keys if extra_keys else None,
        )
        agents_health = self.registry.collect_health()
        now = time.monotonic()

        session_patches: list[dict[str, Any]] = []
        running_local = 0
        seen_session_keys: set[str] = set()
        for raw_s in raw_sessions:
            sk = raw_s["sessionId"]
            seen_session_keys.add(sk)
            local_ws = str(raw_s.get("_localWorkspace") or "")
            if local_ws:
                with self._state_lock:
                    self._session_workspaces[sk] = local_ws
            patch = self._build_session_patch(sk, raw_summary=raw_s)
            if not patch:
                continue
            if patch["runState"] in ("running", "waiting"):
                running_local += 1
                self._mark_watched(sk, duration_sec=600.0)
            if patch["runState"] != "waiting":
                self.registry.clear_observer_backoff(sk)
            if (
                patch["runState"] == "waiting"
                and not self.registry.is_running(sk)
                and not self.registry.is_observing_waiting(sk)
            ):
                if local_ws and Path(local_ws).is_dir():
                    self.registry.ensure_waiting_observer(sk, local_ws)
            session_patches.append(patch)

        with self._state_lock:
            active_cmd_ids = sorted(self._active_command_ids)
        active_turns = max(running_local, self.registry.active_count(), len(active_cmd_ids))

        allowlist_hydrated = (self.notifier is None) or (
            getattr(self.client, "last_notify_enabled_session_ids", None) is not None
        )
        snapshot_digest = self._compute_snapshot_digest(session_patches, agents_health)
        need_full_sessions = (
            not allowlist_hydrated
            or active_turns > 0
            or snapshot_digest != self._last_snapshot_digest
            or (now - self._last_full_sessions_sync_ts) >= 30.0
        )
        agy_health = agents_health.get("agy") or {}
        meta = {
            "version": "1.0.0",
            "acpReady": bool(agy_health.get("ready")),
            "sharedServer": agy_health.get("transport") == "shared-server",
            "defaultMode": "accept-edits",
            "agents": agents_health,
        }
        if need_full_sessions:
            self.client.sync(
                host_id=self.host_id,
                host_name=self.host_name,
                active_turns=active_turns,
                sessions=session_patches,
                meta=meta,
                replace_sessions=bool(session_patches) and allowlist_hydrated,
                active_command_ids=active_cmd_ids,
            )
            if allowlist_hydrated:
                self._last_snapshot_digest = snapshot_digest
                self._last_full_sessions_sync_ts = now
        else:
            self.client.sync(
                host_id=self.host_id,
                host_name=self.host_name,
                active_turns=active_turns,
                meta=meta,
                active_command_ids=active_cmd_ids,
            )

        self._refresh_notifier_allowlist()
        if self.notifier is not None:
            # Evaluate running/waiting -> idle edges AFTER sync & allowlist refresh so sync exceptions
            # never drop an edge and freshly enabled toggles never miss closing decision tails.
            assistant_tails: dict[str, str] = {}
            for patch in session_patches:
                sk = str(patch.get("sessionId") or "")
                cur_rs = str(patch.get("runState") or "idle")
                prev_rs = self._prev_run_states.get(sk)
                if (
                    sk
                    and prev_rs in ("running", "waiting")
                    and cur_rs == "idle"
                    and self.notifier.is_session_allowed(sk)
                ):
                    try:
                        recent_msgs, _, _ = self.registry.read_recent_messages(sk, limit=6)
                        for m in reversed(recent_msgs):
                            if m.get("role") == "assistant" and str(m.get("contentMd") or "").strip():
                                tail = extract_closing_prose_tail(str(m["contentMd"]))
                                if tail:
                                    assistant_tails[sk] = tail
                                    with self._state_lock:
                                        self._last_assistant_tails[sk] = tail
                                break
                    except Exception:
                        with self._state_lock:
                            cached_tail = self._last_assistant_tails.get(sk)
                        if cached_tail:
                            assistant_tails[sk] = cached_tail
            self.notifier.observe_sessions(session_patches, assistant_tails=assistant_tails)
            self.notifier.observe_provider_health(agents_health)

        # Commit _prev_run_states only after sync + observe_sessions succeeded, and prune strictly by unseen keys
        for patch in session_patches:
            sk = str(patch.get("sessionId") or "")
            if sk:
                self._prev_run_states[sk] = str(patch.get("runState") or "idle")
        if len(self._prev_run_states) > 100:
            for old_sk in list(self._prev_run_states.keys()):
                if old_sk not in seen_session_keys:
                    self._prev_run_states.pop(old_sk, None)
        with self._state_lock:
            if len(self._session_workspaces) > 100:
                for old_sk in list(self._session_workspaces.keys()):
                    if old_sk not in seen_session_keys and old_sk not in self._watched_until:
                        self._session_workspaces.pop(old_sk, None)

        active_watches = self._prune_stale_session_state(now)
        for sk in active_watches:
            if self.registry.is_running(sk):
                continue
            tail_lock = self._get_tail_lock(sk)
            if not tail_lock.acquire(blocking=False):
                continue
            try:
                with self._state_lock:
                    prev_state = self._tail_states.get(sk)
                try:
                    if prev_state is None:
                        msgs, new_state, max_raw_step = self.registry.read_recent_messages(
                            sk, limit=35
                        )
                    else:
                        msgs, new_state, max_raw_step = self.registry.read_incremental_messages(
                            sk, prev_state
                        )
                except Exception as exc:
                    logger.warning("Failed reading transcript for %s: %s", sk, exc)
                    continue

                if not msgs and max_raw_step < 0:
                    if new_state != prev_state:
                        self._commit_tail_state(sk, new_state)
                    continue

                self._tag_mobile_origin(sk, msgs)
                self._prepare_messages_for_sync(sk, msgs, media_budget_sec=3.0)
                try:
                    if msgs:
                        self.client.sync_messages_batched(
                            host_id=self.host_id,
                            host_name=self.host_name,
                            active_turns=active_turns,
                            messages=msgs,
                        )
                    if max_raw_step >= 0:
                        summary = self.registry.get_session_summary(sk)
                        watermark = max(
                            max_raw_step,
                            (int(summary["stepCount"]) - 1) if summary else -1,
                        )
                        patch = self._build_session_patch(
                            sk, raw_summary=summary, last_synced_step=watermark
                        )
                        if patch:
                            self.client.sync(
                                host_id=self.host_id,
                                host_name=self.host_name,
                                active_turns=active_turns,
                                sessions=[patch],
                            )
                    self._commit_tail_state(sk, new_state)
                except Exception as exc:
                    logger.warning("Failed syncing incremental messages for %s: %s", sk, exc)
            finally:
                tail_lock.release()

        return active_turns

    def _exec_load_recent(self, cmd: dict[str, Any]) -> None:
        cmd_id = str(cmd["id"])
        raw_sid = str(cmd["sessionId"])
        try:
            sk = validate_session_key(raw_sid)
            raw_limit = (cmd.get("payload") or {}).get("limit") or 35
            limit = max(1, min(int(raw_limit), 60))
            summary = self.registry.get_session_summary(sk)
            if summary is None:
                self._safe_ack_command(cmd_id, "failed", "本机未找到该顶层活跃会话")
                return

            self._mark_watched(sk)
            tail_lock = self._get_tail_lock(sk)
            with tail_lock:
                msgs, new_state, max_raw_step = self.registry.read_recent_messages(sk, limit=limit)
                self._tag_mobile_origin(sk, msgs)
                self._prepare_messages_for_sync(
                    sk, msgs, local_workspace=str(summary.get("_localWorkspace") or "")
                )
                if msgs:
                    self.client.sync_messages_batched(
                        host_id=self.host_id,
                        host_name=self.host_name,
                        active_turns=self.registry.active_count(),
                        messages=msgs,
                    )

                watermark = max(max_raw_step, max(0, int(summary.get("stepCount") or 0) - 1))
                patch = self._build_session_patch(
                    sk, raw_summary=summary, last_synced_step=watermark
                )
                if patch:
                    self.client.sync(
                        host_id=self.host_id,
                        host_name=self.host_name,
                        active_turns=self.registry.active_count(),
                        sessions=[patch],
                    )
                self._commit_tail_state(sk, new_state)

            self._safe_ack_command(cmd_id, "done")
            logger.info("Loaded %d recent messages for session=%s (watermark=%d)", len(msgs), sk, watermark)
        except Exception as exc:
            logger.exception("load_recent failed for %s", raw_sid)
            self._safe_ack_command(cmd_id, "failed", str(exc))

    def _prepare_messages_for_sync(
        self,
        session_key: str,
        msgs: list[dict[str, Any]],
        local_workspace: str = "",
        attach_media: bool = True,
        media_budget_sec: float = 5.0,
    ) -> None:
        if not msgs:
            return
        for msg in reversed(msgs):
            if msg.get("role") == "assistant" and str(msg.get("contentMd") or "").strip():
                tail = extract_closing_prose_tail(str(msg["contentMd"]))
                if tail:
                    with self._state_lock:
                        self._last_assistant_tails[session_key] = tail
                break
        if not attach_media or not self.enable_media_preview:
            return
        ws = local_workspace
        if not ws:
            with self._state_lock:
                ws = self._session_workspaces.get(session_key, "")
        try:
            attach_media_previews(
                msgs,
                session_key,
                local_workspace=ws,
                total_budget_sec=media_budget_sec,
            )
        except Exception as exc:
            logger.debug("Media preview extraction skipped for %s: %s", session_key, exc)

    def _is_cmd_cancelled(self, cmd_id: str) -> bool:
        with self._state_lock:
            return cmd_id in self._cancelled_command_ids

    def _exec_send_prompt(self, cmd: dict[str, Any], wait_timeout_sec: float = 180.0) -> None:
        cmd_id = str(cmd["id"])
        raw_sid = str(cmd["sessionId"])
        payload = cmd.get("payload") or {}
        text = str(payload.get("text") or "").strip()
        mode = str(payload.get("mode") or "accept-edits")

        with self._state_lock:
            self._active_command_ids.add(cmd_id)

        sk = raw_sid
        try:
            try:
                sk = validate_session_key(raw_sid)
            except ValueError as exc:
                self._safe_ack_command(cmd_id, "failed", str(exc))
                return

            if not text:
                self._safe_ack_command(cmd_id, "failed", "指令内容为空")
                return

            self._mark_watched(sk, duration_sec=1800.0)
            self._record_mobile_prompt(sk, text)

            with self._state_lock:
                self._queued_prompts.setdefault(sk, set()).add(cmd_id)

            lock = self._get_session_lock(sk)
            with lock:
                if self._stop_event.is_set() or self._is_cmd_cancelled(cmd_id):
                    self._safe_ack_command(cmd_id, "failed", "指令在排队期间已被取消")
                    return

                wait_deadline = time.monotonic() + wait_timeout_sec
                still_busy = False
                while time.monotonic() < wait_deadline:
                    if self._stop_event.is_set() or self._is_cmd_cancelled(cmd_id):
                        self._safe_ack_command(cmd_id, "failed", "指令在排队期间已被取消")
                        return
                    summary = self.registry.get_session_summary(sk)
                    if summary is None:
                        self._safe_ack_command(cmd_id, "failed", "本机未找到该活跃会话")
                        return
                    if summary["runState"] not in ("running", "waiting"):
                        still_busy = False
                        break
                    # For non-live-sync providers (e.g. Claude interactive TUI) where desktop is open
                    # and not managed by this daemon, delegate immediately to the provider's fail-fast
                    # conflict guard instead of stalling a worker thread for 180s.
                    caps = summary.get("capabilities") or {}
                    if not caps.get("canLiveSyncDesktop") and not self.registry.is_running(sk):
                        still_busy = False
                        break
                    still_busy = True
                    logger.info("Session %s busy locally (%s), waiting...", sk, summary["runState"])
                    self._stop_event.wait(min(2.0, max(0.05, wait_deadline - time.monotonic())))

                if self._stop_event.is_set() or self._is_cmd_cancelled(cmd_id):
                    self._safe_ack_command(cmd_id, "failed", "指令在排队期间已被取消")
                    return
                if still_busy:
                    self._safe_ack_command(
                        cmd_id, "failed", "本机桌面端长时间占用该会话（超时），已取消排队"
                    )
                    return

                summary = self.registry.get_session_summary(sk)
                if summary is None:
                    self._safe_ack_command(cmd_id, "failed", "本机未找到该活跃会话")
                    return

                local_workspace = str(summary.get("_localWorkspace") or "")
                if not local_workspace or not Path(local_workspace).is_dir():
                    self._safe_ack_command(
                        cmd_id, "failed", "会话工作区目录不存在或不可访问，已拒绝执行"
                    )
                    return

                ack_res = self._safe_ack_command(cmd_id, "running")
                if ack_res == "conflict":
                    logger.warning("Skipping expired/terminal send_prompt id=%s", cmd_id)
                    return

                if self._stop_event.is_set() or self._is_cmd_cancelled(cmd_id):
                    self._safe_ack_command(cmd_id, "failed", "指令在启动前已被取消")
                    return

                ok, info = self.registry.run_prompt(
                    session_key=sk,
                    workspace=local_workspace,
                    prompt_text=text,
                    mode=mode,
                    command_id=cmd_id,
                    is_pre_cancelled=lambda: self._stop_event.is_set() or self._is_cmd_cancelled(cmd_id),
                )

                if info == "detached_on_shutdown":
                    self._safe_ack_command(cmd_id, "done")
                    return

                with self._state_lock:
                    self._streaming_drafts[sk] = None
                    self._pending_interactions[sk] = None

                max_raw_step = -1
                tail_lock = self._get_tail_lock(sk)
                try:
                    with tail_lock:
                        msgs, new_state, max_raw_step = self.registry.read_recent_messages(
                            sk, limit=35
                        )
                        self._tag_mobile_origin(sk, msgs)
                        self._prepare_messages_for_sync(
                            sk, msgs, local_workspace=local_workspace
                        )
                        if msgs:
                            self.client.sync_messages_batched(
                                host_id=self.host_id,
                                host_name=self.host_name,
                                active_turns=self.registry.active_count(),
                                messages=msgs,
                            )
                        self._commit_tail_state(sk, new_state)
                except Exception as sync_exc:
                    logger.warning("Post-turn transcript sync failed for %s: %s", sk, sync_exc)

                refreshed = self.registry.get_session_summary(sk)
                if ok:
                    self._safe_ack_command(cmd_id, "done")
                    logger.info("Completed send_prompt for session=%s (%s)", sk, info)
                else:
                    self._safe_ack_command(cmd_id, "failed", info)
                    logger.warning("send_prompt failed for session=%s: %s", sk, info)
                    if (
                        self.notifier is not None
                        and not self._stop_event.is_set()
                        and "已取消" not in info
                    ):
                        self._refresh_notifier_allowlist()
                        self.notifier.notify_command_failed(
                            session_id=sk,
                            session_title=str((refreshed or summary).get("title") or "(活跃会话)"),
                            workspace=str((refreshed or summary).get("workspace") or ""),
                            error_msg=info,
                        )

                watermark = max(
                    max_raw_step,
                    (int(refreshed["stepCount"]) - 1) if refreshed else -1,
                )
                patch = self._build_session_patch(
                    sk, raw_summary=refreshed, last_synced_step=watermark
                )
                if patch:
                    if ok:
                        patch["runState"] = "idle"
                    elif refreshed and refreshed.get("runState") in ("running", "waiting", "error"):
                        patch["runState"] = refreshed["runState"]
                    else:
                        patch["runState"] = "idle"
                    patch["streamingDraft"] = None
                    patch["pendingInteraction"] = None
                    try:
                        self.client.sync(
                            host_id=self.host_id,
                            host_name=self.host_name,
                            active_turns=self.registry.active_count(),
                            sessions=[patch],
                        )
                    except Exception as patch_exc:
                        logger.warning("Post-turn session patch sync failed for %s: %s", sk, patch_exc)
        except Exception as exc:
            logger.exception("Unhandled error in send_prompt for %s", sk)
            with self._state_lock:
                self._streaming_drafts[sk] = None
                self._pending_interactions[sk] = None
            self._safe_ack_command(cmd_id, "failed", str(exc))
        finally:
            with self._state_lock:
                qset = self._queued_prompts.get(sk)
                if qset is not None:
                    qset.discard(cmd_id)
                    if not qset:
                        self._queued_prompts.pop(sk, None)
                self._active_command_ids.discard(cmd_id)
                self._cancelled_command_ids.discard(cmd_id)

    def _cancel_session_work(self, session_key: str) -> bool:
        cancelled_any = self.registry.cancel(session_key)
        with self._state_lock:
            queued = set(self._queued_prompts.get(session_key, set()))
            if queued:
                self._cancelled_command_ids.update(queued)
                cancelled_any = True
        return cancelled_any

    def _dispatch_command(self, cmd: dict[str, Any]) -> None:
        cmd_id = str(cmd.get("id") or "")
        cmd_type = str(cmd.get("cmdType") or "")
        raw_sid = str(cmd.get("sessionId") or "")
        payload = cmd.get("payload") or {}
        logger.info("Claimed command id=%s type=%s session=%s", cmd_id, cmd_type, raw_sid)
        with self._state_lock:
            self._last_activity_ts = time.monotonic()

        try:
            sk = validate_session_key(raw_sid)
        except ValueError as exc:
            self._safe_ack_command(cmd_id, "failed", str(exc))
            return

        if cmd_type == "load_recent":
            self._short_pool.submit(self._exec_load_recent, cmd)
        elif cmd_type == "send_prompt":
            with self._state_lock:
                self._queued_prompts.setdefault(sk, set()).add(cmd_id)
                self._active_command_ids.add(cmd_id)
            try:
                self._prompt_pool.submit(self._exec_send_prompt, cmd)
            except Exception as exc:
                with self._state_lock:
                    qset = self._queued_prompts.get(sk)
                    if qset is not None:
                        qset.discard(cmd_id)
                        if not qset:
                            self._queued_prompts.pop(sk, None)
                    self._active_command_ids.discard(cmd_id)
                self._safe_ack_command(cmd_id, "failed", f"无法提交执行任务: {exc}")
        elif cmd_type == "cancel_turn":
            stopped = self._cancel_session_work(sk)
            self._safe_ack_command(
                cmd_id,
                "done" if stopped else "failed",
                "" if stopped else "当前会话没有由桥接进程托管的执行或排队指令",
            )
        elif cmd_type == "respond_interaction":
            req_id = str(payload.get("requestId") or "")
            opt_id = payload.get("optionId")
            opt_ids = payload.get("optionIds")
            txt = payload.get("text")
            ok, err_msg = self.registry.resolve_interaction(
                sk,
                req_id,
                opt_id,
                txt,
                option_ids=opt_ids if isinstance(opt_ids, list) else None,
            )
            self._safe_ack_command(cmd_id, "done" if ok else "failed", err_msg)
        else:
            self._safe_ack_command(cmd_id, "failed", f"未知指令类型: {cmd_type}")

    def run_forever(self) -> None:
        logger.info(
            "Starting agent-session-bridge daemon host_id=%s host_name=%s providers=%s api_base=%s",
            self.host_id,
            self.host_name,
            ",".join(self.registry.provider_types),
            self.client.api_base,
        )
        last_sync_ts = float("-inf")
        backoff = 1.0

        try:
            while not self._stop_event.is_set():
                now = time.monotonic()
                with self._state_lock:
                    recently_active = (now - self._last_activity_ts) < 45.0
                is_busy = recently_active or self.registry.active_count() > 0
                sync_interval = 2.5 if is_busy else 10.0
                poll_interval = 1.2 if is_busy else 3.5

                sync_attempted = False
                sync_ok = False
                if now - last_sync_ts >= sync_interval:
                    sync_attempted = True
                    try:
                        active_turns = self._sync_once()
                        sync_ok = True
                        last_sync_ts = time.monotonic()
                        if active_turns > 0:
                            with self._state_lock:
                                self._last_activity_ts = last_sync_ts
                    except Exception as exc:
                        sync_ok = False
                        logger.warning("Bridge sync error: %s", exc)

                claim_ok = True
                try:
                    cmds = self.client.claim_commands(self.host_id, limit=5)
                    self._refresh_notifier_allowlist()
                    for cmd in cmds:
                        try:
                            self._dispatch_command(cmd)
                        except Exception:
                            logger.exception("Failed dispatching command %s", cmd.get("id"))
                except Exception as exc:
                    claim_ok = False
                    logger.warning("Bridge claim error: %s", exc)

                # Compute connectivity strictly from actually-executed probes (never default skipped sync to True)
                cloud_ok = (sync_ok and claim_ok) if sync_attempted else claim_ok
                any_ok = (sync_attempted and sync_ok) or claim_ok
                if self.notifier is not None:
                    self.notifier.observe_cloud_connectivity(cloud_ok)

                if any_ok:
                    backoff = 1.0
                    self._stop_event.wait(poll_interval)
                else:
                    logger.warning("Bridge connectivity failed; backing off %.1fs", backoff)
                    self._stop_event.wait(backoff)
                    backoff = min(backoff * 2.0, 20.0)
        finally:
            self.registry.detach_all()
            if self.notifier is not None:
                self.notifier.shutdown()
            self._short_pool.shutdown(wait=True, cancel_futures=True)
            self._prompt_pool.shutdown(wait=True, cancel_futures=False)
            self.client.close()
            logger.info("Daemon stopped cleanly.")

    def stop(self) -> None:
        self._stop_event.set()


def _parse_session_limit(raw: str | None) -> int:
    if not raw:
        return 20
    try:
        return max(1, min(int(raw), 50))
    except ValueError:
        logger.warning("Invalid BRIDGE_SESSION_LIMIT=%r, falling back to 20", raw)
        return 20


def _parse_float_cfg(raw: str | None, default: float, min_val: float, max_val: float) -> float:
    if not raw:
        return default
    try:
        return max(min_val, min(float(raw), max_val))
    except ValueError:
        return default


def main() -> int:
    env_file = Path(os.environ.get("BRIDGE_ENV_FILE", str(DEFAULT_ENV_FILE)))
    try:
        file_cfg = load_env_file(env_file, strict_permissions=True)
    except RuntimeError as exc:
        logger.error("%s", exc)
        return 2

    def get_cfg(key: str, default: str = "") -> str:
        val = os.environ.get(key)
        if val is not None and val.strip():
            return val.strip()
        return file_cfg.get(key, default).strip()

    api_base = get_cfg("BRIDGE_API_BASE")
    api_key = get_cfg("BRIDGE_API_KEY")
    if not api_base or not api_key:
        logger.error(
            "Missing BRIDGE_API_BASE or BRIDGE_API_KEY. Configure them in %s (chmod 600).",
            env_file,
        )
        return 2

    hostname = socket.gethostname()
    host_id = get_cfg("BRIDGE_HOST_ID", hostname) or hostname
    host_name = get_cfg("BRIDGE_HOST_NAME", hostname) or hostname
    session_limit = _parse_session_limit(get_cfg("BRIDGE_SESSION_LIMIT"))
    allow_loopback = get_cfg("BRIDGE_ALLOW_INSECURE_LOOPBACK").lower() in ("1", "true", "yes")

    notify_open_id = get_cfg("BRIDGE_NOTIFY_USER_OPEN_ID")
    # Default to `bot` so Feishu triggers mobile OS lock-screen/banner push notifications!
    # When BRIDGE_NOTIFY_WEBHOOK_URL is set, custom bot webhook takes priority (zero Open Platform scope needed).
    notify_as = get_cfg("BRIDGE_NOTIFY_AS", "bot").lower()
    notify_webhook_url = get_cfg("BRIDGE_NOTIFY_WEBHOOK_URL")
    notify_webhook_secret = get_cfg("BRIDGE_NOTIFY_WEBHOOK_SECRET")
    app_url = get_cfg("BRIDGE_APP_URL") or api_base
    long_turn_sec = _parse_float_cfg(get_cfg("BRIDGE_NOTIFY_LONG_TURN_SEC"), 180.0, 0.0, 86400.0)
    watchdog_sec = _parse_float_cfg(get_cfg("BRIDGE_WATCHDOG_SEC"), 180.0, 0.0, 86400.0)
    if 0.0 < watchdog_sec < 30.0:
        watchdog_sec = 30.0
    cooldown_sec = _parse_float_cfg(get_cfg("BRIDGE_NOTIFY_COOLDOWN_SEC"), 30.0, 1.0, 3600.0)
    desktop_raw = get_cfg("BRIDGE_NOTIFY_DESKTOP", "true").lower()
    enable_desktop = desktop_raw not in ("0", "false", "no", "off")
    media_raw = get_cfg("BRIDGE_MEDIA_PREVIEW", "true").lower()
    enable_media_preview = media_raw not in ("0", "false", "no", "off")

    enabled_agents = get_cfg("BRIDGE_ENABLED_AGENTS", "auto")
    agent_bins = {
        "agy": get_cfg("BRIDGE_AGY_BIN", "agy"),
        "claude": get_cfg("BRIDGE_CLAUDE_BIN", "claude"),
        "codex": get_cfg("BRIDGE_CODEX_BIN", "codex"),
        "cursor": get_cfg("BRIDGE_CURSOR_AGENT_BIN", "cursor-agent"),
    }

    try:
        client = MiaodaBridgeClient(
            api_base=api_base,
            api_key=api_key,
            allow_insecure_loopback=allow_loopback,
        )
    except ValueError as exc:
        logger.error("Invalid client config: %s", exc)
        return 2

    notifier = SessionAttentionMonitor(
        host_name=host_name,
        app_url=app_url,
        feishu_open_id=notify_open_id,
        feishu_send_as=notify_as,
        feishu_webhook_url=notify_webhook_url,
        feishu_webhook_secret=notify_webhook_secret,
        enable_desktop=enable_desktop,
        long_turn_threshold_sec=long_turn_sec,
        watchdog_threshold_sec=watchdog_sec,
        cooldown_sec=cooldown_sec,
        require_opt_in=True,
    )
    if notifier.enabled:
        logger.info(
            "Attention notifier enabled (feishu_channel=%s, opt_in=per-session, desktop=%s, long_turn_sec=%.0f, watchdog_sec=%.0f, cooldown_sec=%.0f)",
            notifier.feishu_channel,
            notifier.enable_desktop,
            notifier.long_turn_threshold_sec,
            notifier.watchdog_threshold_sec,
            notifier.cooldown_sec,
        )

    daemon = SessionBridgeDaemon(
        client=client,
        host_id=host_id,
        host_name=host_name,
        session_limit=session_limit,
        notifier=notifier,
        enabled_agents_raw=enabled_agents,
        agent_bins=agent_bins,
        enable_media_preview=enable_media_preview,
    )

    def _on_signal(_signum: int, _frame: Any) -> None:
        daemon.stop()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    if "--once" in sys.argv:
        try:
            daemon._sync_once()
            logger.info("Single sync completed.")
            return 0
        finally:
            notifier.shutdown()
            daemon._short_pool.shutdown(wait=True, cancel_futures=True)
            daemon._prompt_pool.shutdown(wait=True, cancel_futures=True)
            client.close()

    daemon.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
