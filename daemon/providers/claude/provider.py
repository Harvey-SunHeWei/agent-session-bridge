"""Claude Code (`claude`) AgentProvider implementation."""

from __future__ import annotations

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
from providers.claude.executor import ClaudeExecutor
from providers.claude.store import (
    PROJECTS_DIR,
    SESSIONS_DIR,
    get_session_summary as claude_get_session_summary,
    list_active_sessions as claude_list_active_sessions,
    read_incremental_messages as claude_read_incremental_messages,
    read_recent_messages as claude_read_recent_messages,
)


def _wrap_summary(raw: dict[str, Any], capabilities: AgentCapabilities) -> dict[str, Any]:
    out = dict(raw)
    native_id = str(out["sessionId"])
    out["agentType"] = "claude"
    out["sessionId"] = make_session_key("claude", native_id)
    out["capabilities"] = capabilities.to_dict()
    return out


def _wrap_messages(msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    wrapped: list[dict[str, Any]] = []
    for m in msgs:
        item = dict(m)
        item["sessionId"] = make_session_key("claude", str(item["sessionId"]))
        wrapped.append(item)
    return wrapped


class ClaudeProvider(AgentProvider):
    """Claude Code provider using `~/.claude/projects` JSONL store and `-p --resume stream-json`."""

    agent_type = "claude"

    def __init__(
        self,
        claude_bin: str = "claude",
        projects_dir: Path = PROJECTS_DIR,
        sessions_dir: Path = SESSIONS_DIR,
        proc_root: Path = Path("/proc"),
        on_draft_update: DraftCallback | None = None,
        on_interaction_change: InteractionCallback | None = None,
        on_turn_tick: TurnTickCallback | None = None,
        draft_interval_sec: float = 0.7,
    ) -> None:
        super().__init__(
            on_draft_update=on_draft_update,
            on_interaction_change=on_interaction_change,
            on_turn_tick=on_turn_tick,
        )
        self.claude_bin = claude_bin or "claude"
        self.projects_dir = projects_dir
        self.sessions_dir = sessions_dir
        self.proc_root = proc_root

        self.executor = ClaudeExecutor(
            claude_bin=self.claude_bin,
            on_draft_update=self._on_draft_update,
            on_turn_tick=self._on_turn_tick,
            sessions_dir=self.sessions_dir,
            proc_root=self.proc_root,
            draft_interval_sec=draft_interval_sec,
        )

    def health(self) -> ProviderHealth:
        bin_path = self.executor.resolve_bin()
        has_store = (
            self.projects_dir.exists()
            and not self.projects_dir.is_symlink()
            and self.projects_dir.is_dir()
        )
        installed = bool(bin_path or has_store)
        ready = bool(bin_path and has_store)
        caps = AgentCapabilities(
            can_send_prompt=bool(bin_path),
            can_cancel=bool(bin_path),
            can_stream_draft=bool(bin_path),
            can_live_sync_desktop=False,
            can_interact_permission=False,
            can_interact_multiselect=False,
            supported_modes=("accept-edits", "plan"),
        )
        transport = "stream-json" if bin_path else "none"
        if bin_path and has_store:
            detail = "Claude Code CLI (-p stream-json)"
        elif bin_path:
            detail = "Claude Code CLI 已就绪（尚无历史会话目录）"
        elif has_store:
            detail = "检测到历史会话目录，但未找到 claude CLI"
        else:
            detail = "未检测到 claude CLI"
        return ProviderHealth(
            agent_type="claude",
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
        if not self.projects_dir.exists() or self.projects_dir.is_symlink():
            return []
        caps = self.health().capabilities
        rows = claude_list_active_sessions(
            limit=limit,
            projects_dir=self.projects_dir,
            sessions_dir=self.sessions_dir,
            proc_root=self.proc_root,
            extra_native_ids=extra_native_ids,
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            if self.executor.is_running(str(row["sessionId"])):
                row["runState"] = "running"
            out.append(_wrap_summary(row, caps))
        return out

    def get_session_summary(self, native_id: str) -> dict[str, Any] | None:
        if not self.projects_dir.exists() or self.projects_dir.is_symlink():
            return None
        row = claude_get_session_summary(
            native_id,
            projects_dir=self.projects_dir,
            sessions_dir=self.sessions_dir,
            proc_root=self.proc_root,
        )
        if row is None:
            return None
        if self.executor.is_running(str(row["sessionId"])):
            row["runState"] = "running"
        return _wrap_summary(row, self.health().capabilities)

    def read_recent_messages(
        self, native_id: str, limit: int = 35
    ) -> tuple[list[dict[str, Any]], TranscriptTailState, int]:
        msgs, state, max_step = claude_read_recent_messages(
            native_id, limit=limit, projects_dir=self.projects_dir
        )
        return _wrap_messages(msgs), state, max_step

    def read_incremental_messages(
        self, native_id: str, prev_state: TranscriptTailState
    ) -> tuple[list[dict[str, Any]], TranscriptTailState, int]:
        msgs, state, max_step = claude_read_incremental_messages(
            native_id, prev_state, projects_dir=self.projects_dir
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
