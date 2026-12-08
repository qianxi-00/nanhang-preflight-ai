#!/usr/bin/env bash
# 南航航前协作 AI 平台 — 离线交付包构建脚本（v2.0.0 默认内嵌 MySQL 8.0.39）
# 在有 Docker 的构建机（如 69 构建机）运行，支持 4 种打包模式与 2 种产物形态：
#   --mode full        （默认）完整交付包：app 镜像 + mysql:8.0.39 镜像 + 双模式编排 + deploy.sh + .env（默认 DB_MODE=embedded）+ 手册
#   --mode core        精简核心包：仅含 app 镜像 + 双模式编排 + deploy.sh + .env（外接 OceanBase/MySQL 场景）+ 手册
#   --mode mysql-addon 可选 MySQL 附加包：仅含 mysql:8.0.39 离线镜像 + SHA256SUMS.txt + 导入说明
#   --app-only         增量升级包：仅含 app 镜像 + 新版 docker-compose.yaml/config.prod.yaml/deploy.sh + 手册，绝不生成 .env 防止覆盖现网配置
#
# 产物形态：
#   默认               压缩并按 <=95 MiB 自动分卷（--split-size 95m；传 --split-size 0 可输出单 tar.gz）
#   --no-split / --dir-only
#                      直接输出未压缩、未分片、开箱即用的完整内网部署目录（含 images/*.tar、deploy.sh、.env、docs/、SHA256SUMS.txt、README.txt）
#
# 敏感密钥（HIAGENT_API_KEY）仅通过环境变量注入离线产物，绝不写入 Git 仓库或命令行历史。
#
# 用法示例：
#   export HIAGENT_API_KEY='<你的HiAgentKey>'
#   # 1) 输出未压缩未分片的开箱即用完整目录（推荐内网直拷）：
#   bash deploy/intranet/pack_offline.sh --no-split --version v2.0.0 --out /tmp/releases
#   # 2) 输出 <=95 MiB 分卷压缩包（兼容网盘/跳板机单文件 100MB 限制）：
#   bash deploy/intranet/pack_offline.sh --mode full --version v2.0.0 --out /tmp/releases
#   # 3) 输出增量升级包（不覆写现网 .env，附带新版 compose/config/deploy.sh）：
#   bash deploy/intranet/pack_offline.sh --app-only --no-split --version v2.0.0 --out /tmp/releases

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

MODE="full"
MODE_EXPLICIT=0
APP_ONLY=0
NO_SPLIT=0
SPLIT_SIZE="95m"
VERSION="$(git -C "$REPO_ROOT" rev-parse --short HEAD 2>/dev/null || date +%Y%m%d)"
OUT_DIR="${REPO_ROOT}/.runtime/offline-bundles"
APP_IMAGE="nanhang-preflight-ai"
MYSQL_IMAGE="mysql:8.0.39"
DB_MODE_OVERRIDE=""
DATABASE_URL_OVERRIDE=""
API_PORT="18117"
CONSOLE_PORT="18118"
SERVICE_TOKEN="NH-Preflight-AI-2026"
HIAGENT_BASE_URL="https://test-agent.csair.com/api/proxy/api/v1"
HIAGENT_USER_ID="nanhang-preflight-ai"
DATA_DIR="./data"
LOG_DIR="./logs"
BACKUP_DIR="./backups"

usage() {
  cat <<'EOF'
用法: bash deploy/intranet/pack_offline.sh [参数]

模式与产物参数:
  --mode <full|core|mysql-addon>  打包模式（默认: full，含内置 MySQL 8.0.39 且 DB_MODE=embedded）
  --app-only                      增量升级模式（仅打 app 镜像 + 新版编排/配置/脚本，绝不生成 .env）
  --no-split, --dir-only          直接输出未压缩、未分片的开箱即用完整部署目录
  --split-size <大小|0>           压缩包分卷上限（默认 95m 以适配 100MB 传输限制；0 表示不拆卷输出单个 .tar.gz）

常用参数:
  --version <版本号>              应用镜像版本号（默认当前 git 短提交号，推荐 v2.0.0）
  --out <输出目录>                产物输出目录（默认 .runtime/offline-bundles）
  --app-image <镜像名>            应用镜像名（默认 nanhang-preflight-ai）
  --mysql-image <镜像:标签>       内置 MySQL 镜像（默认 mysql:8.0.39）
  --db-mode <embedded|external>   覆盖预置 .env 中的 DB_MODE（默认 full=embedded, core=external）
  --database-url <连接串>         覆盖预置 .env 中的 DATABASE_URL
  --api-port <端口>               默认 API 端口（默认 18117）
  --console-port <端口>           默认控制台端口（默认 18118）
  --service-token <Token>         默认统一鉴权 Token（默认 NH-Preflight-AI-2026）
  --hiagent-base-url <URL>        默认 HiAgent 网关地址
  --hiagent-user-id <ID>          默认 HiAgent 调用方标识
  --data-dir / --log-dir / --backup-dir  预置 .env 中的默认目录路径
  -h, --help                      显示此帮助
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --mode)             MODE="$2"; MODE_EXPLICIT=1; shift 2 ;;
    --app-only)         APP_ONLY=1; shift ;;
    --no-split|--dir-only) NO_SPLIT=1; shift ;;
    --split-size)       SPLIT_SIZE="$2"; shift 2 ;;
    --version)          VERSION="$2"; shift 2 ;;
    --out)              OUT_DIR="$2"; shift 2 ;;
    --app-image)        APP_IMAGE="$2"; shift 2 ;;
    --mysql-image)      MYSQL_IMAGE="$2"; shift 2 ;;
    --db-mode)          DB_MODE_OVERRIDE="$2"; shift 2 ;;
    --database-url)     DATABASE_URL_OVERRIDE="$2"; shift 2 ;;
    --api-port)         API_PORT="$2"; shift 2 ;;
    --console-port)     CONSOLE_PORT="$2"; shift 2 ;;
    --service-token)    SERVICE_TOKEN="$2"; shift 2 ;;
    --hiagent-base-url) HIAGENT_BASE_URL="$2"; shift 2 ;;
    --hiagent-user-id)  HIAGENT_USER_ID="$2"; shift 2 ;;
    --data-dir)         DATA_DIR="$2"; shift 2 ;;
    --log-dir)          LOG_DIR="$2"; shift 2 ;;
    --backup-dir)       BACKUP_DIR="$2"; shift 2 ;;
    -h|--help)          usage; exit 0 ;;
    *)
      echo "[ERROR] 未知参数: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

case "$MODE" in
  core|mysql-addon|full) ;;
  *)
    echo "[ERROR] 无效的 --mode='${MODE}'，仅支持 full | core | mysql-addon。" >&2
    exit 1
    ;;
esac

if [[ "$APP_ONLY" -eq 1 && "$MODE_EXPLICIT" -eq 1 && "$MODE" != "core" ]]; then
  echo "[ERROR] --app-only 不能与 --mode ${MODE} 同时使用。" >&2
  exit 1
fi

MYSQL_TAG="${MYSQL_IMAGE##*:}"
if [[ "$MYSQL_TAG" == "$MYSQL_IMAGE" || -z "$MYSQL_TAG" ]]; then
  MYSQL_TAG="latest"
fi
MYSQL_TAG="$(printf '%s' "$MYSQL_TAG" | tr -c 'A-Za-z0-9._-' '-')"
MYSQL_TAR_NAME="mysql-${MYSQL_TAG}.tar"

mkdir -p "$OUT_DIR"

dotenv_quote() {
  local val="${1:-}"
  printf "'%s'" "${val//\'/\'\\\'\'}"
}

export_mysql_image() {
  local dest_tar="$1"
  echo "=== 导出私有内置 MySQL 镜像 (${MYSQL_IMAGE}) -> $(basename "$dest_tar") ==="
  if ! docker image inspect "$MYSQL_IMAGE" >/dev/null 2>&1; then
    docker pull "$MYSQL_IMAGE"
  fi
  docker save -o "$dest_tar" "$MYSQL_IMAGE"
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

if [[ "$MODE" == "mysql-addon" ]]; then
  BUNDLE_NAME="nanhang-preflight-ai-mysql-addon-${MYSQL_TAG}"
  STAGE_DIR="${OUT_DIR}/${BUNDLE_NAME}"
  rm -rf "$STAGE_DIR"
  mkdir -p "${STAGE_DIR}/images"

  export_mysql_image "${STAGE_DIR}/images/${MYSQL_TAR_NAME}"

  cat > "${STAGE_DIR}/MYSQL_ADDON_README.txt" <<EOF
南航航前协作 AI 平台 — 可选内置 MySQL 8.0 离线镜像附加包（${MYSQL_IMAGE}）
========================================================================

适用场景：
  仅当使用 --mode core 精简核心包交付，且内网环境【未提供外部 OceanBase / MySQL 8.0】、
  需要启用平台自带的私有内置 MySQL 容器（DB_MODE=embedded）时，才需要导入本附加包。
  （v2.0.0 默认 --mode full 完整包已直接内置该镜像，无需再单独导入本附加包。）

使用步骤：
  1. 校验离线镜像完整性：
     sha256sum -c SHA256SUMS.txt

  2. 导入离线 MySQL 镜像（二选一）：
     方式 A（推荐）：直接导入到宿主机 Docker：
       docker load -i images/${MYSQL_TAR_NAME}
     方式 B：将 images/${MYSQL_TAR_NAME} 拷入交付包的 images/ 目录，由 deploy.sh up 自动导入。

  3. 确认 .env 中配置为内置 MySQL 模式：
     - DB_MODE=embedded
     - DATABASE_URL=mysql+pymysql://preflight:NH_Mysql_Internal_2026@mysql:3306/preflight?charset=utf8mb4
     - MYSQL_IMAGE=${MYSQL_IMAGE}

  4. 预先创建宿主机 MySQL 数据目录（切勿对其执行 chown 10001）：
     mkdir -p <DATA_DIR>/mysql

  5. 启动双容器并等待健康检查：
     bash deploy.sh --no-mkdir check
     bash deploy.sh --no-mkdir up
EOF

  echo "=== 生成校验和 ==="
  (cd "$STAGE_DIR" && sha256sum "images/${MYSQL_TAR_NAME}" MYSQL_ADDON_README.txt > SHA256SUMS.txt)
  finalize_bundle_output "$STAGE_DIR" "$BUNDLE_NAME"
  exit 0
fi

# 以下处理 full / core / --app-only 三种包含应用镜像的模式
if [[ "$APP_ONLY" -eq 1 ]]; then
  BUNDLE_NAME="nanhang-preflight-ai-${VERSION}-offline"
elif [[ "$MODE" == "full" ]]; then
  BUNDLE_NAME="nanhang-preflight-ai-${VERSION}-full-offline"
else
  BUNDLE_NAME="nanhang-preflight-ai-${VERSION}-core-offline"
fi

STAGE_DIR="${OUT_DIR}/${BUNDLE_NAME}"
rm -rf "$STAGE_DIR"
mkdir -p "${STAGE_DIR}/images" "${STAGE_DIR}/docs"

echo "=== 1. 构建一体化应用镜像 ${APP_IMAGE}:${VERSION} ==="
docker build -t "${APP_IMAGE}:${VERSION}" -f "${REPO_ROOT}/Dockerfile" "$REPO_ROOT"

echo "=== 2. 导出离线应用镜像 ==="
APP_TAR="${STAGE_DIR}/images/${APP_IMAGE}-${VERSION}.tar"
docker save -o "$APP_TAR" "${APP_IMAGE}:${VERSION}"

if [[ "$APP_ONLY" -eq 0 && "$MODE" == "full" ]]; then
  echo "=== 3. (--mode full) 附带导出私有内置 MySQL 镜像 (${MYSQL_IMAGE}) ==="
  export_mysql_image "${STAGE_DIR}/images/${MYSQL_TAR_NAME}"
elif [[ "$APP_ONLY" -eq 1 ]]; then
  echo "=== 3. (--app-only) 增量升级模式，仅包含应用镜像与新版编排/配置/脚本（不生成 .env） ==="
else
  echo "=== 3. (--mode core) 核心包不含 MySQL 镜像（外接 OceanBase/MySQL 开箱即用；内置模式请用默认 --mode full 或另导 mysql-addon） ==="
fi

echo "=== 4. 拷贝编排、默认配置、运维脚本与部署文档 ==="
cp "${SCRIPT_DIR}/docker-compose.yaml" "${STAGE_DIR}/docker-compose.yaml"
cp "${SCRIPT_DIR}/config.prod.yaml" "${STAGE_DIR}/config.prod.yaml"
cp "${SCRIPT_DIR}/.env.example" "${STAGE_DIR}/.env.example"
cp "${SCRIPT_DIR}/deploy.sh" "${STAGE_DIR}/deploy.sh"
chmod 0755 "${STAGE_DIR}/deploy.sh"
if [[ -f "${REPO_ROOT}/docs/deployment/intranet-production-deploy.md" ]]; then
  cp "${REPO_ROOT}/docs/deployment/intranet-production-deploy.md" "${STAGE_DIR}/docs/intranet-production-deploy.md"
  cp "${REPO_ROOT}/docs/deployment/intranet-production-deploy.md" "${STAGE_DIR}/DEPLOY_README.md"
fi
if [[ -f "${REPO_ROOT}/docs/生产HiAgentDSL/南航航前协作.yaml" ]]; then
  cp "${REPO_ROOT}/docs/生产HiAgentDSL/南航航前协作.yaml" "${STAGE_DIR}/docs/南航航前协作.yaml"
fi
if [[ -f "${REPO_ROOT}/docs/生产HiAgentDSL/生产导入与测试用例指南.md" ]]; then
  cp "${REPO_ROOT}/docs/生产HiAgentDSL/生产导入与测试用例指南.md" "${STAGE_DIR}/docs/生产导入与测试用例指南.md"
fi

if [[ "$APP_ONLY" -eq 0 ]]; then
  # full / core 交付包生成开箱即用且带完整中文注释的 .env（仅留在离线产物中，不进 Git）
  # --app-only 增量升级包故意不打包 .env，避免运维解压或同步时误覆盖线上已有 .env
  KEY_VALUE="${HIAGENT_API_KEY:-REPLACE_WITH_YOUR_HIAGENT_API_KEY}"
  if [[ -n "$DB_MODE_OVERRIDE" ]]; then
    DEFAULT_DB_MODE="$DB_MODE_OVERRIDE"
  elif [[ "$MODE" == "full" ]]; then
    DEFAULT_DB_MODE="embedded"
  else
    DEFAULT_DB_MODE="external"
  fi
  DEFAULT_DATABASE_URL="${DATABASE_URL_OVERRIDE:-mysql+pymysql://preflight:NH_Mysql_Internal_2026@mysql:3306/preflight?charset=utf8mb4}"
  QUOTED_DATABASE_URL="$(dotenv_quote "$DEFAULT_DATABASE_URL")"
  QUOTED_SERVICE_TOKEN="$(dotenv_quote "$SERVICE_TOKEN")"
  QUOTED_HIAGENT_API_KEY="$(dotenv_quote "$KEY_VALUE")"

  cat > "${STAGE_DIR}/.env" <<EOF
# =============================================================================
# 南航航前协作 AI 平台 — 内网生产环境配置文件（v2.0.0 默认内嵌 MySQL 8.0.39）
# 说明：常规部署只需核对【一、数据库模式与连接】、【二、对外端口】与【三、持久化目录】。
# =============================================================================

# -------------------- 一、数据库模式与连接配置（核心必填） ----------------------
# embedded : [默认推荐] 启用内置私有 MySQL 8.0.39 容器（双容器、零宿主机端口，开箱即用）
# external : 外接内网 OceanBase（MySQL 兼容模式）或外部 MySQL 8.0，仅启动单 app 容器
DB_MODE=${DEFAULT_DB_MODE}

# 数据库连接串（统一使用 mysql+pymysql:// 且带 charset=utf8mb4）：
#   1) 内置私有 MySQL 8.0（DB_MODE=embedded，默认）直接使用下方默认值即可：
#   2) 外接 OceanBase 示例（注意：用户名中的 @ 写 %40，# 写 %23；密码特殊字符如 $ 写 %24 并建议整行加单引号）：
#      DATABASE_URL='mysql+pymysql://user%40tenant%23cluster:YOUR_PASSWORD@10.x.x.x:2881/preflight?charset=utf8mb4'
#   3) 外接标准 MySQL 8.0 示例：
#      DATABASE_URL='mysql+pymysql://preflight:YOUR_PASSWORD@10.x.x.x:3306/preflight?charset=utf8mb4'
DATABASE_URL=${QUOTED_DATABASE_URL}

# -------------------- 二、对外暴露端口（按内网规范自由修改） --------------------
# 测试控制台 Web 页面对外暴露的 HTTP 端口（默认 18118）
CONSOLE_PORT=${CONSOLE_PORT}
# 算法服务统一 HTTP API 对外暴露端口，供业务后端调用 /api/v1/*（默认 18117）
API_PORT=${API_PORT}
# 是否启用测试控制台（true 开启 / false 关闭，改完执行 bash deploy.sh --no-mkdir restart 生效）
CONSOLE_ENABLED=true
# [可选] 测试控制台登录密码；留空表示内网免密直开
CONSOLE_ACCESS_PASSWORD=

# -------------------- 三、宿主机持久化目录（由运维自行规划路径） ----------------
# 数据根目录（embedded 模式使用 \${DATA_DIR}/mysql 与 \${DATA_DIR}/console；external 模式仅使用 \${DATA_DIR}/console）
DATA_DIR=${DATA_DIR}
# 各服务滚动排查日志目录（需对容器用户 UID 10001 可写；切勿对 \${DATA_DIR}/mysql 执行 chown 10001）
LOG_DIR=${LOG_DIR}
# 本地数据库备份存放目录（仅 embedded 模式生成 .sql.gz）
BACKUP_DIR=${BACKUP_DIR}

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

# -------------------- 七、私有内置 MySQL 8.0 配置（仅 DB_MODE=embedded 生效） ---
MYSQL_IMAGE=${MYSQL_IMAGE}
MYSQL_DATABASE=preflight
MYSQL_USER=preflight
MYSQL_PASSWORD=NH_Mysql_Internal_2026
MYSQL_ROOT_PASSWORD=NH_Mysql_Root_2026

# -------------------- 八、[可选] 业务后端异步回调配置（联调测试期可留空） -------
# 业务后端接收 SOP/纪要结果的回调地址；留空时自动跳过推送进程且不报错
SOP_RESULT_URL=
# 回调接口鉴权 Token（不可与上方 SERVICE_TOKEN 相同）
SOP_RESULT_TOKEN=
# 若 SOP_RESULT_URL 为内网 HTTP 地址，需将同一地址填入此项放行
SOP_RESULT_ALLOW_HTTP_URLS=

# -------------------- 九、【可选】内网向量模型（Embedding）与重排序模型（Rerank）热接入 ----
# 说明：
#   1. 默认全部注释关闭，智能问答走 MySQL / OceanBase 原生倒排索引（BM25 纯关键词检索，无外部向量库依赖）。
#   2. 未来接入内网向量/重排模型时【无需外部向量库、零代码改动】：取消下方对应项注释并填好后重启 app
#      （bash deploy.sh --no-mkdir restart）即自动启用混合检索；MySQL/OceanBase 以紧凑 MEDIUMBLOB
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

# -------------------- 十、【可选】知识库切片粒度、上下文预算与重试次数调优 ---------
# 说明：
#   - v2.0.0 默认单切片上限 600 字、重叠 80 字；HiAgent LLM 节点单次调优为 Retries: 0 + MaxTokens: 16384。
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

# -------------------- 十一、【可选】测试控制台外部 SOP 标杆预设文件 --------------
# 优先级：外置 JSON 文件（本项） > 数据目录已置顶 SOP 标杆 > 代码内置脱敏长文合成预设。
# 需填写容器内路径（如将文件放入宿主机 \${DATA_DIR}/console/sop-presets.json，则填 /var/lib/test-console/sop-presets.json）
# CONSOLE_SOP_PRESETS_FILE=/var/lib/test-console/sop-presets.json
EOF
  chmod 600 "${STAGE_DIR}/.env"

  if [[ "$KEY_VALUE" == "REPLACE_WITH_YOUR_HIAGENT_API_KEY" ]]; then
    echo "[WARN] 环境变量 HIAGENT_API_KEY 未设置，交付包内 .env 中仍为占位值，请部署前手动填写。"
  fi
else
  echo "[INFO] (--app-only) 增量升级包不生成 .env，升级时请直接沿用线上部署目录中的既有 .env。"
fi

cat > "${STAGE_DIR}/README.txt" <<EOF
南航航前协作 AI 平台 — 内网生产离线交付包（${VERSION}）
========================================================================

1. 校验文件完整性：
   sha256sum -c SHA256SUMS.txt

2. 全新部署（默认 DB_MODE=embedded 内嵌 MySQL 8.0.39，开箱即用）：
   # 确认 .env 中 HIAGENT_API_KEY、端口与数据目录（如需外接 OceanBase/MySQL 改 DB_MODE=external）
   mkdir -p data/mysql data/console logs backups && chown -R 10001:10001 data/console logs
   bash deploy.sh --no-mkdir check
   bash deploy.sh --no-mkdir load ./images
   bash deploy.sh --no-mkdir up

3. 旧版本平滑升级（严格保留现网 .env，不覆盖 HiAgent 配置）：
   # 在既有部署目录执行（加 --sync-config 可自动备份并更新 docker-compose.yaml / config.prod.yaml）：
   bash deploy.sh --no-mkdir upgrade --sync-config /path/to/${BUNDLE_NAME} ${VERSION}

4. 修改 .env 或 config.prod.yaml 后正确生效方式：
   # 切勿用 docker restart（不会重读 .env，且 vi 改 config.prod.yaml 换 inode 后容器内不可见）
   bash deploy.sh --no-mkdir restart

5. 完整运维手册（含外接 OceanBase、v1.0.x PostgreSQL 迁移与彻底清理旧 PG 容器/镜像/数据目录）：
   见本目录 docs/intranet-production-deploy.md（或 DEPLOY_README.md）
EOF

echo "=== 5. 生成校验和并输出产物 ==="
(
  cd "$STAGE_DIR"
  hash_files=(images/*.tar docker-compose.yaml config.prod.yaml .env.example deploy.sh README.txt)
  [[ -f DEPLOY_README.md ]] && hash_files+=(DEPLOY_README.md)
  while IFS= read -r docf; do
    hash_files+=("${docf#./}")
  done < <(find ./docs -maxdepth 2 -type f | LC_ALL=C sort)
  sha256sum "${hash_files[@]}" > SHA256SUMS.txt
)
finalize_bundle_output "$STAGE_DIR" "$BUNDLE_NAME"
