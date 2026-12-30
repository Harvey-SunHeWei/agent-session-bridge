#!/usr/bin/env bash
# Sync pure cloud/ template into local gitignored Miaoda workspace, push, and trigger online release.
set -euo pipefail
umask 077

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
CONFIG_DIR="${HOME}/.config/agent-session-bridge"
INSTANCE_FILE="${CONFIG_DIR}/instance.json"
BRIDGE_STATE_DIR="${REPO_ROOT}/.bridge-state"
MIAODA_WORKDIR="${BRIDGE_STATE_DIR}/miaoda-app"

APP_ID=""
APPLY_REASON="Sync agent-session-bridge cloud template"
DRY_RUN=0
SKIP_RELEASE=0

refuse_symlink() {
  if [[ -L "$1" ]]; then
    echo "Error: refusing to operate on symlink: $1" >&2
    exit 1
  fi
}

usage() {
  echo "Usage: $0 [--app-id <app_xxx>] [--reason <single-line reason>] [--dry-run] [--skip-release]"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --app-id)
      [[ $# -ge 2 ]] || { echo "Error: --app-id requires a value" >&2; exit 2; }
      APP_ID="$2"; shift 2 ;;
    --reason)
      [[ $# -ge 2 ]] || { echo "Error: --reason requires a value" >&2; exit 2; }
      APPLY_REASON="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --skip-release) SKIP_RELEASE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *)
      echo "Error: unknown option: $1" >&2
      usage >&2
      exit 2 ;;
  esac
done

refuse_symlink "${CONFIG_DIR}"
refuse_symlink "${INSTANCE_FILE}"
refuse_symlink "${BRIDGE_STATE_DIR}"
refuse_symlink "${MIAODA_WORKDIR}"

if [[ -z "${APP_ID}" && -f "${INSTANCE_FILE}" ]]; then
  APP_ID="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("app_id",""))' "${INSTANCE_FILE}")"
fi

if [[ -z "${APP_ID}" ]]; then
  echo "Error: missing --app-id (and no ${INSTANCE_FILE} found). Run scripts/bootstrap.sh first." >&2
  exit 2
fi

if [[ ! "${APP_ID}" =~ ^app_[A-Za-z0-9_-]+$ ]]; then
  echo "Error: invalid --app-id format (expected app_...): ${APP_ID}" >&2
  exit 2
fi

if [[ ! -d "${MIAODA_WORKDIR}/.git" ]]; then
  echo "[deploy_cloud] Initializing Miaoda workspace for ${APP_ID}..."
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "[dry-run] lark-cli apps +init --app-id ${APP_ID} --dir .bridge-state/miaoda-app --as user"
    exit 0
  fi
  install -d -m 700 "${BRIDGE_STATE_DIR}"
  (cd "${REPO_ROOT}" && lark-cli apps +init --app-id "${APP_ID}" --dir ".bridge-state/miaoda-app" --as user)
fi

echo "[deploy_cloud] Overlaying clean cloud/ source onto ${MIAODA_WORKDIR} (preserving .spark/ and .git/)..."
SYNC_ITEMS=(
  client server shared docs components.json nest-cli.json oxlint.config.mts
  package.json package-lock.json postcss.config.js .prettierrc .npmrc
  .stylelintrc.js .swcrc tailwind.config.ts tsconfig.app.json tsconfig.json
  tsconfig.node.json vite.config.ts
)
if [[ "${DRY_RUN}" -eq 1 ]]; then
  echo "[dry-run] Would sync ${#SYNC_ITEMS[@]} items + migrations + scripts into ${MIAODA_WORKDIR}"
  exit 0
fi

for item in "${SYNC_ITEMS[@]}"; do
  if [[ -e "${REPO_ROOT}/cloud/${item}" ]]; then
    rm -rf "${MIAODA_WORKDIR:?}/${item}"
    cp -a "${REPO_ROOT}/cloud/${item}" "${MIAODA_WORKDIR}/${item}"
  fi
done
mkdir -p "${MIAODA_WORKDIR}/scripts/migrations"
cp -a "${REPO_ROOT}/cloud/migrations/"*.sql "${MIAODA_WORKDIR}/scripts/migrations/"
for s in build.sh dev.js dev-local.js dev.sh hooks lint.js prune-smart.js run.sh; do
  if [[ -e "${REPO_ROOT}/cloud/scripts/${s}" ]]; then
    rm -rf "${MIAODA_WORKDIR:?}/scripts/${s}"
    cp -a "${REPO_ROOT}/cloud/scripts/${s}" "${MIAODA_WORKDIR}/scripts/${s}"
  fi
done

cd "${MIAODA_WORKDIR}"
if [[ -n "$(git status --porcelain)" ]]; then
  git add -A
  git commit -m "$(cat <<EOF
chore: sync cloud template (${APPLY_REASON})
EOF
)"
  if ! git push origin sprint/default; then
    echo "[deploy_cloud] Refreshing Miaoda git credentials and retrying push..."
    lark-cli apps +git-credential-init --app-id "${APP_ID}" --as user
    git push origin sprint/default
  fi
else
  echo "[deploy_cloud] No cloud source changes to commit."
fi

if [[ "${SKIP_RELEASE}" -eq 1 ]]; then
  echo "[deploy_cloud] Skipping +release-create as requested."
  exit 0
fi

echo "[deploy_cloud] Creating Miaoda online release..."
REL_JSON="$(lark-cli apps +release-create --app-id "${APP_ID}" --branch sprint/default --apply-reason "${APPLY_REASON}" --as user)"
REL_ID="$(printf '%s' "${REL_JSON}" | python3 -c 'import json,sys; d=json.load(sys.stdin); print((d.get("data") or {}).get("release_id",""))')"
if [[ -z "${REL_ID}" ]]; then
  echo "Error: failed to parse release_id from +release-create response." >&2
  exit 1
fi
echo "[deploy_cloud] Release created: ${REL_ID}. Polling until finished..."

ONLINE_URL=""
for _ in $(seq 1 20); do
  sleep 20
  GET_JSON="$(lark-cli apps +release-get --app-id "${APP_ID}" --release-id "${REL_ID}" --as user)"
  STATUS="$(printf '%s' "${GET_JSON}" | python3 -c 'import json,sys; d=json.load(sys.stdin).get("data") or {}; print(d.get("status",""))')"
  NODE_STATUS="$(printf '%s' "${GET_JSON}" | python3 -c 'import json,sys; d=json.load(sys.stdin).get("data") or {}; print((d.get("current_node_info") or {}).get("current_status",""))')"
  echo "[deploy_cloud] release=${REL_ID} status=${STATUS} node=${NODE_STATUS:-none}"
  if [[ "${STATUS}" == "finished" ]]; then
    ONLINE_URL="$(printf '%s' "${GET_JSON}" | python3 -c 'import json,sys; d=json.load(sys.stdin).get("data") or {}; print(d.get("online_url",""))')"
    break
  elif [[ "${STATUS}" == "failed" ]]; then
    echo "Error: Miaoda release ${REL_ID} failed:" >&2
    echo "${GET_JSON}" >&2
    exit 1
  elif [[ "${NODE_STATUS}" == "PENDING" ]]; then
    echo "[deploy_cloud] Release ${REL_ID} is awaiting manual approval. Re-check with: lark-cli apps +release-get --app-id ${APP_ID} --release-id ${REL_ID} --as user"
    exit 0
  fi
done

if [[ -z "${ONLINE_URL}" ]]; then
  echo "Warning: release ${REL_ID} did not reach finished within timeout; check with +release-get." >&2
  exit 1
fi

echo "[deploy_cloud] Online release finished: ${ONLINE_URL}"
if [[ -f "${INSTANCE_FILE}" ]]; then
  refuse_symlink "${INSTANCE_FILE}"
  TMP_INST="$(mktemp "${CONFIG_DIR}/.instance.tmp.XXXXXX")"
  chmod 600 "${TMP_INST}"
  python3 - "${INSTANCE_FILE}" "${TMP_INST}" "${ONLINE_URL}" "${REL_ID}" <<'PY'
import json, sys
from pathlib import Path
src = Path(sys.argv[1])
dst = Path(sys.argv[2])
data = json.loads(src.read_text(encoding="utf-8"))
data["online_url"] = sys.argv[3]
data["last_release_id"] = sys.argv[4]
dst.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
PY
  mv -f "${TMP_INST}" "${INSTANCE_FILE}"
  chmod 600 "${INSTANCE_FILE}"
fi
