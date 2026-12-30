"""Cursor CLI (`cursor`) AgentProvider (strictly CLI transcripts + `cursor-agent` execution)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from core.models import (
    AgentCapabilities,
    ProviderHealth,
    TranscriptTailState,
    make_session_key,
)
from providers.base import (
    AgentProvider,
    DraftCallback,
    InteractionCallback,
    PreCancelCheck,
    TurnTickCallback,
)
from providers.cursor.executor import MISSING_CLI_DETAIL, CursorSessionExecutor
from providers.cursor.store import (
    CURSOR_PROJECTS_DIR,
    get_session_summary as cursor_get_session_summary,
    has_cursor_transcripts,
    list_active_sessions as cursor_list_active_sessions,
    read_incremental_messages as cursor_read_incremental_messages,
    read_recent_messages as cursor_read_recent_messages,
)


def _wrap_summary(
    raw: dict[str, Any],
    capabilities: AgentCapabilities,
    is_running: bool = False,
) -> dict[str, Any]:
    out = dict(raw)
    native_id = str(out["sessionId"])
    out["agentType"] = "cursor"
    out["sessionId"] = make_session_key("cursor", native_id)
    out["capabilities"] = capabilities.to_dict()
    if is_running:
        out["runState"] = "running"
    return out


def _wrap_messages(msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    wrapped: list[dict[str, Any]] = []
    for m in msgs:
        item = dict(m)
        item["sessionId"] = make_session_key("cursor", str(item["sessionId"]))
        wrapped.append(item)
    return wrapped


class CursorProvider(AgentProvider):
    """Cursor CLI provider — discovers `~/.cursor/projects/*/agent-transcripts/` and executes `cursor-agent`."""

    agent_type = "cursor"

    def __init__(
        self,
        cursor_bin: str = "cursor-agent",
        projects_dir: Path = CURSOR_PROJECTS_DIR,
        home_dir: Path | None = None,
        search_path: str | None = None,
        fs_root: Path | None = None,
        on_draft_update: DraftCallback | None = None,
        on_interaction_change: InteractionCallback | None = None,
        on_turn_tick: TurnTickCallback | None = None,
    ) -> None:
        super().__init__(
            on_draft_update=on_draft_update,
            on_interaction_change=on_interaction_change,
            on_turn_tick=on_turn_tick,
        )
        self.cursor_bin = cursor_bin or "cursor-agent"
        self.projects_dir = projects_dir
        self._fs_root = fs_root

        def _draft_cb(native_sid: str, draft: dict[str, Any] | None) -> None:
            if self._on_draft_update:
                self._on_draft_update(make_session_key("cursor", native_sid), draft)

        def _tick_cb(native_sid: str) -> None:
            if self._on_turn_tick:
                self._on_turn_tick(make_session_key("cursor", native_sid))

        self.executor = CursorSessionExecutor(
            cursor_bin=self.cursor_bin,
            home_dir=home_dir,
            search_path=search_path,
            on_draft_update=_draft_cb,
            on_turn_tick=_tick_cb,
        )

    def health(self) -> ProviderHealth:
        bin_path = self.executor.resolve_bin()
        has_transcripts = has_cursor_transcripts(projects_dir=self.projects_dir)

        if bin_path:
            caps = AgentCapabilities(
                can_send_prompt=True,
                can_cancel=True,
                can_stream_draft=True,
                can_live_sync_desktop=False,
                can_interact_permission=False,
                can_interact_multiselect=False,
                supported_modes=("accept-edits", "plan"),
            )
            return ProviderHealth(
                agent_type="cursor",
                installed=True,
                ready=True,
                transport="cli-stream-json",
                detail=f"cursor-agent CLI 就绪 ({os.path.basename(bin_path)})",
                capabilities=caps,
            )

        caps = AgentCapabilities(
            can_send_prompt=False,
            can_cancel=False,
            can_stream_draft=False,
            can_live_sync_desktop=False,
            can_interact_permission=False,
            can_interact_multiselect=False,
            supported_modes=("accept-edits", "plan"),
        )
        return ProviderHealth(
            agent_type="cursor",
            installed=bool(has_transcripts),
            ready=False,
            transport="transcript-only" if has_transcripts else "none",
            detail=MISSING_CLI_DETAIL,
            capabilities=caps,
        )

    def list_active_sessions(
        self,
        limit: int = 15,
        extra_native_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        caps = self.health().capabilities
        rows = cursor_list_active_sessions(
            limit=limit,
            projects_dir=self.projects_dir,
            extra_session_ids=extra_native_ids,
            fs_root=self._fs_root,
        )
        return [
            _wrap_summary(r, caps, is_running=self.executor.is_running(str(r["sessionId"])))
            for r in rows
        ]

    def get_session_summary(self, native_id: str) -> dict[str, Any] | None:
        row = cursor_get_session_summary(
            native_id,
            projects_dir=self.projects_dir,
            fs_root=self._fs_root,
        )
        if row is None:
            return None
        return _wrap_summary(
            row,
            self.health().capabilities,
            is_running=self.executor.is_running(native_id),
        )

    def read_recent_messages(
        self, native_id: str, limit: int = 35
    ) -> tuple[list[dict[str, Any]], TranscriptTailState, int]:
        msgs, state, max_step = cursor_read_recent_messages(
            native_id,
            limit=limit,
            projects_dir=self.projects_dir,
        )
        return _wrap_messages(msgs), state, max_step

    def read_incremental_messages(
        self, native_id: str, prev_state: TranscriptTailState
    ) -> tuple[list[dict[str, Any]], TranscriptTailState, int]:
        msgs, state, max_step = cursor_read_incremental_messages(
            native_id,
            prev_state,
            projects_dir=self.projects_dir,
        )
        return _wrap_messages(msgs), state, max_step

    def run_prompt(
        self,
        native_id: str,
        workspace: str,
        prompt_text: str,
        mode: str = "accept-edits",
        command_id: str = "",
        is_pre_cancelled: PreCancelCheck | None = None,
    ) -> tuple[bool, str]:
        return self.executor.run_prompt(
            native_id=native_id,
            workspace=workspace,
            prompt_text=prompt_text,
            mode=mode,
            command_id=command_id,
            is_pre_cancelled=is_pre_cancelled,
        )

    def is_running(self, native_id: str) -> bool:
        return self.executor.is_running(native_id)

    def active_count(self) -> int:
        return self.executor.active_count()

    def cancel(self, native_id: str) -> bool:
        return self.executor.cancel(native_id)

    def detach_all(self) -> None:
        self.executor.detach_all()
