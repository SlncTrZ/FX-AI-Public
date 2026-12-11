"""P0 Source & Environment Freeze Generator.
Generates an immutable audit record of HEAD, working tree diff, dependencies, and tests.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

UTC = timezone.utc
ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "research" / "validation-20261102"
OUT_DIR.mkdir(parents=True, exist_ok=True)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def run_cmd(args: list[str]) -> tuple[int, str]:
    r = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    return r.returncode, (r.stdout or "").strip()


def main():
    print("=== FREEZING SOURCE STATE FOR CAMPAIGN validation-20261102 ===")
    _, head_commit = run_cmd(["git", "rev-parse", "HEAD"])
    _, branch = run_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"])
    _, git_status = run_cmd(["git", "status", "--porcelain"])
    _, git_diff = run_cmd(["git", "diff"])
    
    diff_hash = hashlib.sha256(git_diff.encode("utf-8")).hexdigest()

    # Pytest execution
    print("Running test suite...")
    test_rc, test_out = run_cmd([sys.executable, "-m", "pytest", "-q"])
    print(f"Test result: code {test_rc}, summary: {test_out.splitlines()[-1] if test_out else 'empty'}")

    # Dependencies
    print("Collecting pip freeze...")
    _, pip_freeze = run_cmd([sys.executable, "-m", "pip", "freeze"])

    # Source files hash
    src_dir = ROOT / "src" / "forex_ai"
    src_hashes = {}
    for p in sorted(src_dir.rglob("*.py")):
        rel = p.relative_to(ROOT).as_posix()
        src_hashes[rel] = sha256_file(p)

    freeze_data = {
        "campaign_id": "validation-20261102",
        "frozen_at_utc": datetime.now(UTC).isoformat(),
        "git": {
            "head_commit": head_commit,
            "branch": branch,
            "is_dirty": bool(git_status),
            "diff_sha256": diff_hash,
            "diff_chars": len(git_diff),
            "status_porcelain": git_status.splitlines(),
        },
        "environment": {
            "platform": platform.platform(),
            "python_version": sys.version,
            "executable": sys.executable,
            "pip_freeze": pip_freeze.splitlines(),
        },
        "tests": {
            "returncode": test_rc,
            "summary": test_out.splitlines()[-1] if test_out else "",
            "output_excerpt": "\n".join(test_out.splitlines()[-15:]) if test_out else "",
        },
        "source_files_count": len(src_hashes),
        "source_hashes": src_hashes,
    }

    out_file = OUT_DIR / "p0-source-freeze.json"
    out_file.write_text(json.dumps(freeze_data, indent=2), encoding="utf-8")
    print(f"[P0 FREEZE COMPLETE] Saved to {out_file} (SHA: {sha256_file(out_file)})")


if __name__ == "__main__":
    main()
