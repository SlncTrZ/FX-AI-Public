#!/bin/sh
set -eu

# Upstream lprett/mt5linux is not restart-safe as shipped:
# 1) init_wine recreates $WIN_ROOT/server with mkfifo but does not remove stale state.
# 2) apply_mt5_config returns status 1 on non-first-run and main.sh uses set -e.
# Guard each patch so alternative/newer Wine or MT5 images do not crash here.
if [ -f /app/src/automation.sh ] && ! grep -q 'rm -f $WIN_ROOT/server' /app/src/automation.sh; then
  sed -i 's|  mkfifo -m 666 $WIN_ROOT/server|  rm -f $WIN_ROOT/server\n  mkfifo -m 666 $WIN_ROOT/server|' /app/src/automation.sh
fi
if [ -f /app/src/config.sh ]; then
  sed -i 's#  test $FIRST_RUN || return$#  test "$FIRST_RUN" || return 0#' /app/src/config.sh
fi

if [ -f /app/src/main.sh ]; then
  exec /app/src/main.sh "$@"
fi
if [ "$#" -gt 0 ]; then
  exec "$@"
fi

echo "MT5_ENTRYPOINT_UNSUPPORTED_IMAGE: /app/src/main.sh not found; set FOREX_AI_MT5_ENTRYPOINT_MODE=image-default" >&2
exit 1
