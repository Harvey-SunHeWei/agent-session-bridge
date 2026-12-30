#!/usr/bin/env bash
# Strict pre-commit / pre-publish privacy & decoupling scanner for agent-session-bridge.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd "${REPO_ROOT}"

FAILED=0

echo "[privacy_preflight] Checking forbidden instance files..."
FORBIDDEN_FILES=(
  "cloud/.spark/meta.json"
  "cloud/.spark_project"
  "cloud/.env.local"
  "cloud/.env"
  ".env"
)
for f in "${FORBIDDEN_FILES[@]}"; do
  if [[ -e "$f" ]]; then
    echo "FAIL: Forbidden instance-specific file present: $f" >&2
    FAILED=1
  fi
done

echo "[privacy_preflight] Scanning source files for personal/tenant identifiers & secrets..."
SCAN_TARGETS=()
for d in cloud/client cloud/server cloud/shared cloud/migrations cloud/docs daemon scripts docs README.md; do
  [[ -e "$d" ]] && SCAN_TARGETS+=("$d")
done

# Block real Miaoda app_id, Feishu open_id/chat_id (excluding explicit test/doc placeholders),
# personal *.feishuapp.com runtime URLs, local absolute home paths, and API secrets.
if grep -rnE \
  --exclude-dir=node_modules \
  --exclude-dir=dist \
  --exclude-dir=__pycache__ \
  --exclude='test_*.py' \
  --exclude='privacy_preflight.sh' \
  '(app_[0-9a-z]{8,}|ou_[0-9A-Za-z]{16,}|oc_[0-9a-f]{16,}|[a-z0-9-]+\.feishuapp\.com|open-apis/bot/v2/hook/[A-Za-z0-9_-]{8,}|/home/[a-zA-Z0-9._-]+/|/Users/[a-zA-Z0-9._-]+/|ghp_[0-9A-Za-z]{20,}|sk-[0-9A-Za-z]{20,}|t-g[0-9A-Za-z]{16,}|-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----)' \
  "${SCAN_TARGETS[@]}" \
  | grep -vE '(example\.com|demo\.feishuapp\.com|xxx\.feishuapp\.com|app_xxx|app_test|ou_xxx|ou_test|hook/xxx|hook/test|your-host|your-tenant)' \
  ; then
  echo "FAIL: Detected potential personal/tenant identifier or secret above!" >&2
  FAILED=1
fi

PYCACHE_CNT="$(find daemon -name '__pycache__' 2>/dev/null | wc -l | tr -d ' ')"
if [[ "${PYCACHE_CNT}" != "0" ]]; then
  echo "FAIL: Found ${PYCACHE_CNT} __pycache__ directories under daemon/" >&2
  FAILED=1
fi

if [[ "${FAILED}" -ne 0 ]]; then
  echo "[privacy_preflight] FAILED — fix all findings before committing or publishing." >&2
  exit 1
fi

echo "[privacy_preflight] PASS — repository is clean, decoupled, and free of personal/tenant data."
