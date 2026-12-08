#!/usr/bin/env bash
# 南航航前协作 AI 平台 — 离线交付包构建脚本（在有 Docker 的构建机运行，如 69 构建机）
# 生成可直接拷入内网的单压缩包：
#   nanhang-preflight-ai-<version>-offline.tar.gz
# 敏感密钥（HIAGENT_API_KEY）通过环境变量注入，绝不写入 Git 仓库或命令行历史。
#
# 用法示例（全量首次交付包，含 PG 镜像 + 应用镜像）:
#   export HIAGENT_API_KEY='<你的HiAgentKey>'
#   bash deploy/intranet/pack_offline.sh --version v1.0.0 --out /tmp/releases
#
# 用法示例（后续轻量增量升级包，仅含应用镜像）:
#   bash deploy/intranet/pack_offline.sh --version v1.0.1 --app-only --out /tmp/releases

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

VERSION="$(git -C "$REPO_ROOT" rev-parse --short HEAD 2>/dev/null || date +%Y%m%d)"
OUT_DIR="${REPO_ROOT}/.runtime/offline-bundles"
APP_IMAGE="nanhang-preflight-ai"
POSTGRES_IMAGE="pgvector/pgvector:0.8.2-pg16"
APP_ONLY=0
API_PORT="18117"
CONSOLE_PORT="18118"
SERVICE_TOKEN="NH-Preflight-AI-2026"
HIAGENT_BASE_URL="https://test-agent.csair.com/api/proxy/api/v1"
HIAGENT_USER_ID="nanhang-preflight-ai"
DATA_DIR="./data"
LOG_DIR="./logs"
BACKUP_DIR="./backups"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --version)          VERSION="$2"; shift 2 ;;
    --out)              OUT_DIR="$2"; shift 2 ;;
    --app-image)        APP_IMAGE="$2"; shift 2 ;;
    --postgres-image)   POSTGRES_IMAGE="$2"; shift 2 ;;
    --app-only)         APP_ONLY=1; shift ;;
    --api-port)         API_PORT="$2"; shift 2 ;;
    --console-port)     CONSOLE_PORT="$2"; shift 2 ;;
    --service-token)    SERVICE_TOKEN="$2"; shift 2 ;;
    --hiagent-base-url) HIAGENT_BASE_URL="$2"; shift 2 ;;
    --hiagent-user-id)  HIAGENT_USER_ID="$2"; shift 2 ;;
    --data-dir)         DATA_DIR="$2"; shift 2 ;;
    --log-dir)          LOG_DIR="$2"; shift 2 ;;
    --backup-dir)       BACKUP_DIR="$2"; shift 2 ;;
    *)
      echo "[ERROR] 未知参数: $1" >&2
      exit 1
      ;;
  esac
done

mkdir -p "$OUT_DIR"
BUNDLE_NAME="nanhang-preflight-ai-${VERSION}-offline"
STAGE_DIR="${OUT_DIR}/${BUNDLE_NAME}"
rm -rf "$STAGE_DIR"
mkdir -p "${STAGE_DIR}/images"

echo "=== 1. 构建一体化应用镜像 ${APP_IMAGE}:${VERSION} ==="
docker build -t "${APP_IMAGE}:${VERSION}" -f "${REPO_ROOT}/Dockerfile" "$REPO_ROOT"

echo "=== 2. 导出离线应用镜像 ==="
APP_TAR="${STAGE_DIR}/images/${APP_IMAGE}-${VERSION}.tar"
docker save -o "$APP_TAR" "${APP_IMAGE}:${VERSION}"

if [[ "$APP_ONLY" -eq 0 ]]; then
  echo "=== 3. 导出私有内置 PostgreSQL 镜像 (${POSTGRES_IMAGE}) ==="
  if ! docker image inspect "$POSTGRES_IMAGE" >/dev/null 2>&1; then
    docker pull "$POSTGRES_IMAGE"
  fi
  docker save -o "${STAGE_DIR}/images/pgvector-0.8.2-pg16.tar" "$POSTGRES_IMAGE"
else
  echo "=== 3. (--app-only) 跳过导出 PostgreSQL 镜像，仅生成应用增量升级包 ==="
fi

echo "=== 4. 拷贝编排、默认配置、运维脚本与部署文档 ==="
cp "${SCRIPT_DIR}/docker-compose.yaml" "${STAGE_DIR}/docker-compose.yaml"
cp "${SCRIPT_DIR}/config.prod.yaml" "${STAGE_DIR}/config.prod.yaml"
cp "${SCRIPT_DIR}/.env.example" "${STAGE_DIR}/.env.example"
cp "${SCRIPT_DIR}/deploy.sh" "${STAGE_DIR}/deploy.sh"
chmod +x "${STAGE_DIR}/deploy.sh"
if [[ -f "${REPO_ROOT}/docs/deployment/intranet-production-deploy.md" ]]; then
  cp "${REPO_ROOT}/docs/deployment/intranet-production-deploy.md" "${STAGE_DIR}/DEPLOY_README.md"
fi

# 生成开箱即用 .env（仅留在离线产物中，不进 Git）
KEY_VALUE="${HIAGENT_API_KEY:-REPLACE_WITH_YOUR_HIAGENT_API_KEY}"
cat > "${STAGE_DIR}/.env" <<EOF
APP_IMAGE=${APP_IMAGE}
APP_VERSION=${VERSION}
POSTGRES_IMAGE=${POSTGRES_IMAGE}

CONSOLE_PORT=${CONSOLE_PORT}
API_PORT=${API_PORT}
CONSOLE_ENABLED=true
CONSOLE_ACCESS_PASSWORD=

DATA_DIR=${DATA_DIR}
LOG_DIR=${LOG_DIR}
BACKUP_DIR=${BACKUP_DIR}

AUTH_DISABLED=false
SERVICE_TOKEN=${SERVICE_TOKEN}

HIAGENT_BASE_URL=${HIAGENT_BASE_URL}
HIAGENT_API_KEY=${KEY_VALUE}
HIAGENT_USER_ID=${HIAGENT_USER_ID}

LOG_LEVEL=INFO

POSTGRES_DB=preflight
POSTGRES_USER=preflight
POSTGRES_PASSWORD=NH_Pg_Internal_2026

SOP_RESULT_URL=
SOP_RESULT_TOKEN=
SOP_RESULT_ALLOW_HTTP_URLS=
EOF
chmod 600 "${STAGE_DIR}/.env"

if [[ "$KEY_VALUE" == "REPLACE_WITH_YOUR_HIAGENT_API_KEY" ]]; then
  echo "[WARN] 环境变量 HIAGENT_API_KEY 未设置，交付包内 .env 中仍为占位值，请部署前手动填写。"
fi

echo "=== 5. 生成校验和并打包压缩 ==="
(cd "$STAGE_DIR" && sha256sum images/*.tar docker-compose.yaml config.prod.yaml deploy.sh > SHA256SUMS)
ARCHIVE="${OUT_DIR}/${BUNDLE_NAME}.tar.gz"
tar -C "$OUT_DIR" -czf "$ARCHIVE" "$BUNDLE_NAME"
rm -rf "$STAGE_DIR"

echo "[OK] 离线交付包构建完成: ${ARCHIVE} ($(du -h "$ARCHIVE" | awk '{print $1}'))"
