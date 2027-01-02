"""Outbound secret redaction and strict size truncation before uploading local agy logs."""

from __future__ import annotations

import re
from pathlib import Path

MAX_CONTENT_CHARS = 12000
MAX_TOOL_SUMMARY_CHARS = 240
MAX_TOOL_OUTPUT_CHARS = 800

_HOME_STR = str(Path.home())

_SENSITIVE_KEY_CORE = (
    r"(?:SECRET|TOKEN|API[-_]?KEY|PASSWORD|PASSWD|PRIVATE[-_]?KEY|ACCESS[-_]?KEY|CREDENTIAL)"
)

_REDACT_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Full or truncated PEM private key blocks (even when truncated without END line)
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]{1,32}PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]{1,32}PRIVATE KEY-----|\Z)"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    # HTTP Authorization Bearer / Basic headers and standalone Bearer tokens
    (
        re.compile(r"(?i)(authorization['\"]?\s*[:=]\s*['\"]?(?:bearer|basic)\s+)[^\s\"'`,;]+"),
        r"\1[REDACTED_TOKEN]",
    ),
    (
        re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._\-~+/=]{16,}"),
        r"\1[REDACTED_TOKEN]",
    ),
    # Cookie / Set-Cookie headers anywhere in text
    (
        re.compile(r"(?i)\b((?:set-)?cookie\s*[:=]\s*['\"]?)([^'\"\r\n]{4,})"),
        r"\1[REDACTED_COOKIE]",
    ),
    # URLs with embedded credentials: scheme://user:password@host
    (
        re.compile(r"\b([a-zA-Z][a-zA-Z0-9+.-]{0,16}://[^/\s:@\"']{1,64}:)(?:[^/\s@\"']{1,128})@"),
        r"\1[REDACTED]@",
    ),
    # URL query parameters carrying keys/tokens/signatures (stop at &, whitespace, quote, #)
    (
        re.compile(
            r"(?i)([?&](?:key|api_?key|access_?token|token|sig|signature|auth|miaoda_oapi_key)=)[^&\s'\"#]+"
        ),
        r"\1[REDACTED]",
    ),
    # curl -u user:pass / --user user:pass
    (
        re.compile(r"((?:^|\s)(?:-u|--user)\s+['\"]?[^:\s'\"]{1,64}:)(?:[^\s'\"]{1,128})"),
        r"\1[REDACTED]",
    ),
    # Quoted double-quote values for sensitive keys (disjoint char classes -> O(N) linear, zero ReDoS;
    # optional closing quote ensures long/truncated secrets >512 chars are never leaked)
    (
        re.compile(
            rf'(?i)(?<![A-Za-z0-9_-])(["\']?[A-Z0-9_-]{{0,32}}{_SENSITIVE_KEY_CORE}[A-Z0-9_-]{{0,32}}["\']?\s*[=:]\s*")'
            r'(?:\\.|[^"\\\r\n]){4,}"?'
        ),
        r'\1[REDACTED]"',
    ),
    # Quoted single-quote values for sensitive keys (disjoint char classes -> O(N) linear, zero ReDoS)
    (
        re.compile(
            rf"(?i)(?<![A-Za-z0-9_-])([\"']?[A-Z0-9_-]{{0,32}}{_SENSITIVE_KEY_CORE}[A-Z0-9_-]{{0,32}}[\"']?\s*[=:]\s*')"
            r"(?:\\.|[^'\\\r\n]){4,}'?"
        ),
        r"\1[REDACTED]'",
    ),
    # Unquoted values for sensitive keys (bounded prefix + lookbehind -> O(N) linear, stops at &)
    (
        re.compile(
            rf"(?i)(?<![A-Za-z0-9_-])([\"']?[A-Z0-9_-]{{0,32}}{_SENSITIVE_KEY_CORE}[A-Z0-9_-]{{0,32}}[\"']?\s*[=:]\s*)"
            r"([^\s'\",;}{&]{6,})"
        ),
        r"\1[REDACTED]",
    ),
    # Feishu/Lark custom bot webhook URLs (mask hook token while keeping host context)
    (
        re.compile(
            r"(https://open\.(?:feishu\.cn|larksuite\.com)/open-apis/bot/v2/hook/)[A-Za-z0-9_-]{8,}"
        ),
        r"\1[REDACTED_WEBHOOK]",
    ),
    # Bare JWT tokens
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
        "[REDACTED_JWT]",
    ),
    # Common cloud / VCS / AI / Feishu token prefixes (narrowed to avoid English hyphenated false positives)
    (
        re.compile(
            r"\b(?:sk-[A-Za-z0-9_\-]{16,}|(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{16,}|"
            r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
            r"glpat-[A-Za-z0-9_\-]{16,}|hf_[A-Za-z0-9]{20,}|npm_[A-Za-z0-9]{20,}|"
            r"pypi-[A-Za-z0-9_\-]{20,}|AIza[0-9A-Za-z_\-]{20,}|AKIA[0-9A-Z]{16}|"
            r"xox[baprs]-[A-Za-z0-9\-]{10,}|t-g[0-9A-Za-z]{16,}|u-[0-9A-Za-z]{20,})\b"
        ),
        "[REDACTED_KEY]",
    ),
]


def redact_text(text: str, max_chars: int = MAX_CONTENT_CHARS) -> tuple[str, bool]:
    """Redact common secrets, mask home directory path, and strictly cap length <= max_chars."""
    if not text:
        return "", False
    cleaned = text
    for pattern, replacement in _REDACT_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    if _HOME_STR and len(_HOME_STR) > 1:
        cleaned = cleaned.replace(_HOME_STR, "~")

    if max_chars <= 0:
        return "", bool(cleaned)
    if len(cleaned) > max_chars:
        suffix = "\n\n... [内容过长已截断]"
        if max_chars <= len(suffix) + 4:
            return cleaned[:max_chars], True
        return cleaned[: max_chars - len(suffix)] + suffix, True
    return cleaned, False
