#!/usr/bin/env bash
# 南航航前协作 AI 平台 — 内网生产运维辅助脚本（纯外接 OceanBase / MySQL 8.0 单应用容器）
# 本交付包仅运行一体化应用容器（app），外接内网 OceanBase（OBProxy 2881 MySQL 兼容协议）或外部 MySQL 8.0。
# 所有目录路径均支持通过命令行参数或 .env 由运维自主决定，默认不强行写死系统路径。
# 用法示例：
#   bash deploy.sh --data-dir /data/preflight --log-dir /var/log/preflight check
#   bash deploy.sh --no-mkdir up
#   bash deploy.sh --no-mkdir upgrade --sync-config ./nanhang-preflight-ai-v2.0.0-offline v2.0.0
#   bash deploy.sh logs api

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_FILE="${SCRIPT_DIR}/docker-compose.yaml"
ENV_FILE="${SCRIPT_DIR}/.env"
OVERRIDE_DATA_DIR=""
OVERRIDE_LOG_DIR=""
NO_MKDIR=0

usage() {
  cat <<'EOF'
用法: bash deploy.sh [全局参数] <命令> [命令参数]

全局参数（均可选，用于覆盖 .env 中的目录设置）:
  --env-file <路径>      指定 .env 文件路径（默认：脚本同目录 .env）
  --data-dir <路径>      覆盖 DATA_DIR（宿主机数据目录，仅使用 ${DATA_DIR}/console）
  --log-dir <路径>       覆盖 LOG_DIR（宿主机滚动排查日志目录）
  --no-mkdir             严格不自动建目录/改权限，仅校验运维已手工建好的目录

命令:
  check                  部署前环境、外接数据库配置（自动脱敏）、目录与编排预检（只读）
  load [镜像目录或tar]    加载离线 Docker 应用镜像包（默认加载 ./images/*.tar）
  up                     启动应用容器（app，外接 OceanBase / MySQL 8.0）并等待健康
  upgrade [--sync-config] <tar或目录> [版本]
                         无损升级应用（加载新镜像 -> 可选同步 compose/config 但永不覆盖 .env -> 重建 app -> 健康检查）
  status                 查看容器状态、端口映射、资源占用与 /healthz
  logs [服务名]          查看日志（可选: supervisor|api|worker|qa-worker|sender|console|docker）
  restart                重建并重启 app 容器以应用 .env / config.prod.yaml 新配置（不动外部数据库，不丢数据）
  down                   停止并移除容器（绝不加 -v，绝不删除宿主机数据目录）
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --env-file)
      [[ $# -ge 2 && -n "$2" ]] || { echo "[ERROR] 参数 --env-file 缺少路径值。" >&2; exit 1; }
      ENV_FILE="$2"; shift 2 ;;
    --data-dir)
      [[ $# -ge 2 && -n "$2" ]] || { echo "[ERROR] 参数 --data-dir 缺少路径值。" >&2; exit 1; }
      OVERRIDE_DATA_DIR="$2"; shift 2 ;;
    --log-dir)
      [[ $# -ge 2 && -n "$2" ]] || { echo "[ERROR] 参数 --log-dir 缺少路径值。" >&2; exit 1; }
      OVERRIDE_LOG_DIR="$2"; shift 2 ;;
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

strip_url_userinfo() {
  local raw="${1:-}"
  if [[ -z "$raw" ]]; then
    echo "<未配置>"
    return 0
  fi
  printf '%s\n' "$raw" | sed -E 's|^([a-zA-Z0-9+._-]+://)[^/]*@|\1|'
}

is_truthy() {
  local raw
  raw="$(printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]')"
  case "$raw" in
    true|1|yes|on) return 0 ;;
    *)             return 1 ;;
  esac
}

warn_legacy_postgres() {
  local legacy_pg
  legacy_pg="$(docker ps -a --format '{{.Names}}\t{{.Image}}\t{{.Status}}' 2>/dev/null | grep -iE 'postgres|pgvector' || true)"
  if [[ -n "$legacy_pg" ]]; then
    echo "[WARN] 检测到宿主机存在旧版 PostgreSQL 容器（当前架构已全面切换为外接 OceanBase / MySQL 8.0）："
    printf '       %s\n' "$legacy_pg"
    echo "       如需彻底清理旧 PG 容器、镜像与数据目录，请确认新库验证通过后按部署手册《彻底清理旧 PostgreSQL》章节操作。"
  fi
}

database_url_issue() {
  local url="${DATABASE_URL:-}"
  if [[ -z "$url" ]]; then
    echo "DATABASE_URL 为空，请在 ${ENV_FILE} 中配置外接 OceanBase（2881）或 MySQL 8.0（3306）连接串。"
    return 0
  fi
  if [[ "$url" =~ @mysql(:|/) ]]; then
    echo "DATABASE_URL 仍指向已移除的旧版内置容器 mysql:3306，请改为外接 OceanBase（2881）或外部 MySQL 8.0 连接串。"
    return 0
  fi
  if [[ "$url" == *"REPLACE_WITH_DB_PASSWORD"* || "$url" == *"YOUR_PASSWORD"* ]]; then
    echo "DATABASE_URL 仍包含示例占位密码，请替换为真实外接 OceanBase / MySQL 8.0 凭据后再启动。"
    return 0
  fi
  return 1
}

service_token_issue() {
  if is_truthy "${AUTH_DISABLED:-false}"; then
    return 1
  fi
  local tok="${SERVICE_TOKEN:-}"
  if [[ -z "$tok" || "$tok" == "REPLACE_WITH_SERVICE_TOKEN" || "$tok" == "YOUR_SERVICE_TOKEN" ]]; then
    echo "AUTH_DISABLED!=true 时必须在 ${ENV_FILE} 中配置高熵随机 SERVICE_TOKEN（禁止留空或保留占位值 REPLACE_WITH_SERVICE_TOKEN / YOUR_SERVICE_TOKEN）。"
    return 0
  fi
  return 1
}

console_password_issue() {
  if ! is_truthy "${CONSOLE_ENABLED:-true}"; then
    return 1
  fi
  if is_truthy "${CONSOLE_ALLOW_ANONYMOUS:-false}"; then
    return 1
  fi
  local pw="${CONSOLE_ACCESS_PASSWORD:-}"
  if [[ -z "$pw" || "$pw" == "REPLACE_WITH_CONSOLE_PASSWORD" ]]; then
    echo "CONSOLE_ENABLED=true 且未开启 CONSOLE_ALLOW_ANONYMOUS=true，请在 ${ENV_FILE} 中配置高强度 CONSOLE_ACCESS_PASSWORD（禁止留空或保留占位值 REPLACE_WITH_CONSOLE_PASSWORD）。"
    return 0
  fi
  return 1
}

read_env_var() {
  local key="$1"
  local file="${2:-$ENV_FILE}"
  awk -v target="$key" '
    {
      line = $0
      sub(/\r$/, "", line)
      sub(/^[[:space:]]+/, "", line)
      if (line == "" || substr(line, 1, 1) == "#") next
      if (line ~ /^export[[:space:]]+/) {
        sub(/^export[[:space:]]+/, "", line)
      }
      eq = index(line, "=")
      if (eq == 0) next
      k = substr(line, 1, eq - 1)
      sub(/[[:space:]]+$/, "", k)
      if (k != target) next
      raw_v = substr(line, eq + 1)
      v = raw_v
      sub(/^[[:space:]]+/, "", v)
      if (substr(v, 1, 1) == "\047") {
        rest = substr(v, 2)
        endq = index(rest, "\047")
        if (endq > 0) {
          v = substr(rest, 1, endq - 1)
        } else {
          v = rest
        }
      } else if (substr(v, 1, 1) == "\"") {
        rest = substr(v, 2)
        out = ""
        escaped = 0
        n = length(rest)
        for (i = 1; i <= n; i++) {
          ch = substr(rest, i, 1)
          if (escaped) {
            if (ch == "\"" || ch == "\\" || ch == "$") {
              out = out ch
            } else if (ch == "n") {
              out = out "\n"
            } else if (ch == "t") {
              out = out "\t"
            } else {
              out = out "\\" ch
            }
            escaped = 0
          } else if (ch == "\\") {
            escaped = 1
          } else if (ch == "\"") {
            break
          } else {
            out = out ch
          }
        }
        v = out
      } else {
        if (raw_v ~ /^[[:space:]]+#/) {
          v = ""
        } else {
          sub(/[[:space:]]+#.*$/, "", v)
          sub(/[[:space:]]+$/, "", v)
        }
      }
      val = v
      found = 1
    }
    END {
      if (found) printf "%s", val
    }
  ' "$file"
}

validate_safe_dir() {
  local label="$1"
  local raw="${2:-}"
  if [[ -z "$raw" ]]; then
    echo "[ERROR] ${label} 路径为空，拒绝执行目录与权限操作。" >&2
    exit 1
  fi
  if [[ "$raw" == *$'\n'* || "$raw" == *$'\r'* ]]; then
    echo "[ERROR] ${label} 路径包含非法控制字符，拒绝操作。" >&2
    exit 1
  fi
  if [[ "$raw" != /* ]]; then
    echo "[ERROR] ${label} 必须为绝对路径（当前: ${raw}），拒绝执行目录与权限操作。" >&2
    exit 1
  fi
  if [[ "$raw" =~ (^|/)\.\.(/|$) ]]; then
    echo "[ERROR] ${label} 包含非法上级目录跳转 '..'（当前: ${raw}），拒绝操作。" >&2
    exit 1
  fi
  if [[ "$raw" =~ (^|/)\.(/|$) ]]; then
    echo "[ERROR] ${label} 包含非法当前目录段 '.'（当前: ${raw}），拒绝操作。" >&2
    exit 1
  fi
  local norm
  norm="$(printf '%s' "$raw" | sed -E 's|/+|/|g; s|/$||')"
  [[ -z "$norm" ]] && norm="/"
  if [[ -L "$norm" ]]; then
    echo "[ERROR] ${label} 不能为符号链接（${norm}），拒绝执行目录与权限操作。" >&2
    exit 1
  fi
  local probe="$norm"
  local tail=""
  while [[ "$probe" != "/" && ! -e "$probe" && ! -L "$probe" ]]; do
    tail="/${probe##*/}${tail}"
    probe="${probe%/*}"
    [[ -z "$probe" ]] && probe="/"
  done
  if [[ -L "$probe" && ! -e "$probe" ]]; then
    echo "[ERROR] ${label} 祖先路径包含悬空符号链接（${probe}），拒绝执行目录与权限操作。" >&2
    exit 1
  fi
  local resolved="$norm"
  if [[ "$probe" != "/" ]]; then
    local real_base=""
    if command -v readlink >/dev/null 2>&1; then
      real_base="$(readlink -f "$probe" 2>/dev/null || true)"
    fi
    if [[ -z "$real_base" && -d "$probe" ]]; then
      real_base="$(cd -P -- "$probe" 2>/dev/null && pwd -P || true)"
    fi
    if [[ -L "$probe" && -z "$real_base" ]]; then
      echo "[ERROR] ${label} 无法解析符号链接目标（${probe}），拒绝执行目录与权限操作。" >&2
      exit 1
    fi
    if [[ -n "$real_base" ]]; then
      real_base="${real_base%/}"
      [[ -z "$real_base" ]] && real_base="/"
      if [[ "$real_base" == "/" ]]; then
        resolved="${tail:-/}"
      else
        resolved="${real_base}${tail}"
      fi
    fi
  fi
  local candidate
  for candidate in "$norm" "$resolved"; do
    case "$candidate" in
      /|/var|/var/log|/var/lib|/etc|/etc/*|/usr|/usr/*|/root|/root/*|\
      /bin|/bin/*|/sbin|/sbin/*|/lib|/lib/*|/lib64|/lib64/*|\
      /boot|/boot/*|/dev|/dev/*|/proc|/proc/*|/sys|/sys/*|\
      /run|/home|/opt|/tmp|/srv|/mnt|/media)
        echo "[ERROR] ${label} 指向系统关键目录或受保护路径（${candidate}），严禁执行 mkdir/chown -R/chmod 操作！" >&2
        exit 1
        ;;
    esac
  done
}

load_env() {
  if [[ ! -f "$ENV_FILE" ]]; then
    echo "[ERROR] 未找到配置文件: $ENV_FILE" >&2
    echo "        请先复制 .env.example 为 .env 并填入外接 DATABASE_URL 与 HIAGENT_API_KEY 等配置。" >&2
    exit 1
  fi

  local env_data_dir env_log_dir env_api_port env_console_port env_console_enabled
  local env_app_image env_app_version
  env_data_dir="$(read_env_var DATA_DIR "$ENV_FILE")"
  env_log_dir="$(read_env_var LOG_DIR "$ENV_FILE")"
  env_api_port="$(read_env_var API_PORT "$ENV_FILE")"
  env_console_port="$(read_env_var CONSOLE_PORT "$ENV_FILE")"
  env_console_enabled="$(read_env_var CONSOLE_ENABLED "$ENV_FILE")"
  env_app_image="$(read_env_var APP_IMAGE "$ENV_FILE")"
  env_app_version="$(read_env_var APP_VERSION "$ENV_FILE")"

  DATABASE_URL="$(read_env_var DATABASE_URL "$ENV_FILE")"
  HIAGENT_BASE_URL="$(read_env_var HIAGENT_BASE_URL "$ENV_FILE")"
  HIAGENT_API_KEY="$(read_env_var HIAGENT_API_KEY "$ENV_FILE")"
  AUTH_DISABLED="$(read_env_var AUTH_DISABLED "$ENV_FILE")"
  AUTH_DISABLED="${AUTH_DISABLED:-false}"
  SERVICE_TOKEN="$(read_env_var SERVICE_TOKEN "$ENV_FILE")"
  CONSOLE_ACCESS_PASSWORD="$(read_env_var CONSOLE_ACCESS_PASSWORD "$ENV_FILE")"
  CONSOLE_ALLOW_ANONYMOUS="$(read_env_var CONSOLE_ALLOW_ANONYMOUS "$ENV_FILE")"
  CONSOLE_ALLOW_ANONYMOUS="${CONSOLE_ALLOW_ANONYMOUS:-false}"

  DATA_DIR="${OVERRIDE_DATA_DIR:-${env_data_dir:-./data}}"
  LOG_DIR="${OVERRIDE_LOG_DIR:-${env_log_dir:-./logs}}"
  API_PORT="${env_api_port:-18117}"
  CONSOLE_PORT="${env_console_port:-18118}"
  CONSOLE_ENABLED="${env_console_enabled:-true}"
  APP_IMAGE="${env_app_image:-nanhang-preflight-ai}"
  APP_VERSION="${env_app_version:-v2.1.2}"

  if [[ "$DATA_DIR" =~ (^|/)\.\.(/|$) ]]; then
    echo "[ERROR] DATA_DIR 包含非法路径跳转 '..': ${DATA_DIR}" >&2
    exit 1
  fi
  if [[ "$LOG_DIR" =~ (^|/)\.\.(/|$) ]]; then
    echo "[ERROR] LOG_DIR 包含非法路径跳转 '..': ${LOG_DIR}" >&2
    exit 1
  fi

  # 将相对路径规范为基于 ENV_FILE 所在目录的绝对路径
  local env_dir
  env_dir="$(cd "$(dirname "$ENV_FILE")" && pwd)"
  [[ "$DATA_DIR" != /* ]] && DATA_DIR="${env_dir}/${DATA_DIR#./}"
  [[ "$LOG_DIR" != /* ]] && LOG_DIR="${env_dir}/${LOG_DIR#./}"

  export DATA_DIR LOG_DIR API_PORT CONSOLE_PORT CONSOLE_ENABLED APP_IMAGE APP_VERSION
}

dc() {
  "${COMPOSE_BIN[@]}" --env-file "$ENV_FILE" -f "$COMPOSE_FILE" "$@"
}

required_dirs() {
  printf '%s\n' "${DATA_DIR}/console" "${LOG_DIR}"
}

ensure_dirs() {
  validate_safe_dir "DATA_DIR" "${DATA_DIR}"
  validate_safe_dir "DATA_DIR/console" "${DATA_DIR}/console"
  validate_safe_dir "LOG_DIR" "${LOG_DIR}"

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
  # 应用容器以 UID/GID 10001 运行，确保 console 与 logs 目录对其可写（避免 777；使用 -hR / -P 防止符号链接穿越）
  if [[ "$(id -u)" -eq 0 ]]; then
    chown -hR 10001:10001 "${DATA_DIR}/console" "${LOG_DIR}"
    chmod 0750 "${DATA_DIR}/console" "${LOG_DIR}" 2>/dev/null || true
  elif command -v setfacl >/dev/null 2>&1; then
    chmod 0750 "${DATA_DIR}/console" "${LOG_DIR}" 2>/dev/null || true
    if setfacl -R -P -m u:10001:rwx,m::rwx "${DATA_DIR}/console" "${LOG_DIR}" 2>/dev/null; then
      setfacl -d -m u:10001:rwx,m::rwx "${DATA_DIR}/console" "${LOG_DIR}" 2>/dev/null || true
    else
      chmod 0770 "${DATA_DIR}/console" "${LOG_DIR}" 2>/dev/null || true
      echo "[WARN] 非 root 执行且 setfacl 不可用，已将 ${DATA_DIR}/console 与 ${LOG_DIR} 权限设为 0770；若容器 UID 10001 无写权限，请由管理员执行 chown -hR 10001:10001 或使用 --no-mkdir 预配置。" >&2
    fi
  else
    chmod 0770 "${DATA_DIR}/console" "${LOG_DIR}" 2>/dev/null || true
    echo "[WARN] 非 root 执行且未启用 setfacl，已将 ${DATA_DIR}/console 与 ${LOG_DIR} 权限设为 0770；若容器 UID 10001 无写权限，请由管理员执行 chown -hR 10001:10001 或使用 --no-mkdir 预配置。" >&2
  fi
}

wait_healthy() {
  local timeout="${1:-120}"
  local elapsed=0
  echo "[INFO] 等待应用容器（app，外接 OceanBase / MySQL 8.0）启动并通过健康检查（最长 ${timeout}s）..."

  local app_status="starting"
  while [[ "$elapsed" -lt "$timeout" ]]; do
    local app_id
    app_id="$(dc ps -q app 2>/dev/null || true)"
    app_status="starting"
    if [[ -n "$app_id" ]]; then
      app_status="$(docker inspect -f '{{.State.Health.Status}}' "$app_id" 2>/dev/null || echo 'starting')"
    fi

    if [[ "$app_status" == "healthy" ]]; then
      echo "[OK] 应用容器（app）已 healthy！"
      echo "     算法 HTTP API  : http://127.0.0.1:${API_PORT}/healthz"
      if [[ "${CONSOLE_ENABLED}" == "true" ]]; then
        echo "     测试控制台 UI  : http://127.0.0.1:${CONSOLE_PORT}"
      fi
      echo "     外接数据库     : $(redact_database_url "${DATABASE_URL}")"
      echo "     宿主机日志目录 : ${LOG_DIR}"
      return 0
    fi

    sleep 3
    elapsed=$((elapsed + 3))
  done

  echo "[ERROR] 等待超时（app=${app_status:-unknown}），请检查外接 OceanBase/MySQL 连通性与日志：" >&2
  echo "        bash deploy.sh logs supervisor" >&2
  echo "        bash deploy.sh logs docker" >&2
  return 1
}

cmd_check() {
  echo "=== 1. Docker / Compose 环境 ==="
  docker --version
  "${COMPOSE_BIN[@]}" version
  echo "=== 2. 关键配置检查（已自动脱敏） ==="
  echo "  ENV_FILE         = ${ENV_FILE}"
  echo "  DEPLOY_ARCH      = external-db-only（仅 app 容器，外接 OceanBase / MySQL 8.0）"
  echo "  DATABASE_URL     = $(redact_database_url "${DATABASE_URL}")"
  echo "  APP_IMAGE        = ${APP_IMAGE}:${APP_VERSION}"
  echo "  API_PORT         = ${API_PORT}"
  echo "  CONSOLE_PORT     = ${CONSOLE_PORT} (CONSOLE_ENABLED=${CONSOLE_ENABLED})"
  echo "  DATA_DIR         = ${DATA_DIR}"
  echo "  LOG_DIR          = ${LOG_DIR}"
  echo "  HIAGENT_BASE_URL = $(strip_url_userinfo "${HIAGENT_BASE_URL:-}")"
  echo "  AUTH_DISABLED    = ${AUTH_DISABLED:-false}"
  local tok_issue
  if tok_issue="$(service_token_issue)"; then
    echo "  [WARN] ${tok_issue}"
  elif [[ -n "${SERVICE_TOKEN:-}" ]]; then
    echo "  SERVICE_TOKEN    = <已配置，长度 ${#SERVICE_TOKEN}>"
  fi
  local pw_issue
  if pw_issue="$(console_password_issue)"; then
    echo "  [WARN] ${pw_issue}"
  elif [[ -n "${CONSOLE_ACCESS_PASSWORD:-}" ]]; then
    echo "  CONSOLE_PASSWORD = <已配置，长度 ${#CONSOLE_ACCESS_PASSWORD}>"
  fi
  if [[ -z "${HIAGENT_API_KEY:-}" || "${HIAGENT_API_KEY:-}" == "REPLACE_WITH_YOUR_HIAGENT_API_KEY" ]]; then
    echo "  [WARN] HIAGENT_API_KEY 尚未填写或仍为占位值！"
  else
    echo "  HIAGENT_API_KEY  = <已配置，长度 ${#HIAGENT_API_KEY}>"
  fi
  local db_issue
  if db_issue="$(database_url_issue)"; then
    echo "  [WARN] ${db_issue}"
  fi
  warn_legacy_postgres
  echo "=== 3. 目录安全性、存在性与磁盘空间 ==="
  validate_safe_dir "DATA_DIR" "${DATA_DIR}"
  validate_safe_dir "DATA_DIR/console" "${DATA_DIR}/console"
  validate_safe_dir "LOG_DIR" "${LOG_DIR}"
  while IFS= read -r d; do
    if [[ -d "$d" ]]; then
      echo "  [OK] 目录存在: $d"
    else
      echo "  [INFO] 目录待建: $d（执行 up 时将按规则创建，或由运维预先创建）"
    fi
  done < <(required_dirs)
  df -h "${SCRIPT_DIR}" | tail -n 1
  echo "=== 4. 校验 docker-compose.yaml 渲染 ==="
  dc config -q && echo "  [OK] docker-compose.yaml 校验通过（纯外接数据库单应用容器）"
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
  echo "[INFO] 当前为纯外接 OceanBase / MySQL 8.0 架构（无内置数据库容器），跳过本地备份；请由内网 DBA 侧执行数据库快照备份。"
}

cmd_restore() {
  echo "[ERROR] 当前为纯外接 OceanBase / MySQL 8.0 架构（无内置数据库容器），禁止通过本地脚本执行数据库恢复，请联系内网 DBA 在目标数据库侧恢复。" >&2
  exit 1
}

cmd_up() {
  local db_issue tok_issue pw_issue
  if db_issue="$(database_url_issue)"; then
    echo "[ERROR] ${db_issue}" >&2
    exit 1
  fi
  if tok_issue="$(service_token_issue)"; then
    echo "[ERROR] ${tok_issue}" >&2
    exit 1
  fi
  if pw_issue="$(console_password_issue)"; then
    echo "[ERROR] ${pw_issue}" >&2
    exit 1
  fi

  warn_legacy_postgres

  if [[ -d "${SCRIPT_DIR}/images" ]] && ! docker image inspect "${APP_IMAGE}:${APP_VERSION}" >/dev/null 2>&1; then
    cmd_load "${SCRIPT_DIR}/images"
  fi

  ensure_dirs
  echo "[INFO] 启动应用容器（app，外接 OceanBase / MySQL 8.0；附加 --remove-orphans 清理已停用孤立容器，绝不删除宿主机数据目录）..."
  dc up -d --remove-orphans
  wait_healthy 120
}

SYNCED_CONFIG_DSTS=()
SYNCED_CONFIG_BAKS=()

restore_synced_configs() {
  local i
  for ((i = 0; i < ${#SYNCED_CONFIG_DSTS[@]}; i++)); do
    local dst="${SYNCED_CONFIG_DSTS[$i]}"
    local bak="${SYNCED_CONFIG_BAKS[$i]}"
    if [[ -n "$bak" && -f "$bak" ]]; then
      cp -p "$bak" "$dst"
      echo "[INFO] 回滚已恢复原配置: $(basename "$dst") <- $(basename "$bak")" >&2
    elif [[ -z "$bak" && -f "$dst" ]]; then
      rm -f "$dst"
      echo "[INFO] 回滚已移除新增配置: $(basename "$dst")" >&2
    fi
  done
}

sync_upgrade_configs() {
  local pkg_dir="$1"
  local sync_flag="$2"
  local ts
  ts="$(date +%Y%m%d-%H%M%S)"
  local synced_any=0
  local has_diff=0
  SYNCED_CONFIG_DSTS=()
  SYNCED_CONFIG_BAKS=()

  for fname in docker-compose.yaml config.prod.yaml; do
    local src="${pkg_dir}/${fname}"
    local dst="${SCRIPT_DIR}/${fname}"
    if [[ -f "$src" && "$src" != "$dst" ]]; then
      if [[ ! -f "$dst" ]] || ! cmp -s "$src" "$dst"; then
        has_diff=1
        if [[ "$sync_flag" -eq 1 ]]; then
          if [[ -f "$dst" ]]; then
            local bak="${dst}.bak.${ts}"
            cp -p "$dst" "$bak"
            SYNCED_CONFIG_DSTS+=("$dst")
            SYNCED_CONFIG_BAKS+=("$bak")
            echo "[INFO] 已备份原 ${fname} -> ${fname}.bak.${ts}"
          else
            SYNCED_CONFIG_DSTS+=("$dst")
            SYNCED_CONFIG_BAKS+=("")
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

validate_app_version() {
  local ver="$1"
  if [[ -z "$ver" || ! "$ver" =~ ^[A-Za-z0-9._-]+$ ]]; then
    echo "[ERROR] 非法 APP_VERSION 值: ${ver}" >&2
    exit 1
  fi
}

set_env_app_version() {
  local ver="$1"
  validate_app_version "$ver"
  (
    umask 077
    local env_dir tmp_env
    env_dir="$(dirname "$ENV_FILE")"
    tmp_env="$(mktemp "${env_dir}/.env.tmp.XXXXXX")"
    trap '[[ -n "${tmp_env:-}" ]] && rm -f "$tmp_env"' EXIT
    if grep -q '^APP_VERSION=' "$ENV_FILE"; then
      awk -v ver="$ver" '/^APP_VERSION=/{ print "APP_VERSION=" ver; next } { print }' "$ENV_FILE" > "$tmp_env"
    else
      cat "$ENV_FILE" > "$tmp_env"
      if [[ -s "$tmp_env" ]] && [[ -n "$(tail -c 1 "$tmp_env" 2>/dev/null || true)" ]]; then
        printf '\n' >> "$tmp_env"
      fi
      printf 'APP_VERSION=%s\n' "$ver" >> "$tmp_env"
    fi
    chmod 600 "$tmp_env" 2>/dev/null || true
    mv -f "$tmp_env" "$ENV_FILE"
    tmp_env=""
  )
  chmod 600 "$ENV_FILE" 2>/dev/null || true
  export APP_VERSION="$ver"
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
    echo "[INFO] 自动定位到应用镜像包: ${tar_file}"
  fi
  if [[ -z "$tar_file" || ! -f "$tar_file" ]]; then
    echo "[ERROR] 用法: bash deploy.sh [--no-mkdir] upgrade [--sync-config] <新镜像.tar或升级包目录> [新版本号]" >&2
    exit 1
  fi
  if [[ -n "$new_version" ]]; then
    validate_app_version "$new_version"
  fi

  local db_issue tok_issue pw_issue
  if db_issue="$(database_url_issue)"; then
    echo "[ERROR] 升级前校验失败：${db_issue}" >&2
    exit 1
  fi
  if tok_issue="$(service_token_issue)"; then
    echo "[ERROR] 升级前校验失败：${tok_issue}" >&2
    exit 1
  fi
  if pw_issue="$(console_password_issue)"; then
    echo "[ERROR] 升级前校验失败：${pw_issue}" >&2
    exit 1
  fi

  echo "=== 步骤 1/4: 确认外接 OceanBase / MySQL 8.0 快照已由 DBA 侧完成 ==="

  echo "=== 步骤 2/4: 加载新版本应用镜像 ==="
  local load_out
  load_out="$(docker load -i "$tar_file")"
  echo "$load_out"
  if [[ -z "$new_version" ]]; then
    new_version="$(echo "$load_out" | awk -F':' '/Loaded image:/{print $NF; exit}' | tr -d '[:space:]')"
  fi
  if [[ -n "$new_version" ]]; then
    validate_app_version "$new_version"
  fi

  if [[ -n "$pkg_dir" ]]; then
    sync_upgrade_configs "$pkg_dir" "$sync_config"
  fi

  local PREV_VERSION="${APP_VERSION:-}"
  local env_updated=0
  if [[ -n "$new_version" ]]; then
    echo "=== 步骤 3/4: 更新 ${ENV_FILE} 中 APP_VERSION=${new_version}（升级前版本: ${PREV_VERSION:-<未设置>}）并平滑重建 app 容器（保留既有 .env 业务/HiAgent/数据库配置） ==="
    set_env_app_version "$new_version"
    env_updated=1
  else
    echo "=== 步骤 3/4: 仅重建 app 容器 ==="
  fi

  local upgrade_timeout="${UPGRADE_HEALTH_TIMEOUT:-120}"
  echo "=== 步骤 4/4: 验证服务健康（失败将自动回滚至 ${PREV_VERSION:-原版本}） ==="
  if ! dc up -d --no-deps --force-recreate app || ! wait_healthy "$upgrade_timeout"; then
    local need_rollback=0
    if [[ ${#SYNCED_CONFIG_DSTS[@]} -gt 0 ]]; then
      need_rollback=1
    fi
    if [[ "$env_updated" -eq 1 && -n "$PREV_VERSION" && "$PREV_VERSION" != "$new_version" ]]; then
      need_rollback=1
    fi
    if [[ "$need_rollback" -eq 1 ]]; then
      echo "[WARN] 新版本 APP_VERSION=${new_version:-${APP_VERSION}} 启动或健康检查失败，开始自动回滚至旧版本 APP_VERSION=${PREV_VERSION:-原版本} ..." >&2
      if [[ ${#SYNCED_CONFIG_DSTS[@]} -gt 0 ]]; then
        restore_synced_configs
      fi
      if [[ "$env_updated" -eq 1 && -n "$PREV_VERSION" && "$PREV_VERSION" != "$new_version" ]]; then
        set_env_app_version "$PREV_VERSION"
      fi
      if dc up -d --no-deps --force-recreate app && wait_healthy "$upgrade_timeout"; then
        echo "[OK] 自动回滚成功：已恢复 ${ENV_FILE} 中 APP_VERSION=${PREV_VERSION:-${APP_VERSION}} 与原配置并重建旧版本 app 容器（healthy）。" >&2
      else
        echo "[ERROR] 自动回滚至 APP_VERSION=${PREV_VERSION:-${APP_VERSION}} 后仍未恢复健康，请立即人工排查外接数据库与日志！" >&2
      fi
    fi
    exit 1
  fi
}

cmd_status() {
  echo "--- 当前架构: 纯外接 OceanBase / MySQL 8.0 单应用容器 ---"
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
      echo "[ERROR] 未知日志目标: $target（可选: supervisor|api|worker|qa-worker|sender|console|docker）" >&2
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
  restore)  cmd_restore ;;
  status)   cmd_status ;;
  logs)     cmd_logs "$@" ;;
  restart)  dc up -d --no-deps --force-recreate app && wait_healthy 120 ;;
  down)     echo "[INFO] 停止并移除容器（宿主机数据目录 ${DATA_DIR} 保持完整不删）..."; dc down --remove-orphans ;;
  *)        echo "[ERROR] 未知命令: $CMD" >&2; usage; exit 1 ;;
esac
