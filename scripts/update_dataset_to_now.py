"""Dataset Incremental Synchronizer — Update local Parquet datasets to latest broker bars.
Wing: data | Topic: dataset_sync | Updated: 2026-11-02 08:45
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from forex_ai.config import load_runtime_config
from forex_ai.mt5.client import MT5Client

UTC = timezone.utc


def update_parquet_file(client: MT5Client, file_path: Path, constants: dict[str, int], now_ts: float) -> tuple[int, str]:
    stem = file_path.stem
    if "_" not in stem:
        return 0, f"SKIP: Invalid file name format: {stem}"
    symbol, tf_str = stem.rsplit("_", 1)
    if tf_str not in constants:
        return 0, f"SKIP: Unknown timeframe: {tf_str}"

    tf_int = constants[tf_str]
    try:
        df_old = pd.read_parquet(file_path)
    except Exception as exc:
        return 0, f"ERROR: Cannot read {file_path}: {exc}"

    if df_old.empty or "time" not in df_old.columns:
        return 0, f"SKIP: Empty or no time column in {file_path}"

    last_ts = int(df_old["time"].iloc[-1])
    # Fetch from last timestamp to now
    try:
        new_bars = client.bars_range(symbol, tf_int, float(last_ts), now_ts)
    except Exception as exc:
        return 0, f"ERROR: Fetch bars failed for {symbol}_{tf_str}: {exc}"

    if not new_bars:
        return 0, f"UP_TO_DATE: {symbol}_{tf_str} (ended {df_old['dt'].iloc[-1] if 'dt' in df_old.columns else last_ts})"

    df_new = pd.DataFrame(new_bars)
    df_new["dt"] = pd.to_datetime(df_new["time"], unit="s")
    df_combined = pd.concat([df_old, df_new], ignore_index=True)
    df_combined = df_combined.drop_duplicates(subset=["time"]).sort_values("time").reset_index(drop=True)

    added = len(df_combined) - len(df_old)
    if added > 0:
        # Atomic write
        tmp_path = file_path.with_suffix(".tmp.parquet")
        df_combined.to_parquet(tmp_path, index=False)
        tmp_path.replace(file_path)
        new_end = df_combined["dt"].iloc[-1]
        return added, f"UPDATED: {symbol}_{tf_str} +{added} bars (new end: {new_end}, total: {len(df_combined)})"
    return 0, f"UP_TO_DATE: {symbol}_{tf_str} (no new closed bars)"


def main() -> int:
    parser = argparse.ArgumentParser(description="Update parquet datasets in ~/fx-data/parquet to current date.")
    parser.add_argument("--dir", default="./fx-data/parquet", help="Path to parquet directory")
    parser.add_argument("--pattern", default="*.parquet", help="File pattern to update")
    args = parser.parse_args()

    data_dir = Path(args.dir).expanduser()
    if not data_dir.exists():
        print(f"[ERROR] Directory not found: {data_dir}")
        return 1

    cfg = load_runtime_config()
    client = MT5Client(cfg)
    print("=== CONNECTING TO MT5 BRIDGE ===")
    if not client.connect():
        print("[ERROR] Cannot connect to MT5 bridge!")
        return 1

    try:
        constants = client.constants()
        now = datetime.now(UTC)
        now_ts = now.timestamp()
        files = sorted(data_dir.glob(args.pattern))
        print(f"Target directory: {data_dir} ({len(files)} files found)")
        print(f"Updating up to UTC: {now.isoformat()}\n")

        total_added = 0
        updated_files = 0
        for f in files:
            added, msg = update_parquet_file(client, f, constants, now_ts)
            print(f"[{f.name}] {msg}")
            if added > 0:
                total_added += added
                updated_files += 1

        print(f"\n=== SUMMARY: Updated {updated_files}/{len(files)} files, added {total_added:,} bars ===")
        return 0
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
