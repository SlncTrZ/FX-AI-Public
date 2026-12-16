"""H1 Vision D3 fallback metadata attribution tests (offline).

Updated: 2026-12-16 22:05
"""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from forex_ai.journal.db import initialize, session
from forex_ai.market.h1_vision import EVENT, analyze_h1

HOUR=datetime.now(UTC).replace(minute=0,second=0,microsecond=0)
NOW=HOUR+timedelta(minutes=30)


def _bars()->list[dict]:
    data=[]
    for i in range(100):
        stamp=HOUR-timedelta(hours=100-i)
        value=1000+i*0.7
        data.append({"time":int(stamp.timestamp()),"open":value,"high":value+1.2,
                     "low":value-0.8,"close":value+0.5,"tick_volume":100+i%17})
    value=1000+100*0.7
    data.append({"time":int(HOUR.timestamp()),"open":value,"high":value+1.1,
                 "low":value-0.9,"close":value+0.6,"tick_volume":80})
    return data


class _Vision:
    model="verified-vision-adapter"

    def analyze(self,png,*,symbol,closed_bar_utc,forming):
        return {"trend":"UPTREND","confidence":0.88,"description":"Higher highs visible"}


_VISION:Any=_Vision()


def _analyze(db_path:Path, *, d3:Any, now:datetime=NOW, symbol:str="BTCUSDm") -> dict:
    return analyze_h1(db_path,symbol=symbol,raw_h1=_bars(),vision=_VISION,d3=d3,now_utc=now)


def _d3_doc() -> dict:
    return {"answers":{"trend":{"choice":"UPTREND","confidence":0.9,
            "probabilities":{"UPTREND":0.8,"DOWNTREND":0.05,"SIDEWAY":0.1,"UNCERTAIN":0.05}}}}


class _MetaFallbackD3:
    model_name="primary-A"
    fingerprint="fp-primary-A"
    calls=0

    def decide_questions(self,*,state,questions):
        raise AssertionError("decide_questions_with_meta must be used when available")

    def decide_questions_with_meta(self,*,state,questions):
        self.calls+=1
        assert json.loads(state)["vision_observation"]["trend"]=="UPTREND"
        return _d3_doc(), {
            "model":"fallback-B",
            "protocol":"decision_v1",
            "model_fingerprint":"fp-fallback-B",
            "fallback_used":True,
            "fallback_reason":"D3_PROVIDER_TIMEOUT",
        }


class _MetaPrimaryD3:
    model_name="primary-A"
    fingerprint="fp-primary-A"
    calls=0

    def decide_questions_with_meta(self,*,state,questions):
        self.calls+=1
        return _d3_doc(), {
            "model":"primary-A",
            "protocol":"decision_v1",
            "model_fingerprint":"fp-primary-A",
            "fallback_used":False,
            "fallback_reason":"",
        }


class _LegacyFallbackD3:
    model_name="primary-legacy"
    fingerprint="fp-primary-legacy"

    def decide_questions(self,*,state,questions):
        self.last_used_model="fallback-legacy"
        self.last_used_fingerprint="fp-fallback-legacy"
        self.last_fallback_used=True
        self.last_fallback_reason="D3_PROVIDER_TIMEOUT"
        return _d3_doc()


class _StaticLegacyD3:
    fingerprint="fp-static"

    def decide_questions(self,*,state,questions):
        return _d3_doc()


class _BadMetadataD3:
    model_name="primary-bad"
    fingerprint="fp-primary-bad"

    def decide_questions_with_meta(self,*,state,questions):
        return _d3_doc(), "not-a-metadata-map"


class _MetaD3:
    model_name="primary-provider"
    fingerprint="fp-primary-provider"
    last_used_model="stale-last"
    last_used_fingerprint="fp-stale-last"
    last_fallback_used=True
    last_fallback_reason="STALE_REASON"

    def __init__(self, meta):
        self.meta=meta
        self.calls=0

    def decide_questions(self,*,state,questions):
        raise AssertionError("decide_questions_with_meta must be used when available")

    def decide_questions_with_meta(self,*,state,questions):
        self.calls+=1
        return _d3_doc(), self.meta


def test_h1_vision_records_actual_fallback_provider_metadata_in_result_and_audit(tmp_path):
    db=tmp_path/"vision.db"
    initialize(db)
    d3=_MetaFallbackD3()
    first=_analyze(db,d3=d3)
    assert first["status"]=="REVIEWED"
    assert first["d3"]["trend"]=="UPTREND"
    assert first["d3_model"]=="fallback-B"
    assert first["d3_model_fingerprint"]=="fp-fallback-B"
    assert first["d3_fallback_used"] is True
    assert first["d3_fallback_reason"]=="D3_PROVIDER_TIMEOUT"

    cached=_analyze(db,d3=d3,now=NOW+timedelta(minutes=1))
    assert cached==first and d3.calls==1
    with session(db) as con:
        rows=con.execute("SELECT payload_json FROM audit_events WHERE event_type=?",(EVENT,)).fetchall()
    assert len(rows)==1
    payload=json.loads(rows[0]["payload_json"])
    assert payload["d3_model"]=="fallback-B"
    assert payload["d3_model_fingerprint"]=="fp-fallback-B"
    assert payload["d3_fallback_used"] is True
    assert payload["d3_fallback_reason"]=="D3_PROVIDER_TIMEOUT"


def test_h1_vision_records_primary_metadata_without_fallback(tmp_path):
    db=tmp_path/"vision.db"
    initialize(db)
    d3=_MetaPrimaryD3()
    result=_analyze(db,d3=d3)
    assert result["status"]=="REVIEWED" and d3.calls==1
    assert result["d3_model"]=="primary-A"
    assert result["d3_model_fingerprint"]=="fp-primary-A"
    assert result["d3_fallback_used"] is False
    assert result["d3_fallback_reason"]==""


def test_h1_vision_without_meta_api_reads_last_used_provider_identity(tmp_path):
    db=tmp_path/"vision.db"
    initialize(db)
    result=_analyze(db,d3=_LegacyFallbackD3())
    assert result["status"]=="REVIEWED"
    assert result["d3_model"]=="fallback-legacy"
    assert result["d3_model_fingerprint"]=="fp-fallback-legacy"
    assert result["d3_fallback_used"] is True
    assert result["d3_fallback_reason"]=="D3_PROVIDER_TIMEOUT"

    static=_analyze(db,d3=_StaticLegacyD3(),symbol="EURUSDm")
    assert static["status"]=="REVIEWED"
    assert static["d3_model"] is None
    assert static["d3_model_fingerprint"]=="fp-static"
    assert static["d3_fallback_used"] is False
    assert static["d3_fallback_reason"]==""


def test_h1_vision_rejects_invalid_provider_metadata_fail_closed(tmp_path):
    db=tmp_path/"vision.db"
    initialize(db)
    result=_analyze(db,d3=_BadMetadataD3())
    assert result["status"]=="VISION_REVIEWED_D3_UNAVAILABLE"
    assert result["d3"] is None
    assert result["d3_model"]=="primary-bad"
    assert result["d3_model_fingerprint"]=="fp-primary-bad"
    assert result["d3_fallback_used"] is False
    assert result["d3_fallback_reason"]==""


def test_h1_vision_with_meta_rejects_malformed_fields_without_stale_fallback(tmp_path):
    bad_metas=[
        {},
        {"model":"m","model_fingerprint":"fp","fallback_used":"false","fallback_reason":""},
        {"model":"m","model_fingerprint":"fp","fallback_used":1,"fallback_reason":""},
        {"model":"","model_fingerprint":"fp","fallback_used":False,"fallback_reason":""},
        {"model":"m","model_fingerprint":"   ","fallback_used":False,"fallback_reason":""},
        {"model":"m","model_fingerprint":"fp","fallback_used":False,"fallback_reason":None},
        {"model":123,"model_fingerprint":"fp","fallback_used":False,"fallback_reason":""},
        {"model":"m","model_fingerprint":"fp","fallback_used":False},
    ]
    for index,meta in enumerate(bad_metas):
        db=tmp_path/f"vision-{index}.db"
        initialize(db)
        d3=_MetaD3(meta)
        result=_analyze(db,d3=d3,symbol=f"BAD{index}USDm")
        assert result["status"]=="VISION_REVIEWED_D3_UNAVAILABLE"
        assert result["d3"] is None
        assert d3.calls==1
        assert result["d3_model"]=="primary-provider"
        assert result["d3_model_fingerprint"]=="fp-primary-provider"
        assert result["d3_fallback_used"] is False
        assert result["d3_fallback_reason"]==""
