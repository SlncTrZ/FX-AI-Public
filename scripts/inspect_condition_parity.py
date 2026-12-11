#!/usr/bin/env python3
"""Print aggregate-only parity coverage; no writes and no broker interaction."""
from __future__ import annotations
import json
import sqlite3

from forex_ai.config import load_runtime_config
from forex_ai.research.condition_parity import parity_report


def main() -> int:
    config=load_runtime_config()
    con=sqlite3.connect(f"file:{config.db_path}?mode=ro",uri=True)
    con.row_factory=sqlite3.Row
    try:
        report=parity_report(con)
        print(json.dumps(report, ensure_ascii=False, separators=(",",":"),sort_keys=True))
        return 0
    finally:
        con.close()


if __name__=="__main__":
    raise SystemExit(main())
