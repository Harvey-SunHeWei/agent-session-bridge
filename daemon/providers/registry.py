"""Pluggable provider registry with auto-discovery, O(1) session routing, and unified aggregation."""

from __future__ import annotations

import logging
from typing import Any

from core.models import (
    AGENT_TYPES,
    ProviderHealth,
    TranscriptTailState,
    parse_session_key,
    sanitize_message_payload,
    sanitize_session_summary,
)
from core.redactor import redact_text
from providers.base import AgentProvider

logger = logging.getLogger("bridge.registry")


def parse_enabled_agents(raw: str | None) -> set[str] | None:
    """Parse BRIDGE_ENABLED_AGENTS ('auto' -> None means all installed; or CSV allowlist)."""
    val = (raw or "auto").strip().lower()
    if not val or val == "auto" or val == "all":
        return None
    chosen: set[str] = set()
    for part in val.split(","):
        tok = part.strip().lower()
        if tok in AGENT_TYPES:
            chosen.add(tok)
        elif tok:
            logger.warning("Ignoring unknown agent in BRIDGE_ENABLED_AGENTS: %r", tok)
    return chosen


class ProviderRegistry:
    """Coordinates multiple AgentProvider instances under a single unified daemon."""

    def __init__(
        self,
        providers: list[AgentProvider],
        enabled_filter: set[str] | None = None,
    ) -> None:
        self._providers: dict[str, AgentProvider] = {}
        for p in providers:
            atype = p.agent_type
            if enabled_filter is not None and atype not in enabled_filter:
                logger.info("Provider %s disabled by BRIDGE_ENABLED_AGENTS", atype)
                continue
            self._providers[atype] = p

    @property
    def provider_types(self) -> list[str]:
        return list(self._providers.keys())

    def get_provider(self, agent_type: str) -> AgentProvider | None:
        return self._providers.get(agent_type)

    def resolve(self, session_key: str) -> tuple[AgentProvider, str]:
        agent_type, native_id = parse_session_key(session_key)
        provider = self._providers.get(agent_type)
        if provider is None:
            raise KeyError(f"Agent provider {agent_type!r} is not enabled on this host")
        return provider, native_id

    def collect_health(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for atype, provider in self._providers.items():
            try:
                h: ProviderHealth = provider.health()
                out[atype] = h.to_dict()
            except Exception as exc:
                logger.warning("Health probe failed for provider %s: %s", atype, exc)
                clean_detail, _ = redact_text(str(exc), max_chars=120)
                out[atype] = {
                    "agentType": atype,
                    "installed": False,
                    "ready": False,
                    "detail": clean_detail,
                }
        return out

    def list_active_sessions(
        self,
        limit: int = 20,
        extra_session_keys: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        extras_by_agent: dict[str, set[str]] = {}
        for sk in extra_session_keys or set():
            try:
                atype, nid = parse_session_key(sk)
                extras_by_agent.setdefault(atype, set()).add(nid)
            except ValueError:
                continue

        combined: list[dict[str, Any]] = []
        per_provider_limit = max(5, limit)
        for atype, provider in self._providers.items():
            try:
                health = provider.health()
                if not health.installed:
                    continue
                items = provider.list_active_sessions(
                    limit=per_provider_limit,
                    extra_native_ids=extras_by_agent.get(atype),
                )
                for raw in items:
                    sanitized = sanitize_session_summary(raw)
                    if "capabilities" not in sanitized or not sanitized["capabilities"]:
                        sanitized["capabilities"] = health.capabilities.to_dict()
                    combined.append(sanitized)
            except Exception as exc:
                logger.warning("list_active_sessions failed for %s: %s", atype, exc)

        # Deterministic unified sort: waiting > running > pinned > sourceUpdatedAt DESC
        def _sort_key(item: dict[str, Any]) -> tuple[int, str]:
            state = str(item.get("runState") or "idle")
            if state == "waiting" or item.get("pendingInteraction"):
                prio = 3
            elif state == "running":
                prio = 2
            elif item.get("isPinned"):
                prio = 1
            else:
                prio = 0
            return (prio, str(item.get("sourceUpdatedAt") or ""))

        combined.sort(key=_sort_key, reverse=True)

        # Always retain extra opted-in sessions while enforcing the strict <= 50 cloud DTO cap
        max_sync_sessions = 50
        safe_limit = max(1, min(int(limit), max_sync_sessions))
        extra_canonical = set()
        for sk in extra_session_keys or set():
            try:
                a, n = parse_session_key(sk)
                extra_canonical.add(f"{a}:{n}")
            except ValueError:
                continue

        selected = combined[:safe_limit]
        selected_ids = {item["sessionId"] for item in selected}
        if extra_canonical:
            for item in combined[safe_limit:]:
                sid = item["sessionId"]
                if sid not in extra_canonical or sid in selected_ids:
                    continue
                if len(selected) >= max_sync_sessions:
                    evict_idx = next(
                        (
                            idx
                            for idx in range(len(selected) - 1, -1, -1)
                            if selected[idx]["sessionId"] not in extra_canonical
                            and selected[idx].get("runState") not in ("running", "waiting")
                        ),
                        None,
                    )
                    if evict_idx is None:
                        break
                    evicted = selected.pop(evict_idx)
                    selected_ids.discard(evicted["sessionId"])
                selected.append(item)
                selected_ids.add(sid)
        return selected[:max_sync_sessions]

    def get_session_summary(self, session_key: str) -> dict[str, Any] | None:
        try:
            provider, native_id = self.resolve(session_key)
        except (ValueError, KeyError):
            return None
        raw = provider.get_session_summary(native_id)
        if raw is None:
            return None
        sanitized = sanitize_session_summary(raw)
        if "capabilities" not in sanitized or not sanitized["capabilities"]:
            sanitized["capabilities"] = provider.capabilities.to_dict()
        return sanitized

    def read_recent_messages(
        self, session_key: str, limit: int = 35
    ) -> tuple[list[dict[str, Any]], TranscriptTailState, int]:
        provider, native_id = self.resolve(session_key)
        msgs, state, max_step = provider.read_recent_messages(native_id, limit=limit)
        return [sanitize_message_payload(m) for m in msgs], state, max_step

    def read_incremental_messages(
        self, session_key: str, prev_state: TranscriptTailState
    ) -> tuple[list[dict[str, Any]], TranscriptTailState, int]:
        provider, native_id = self.resolve(session_key)
        msgs, state, max_step = provider.read_incremental_messages(native_id, prev_state)
        return [sanitize_message_payload(m) for m in msgs], state, max_step

    def is_running(self, session_key: str) -> bool:
        try:
            provider, native_id = self.resolve(session_key)
            return provider.is_running(native_id)
        except (ValueError, KeyError):
            return False

    def is_observing_waiting(self, session_key: str) -> bool:
        try:
            provider, native_id = self.resolve(session_key)
            return provider.is_observing_waiting(native_id)
        except (ValueError, KeyError):
            return False

    def ensure_waiting_observer(self, session_key: str, workspace: str) -> bool:
        try:
            provider, native_id = self.resolve(session_key)
            return provider.ensure_waiting_observer(native_id, workspace)
        except (ValueError, KeyError):
            return False

    def clear_observer_backoff(self, session_key: str) -> None:
        try:
            provider, native_id = self.resolve(session_key)
            provider.clear_observer_backoff(native_id)
        except (ValueError, KeyError):
            return None

    def active_count(self) -> int:
        return sum(p.active_count() for p in self._providers.values())

    def cancel(self, session_key: str) -> bool:
        try:
            provider, native_id = self.resolve(session_key)
            return provider.cancel(native_id)
        except (ValueError, KeyError):
            return False

    def resolve_interaction(
        self,
        session_key: str,
        request_id: str,
        option_id: str | None = None,
        text: str | None = None,
        option_ids: list[str] | None = None,
    ) -> tuple[bool, str]:
        try:
            provider, native_id = self.resolve(session_key)
        except (ValueError, KeyError) as exc:
            return False, str(exc)
        return provider.resolve_interaction(
            native_id, request_id, option_id, text, option_ids=option_ids
        )

    def run_prompt(
        self,
        session_key: str,
        workspace: str,
        prompt_text: str,
        mode: str = "accept-edits",
        command_id: str = "",
        is_pre_cancelled: Any = None,
    ) -> tuple[bool, str]:
        try:
            provider, native_id = self.resolve(session_key)
        except (ValueError, KeyError) as exc:
            return False, str(exc)
        return provider.run_prompt(
            native_id=native_id,
            workspace=workspace,
            prompt_text=prompt_text,
            mode=mode,
            command_id=command_id,
            is_pre_cancelled=is_pre_cancelled,
        )

    def detach_all(self) -> None:
        for provider in self._providers.values():
            try:
                provider.detach_all()
            except Exception as exc:
                logger.warning("detach_all failed for %s: %s", provider.agent_type, exc)
