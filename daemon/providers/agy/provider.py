"""Antigravity (agy) AgentProvider wrapping SQLite/transcript store, shared server PTY, and ACP fallback."""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path
from typing import Any

from core.models import (
    AgentCapabilities,
    ProviderHealth,
    TranscriptTailState,
    make_session_key,
)
from providers.agy.acp import AcpSessionExecutor
from providers.agy.shared_server import (
    SharedServerExecutor,
    get_session_lock_holder_pid,
    get_shared_server_pid,
)
from providers.agy.store import (
    BRAIN_DIR,
    SUMMARIES_DB,
    TranscriptTailState as AgyTailState,
    get_session_summary as agy_get_session_summary,
    list_active_sessions as agy_list_active_sessions,
    read_incremental_messages as agy_read_incremental_messages,
    read_recent_messages as agy_read_recent_messages,
)
from providers.base import (
    AgentProvider,
    DraftCallback,
    InteractionCallback,
    PreCancelCheck,
    TurnTickCallback,
)

logger = logging.getLogger("bridge.provider.agy")


def _to_agy_tail(state: TranscriptTailState) -> AgyTailState:
    return AgyTailState(
        inode=state.inode,
        offset=state.offset,
        last_assistant_msg=state.last_assistant,
        last_assistant_tool_cursor=state.tool_cursor,
    )


def _from_agy_tail(state: AgyTailState, max_step: int = -1) -> TranscriptTailState:
    return TranscriptTailState(
        inode=state.inode,
        offset=state.offset,
        last_assistant=state.last_assistant_msg,
        tool_cursor=state.last_assistant_tool_cursor,
        last_step_index=max_step,
    )


def _wrap_summary(raw: dict[str, Any], capabilities: AgentCapabilities) -> dict[str, Any]:
    out = dict(raw)
    native_id = str(out["sessionId"])
    out["agentType"] = "agy"
    out["sessionId"] = make_session_key("agy", native_id)
    out["capabilities"] = capabilities.to_dict()
    return out


def _wrap_messages(msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    wrapped: list[dict[str, Any]] = []
    for m in msgs:
        item = dict(m)
        item["sessionId"] = make_session_key("agy", str(item["sessionId"]))
        wrapped.append(item)
    return wrapped


class AgyProvider(AgentProvider):
    """Full-featured Antigravity CLI provider (shared server live sync + multi-select + ACP fallback)."""

    agent_type = "agy"

    def __init__(
        self,
        agy_bin: str = "agy",
        db_path: Path = SUMMARIES_DB,
        brain_dir: Path = BRAIN_DIR,
        on_draft_update: DraftCallback | None = None,
        on_interaction_change: InteractionCallback | None = None,
        on_turn_tick: TurnTickCallback | None = None,
    ) -> None:
        super().__init__(
            on_draft_update=on_draft_update,
            on_interaction_change=on_interaction_change,
            on_turn_tick=on_turn_tick,
        )
        self.agy_bin = agy_bin or "agy"
        self.db_path = db_path
        self.brain_dir = brain_dir

        def _draft_cb(native_sid: str, draft: dict[str, Any] | None) -> None:
            if self._on_draft_update:
                self._on_draft_update(make_session_key("agy", native_sid), draft)

        def _inter_cb(native_sid: str, inter: dict[str, Any] | None) -> None:
            if self._on_interaction_change:
                self._on_interaction_change(make_session_key("agy", native_sid), inter)

        def _tick_cb(native_sid: str) -> None:
            if self._on_turn_tick:
                self._on_turn_tick(make_session_key("agy", native_sid))

        self._wrapped_inter_cb = _inter_cb
        self._wrapped_tick_cb = _tick_cb

        acp_argv = [self.agy_bin, "acp"] if self.agy_bin != "agy" else None
        self.acp_executor = AcpSessionExecutor(
            on_draft_update=_draft_cb,
            on_interaction_change=_inter_cb,
            command_argv=acp_argv,
        )
        self.shared_executor = SharedServerExecutor(
            agy_bin=self.agy_bin,
            db_path=self.db_path,
            brain_dir=self.brain_dir,
        )

    def _resolve_bin(self) -> str | None:
        if os.path.isabs(self.agy_bin):
            return self.agy_bin if os.access(self.agy_bin, os.X_OK) else None
        found = shutil.which(self.agy_bin)
        if found:
            return found
        fallback = Path.home() / ".local" / "bin" / "agy"
        if fallback.exists() and os.access(fallback, os.X_OK):
            return str(fallback)
        return None

    def health(self) -> ProviderHealth:
        bin_path = self._resolve_bin()
        has_store = self.db_path.exists()
        shared_pid = get_shared_server_pid(agy_bin=bin_path or self.agy_bin) if bin_path else None
        installed = bool(bin_path or has_store)
        ready = bool(bin_path and has_store)
        caps = AgentCapabilities(
            can_send_prompt=bool(bin_path),
            can_cancel=bool(bin_path),
            can_stream_draft=bool(bin_path),
            can_live_sync_desktop=bool(shared_pid is not None),
            can_interact_permission=bool(bin_path),
            can_interact_multiselect=bool(shared_pid is not None),
            supported_modes=("accept-edits", "plan"),
        )
        transport = "shared-server" if shared_pid is not None else ("acp" if bin_path else "none")
        detail = (
            f"shared server PID {shared_pid}"
            if shared_pid is not None
            else ("ACP mode" if bin_path else "未检测到 agy CLI")
        )
        return ProviderHealth(
            agent_type="agy",
            installed=installed,
            ready=ready,
            transport=transport,
            detail=detail,
            capabilities=caps,
        )

    def list_active_sessions(
        self,
        limit: int = 15,
        extra_native_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        if not self.db_path.exists():
            return []
        caps = self.health().capabilities
        rows = agy_list_active_sessions(
            limit=limit,
            db_path=self.db_path,
            extra_session_ids=extra_native_ids,
        )
        return [_wrap_summary(r, caps) for r in rows]

    def get_session_summary(self, native_id: str) -> dict[str, Any] | None:
        if not self.db_path.exists():
            return None
        row = agy_get_session_summary(native_id, db_path=self.db_path)
        if row is None:
            return None
        return _wrap_summary(row, self.health().capabilities)

    def read_recent_messages(
        self, native_id: str, limit: int = 35
    ) -> tuple[list[dict[str, Any]], TranscriptTailState, int]:
        msgs, st, max_step = agy_read_recent_messages(
            native_id, limit=limit, brain_dir=self.brain_dir
        )
        return _wrap_messages(msgs), _from_agy_tail(st, max_step), max_step

    def read_incremental_messages(
        self, native_id: str, prev_state: TranscriptTailState
    ) -> tuple[list[dict[str, Any]], TranscriptTailState, int]:
        msgs, st, max_step = agy_read_incremental_messages(
            native_id, _to_agy_tail(prev_state), brain_dir=self.brain_dir
        )
        return _wrap_messages(msgs), _from_agy_tail(st, max_step), max_step

    def is_running(self, native_id: str) -> bool:
        return self.shared_executor.is_running(native_id) or self.acp_executor.is_running(native_id)

    def is_observing_waiting(self, native_id: str) -> bool:
        return self.shared_executor.is_observing_waiting(native_id)

    def clear_observer_backoff(self, native_id: str) -> None:
        self.shared_executor.clear_observer_backoff(native_id)

    def ensure_waiting_observer(self, native_id: str, workspace: str) -> bool:
        if self.is_running(native_id) or self.is_observing_waiting(native_id):
            return False
        bin_path = self._resolve_bin()
        if not bin_path:
            return False
        server_pid = get_shared_server_pid(agy_bin=bin_path)
        if server_pid is None:
            return False
        lock_pid = get_session_lock_holder_pid(native_id)
        if lock_pid is not None and lock_pid != server_pid:
            server_pid = get_shared_server_pid(agy_bin=bin_path, force_refresh=True)
        if server_pid is None or (lock_pid is not None and lock_pid != server_pid):
            return False
        self.shared_executor.agy_bin = bin_path
        return self.shared_executor.start_waiting_observer(
            session_id=native_id,
            workspace=workspace,
            on_interaction_change=self._wrapped_inter_cb,
        )

    def active_count(self) -> int:
        return self.shared_executor.active_count() + self.acp_executor.active_count()

    def cancel(self, native_id: str) -> bool:
        return self.shared_executor.cancel(native_id) or self.acp_executor.cancel(native_id)

    def detach_all(self) -> None:
        self.shared_executor.detach_all()
        self.acp_executor.cancel_all()

    def resolve_interaction(
        self,
        native_id: str,
        request_id: str,
        option_id: str | None = None,
        text: str | None = None,
        option_ids: list[str] | None = None,
    ) -> tuple[bool, str]:
        if self.shared_executor.is_running(native_id) or self.shared_executor.is_observing_waiting(
            native_id
        ):
            return self.shared_executor.resolve_interaction(
                native_id, request_id, option_id, text, option_ids=option_ids
            )
        return self.acp_executor.resolve_interaction(native_id, request_id, option_id, text)

    def run_prompt(
        self,
        native_id: str,
        workspace: str,
        prompt_text: str,
        mode: str = "accept-edits",
        command_id: str = "",
        is_pre_cancelled: PreCancelCheck | None = None,
    ) -> tuple[bool, str]:
        bin_path = self._resolve_bin()
        if not bin_path:
            return False, "本机未找到 agy 可执行文件"

        server_pid = get_shared_server_pid(agy_bin=bin_path)
        lock_pid = get_session_lock_holder_pid(native_id)
        if lock_pid is not None and lock_pid != server_pid:
            server_pid = get_shared_server_pid(agy_bin=bin_path, force_refresh=True)

        if lock_pid is not None and lock_pid != server_pid:
            logger.warning(
                "Refusing send_prompt on agy session=%s locked by legacy standalone PID=%d",
                native_id,
                lock_pid,
            )
            return (
                False,
                f"该 agy 会话正由本机旧版独立终端（PID {lock_pid}）占用，未接入共享 agy server，"
                f"直接远程发送会导致历史分叉。请先退出该终端后执行 agy -r {native_id} 接入共享服务。",
            )

        if server_pid is not None:
            self.shared_executor.agy_bin = bin_path
            return self.shared_executor.run_prompt(
                session_id=native_id,
                workspace=workspace,
                prompt=prompt_text,
                mode=mode,
                on_interaction_change=self._wrapped_inter_cb,
                on_turn_tick=self._wrapped_tick_cb,
                is_pre_cancelled=is_pre_cancelled,
            )

        return self.acp_executor.run_prompt(
            session_id=native_id,
            workspace=workspace,
            prompt_text=prompt_text,
            mode=mode,
            command_id=command_id,
            is_pre_cancelled=is_pre_cancelled,
            command_argv=[bin_path, "acp"],
        )
