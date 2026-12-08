#!/usr/bin/env bash
# 南航航前协作 AI 平台 — 内网生产双模式运维辅助脚本（v2.0.0 默认内嵌 MySQL 8.0.39）
# 支持一套编排覆盖两种数据库部署形态（由 .env 中 DB_MODE 切换）：
#   - embedded（默认）：内置私有 MySQL 8.0.39 + app 双容器（零宿主机数据库端口，开箱即用）
#   - external        ：外接内网 OceanBase（MySQL 模式）或外部 MySQL 8.0，仅运行单 app 容器
# 所有目录路径均支持通过命令行参数或 .env 由运维自主决定，默认不强行写死系统路径。
# 用法示例：
#   bash deploy.sh --data-dir /data/preflight --log-dir /var/log/preflight check
#   bash deploy.sh --no-mkdir up
#   bash deploy.sh --no-mkdir upgrade --sync-config ./nanhang-preflight-ai-v2.0.0-offline v2.0.0
#   bash deploy.sh backup
#   bash deploy.sh logs api

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_FILE="${SCRIPT_DIR}/docker-compose.yaml"
ENV_FILE="${SCRIPT_DIR}/.env"
OVERRIDE_DATA_DIR=""
OVERRIDE_LOG_DIR=""
OVERRIDE_BACKUP_DIR=""
NO_MKDIR=0

usage() {
  cat <<'EOF'
用法: bash deploy.sh [全局参数] <命令> [命令参数]

全局参数（均可选，用于覆盖 .env 中的目录设置）:
  --env-file <路径>      指定 .env 文件路径（默认：脚本同目录 .env）
  --data-dir <路径>      覆盖 DATA_DIR（宿主机数据目录；embedded 含 mysql/console，external 含 console）
  --log-dir <路径>       覆盖 LOG_DIR（宿主机滚动排查日志目录）
  --backup-dir <路径>    覆盖 BACKUP_DIR（宿主机本地备份目录，仅 embedded 模式使用）
  --no-mkdir             严格不自动建目录/改权限，仅校验运维已手工建好的目录

命令:
  check                  部署前环境、模式、配置（自动脱敏）、目录与编排预检（只读）
  load [镜像目录或tar]    加载离线 Docker 镜像包（默认加载 ./images/*.tar）
  up                     按 DB_MODE 启动容器（默认 embedded 为 mysql + app；external 仅 app）并等待健康
  upgrade [--sync-config] <tar或目录> [版本]
                         无损升级应用（embedded 先热备 MySQL -> 加载新镜像 -> 可选同步 compose/config 但永不覆盖 .env -> 仅重建 app -> 健康检查）
  backup                 立即热备份内置 MySQL 到 BACKUP_DIR（external 模式跳过并提示由 DBA 备份）
  restore <sql.gz>       从 .sql.gz 恢复内置 MySQL（仅 embedded 模式；先停 app 防写入冲突）
  status                 查看容器状态、端口映射、资源占用与 /healthz
  logs [服务名]          查看日志（可选: supervisor|api|worker|qa-worker|sender|console|mysql|docker）
  restart                重建并重启 app 容器以应用 .env / config.prod.yaml 新配置（不动数据库，不丢数据）
  down                   停止并移除容器（绝不加 -v，绝不删除宿主机数据目录）
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --env-file)    ENV_FILE="$2"; shift 2 ;;
    --data-dir)    OVERRIDE_DATA_DIR="$2"; shift 2 ;;
    --log-dir)     OVERRIDE_LOG_DIR="$2"; shift 2 ;;
    --backup-dir)  OVERRIDE_BACKUP_DIR="$2"; shift 2 ;;
    --no-mkdir)    NO_MKDIR=1; shift ;;
    -h|--help)     usage; exit 0 ;;
    *)             break ;;
  esac
done

CMD="${1:-}"
if [[ -z "$CMD" ]]; then
  usage
  exit 1
fi
shift || true

resolve_compose_cmd() {
  if docker compose version >/dev/null 2>&1; then
    COMPOSE_BIN=(docker compose)
  elif command -v docker-compose >/dev/null 2>&1; then
    COMPOSE_BIN=(docker-compose)
  else
    echo "[ERROR] 未检测到 docker compose 或 docker-compose，请先安装 Docker Compose。" >&2
    exit 1
  fi
}

redact_database_url() {
  local raw="${1:-}"
  if [[ -z "$raw" ]]; then
    echo "<未配置>"
    return 0
  fi
  printf '%s\n' "$raw" | sed -E 's|^([a-zA-Z0-9+._-]+://[^:/]+):[^/]*@|\1:***@|'
}

warn_legacy_postgres() {
  local legacy_pg
  legacy_pg="$(docker ps -a --format '{{.Names}}\t{{.Image}}\t{{.Status}}' 2>/dev/null | grep -iE 'postgres|pgvector' || true)"
  if [[ -n "$legacy_pg" ]]; then
    echo "[WARN] 检测到宿主机存在旧版 PostgreSQL 容器（v2.0.0 已默认切换为 MySQL 8.0 / OceanBase）："
    printf '       %s\n' "$legacy_pg"
    echo "       如需彻底清理旧 PG 容器、镜像与数据目录，请确认新库验证通过后按部署手册《彻底清理旧 PostgreSQL》章节操作。"
  fi
}

load_env() {
  if [[ ! -f "$ENV_FILE" ]]; then
    echo "[ERROR] 未找到配置文件: $ENV_FILE" >&2
    echo "        请先复制 .env.example 为 .env 并填入 DATABASE_URL 与 HIAGENT_API_KEY 等配置。" >&2
    exit 1
  fi
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a

  DB_MODE="$(printf '%s' "${DB_MODE:-embedded}" | tr '[:upper:]' '[:lower:]')"
  if [[ "$DB_MODE" != "external" && "$DB_MODE" != "embedded" ]]; then
    echo "[ERROR] 无效的 DB_MODE='${DB_MODE}'，仅支持 embedded（默认内置 MySQL 8.0）或 external（外接 OceanBase/MySQL）。" >&2
    exit 1
  fi

  DATA_DIR="${OVERRIDE_DATA_DIR:-${DATA_DIR:-./data}}"
  LOG_DIR="${OVERRIDE_LOG_DIR:-${LOG_DIR:-./logs}}"
  BACKUP_DIR="${OVERRIDE_BACKUP_DIR:-${BACKUP_DIR:-./backups}}"
  API_PORT="${API_PORT:-18117}"
  CONSOLE_PORT="${CONSOLE_PORT:-18118}"
  CONSOLE_ENABLED="${CONSOLE_ENABLED:-true}"
  APP_IMAGE="${APP_IMAGE:-nanhang-preflight-ai}"
  APP_VERSION="${APP_VERSION:-v2.0.0}"
  MYSQL_IMAGE="${MYSQL_IMAGE:-mysql:8.0.39}"
  MYSQL_DATABASE="${MYSQL_DATABASE:-preflight}"
  MYSQL_USER="${MYSQL_USER:-preflight}"
  DATABASE_URL="${DATABASE_URL:-}"

  # 将相对路径规范为基于 ENV_FILE 所在目录的绝对路径
  local env_dir
  env_dir="$(cd "$(dirname "$ENV_FILE")" && pwd)"
  [[ "$DATA_DIR" != /* ]] && DATA_DIR="${env_dir}/${DATA_DIR#./}"
  [[ "$LOG_DIR" != /* ]] && LOG_DIR="${env_dir}/${LOG_DIR#./}"
  [[ "$BACKUP_DIR" != /* ]] && BACKUP_DIR="${env_dir}/${BACKUP_DIR#./}"

  export DB_MODE DATA_DIR LOG_DIR BACKUP_DIR API_PORT CONSOLE_PORT CONSOLE_ENABLED APP_IMAGE APP_VERSION MYSQL_IMAGE
}

dc() {
  if [[ "$DB_MODE" == "embedded" ]]; then
    "${COMPOSE_BIN[@]}" --env-file "$ENV_FILE" -f "$COMPOSE_FILE" --profile embedded-mysql "$@"
  else
    "${COMPOSE_BIN[@]}" --env-file "$ENV_FILE" -f "$COMPOSE_FILE" "$@"
  fi
}

dc_all() {
  "${COMPOSE_BIN[@]}" --env-file "$ENV_FILE" -f "$COMPOSE_FILE" --profile embedded-mysql "$@"
}

required_dirs() {
  if [[ "$DB_MODE" == "embedded" ]]; then
    printf '%s\n' "${DATA_DIR}/mysql" "${DATA_DIR}/console" "${LOG_DIR}" "${BACKUP_DIR}"
  else
    printf '%s\n' "${DATA_DIR}/console" "${LOG_DIR}" "${BACKUP_DIR}"
  fi
}

ensure_dirs() {
  local dirs=()
  while IFS= read -r d; do
    dirs+=("$d")
  done < <(required_dirs)

  if [[ "$NO_MKDIR" -eq 1 ]]; then
    for d in "${dirs[@]}"; do
      if [[ ! -d "$d" ]]; then
        echo "[ERROR] (--no-mkdir) 目录不存在，请先由运维手工创建: $d" >&2
        exit 1
      fi
    done
    return 0
  fi

  for d in "${dirs[@]}"; do
    mkdir -p "$d"
  done
  # 应用容器以 UID/GID 10001 运行，确保 console 与 logs 目录对其可写（绝不动 mysql 目录归属，避免 777）
  if [[ "$(id -u)" -eq 0 ]]; then
    chown -R 10001:10001 "${DATA_DIR}/console" "${LOG_DIR}"
    chmod 0750 "${DATA_DIR}/console" "${LOG_DIR}" 2>/dev/null || true
  elif command -v setfacl >/dev/null 2>&1; then
    chmod 0750 "${DATA_DIR}/console" "${LOG_DIR}" 2>/dev/null || true
    if setfacl -R -m u:10001:rwx,m::rwx "${DATA_DIR}/console" "${LOG_DIR}" 2>/dev/null; then
      setfacl -d -m u:10001:rwx,m::rwx "${DATA_DIR}/console" "${LOG_DIR}" 2>/dev/null || true
    else
      chmod 0770 "${DATA_DIR}/console" "${LOG_DIR}" 2>/dev/null || true
      echo "[WARN] 非 root 执行且 setfacl 不可用，已将 ${DATA_DIR}/console 与 ${LOG_DIR} 权限设为 0770；若容器 UID 10001 无写权限，请由管理员执行 chown -R 10001:10001 或使用 --no-mkdir 预配置。" >&2
    fi
  else
    chmod 0770 "${DATA_DIR}/console" "${LOG_DIR}" 2>/dev/null || true
    echo "[WARN] 非 root 执行且未启用 setfacl，已将 ${DATA_DIR}/console 与 ${LOG_DIR} 权限设为 0770；若容器 UID 10001 无写权限，请由管理员执行 chown -R 10001:10001 或使用 --no-mkdir 预配置。" >&2
  fi
}

wait_healthy() {
  local timeout="${1:-120}"
  local elapsed=0
  if [[ "$DB_MODE" == "embedded" ]]; then
    echo "[INFO] 等待双容器（mysql + app）启动并通过健康检查（最长 ${timeout}s）..."
  else
    echo "[INFO] 等待应用容器（app，外接数据库模式）启动并通过健康检查（最长 ${timeout}s）..."
  fi

  local mysql_status="skipped"
  local app_status="starting"
  while [[ "$elapsed" -lt "$timeout" ]]; do
    local app_id mysql_id
    app_id="$(dc ps -q app 2>/dev/null || true)"
    app_status="starting"
    if [[ -n "$app_id" ]]; then
      app_status="$(docker inspect -f '{{.State.Health.Status}}' "$app_id" 2>/dev/null || echo 'starting')"
    fi

    if [[ "$DB_MODE" == "embedded" ]]; then
      mysql_id="$(dc ps -q mysql 2>/dev/null || true)"
      mysql_status="starting"
      if [[ -n "$mysql_id" ]]; then
        mysql_status="$(docker inspect -f '{{.State.Health.Status}}' "$mysql_id" 2>/dev/null || echo 'starting')"
      fi
      if [[ "$mysql_status" == "healthy" && "$app_status" == "healthy" ]]; then
        echo "[OK] 双容器（mysql + app）均已 healthy！"
        echo "     算法 HTTP API    : http://127.0.0.1:${API_PORT}/healthz"
        if [[ "${CONSOLE_ENABLED}" == "true" ]]; then
          echo "     测试控制台 UI    : http://127.0.0.1:${CONSOLE_PORT}"
        fi
        echo "     宿主机日志目录   : ${LOG_DIR}"
        echo "     MySQL 持久化目录 : ${DATA_DIR}/mysql（未暴露任何宿主机端口）"
        return 0
      fi
    else
      if [[ "$app_status" == "healthy" ]]; then
        echo "[OK] 应用容器（app，外接数据库模式）已 healthy！"
        echo "     算法 HTTP API  : http://127.0.0.1:${API_PORT}/healthz"
        if [[ "${CONSOLE_ENABLED}" == "true" ]]; then
          echo "     测试控制台 UI  : http://127.0.0.1:${CONSOLE_PORT}"
        fi
        echo "     外接数据库     : $(redact_database_url "${DATABASE_URL}")"
        echo "     宿主机日志目录 : ${LOG_DIR}"
        return 0
      fi
    fi

    sleep 3
    elapsed=$((elapsed + 3))
  done

  if [[ "$DB_MODE" == "embedded" ]]; then
    echo "[ERROR] 等待超时（mysql=${mysql_status:-unknown}, app=${app_status:-unknown}），请检查日志：" >&2
    echo "        bash deploy.sh logs mysql" >&2
  else
    echo "[ERROR] 等待超时（app=${app_status:-unknown}），请检查外接数据库连通性与日志：" >&2
  fi
  echo "        bash deploy.sh logs supervisor" >&2
  echo "        bash deploy.sh logs docker" >&2
  exit 1
}

cmd_check() {
  echo "=== 1. Docker / Compose 环境 ==="
  docker --version
  "${COMPOSE_BIN[@]}" version
  echo "=== 2. 关键配置检查（已自动脱敏） ==="
  echo "  ENV_FILE         = ${ENV_FILE}"
  echo "  DB_MODE          = ${DB_MODE}"
  echo "  DATABASE_URL     = $(redact_database_url "${DATABASE_URL}")"
  echo "  APP_IMAGE        = ${APP_IMAGE}:${APP_VERSION}"
  if [[ "$DB_MODE" == "embedded" ]]; then
    echo "  MYSQL_IMAGE      = ${MYSQL_IMAGE}"
  else
    echo "  MYSQL_IMAGE      = ${MYSQL_IMAGE}（external 模式不启动内置容器）"
  fi
  echo "  API_PORT         = ${API_PORT}"
  echo "  CONSOLE_PORT     = ${CONSOLE_PORT} (CONSOLE_ENABLED=${CONSOLE_ENABLED})"
  echo "  DATA_DIR         = ${DATA_DIR}"
  echo "  LOG_DIR          = ${LOG_DIR}"
  echo "  BACKUP_DIR       = ${BACKUP_DIR}"
  echo "  HIAGENT_BASE_URL = ${HIAGENT_BASE_URL:-<未配置>}"
  echo "  AUTH_DISABLED    = ${AUTH_DISABLED:-false}"
  if [[ -z "${HIAGENT_API_KEY:-}" || "${HIAGENT_API_KEY:-}" == "REPLACE_WITH_YOUR_HIAGENT_API_KEY" ]]; then
    echo "  [WARN] HIAGENT_API_KEY 尚未填写或仍为占位值！"
  else
    echo "  HIAGENT_API_KEY  = <已配置，长度 ${#HIAGENT_API_KEY}>"
  fi
  if [[ "$DB_MODE" == "external" ]]; then
    if [[ -z "${DATABASE_URL}" || "${DATABASE_URL}" =~ @mysql(:|/) ]]; then
      echo "  [WARN] DB_MODE=external 但 DATABASE_URL 为空或仍指向内置容器 mysql:3306，启动前请修改为外接 OceanBase/MySQL 连接串！"
    fi
  fi
  warn_legacy_postgres
  echo "=== 3. 目录存在性与磁盘空间 ==="
  while IFS= read -r d; do
    if [[ -d "$d" ]]; then
      echo "  [OK] 目录存在: $d"
    else
      echo "  [INFO] 目录待建: $d（执行 up 时将按规则创建，或由运维预先创建）"
    fi
  done < <(required_dirs)
  df -h "${SCRIPT_DIR}" | tail -n 1
  echo "=== 4. 校验 docker-compose.yaml 渲染 ==="
  dc config -q && echo "  [OK] docker-compose.yaml 校验通过（DB_MODE=${DB_MODE}）"
}

cmd_load() {
  local target="${1:-${SCRIPT_DIR}/images}"
  if [[ -f "$target" ]]; then
    echo "[INFO] 正在导入镜像: $target"
    docker load -i "$target"
  elif [[ -d "$target" ]]; then
    shopt -s nullglob
    local files=("$target"/*.tar "$target"/*.tar.gz)
    shopt -u nullglob
    if [[ ${#files[@]} -eq 0 ]]; then
      echo "[INFO] 未在 ${target} 发现离线镜像 tar 包，跳过导入。"
      return 0
    fi
    for f in "${files[@]}"; do
      echo "[INFO] 正在导入镜像: $f"
      docker load -i "$f"
    done
  else
    echo "[ERROR] 镜像路径不存在: $target" >&2
    exit 1
  fi
}

cmd_backup() {
  if [[ "$DB_MODE" != "embedded" ]]; then
    echo "[INFO] 当前为外接数据库模式（DB_MODE=external），跳过本地数据库备份；请由内网 OceanBase / MySQL DBA 侧执行快照备份。"
    return 0
  fi
  ensure_dirs
  local mysql_cid
  mysql_cid="$(dc ps -q mysql 2>/dev/null || true)"
  if [[ -z "$mysql_cid" ]]; then
    echo "[ERROR] mysql 容器未运行，无法执行在线备份。" >&2
    exit 1
  fi
  local ts outfile
  ts="$(date +%Y%m%d-%H%M%S)"
  outfile="${BACKUP_DIR}/mysql-${MYSQL_DATABASE}-${ts}.sql.gz"
  echo "[INFO] 正在热备份内置 MySQL -> ${outfile} ..."
  if ! (docker exec "$mysql_cid" sh -c 'MYSQL_PWD="$MYSQL_PASSWORD" mysqldump -u"$MYSQL_USER" --single-transaction --no-tablespaces --set-gtid-purged=OFF --default-character-set=utf8mb4 --routines --triggers --hex-blob "$MYSQL_DATABASE"' | gzip > "$outfile"); then
    rm -f "$outfile"
    echo "[ERROR] MySQL 备份失败，已清理不完整文件: ${outfile}" >&2
    exit 1
  fi
  gzip -t "$outfile"
  if [[ ! -s "$outfile" ]]; then
    rm -f "$outfile"
    echo "[ERROR] MySQL 备份文件为空，已清理: ${outfile}" >&2
    exit 1
  fi
  local size
  size="$(du -h "$outfile" | awk '{print $1}')"
  echo "[OK] 备份完成并校验通过: ${outfile} (${size})"
}

cmd_up() {
  if [[ "$DB_MODE" == "external" ]]; then
    if [[ -z "${DATABASE_URL}" || "${DATABASE_URL}" =~ @mysql(:|/) ]]; then
      echo "[ERROR] 当前 DB_MODE=external，但 DATABASE_URL 未配置或仍指向内置容器 mysql:3306。" >&2
      echo "        请在 ${ENV_FILE} 中填写外接 OceanBase/MySQL 连接串，或将 DB_MODE 设为 embedded 使用内置 MySQL 8.0。" >&2
      exit 1
    fi
  fi

  warn_legacy_postgres

  local loaded_images=0
  if [[ -d "${SCRIPT_DIR}/images" ]] && ! docker image inspect "${APP_IMAGE}:${APP_VERSION}" >/dev/null 2>&1; then
    cmd_load "${SCRIPT_DIR}/images"
    loaded_images=1
  fi
  if [[ "$DB_MODE" == "embedded" ]] && ! docker image inspect "${MYSQL_IMAGE}" >/dev/null 2>&1; then
    if [[ "$loaded_images" -eq 0 && -d "${SCRIPT_DIR}/images" ]]; then
      cmd_load "${SCRIPT_DIR}/images"
    fi
    if ! docker image inspect "${MYSQL_IMAGE}" >/dev/null 2>&1; then
      echo "[WARN] 本地尚未检测到内置数据库镜像 ${MYSQL_IMAGE}；离线环境请先导入 MySQL 镜像包（docker load -i images/mysql-*.tar）。" >&2
    fi
  fi

  ensure_dirs
  if [[ "$DB_MODE" == "embedded" ]]; then
    echo "[INFO] 启动双容器（mysql + app，DB_MODE=embedded，附加 --remove-orphans 清理已停用孤立容器，绝不删除宿主机数据目录）..."
  else
    local old_mysql_cid
    old_mysql_cid="$(dc_all ps -a -q mysql 2>/dev/null || true)"
    if [[ -n "$old_mysql_cid" ]]; then
      echo "[INFO] 检测到切换为 external 模式前遗留的内置 mysql 容器，正在停止并移除（绝不删除 ${DATA_DIR}/mysql 数据目录）..."
      dc_all stop mysql >/dev/null 2>&1 || true
      dc_all rm -f mysql >/dev/null 2>&1 || true
    fi
    echo "[INFO] 启动应用容器（app，DB_MODE=external，附加 --remove-orphans 清理已停用孤立容器，绝不删除宿主机数据目录）..."
  fi
  dc up -d --remove-orphans
  wait_healthy 120
}

sync_upgrade_configs() {
  local pkg_dir="$1"
  local sync_flag="$2"
  local ts
  ts="$(date +%Y%m%d-%H%M%S)"
  local synced_any=0
  local has_diff=0

  for fname in docker-compose.yaml config.prod.yaml; do
    local src="${pkg_dir}/${fname}"
    local dst="${SCRIPT_DIR}/${fname}"
    if [[ -f "$src" && "$src" != "$dst" ]]; then
      if [[ ! -f "$dst" ]] || ! cmp -s "$src" "$dst"; then
        has_diff=1
        if [[ "$sync_flag" -eq 1 ]]; then
          if [[ -f "$dst" ]]; then
            cp -p "$dst" "${dst}.bak.${ts}"
            echo "[INFO] 已备份原 ${fname} -> ${fname}.bak.${ts}"
          fi
          cp "$src" "$dst"
          echo "[OK] 已同步更新 ${fname}（严格未修改 ${ENV_FILE}）"
          synced_any=1
        fi
      fi
    fi
  done

  if [[ "$has_diff" -eq 1 && "$sync_flag" -eq 0 ]]; then
    echo "[INFO] 检测到升级包目录内包含新版 docker-compose.yaml / config.prod.yaml；如需同步更新（绝不覆盖 .env），请加 --sync-config 参数重试或手动备份后拷贝。"
  fi
  if [[ "$synced_any" -eq 1 && -f "${pkg_dir}/deploy.sh" && "${pkg_dir}/deploy.sh" != "${SCRIPT_DIR}/deploy.sh" ]]; then
    if ! cmp -s "${pkg_dir}/deploy.sh" "${SCRIPT_DIR}/deploy.sh"; then
      echo "[INFO] 提示：升级包内亦包含新版 deploy.sh，升级完成后可执行 cp ${pkg_dir}/deploy.sh ${SCRIPT_DIR}/deploy.sh && chmod 0755 ${SCRIPT_DIR}/deploy.sh"
    fi
  fi
}

cmd_upgrade() {
  local sync_config=0
  local positional=()
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --sync-config) sync_config=1; shift ;;
      *)             positional+=("$1"); shift ;;
    esac
  done

  local target="${positional[0]:-}"
  local new_version="${positional[1]:-}"
  local tar_file=""
  local pkg_dir=""
  if [[ -f "$target" ]]; then
    tar_file="$target"
  elif [[ -d "$target" ]]; then
    pkg_dir="$target"
    shopt -s nullglob
    local candidates=("${target}/images/${APP_IMAGE}-"*.tar "${target}/${APP_IMAGE}-"*.tar)
    shopt -u nullglob
    if [[ ${#candidates[@]} -eq 0 ]]; then
      echo "[ERROR] 目录中未找到匹配 ${APP_IMAGE}-*.tar 的应用镜像包: ${target}" >&2
      exit 1
    fi
    if [[ ${#candidates[@]} -gt 1 ]]; then
      echo "[ERROR] 目录中存在多个匹配 ${APP_IMAGE}-*.tar 的镜像包，请显式指定目标 .tar 文件路径:" >&2
      printf '        - %s\n' "${candidates[@]}" >&2
      exit 1
    fi
    tar_file="${candidates[0]}"
    echo "[INFO] 自动定位到增量包镜像: ${tar_file}"
  fi
  if [[ -z "$tar_file" || ! -f "$tar_file" ]]; then
    echo "[ERROR] 用法: bash deploy.sh [--no-mkdir] upgrade [--sync-config] <新镜像.tar或升级包目录> [新版本号]" >&2
    exit 1
  fi

  if [[ "$DB_MODE" == "embedded" ]]; then
    echo "=== 步骤 1/4: 升级前自动热备内置 MySQL ==="
    cmd_backup
  else
    echo "=== 步骤 1/4: 外接数据库模式（DB_MODE=external），跳过本地备份（请确认 DBA 侧已完成快照） ==="
  fi

  echo "=== 步骤 2/4: 加载新版本应用镜像 ==="
  local load_out
  load_out="$(docker load -i "$tar_file")"
  echo "$load_out"
  if [[ -z "$new_version" ]]; then
    new_version="$(echo "$load_out" | awk -F':' '/Loaded image:/{print $NF; exit}' | tr -d '[:space:]')"
  fi

  if [[ -n "$pkg_dir" ]]; then
    sync_upgrade_configs "$pkg_dir" "$sync_config"
  fi

  if [[ -n "$new_version" ]]; then
    if [[ "$DB_MODE" == "embedded" ]]; then
      echo "=== 步骤 3/4: 更新 ${ENV_FILE} 中 APP_VERSION=${new_version} 并仅重建 app 容器（不动 mysql，保留既有 .env 业务/HiAgent 配置） ==="
    else
      echo "=== 步骤 3/4: 更新 ${ENV_FILE} 中 APP_VERSION=${new_version} 并平滑重建 app 容器（保留既有 .env 业务/HiAgent 配置） ==="
    fi
    if grep -q '^APP_VERSION=' "$ENV_FILE"; then
      sed -i.bak "s|^APP_VERSION=.*|APP_VERSION=${new_version}|" "$ENV_FILE"
      rm -f "${ENV_FILE}.bak"
    else
      echo "APP_VERSION=${new_version}" >> "$ENV_FILE"
    fi
    chmod 600 "$ENV_FILE" 2>/dev/null || true
    export APP_VERSION="$new_version"
  else
    echo "=== 步骤 3/4: 仅重建 app 容器 ==="
  fi
  dc up -d --no-deps --force-recreate app
  echo "=== 步骤 4/4: 验证服务健康 ==="
  wait_healthy 120
}

cmd_restore() {
  if [[ "$DB_MODE" != "embedded" ]]; then
    echo "[ERROR] 当前为外接数据库模式（DB_MODE=external），禁止通过本地脚本执行数据库恢复，请联系 OceanBase / MySQL DBA 在数据库侧恢复。" >&2
    exit 1
  fi
  local backup_file="${1:-}"
  if [[ -z "$backup_file" || ! -f "$backup_file" ]]; then
    echo "[ERROR] 用法: bash deploy.sh restore <备份文件.sql.gz>" >&2
    exit 1
  fi
  gzip -t "$backup_file"
  local mysql_cid
  mysql_cid="$(dc ps -q mysql 2>/dev/null || true)"
  if [[ -z "$mysql_cid" ]]; then
    echo "[ERROR] mysql 容器未运行，请先启动 mysql（docker compose --env-file ${ENV_FILE} -f ${COMPOSE_FILE} --profile embedded-mysql up -d mysql）。" >&2
    exit 1
  fi
  echo "[INFO] 暂停 app 容器避免恢复期间并发写入..."
  dc stop app || true
  echo "[INFO] 正在恢复内置 MySQL <- ${backup_file} ..."
  if ! (gunzip -c "$backup_file" | docker exec -i "$mysql_cid" sh -c 'MYSQL_PWD="$MYSQL_PASSWORD" mysql -u"$MYSQL_USER" --default-character-set=utf8mb4 "$MYSQL_DATABASE"'); then
    echo "[ERROR] 内置 MySQL 恢复失败（app 保持停止以防数据错乱），请排查备份文件后重试。" >&2
    exit 1
  fi
  echo "[INFO] 重新启动 app 容器..."
  dc start app
  wait_healthy 120
}

cmd_status() {
  echo "--- 当前模式: DB_MODE=${DB_MODE} ---"
  dc ps
  echo "--- 容器资源占用 ---"
  local cids
  cids="$(dc ps -q 2>/dev/null || true)"
  if [[ -n "$cids" ]]; then
    # shellcheck disable=SC2086
    docker stats --no-stream $cids
  fi
  echo "--- HTTP 探活 ---"
  curl --noproxy '*' -fsS -m 3 "http://127.0.0.1:${API_PORT}/healthz" && echo "  [API :${API_PORT} OK]" || echo "  [API :${API_PORT} FAIL]"
  if [[ "${CONSOLE_ENABLED}" == "true" ]]; then
    curl --noproxy '*' -fsS -m 3 "http://127.0.0.1:${CONSOLE_PORT}/healthz" && echo "  [CONSOLE :${CONSOLE_PORT} OK]" || echo "  [CONSOLE :${CONSOLE_PORT} FAIL]"
  fi
}

cmd_logs() {
  local target="${1:-supervisor}"
  case "$target" in
    docker)
      dc logs --tail 200 -f app
      ;;
    mysql)
      if [[ "$DB_MODE" != "embedded" ]]; then
        echo "[ERROR] 当前为外接数据库模式（DB_MODE=external），无内置 mysql 容器日志。" >&2
        exit 1
      fi
      dc logs --tail 200 -f mysql
      ;;
    supervisor|api|worker|qa-worker|sender|console)
      local f="${LOG_DIR}/${target}.log"
      if [[ ! -f "$f" ]]; then
        echo "[INFO] 日志文件尚未生成: $f（回退查看容器标准输出）"
        dc logs --tail 100 app
      else
        tail -n 200 -f "$f"
      fi
      ;;
    *)
      echo "[ERROR] 未知日志目标: $target（可选: supervisor|api|worker|qa-worker|sender|console|mysql|docker）" >&2
      exit 1
      ;;
  esac
}

resolve_compose_cmd
load_env

case "$CMD" in
  check)    cmd_check ;;
  load)     cmd_load "$@" ;;
  up)       cmd_up ;;
  upgrade)  cmd_upgrade "$@" ;;
  backup)   cmd_backup ;;
  restore)  cmd_restore "$@" ;;
  status)   cmd_status ;;
  logs)     cmd_logs "$@" ;;
  restart)  dc up -d --no-deps --force-recreate app && wait_healthy 120 ;;
  down)     echo "[INFO] 停止并移除容器（宿主机数据目录 ${DATA_DIR} 保持完整不删）..."; dc_all down --remove-orphans ;;
  *)        echo "[ERROR] 未知命令: $CMD" >&2; usage; exit 1 ;;
esac
