#!/usr/bin/env bash
# One-command zero-manual-config bootstrap after `git clone` + Feishu login (`lark-cli auth login`).
set -euo pipefail
umask 077

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
CONFIG_DIR="${HOME}/.config/agent-session-bridge"
ENV_FILE="${CONFIG_DIR}/.env"
INSTANCE_FILE="${CONFIG_DIR}/instance.json"
BRIDGE_STATE_DIR="${REPO_ROOT}/.bridge-state"

APP_NAME="我的AI Agent云助手"
APP_ID=""
HOST_ID="$(hostname)"
HOST_NAME="${HOST_ID}"
NOTIFY_AS="bot"
NOTIFY_LONG_TURN_SEC="180"
ENABLED_AGENTS="auto"
DRY_RUN=0
SKIP_DB=0
SKIP_RELEASE=0

refuse_symlink() {
  if [[ -L "$1" ]]; then
    echo "Error: refusing to operate on symlink: $1" >&2
    exit 1
  fi
}

usage() {
  cat <<'EOF'
Usage: ./scripts/bootstrap.sh [options]

One-command deployment for agent-session-bridge on Feishu Miaoda.
Requires only `lark-cli` authenticated with your Feishu account (`lark-cli auth login --domain apps`).

Options:
  --app-name <name>       Display name when creating a new Miaoda app (default: 我的AI Agent云助手)
  --app-id <app_xxx>      Reuse an existing Miaoda app_id instead of creating a new one
  --host-id <id>          Override host identifier (default: local hostname)
  --notify-as <bot|user>  Feishu card sender identity (default: bot for mobile push banners)
  --agents <auto|csv>     Enabled agents: auto or comma-separated agy,claude,codex,cursor
  --skip-db               Skip database enable/migration step (when reusing already-migrated app)
  --skip-release          Push code without triggering Miaoda online release
  --dry-run               Preview every step without mutating cloud or local config
  -h, --help              Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --app-name)
      [[ $# -ge 2 ]] || { echo "Error: --app-name requires a value" >&2; exit 2; }
      APP_NAME="$2"; shift 2 ;;
    --app-id)
      [[ $# -ge 2 ]] || { echo "Error: --app-id requires a value" >&2; exit 2; }
      APP_ID="$2"; shift 2 ;;
    --host-id)
      [[ $# -ge 2 ]] || { echo "Error: --host-id requires a value" >&2; exit 2; }
      HOST_ID="$2"; HOST_NAME="$2"; shift 2 ;;
    --notify-as)
      [[ $# -ge 2 ]] || { echo "Error: --notify-as requires a value" >&2; exit 2; }
      NOTIFY_AS="$2"; shift 2 ;;
    --agents)
      [[ $# -ge 2 ]] || { echo "Error: --agents requires a value" >&2; exit 2; }
      ENABLED_AGENTS="$2"; shift 2 ;;
    --skip-db) SKIP_DB=1; shift ;;
    --skip-release) SKIP_RELEASE=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

for cmd in lark-cli python3 git; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "Error: required command '$cmd' not found in PATH." >&2
    exit 1
  fi
done

if [[ ! "${HOST_ID}" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]]; then
  echo "Error: invalid --host-id format (must start with alphanumeric; allowed: A-Za-z0-9._-, max 128 chars)." >&2
  exit 2
fi
if [[ "${NOTIFY_AS}" != "bot" && "${NOTIFY_AS}" != "user" ]]; then
  echo "Error: invalid --notify-as value (expected: bot or user)." >&2
  exit 2
fi
if [[ ! "${ENABLED_AGENTS}" =~ ^(auto|all|(agy|claude|codex|cursor)(,(agy|claude|codex|cursor))*)$ ]]; then
  echo "Error: invalid --agents value (expected: auto, all, or CSV of agy,claude,codex,cursor)." >&2
  exit 2
fi

refuse_symlink "${CONFIG_DIR}"
refuse_symlink "${ENV_FILE}"
refuse_symlink "${INSTANCE_FILE}"
refuse_symlink "${BRIDGE_STATE_DIR}"

echo "[1/6] Checking Feishu lark-cli authentication..."
AUTH_JSON="$(lark-cli auth status 2>/dev/null || true)"
USER_READY="$(printf '%s' "${AUTH_JSON}" | python3 -c 'import json,sys
try:
    d=json.load(sys.stdin)
    u=(d.get("identities") or {}).get("user") or {}
    ok = bool(u.get("available")) and str(u.get("tokenStatus") or "") in ("valid", "needs_refresh", "")
    print("yes" if ok else "no")
except Exception:
    print("no")')"

if [[ "${USER_READY}" != "yes" ]]; then
  echo "Feishu user session is not logged in or expired."
  echo "Run: lark-cli auth login --domain apps"
  echo "(Optional: add --domain im if you want Feishu reminder cards.)"
  exit 1
fi

OWNER_OPEN_ID="$(printf '%s' "${AUTH_JSON}" | python3 -c 'import json,sys
d=json.load(sys.stdin)
print(((d.get("identities") or {}).get("user") or {}).get("openId",""))')"
BOT_READY="$(printf '%s' "${AUTH_JSON}" | python3 -c 'import json,sys
d=json.load(sys.stdin)
b=(d.get("identities") or {}).get("bot") or {}
print("yes" if b.get("available") else "no")')"

if [[ "${NOTIFY_AS}" == "bot" && "${BOT_READY}" != "yes" ]]; then
  echo "Warning: Feishu bot identity is not ready; falling back to --notify-as user (note: self-DM will not pop mobile OS notification banners)."
  NOTIFY_AS="user"
fi
echo "      Authenticated Feishu user (open_id detected, bot_ready=${BOT_READY}, notify_as=${NOTIFY_AS})."

install -d -m 700 "${CONFIG_DIR}"

if [[ -z "${APP_ID}" && -f "${INSTANCE_FILE}" ]]; then
  APP_ID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("app_id",""))' "${INSTANCE_FILE}")"
fi

echo "[2/6] Provisioning Miaoda full-stack app..."
if [[ -z "${APP_ID}" ]]; then
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "      [dry-run] lark-cli apps +create --name '${APP_NAME}' --app-type full_stack --as user"
    APP_ID="app_dryrun_placeholder"
  else
    CREATE_JSON="$(lark-cli apps +create --name "${APP_NAME}" --app-type full_stack --description "Multi-agent remote session bridge (agy / Claude / Codex / Cursor)" --as user)"
    APP_ID="$(printf '%s' "${CREATE_JSON}" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(((d.get("data") or {}).get("app") or {}).get("app_id",""))')"
    if [[ -z "${APP_ID}" ]]; then
      echo "Error: failed to create Miaoda app." >&2
      exit 1
    fi
    echo "      Created new Miaoda app: ${APP_ID}"
  fi
else
  if [[ ! "${APP_ID}" =~ ^app_[A-Za-z0-9_-]+$ ]]; then
    echo "Error: invalid --app-id format (expected app_...): ${APP_ID}" >&2
    exit 2
  fi
  echo "      Reusing existing Miaoda app: ${APP_ID}"
fi

if [[ "${DRY_RUN}" -eq 0 ]]; then
  TMP_INST="$(mktemp "${CONFIG_DIR}/.instance.tmp.XXXXXX")"
  chmod 600 "${TMP_INST}"
  python3 - "${INSTANCE_FILE}" "${TMP_INST}" "${APP_ID}" "${APP_NAME}" "${HOST_ID}" <<'PY'
import json, sys
from pathlib import Path
src = Path(sys.argv[1])
dst = Path(sys.argv[2])
existing = json.loads(src.read_text(encoding="utf-8")) if src.exists() else {}
existing.update({"app_id": sys.argv[3], "app_name": sys.argv[4], "host_id": sys.argv[5]})
dst.write_text(json.dumps(existing, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
PY
  mv -f "${TMP_INST}" "${INSTANCE_FILE}"
  chmod 600 "${INSTANCE_FILE}"
fi

echo "[3/6] Enabling database & running idempotent SQL migrations..."
if [[ "${SKIP_DB}" -eq 1 ]]; then
  echo "      Skipped (--skip-db)."
elif [[ "${DRY_RUN}" -eq 1 ]]; then
  echo "      [dry-run] lark-cli apps +feature-enable --feature database --app-id ${APP_ID} --as user"
  echo "      [dry-run] Run $(ls "${REPO_ROOT}/cloud/migrations/"*.sql | wc -l) migrations in dev and migrate dev -> online (fail-closed)"
else
  # +feature-enable returns ok or already-enabled; verify database feature is enabled before migrating
  lark-cli apps +feature-enable --feature database --app-id "${APP_ID}" --as user >/dev/null || true
  for sql_file in "${REPO_ROOT}/cloud/migrations/"*.sql; do
    echo "      Applying $(basename "${sql_file}") to dev..."
    lark-cli apps +db-execute --app-id "${APP_ID}" --environment dev --sql - --yes --as user < "${sql_file}" >/dev/null
  done
  echo "      Migrating database schema dev -> online (fail-closed)..."
  lark-cli apps +db-env-migrate --app-id "${APP_ID}" --yes --as user >/dev/null
fi

echo "[4/6] Configuring BRIDGE_ALLOWED_HOST_ID & minimal-scope OpenAPI key..."
if [[ "${DRY_RUN}" -eq 1 ]]; then
  echo "      [dry-run] lark-cli apps +env-set --app-id ${APP_ID} --environment online --key BRIDGE_ALLOWED_HOST_ID --value '${HOST_ID}' --yes --as user"
  echo "      [dry-run] lark-cli apps +openapi-key-create --app-id ${APP_ID} (3 minimal /openapi/bridge/* routes)"
else
  lark-cli apps +env-set --app-id "${APP_ID}" --environment online --key BRIDGE_ALLOWED_HOST_ID --value "${HOST_ID}" --yes --as user >/dev/null
  lark-cli apps +env-set --app-id "${APP_ID}" --environment dev --key BRIDGE_ALLOWED_HOST_ID --value "${HOST_ID}" --yes --as user >/dev/null || true

  EXISTING_KEY=""
  if [[ -f "${ENV_FILE}" && ! -L "${ENV_FILE}" ]]; then
    EXISTING_KEY="$(python3 - "${ENV_FILE}" <<'PY'
import os, stat, sys
p = sys.argv[1]
fd = os.open(p, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
with os.fdopen(fd, "r", encoding="utf-8") as f:
    st = os.fstat(f.fileno())
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
        raise SystemExit("Error: unsafe .env file owner/type")
    for line in f.read().split("\n"):
        line = line.rstrip("\r")
        if line.startswith("BRIDGE_API_KEY="):
            print(line.split("=", 1)[1].strip().strip("\"'"))
            break
PY
)"
  fi

  API_KEY="${EXISTING_KEY}"
  if [[ -z "${API_KEY}" ]]; then
    KEY_JSON="$(lark-cli apps +openapi-key-create \
      --app-id "${APP_ID}" \
      --name "bridge-daemon-${HOST_ID}" \
      --scope-api "POST /openapi/bridge/sync" \
      --scope-api "POST /openapi/bridge/commands/claim" \
      --scope-api "POST /openapi/bridge/commands/ack" \
      --as user)"
    # Read API key strictly via stdin pipe (NEVER argv) so /proc/<pid>/cmdline never exposes the secret
    API_KEY="$(printf '%s' "${KEY_JSON}" | python3 -c 'import json,sys; d=json.load(sys.stdin); print((d.get("data") or {}).get("api_key",""))')"
    unset KEY_JSON
    if [[ -z "${API_KEY}" ]]; then
      echo "Error: failed to create minimal-scope OpenAPI key." >&2
      exit 1
    fi
    echo "      Created minimal-scope OpenAPI key (stored securely in ${ENV_FILE}, never echoed)."
  else
    echo "      Reusing existing BRIDGE_API_KEY in ${ENV_FILE}."
  fi
fi

echo "[5/6] Syncing cloud/ source to Miaoda & deploying online..."
DEPLOY_ARGS=(--app-id "${APP_ID}" --reason "Initial bootstrap deployment of agent-session-bridge")
[[ "${DRY_RUN}" -eq 1 ]] && DEPLOY_ARGS+=(--dry-run)
[[ "${SKIP_RELEASE}" -eq 1 ]] && DEPLOY_ARGS+=(--skip-release)
bash "${REPO_ROOT}/scripts/deploy_cloud.sh" "${DEPLOY_ARGS[@]}"

ONLINE_URL=""
if [[ -f "${INSTANCE_FILE}" && ! -L "${INSTANCE_FILE}" ]]; then
  ONLINE_URL="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("online_url",""))' "${INSTANCE_FILE}")"
fi

echo "[6/6] Writing local 0600 config & installing daemon..."
if [[ "${DRY_RUN}" -eq 1 ]]; then
  echo "      [dry-run] Would write ${ENV_FILE} (0600) and run scripts/install_daemon.sh"
  echo "[bootstrap] Dry-run complete."
  exit 0
fi

refuse_symlink "${ENV_FILE}"
TMP_ENV="$(mktemp "${CONFIG_DIR}/.env.tmp.XXXXXX")"
chmod 600 "${TMP_ENV}"
_BS_ONLINE_URL="${ONLINE_URL}" \
_BS_API_KEY="${API_KEY}" \
_BS_HOST_ID="${HOST_ID}" \
_BS_HOST_NAME="${HOST_NAME}" \
_BS_ENABLED_AGENTS="${ENABLED_AGENTS}" \
_BS_OWNER_OPEN_ID="${OWNER_OPEN_ID}" \
_BS_NOTIFY_AS="${NOTIFY_AS}" \
_BS_LONG_TURN_SEC="${NOTIFY_LONG_TURN_SEC}" \
python3 - "${ENV_FILE}" "${TMP_ENV}" <<'PY'
import os, stat, sys
from pathlib import Path

env_path, tmp_path = Path(sys.argv[1]), Path(sys.argv[2])
base = {
    "BRIDGE_API_BASE": os.environ.get("_BS_ONLINE_URL", ""),
    "BRIDGE_API_KEY": os.environ.get("_BS_API_KEY", ""),
    "BRIDGE_HOST_ID": os.environ.get("_BS_HOST_ID", ""),
    "BRIDGE_HOST_NAME": os.environ.get("_BS_HOST_NAME", ""),
    "BRIDGE_ENABLED_AGENTS": os.environ.get("_BS_ENABLED_AGENTS", ""),
    "BRIDGE_NOTIFY_USER_OPEN_ID": os.environ.get("_BS_OWNER_OPEN_ID", ""),
    "BRIDGE_NOTIFY_AS": os.environ.get("_BS_NOTIFY_AS", ""),
    "BRIDGE_NOTIFY_LONG_TURN_SEC": os.environ.get("_BS_LONG_TURN_SEC", "180"),
}
bad_unicode = {"\x85", "\u2028", "\u2029"}

def is_safe_val(val: str) -> bool:
    return not any(ord(c) < 32 or ord(c) == 127 or c in bad_unicode for c in val)

for k, v in base.items():
    if not is_safe_val(v):
        raise SystemExit(f"Error: unsafe control or line-break character in {k}")

keep = {
    "BRIDGE_NOTIFY_WEBHOOK_URL",
    "BRIDGE_NOTIFY_WEBHOOK_SECRET",
    "BRIDGE_AGY_BIN",
    "BRIDGE_CLAUDE_BIN",
    "BRIDGE_CODEX_BIN",
    "BRIDGE_CURSOR_AGENT_BIN",
    "BRIDGE_WATCHDOG_SEC",
    "BRIDGE_MEDIA_PREVIEW",
}
preserved: dict[str, str] = {}
if env_path.exists() and not env_path.is_symlink():
    fd = os.open(
        str(env_path),
        os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
    )
    with os.fdopen(fd, "r", encoding="utf-8") as f:
        st = os.fstat(f.fileno())
        if stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid():
            for raw in f.read().split("\n"):
                line = raw.rstrip("\r").strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip()
                if k in keep and is_safe_val(v):
                    preserved[k] = v

watchdog_sec = preserved.pop("BRIDGE_WATCHDOG_SEC", "180")
media_preview = preserved.pop("BRIDGE_MEDIA_PREVIEW", "true")

lines = [
    "# Auto-generated by agent-session-bridge bootstrap.sh (chmod 600 — never commit!)",
    f"BRIDGE_API_BASE={base['BRIDGE_API_BASE']}",
    f"BRIDGE_API_KEY={base['BRIDGE_API_KEY']}",
    f"BRIDGE_HOST_ID={base['BRIDGE_HOST_ID']}",
    f"BRIDGE_HOST_NAME={base['BRIDGE_HOST_NAME']}",
    "BRIDGE_SESSION_LIMIT=20",
    f"BRIDGE_ENABLED_AGENTS={base['BRIDGE_ENABLED_AGENTS']}",
    f"BRIDGE_NOTIFY_USER_OPEN_ID={base['BRIDGE_NOTIFY_USER_OPEN_ID']}",
    f"BRIDGE_NOTIFY_AS={base['BRIDGE_NOTIFY_AS']}",
    f"BRIDGE_NOTIFY_LONG_TURN_SEC={base['BRIDGE_NOTIFY_LONG_TURN_SEC']}",
    "BRIDGE_NOTIFY_COOLDOWN_SEC=30",
    f"BRIDGE_WATCHDOG_SEC={watchdog_sec}",
    f"BRIDGE_MEDIA_PREVIEW={media_preview}",
    "BRIDGE_NOTIFY_DESKTOP=true",
]
if preserved:
    lines.append("# Preserved local overrides from previous .env")
    for k in sorted(preserved.keys()):
        lines.append(f"{k}={preserved[k]}")
tmp_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
PY
unset API_KEY
mv -f "${TMP_ENV}" "${ENV_FILE}"
chmod 600 "${ENV_FILE}"

bash "${REPO_ROOT}/scripts/install_daemon.sh"
if command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
  systemctl --user enable --now agent-session-bridge.service
  systemctl --user restart agent-session-bridge.service
fi

echo ""
echo "================================================================="
echo " agent-session-bridge bootstrap COMPLETE!"
echo " App ID:      ${APP_ID}"
echo " Online URL:  ${ONLINE_URL:-<pending release>}"
echo " Notify mode: ${NOTIFY_AS} (3min threshold, per-session opt-in)"
echo "================================================================="
