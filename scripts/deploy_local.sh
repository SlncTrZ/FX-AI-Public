#!/usr/bin/env bash
set -euo pipefail

# Production deploy is Linux-only (PLAT-H04). Windows releases go through
# the Python release_bundle.py + first_install.py paths; this script must
# never run under Git Bash/WSL pretending to be a Linux host.
if [ "$(uname -s)" != "Linux" ]; then
  echo "deploy_local.sh is Linux-only; use the Python release path on Windows" >&2
  exit 3
fi

ACTION="${1:-deploy}"
PASSWD_HOME="$(getent passwd "$(id -u)" | cut -d: -f6)"
HOME_DIR="${FOREX_AI_HOME:-${PASSWD_HOME:-${HOME:-/tmp}}}"
SRC="${FOREX_AI_DEV_ROOT:-$PWD}"
RUNTIME_ROOT="${FOREX_AI_RUNTIME_ROOT:-$HOME_DIR/apps/forex-ai}"
RUNTIME_VENV="${FOREX_AI_RUNTIME_VENV:-$HOME_DIR/.venvs/forex-ai-runtime}"
TEST_PYTHON="${FOREX_AI_TEST_PYTHON:-$RUNTIME_VENV/bin/python}"
if [ ! -x "$TEST_PYTHON" ]; then
  TEST_PYTHON="python3"
fi
REQUIRE_SYNC="${FOREX_AI_RELEASE_REQUIRE_SYNC:-1}"
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
DB_PATH="${FOREX_AI_DB_PATH:-$HOME_DIR/.local/share/forex-ai/forex.db}"

bundle() {
  export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
  if [ -S "$XDG_RUNTIME_DIR/bus" ]; then
    export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=$XDG_RUNTIME_DIR/bus}"
  fi
  PYTHONPATH="$SCRIPT_DIR/../src" "$TEST_PYTHON" -B "$SCRIPT_DIR/release_bundle.py" "$@" \
    --home "$HOME_DIR" --runtime-root "$RUNTIME_ROOT" --runtime-venv "$RUNTIME_VENV" --db "$DB_PATH"
}

if [[ "$ACTION" =~ ^(deploy|update|check|status|rollback|resume)$ ]]; then
  STATE_DIR="$HOME_DIR/.local/state/forex-ai"
  mkdir -p -m 0700 "$STATE_DIR"
  exec 8>"$STATE_DIR/release-workflow.lock"
  flock -n 8 || { echo "RELEASE_WORKFLOW_ALREADY_RUNNING" >&2; exit 24; }
fi

case "$ACTION" in
  status|rollback|resume) bundle "$ACTION"; exit 0 ;;
  deploy|update|check) ;;
  *) echo "Usage: $0 {update|deploy|check|rollback|resume|status}" >&2; exit 2 ;;
esac

command -v git >/dev/null
command -v rsync >/dev/null
git -C "$SRC" rev-parse --is-inside-work-tree >/dev/null

DIRTY="$(git -C "$SRC" status --porcelain)"
if [ -n "$DIRTY" ]; then
  echo "Refusing production deploy: source tree is dirty" >&2
  printf '%s\n' "$DIRTY" >&2
  exit 10
fi

# Branch sync or exact published annotated tag for detached release checkouts.
if [ "$REQUIRE_SYNC" = "1" ]; then
  PYTHONPATH="$SRC/src" "$TEST_PYTHON" - "$SRC" <<'PY'
from pathlib import Path
import sys
from forex_ai.release import assert_synced_with_upstream
assert_synced_with_upstream(Path(sys.argv[1]))
PY
fi

# Release identity is an exact, sequential annotated Git tag; a commit SHA
# and a timestamp are provenance only. Fail BEFORE staging or runtime mutation.
RELEASE_TAG="$(PYTHONPATH="$SRC/src" "$TEST_PYTHON" -c \
  'import sys; from pathlib import Path; from forex_ai.versioning import assert_release_tag; print(assert_release_tag(Path(sys.argv[1])))' "$SRC")"
GIT_SHA="$(git -C "$SRC" rev-parse HEAD)"
REMOTE_TAG_SHA="$(git -C "$SRC" ls-remote --tags origin "refs/tags/$RELEASE_TAG^{}" | awk 'NR==1 {print $1}')"
if [ "$REMOTE_TAG_SHA" != "$GIT_SHA" ]; then
  echo "Refusing deploy: annotated tag $RELEASE_TAG missing or different on origin" >&2
  exit 14
fi
test -s "$SRC/requirements.lock" || { echo "Missing requirements.lock" >&2; exit 13; }

if [ "${FOREX_AI_SCHEDULED_UPDATE:-0}" = "1" ]; then
  test "$ACTION" = "update"
  # The last authenticated remote read is above; never pass GitHub credentials
  # to target tests, package installation or broker preflight.
  unset GIT_CONFIG_COUNT GIT_CONFIG_KEY_0 GIT_CONFIG_VALUE_0 GIT_CONFIG_KEY_1 GIT_CONFIG_VALUE_1
fi

# UPDATE is an idempotent, existing-install-only operation. Check the complete
# active aliases and sealed release before doing any build or staging work.
# Deployed code still passes the same production checks as "deploy".
if [ "$ACTION" = "update" ]; then
  UPDATE_DECISION="$("$TEST_PYTHON" -B "$SCRIPT_DIR/update_policy.py" \
    --home "$HOME_DIR" --runtime-root "$RUNTIME_ROOT" \
    --runtime-venv "$RUNTIME_VENV" --tag "$RELEASE_TAG" --sha "$GIT_SHA")"
  if [ "$UPDATE_DECISION" = "ALREADY_CURRENT" ]; then
    echo "UPDATE_ALREADY_CURRENT $RELEASE_TAG"
    exit 0
  fi
  if [ "$UPDATE_DECISION" != "UPDATE_REQUIRED" ]; then
    echo "UPDATE_DECISION_INVALID" >&2
    exit 26
  fi
  # Installed package upgrades are an explicit opt-in and still require a
  # positive drain; the release bundle re-checks both after the cutover fence.
  if [ "${FOREX_AI_ACCEPT_PACKAGE_UPGRADE:-0}" = "1" ]; then
    echo "PACKAGE_UPGRADE_OPT_IN_ENABLED"
  fi
fi

# React V2 assets must correspond exactly to the reviewed source & npm lock.
# Do not run npm or fetch dependencies during production activation.
if [ -f "$SRC/dashboard/ui/package.json" ]; then
  "$TEST_PYTHON" - "$SRC/dashboard/ui" "$RELEASE_TAG:$GIT_SHA" <<'PY'
import hashlib, json, sys
from pathlib import Path
root = Path(sys.argv[1])
stamp_path = root / "dist/build-integrity.json"
if not (root / "dist/index.html").is_file() or not stamp_path.is_file():
    raise SystemExit("V2 frontend assets missing; run npm ci && npm run build in dashboard/ui")
stamp = json.loads(stamp_path.read_text())
if stamp.get("release_id") != sys.argv[2]:
    raise SystemExit("Build UI with FOREX_AI_RELEASE_ID=<tag>:<full Git SHA>")
files = ["index.html", "package.json", "package-lock.json", "tsconfig.json",
         "vite.config.ts", "tailwind.config.js", "postcss.config.js"]
files += [p.relative_to(root).as_posix() for p in (root / "src").rglob("*") if p.is_file()]
hash_value = hashlib.sha256()
for name in sorted(files):
    hash_value.update(name.encode())
    hash_value.update(b"\0")
    hash_value.update((root / name).read_bytes())
    hash_value.update(b"\0")
if stamp.get("source_sha256") != hash_value.hexdigest():
    raise SystemExit("V2 frontend build is stale or untrusted; rebuild before deploy")
print("V2 verified frontend source fingerprint", hash_value.hexdigest()[:12])
PY
fi

# Refuse misleading tags: release identity must match the wheel/project metadata
# and the two source manifests, not merely a Git ref.
PYTHONPATH="$SRC/src" "$TEST_PYTHON" - "$SRC" "$RELEASE_TAG" <<'PY'
from pathlib import Path
import sys
from forex_ai.release import validate_release_identity_parity
result = validate_release_identity_parity(Path(sys.argv[1]), expected_tag=sys.argv[2])
print("Release metadata parity verified", result["release_tag"])
PY

# A CI-built wheel is optional for legacy manual operations. If supplied, its
# byte hash and package version must match BEFORE mutating any release state.
RELEASE_WHEEL="${FOREX_AI_RELEASE_WHEEL_PATH:-}"
RELEASE_WHEEL_SHA256="${FOREX_AI_RELEASE_WHEEL_SHA256:-}"
if [ -n "$RELEASE_WHEEL" ] || [ -n "$RELEASE_WHEEL_SHA256" ]; then
  if [ -z "$RELEASE_WHEEL" ] || [ -z "$RELEASE_WHEEL_SHA256" ]; then
    echo "RELEASE_WHEEL_AND_SHA256_REQUIRED" >&2
    exit 17
  fi
  "$TEST_PYTHON" - "$RELEASE_WHEEL" "$RELEASE_WHEEL_SHA256" "$RELEASE_TAG" <<'PY'
import hashlib
from pathlib import Path
import re
import sys
import zipfile
wheel, expected, tag = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
if not wheel.is_file() or wheel.suffix != '.whl' or not re.fullmatch(r'[0-9a-f]{64}', expected):
    raise SystemExit("RELEASE_WHEEL_INPUT_INVALID")
with wheel.open('rb') as src:
    digest = hashlib.file_digest(src, 'sha256').hexdigest()
if digest != expected:
    raise SystemExit("RELEASE_WHEEL_HASH_MISMATCH")
with zipfile.ZipFile(wheel) as z:
    infos = [p for p in z.namelist() if p.endswith('.dist-info/METADATA')]
    if len(infos) != 1:
        raise SystemExit("RELEASE_WHEEL_METADATA_INVALID")
    metadata = z.read(infos[0]).decode('utf-8')
    if not re.search(r'(?m)^Name: fx-ai\s*$', metadata, re.I):
        raise SystemExit("RELEASE_WHEEL_DISTRIBUTION_MISMATCH")
    if not re.search(r'(?m)^Version: ' + re.escape(tag[1:]) + r'\s*$', metadata):
        raise SystemExit("RELEASE_WHEEL_VERSION_MISMATCH")
print("CI release wheel hash and metadata verified")
PY
fi

# Validate effective product policy BEFORE runtime mutations.
# Existing persistent files win; a deployment never overwrites an operator policy.
CONFIG_ROOT="${FOREX_AI_CONFIG_DIR:-$HOME_DIR/.config/forex-ai}"
CONFIG_ROOT="$("$TEST_PYTHON" -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).expanduser())' "$CONFIG_ROOT")"
SIZING_CONFIG="${FOREX_AI_SIZING_POLICY_PATH:-$CONFIG_ROOT/sizing-policy.json}"
OBSERVATION_CONFIG="${FOREX_AI_OBSERVATION_CONFIG:-$CONFIG_ROOT/observation-worker.json}"
ARCHIVE_CONFIG="${FOREX_AI_SCAN_ARCHIVE_CONFIG:-$CONFIG_ROOT/scan-archive.json}"
SIZING_CONFIG="$("$TEST_PYTHON" -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).expanduser())' "$SIZING_CONFIG")"
OBSERVATION_CONFIG="$("$TEST_PYTHON" -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).expanduser())' "$OBSERVATION_CONFIG")"
ARCHIVE_CONFIG="$("$TEST_PYTHON" -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).expanduser())' "$ARCHIVE_CONFIG")"
PYTHONPATH="$SRC/src" "$TEST_PYTHON" - "$SRC" "$SIZING_CONFIG" "$OBSERVATION_CONFIG" "$ARCHIVE_CONFIG" <<'PY'
from pathlib import Path
import os, sys
from forex_ai.risk.sizing_policy import load_sizing_policy
from forex_ai.config import load_observation_config
from forex_ai.runtime.scan_archive import load_archive_settings
root = Path(sys.argv[1])
for selected, name, loader, variable in zip(sys.argv[2:],
        ("sizing-policy.json", "observation-worker.json", "scan-archive.json"),
        (load_sizing_policy, load_observation_config, load_archive_settings),
        ("FOREX_AI_SIZING_POLICY_PATH", "FOREX_AI_OBSERVATION_CONFIG", "FOREX_AI_SCAN_ARCHIVE_CONFIG")):
    candidate = Path(selected).expanduser()
    if os.environ.get(variable) and not candidate.is_file():
        raise SystemExit(f"Explicit policy path missing: {variable}")
    loader(candidate if candidate.exists() else root / "config" / name)
print("Runtime policy inputs verified")
PY
# Tests include project-relative fixtures; execute from the source root.
cd "$SRC"
PYTHONPATH="$SRC/src" "$TEST_PYTHON" -m pytest "$SRC/tests" -o addopts= -q -p no:cacheprovider
if [ "$ACTION" = "check" ]; then
  echo "Release source/artifact checks passed; no runtime/account changes made"
  exit 0
fi
# Activation uses broker connectivity and the owner-bound identity.
export FOREX_AI_CONFIG_DIR="$CONFIG_ROOT"
PREFLIGHT_ARGS=()
if [ "${FOREX_AI_SCHEDULED_UPDATE:-0}" = "1" ]; then
  PREFLIGHT_ARGS=(--scheduled-db "$DB_PATH")
fi
PYTHONPATH="$SRC/src" "$TEST_PYTHON" "$SRC/scripts/release_account_preflight.py" "${PREFLIGHT_ARGS[@]}"
PREFLIGHT_DB="$(mktemp --suffix=.db)"
MANIFEST_TMP="$(mktemp --suffix=.json)"
STAGING_CREATED=0
VENV_CREATED=0
PUBLISHED=0
cleanup() {
  result=$?
  rm -f "$PREFLIGHT_DB" "$MANIFEST_TMP"
  if [ "$PUBLISHED" = "0" ] && { [ "$STAGING_CREATED" = "1" ] || [ "$VENV_CREATED" = "1" ]; }; then
    PYTHONDONTWRITEBYTECODE=1 "$TEST_PYTHON" -B - "$SCRIPT_DIR" "${STAGING:-}" "${RELEASES:-}" "${STAGED_VENV:-}" "$RUNTIME_ROOT/venvs" "$STAGING_CREATED" "$VENV_CREATED" <<'PY'
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from first_install import cleanup_unpublished_stages
cleanup_unpublished_stages(staging=Path(sys.argv[2]) if sys.argv[6]=='1' else None,
    releases_root=Path(sys.argv[3]),staged_venv=Path(sys.argv[4]) if sys.argv[7]=='1' else None,
    venvs_root=Path(sys.argv[5]))
PY
  fi
  return "$result"
}
trap cleanup EXIT
PYTHONPATH="$SRC/src" "$TEST_PYTHON" -c "from pathlib import Path; from forex_ai.journal.db import initialize; initialize(Path('$PREFLIGHT_DB'))"
PYTHONPATH="$SRC/src" "$TEST_PYTHON" "$SRC/scripts/release_manifest.py" --repo "$SRC" --output "$MANIFEST_TMP" --require-tag >/dev/null

RELEASE_ID="${RELEASE_TAG}-$(date -u +%Y%m%dT%H%M%SZ)-${GIT_SHA:0:12}"
RELEASES="$RUNTIME_ROOT/releases"
RELEASE_DIR="$RELEASES/$RELEASE_ID"
STAGING="$RELEASES/.staging-$RELEASE_ID-$$"
STAGED_VENV="$RUNTIME_ROOT/venvs/$RELEASE_ID"
mkdir -p "$RELEASES" "$RUNTIME_ROOT/venvs"
test ! -e "$RELEASE_DIR" && test ! -e "$STAGED_VENV"
# Unique staging directories must never overwrite an existing deployment artifact.
if [ -e "$STAGING" ]; then
  echo "Refusing deploy: staging path already exists: $STAGING" >&2
  exit 16
fi
mkdir -p "$STAGING"
STAGING_CREATED=1

rsync -a --delete \
  --exclude '.git/' \
  --exclude '_private/' \
  --exclude '/src/forex_ai/strategy/v3/plugins/mei_quant_lab/' \
  --exclude '.venv/' \
  --exclude 'node_modules/' \
  --exclude '__pycache__/' \
  --exclude '.pytest_cache/' \
  --exclude '*.db' \
  --exclude '*.db-wal' \
  --exclude '*.db-shm' \
  --exclude 'logs/' \
  "$SRC/" "$STAGING/"
# Internal evidence is intentionally excluded from deployable artifacts.
cp "$MANIFEST_TMP" "$STAGING/release_manifest.json"

test -L "$RUNTIME_VENV" && test -x "$RUNTIME_VENV/bin/python"
mkdir "$STAGED_VENV"
VENV_CREATED=1
# Recreate at the final versioned path; copied venv scripts retain stale shebangs.
BASE_PYTHON=$("$RUNTIME_VENV/bin/python" -I -c 'import sys; print(sys._base_executable)')
"$BASE_PYTHON" -m venv --copies "$STAGED_VENV"
env -u PYTHONPATH "$STAGED_VENV/bin/python" -m pip install --require-hashes --requirement "$STAGING/requirements.lock"
if [ -n "$RELEASE_WHEEL" ]; then
  env -u PYTHONPATH "$STAGED_VENV/bin/python" -m pip install --no-deps --force-reinstall "$RELEASE_WHEEL"
else
  env -u PYTHONPATH "$STAGED_VENV/bin/python" -m pip install --no-deps --no-build-isolation "$STAGING"
fi

# Verify the installed package outside the source tree before switching current.
# Explicit paths bind this smoke check to the preserved effective policies.
(
  cd "$HOME_DIR"
  env -u PYTHONPATH FOREX_AI_SIZING_POLICY_PATH="$SIZING_CONFIG" \
      FOREX_AI_OBSERVATION_CONFIG="$OBSERVATION_CONFIG" \
      FOREX_AI_SCAN_ARCHIVE_CONFIG="$ARCHIVE_CONFIG" \
      "$STAGED_VENV/bin/python" - <<'PY'
from decimal import Decimal
from forex_ai.risk.tiered_compound import TieredCompoundRiskEngine
from forex_ai.config import load_observation_config
from forex_ai.runtime.scan_archive import load_archive_settings
from telethon import TelegramClient, events
from telethon.tl.types import Channel, Chat
TieredCompoundRiskEngine(Decimal("1000")).evaluate_budget(Decimal("1000"))
load_observation_config()
load_archive_settings()
assert TelegramClient and events and Channel and Chat
# No network connection or Telegram session authorization in release preflight.
print("Installed package policy and Telethon import smoke passed")
PY
)

mv "$STAGING" "$RELEASE_DIR"
# Once published, preserve artifacts on any activation/rollback error.
PUBLISHED=1
bundle activate --release "$RELEASE_DIR" --venv "$STAGED_VENV"
