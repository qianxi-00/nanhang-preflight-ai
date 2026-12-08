#!/usr/bin/env bash
# 南航航前协作 AI 平台 — 内网生产双容器运维辅助脚本
# 所有目录路径均支持通过命令行参数或 .env 由运维自主决定，默认不强行写死系统路径。
# 用法示例：
#   bash deploy.sh --data-dir /data/preflight --log-dir /var/log/preflight check
#   bash deploy.sh --no-mkdir up
#   bash deploy.sh --no-mkdir upgrade ./images/nanhang-preflight-ai-v1.0.1.tar v1.0.1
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
  --data-dir <路径>      覆盖 DATA_DIR（宿主机数据目录，含 pgdata 与 console）
  --log-dir <路径>       覆盖 LOG_DIR（宿主机滚动排查日志目录）
  --backup-dir <路径>    覆盖 BACKUP_DIR（宿主机 PG 备份目录）
  --no-mkdir             严格不自动建目录/改权限，仅校验运维已手工建好的目录

命令:
  check                  部署前环境、配置、端口与目录权限预检（只读，不做改动）
  load [镜像目录或tar]    加载离线 Docker 镜像包（默认加载 ./images/*.tar）
  up                     启动双容器（postgres + app）并等待健康检查通过
  upgrade <tar或目录> [版本]  无损升级应用：先热备 PG -> 加载新镜像 -> 仅重建 app -> 健康检查
  backup                 立即热备份内置 PostgreSQL 到 BACKUP_DIR
  restore <sql.gz>       从备份文件恢复内置 PostgreSQL（会先停止 app 防写入冲突）
  status                 查看双容器状态、端口映射、资源占用与 /healthz
  logs [服务名]          查看日志（可选: supervisor|api|worker|qa-worker|sender|console|postgres|docker）
  restart                平滑重启 app 容器（不动 postgres，不丢数据）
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

load_env() {
  if [[ ! -f "$ENV_FILE" ]]; then
    echo "[ERROR] 未找到配置文件: $ENV_FILE" >&2
    echo "        请先复制 .env.example 为 .env 并填入 HIAGENT_API_KEY 等配置。" >&2
    exit 1
  fi
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a

  DATA_DIR="${OVERRIDE_DATA_DIR:-${DATA_DIR:-./data}}"
  LOG_DIR="${OVERRIDE_LOG_DIR:-${LOG_DIR:-./logs}}"
  BACKUP_DIR="${OVERRIDE_BACKUP_DIR:-${BACKUP_DIR:-./backups}}"
  API_PORT="${API_PORT:-18117}"
  CONSOLE_PORT="${CONSOLE_PORT:-18118}"
  CONSOLE_ENABLED="${CONSOLE_ENABLED:-true}"
  POSTGRES_DB="${POSTGRES_DB:-preflight}"
  POSTGRES_USER="${POSTGRES_USER:-preflight}"
  APP_IMAGE="${APP_IMAGE:-nanhang-preflight-ai}"
  APP_VERSION="${APP_VERSION:-latest}"

  # 将相对路径规范为基于 ENV_FILE 所在目录的绝对路径
  local env_dir
  env_dir="$(cd "$(dirname "$ENV_FILE")" && pwd)"
  [[ "$DATA_DIR" != /* ]] && DATA_DIR="${env_dir}/${DATA_DIR#./}"
  [[ "$LOG_DIR" != /* ]] && LOG_DIR="${env_dir}/${LOG_DIR#./}"
  [[ "$BACKUP_DIR" != /* ]] && BACKUP_DIR="${env_dir}/${BACKUP_DIR#./}"

  export DATA_DIR LOG_DIR BACKUP_DIR API_PORT CONSOLE_PORT CONSOLE_ENABLED APP_IMAGE APP_VERSION
}

dc() {
  "${COMPOSE_BIN[@]}" --env-file "$ENV_FILE" -f "$COMPOSE_FILE" "$@"
}

ensure_dirs() {
  local dirs=("${DATA_DIR}/pgdata" "${DATA_DIR}/console" "${LOG_DIR}" "${BACKUP_DIR}")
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
  # 应用容器以 UID/GID 10001 运行，确保 console 与 logs 目录对其可写（不动 pgdata 归属）
  if [[ "$(id -u)" -eq 0 ]]; then
    chown -R 10001:10001 "${DATA_DIR}/console" "${LOG_DIR}"
  else
    chmod u+rwx,go+rwx "${DATA_DIR}/console" "${LOG_DIR}" 2>/dev/null || true
  fi
}

wait_healthy() {
  local timeout="${1:-90}"
  local elapsed=0
  echo "[INFO] 等待双容器启动并通过健康检查（最长 ${timeout}s）..."
  while [[ "$elapsed" -lt "$timeout" ]]; do
    local app_id pg_status app_status
    pg_status="$(docker inspect -f '{{.State.Health.Status}}' "$(dc ps -q postgres)" 2>/dev/null || echo 'starting')"
    app_id="$(dc ps -q app 2>/dev/null || true)"
    app_status="starting"
    if [[ -n "$app_id" ]]; then
      app_status="$(docker inspect -f '{{.State.Health.Status}}' "$app_id" 2>/dev/null || echo 'starting')"
    fi
    if [[ "$pg_status" == "healthy" && "$app_status" == "healthy" ]]; then
      echo "[OK] 双容器均已 healthy！"
      echo "     算法 HTTP API : http://127.0.0.1:${API_PORT}/healthz"
      if [[ "${CONSOLE_ENABLED}" == "true" ]]; then
        echo "     测试控制台 UI : http://127.0.0.1:${CONSOLE_PORT}"
      fi
      echo "     宿主机日志目录: ${LOG_DIR}"
      echo "     PG 持久化目录 : ${DATA_DIR}/pgdata（未暴露任何宿主机端口）"
      return 0
    fi
    sleep 3
    elapsed=$((elapsed + 3))
  done
  echo "[ERROR] 等待超时（pg=${pg_status:-unknown}, app=${app_status:-unknown}），请检查日志：" >&2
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
  echo "  APP_IMAGE        = ${APP_IMAGE}:${APP_VERSION}"
  echo "  POSTGRES_IMAGE   = ${POSTGRES_IMAGE:-pgvector/pgvector:0.8.2-pg16}"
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
  echo "=== 3. 目录存在性与磁盘空间 ==="
  for d in "${DATA_DIR}/pgdata" "${DATA_DIR}/console" "${LOG_DIR}" "${BACKUP_DIR}"; do
    if [[ -d "$d" ]]; then
      echo "  [OK] 目录存在: $d"
    else
      echo "  [INFO] 目录待建: $d（执行 up 时将按规则创建，或由运维预先创建）"
    fi
  done
  df -h "${SCRIPT_DIR}" | tail -n 1
  echo "=== 4. 校验 docker-compose.yaml 渲染 ==="
  dc config -q && echo "  [OK] docker-compose.yaml 校验通过"
}

cmd_load() {
  local target="${1:-${SCRIPT_DIR}/images}"
  if [[ -f "$target" ]]; then
    echo "[INFO] 正在导入镜像: $target"
    docker load -i "$target"
  elif [[ -d "$target" ]]; then
    shopt -s nullglob
    local files=("$target"/*.tar "$target"/*.tar.gz)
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
  ensure_dirs
  local pg_cid
  pg_cid="$(dc ps -q postgres 2>/dev/null || true)"
  if [[ -z "$pg_cid" ]]; then
    echo "[ERROR] postgres 容器未运行，无法执行在线备份。" >&2
    exit 1
  fi
  local ts outfile
  ts="$(date +%Y%m%d-%H%M%S)"
  outfile="${BACKUP_DIR}/pg-${POSTGRES_DB}-${ts}.sql.gz"
  echo "[INFO] 正在热备份 PostgreSQL -> ${outfile} ..."
  if ! (docker exec "$pg_cid" pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists | gzip > "$outfile"); then
    rm -f "$outfile"
    echo "[ERROR] PostgreSQL 备份失败，已清理不完整文件: ${outfile}" >&2
    exit 1
  fi
  gzip -t "$outfile"
  local size
  size="$(du -h "$outfile" | awk '{print $1}')"
  echo "[OK] 备份完成并校验通过: ${outfile} (${size})"
}

cmd_up() {
  if [[ -d "${SCRIPT_DIR}/images" ]] && ! docker image inspect "${APP_IMAGE}:${APP_VERSION}" >/dev/null 2>&1; then
    cmd_load "${SCRIPT_DIR}/images"
  fi
  ensure_dirs
  echo "[INFO] 启动双容器（postgres + app）..."
  dc up -d
  wait_healthy 90
}

cmd_upgrade() {
  local target="${1:-}"
  local new_version="${2:-}"
  local tar_file=""
  if [[ -f "$target" ]]; then
    tar_file="$target"
  elif [[ -d "$target" ]]; then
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
    echo "[ERROR] 用法: bash deploy.sh [--no-mkdir] upgrade <新镜像.tar或增量包目录> [新版本号]" >&2
    exit 1
  fi
  echo "=== 步骤 1/4: 升级前自动备份内置 PostgreSQL ==="
  cmd_backup
  echo "=== 步骤 2/4: 加载新版本应用镜像 ==="
  local load_out
  load_out="$(docker load -i "$tar_file")"
  echo "$load_out"
  if [[ -z "$new_version" ]]; then
    new_version="$(echo "$load_out" | awk -F':' '/Loaded image:/{print $NF; exit}' | tr -d '[:space:]')"
  fi
  if [[ -n "$new_version" ]]; then
    echo "=== 步骤 3/4: 更新 ${ENV_FILE} 中 APP_VERSION=${new_version} 并仅重建 app 容器（不动 postgres） ==="
    if grep -q '^APP_VERSION=' "$ENV_FILE"; then
      sed -i.bak "s|^APP_VERSION=.*|APP_VERSION=${new_version}|" "$ENV_FILE"
      rm -f "${ENV_FILE}.bak"
    else
      echo "APP_VERSION=${new_version}" >> "$ENV_FILE"
    fi
    chmod 600 "$ENV_FILE" 2>/dev/null || true
    export APP_VERSION="$new_version"
  else
    echo "=== 步骤 3/4: 仅重建 app 容器（不动 postgres） ==="
  fi
  dc up -d --no-deps --force-recreate app
  echo "=== 步骤 4/4: 验证服务健康 ==="
  wait_healthy 90
}

cmd_restore() {
  local backup_file="${1:-}"
  if [[ -z "$backup_file" || ! -f "$backup_file" ]]; then
    echo "[ERROR] 用法: bash deploy.sh restore <备份文件.sql.gz>" >&2
    exit 1
  fi
  gzip -t "$backup_file"
  local pg_cid
  pg_cid="$(dc ps -q postgres 2>/dev/null || true)"
  if [[ -z "$pg_cid" ]]; then
    echo "[ERROR] postgres 容器未运行，请先启动 postgres（docker compose up -d postgres）。" >&2
    exit 1
  fi
  echo "[INFO] 暂停 app 容器避免恢复期间并发写入..."
  dc stop app || true
  echo "[INFO] 正在恢复数据库 <- ${backup_file} ..."
  gunzip -c "$backup_file" | docker exec -i "$pg_cid" psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" >/dev/null
  echo "[INFO] 重新启动 app 容器..."
  dc start app
  wait_healthy 90
}

cmd_status() {
  dc ps
  echo "--- 容器资源占用 ---"
  local cids
  cids="$(dc ps -q 2>/dev/null || true)"
  if [[ -n "$cids" ]]; then
    # shellcheck disable=SC2086
    docker stats --no-stream $cids
  fi
  echo "--- HTTP 探活 ---"
  curl -fsS -m 3 "http://127.0.0.1:${API_PORT}/healthz" && echo "  [API :${API_PORT} OK]" || echo "  [API :${API_PORT} FAIL]"
  if [[ "${CONSOLE_ENABLED}" == "true" ]]; then
    curl -fsS -m 3 "http://127.0.0.1:${CONSOLE_PORT}/healthz" && echo "  [CONSOLE :${CONSOLE_PORT} OK]" || echo "  [CONSOLE :${CONSOLE_PORT} FAIL]"
  fi
}

cmd_logs() {
  local target="${1:-supervisor}"
  case "$target" in
    docker)
      dc logs --tail 200 -f app
      ;;
    postgres)
      dc logs --tail 200 -f postgres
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
      echo "[ERROR] 未知日志目标: $target（可选: supervisor|api|worker|qa-worker|sender|console|postgres|docker）" >&2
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
  restart)  dc restart app && wait_healthy 90 ;;
  down)     echo "[INFO] 停止并移除容器（宿主机数据目录 ${DATA_DIR} 保持完整不删）..."; dc down ;;
  *)        echo "[ERROR] 未知命令: $CMD" >&2; usage; exit 1 ;;
esac
