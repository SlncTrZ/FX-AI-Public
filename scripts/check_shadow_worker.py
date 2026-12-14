#!/usr/bin/env python3
"""Read-only missed-quote worker preflight. Does NOT call systemctl or MT5.

Diagnoses the exact class of bad WorkingDirectory observed on a production host,
without editing an active unit or touching ARM, orders or runtime processes.
"""
from __future__ import annotations

import argparse
import json
import shlex
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from forex_ai.dashboard.signal_shadow import read_shadow_replay_health

UTC = timezone.utc


def inspect_missed_worker(
    *, unit_path: Path, db_path: Path, home: Path,
    now: datetime | None = None,
) -> dict:
    unit_path, db_path, home = map(Path, (unit_path, db_path, home))
    result = {
        "status": "UNAVAILABLE",
        "read_only": True,
        "unit_present": unit_path.is_file() and not unit_path.is_symlink(),
        "working_directory_present": False,
        "worker_script_present": False,
        "python_present": False,
        "journal_present": db_path.is_file(),
        "shadow_worker": {"worker": "UNKNOWN", "cursor_symbols": 0},
        "candidate_states": {},
    }
    if result["unit_present"]:
        try:
            lines = unit_path.read_text(encoding="utf-8").splitlines()
            props = dict(
                tuple(line.split("=", 1)) for line in lines
                if line.startswith(("WorkingDirectory=", "ExecStart=")) and "=" in line
            )
            working = props.get("WorkingDirectory", "").replace("%h", str(home))
            result["working_directory_present"] = (
                bool(working) and Path(working).is_dir()
            )
            tokens = shlex.split(props.get("ExecStart", ""))
            scripts = [token.replace("%h", str(home)) for token in tokens
                       if token.endswith("/run_missed_quote_worker.py")]
            python = [token.replace("%h", str(home)) for token in tokens
                      if token.endswith(("/bin/python", "/bin/python3", "/python.exe"))]
            result["worker_script_present"] = len(scripts) == 1 and Path(scripts[0]).is_file()
            result["python_present"] = len(python) == 1 and Path(python[0]).is_file()
        except (OSError, ValueError):
            pass
    if result["journal_present"]:
        try:
            with sqlite3.connect(db_path.resolve().as_uri()+"?mode=ro", uri=True, timeout=3) as con:
                con.execute("PRAGMA query_only=ON")
                result["shadow_worker"] = read_shadow_replay_health(con, now or datetime.now(UTC))
                tables = {
                    row[0] for row in con.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                if "missed_setups_v1" in tables:
                    result["candidate_states"] = {
                        str(state): int(count)
                        for state, count in con.execute(
                            "SELECT status,COUNT(*) FROM missed_setups_v1 GROUP BY status"
                        )
                    }
        except (OSError, sqlite3.DatabaseError):
            result["shadow_worker"] = {"worker": "UNKNOWN", "cursor_symbols": 0}
    good_unit = all(result[k] for k in (
        "unit_present", "working_directory_present", "worker_script_present", "python_present",
    ))
    worker_ok = result["shadow_worker"].get("worker") == "RECENT"
    result["status"] = (
        "WORKER_RECENT" if good_unit and worker_ok
        else "UNIT_INVALID" if not good_unit
        else "WORKER_NOT_CONFIRMED"
    )
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, default=Path.home())
    parser.add_argument("--unit", type=Path)
    parser.add_argument("--journal", type=Path)
    args = parser.parse_args()
    home = args.home.expanduser()
    unit = args.unit or home / ".config/systemd/user/forex-ai-missed-quotes.service"
    journal = args.journal or home / ".local/share/forex-ai/forex.db"
    print(json.dumps(inspect_missed_worker(unit_path=unit, db_path=journal, home=home),
                     sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
