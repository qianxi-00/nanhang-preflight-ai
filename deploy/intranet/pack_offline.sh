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
chmod 0755 "${STAGE_DIR}/deploy.sh"
if [[ -f "${REPO_ROOT}/docs/deployment/intranet-production-deploy.md" ]]; then
  cp "${REPO_ROOT}/docs/deployment/intranet-production-deploy.md" "${STAGE_DIR}/DEPLOY_README.md"
fi

if [[ "$APP_ONLY" -eq 0 ]]; then
  # 全量首次交付包生成开箱即用且带完整中文注释的 .env（仅留在离线产物中，不进 Git）
  # --app-only 增量升级包故意不打包 .env，避免运维解压或同步时误覆盖线上已有 .env
  KEY_VALUE="${HIAGENT_API_KEY:-REPLACE_WITH_YOUR_HIAGENT_API_KEY}"
  cat > "${STAGE_DIR}/.env" <<EOF
# =============================================================================
# 南航航前协作 AI 平台 — 内网生产环境配置文件
# 说明：常规部署只需核对【一、对外端口】与【二、宿主机持久化目录】，其余项默认已配置。
# =============================================================================

# -------------------- 一、对外暴露端口（按内网规范自由修改） --------------------
# 测试控制台 Web 页面对外暴露的 HTTP 端口（默认 18118）
CONSOLE_PORT=${CONSOLE_PORT}
# 算法服务统一 HTTP API 对外暴露端口，供业务后端调用 /api/v1/*（默认 18117）
API_PORT=${API_PORT}
# 是否启用测试控制台（true 开启 / false 关闭，改完重启 app 生效）
CONSOLE_ENABLED=true
# [可选] 测试控制台登录密码；留空表示内网免密直开
CONSOLE_ACCESS_PASSWORD=

# -------------------- 二、宿主机持久化目录（由运维自行规划路径） ----------------
# 数据根目录（PG 数据存在 \${DATA_DIR}/pgdata，测试台文件存在 \${DATA_DIR}/console）
DATA_DIR=${DATA_DIR}
# 各服务滚动排查日志目录（需对容器用户 UID 10001 可写）
LOG_DIR=${LOG_DIR}
# 数据库自动/手动备份存放目录（.sql.gz）
BACKUP_DIR=${BACKUP_DIR}

# -------------------- 三、统一接口鉴权（SOP / QA / AI风险解读共用） ------------
# 是否关闭接口鉴权（false 开启鉴权[推荐] / true 关闭鉴权）
AUTH_DISABLED=false
# 三模块统一的 Bearer Token，业务后端调用 SOP、QA、风险解读接口均共用此值
SERVICE_TOKEN=${SERVICE_TOKEN}

# -------------------- 四、HiAgent 工作流接入（默认已配置，换网关时再改） --------
# HiAgent 工作流代理网关地址
HIAGENT_BASE_URL=${HIAGENT_BASE_URL}
# HiAgent 工作流访问密钥
HIAGENT_API_KEY=${KEY_VALUE}
# HiAgent 调用方用户标识
HIAGENT_USER_ID=${HIAGENT_USER_ID}

# -------------------- 五、镜像版本与日志级别 ------------------------------------
# 应用镜像名称（一般无需修改）
APP_IMAGE=${APP_IMAGE}
# 应用镜像版本号（后续版本升级时改为新版本号即可）
APP_VERSION=${VERSION}
# 私有内置 PostgreSQL 镜像名称（不对外暴露端口，一般无需修改）
POSTGRES_IMAGE=${POSTGRES_IMAGE}
# 日志输出级别（默认 INFO；排查故障时可临时改为 DEBUG 并重启 app）
LOG_LEVEL=INFO

# -------------------- 六、私有内置数据库凭据（仅容器内网使用，首次建库后勿改） --
POSTGRES_DB=preflight
POSTGRES_USER=preflight
POSTGRES_PASSWORD=NH_Pg_Internal_2026

# -------------------- 七、[可选] 业务后端异步回调配置（联调测试期可留空） -------
# 业务后端接收 SOP/纪要结果的回调地址；留空时自动跳过推送进程且不报错
SOP_RESULT_URL=
# 回调接口鉴权 Token（不可与上方 SERVICE_TOKEN 相同）
SOP_RESULT_TOKEN=
# 若 SOP_RESULT_URL 为内网 HTTP 地址，需将同一地址填入此项放行
SOP_RESULT_ALLOW_HTTP_URLS=
EOF
  chmod 600 "${STAGE_DIR}/.env"

  if [[ "$KEY_VALUE" == "REPLACE_WITH_YOUR_HIAGENT_API_KEY" ]]; then
    echo "[WARN] 环境变量 HIAGENT_API_KEY 未设置，交付包内 .env 中仍为占位值，请部署前手动填写。"
  fi
else
  echo "[INFO] (--app-only) 增量升级包不生成 .env，升级时请直接沿用线上部署目录中的既有 .env。"
fi

echo "=== 5. 生成校验和并打包压缩 ==="
(cd "$STAGE_DIR" && sha256sum images/*.tar docker-compose.yaml config.prod.yaml deploy.sh > SHA256SUMS)
ARCHIVE="${OUT_DIR}/${BUNDLE_NAME}.tar.gz"
tar -C "$OUT_DIR" -czf "$ARCHIVE" "$BUNDLE_NAME"
rm -rf "$STAGE_DIR"

echo "[OK] 离线交付包构建完成: ${ARCHIVE} ($(du -h "$ARCHIVE" | awk '{print $1}'))"
