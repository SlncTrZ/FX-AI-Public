"""Owner offline reset for the installer safe-default KILL. Never ARM."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from forex_ai.dashboard.control import (
    OFFLINE_RESET_CONFIRMATION,
    ControlDenied,
    reset_installer_safety_lock,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Clear ONLY the installer-seeded safe-default KILL (never ARM).",
    )
    parser.add_argument("--confirm", required=True,
                        help=f"exact confirmation phrase: {OFFLINE_RESET_CONFIRMATION}")
    parser.add_argument("--db", type=Path, default=None, help="journal DB path")
    parser.add_argument("--expected-reason", default="INSTALLER_SAFE_DEFAULT")
    args = parser.parse_args(argv)
    try:
        result = reset_installer_safety_lock(
            confirmation=args.confirm,
            db_path=args.db,
            expected_reason=args.expected_reason,
        )
    except ControlDenied as exc:
        print(json.dumps({"status": "DENIED", "reason": exc.reason}, sort_keys=True))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
