#!/usr/bin/env bash
# Canonical Linux validation for the Forex-AI source tree.
# Never silently fall back to the system Python, which may lack rpyc/pandas.
set -euo pipefail
project_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
test_python="${FOREX_AI_TEST_PYTHON:-${HOME}/.venvs/forex-ai/bin/python}"
if [[ ! -x "$test_python" ]]; then
    printf 'Missing project test interpreter: %s\n' "$test_python" >&2
    printf 'Create a Python 3.12 venv, install requirements.lock with --require-hashes, then install the project dev extra.\n' >&2
    exit 2
fi
cd "$project_root"
"$test_python" - <<'PY'
from importlib import metadata
for name, required in (("rpyc", "6.0.2"), ("pandas", "3.0.5"), ("pytest", "9.1.1"), ("cryptography", "50.0.2")):
    actual = metadata.version(name)
    if actual != required:
        raise SystemExit(f"TEST_ENV_MISMATCH: {name} is {actual}, expected {required}; sync requirements.lock")
print("Test interpreter and core dependencies verified.")
PY
"$test_python" -m pip check
export PYTHONDONTWRITEBYTECODE=1
"$test_python" -m pytest tests -q -p no:cacheprovider --tb=short "$@"
