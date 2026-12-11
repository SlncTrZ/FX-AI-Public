"""Verify and optionally complete a crash-interrupted strategy-config transaction.

Does not alter YAML, ARM controls, reservations, or broker state. Default is a
read-only recovery preview; --apply only clears an independently verified marker.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"src"))
from forex_ai.strategy.config_transaction import recover_config_transaction


def main() -> int:
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config",type=Path,required=True)
    parser.add_argument("--db",type=Path,required=True)
    parser.add_argument("--expected-sha256",required=True)
    parser.add_argument("--apply",action="store_true")
    args=parser.parse_args()
    try:
        result=recover_config_transaction(args.config,args.db,expected_sha256=args.expected_sha256,apply=args.apply)
    except (ValueError,OSError) as exc:
        # Errors never include configuration or credential contents.
        reason=str(exc)
        safe=reason if reason and len(reason)<=96 and all(c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ_" for c in reason) else type(exc).__name__
        print("RECOVERY_REFUSED:"+safe)
        return 2
    print(result+ (":APPLIED" if args.apply else ":PREVIEW_ONLY"))
    return 0


if __name__=="__main__":
    raise SystemExit(main())
