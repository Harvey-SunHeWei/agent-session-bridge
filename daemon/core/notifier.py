"""Edge-triggered needs-attention notifications via Feishu Bot Card 2.0 and optional desktop notify-send."""

from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import hmac
import html
import json
import logging
import os
import re
import shutil
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from core.models import AGENT_DISPLAY_NAMES, parse_session_key, validate_session_key
from core.redactor import redact_text

logger = logging.getLogger("bridge.notifier")

_OPEN_ID_RE = re.compile(r"^ou_[A-Za-z0-9_-]{8,64}$")
_HTTPS_URL_RE = re.compile(r"^https://[^\s\"'<>]{4,512}$")
_CTRL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_FEISHU_WEBHOOK_HOSTS = frozenset({"open.feishu.cn", "open.larksuite.com"})
_FEISHU_WEBHOOK_PATH_RE = re.compile(r"^/open-apis/bot/v2/hook/[A-Za-z0-9_-]{8,128}$")

_TURN_READY_STYLE: dict[str, Any] = {
    "header_title": "AI Agent 需要你查看或回复",
    "tag": "待你查看",
    "template": "blue",
    "color": "blue",
    "icon": {"tag": "standard_icon", "token": "done_outlined", "color": "blue"},
    "focus_heading": "本轮输出已就绪，可能需要你决策、确认或继续指示",
    "cta_label": "打开会话查看并回复",
    "urgency": "normal",
}

_EVENT_STYLES: dict[str, dict[str, Any]] = {
    "waiting": {
        "header_title": "AI Agent 需要你的确认",
        "tag": "待你处理",
        "template": "orange",
        "color": "orange",
        "icon": {"tag": "standard_icon", "token": "approval_colorful"},
        "focus_heading": "流程已暂停，需要你审批权限或做出选择",
        "cta_label": "立即前往处理",
        "urgency": "critical",
    },
    "error": {
        "header_title": "AI Agent 执行中断",
        "tag": "执行异常",
        "template": "red",
        "color": "red",
        "icon": {"tag": "standard_icon", "token": "warning_outlined", "color": "red"},
        "focus_heading": "本轮运行异常中断，需要你排查",
        "cta_label": "查看异常详情",
        "urgency": "critical",
    },
    "decision_needed": {
        "header_title": "AI Agent 等待你决策或确认",
        "tag": "待你决策",
        "template": "orange",
        "color": "orange",
        "icon": {"tag": "standard_icon", "token": "chat_outlined", "color": "orange"},
        "focus_heading": "本轮回复包含明确待确认问题，需要你决定下一步",
        "cta_label": "打开会话回复决策",
        "urgency": "critical",
    },
    "watchdog_alert": {
        "header_title": "AI Agent 桥接服务异常",
        "tag": "服务异常",
        "template": "red",
        "color": "red",
        "icon": {"tag": "standard_icon", "token": "warning_outlined", "color": "red"},
        "focus_heading": "本机底层 Agent 服务持续异常，请及时排查",
        "cta_label": "打开移动端查看状态",
        "urgency": "critical",
    },
    "watchdog_recovered": {
        "header_title": "AI Agent 桥接服务已恢复",
        "tag": "已恢复",
        "template": "green",
        "color": "green",
        "icon": {"tag": "standard_icon", "token": "done_outlined", "color": "green"},
        "focus_heading": "本机网络连接或 Agent 服务已自动恢复正常",
        "cta_label": "打开移动端查看会话",
        "urgency": "normal",
    },
    "turn_ready": _TURN_READY_STYLE,
    # Backward-compatible alias for older callers/tests
    "long_done": _TURN_READY_STYLE,
}

_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE_RE = re.compile(r"`[^`\n]{1,200}`")
_POLITE_CLOSING_RE = re.compile(
    r"(?i)(?:有问题随时找我|随时告诉我|如有(?:需要|问题|其他).*?随时|需要的话随时|欢迎随时(?:沟通|联系|告诉我|提问)|"
    r"随时可以告诉我|feel free to (?:ask|reach out|let me know)|let me know if you (?:need|have|want) anything else)"
)
_DECISION_SIGNAL_RE = re.compile(
    r"(?i)(?:"
    r"请确认|确认现在|确认按以上|确认发送|确认执行|确认是否|确认[^。\n]{0,40}[？?吗]|"
    r"回复\s*[「\"“\[]?\s*(?:确认|同意|好的|继续|是|已开通|已发布|好了)|"
    r"需要你(?:确认|决定|选择|授权|拍板|回复|处理)|"
    r"请你(?:确认|决定|选择|拍板)|"
    r"请告诉我.*?(?:选|哪|是否|方案|倾向)|"
    r"你(?:更)?倾向|希望采用哪种|请选择|选哪[个种一]|哪\s*[1-9]\s*[–-]\s*[1-9]\s*个|"
    r"是否(?:需要|继续|执行|立即|现在|同意|采用|允许|确认|开启|关闭|删除|部署|发布|推送)[^。\n]{0,80}[？?吗呢]|"
    r"(?:方案\s*[A1][\s\S]{0,180}方案\s*[B2]|方式\s*[1A][\s\S]{0,180}方式\s*[2B])[\s\S]{0,120}(?:[？?]|请|你|选|倾向|回复)|"
    r"\b(?:please confirm|would you like me to|do you want me to|which option|choose one|confirm before)\b"
    r")"
)


def extract_closing_prose_tail(text: str, max_chars: int = 650) -> str:
    """Strip fenced/inline code on full Markdown BEFORE slicing the closing prose tail."""
    if not text or not text.strip():
        return ""
    stripped = _FENCED_CODE_RE.sub(" ", text)
    stripped = _INLINE_CODE_RE.sub(" ", stripped)
    lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    if not lines:
        return ""
    return "\n".join(lines[-8:])[-max_chars:]


def classify_turn_completion(text: str) -> str:
    """Classify an assistant closing reply into 'decision_needed' (immediate) or 'turn_ready'."""
    tail = extract_closing_prose_tail(text)
    if not tail:
        return "turn_ready"
    cleaned_tail = _POLITE_CLOSING_RE.sub("", tail).strip()
    if not cleaned_tail:
        return "turn_ready"
    if _DECISION_SIGNAL_RE.search(cleaned_tail):
        return "decision_needed"
    return "turn_ready"


def _escape_lark_md_inline(text: str) -> str:
    """Escape dynamic text placed inside lark_md fields to prevent tag/markdown injection."""
    collapsed = " ".join(text.splitlines()).strip()
    return (
        collapsed.replace("&", "&amp;")
        .replace("\\", "&#92;")
        .replace("<", "&#60;")
        .replace(">", "&#62;")
        .replace("*", "&#42;")
        .replace("_", "&#95;")
        .replace("~", "&#126;")
        .replace("[", "&#91;")
        .replace("]", "&#93;")
        .replace("`", "&#96;")
    )


def format_duration_zh(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    if sec < 60:
        return f"{sec}秒"
    mins, rem = divmod(sec, 60)
    if mins < 60:
        return f"{mins}分{rem}秒" if rem else f"{mins}分钟"
    hrs, rem_m = divmod(mins, 60)
    return f"{hrs}小时{rem_m}分" if rem_m else f"{hrs}小时"


def build_app_home_url(app_url: str) -> str:
    raw = app_url.strip(" \t")
    if _CTRL_CHAR_RE.search(raw):
        return ""
    base = raw.rstrip("/")
    if not _HTTPS_URL_RE.fullmatch(base):
        return ""
    parsed = urllib.parse.urlparse(base)
    try:
        _ = parsed.port
    except ValueError:
        return ""
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        return ""
    return f"https://{parsed.netloc}{parsed.path.rstrip('/')}"


def build_session_url(app_url: str, session_id: str) -> str:
    home = build_app_home_url(app_url)
    if not home:
        return ""
    try:
        sid = validate_session_key(session_id)
    except ValueError:
        return ""
    safe_sid = urllib.parse.quote(sid, safe=":-_.")
    return f"{home}/session/{safe_sid}"


def _agent_label_for_session(session_id: str, kind: str = "") -> str:
    if kind in ("watchdog_alert", "watchdog_recovered") or session_id.startswith("system:"):
        return "系统看门狗"
    try:
        agent_type, _ = parse_session_key(session_id)
        return AGENT_DISPLAY_NAMES.get(agent_type, agent_type)
    except ValueError:
        return "AI Agent"


def build_notification_card(
    kind: str,
    session_id: str,
    session_title: str,
    workspace: str,
    host_name: str,
    detail: str,
    app_url: str = "",
    duration_sec: float | None = None,
    timestamp_str: str | None = None,
) -> dict[str, Any]:
    """Build a Feishu Card 2.0 notification card compliant with P0-P7 visual gates."""
    style = _EVENT_STYLES.get(kind, _EVENT_STYLES["waiting"])
    color = style["color"]
    is_watchdog = kind in ("watchdog_alert", "watchdog_recovered")

    clean_title, _ = redact_text(session_title.strip() or "(未命名会话)", max_chars=96)
    clean_ws, _ = redact_text(workspace.strip() or "-", max_chars=120)
    clean_host, _ = redact_text(host_name.strip() or "本机", max_chars=64)
    clean_detail, _ = redact_text(detail.strip() or style["focus_heading"], max_chars=240)
    ts_display = timestamp_str or datetime.now().strftime("%H:%M:%S")

    session_url = (
        build_app_home_url(app_url)
        if is_watchdog
        else build_session_url(app_url, session_id)
    )
    if kind in ("turn_ready", "long_done") and duration_sec is not None:
        status_value = f"待你查看 · 用时 {format_duration_zh(duration_sec)}"
    elif kind == "decision_needed" and duration_sec is not None and duration_sec >= 1.0:
        status_value = f"待你决策 · 用时 {format_duration_zh(duration_sec)}"
    elif is_watchdog and duration_sec is not None and duration_sec >= 1.0:
        status_value = f"{style['tag']} · 持续 {format_duration_zh(duration_sec)}"
    else:
        status_value = style["tag"]

    highlight_elements: list[dict[str, Any]] = [
        {
            "tag": "markdown",
            "content": f"**<font color='{color}'>{style['focus_heading']}</font>**",
        },
        {
            "tag": "div",
            "text": {
                "tag": "plain_text",
                "content": clean_detail,
                "text_size": "normal",
                "lines": 4,
            },
        },
    ]

    if session_url:
        open_behavior = [
            {
                "type": "open_url",
                "default_url": session_url,
                "pc_url": session_url,
                "ios_url": session_url,
                "android_url": session_url,
            }
        ]
        highlight_block: dict[str, Any] = {
            "tag": "interactive_container",
            "width": "fill",
            "has_border": True,
            "border_color": f"{color}-100",
            "corner_radius": "8px",
            "background_style": f"{color}-50",
            "padding": "12px 12px 12px 12px",
            "vertical_spacing": "4px",
            "behaviors": open_behavior,
            "elements": highlight_elements,
        }
    else:
        highlight_block = {
            "tag": "column_set",
            "flex_mode": "none",
            "columns": [
                {
                    "tag": "column",
                    "width": "weighted",
                    "weight": 1,
                    "background_style": f"{color}-50",
                    "padding": "12px 12px 12px 12px",
                    "vertical_spacing": "4px",
                    "elements": highlight_elements,
                }
            ],
        }

    # Show leaf directory name prominently if workspace path is long
    ws_short = clean_ws
    if len(ws_short) > 40 and "/" in ws_short:
        parts = [p for p in ws_short.split("/") if p]
        if len(parts) >= 2:
            ws_short = f".../{parts[-2]}/{parts[-1]}"

    subject_label = "服务" if is_watchdog else "会话"
    fields_block: dict[str, Any] = {
        "tag": "div",
        "fields": [
            {
                "is_short": True,
                "text": {
                    "tag": "lark_md",
                    "content": f"**{subject_label}**\n{_escape_lark_md_inline(clean_title)}",
                },
            },
            {
                "is_short": True,
                "text": {
                    "tag": "lark_md",
                    "content": f"**状态**\n<font color='{color}'>{status_value}</font>",
                },
            },
            {
                "is_short": True,
                "text": {
                    "tag": "lark_md",
                    "content": f"**工作区**\n<font color='grey'>{_escape_lark_md_inline(ws_short)}</font>",
                },
            },
            {
                "is_short": True,
                "text": {
                    "tag": "lark_md",
                    "content": f"**主机**\n<font color='grey'>{_escape_lark_md_inline(clean_host)}</font>",
                },
            },
        ],
    }

    elements: list[dict[str, Any]] = [highlight_block, fields_block]
    if session_url:
        elements.append(
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": style["cta_label"]},
                "type": "primary_filled",
                "width": "fill",
                "behaviors": [
                    {
                        "type": "open_url",
                        "default_url": session_url,
                        "pc_url": session_url,
                        "ios_url": session_url,
                        "android_url": session_url,
                    }
                ],
            }
        )

    agent_label = _agent_label_for_session(session_id, kind=kind)
    safe_summary_title = clean_title.replace("<", "＜").replace(">", "＞")
    safe_summary_detail = " ".join(clean_detail.splitlines()).replace("<", "＜").replace(">", "＞")
    summary_preview = f"[{style['tag']}][{agent_label}] {safe_summary_title}：{safe_summary_detail}"[:140]
    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "width_mode": "default",
            "summary": {"content": summary_preview},
        },
        "header": {
            "title": {"tag": "plain_text", "content": style["header_title"]},
            "subtitle": {"tag": "plain_text", "content": f"{agent_label} · {clean_host} · {ts_display}"},
            "template": style["template"],
            "icon": style["icon"],
            "text_tag_list": [
                {
                    "tag": "text_tag",
                    "text": {"tag": "plain_text", "content": style["tag"]},
                    "color": color,
                }
            ],
        },
        "body": {
            "direction": "vertical",
            "padding": "12px 12px 20px 12px",
            "vertical_spacing": "12px",
            "elements": elements,
        },
    }


def _build_sanitized_notify_env() -> dict[str, str]:
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("BRIDGE_") and not k.startswith("ANTIGRAVITY_")
    }


def validate_feishu_webhook_url(url: str) -> str:
    """Strictly validate a Feishu/Lark custom bot v2 webhook URL to prevent SSRF."""
    raw = (url or "").strip()
    if not raw or _CTRL_CHAR_RE.search(raw):
        return ""
    parsed = urllib.parse.urlparse(raw)
    try:
        port = parsed.port
    except ValueError:
        return ""
    if (
        parsed.scheme != "https"
        or parsed.hostname not in _FEISHU_WEBHOOK_HOSTS
        or port not in (None, 443)
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or not _FEISHU_WEBHOOK_PATH_RE.fullmatch(parsed.path)
    ):
        return ""
    return f"https://{parsed.hostname}{parsed.path}"


def compute_feishu_webhook_sign(secret: str, timestamp: int) -> str:
    """Compute Feishu custom bot HMAC-SHA256 signature: HMAC(key=f'{ts}\\n{secret}', msg=b'')."""
    string_to_sign = f"{int(timestamp)}\n{secret}"
    digest = hmac.new(
        string_to_sign.encode("utf-8"), b"", digestmod=hashlib.sha256
    ).digest()
    return base64.b64encode(digest).decode("utf-8")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(
            req.full_url, code, f"Refusing HTTP redirect ({code})", headers, fp
        )


def send_feishu_card_via_webhook(
    webhook_url: str,
    card: dict[str, Any],
    secret: str = "",
    timeout_sec: float = 15.0,
) -> tuple[bool, str]:
    """Send a Card 2.0 notification via Feishu/Lark custom bot v2 webhook (triggers mobile push)."""
    clean_url = validate_feishu_webhook_url(webhook_url)
    if not clean_url:
        return False, "Invalid Feishu custom bot webhook URL"

    payload: dict[str, Any] = {
        "msg_type": "interactive",
        "card": card,
    }
    clean_secret = (secret or "").strip()
    if clean_secret:
        ts = int(time.time())
        payload["timestamp"] = str(ts)
        payload["sign"] = compute_feishu_webhook_sign(clean_secret, ts)

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        clean_url,
        data=body,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "agent-session-bridge/1.0",
        },
        method="POST",
    )
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        _NoRedirectHandler(),
    )
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            status_code = getattr(resp, "status", 200)
            raw_resp = resp.read(65536).decode("utf-8", errors="replace").strip()
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read(1024).decode("utf-8", errors="replace").strip()
        except Exception:
            pass
        return False, f"webhook HTTP {exc.code}: {err_body[:200]}"
    except Exception as exc:
        return False, f"webhook request failed: {type(exc).__name__}"

    if status_code < 200 or status_code >= 300:
        return False, f"webhook HTTP {status_code}"

    try:
        parsed = json.loads(raw_resp) if raw_resp else {}
    except json.JSONDecodeError:
        return False, f"webhook returned non-JSON response: {raw_resp[:160]}"

    if isinstance(parsed, dict):
        if parsed.get("StatusCode") == 0 or (
            parsed.get("code") == 0 and "StatusCode" not in parsed
        ):
            return True, "webhook:ok"
        code = parsed.get("code", parsed.get("StatusCode"))
        msg = str(parsed.get("msg") or parsed.get("StatusMessage") or raw_resp)[:200]
        return False, f"webhook code={code}: {msg}"
    return False, "webhook returned unexpected response type"


def send_feishu_card_via_lark_cli(
    user_open_id: str,
    card: dict[str, Any],
    idempotency_key: str,
    lark_cli_bin: str = "lark-cli",
    timeout_sec: float = 15.0,
    send_as: str = "bot",
) -> tuple[bool, str]:
    """Send a Card 2.0 DM to the owner using `lark-cli im +messages-send --as <user|bot>`."""
    oid = user_open_id.strip()
    if not _OPEN_ID_RE.fullmatch(oid):
        return False, f"Invalid Feishu open_id format: {oid!r}"
    identity = send_as.strip().lower()
    if identity not in ("user", "bot"):
        return False, f"Invalid send_as identity: {send_as!r} (must be 'user' or 'bot')"

    resolved = shutil.which(lark_cli_bin)
    if not resolved:
        return False, f"{lark_cli_bin} not found in PATH"

    card_json = json.dumps(card, ensure_ascii=False)
    safe_key = re.sub(r"[^A-Za-z0-9_-]", "", idempotency_key)[:48]
    argv = [
        resolved,
        "im",
        "+messages-send",
        "--as",
        identity,
        "--user-id",
        oid,
        "--msg-type",
        "interactive",
        "--content",
        "-",
    ]
    if safe_key:
        argv.extend(["--idempotency-key", safe_key])

    try:
        res = subprocess.run(
            argv,
            input=card_json,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            env=_build_sanitized_notify_env(),
            check=False,
        )
    except Exception as exc:
        return False, str(exc)

    stdout = (res.stdout or "").strip()
    stderr = (res.stderr or "").strip()
    if res.returncode != 0:
        return False, f"lark-cli exit={res.returncode}: {(stderr or stdout)[:300]}"

    try:
        parsed = json.loads(stdout) if stdout else {}
    except json.JSONDecodeError:
        return False, f"lark-cli returned non-JSON stdout: {stdout[:200]}"

    if isinstance(parsed, dict) and parsed.get("ok") is True:
        data = parsed.get("data")
        msg_id = str(data.get("message_id") or "") if isinstance(data, dict) else ""
        return True, msg_id
    return False, f"lark-cli returned ok!=true: {stdout[:300]}"


def _build_desktop_notify_env() -> dict[str, str]:
    """Minimal allowlist env for notify-send (zero inherited API secrets)."""
    out: dict[str, str] = {}
    for key in (
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "DBUS_SESSION_BUS_ADDRESS",
        "XDG_RUNTIME_DIR",
    ):
        val = os.environ.get(key)
        if val is not None:
            out[key] = val
    return out


def send_desktop_notification(
    title: str,
    body: str,
    urgency: str = "normal",
    notify_bin: str = "notify-send",
) -> bool:
    """Best-effort local desktop notification via notify-send when a GUI bus is present."""
    if not (
        os.environ.get("DISPLAY")
        or os.environ.get("WAYLAND_DISPLAY")
        or os.environ.get("DBUS_SESSION_BUS_ADDRESS")
    ):
        return False
    resolved = shutil.which(notify_bin)
    if not resolved:
        return False
    clean_title, _ = redact_text(title, max_chars=80)
    clean_body, _ = redact_text(body, max_chars=220)
    safe_body = html.escape(clean_body, quote=False)
    safe_urgency = urgency if urgency in ("low", "normal", "critical") else "normal"
    try:
        res = subprocess.run(
            [
                resolved,
                "-u",
                safe_urgency,
                "-a",
                "我的AI Agent云助手",
                "--",
                clean_title,
                safe_body,
            ],
            capture_output=True,
            timeout=3.0,
            env=_build_desktop_notify_env(),
            check=False,
        )
        return res.returncode == 0
    except Exception:
        return False


@dataclass
class _SessionTrack:
    last_state: str
    last_step_count: int = 0
    running_since: float | None = None
    last_waiting_sig: str = ""
    last_decision_sig: str = ""
    last_sent_by_kind: dict[str, float] = field(default_factory=dict)


class SessionAttentionMonitor:
    """Edge-triggered notification state machine for waiting/decision/error/long-turn/watchdog events."""

    def __init__(
        self,
        host_name: str,
        app_url: str = "",
        feishu_open_id: str = "",
        feishu_send_as: str = "bot",
        feishu_webhook_url: str = "",
        feishu_webhook_secret: str = "",
        enable_desktop: bool = True,
        long_turn_threshold_sec: float = 180.0,
        watchdog_threshold_sec: float = 180.0,
        cooldown_sec: float = 30.0,
        require_opt_in: bool = True,
        clock: Callable[[], float] = time.monotonic,
        feishu_sender: Callable[[str, dict[str, Any], str], tuple[bool, str]]
        | None = None,
        webhook_sender: Callable[[str, dict[str, Any], str], tuple[bool, str]]
        | None = None,
        desktop_sender: Callable[[str, str, str], bool] | None = None,
        async_dispatch: bool = True,
    ) -> None:
        self.host_name = host_name
        self.app_url = app_url.strip().rstrip("/")
        oid = feishu_open_id.strip()
        self.feishu_open_id = oid if _OPEN_ID_RE.fullmatch(oid) else ""
        if oid and not self.feishu_open_id:
            logger.warning("Ignoring invalid BRIDGE_NOTIFY_USER_OPEN_ID format")
        identity = feishu_send_as.strip().lower()
        self.feishu_send_as = identity if identity in ("user", "bot") else "bot"
        raw_hook = feishu_webhook_url.strip()
        self.feishu_webhook_url = validate_feishu_webhook_url(raw_hook) if raw_hook else ""
        if raw_hook and not self.feishu_webhook_url:
            logger.warning("Ignoring invalid BRIDGE_NOTIFY_WEBHOOK_URL (must be https://open.feishu.cn/open-apis/bot/v2/hook/...)")
        self.feishu_webhook_secret = feishu_webhook_secret.strip()
        self.enable_desktop = enable_desktop
        self.long_turn_threshold_sec = max(0.0, float(long_turn_threshold_sec))
        self.watchdog_threshold_sec = max(0.0, float(watchdog_threshold_sec))
        self.cooldown_sec = max(1.0, float(cooldown_sec))
        self.require_opt_in = bool(require_opt_in)
        self._clock = clock
        self._feishu_sender = feishu_sender or (
            lambda target_oid, card_obj, key: send_feishu_card_via_lark_cli(
                target_oid, card_obj, key, send_as=self.feishu_send_as
            )
        )
        self._webhook_sender = webhook_sender or (
            lambda url, card_obj, sec: send_feishu_card_via_webhook(url, card_obj, secret=sec)
        )
        self._desktop_sender = desktop_sender or send_desktop_notification
        self._async_dispatch = async_dispatch

        self._lock = threading.Lock()
        self._seeded = False
        self._tracks: dict[str, _SessionTrack] = {}
        self._allowed_session_ids: set[str] = set()
        self._cloud_down_since: float | None = None
        self._provider_seen_ready: set[str] = set()
        self._provider_seen_live_transport: dict[str, str] = {}
        self._provider_down_since: dict[str, float] = {}
        self._provider_alerted: set[str] = set()
        self._watchdog_last_sent: dict[str, float] = {}
        self._pool = (
            concurrent.futures.ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="bridge-notify"
            )
            if async_dispatch
            else None
        )

    @property
    def enabled(self) -> bool:
        return bool(self.feishu_webhook_url or self.feishu_open_id or self.enable_desktop)

    @property
    def feishu_channel(self) -> str:
        if self.feishu_webhook_url:
            return "webhook+sign" if self.feishu_webhook_secret else "webhook"
        if self.feishu_open_id:
            return f"lark-cli:{self.feishu_send_as}"
        return "disabled"

    def set_allowed_sessions(self, session_ids: set[str] | frozenset[str] | list[str]) -> None:
        """Replace the per-session opt-in allowlist (synced from cloud mobile toggles)."""
        cleaned: set[str] = set()
        for raw in session_ids:
            try:
                cleaned.add(validate_session_key(str(raw).strip()))
            except ValueError:
                continue
        with self._lock:
            prev = self._allowed_session_ids
            if cleaned != prev:
                logger.info(
                    "Updated per-session reminder opt-in list: %d enabled session(s)",
                    len(cleaned),
                )
            self._allowed_session_ids = cleaned

    def get_allowed_sessions(self) -> set[str]:
        with self._lock:
            return set(self._allowed_session_ids)

    def is_session_allowed(self, session_id: str) -> bool:
        with self._lock:
            return self._is_session_allowed_locked(session_id)

    def _is_session_allowed_locked(self, session_id: str) -> bool:
        if not self.require_opt_in:
            return True
        if session_id in self._allowed_session_ids:
            return True
        try:
            return validate_session_key(session_id) in self._allowed_session_ids
        except ValueError:
            return False

    def shutdown(self) -> None:
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)

    def _can_send_locked(self, track: _SessionTrack, kind: str, now: float) -> bool:
        last_ts = track.last_sent_by_kind.get(kind)
        if last_ts is not None and (now - last_ts) < self.cooldown_sec:
            return False
        track.last_sent_by_kind[kind] = now
        return True

    def _dispatch(
        self,
        kind: str,
        session_id: str,
        session_title: str,
        workspace: str,
        detail: str,
        dedup_seed: str,
        duration_sec: float | None = None,
    ) -> None:
        if not self.enabled:
            return
        card = build_notification_card(
            kind=kind,
            session_id=session_id,
            session_title=session_title,
            workspace=workspace,
            host_name=self.host_name,
            detail=detail,
            app_url=self.app_url,
            duration_sec=duration_sec,
        )
        style = _EVENT_STYLES.get(kind, _EVENT_STYLES["waiting"])
        idem_key = "asb-" + hashlib.sha256(dedup_seed.encode("utf-8")).hexdigest()[:32]

        def _send() -> None:
            if self.feishu_webhook_url:
                try:
                    ok, info = self._webhook_sender(
                        self.feishu_webhook_url, card, self.feishu_webhook_secret
                    )
                    if ok:
                        logger.info(
                            "Sent Feishu webhook %s notification for session=%s (%s)",
                            kind,
                            session_id,
                            info,
                        )
                    else:
                        logger.warning(
                            "Feishu webhook %s notification failed for session=%s: %s",
                            kind,
                            session_id,
                            info,
                        )
                except Exception:
                    logger.exception(
                        "Unexpected error sending Feishu webhook %s notification for session=%s",
                        kind,
                        session_id,
                    )
            elif self.feishu_open_id:
                try:
                    ok, info = self._feishu_sender(self.feishu_open_id, card, idem_key)
                    if ok:
                        logger.info(
                            "Sent Feishu %s notification for session=%s (message_id=%s)",
                            kind,
                            session_id,
                            info,
                        )
                    else:
                        logger.warning(
                            "Feishu %s notification failed for session=%s: %s",
                            kind,
                            session_id,
                            info,
                        )
                except Exception:
                    logger.exception(
                        "Unexpected error sending Feishu %s notification for session=%s",
                        kind,
                        session_id,
                    )
            if self.enable_desktop:
                try:
                    clean_desktop_title, _ = redact_text(
                        session_title.strip() or "(未命名会话)", max_chars=40
                    )
                    desktop_title = f"{style['header_title']} · {clean_desktop_title}"
                    desktop_body = (
                        f"{detail}（本轮用时 {format_duration_zh(duration_sec)}）"
                        if kind in ("turn_ready", "long_done") and duration_sec is not None
                        else detail
                    )
                    self._desktop_sender(desktop_title, desktop_body, style["urgency"])
                except Exception:
                    logger.exception(
                        "Unexpected error sending desktop %s notification for session=%s",
                        kind,
                        session_id,
                    )

        if self._pool is not None:
            try:
                self._pool.submit(_send)
            except RuntimeError:
                pass
        else:
            _send()

    def observe_interaction(
        self,
        session_id: str,
        session_title: str,
        workspace: str,
        interaction: dict[str, Any] | None,
    ) -> None:
        """Immediate notification hook when a mobile-managed interaction popup appears."""
        if interaction is None or not self.enabled:
            return
        now = self._clock()
        req_id = str(interaction.get("requestId") or "")
        title_txt = str(interaction.get("title") or "需要确认操作权限")
        detail_txt = str(interaction.get("detail") or "").strip()
        summary = f"{title_txt}：{detail_txt}" if detail_txt and detail_txt != title_txt else title_txt
        sig = f"req:{req_id}" if req_id else f"title:{title_txt}"

        should_send = False
        with self._lock:
            track = self._tracks.get(session_id)
            if track is None:
                track = _SessionTrack(last_state="waiting", running_since=now)
                self._tracks[session_id] = track
            track.last_state = "waiting"
            if track.running_since is None:
                track.running_since = now
            if self._is_session_allowed_locked(session_id) and track.last_waiting_sig != sig:
                if self._can_send_locked(track, "waiting", now):
                    track.last_waiting_sig = sig
                    should_send = True
                else:
                    # Absorb upgraded/cooldown-suppressed waiting sig (e.g. step:N -> req:tui-...)
                    # so observe_sessions does not re-fire a duplicate card once cooldown expires.
                    track.last_waiting_sig = sig

        if should_send:
            self._dispatch(
                kind="waiting",
                session_id=session_id,
                session_title=session_title,
                workspace=workspace,
                detail=summary,
                dedup_seed=f"waiting|{session_id}|{sig}",
            )

    def notify_command_failed(
        self,
        session_id: str,
        session_title: str,
        workspace: str,
        error_msg: str,
    ) -> None:
        """Immediate notification hook when a remote mobile prompt execution fails."""
        if not self.enabled:
            return
        now = self._clock()
        should_send = False
        with self._lock:
            track = self._tracks.get(session_id)
            if track is None:
                track = _SessionTrack(last_state="error")
                self._tracks[session_id] = track
            if self._is_session_allowed_locked(session_id) and self._can_send_locked(
                track, "error", now
            ):
                should_send = True

        if should_send:
            self._dispatch(
                kind="error",
                session_id=session_id,
                session_title=session_title,
                workspace=workspace,
                detail=error_msg or "远程指令执行失败",
                dedup_seed=f"cmderr|{session_id}|{int(now // max(1.0, self.cooldown_sec))}|{error_msg[:80]}",
            )

    def _can_send_watchdog_locked(self, key: str, now: float) -> bool:
        min_gap = max(self.cooldown_sec, 30.0)
        last_ts = self._watchdog_last_sent.get(key)
        if last_ts is not None and (now - last_ts) < min_gap:
            return False
        self._watchdog_last_sent[key] = now
        return True

    def observe_cloud_connectivity(self, ok: bool) -> None:
        """Watchdog for prolonged cloud/network disconnection recovery."""
        if not self.enabled or self.watchdog_threshold_sec <= 0:
            return
        now = self._clock()
        recovered_dur: float | None = None
        with self._lock:
            if not ok:
                if self._cloud_down_since is None:
                    self._cloud_down_since = now
            else:
                if self._cloud_down_since is not None:
                    elapsed = now - self._cloud_down_since
                    self._cloud_down_since = None
                    if elapsed >= self.watchdog_threshold_sec and self._can_send_watchdog_locked(
                        "cloud_recovered", now
                    ):
                        recovered_dur = elapsed

        if recovered_dur is not None:
            self._dispatch(
                kind="watchdog_recovered",
                session_id="system:cloud-watchdog",
                session_title="本机云端连接",
                workspace="-",
                detail=(
                    f"本机断网或云端失联 {format_duration_zh(recovered_dur)} 后已自动重连恢复，"
                    "现在可正常查看与遥控活跃会话。"
                ),
                dedup_seed=f"watchdog-cloud-rec|{int(now // 30)}",
                duration_sec=recovered_dur,
            )

    def observe_provider_health(self, agents_health: dict[str, dict[str, Any]]) -> None:
        """Watchdog for previously-ready local Agent servers (including shared-server/app-server degradation)."""
        if not self.enabled or self.watchdog_threshold_sec <= 0 or not agents_health:
            return
        now = self._clock()
        events: list[tuple[str, str, str, str, str, float]] = []
        live_transports = ("shared-server", "app-server")

        with self._lock:
            for atype, info in agents_health.items():
                if not isinstance(info, dict):
                    continue
                is_ready = bool(info.get("ready"))
                transport = str(info.get("transport") or "").strip().lower()
                display_name = str(
                    info.get("displayName") or AGENT_DISPLAY_NAMES.get(atype, atype)
                )
                detail_txt = str(info.get("detail") or "").strip()

                expected_live = self._provider_seen_live_transport.get(atype)
                if is_ready and transport in live_transports:
                    self._provider_seen_live_transport[atype] = transport
                    expected_live = transport

                # Healthy if ready AND (if a live shared transport was seen earlier, it is still live)
                is_healthy = is_ready and (expected_live is None or transport == expected_live)

                if is_healthy:
                    self._provider_seen_ready.add(atype)
                    down_since = self._provider_down_since.pop(atype, None)
                    if atype in self._provider_alerted:
                        self._provider_alerted.discard(atype)
                        dur = (now - down_since) if down_since is not None else 0.0
                        if self._can_send_watchdog_locked(f"prov_rec:{atype}", now):
                            events.append(
                                (
                                    "watchdog_recovered",
                                    f"system:provider-{atype}",
                                    f"{display_name} 本机服务",
                                    f"{display_name} 本机服务已恢复就绪（此前异常持续 {format_duration_zh(dur)}）。",
                                    f"watchdog-prov-rec|{atype}|{int(now // 30)}",
                                    dur,
                                )
                            )
                else:
                    if atype not in self._provider_seen_ready:
                        continue
                    down_since = self._provider_down_since.setdefault(atype, now)
                    dur = now - down_since
                    if dur >= self.watchdog_threshold_sec and atype not in self._provider_alerted:
                        if self._can_send_watchdog_locked(f"prov_down:{atype}", now):
                            self._provider_alerted.add(atype)
                            if is_ready and expected_live and transport != expected_live:
                                reason = f"（共享服务 {expected_live} 已降级为 {transport or 'fallback'}）"
                            elif detail_txt:
                                reason = f"：{detail_txt}"
                            else:
                                reason = "，请检查本机进程状态。"
                            events.append(
                                (
                                    "watchdog_alert",
                                    f"system:provider-{atype}",
                                    f"{display_name} 本机服务",
                                    f"{display_name} 本机服务已持续异常 {format_duration_zh(dur)}{reason}",
                                    f"watchdog-prov-down|{atype}|{int(down_since)}",
                                    dur,
                                )
                            )

        for kind, sid, title, detail, seed, dur in events:
            self._dispatch(
                kind=kind,
                session_id=sid,
                session_title=title,
                workspace="-",
                detail=detail,
                dedup_seed=seed,
                duration_sec=dur,
            )

    def observe_sessions(
        self,
        session_patches: list[dict[str, Any]],
        assistant_tails: dict[str, str] | None = None,
    ) -> None:
        """Observe periodic top-level session snapshots and fire edge-triggered alerts."""
        if not self.enabled:
            return
        now = self._clock()
        events_to_send: list[tuple[str, str, str, str, str, str, float | None]] = []

        with self._lock:
            seen_ids: set[str] = set()
            if not self._seeded:
                # Seed existing session states on daemon boot without re-alerting historical idle/errors
                for patch in session_patches:
                    sid = str(patch.get("sessionId") or "")
                    if not sid:
                        continue
                    seen_ids.add(sid)
                    state = str(patch.get("runState") or "idle")
                    step_count = int(patch.get("stepCount") or 0)
                    running_since = now if state in ("running", "waiting") else None
                    waiting_sig = ""
                    if state == "waiting":
                        inter = patch.get("pendingInteraction")
                        req_id = str(inter.get("requestId") or "") if isinstance(inter, dict) else ""
                        waiting_sig = f"req:{req_id}" if req_id else f"step:{step_count}"
                    self._tracks[sid] = _SessionTrack(
                        last_state=state,
                        last_step_count=step_count,
                        running_since=running_since,
                        last_waiting_sig=waiting_sig,
                    )
                self._seeded = True
                return

            for patch in session_patches:
                sid = str(patch.get("sessionId") or "")
                if not sid:
                    continue
                seen_ids.add(sid)
                state = str(patch.get("runState") or "idle")
                title = str(patch.get("title") or "(未命名会话)")
                workspace = str(patch.get("workspace") or "")
                step_count = int(patch.get("stepCount") or 0)
                source_updated = str(patch.get("sourceUpdatedAt") or "")
                preview = str(patch.get("lastPreview") or "").strip()
                inter = patch.get("pendingInteraction")

                track = self._tracks.get(sid)
                if track is None:
                    track = _SessionTrack(
                        last_state="idle",
                        last_step_count=step_count,
                        running_since=now if state in ("running", "waiting") else None,
                    )
                    self._tracks[sid] = track

                prev_state = track.last_state

                if state == "running":
                    if track.running_since is None:
                        track.running_since = now
                    track.last_waiting_sig = ""
                elif state == "waiting":
                    if track.running_since is None:
                        track.running_since = now
                    req_id = str(inter.get("requestId") or "") if isinstance(inter, dict) else ""
                    waiting_sig = f"req:{req_id}" if req_id else f"step:{step_count}"
                    is_same_step_downgrade = (
                        prev_state == "waiting"
                        and track.last_waiting_sig.startswith("req:")
                        and waiting_sig == f"step:{track.last_step_count}"
                    )
                    if (
                        self._is_session_allowed_locked(sid)
                        and not is_same_step_downgrade
                        and (prev_state != "waiting" or track.last_waiting_sig != waiting_sig)
                    ):
                        if self._can_send_locked(track, "waiting", now):
                            track.last_waiting_sig = waiting_sig
                            if isinstance(inter, dict) and inter.get("title"):
                                detail = str(inter.get("title"))
                            elif preview:
                                detail = f"会话暂停并等待你的确认或回复：{preview[:140]}"
                            else:
                                detail = "会话正在等待权限审批或你的回复，请及时处理。"
                            events_to_send.append(
                                (
                                    "waiting",
                                    sid,
                                    title,
                                    workspace,
                                    detail,
                                    f"waiting|{sid}|{waiting_sig}",
                                    None,
                                )
                            )
                        elif prev_state == "waiting":
                            track.last_waiting_sig = waiting_sig
                elif state == "error":
                    track.running_since = None
                    track.last_waiting_sig = ""
                    if (
                        self._is_session_allowed_locked(sid)
                        and prev_state != "error"
                        and self._can_send_locked(track, "error", now)
                    ):
                        detail = preview or "会话运行进入异常状态，请检查本机输出。"
                        events_to_send.append(
                            (
                                "error",
                                sid,
                                title,
                                workspace,
                                detail,
                                f"error|{sid}|{step_count}|{source_updated}",
                                None,
                            )
                        )
                else:
                    # state == "idle"
                    if (
                        prev_state in ("running", "waiting")
                        and track.running_since is not None
                        and self._is_session_allowed_locked(sid)
                    ):
                        elapsed = now - track.running_since
                        closing_text = (
                            (assistant_tails or {}).get(sid) or preview or ""
                        ).strip()
                        outcome = classify_turn_completion(closing_text)
                        decision_sig = f"{step_count}|{source_updated}"
                        if outcome == "decision_needed":
                            if (
                                track.last_decision_sig != decision_sig
                                and self._can_send_locked(track, "decision_needed", now)
                            ):
                                track.last_decision_sig = decision_sig
                                snippet_src = closing_text or preview
                                snippet_lines = [
                                    ln.strip()
                                    for ln in snippet_src.splitlines()
                                    if ln.strip()
                                ]
                                detail_snippet = " ".join(snippet_lines[-3:])[-200:]
                                detail = (
                                    f"回复摘要：{detail_snippet}"
                                    if detail_snippet
                                    else "本轮回复包含待你决策或确认的问题，请查看并回复。"
                                )
                                events_to_send.append(
                                    (
                                        "decision_needed",
                                        sid,
                                        title,
                                        workspace,
                                        detail,
                                        f"decision|{sid}|{step_count}|{source_updated}",
                                        elapsed,
                                    )
                                )
                        elif (
                            self.long_turn_threshold_sec > 0
                            and elapsed >= self.long_turn_threshold_sec
                            and self._can_send_locked(track, "turn_ready", now)
                        ):
                            detail = (
                                f"最新回复：{preview[:160]}"
                                if preview
                                else f"本轮已运行 {format_duration_zh(elapsed)} 并停下，可能需要你查看、确认或继续指示。"
                            )
                            events_to_send.append(
                                (
                                    "turn_ready",
                                    sid,
                                    title,
                                    workspace,
                                    detail,
                                    f"ready|{sid}|{step_count}|{source_updated}",
                                    elapsed,
                                )
                            )
                    track.running_since = None
                    track.last_waiting_sig = ""

                track.last_state = state
                track.last_step_count = step_count

            # Prune stale tracks no longer in active snapshot (keep bounded memory)
            if len(self._tracks) > 100:
                for old_sid in list(self._tracks.keys()):
                    if old_sid not in seen_ids:
                        self._tracks.pop(old_sid, None)

        for kind, sid, title, workspace, detail, dedup_seed, dur in events_to_send:
            self._dispatch(
                kind=kind,
                session_id=sid,
                session_title=title,
                workspace=workspace,
                detail=detail,
                dedup_seed=dedup_seed,
                duration_sec=dur,
            )
