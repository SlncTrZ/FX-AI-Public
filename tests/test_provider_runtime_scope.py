"""Provider settings runtime-consumer scope tests (offline).

Updated: 2026-12-16 22:05
"""
from __future__ import annotations

import json
from pathlib import Path

from forex_ai.dashboard.provider_settings import (
    read_provider_settings,
    save_provider_settings,
)
from forex_ai.dashboard.provider_settings import (
    test_provider_draft as probe_provider_draft,
)

_EXPECTED_RUNTIME={
    ("decision","primary"):"DECISION_MODEL_*",
    ("decision","fallback1"):"DECISION_FALLBACK_MODEL_*",
    ("decision","fallback2"):"DECISION_FALLBACK2_MODEL_*",
    ("vision","primary"):"FOREX_AI_H1_VISION_*",
}


def test_provider_projection_labels_runtime_consumed_and_saved_test_only_slots(tmp_path:Path):
    read=read_provider_settings(config_dir=tmp_path)
    assert read["worker_applied"] is False
    consumed=0
    saved_only=0
    for role in ("decision","reasoning","vision"):
        for slot in ("primary","fallback1","fallback2"):
            entry=read["roles"][role][slot]
            expected=_EXPECTED_RUNTIME.get((role,slot))
            if expected:
                consumed+=1
                assert entry["runtime_scope"]=="RUNTIME_CONSUMED"
                assert entry["runtime_consumer"]==expected
            else:
                saved_only+=1
                assert entry["runtime_scope"]=="SAVED_TEST_ONLY"
                assert entry["runtime_consumer"] is None
    assert consumed==4 and saved_only==5


def test_saved_test_only_slots_stay_saved_without_runtime_env_sync(tmp_path:Path):
    saved=save_provider_settings(
        {
            "roles":{
                "decision":{
                    "primary":{"endpoint":"https://dec.example/v1","model":"decision-p","api_key":"decision-key"},
                },
                "reasoning":{
                    "primary":{"endpoint":"https://rea.example/v1","model":"reason-p","api_key":"reason-key-1"},
                    "fallback1":{"endpoint":"https://rea1.example/v1","model":"reason-fb1","api_key":"reason-key-2"},
                    "fallback2":{"endpoint":"https://rea2.example/v1","model":"reason-fb2","api_key":"reason-key-3"},
                },
                "vision":{
                    "primary":{"endpoint":"https://vis.example/v1","model":"vision-p","api_key":"vision-key-1"},
                    "fallback1":{"endpoint":"https://vis1.example/v1","model":"vision-fb1","api_key":"vision-key-2"},
                    "fallback2":{"endpoint":"https://vis2.example/v1","model":"vision-fb2","api_key":"vision-key-3"},
                },
            }
        },
        config_dir=tmp_path,
    )
    assert saved["worker_applied"] is False
    assert saved["roles"]["reasoning"]["primary"]["model"]=="reason-p"
    assert saved["roles"]["reasoning"]["fallback2"]["model"]=="reason-fb2"
    assert saved["roles"]["reasoning"]["fallback2"]["api_key_set"] is True
    assert saved["roles"]["vision"]["fallback1"]["model"]=="vision-fb1"
    assert saved["roles"]["vision"]["primary"]["runtime_scope"]=="RUNTIME_CONSUMED"
    assert saved["roles"]["vision"]["primary"]["runtime_consumer"]=="FOREX_AI_H1_VISION_*"
    assert saved["roles"]["vision"]["fallback1"]["runtime_scope"]=="SAVED_TEST_ONLY"
    assert saved["roles"]["vision"]["fallback2"]["runtime_scope"]=="SAVED_TEST_ONLY"
    for slot in ("primary","fallback1","fallback2"):
        assert saved["roles"]["reasoning"][slot]["runtime_scope"]=="SAVED_TEST_ONLY"
    serialized=json.dumps(saved)
    for secret in ("decision-key","reason-key-1","reason-key-2","reason-key-3","vision-key-1","vision-key-2","vision-key-3"):
        assert secret not in serialized

    stored=json.loads((tmp_path/"model-providers.json").read_text(encoding="utf-8"))
    assert stored["roles"]["reasoning"]["primary"]["model"]=="reason-p"
    assert stored["roles"]["reasoning"]["fallback1"]["model"]=="reason-fb1"
    assert stored["roles"]["reasoning"]["fallback2"]["model"]=="reason-fb2"
    assert stored["roles"]["vision"]["fallback1"]["model"]=="vision-fb1"
    assert stored["roles"]["vision"]["fallback2"]["model"]=="vision-fb2"

    d3_env=(tmp_path/"macro-pass1-d3.env").read_text(encoding="utf-8")
    assert "DECISION_MODEL_NAME=decision-p" in d3_env
    vis_env=(tmp_path/"h1-vision.env").read_text(encoding="utf-8")
    assert "FOREX_AI_H1_VISION_MODEL=vision-p" in vis_env
    assert "vision-fb1" not in vis_env and "vision-fb2" not in vis_env
    assert "reason-p" not in d3_env and "reason-p" not in vis_env
    for secret in ("reason-key-1","reason-key-2","reason-key-3","vision-key-2","vision-key-3"):
        assert secret not in d3_env and secret not in vis_env

    reread=read_provider_settings(config_dir=tmp_path)
    assert reread["roles"]["reasoning"]["fallback2"]["endpoint"]=="https://rea2.example/v1"
    assert reread["roles"]["vision"]["fallback2"]["model"]=="vision-fb2"
    assert reread["roles"]["reasoning"]["fallback2"]["runtime_scope"]=="SAVED_TEST_ONLY"


def test_provider_probe_reports_scope_without_persisting(tmp_path:Path):
    def fake_post(url:str,body:bytes,headers:dict[str,str],timeout:float):
        return 200,b'{"choices":[{"message":{"content":"OK"}}]}'

    reasoning=probe_provider_draft(
        {"role":"reasoning","slot":"fallback1","endpoint":"https://rea1.example/v1","model":"reason-fb1","api_key":"k"},
        config_dir=tmp_path,
        post_fn=fake_post,
    )
    assert reasoning["ok"] is True and reasoning["persisted"] is False
    assert reasoning["runtime_scope"]=="SAVED_TEST_ONLY"
    assert not (tmp_path/"model-providers.json").exists()

    vision=probe_provider_draft(
        {"role":"vision","slot":"fallback2","endpoint":"https://vis2.example/v1","model":"vision-fb2","api_key":"k"},
        config_dir=tmp_path,
        post_fn=fake_post,
    )
    assert vision["ok"] is True and vision["persisted"] is False
    assert vision["runtime_scope"]=="SAVED_TEST_ONLY"
    assert not (tmp_path/"model-providers.json").exists()
