import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from forex_ai.config import load_runtime_config
from forex_ai.learning.steward_agent import run_steward_agent
from forex_ai.runtime.ops import ensure_runtime_indexes


def main():
    parser = argparse.ArgumentParser(description="Evaluate Steward strategy advisories")
    parser.add_argument("--db-path", type=Path)
    parser.add_argument("--mode", choices=["SHADOW_ONLY", "RANKING_ACTIVE"])
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    db_path = args.db_path or load_runtime_config().db_path
    if not args.dry_run:
        ensure_runtime_indexes(db_path)
    print(
        json.dumps(
            run_steward_agent(
                db_path,
                mode=args.mode,
                dry_run=args.dry_run,
            )
        )
    )


if __name__ == "__main__":
    main()
