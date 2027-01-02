#!/usr/bin/env bash
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd -P)"
DAEMON_DIR="${REPO_ROOT}/daemon"
UNIT_TPL="${DAEMON_DIR}/systemd/agent-session-bridge.service"
PLIST_TPL="${DAEMON_DIR}/launchd/com.agent-session-bridge.daemon.plist"

CONFIG_DIR="${HOME}/.config/agent-session-bridge"
ENV_FILE="${CONFIG_DIR}/.env"

refuse_symlink() {
  if [[ -L "$1" ]]; then
    echo "Error: refusing to operate on symlink: $1" >&2
    exit 1
  fi
}

refuse_symlink "${CONFIG_DIR}"
refuse_symlink "${ENV_FILE}"
install -d -m 700 "${CONFIG_DIR}"

if [[ ! -f "${ENV_FILE}" ]]; then
  TMP_ENV="$(mktemp "${CONFIG_DIR}/.env.tmp.XXXXXX")"
  cat > "${TMP_ENV}" <<'EOF'
# 妙搭应用线上根地址（必须 https://，如 https://xxx.feishuapp.com/app/app_xxx）
BRIDGE_API_BASE=
# 通过 lark-cli apps +openapi-key-create 生成的最小路由 OpenAPI Key
BRIDGE_API_KEY=
# 本机标识（需与妙搭环境变量 BRIDGE_ALLOWED_HOST_ID 一致）
BRIDGE_HOST_ID=
BRIDGE_HOST_NAME=
# 同步展示的近期活跃顶层会话数量上限（1-50）
BRIDGE_SESSION_LIMIT=20
# 启用的 AI Agent 适配器（auto 自动探测本机已装，或逗号分隔 agy,claude,codex,cursor）
BRIDGE_ENABLED_AGENTS=auto
# 可选：自定义各 Agent CLI 路径（留空自动从 PATH 与常见目录探测）
# BRIDGE_AGY_BIN=agy
# BRIDGE_CLAUDE_BIN=claude
# BRIDGE_CODEX_BIN=codex
# BRIDGE_CURSOR_AGENT_BIN=cursor-agent
# 飞书提醒通道 1（最简单，免开放平台审批，100% 触发手机系统通知弹窗）：个人提醒群自定义机器人 Webhook
# BRIDGE_NOTIFY_WEBHOOK_URL=https://open.feishu.cn/open-apis/bot/v2/hook/xxx
# BRIDGE_NOTIFY_WEBHOOK_SECRET=
# 飞书提醒通道 2（未配 Webhook 时生效）：飞书 open_id（如 ou_xxx；留空则关闭飞书推送）
BRIDGE_NOTIFY_USER_OPEN_ID=
# 飞书提醒发送身份（默认 bot，需应用已开通 im:message:send_as_bot；降级自发私信可改为 user，但手机不弹窗）
BRIDGE_NOTIFY_AS=bot
# 可选：本轮运行达到该秒数后停下待你查看时发提醒（默认 180，即 3 分钟；设为 0 关闭）
BRIDGE_NOTIFY_LONG_TURN_SEC=180
# 可选：同类提醒防抖冷却秒数（默认 30）
BRIDGE_NOTIFY_COOLDOWN_SEC=30
# 可选：断网恢复与底层 Agent 服务持续异常看门狗告警阈值秒数（默认 180；设为 0 关闭）
BRIDGE_WATCHDOG_SEC=180
# 可选：是否自动提取回复中引用的本地图片压缩预览与视频 4 关键帧（true/false，默认 true）
BRIDGE_MEDIA_PREVIEW=true
# 可选：本机桌面 notify-send 弹窗提醒（true/false，默认 true）
BRIDGE_NOTIFY_DESKTOP=true
EOF
  chmod 600 "${TMP_ENV}"
  mv -n "${TMP_ENV}" "${ENV_FILE}"
  rm -f "${TMP_ENV}" 2>/dev/null || true
  echo "Created template config at ${ENV_FILE} (0600). Fill BRIDGE_API_BASE and BRIDGE_API_KEY (or run scripts/bootstrap.sh)."
else
  chmod 600 "${ENV_FILE}"
  echo "Existing config preserved at ${ENV_FILE} (0600)."
fi

OS_NAME="$(uname -s)"
if [[ "${OS_NAME}" == "Darwin" ]]; then
  LAUNCH_DIR="${HOME}/Library/LaunchAgents"
  PLIST_DST="${LAUNCH_DIR}/com.agent-session-bridge.daemon.plist"
  refuse_symlink "${LAUNCH_DIR}"
  refuse_symlink "${PLIST_DST}"
  install -d -m 755 "${LAUNCH_DIR}"
  TMP_PLIST="$(mktemp "${LAUNCH_DIR}/.plist.tmp.XXXXXX")"
  python3 - "${PLIST_TPL}" "${TMP_PLIST}" "${DAEMON_DIR}" <<'PY'
import sys
import xml.sax.saxutils as saxutils
from pathlib import Path
tpl_path, out_path, daemon_dir = sys.argv[1:4]
if any(ord(ch) < 32 or ord(ch) == 127 for ch in daemon_dir):
    raise SystemExit(f"Error: unsafe control characters in DAEMON_DIR: {daemon_dir!r}")
escaped_dir = saxutils.escape(daemon_dir)
content = Path(tpl_path).read_text(encoding="utf-8")
Path(out_path).write_text(content.replace("__DAEMON_DIR__", escaped_dir), encoding="utf-8")
PY
  chmod 644 "${TMP_PLIST}"
  mv -f "${TMP_PLIST}" "${PLIST_DST}"
  echo "Installed macOS launchd plist at ${PLIST_DST}."
  echo "Load with: launchctl load -w '${PLIST_DST}'"
else
  SYSTEMD_DIR="${HOME}/.config/systemd/user"
  UNIT_DST="${SYSTEMD_DIR}/agent-session-bridge.service"
  refuse_symlink "${SYSTEMD_DIR}"
  refuse_symlink "${UNIT_DST}"
  install -d -m 755 "${SYSTEMD_DIR}"
  TMP_UNIT="$(mktemp "${SYSTEMD_DIR}/.unit.tmp.XXXXXX")"
  python3 - "${UNIT_TPL}" "${TMP_UNIT}" "${DAEMON_DIR}" <<'PY'
import sys
from pathlib import Path
tpl_path, out_path, daemon_dir = sys.argv[1:4]
if any(ord(ch) < 32 or ord(ch) == 127 or ch in ('"', "\\", "%", "$") for ch in daemon_dir):
    raise SystemExit(f"Error: unsafe characters in DAEMON_DIR: {daemon_dir!r}")
content = Path(tpl_path).read_text(encoding="utf-8")
Path(out_path).write_text(content.replace("__DAEMON_DIR__", daemon_dir), encoding="utf-8")
PY
  chmod 644 "${TMP_UNIT}"
  mv -f "${TMP_UNIT}" "${UNIT_DST}"
  echo "Installed systemd user unit at ${UNIT_DST}."
  if command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
    systemctl --user daemon-reload
    echo "Reloaded systemd user daemon."
  else
    echo "Warning: systemd user session not active; run 'systemctl --user daemon-reload' in a user session." >&2
  fi
fi
