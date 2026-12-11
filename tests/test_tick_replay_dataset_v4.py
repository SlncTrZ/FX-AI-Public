"""QA v4 overlay must veto older monthly structural-QA approval."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path

import pytest

from forex_ai.research.tick_replay import TickReplayBlocked
from forex_ai.research.tick_replay_dataset import preflight_exness_archive


def fixture_archive(tmp_path, *, symbol="BTCUSDm", year=2025, month=8,
                    blocked=True, newer_schema=True):
    base = tmp_path/"archive"
    (base/"manifests").mkdir(parents=True)
    (base/"manifests/all_qa_v1.json").write_text(json.dumps({
        "acceptance_status":"STRUCTURAL_QA_ONLY_NOT_TICK_BACKTEST_READY",
        "broker_parity_status":"NOT_VERIFIED",
    }))
    (base/"manifests/all_qa_v4.json").write_text(json.dumps({
        "schema": (
            "fx-ai-tick-acceptance-overlay-v4-symbol-specific-gap-classification"
            if newer_schema else "unrecognized-version"
        ),
        "historical_broker_execution_acceptance":"BLOCKED_DATA",
        "blocked_full_day_ranges":(
            {f"{symbol}:{year}-{month:02}":["2025-08-10"]} if blocked else {}
        ),
    }))
    qa = base/"qa/monthly-v1"/symbol/str(year)/f"{month:02}.json"
    qa.parent.mkdir(parents=True)
    parquet = base/"parquet-v1"/symbol/str(year)/f"{month:02}.parquet"
    parquet.parent.mkdir(parents=True)
    parquet.write_bytes(b"SYNTHETIC_NO_PARQUET_PAYLOAD")
    qa.write_text(json.dumps({
        "status":"STRUCTURAL_QA_PASS_AND_PARQUET",
        "requires_gap_review":False,
        "symbol":symbol,"year":year,"month":month,
        "csv_rows":3,"parquet_rows":3,
        "stored_parquet_relpath":parquet.relative_to(base).as_posix(),
        "parquet_sha256":"a"*64,
    }))
    start=int(datetime(year,month,1,tzinfo=timezone.utc).timestamp()*1000)
    end=start+3600000
    return base,start,end


def test_v4_full_day_gap_overrides_v1_monthly_pass(tmp_path):
    base,start,end=fixture_archive(tmp_path)
    with pytest.raises(TickReplayBlocked,match="BLOCKED_DATA_QA_V4_FULL_DAY_GAP"):
        preflight_exness_archive(base,"BTCUSDm",start,end,engineering_only=True)


def test_v4_unrecognized_schema_blocks(tmp_path):
    base,start,end=fixture_archive(tmp_path,blocked=False,newer_schema=False)
    with pytest.raises(TickReplayBlocked,match="UNKNOWN_NEWER_TICK_QA_OVERLAY"):
        preflight_exness_archive(base,"BTCUSDm",start,end,engineering_only=True)


def test_nonblocked_month_still_engineering_only_never_official(tmp_path):
    base,start,end=fixture_archive(tmp_path,blocked=False)
    months=preflight_exness_archive(base,"BTCUSDm",start,end,engineering_only=True)
    assert len(months)==1
    assert months[0].csv_rows==3
    with pytest.raises(TickReplayBlocked,match="BROKER_PARITY_UNVERIFIED"):
        preflight_exness_archive(base,"BTCUSDm",start,end,engineering_only=False)
