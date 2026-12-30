"""OpenAI Codex AgentProvider wrapping SQLite store, rollout/app-server hydration, and proxy/exec runner."""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any

from core.models import (
    AgentCapabilities,
    ProviderHealth,
    TranscriptTailState,
    make_session_key,
    validate_native_session_id,
)
from providers.base import (
    AgentProvider,
    DraftCallback,
    InteractionCallback,
    PreCancelCheck,
    TurnTickCallback,
)
from providers.codex.app_server import CodexAppServerExecutor
from providers.codex.store import (
    CODEX_DIR,
    get_session_summary as codex_get_session_summary,
    get_thread_rollout_path,
    list_active_sessions as codex_list_active_sessions,
    read_incremental_rollout_messages,
    read_recent_rollout_messages,
    validate_rollout_path,
)

logger = logging.getLogger("bridge.provider.codex")


def _msg_digest(msg: dict[str, Any]) -> str:
    payload = json.dumps(
        {
            "role": msg.get("role"),
            "status": msg.get("status"),
            "contentMd": msg.get("contentMd"),
            "tools": msg.get("tools"),
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.blake2b(payload.encode("utf-8"), digest_size=12).hexdigest()


class CodexProvider(AgentProvider):
    """Production OpenAI Codex CLI/App-Server provider."""

    agent_type = "codex"

    def __init__(
        self,
        codex_bin: str = "codex",
        codex_dir: Path = CODEX_DIR,
        db_path: Path | None = None,
        control_sock: Path | None = None,
        local_bin: Path | None = None,
        on_draft_update: DraftCallback | None = None,
        on_interaction_change: InteractionCallback | None = None,
        on_turn_tick: TurnTickCallback | None = None,
    ) -> None:
        super().__init__(
            on_draft_update=on_draft_update,
            on_interaction_change=on_interaction_change,
            on_turn_tick=on_turn_tick,
        )
        self.codex_bin = codex_bin or "codex"
        self.codex_dir = codex_dir
        self.db_path = db_path if db_path is not None else (codex_dir / "state_5.sqlite")
        self.control_sock = (
            control_sock
            if control_sock is not None
            else (codex_dir / "app-server-control" / "app-server-control.sock")
        )
        self.local_bin = local_bin

        def _draft_cb(native_sid: str, draft: dict[str, Any] | None) -> None:
            if self._on_draft_update:
                self._on_draft_update(make_session_key("codex", native_sid), draft)

        def _inter_cb(native_sid: str, inter: dict[str, Any] | None) -> None:
            if self._on_interaction_change:
                self._on_interaction_change(make_session_key("codex", native_sid), inter)

        def _tick_cb(native_sid: str) -> None:
            if self._on_turn_tick:
                self._on_turn_tick(make_session_key("codex", native_sid))

        self.executor = CodexAppServerExecutor(
            codex_bin=self.codex_bin,
            codex_dir=self.codex_dir,
            control_sock=self.control_sock,
            local_bin=self.local_bin,
            on_draft_update=_draft_cb,
            on_interaction_change=_inter_cb,
            on_turn_tick=_tick_cb,
        )

    def health(self) -> ProviderHealth:
        bin_path = self.executor.resolve_binary()
        has_store = self.db_path.exists()
        live_app_server = bool(bin_path and self.executor.has_live_app_server())
        installed = bool(bin_path or has_store)
        ready = bool(bin_path and has_store)

        caps = AgentCapabilities(
            can_send_prompt=bool(bin_path),
            can_cancel=bool(bin_path),
            can_stream_draft=bool(bin_path),
            can_live_sync_desktop=live_app_server,
            can_interact_permission=live_app_server,
            can_interact_multiselect=live_app_server,
            supported_modes=("accept-edits", "plan"),
        )
        if live_app_server:
            transport = "app-server"
            detail = "shared codex app-server socket ready"
        elif bin_path:
            transport = "exec-resume"
            detail = "codex exec resume fallback (app-server socket offline)"
        else:
            transport = "none"
            detail = "未检测到可用的 codex CLI"

        return ProviderHealth(
            agent_type="codex",
            installed=installed,
            ready=ready,
            transport=transport,
            detail=detail,
            capabilities=caps,
        )

    def _enrich_summary(
        self, raw: dict[str, Any], capabilities: AgentCapabilities
    ) -> dict[str, Any]:
        out = dict(raw)
        out["agentType"] = "codex"
        native_id = str(out.get("_nativeId") or "")
        if native_id:
            out["sessionId"] = make_session_key("codex", native_id)
            if self.executor.is_running(native_id):
                out["runState"] = "running"
        out["capabilities"] = capabilities.to_dict()
        return out

    def list_active_sessions(
        self,
        limit: int = 15,
        extra_native_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        if not self.db_path.exists():
            return []
        caps = self.health().capabilities
        rows = codex_list_active_sessions(
            limit=limit,
            db_path=self.db_path,
            extra_native_ids=extra_native_ids,
            allowed_root=self.codex_dir,
        )
        return [self._enrich_summary(r, caps) for r in rows]

    def get_session_summary(self, native_id: str) -> dict[str, Any] | None:
        if not self.db_path.exists():
            return None
        row = codex_get_session_summary(
            native_id, db_path=self.db_path, allowed_root=self.codex_dir
        )
        if row is None:
            return None
        return self._enrich_summary(row, self.health().capabilities)

    def _resolve_valid_rollout(self, native_id: str) -> Path | None:
        rp = get_thread_rollout_path(
            native_id, db_path=self.db_path, allowed_root=self.codex_dir
        )
        if not rp:
            return None
        return validate_rollout_path(rp, allowed_root=self.codex_dir)

    def read_recent_messages(
        self, native_id: str, limit: int = 35
    ) -> tuple[list[dict[str, Any]], TranscriptTailState, int]:
        nid = validate_native_session_id(native_id)
        session_key = make_session_key("codex", nid)
        safe_limit = max(1, min(int(limit), 60))

        valid_rollout = self._resolve_valid_rollout(nid)
        if valid_rollout is not None:
            return read_recent_rollout_messages(
                session_key,
                valid_rollout,
                limit=safe_limit,
                allowed_root=self.codex_dir,
            )

        # Fallback to live app-server `thread/read` when rollout JSONL is migrated/absent
        all_msgs = self.executor.read_thread_messages(nid)
        if all_msgs is None:
            return [], TranscriptTailState(), -1

        digests = {int(m["stepIndex"]): _msg_digest(m) for m in all_msgs}
        max_step = max(digests.keys(), default=-1)
        tail_state = TranscriptTailState(
            last_step_index=max_step,
            extra={
                "source": "app-server",
                "msg_digests": digests,
            },
        )
        return all_msgs[-safe_limit:], tail_state, max_step

    def read_incremental_messages(
        self, native_id: str, prev_state: TranscriptTailState
    ) -> tuple[list[dict[str, Any]], TranscriptTailState, int]:
        nid = validate_native_session_id(native_id)
        session_key = make_session_key("codex", nid)
        prev_source = str((prev_state.extra or {}).get("source") or "")

        valid_rollout = self._resolve_valid_rollout(nid)
        if valid_rollout is not None:
            if prev_source == "rollout":
                return read_incremental_rollout_messages(
                    session_key,
                    valid_rollout,
                    prev_state,
                    allowed_root=self.codex_dir,
                )
            return read_recent_rollout_messages(
                session_key,
                valid_rollout,
                limit=35,
                allowed_root=self.codex_dir,
            )

        # Hydrate delta from app-server `thread/read`
        all_msgs = self.executor.read_thread_messages(nid)
        if all_msgs is None:
            return [], prev_state, -1

        prev_digests_raw = (prev_state.extra or {}).get("msg_digests")
        prev_digests: dict[int, str] = {}
        if isinstance(prev_digests_raw, dict):
            for k, v in prev_digests_raw.items():
                try:
                    prev_digests[int(k)] = str(v)
                except (TypeError, ValueError):
                    continue

        new_digests: dict[int, str] = {}
        changed_msgs: list[dict[str, Any]] = []
        for msg in all_msgs:
            s_idx = int(msg["stepIndex"])
            d = _msg_digest(msg)
            new_digests[s_idx] = d
            if s_idx > prev_state.last_step_index or prev_digests.get(s_idx) != d:
                changed_msgs.append(msg)

        max_step = max(new_digests.keys(), default=-1)
        if not changed_msgs:
            return [], prev_state, -1

        new_state = TranscriptTailState(
            last_step_index=max(prev_state.last_step_index, max_step),
            extra={
                "source": "app-server",
                "msg_digests": new_digests,
            },
        )
        return changed_msgs, new_state, max_step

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

    def resolve_interaction(
        self,
        native_id: str,
        request_id: str,
        option_id: str | None = None,
        text: str | None = None,
        option_ids: list[str] | None = None,
    ) -> tuple[bool, str]:
        return self.executor.resolve_interaction(
            native_id,
            request_id,
            option_id=option_id,
            text=text,
            option_ids=option_ids,
        )
