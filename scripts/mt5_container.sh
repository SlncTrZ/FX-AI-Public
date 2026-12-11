#!/usr/bin/env bash
set -euo pipefail

# Linux/Docker-only (PLAT-M08): on Windows use the native MT5 terminal
# (first_install.py provision_mt5 windows branch), never this script.
if [ "$(uname -s)" != "Linux" ]; then
  echo "mt5_container.sh is Linux/Docker-only; on Windows use the native MT5 terminal." >&2
  exit 3
fi

NAME="forex-mt5"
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
DETECTED_IP="$(hostname -I 2>/dev/null | cut -d' ' -f1 || true)"
NOVNC_HOST="${FOREX_AI_NOVNC_HOST:-127.0.0.1}"

_read_env_val() {
  local key="$1"
  local file="$2"
  [ -f "$file" ] || return 0
  awk -v key="$key" 'index($0, key "=")==1 {value=substr($0,length(key)+2); sub(/\r$/, "", value)} END {if (value!="") print value}' "$file"
}

case "${1:-status}" in
  start)
    if docker ps --format '{{.Names}}' | grep -qx "$NAME"; then
      echo "$NAME already running"
      exit 0
    fi
    if docker ps -a --format '{{.Names}}' | grep -qx "$NAME"; then
      docker start "$NAME"
      exit 0
    fi
    test -s "$UI_PASSWORD_FILE" || { echo "Missing $UI_PASSWORD_FILE" >&2; exit 2; }
    PW=$(cat "$UI_PASSWORD_FILE")
    test -s "$ENTRYPOINT_HELPER" || { echo "Missing $ENTRYPOINT_HELPER" >&2; exit 3; }
    MT5_ACC_LOGIN="${MT5_LOGIN:-$(_read_env_val MT5_LOGIN "$EXECUTION_ENV_FILE")}"
    MT5_ACC_SERVER="${MT5_SERVER:-$(_read_env_val MT5_SERVER "$EXECUTION_ENV_FILE")}"
    MT5_ACC_PASSWORD="${MT5_PASSWORD:-$(_read_env_val MT5_PASSWORD "$EXECUTION_ENV_FILE")}"
    SECRET_ENV_FILE="$(umask 077 && mktemp)"
    trap 'rm -f "${SECRET_ENV_FILE:-}"' EXIT
    {
      printf 'UI_PASSWORD=%s\n' "$PW"
      if [ -n "$MT5_ACC_LOGIN" ]; then printf 'LOGIN=%s\nMT5_LOGIN=%s\n' "$MT5_ACC_LOGIN" "$MT5_ACC_LOGIN"; fi
      if [ -n "$MT5_ACC_SERVER" ]; then printf 'SERVER=%s\nMT5_SERVER=%s\n' "$MT5_ACC_SERVER" "$MT5_ACC_SERVER"; fi
      if [ -n "$MT5_ACC_PASSWORD" ]; then printf 'PASSWORD=%s\nMT5_PASSWORD=%s\n' "$MT5_ACC_PASSWORD" "$MT5_ACC_PASSWORD"; fi
    } > "$SECRET_ENV_FILE"
    docker volume create "$WINE_VOLUME" >/dev/null
    docker create \
      --name "$NAME" \
      --restart unless-stopped \
      -v "$WINE_VOLUME:/opt/wineprefix" \
      -p 127.0.0.1:18812:18812 \
      -p "$BIND_IP:8080:8080" \
      -p "$BIND_IP:5901:5901" \
      -e NOVNC_HOST="$NOVNC_HOST" \
      --env-file "$SECRET_ENV_FILE" \
      --entrypoint /bin/sh \
      "$IMAGE" /opt/forex-mt5-entrypoint.sh >/dev/null
    rm -f "$SECRET_ENV_FILE"
    docker cp "$ENTRYPOINT_HELPER" "$NAME:/opt/forex-mt5-entrypoint.sh"
    docker start "$NAME"
    ;;
  stop)
    docker stop "$NAME"
    ;;
  restart)
    docker restart "$NAME"
    ;;
  logs)
    docker logs --tail "${2:-100}" "$NAME"
    ;;
  status)
    docker ps -a --filter "name=^/${NAME}$" --format 'name={{.Names}} status={{.Status}} ports={{.Ports}}'
    ;;
  *)
    echo "Usage: $0 {start|stop|restart|logs [N]|status}" >&2
    exit 2
    ;;
esac
