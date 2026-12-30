"""Abstract AgentProvider contract for pluggable AI coding agents (agy, claude, codex, cursor)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Callable

from core.models import AgentCapabilities, ProviderHealth, TranscriptTailState

DraftCallback = Callable[[str, dict[str, Any] | None], None]
InteractionCallback = Callable[[str, dict[str, Any] | None], None]
TurnTickCallback = Callable[[str], None]
PreCancelCheck = Callable[[], bool]


class AgentProvider(ABC):
    """Base contract every local AI Agent provider implements."""

    agent_type: str = ""

    def __init__(
        self,
        on_draft_update: DraftCallback | None = None,
        on_interaction_change: InteractionCallback | None = None,
        on_turn_tick: TurnTickCallback | None = None,
    ) -> None:
        self._on_draft_update = on_draft_update
        self._on_interaction_change = on_interaction_change
        self._on_turn_tick = on_turn_tick

    @abstractmethod
    def health(self) -> ProviderHealth:
        """Probe binary/storage readiness without raising or forking heavy processes."""

    @property
    def capabilities(self) -> AgentCapabilities:
        return self.health().capabilities

    @abstractmethod
    def list_active_sessions(
        self,
        limit: int = 15,
        extra_native_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """List recent top-level sessions for this agent with canonical `<agent>:<native_id>` keys."""

    @abstractmethod
    def get_session_summary(self, native_id: str) -> dict[str, Any] | None:
        """Fetch one top-level session summary (or None if missing/subagent/deleted)."""

    @abstractmethod
    def read_recent_messages(
        self, native_id: str, limit: int = 35
    ) -> tuple[list[dict[str, Any]], TranscriptTailState, int]:
        """Read latest `limit` normalized messages plus incremental tail state and max raw step."""

    @abstractmethod
    def read_incremental_messages(
        self, native_id: str, prev_state: TranscriptTailState
    ) -> tuple[list[dict[str, Any]], TranscriptTailState, int]:
        """Read newly appended messages since `prev_state`."""

    @abstractmethod
    def run_prompt(
        self,
        native_id: str,
        workspace: str,
        prompt_text: str,
        mode: str = "accept-edits",
        command_id: str = "",
        is_pre_cancelled: PreCancelCheck | None = None,
    ) -> tuple[bool, str]:
        """Execute a mobile prompt against an existing session (blocking worker thread)."""

    @abstractmethod
    def is_running(self, native_id: str) -> bool:
        """Whether this provider currently manages an active remote turn for `native_id`."""

    @abstractmethod
    def active_count(self) -> int:
        """Number of currently active remote turns managed by this provider."""

    @abstractmethod
    def cancel(self, native_id: str) -> bool:
        """Attempt to cancel an active turn for `native_id`."""

    @abstractmethod
    def detach_all(self) -> None:
        """Graceful daemon shutdown: release resources without killing independent shared servers."""

    def resolve_interaction(
        self,
        native_id: str,
        request_id: str,
        option_id: str | None = None,
        text: str | None = None,
        option_ids: list[str] | None = None,
    ) -> tuple[bool, str]:
        return False, f"当前 Agent ({self.agent_type}) 暂不支持远程交互确认"

    def is_observing_waiting(self, native_id: str) -> bool:
        return False

    def ensure_waiting_observer(self, native_id: str, workspace: str) -> bool:
        return False

    def clear_observer_backoff(self, native_id: str) -> None:
        return None
