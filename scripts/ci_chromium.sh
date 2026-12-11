#!/usr/bin/env bash
# Run from dashboard/ui. Use the browser revision selected by the npm lock.
set -euo pipefail
npx --no-install playwright-core install chromium
browser=$(node -p "require('playwright-core').chromium.executablePath()")
# Hosted runners usually have the shared libraries; provision only if needed.
if ! "$browser" --version; then
  npx --no-install playwright-core install-deps chromium
  "$browser" --version
fi
printf 'CHROMIUM_BIN=%s\n' "$browser" >> "$GITHUB_ENV"
