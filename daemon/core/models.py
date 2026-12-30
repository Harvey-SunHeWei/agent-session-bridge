"""Core shared models, session key routing, and centralized sanitization for multi-agent bridge."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from core.redactor import MAX_CONTENT_CHARS, redact_text

AGENT_TYPES: tuple[str, ...] = ("agy", "claude", "codex", "cursor")
AGENT_TYPE_SET: frozenset[str] = frozenset(AGENT_TYPES)

AGENT_DISPLAY_NAMES: dict[str, str] = {
    "agy": "Antigravity",
    "claude": "Claude",
    "codex": "Codex",
    "cursor": "Cursor",
}

ALLOWED_MODES: frozenset[str] = frozenset({"accept-edits", "plan"})

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE
)
_NATIVE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{3,111}$")


def validate_agent_type(agent_type: str) -> str:
    cleaned = (agent_type or "").strip().lower()
    if cleaned not in AGENT_TYPE_SET:
        raise ValueError(f"Unsupported agent_type: {agent_type!r}")
    return cleaned


def validate_native_session_id(native_id: str) -> str:
    cleaned = (native_id or "").strip()
    if not cleaned or ".." in cleaned or "/" in cleaned or "\\" in cleaned:
        raise ValueError(f"Invalid native session id: {native_id!r}")
    if not _NATIVE_ID_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid native session id format: {native_id!r}")
    return cleaned


def make_session_key(agent_type: str, native_id: str) -> str:
    agent = validate_agent_type(agent_type)
    nid = validate_native_session_id(native_id)
    return f"{agent}:{nid}"


def parse_session_key(session_key: str) -> tuple[str, str]:
    """Parse canonical `<agent>:<native_id>` (or legacy bare UUID as `agy`)."""
    raw = (session_key or "").strip()
    if ":" in raw:
        prefix, native = raw.split(":", 1)
        return validate_agent_type(prefix), validate_native_session_id(native)
    if _UUID_RE.fullmatch(raw):
        return "agy", raw
    raise ValueError(f"Invalid session key: {session_key!r}")


def validate_session_key(session_key: str) -> str:
    """Validate and return normalized `<agent>:<native_id>` (preserving bare UUIDs if caller expects canonical)."""
    agent, native = parse_session_key(session_key)
    return f"{agent}:{native}"


@dataclass(frozen=True)
class AgentCapabilities:
    can_send_prompt: bool = True
    can_cancel: bool = True
    can_stream_draft: bool = False
    can_live_sync_desktop: bool = False
    can_interact_permission: bool = False
    can_interact_multiselect: bool = False
    supported_modes: tuple[str, ...] = ("accept-edits", "plan")

    def to_dict(self) -> dict[str, Any]:
        return {
            "canSendPrompt": self.can_send_prompt,
            "canCancel": self.can_cancel,
            "canStreamDraft": self.can_stream_draft,
            "canLiveSyncDesktop": self.can_live_sync_desktop,
            "canInteractPermission": self.can_interact_permission,
            "canInteractMultiSelect": self.can_interact_multiselect,
            "supportedModes": list(self.supported_modes),
        }


@dataclass(frozen=True)
class ProviderHealth:
    agent_type: str
    installed: bool
    ready: bool
    transport: str = ""
    detail: str = ""
    capabilities: AgentCapabilities = field(default_factory=AgentCapabilities)

    def to_dict(self) -> dict[str, Any]:
        return {
            "agentType": self.agent_type,
            "displayName": AGENT_DISPLAY_NAMES.get(self.agent_type, self.agent_type),
            "installed": self.installed,
            "ready": self.ready,
            "transport": self.transport,
            "detail": self.detail,
            "capabilities": self.capabilities.to_dict(),
        }


@dataclass
class TranscriptTailState:
    inode: int = 0
    offset: int = 0
    last_assistant: dict[str, Any] | None = None
    tool_cursor: int = 0
    last_step_index: int = -1
    extra: dict[str, Any] = field(default_factory=dict)


def sanitize_session_summary(summary: dict[str, Any]) -> dict[str, Any]:
    """Centralized mandatory redaction boundary for all provider session summaries."""
    out = dict(summary)
    agent_type = validate_agent_type(str(out.get("agentType") or "agy"))
    out["agentType"] = agent_type
    out["sessionId"] = validate_session_key(str(out.get("sessionId") or ""))

    title_clean, _ = redact_text(str(out.get("title") or "(未命名会话)"), max_chars=240)
    ws_clean, _ = redact_text(str(out.get("workspace") or ""), max_chars=480)
    preview_clean, _ = redact_text(str(out.get("lastPreview") or ""), max_chars=500)
    out["title"] = title_clean or "(未命名会话)"
    out["workspace"] = ws_clean
    out["lastPreview"] = preview_clean
    return out


def sanitize_message_payload(msg: dict[str, Any]) -> dict[str, Any]:
    """Centralized mandatory redaction boundary for all provider messages before cloud sync."""
    out = dict(msg)
    out["sessionId"] = validate_session_key(str(out.get("sessionId") or ""))
    clean_md, truncated = redact_text(str(out.get("contentMd") or ""), max_chars=MAX_CONTENT_CHARS)
    out["contentMd"] = clean_md
    out["truncated"] = bool(out.get("truncated")) or truncated

    raw_tools = out.get("tools")
    clean_tools: list[dict[str, Any]] = []
    if isinstance(raw_tools, list):
        for t in raw_tools[:50]:
            if not isinstance(t, dict) or not t.get("name"):
                continue
            item: dict[str, Any] = {
                "name": str(t["name"])[:64],
                "status": str(t.get("status") or "done")[:24],
            }
            if t.get("summary"):
                s_clean, _ = redact_text(str(t["summary"]), max_chars=160)
                if s_clean:
                    item["summary"] = s_clean
            if t.get("outputPreview"):
                o_clean, _ = redact_text(str(t["outputPreview"]), max_chars=260)
                if o_clean:
                    item["outputPreview"] = o_clean
            clean_tools.append(item)
    out["tools"] = clean_tools
    return out
