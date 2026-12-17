#!/usr/bin/env bash
set -euo pipefail

# Linux/Docker-only (PLAT-M08): on Windows use the native MT5 terminal
# (first_install.py provision_mt5 windows branch), never this script.
if [ "$(uname -s)" != "Linux" ]; then
  echo "mt5_container.sh is Linux/Docker-only; on Windows use the native MT5 terminal." >&2
  exit 3
fi

NAME="${FOREX_AI_MT5_CONTAINER_NAME:-forex-mt5}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
ENTRYPOINT_HELPER="$PROJECT_ROOT/scripts/mt5_container_entrypoint.sh"
PINNED_IMAGE="$(tr -d '\r\n' < "$PROJECT_ROOT/config/mt5_image.txt")"
IMAGE="${FOREX_AI_MT5_IMAGE:-$PINNED_IMAGE}"
HOME_DIR="${HOME:-/tmp}"
CONFIG_DIR="${FOREX_AI_CONFIG_DIR:-$HOME_DIR/.config/forex-ai}"
UI_PASSWORD_FILE="${FOREX_AI_UI_PASSWORD_FILE:-$CONFIG_DIR/mt5_ui_password}"
EXECUTION_ENV_FILE="${FOREX_AI_EXECUTION_ENV:-$CONFIG_DIR/execution.env}"
BIND_IP="${FOREX_AI_BIND_IP:-127.0.0.1}"
WINE_VOLUME="${FOREX_AI_MT5_VOLUME:-forex-mt5-wineprefix}"
WINE_MOUNT="${FOREX_AI_MT5_WINE_MOUNT:-/opt/wineprefix}"
MT5_PORT="${FOREX_AI_MT5_PORT:-18812}"
UI_PORT="${FOREX_AI_MT5_UI_PORT:-8080}"
VNC_PORT="${FOREX_AI_MT5_VNC_PORT:-5901}"
ENTRYPOINT_MODE="${FOREX_AI_MT5_ENTRYPOINT_MODE:-auto}"
MEMORY_LIMIT="${FOREX_AI_MT5_MEMORY_LIMIT:-2g}"
PIDS_LIMIT="${FOREX_AI_MT5_PIDS_LIMIT:-256}"
NOVNC_HOST="${FOREX_AI_NOVNC_HOST:-127.0.0.1}"

_read_env_val() {
  local key="$1"
  local file="$2"
  [ -f "$file" ] || return 0
  awk -v key="$key" 'index($0, key "=")==1 {value=substr($0,length(key)+2); sub(/\r$/, "", value)} END {if (value!="") print value}' "$file"
}

_require_docker() {
  if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
    echo "DOCKER_DAEMON_UNREACHABLE: cannot reach Docker daemon (check docker service, docker group membership, or DOCKER_HOST for rootless Docker)" >&2
    exit 4
  fi
}

_resolve_entrypoint_mode() {
  case "$ENTRYPOINT_MODE" in
    lprett-wrapper)
      printf '%s\n' "lprett-wrapper"
      ;;
    image-default)
      printf '%s\n' "image-default"
      ;;
    auto)
      case "$IMAGE" in
        *mt5linux*|*MT5LINUX*)
          printf '%s\n' "lprett-wrapper"
          ;;
        *)
          printf '%s\n' "image-default"
          ;;
      esac
      ;;
    *)
      echo "Invalid FOREX_AI_MT5_ENTRYPOINT_MODE: $ENTRYPOINT_MODE (expected auto, lprett-wrapper, or image-default)" >&2
      exit 2
      ;;
  esac
}

_create_and_start_container() {
  local resolved_mode
  resolved_mode="$(_resolve_entrypoint_mode)"
  test -s "$UI_PASSWORD_FILE" || { echo "Missing $UI_PASSWORD_FILE" >&2; exit 2; }
  local pw
  pw=$(cat "$UI_PASSWORD_FILE")
  if [ "$resolved_mode" = "lprett-wrapper" ]; then
    test -s "$ENTRYPOINT_HELPER" || { echo "Missing $ENTRYPOINT_HELPER" >&2; exit 3; }
  fi
  local mt5_acc_login mt5_acc_server mt5_acc_password secret_env_file
  mt5_acc_login="${MT5_LOGIN:-$(_read_env_val MT5_LOGIN "$EXECUTION_ENV_FILE")}"
  mt5_acc_server="${MT5_SERVER:-$(_read_env_val MT5_SERVER "$EXECUTION_ENV_FILE")}"
  mt5_acc_password="${MT5_PASSWORD:-$(_read_env_val MT5_PASSWORD "$EXECUTION_ENV_FILE")}"
  secret_env_file="$(umask 077 && mktemp)"
  trap 'rm -f "${secret_env_file:-}"' EXIT
  {
    printf 'UI_PASSWORD=%s\n' "$pw"
    if [ -n "$mt5_acc_login" ]; then printf 'LOGIN=%s\nMT5_LOGIN=%s\n' "$mt5_acc_login" "$mt5_acc_login"; fi
    if [ -n "$mt5_acc_server" ]; then printf 'SERVER=%s\nMT5_SERVER=%s\n' "$mt5_acc_server" "$mt5_acc_server"; fi
    if [ -n "$mt5_acc_password" ]; then printf 'PASSWORD=%s\nMT5_PASSWORD=%s\n' "$mt5_acc_password" "$mt5_acc_password"; fi
  } > "$secret_env_file"
  docker volume create "$WINE_VOLUME" >/dev/null
  local limit_args=()
  if [ -n "$MEMORY_LIMIT" ] && [ "$MEMORY_LIMIT" != "none" ] && [ "$MEMORY_LIMIT" != "0" ]; then
    limit_args+=(--memory "$MEMORY_LIMIT")
  fi
  if [ -n "$PIDS_LIMIT" ] && [ "$PIDS_LIMIT" != "none" ] && [ "$PIDS_LIMIT" != "0" ]; then
    limit_args+=(--pids-limit "$PIDS_LIMIT")
  fi
  if [ "$resolved_mode" = "lprett-wrapper" ]; then
    docker create \
      --name "$NAME" \
      --restart unless-stopped \
      "${limit_args[@]}" \
      -v "$WINE_VOLUME:$WINE_MOUNT" \
      -p "127.0.0.1:$MT5_PORT:18812" \
      -p "$BIND_IP:$UI_PORT:8080" \
      -p "$BIND_IP:$VNC_PORT:5901" \
      -e NOVNC_HOST="$NOVNC_HOST" \
      --env-file "$secret_env_file" \
      --entrypoint /bin/sh \
      "$IMAGE" /opt/forex-mt5-entrypoint.sh >/dev/null
    rm -f "$secret_env_file"
    docker cp "$ENTRYPOINT_HELPER" "$NAME:/opt/forex-mt5-entrypoint.sh"
  else
    docker create \
      --name "$NAME" \
      --restart unless-stopped \
      "${limit_args[@]}" \
      -v "$WINE_VOLUME:$WINE_MOUNT" \
      -p "127.0.0.1:$MT5_PORT:18812" \
      -p "$BIND_IP:$UI_PORT:8080" \
      -p "$BIND_IP:$VNC_PORT:5901" \
      -e NOVNC_HOST="$NOVNC_HOST" \
      --env-file "$secret_env_file" \
      "$IMAGE" >/dev/null
    rm -f "$secret_env_file"
  fi
  docker start "$NAME"
}

case "${1:-status}" in
  start)
    _require_docker
    if docker ps --format '{{.Names}}' | grep -qx "$NAME"; then
      echo "$NAME already running"
      exit 0
    fi
    if docker ps -a --format '{{.Names}}' | grep -qx "$NAME"; then
      docker start "$NAME"
      exit 0
    fi
    _create_and_start_container
    ;;
  recreate)
    _require_docker
    # Remove only the container; preserve $WINE_VOLUME across image/entrypoint updates.
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    _create_and_start_container
    ;;
  stop)
    _require_docker
    docker stop "$NAME"
    ;;
  restart)
    _require_docker
    docker restart "$NAME"
    ;;
  logs)
    _require_docker
    docker logs --tail "${2:-100}" "$NAME"
    ;;
  status)
    _require_docker
    docker ps -a --filter "name=^/${NAME}$" --format 'name={{.Names}} status={{.Status}} ports={{.Ports}}'
    ;;
  doctor)
    _require_docker
    resolved_mode="$(_resolve_entrypoint_mode)"
    printf 'container=%s\n' "$NAME"
    printf 'configured_image=%s\n' "$IMAGE"
    printf 'entrypoint_mode=%s\n' "$resolved_mode"
    printf 'volume=%s\n' "$WINE_VOLUME"
    printf 'wine_mount=%s\n' "$WINE_MOUNT"
    printf 'memory_limit=%s\n' "$MEMORY_LIMIT"
    printf 'pids_limit=%s\n' "$PIDS_LIMIT"
    printf 'ports=127.0.0.1:%s,%s:%s,%s:%s\n' "$MT5_PORT" "$BIND_IP" "$UI_PORT" "$BIND_IP" "$VNC_PORT"
    if docker ps -a --format '{{.Names}}' | grep -qx "$NAME"; then
      running_image="$(docker inspect -f '{{.Config.Image}}' "$NAME" 2>/dev/null || echo unknown)"
      container_status="$(docker inspect -f '{{.State.Status}}' "$NAME" 2>/dev/null || echo unknown)"
      printf 'running_image=%s\n' "$running_image"
      printf 'status=%s\n' "$container_status"
      if [ "$container_status" = "running" ]; then
        wine_ver="$(docker exec "$NAME" wine --version 2>/dev/null | head -n 1 || echo unavailable)"
        printf 'wine_version=%s\n' "${wine_ver:-unavailable}"
        # Match comm, not command lines (which include the diagnostic itself).
        term_count="$(docker exec "$NAME" sh -c 'pgrep -xc terminal64.exe || test $? = 1' 2>/dev/null)" || term_count=unknown
        case "$term_count" in
          0) term_state=absent ;;
          1) term_state=single ;;
          ''|*[!0-9]*) term_state=unknown; term_count=unknown ;;
          *) term_state=multiple ;;
        esac
        printf 'terminal64_procs=%s\nterminal64_state=%s\n' "$term_count" "$term_state"
      else
        printf 'wine_version=not-running\n'
        printf 'terminal64_procs=0\n'
      fi
    else
      printf 'status=absent\n'
    fi
    ;;
  *)
    echo "Usage: $0 {start|stop|restart|recreate|logs [N]|status|doctor}" >&2
    exit 2
    ;;
esac
