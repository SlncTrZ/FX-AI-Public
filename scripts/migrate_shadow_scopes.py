"""Operator-only offline preview/apply for obsolete OPEN SHADOW virtual rows.

Default is read-only preview. --apply requires the exact preview_fingerprint.
No dashboard endpoint, scan, or worker calls this helper automatically.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from forex_ai.strategy.v3.shadow_scope_migration import (
    apply_shadow_scope_migration,
    preview_shadow_scope_migration,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--account-fingerprint", required=True)
    parser.add_argument("--instance-id", required=True)
    parser.add_argument("--config-fingerprint", required=True)
    parser.add_argument("--row-id", action="append", required=True, dest="row_ids")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--plan-fingerprint")
    args = parser.parse_args(argv)
    common = {
        "config_path": args.config,
        "account_fingerprint": args.account_fingerprint,
        "instance_id": args.instance_id,
        "config_fingerprint": args.config_fingerprint,
        "reviewed_row_ids": args.row_ids,
    }
    try:
        if args.apply:
            if not args.plan_fingerprint:
                raise ValueError("SHADOW_SCOPE_MIGRATION_PLAN_FINGERPRINT_REQUIRED")
            result = apply_shadow_scope_migration(
                args.db, preview_fingerprint=args.plan_fingerprint, **common)
        else:
            result = preview_shadow_scope_migration(args.db, **common)
    except (OSError, TypeError, ValueError, sqlite3.Error) as exc:
        reason = str(exc)
        safe = (
            reason
            if reason and len(reason) <= 96
            and all(ch.isupper() or ch.isdigit() or ch == "_" for ch in reason)
            else type(exc).__name__
        )
        print("MIGRATION_REFUSED:" + safe)
        return 2
    print(json.dumps(result, sort_keys=True, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
