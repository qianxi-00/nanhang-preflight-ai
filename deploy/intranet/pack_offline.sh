#!/usr/bin/env bash
# 南航航前协作 AI 平台 — 离线交付包构建脚本（纯外接 OceanBase / MySQL 8.0 单应用镜像）
# 在有 Docker 的构建机（如 69 构建机）运行，仅构建并导出 nanhang-preflight-ai 应用镜像（不含任何数据库镜像）：
#   默认               首次交付包：app 镜像 + docker-compose.yaml + config.prod.yaml + deploy.sh + .env（外接 OB/MySQL 模板）+ 手册
#   --app-only         增量升级包：仅含 app 镜像 + 新版 docker-compose.yaml/config.prod.yaml/deploy.sh + 手册，绝不生成 .env 防止覆盖现网配置
#
# 产物形态：
#   默认               压缩并按 <=95 MiB 自动分卷（--split-size 95m；传 --split-size 0 可输出单 tar.gz）
#   --no-split / --dir-only
#                      直接输出未压缩、未分片、开箱即用的完整内网部署目录（含 images/*.tar、deploy.sh、.env、docs/、SHA256SUMS.txt、README.txt）
#
# 敏感密钥（HIAGENT_API_KEY）与数据库凭据仅通过外部环境变量/参数注入离线产物，绝不写入 Git 仓库。
#
# 用法示例：
#   export HIAGENT_API_KEY='<你的HiAgentKey>'
#   # 1) 输出未压缩未分片的开箱即用部署目录（推荐内网直拷）：
#   bash deploy/intranet/pack_offline.sh --no-split --version v2.0.0 --out /tmp/releases
#   # 2) 输出 <=95 MiB 分卷压缩包（兼容网盘/跳板机单文件 100MB 限制）：
#   bash deploy/intranet/pack_offline.sh --version v2.0.0 --out /tmp/releases
#   # 3) 输出增量升级包（不覆写现网 .env，附带新版 compose/config/deploy.sh）：
#   bash deploy/intranet/pack_offline.sh --app-only --no-split --version v2.0.0 --out /tmp/releases

set -euo pipefail
umask 077

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

APP_ONLY=0
NO_SPLIT=0
SPLIT_SIZE="95m"
VERSION="$(git -C "$REPO_ROOT" rev-parse --short HEAD 2>/dev/null || date +%Y%m%d)"
OUT_DIR="${REPO_ROOT}/.runtime/offline-bundles"
APP_IMAGE="nanhang-preflight-ai"
DATABASE_URL_OVERRIDE=""
API_PORT="18117"
CONSOLE_PORT="18118"
SERVICE_TOKEN="${SERVICE_TOKEN:-REPLACE_WITH_SERVICE_TOKEN}"
CONSOLE_ACCESS_PASSWORD="${CONSOLE_ACCESS_PASSWORD:-REPLACE_WITH_CONSOLE_PASSWORD}"
HIAGENT_BASE_URL="https://test-agent.csair.com/api/proxy/api/v1"
HIAGENT_USER_ID="nanhang-preflight-ai"
DATA_DIR="./data"
LOG_DIR="./logs"

usage() {
  cat <<'EOF'
用法: bash deploy/intranet/pack_offline.sh [参数]

模式与产物参数:
  --app-only                      增量升级模式（仅打 app 镜像 + 新版编排/配置/脚本，绝不生成 .env）
  --no-split, --dir-only          直接输出未压缩、未分片的开箱即用完整部署目录
  --split-size <大小|0>           压缩包分卷上限（默认 95m 以适配 100MB 传输限制；0 表示不拆卷输出单个 .tar.gz）

常用参数:
  --version <版本号>              应用镜像版本号（默认当前 git 短提交号，推荐 v2.0.0）
  --out <输出目录>                产物输出目录（默认 .runtime/offline-bundles）
  --app-image <镜像名>            应用镜像名（默认 nanhang-preflight-ai）
  --database-url <连接串>         预置 .env 中的外接 OceanBase / MySQL 8.0 DATABASE_URL（留空则写入安全占位符）
  --api-port <端口>               默认 API 端口（默认 18117）
  --console-port <端口>           默认控制台端口（默认 18118）
  --service-token <Token>         [已废弃，建议通过环境变量 SERVICE_TOKEN 注入] 统一鉴权 Token（默认占位 REPLACE_WITH_SERVICE_TOKEN）
  --hiagent-base-url <URL>        默认 HiAgent 网关地址
  --hiagent-user-id <ID>          默认 HiAgent 调用方标识
  --data-dir / --log-dir          预置 .env 中的默认宿主机目录路径
  -h, --help                      显示此帮助

环境变量（推荐用于敏感凭据注入，避免命令行参数暴露）:
  HIAGENT_API_KEY                 HiAgent 工作流访问密钥（未设置则写占位符）
  SERVICE_TOKEN                   三模块统一高熵随机 Bearer Token（未设置则写 REPLACE_WITH_SERVICE_TOKEN）
  CONSOLE_ACCESS_PASSWORD         测试控制台登录密码（未设置则写 REPLACE_WITH_CONSOLE_PASSWORD）
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --app-only)         APP_ONLY=1; shift ;;
    --no-split|--dir-only) NO_SPLIT=1; shift ;;
    --split-size)       [[ $# -ge 2 ]] || { echo "[ERROR] 参数 $1 缺少值" >&2; exit 1; }; SPLIT_SIZE="$2"; shift 2 ;;
    --version)          [[ $# -ge 2 ]] || { echo "[ERROR] 参数 $1 缺少值" >&2; exit 1; }; VERSION="$2"; shift 2 ;;
    --out)              [[ $# -ge 2 ]] || { echo "[ERROR] 参数 $1 缺少值" >&2; exit 1; }; OUT_DIR="$2"; shift 2 ;;
    --app-image)        [[ $# -ge 2 ]] || { echo "[ERROR] 参数 $1 缺少值" >&2; exit 1; }; APP_IMAGE="$2"; shift 2 ;;
    --database-url)     [[ $# -ge 2 ]] || { echo "[ERROR] 参数 $1 缺少值" >&2; exit 1; }; DATABASE_URL_OVERRIDE="$2"; shift 2 ;;
    --api-port)         [[ $# -ge 2 ]] || { echo "[ERROR] 参数 $1 缺少值" >&2; exit 1; }; API_PORT="$2"; shift 2 ;;
    --console-port)     [[ $# -ge 2 ]] || { echo "[ERROR] 参数 $1 缺少值" >&2; exit 1; }; CONSOLE_PORT="$2"; shift 2 ;;
    --service-token)
      [[ $# -ge 2 ]] || { echo "[ERROR] 参数 $1 缺少值" >&2; exit 1; }
      echo "[WARN] --service-token 参数已废弃（命令行可能暴露于进程列表），建议改用环境变量 SERVICE_TOKEN 注入。" >&2
      SERVICE_TOKEN="$2"; shift 2 ;;
    --hiagent-base-url) [[ $# -ge 2 ]] || { echo "[ERROR] 参数 $1 缺少值" >&2; exit 1; }; HIAGENT_BASE_URL="$2"; shift 2 ;;
    --hiagent-user-id)  [[ $# -ge 2 ]] || { echo "[ERROR] 参数 $1 缺少值" >&2; exit 1; }; HIAGENT_USER_ID="$2"; shift 2 ;;
    --data-dir)         [[ $# -ge 2 ]] || { echo "[ERROR] 参数 $1 缺少值" >&2; exit 1; }; DATA_DIR="$2"; shift 2 ;;
    --log-dir)          [[ $# -ge 2 ]] || { echo "[ERROR] 参数 $1 缺少值" >&2; exit 1; }; LOG_DIR="$2"; shift 2 ;;
    -h|--help)          usage; exit 0 ;;
    *)
      echo "[ERROR] 未知参数: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

if [[ -z "$VERSION" || "$VERSION" == "." || "$VERSION" == ".." || ! "$VERSION" =~ ^[A-Za-z0-9._-]+$ ]]; then
  echo "[ERROR] 非法 VERSION 值: ${VERSION}（仅允许 ^[A-Za-z0-9._-]+$）" >&2
  exit 1
fi
if [[ -z "$APP_IMAGE" || "$APP_IMAGE" == "." || "$APP_IMAGE" == ".." || ! "$APP_IMAGE" =~ ^[A-Za-z0-9._-]+$ ]]; then
  echo "[ERROR] 非法 APP_IMAGE 值: ${APP_IMAGE}（仅允许 ^[A-Za-z0-9._-]+$）" >&2
  exit 1
fi

reject_crlf() {
  local label="$1"
  local val="${2:-}"
  if [[ "$val" == *$'\n'* || "$val" == *$'\r'* ]]; then
    echo "[ERROR] ${label} 包含非法换行符（CR/LF），拒绝写入 .env。" >&2
    exit 1
  fi
}

reject_crlf "DATABASE_URL" "$DATABASE_URL_OVERRIDE"
reject_crlf "API_PORT" "$API_PORT"
reject_crlf "CONSOLE_PORT" "$CONSOLE_PORT"
reject_crlf "SERVICE_TOKEN" "$SERVICE_TOKEN"
reject_crlf "CONSOLE_ACCESS_PASSWORD" "$CONSOLE_ACCESS_PASSWORD"
reject_crlf "HIAGENT_BASE_URL" "$HIAGENT_BASE_URL"
reject_crlf "HIAGENT_USER_ID" "$HIAGENT_USER_ID"
reject_crlf "HIAGENT_API_KEY" "${HIAGENT_API_KEY:-}"
reject_crlf "DATA_DIR" "$DATA_DIR"
reject_crlf "LOG_DIR" "$LOG_DIR"

mkdir -p "$OUT_DIR"

dotenv_quote() {
  local val="${1:-}"
  if [[ "$val" == *$'\n'* || "$val" == *$'\r'* ]]; then
    echo "[ERROR] .env 凭据值包含非法换行符（CR/LF）。" >&2
    return 1
  fi
  if [[ "$val" == *"'"* ]]; then
    echo "[ERROR] .env 凭据值不支持包含单引号（'），与 Docker Compose / deploy.sh 解析规则不兼容，请更换或 URL 编码。" >&2
    return 1
  fi
  printf "'%s'" "$val"
}

finalize_bundle_output() {
  local stage_dir="$1"
  local bundle_name="$2"

  if [[ "$NO_SPLIT" -eq 1 ]]; then
    echo "[OK] 开箱即用离线部署目录构建完成（未压缩、未分片）: ${stage_dir} ($(du -sh "$stage_dir" | awk '{print $1}'))"
    return 0
  fi

  local archive="${OUT_DIR}/${bundle_name}.tar.gz"
  rm -f "$archive" "${archive}".part* "${archive}.parts.SHA256SUMS"
  tar -C "$OUT_DIR" -czf "$archive" "$bundle_name"
  rm -rf "$stage_dir"

  if [[ -z "$SPLIT_SIZE" || "$SPLIT_SIZE" == "0" || "$SPLIT_SIZE" == "none" ]]; then
    echo "[OK] 离线交付包构建完成: ${archive} ($(du -h "$archive" | awk '{print $1}'))"
    return 0
  fi

  echo "=== 按 ${SPLIT_SIZE} 分卷切片（适配 <=95 MiB 传输限制） ==="
  split -b "$SPLIT_SIZE" -d -a 2 "$archive" "${archive}.part"
  (
    cd "$OUT_DIR"
    sha256sum "${bundle_name}.tar.gz" "${bundle_name}.tar.gz".part* > "${bundle_name}.tar.gz.parts.SHA256SUMS"
  )
  rm -f "$archive"
  local part_count
  part_count="$(ls -1 "${archive}".part* | wc -l | tr -d '[:space:]')"
  echo "[OK] 分卷离线交付包构建完成（共 ${part_count} 卷，单卷上限 ${SPLIT_SIZE}）: ${OUT_DIR}/${bundle_name}.tar.gz.part*"
  echo "     目标机合并还原命令: cat ${bundle_name}.tar.gz.part* > ${bundle_name}.tar.gz && tar -xzf ${bundle_name}.tar.gz"
}

if [[ "$APP_ONLY" -eq 1 ]]; then
  BUNDLE_NAME="nanhang-preflight-ai-${VERSION}-upgrade-offline"
else
  BUNDLE_NAME="nanhang-preflight-ai-${VERSION}-offline"
fi

STAGE_DIR="${OUT_DIR}/${BUNDLE_NAME}"
rm -rf "$STAGE_DIR"
mkdir -p "${STAGE_DIR}/images" "${STAGE_DIR}/docs" "${STAGE_DIR}/sql"

echo "=== 1. 构建一体化应用镜像 ${APP_IMAGE}:${VERSION} ==="
docker build -t "${APP_IMAGE}:${VERSION}" -f "${REPO_ROOT}/Dockerfile" "$REPO_ROOT"

echo "=== 2. 导出离线应用镜像（仅含 ${APP_IMAGE}，不含任何数据库镜像） ==="
APP_TAR="${STAGE_DIR}/images/${APP_IMAGE}-${VERSION}.tar"
docker save -o "$APP_TAR" "${APP_IMAGE}:${VERSION}"

echo "=== 3. 拷贝编排、默认配置、运维脚本与部署文档 ==="
cp "${SCRIPT_DIR}/docker-compose.yaml" "${STAGE_DIR}/docker-compose.yaml"
cp "${SCRIPT_DIR}/config.prod.yaml" "${STAGE_DIR}/config.prod.yaml"
cp "${SCRIPT_DIR}/.env.example" "${STAGE_DIR}/.env.example"
cp "${SCRIPT_DIR}/deploy.sh" "${STAGE_DIR}/deploy.sh"
chmod 0644 "${STAGE_DIR}/docker-compose.yaml" "${STAGE_DIR}/config.prod.yaml" "${STAGE_DIR}/.env.example"
chmod 0755 "${STAGE_DIR}/deploy.sh"
cp "${SCRIPT_DIR}/sql/drop_legacy_21_tables.sql" "${STAGE_DIR}/sql/drop_legacy_21_tables.sql"
chmod 0644 "${STAGE_DIR}/sql/drop_legacy_21_tables.sql"
if [[ -f "${REPO_ROOT}/docs/deployment/intranet-production-deploy.md" ]]; then
  cp "${REPO_ROOT}/docs/deployment/intranet-production-deploy.md" "${STAGE_DIR}/docs/intranet-production-deploy.md"
  cp "${REPO_ROOT}/docs/deployment/intranet-production-deploy.md" "${STAGE_DIR}/DEPLOY_README.md"
  chmod 0644 "${STAGE_DIR}/docs/intranet-production-deploy.md" "${STAGE_DIR}/DEPLOY_README.md"
fi
if [[ -f "${REPO_ROOT}/docs/生产HiAgentDSL/南航航前协作.yaml" ]]; then
  cp "${REPO_ROOT}/docs/生产HiAgentDSL/南航航前协作.yaml" "${STAGE_DIR}/docs/南航航前协作.yaml"
  chmod 0644 "${STAGE_DIR}/docs/南航航前协作.yaml"
fi
if [[ -f "${REPO_ROOT}/docs/生产HiAgentDSL/生产导入与测试用例指南.md" ]]; then
  cp "${REPO_ROOT}/docs/生产HiAgentDSL/生产导入与测试用例指南.md" "${STAGE_DIR}/docs/生产导入与测试用例指南.md"
  chmod 0644 "${STAGE_DIR}/docs/生产导入与测试用例指南.md"
fi

if [[ "$APP_ONLY" -eq 0 ]]; then
  # 首次交付包生成带完整中文注释的 .env（仅留在离线产物中，不进 Git；全程 umask 077 且强制 chmod 600）
  # --app-only 增量升级包故意不打包 .env，避免运维解压或同步时误覆盖线上已有 .env
  KEY_VALUE="${HIAGENT_API_KEY:-REPLACE_WITH_YOUR_HIAGENT_API_KEY}"
  DEFAULT_DATABASE_URL="${DATABASE_URL_OVERRIDE:-mysql+pymysql://preflight:REPLACE_WITH_DB_PASSWORD@10.x.x.x:2881/preflight?charset=utf8mb4}"
  QUOTED_DATABASE_URL="$(dotenv_quote "$DEFAULT_DATABASE_URL")"
  QUOTED_SERVICE_TOKEN="$(dotenv_quote "$SERVICE_TOKEN")"
  QUOTED_CONSOLE_ACCESS_PASSWORD="$(dotenv_quote "$CONSOLE_ACCESS_PASSWORD")"
  QUOTED_HIAGENT_API_KEY="$(dotenv_quote "$KEY_VALUE")"

  cat > "${STAGE_DIR}/.env" <<EOF
# =============================================================================
# 南航航前协作 AI 平台 — 内网生产环境配置文件（纯外接 OceanBase / MySQL 8.0）
# 说明：部署前请核对【一、外接数据库】、【二、对外端口】、【三、持久化目录】与【五、HiAgent 密钥】。
# =============================================================================

# -------------------- 一、外接数据库配置（核心必填：OceanBase / MySQL 8.0） ----
# 统一使用 mysql+pymysql:// 且带 charset=utf8mb4（本交付包仅运行单 app 容器，不含内置数据库）：
#   - 若 OceanBase 用户名含租户/集群标识（user@tenant#cluster），@ 写 %40，# 写 %23；
#   - 密码含特殊字符（如 $ -> %24）须做 URL 编码并用单引号包裹整行防止 Shell 展开。
# 示例 1（OceanBase OBProxy 2881 带租户/集群）：
#   DATABASE_URL='mysql+pymysql://user%40tenant%23cluster:YOUR_PASSWORD@10.x.x.x:2881/preflight?charset=utf8mb4'
# 示例 2（OceanBase OBProxy 2881 直连用户名）：
#   DATABASE_URL='mysql+pymysql://preflight:YOUR_PASSWORD@10.x.x.x:2881/preflight?charset=utf8mb4'
# 示例 3（外接标准 MySQL 8.0，3306 端口）：
#   DATABASE_URL='mysql+pymysql://preflight:YOUR_PASSWORD@10.x.x.x:3306/preflight?charset=utf8mb4'
DATABASE_URL=${QUOTED_DATABASE_URL}

# -------------------- 二、对外暴露端口（按内网规范自由修改） --------------------
# 测试控制台 Web 页面对外暴露的 HTTP 端口（默认 18118）
CONSOLE_PORT=${CONSOLE_PORT}
# 算法服务统一 HTTP API 对外暴露端口，供业务后端调用 /api/v1/*（默认 18117）
API_PORT=${API_PORT}
# 是否启用测试控制台（true 开启 / false 关闭，改完执行 bash deploy.sh --no-mkdir restart 生效）
CONSOLE_ENABLED=true
# 测试控制台登录密码（CONSOLE_ENABLED=true 且未开启 CONSOLE_ALLOW_ANONYMOUS=true 时必填高强度密码）
CONSOLE_ACCESS_PASSWORD=${QUOTED_CONSOLE_ACCESS_PASSWORD}
# [可选] 测试控制台安全开关（默认严禁匿名访问与任意自定义目标 SSRF；仅按需取消注释）
# CONSOLE_ALLOW_ANONYMOUS=false
# CONSOLE_ALLOWED_TARGET_ORIGINS=
# CONSOLE_CALLBACK_SECRET=

# -------------------- 三、宿主机持久化目录（由运维自行规划路径） ----------------
# 应用数据根目录（仅使用 \${DATA_DIR}/console，不含本地数据库目录）
DATA_DIR=${DATA_DIR}
# 各服务滚动排查日志目录（需对容器用户 UID 10001 可写）
LOG_DIR=${LOG_DIR}

# -------------------- 四、统一接口鉴权（SOP / QA / AI风险解读共用） ------------
# 是否关闭接口鉴权（false 开启鉴权[推荐] / true 关闭鉴权）
AUTH_DISABLED=false
# 三模块统一的 Bearer Token，业务后端调用 SOP、QA、风险解读接口均共用此值
SERVICE_TOKEN=${QUOTED_SERVICE_TOKEN}

# -------------------- 五、HiAgent 工作流接入（默认已配置，换网关时再改） --------
# HiAgent 工作流代理网关地址
HIAGENT_BASE_URL=${HIAGENT_BASE_URL}
# HiAgent 工作流访问密钥
HIAGENT_API_KEY=${QUOTED_HIAGENT_API_KEY}
# HiAgent 调用方用户标识
HIAGENT_USER_ID=${HIAGENT_USER_ID}
# [可选] HiAgent 自签证书 CA / 同步优先能力 / 按能力拆分 API Key（默认无需修改）
# HIAGENT_CA_FILE=/var/lib/test-console/certs/ca.pem
# HIAGENT_TRANSPORT_MODE=async
# HIAGENT_PREFER_SYNC_CAPABILITIES='["risk_interpretation","minutes_route","qa"]'
# HIAGENT_SOP_REVIEW_API_KEY=
# HIAGENT_SOP_FINAL_REVIEW_API_KEY=
# HIAGENT_MINUTES_ROUTE_API_KEY=
# HIAGENT_MINUTES_COMPOSE_API_KEY=
# HIAGENT_QA_API_KEY=
# HIAGENT_RISK_INTERPRETATION_API_KEY=

# -------------------- 六、镜像版本与日志级别 ------------------------------------
# 应用镜像名称（一般无需修改）
APP_IMAGE=${APP_IMAGE}
# 应用镜像版本号（后续版本升级时改为新版本号即可）
APP_VERSION=${VERSION}
# 日志输出级别（默认 INFO；排查故障时可临时改为 DEBUG 并执行 bash deploy.sh --no-mkdir restart）
LOG_LEVEL=INFO
# [可选] 应用容器内存与进程数上限（默认 4g / 512，按宿主机规格与并发度调整）
# APP_MEM_LIMIT=4g
# APP_PIDS_LIMIT=512

# -------------------- 七、业务后端异步回调与文件白名单配置（接入真实后端必填） ----
# 说明：
#   - 下列 7 项留空时：SOP 回调进程自动跳过，QA 自动回退至同容器测试台（http://127.0.0.1:18118）可单机验活；
#   - 对接生产业务后端时：填好下方地址与后端分配的回调 Token 后，执行 bash deploy.sh --no-mkdir restart 立即生效。
#
# 1) SOP 审查 / 会议纪要异步结果回调（填业务后端完整接口 URL）
#    示例：SOP_RESULT_URL=http://10.x.x.x:8088/api/v1/sop-provider/task-results
SOP_RESULT_URL=
# SOP 回调接口鉴权 Bearer Token（安全硬校验：不可与上方 SERVICE_TOKEN 相同）
SOP_RESULT_TOKEN=
# 若 SOP_RESULT_URL 为内网明文 HTTP 地址，必须将同一完整 URL 填入此项放行（HTTPS 可留空）
#    示例：SOP_RESULT_ALLOW_HTTP_URLS=http://10.x.x.x:8088/api/v1/sop-provider/task-results
SOP_RESULT_ALLOW_HTTP_URLS=
# [非必填] 仅当 SOP_RESULT_URL 为自签 HTTPS 时填写 CA 容器内路径；或自定义视为成功的 HTTP 状态码（默认 2xx）
# SOP_RESULT_CA_FILE=/var/lib/test-console/certs/ca.pem
# SOP_RESULT_SUCCESS_CODES=200,201,202,204,409
#
# 2) 智能问答（QA）文档解析状态回调与原件下载白名单
#    - QA_PROVIDER_BASE_URL 仅填「协议://IP:端口」，不要带路径（算法自动拼接 /api/v1/qa-provider/document-status，期望返回 HTTP 204）
#    - 示例：QA_PROVIDER_BASE_URL=http://10.x.x.x:8088
QA_PROVIDER_BASE_URL=
# QA 状态回调接口鉴权 Bearer Token（业务后端提供，通常与 SOP_RESULT_TOKEN 一致）
QA_PROVIDER_TOKEN=
# 允许算法下载知识文档原件的源白名单（多个用英文逗号分隔；算法仅向第 1 个源发送 QA_FILE_TOKEN）
#    - 生产接入业务后端且保留本机测试台上传功能时，务必把业务后端放第 1 位：
#      示例：QA_FILE_ORIGIN=http://10.x.x.x:8088,http://127.0.0.1:18118
QA_FILE_ORIGIN=
# 算法下载业务后端知识文档原件时携带的 Bearer Token（通常与 QA_PROVIDER_TOKEN 一致）
QA_FILE_TOKEN=
# [非必填] 仅当 QA 回调/原件服务使用自签 HTTPS 时填写 CA 容器内路径；或单独为本机测试台文件端点设 Token
# QA_PROVIDER_CA_FILE=/var/lib/test-console/certs/ca.pem
# CONSOLE_FILE_TOKEN=

# -------------------- 八、【可选】内网向量模型（Embedding）与重排序模型（Rerank）热接入 ----
# 说明：
#   1. 默认全部注释关闭，智能问答走 OceanBase / MySQL 原生倒排索引（BM25 纯关键词检索，无外部向量库依赖）。
#   2. 未来接入内网向量/重排模型时【无需外部向量库、零代码改动】：取消下方对应项注释并填好后重启 app
#      （bash deploy.sh --no-mkdir restart）即自动启用混合检索；OceanBase / MySQL 以紧凑 MEDIUMBLOB
#      存储向量，且 qa-worker 空闲时会自动在后台为存量历史文档补算向量。
#   3. 若内网模型接口使用自签 HTTPS 证书，请将 CA 文件放到 \${DATA_DIR}/console/certs/ca.pem 并填写容器内路径。
# --- 向量模型（Embedding，OpenAI /v1/embeddings 兼容接口）---
# QA_EMBEDDING_BASE_URL=http://10.x.x.x:8000/v1
# QA_EMBEDDING_NAME=bge-m3
# QA_EMBEDDING_API_KEY=
# 可选截断维度：多数模型按原生维度自动工作，保持注释即可（切勿取消注释后留空值；仅需显式指定维度时填正整数）
# QA_EMBEDDING_DIMENSIONS=1024
# QA_EMBEDDING_TIMEOUT_SECONDS=15
# QA_EMBEDDING_RETRIES=3
# QA_EMBEDDING_CA_FILE=/var/lib/test-console/certs/ca.pem
# QA_EMBEDDING_QUERY_INSTRUCTION=
# --- 重排序模型（Rerank，/v1/rerank 兼容接口；留空则自动走 RRF 融合排序）---
# QA_RERANK_BASE_URL=http://10.x.x.x:8001/v1
# QA_RERANK_NAME=bge-reranker-v2-m3
# QA_RERANK_API_KEY=
# QA_RERANK_TIMEOUT_SECONDS=10
# QA_RERANK_RETRIES=3
# QA_RERANK_CA_FILE=/var/lib/test-console/certs/ca.pem
# QA_RERANK_INSTRUCTION=

# -------------------- 九、【可选】知识库切片粒度、上下文预算与重试次数调优 ---------
# 说明：
#   - 知识库默认单切片上限 600 字、重叠 80 字；HiAgent LLM 节点单次调优为 Retries: 0 + MaxTokens: 16384。
#   - V07_MODEL_CONTEXT_TOKENS=112000 为 UTF-8 输入字节保守预算（约 28K-35K tokens）；
#     若内网实际模型总上下文窗口为 32K tokens，可按现场实测调为 60000-80000，系统自动滑窗拆批不溢出。
# QA_CHUNK_MAX_CHARS=600
# QA_CHUNK_OVERLAP_CHARS=80
# V07_MODEL_CONTEXT_TOKENS=112000
# V07_MODEL_OUTPUT_TOKENS=16384
# V07_MODEL_RETRIES=3
# QA_MODEL_RETRIES=3
# RISK_INTERPRETATION_MODEL_RETRIES=3
# RISK_INTERPRETATION_VALIDATION_RETRIES=3

# -------------------- 十、【可选】测试控制台扩展配置（标杆预设 / 离线 ASR） --------
# 1) 外部 SOP 标杆预设文件（优先级：外置 JSON > 数据目录置顶标杆 > 内置脱敏预设）
# 需填写容器内路径（如将文件放入宿主机 \${DATA_DIR}/console/sop-presets.json，则填 /var/lib/test-console/sop-presets.json）
# CONSOLE_SOP_PRESETS_FILE=/var/lib/test-console/sop-presets.json
# 2) [非必填] 测试台音频上传直连离线 ASR 服务（仅研发/测试联调用，生产无 ASR 服务保持注释留空即可）
# CONSOLE_ASR_BASE_URL=http://10.x.x.x:18080
# CONSOLE_ASR_HOTWORD_ID=
EOF
  chmod 600 "${STAGE_DIR}/.env"

  if [[ "$KEY_VALUE" == "REPLACE_WITH_YOUR_HIAGENT_API_KEY" ]]; then
    echo "[WARN] 环境变量 HIAGENT_API_KEY 未设置，交付包内 .env 中仍为占位值，请部署前手动填写。"
  fi
  if [[ "$SERVICE_TOKEN" == "REPLACE_WITH_SERVICE_TOKEN" ]]; then
    echo "[WARN] 环境变量 SERVICE_TOKEN 未设置，交付包内 .env 中仍为占位值，请部署前替换为高熵随机 Token。"
  fi
  if [[ "$CONSOLE_ACCESS_PASSWORD" == "REPLACE_WITH_CONSOLE_PASSWORD" ]]; then
    echo "[WARN] 环境变量 CONSOLE_ACCESS_PASSWORD 未设置，交付包内 .env 中仍为占位值，请部署前替换为高强度密码。"
  fi
  if [[ "$DEFAULT_DATABASE_URL" == *"REPLACE_WITH_DB_PASSWORD"* ]]; then
    echo "[WARN] 未通过 --database-url 指定外接数据库连接串，交付包内 .env 的 DATABASE_URL 仍为占位值，请部署前手动填写。"
  fi
else
  echo "[INFO] (--app-only) 增量升级包不生成 .env，升级时请直接沿用线上部署目录中的既有 .env。"
fi

cat > "${STAGE_DIR}/README.txt" <<EOF
南航航前协作 AI 平台 — 内网生产离线交付包（${VERSION}，纯外接 OceanBase / MySQL 8.0）
========================================================================

1. 校验文件完整性：
   sha256sum -c SHA256SUMS.txt

2. 核对并补齐 .env（必看）：
   - 必须替换为高熵随机 SERVICE_TOKEN 与高强度 CONSOLE_ACCESS_PASSWORD（开启控制台时必填），并核对 DATABASE_URL 与 HIAGENT_API_KEY；
   - 业务后端异步回调（SOP_RESULT_* / QA_PROVIDER_* / QA_FILE_*）已展开留空，请按第 3.3 节填入生产业务后端地址与 Token。

3. 【从 v2.0.2 升级必做】清理 21 张不规范旧算法表（不碰任何业务 icc_* 表）：
   # 先停旧容器：bash deploy.sh --no-mkdir down（严禁加 -v）
   # 再在生产库（如 ccpwicc）执行本目录 sql/drop_legacy_21_tables.sql（完整 SQL 亦附于 DEPLOY_README.md 第 5.3.2 节）
   # 启动 ${VERSION} 后将自动幂等建齐 21 张 icc_ai_* 规范表，随后请重新同步生产知识手册与 FAQ。

4. 全新部署 / 启动（单 app 容器，外接内网 OceanBase OBProxy 或外部 MySQL 8.0）：
   mkdir -p data/console logs && chown -hR 10001:10001 data/console logs
   bash deploy.sh --no-mkdir check
   bash deploy.sh --no-mkdir load ./images
   bash deploy.sh --no-mkdir up

5. 旧版本平滑升级（严格保留现网 .env，不覆盖 HiAgent 与数据库配置）：
   # 在既有部署目录执行（加 --sync-config 可自动备份并更新 docker-compose.yaml / config.prod.yaml）：
   bash deploy.sh --no-mkdir upgrade --sync-config /path/to/${BUNDLE_NAME} ${VERSION}

6. 修改 .env 或 config.prod.yaml 后正确生效方式：
   # 切勿用 docker restart（不会重读 .env，且 vi 改 config.prod.yaml 换 inode 后容器内不可见）
   bash deploy.sh --no-mkdir restart

7. 完整运维手册（含 21 表删表 SQL、双向回调详解、OceanBase 转义、旧 PG 清理与上线验收清单）：
   见本目录 DEPLOY_README.md（或 docs/intranet-production-deploy.md）
EOF

chmod 0644 "${STAGE_DIR}/README.txt"

echo "=== 4. 生成校验和并输出产物 ==="
(
  cd "$STAGE_DIR"
  hash_files=(images/*.tar docker-compose.yaml config.prod.yaml .env.example deploy.sh sql/drop_legacy_21_tables.sql README.txt)
  [[ -f DEPLOY_README.md ]] && hash_files+=(DEPLOY_README.md)
  while IFS= read -r docf; do
    hash_files+=("${docf#./}")
  done < <(find ./docs -maxdepth 2 -type f | LC_ALL=C sort)
  sha256sum "${hash_files[@]}" > SHA256SUMS.txt
  chmod 0644 SHA256SUMS.txt
)
finalize_bundle_output "$STAGE_DIR" "$BUNDLE_NAME"
