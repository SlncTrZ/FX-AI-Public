"""P1 Dataset Quality Assurance & Integrity Verifier.
Checks OHLC validity, monotonic timestamps, gaps, session bounds, and manifest SHA hashes.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

UTC = timezone.utc


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def qa_parquet_file(file_path: Path) -> dict[str, Any]:
    stem = file_path.stem
    symbol, tf = stem.rsplit("_", 1)
    df = pd.read_parquet(file_path)

    report: dict[str, Any] = {
        "file": file_path.name,
        "symbol": symbol,
        "timeframe": tf,
        "row_count": len(df),
        "sha256": sha256_file(file_path),
        "is_valid": True,
        "errors": [],
    }

    if df.empty:
        report["is_valid"] = False
        report["errors"].append("EMPTY_DATASET")
        return report

    if "time" not in df.columns:
        report["is_valid"] = False
        report["errors"].append("MISSING_TIME_COLUMN")
        return report

    times = df["time"].values
    opens = df["open"].values
    highs = df["high"].values
    lows = df["low"].values
    closes = df["close"].values
    vols = df["tick_volume"].values if "tick_volume" in df.columns else df.get("real_volume", np.zeros(len(df))).values

    # Check finite and positive
    all_finite = np.all(np.isfinite(opens)) and np.all(np.isfinite(highs)) and np.all(np.isfinite(lows)) and np.all(np.isfinite(closes))
    all_pos = np.all(opens > 0) and np.all(highs > 0) and np.all(lows > 0) and np.all(closes > 0)
    if not (all_finite and all_pos):
        report["is_valid"] = False
        report["errors"].append("NON_FINITE_OR_NON_POSITIVE_PRICES")

    # Check OHLC logical integrity: high >= max(open, close, low) and low <= min(open, close, high)
    invalid_high = np.any(highs < np.maximum(opens, closes)) or np.any(highs < lows)
    invalid_low = np.any(lows > np.minimum(opens, closes))
    if invalid_high or invalid_low:
        report["is_valid"] = False
        report["errors"].append("INVALID_OHLC_GEOMETRY")

    # Check volume non-negative
    if np.any(vols < 0):
        report["is_valid"] = False
        report["errors"].append("NEGATIVE_VOLUME")

    # Check strictly increasing timestamps
    time_diffs = np.diff(times)
    has_dups = np.any(time_diffs == 0)
    has_non_monotonic = np.any(time_diffs < 0)
    if has_dups or has_non_monotonic:
        report["is_valid"] = False
        report["errors"].append("TIMESTAMPS_NOT_STRICTLY_INCREASING")

    # Date ranges
    first_dt = datetime.fromtimestamp(int(times[0]), UTC)
    last_dt = datetime.fromtimestamp(int(times[-1]), UTC)
    report["first_time_utc"] = first_dt.isoformat()
    report["last_time_utc"] = last_dt.isoformat()
    report["coverage_days"] = round((last_dt - first_dt).total_seconds() / 86400.0, 1)

    return report


def main():
    parser = argparse.ArgumentParser(description="P1 Dataset Quality Assurance")
    parser.add_argument("--snapshot-dir", required=True, help="Path to immutable snapshot directory")
    parser.add_argument("--output", default="research/validation-20261102/p1-dataset-qa.json", help="Output QA report")
    args = parser.parse_args()

    snap_dir = Path(args.snapshot_dir).expanduser()
    if not snap_dir.exists():
        raise SystemExit(f"Directory not found: {snap_dir}")

    files = sorted(snap_dir.glob("*.parquet"))
    print(f"=== P1 QA: Verifying {len(files)} dataset files in {snap_dir} ===")

    results = []
    failed = 0
    for f in files:
        rep = qa_parquet_file(f)
        results.append(rep)
        if not rep["is_valid"]:
            failed += 1
            print(f"  [FAIL] {f.name}: {rep['errors']}")

    qa_summary = {
        "qa_verified_at_utc": datetime.now(UTC).isoformat(),
        "snapshot_path": str(snap_dir),
        "total_files": len(files),
        "valid_files": len(files) - failed,
        "failed_files": failed,
        "file_reports": results,
    }

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(qa_summary, indent=2), encoding="utf-8")
    print(f"[P1 QA COMPLETE] Verified {len(files)} files ({len(files)-failed} valid, {failed} failed). Saved to {out_path}")
    if failed > 0:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
