"""Tests for Panel 05 new requirements: Model & Fallback Providers + direct Telegram Bot config."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from forex_ai.dashboard.provider_settings import (
    read_provider_settings,
    save_provider_settings,
    test_provider_draft as probe_provider_draft,
)
from forex_ai.dashboard.setup_v2 import SetupDenied, save_owner_telegram_bot, send_owner_test_telegram
from forex_ai.journal.db import initialize
from forex_ai.notifications.bot_api import read_bot_settings
from forex_ai.release_identity import VERSIONED_ACTIONS, release_blocker


def test_provider_primary_error_never_falls_back_to_healthy_fallback(tmp_path: Path):
    save_provider_settings(
        {
            "roles": {
                "decision": {
                    "primary": {"endpoint": "https://primary.example/v1", "model": "d3-primary", "api_key": "sk-primary-secret"},
                    "fallback1": {"endpoint": "https://fb1.example/v1", "model": "d3-fb1", "api_key": "sk-fb1-secret"},
                    "fallback2": {"endpoint": "", "model": "", "api_key": ""},
                }
            }
        },
        config_dir=tmp_path,
    )

    called_urls: list[str] = []

    def fake_post(url: str, body: bytes, headers: dict[str, str], timeout: float):
        called_urls.append(url)
        if "primary.example" in url:
            return 503, b'{"error":"primary down"}'
        return 200, b'{"choices":[{"message":{"content":"{\\"decision\\":\\"ALLOW\\"}"}}]}'

    res = probe_provider_draft(
        {
            "role": "decision",
            "slot": "primary",
            "endpoint": "https://primary.example/v1",
            "model": "d3-primary",
            "api_key": "***",
        },
        config_dir=tmp_path,
        post_fn=fake_post,
    )
    assert res["ok"] is False
    assert res["status"] == "PROVIDER_HTTP_ERROR"
    assert res["error_code"] == "HTTP_503"
    assert called_urls == ["https://primary.example/v1/chat/completions"]


def test_provider_functional_probes_decision_reasoning_vision_and_secret_safety(tmp_path: Path):
    seen: list[tuple[str, dict, dict]] = []

    def fake_post(url: str, body: bytes, headers: dict[str, str], timeout: float):
        parsed_body = json.loads(body.decode("utf-8"))
        seen.append((url, headers, parsed_body))
        if "decision" in parsed_body["model"]:
            return 200, b'{"choices":[{"message":{"content":"{\\"decision\\":\\"ALLOW\\",\\"confidence\\":1.0}"}}]}'
        if "vision" in parsed_body["model"]:
            return 200, b'{"choices":[{"message":{"content":"Synthetic 1x1 PNG inspected."}}]}'
        return 200, b'{"choices":[{"message":{"content":"Reasoning probe OK."}}]}'

    r_dec = probe_provider_draft(
        {"role": "decision", "slot": "primary", "endpoint": "https://dec.example/v1", "model": "decision-m", "api_key": "sk-dec"},
        config_dir=tmp_path, post_fn=fake_post,
    )
    r_rea = probe_provider_draft(
        {"role": "reasoning", "slot": "fallback1", "endpoint": "https://rea.example/v1", "model": "reason-m", "api_key": "sk-rea"},
        config_dir=tmp_path, post_fn=fake_post,
    )
    r_vis = probe_provider_draft(
        {"role": "vision", "slot": "primary", "endpoint": "https://vis.example/v1", "model": "vision-m", "api_key": "sk-vis"},
        config_dir=tmp_path, post_fn=fake_post,
    )
    assert r_dec["ok"] is True and r_rea["ok"] is True and r_vis["ok"] is True
    # Vision payload must contain synthetic base64 PNG image_url
    vis_content = seen[2][2]["messages"][0]["content"]
    assert any(part.get("type") == "image_url" and "data:image/png;base64," in part["image_url"]["url"] for part in vis_content)
    # Test alone must NOT persist model-providers.json
    assert not (tmp_path / "model-providers.json").exists()


def test_provider_endpoint_change_does_not_leak_old_key_and_mask_never_overwrites(tmp_path: Path):
    db = tmp_path / "forex.db"
    initialize(db)
    secret_key = "sk-super-secret-value-123"
    saved = save_provider_settings(
        {
            "roles": {
                "decision": {
                    "primary": {"endpoint": "https://a.example/v1", "model": "m-a", "api_key": secret_key},
                    "fallback1": {"endpoint": "https://b.example/v1", "model": "m-b", "api_key": "sk-b"},
                    "fallback2": {"endpoint": "", "model": "", "api_key": ""},
                }
            }
        },
        config_dir=tmp_path,
        db_path=db,
    )
    assert saved["saved"] is True
    assert saved["worker_applied"] is False
    assert secret_key not in json.dumps(saved)
    assert saved["roles"]["decision"]["primary"]["api_key_display"] == "••••••••••••••••"

    # Re-read never returns key
    re_read = read_provider_settings(config_dir=tmp_path)
    assert secret_key not in json.dumps(re_read)
    assert re_read["roles"]["decision"]["primary"]["api_key_set"] is True
    assert re_read["roles"]["decision"]["fallback1"]["endpoint"] == "https://b.example/v1"

    # Changing endpoint with blank/'***' must NOT send old key to the new endpoint
    captured_headers: list[dict[str, str]] = []

    def capture_post(url: str, body: bytes, headers: dict[str, str], timeout: float):
        captured_headers.append(dict(headers))
        return 200, b'{"choices":[{"message":{"content":"{\\"decision\\":\\"ALLOW\\"}"}}]}'

    probe_provider_draft(
        {"role": "decision", "slot": "primary", "endpoint": "https://evil-new.example/v1", "model": "m-a", "api_key": "***"},
        config_dir=tmp_path,
        post_fn=capture_post,
    )
    assert "Authorization" not in captured_headers[0]

    # Saving same endpoint with '***' keeps old key (never writes literal '***')
    save_provider_settings(
        {
            "roles": {
                "decision": {
                    "primary": {"endpoint": "https://a.example/v1", "model": "m-a-v2", "api_key": "***"},
                }
            }
        },
        config_dir=tmp_path,
    )
    raw_stored = (tmp_path / "model-providers.json").read_text(encoding="utf-8")
    assert secret_key in raw_stored
    assert '"***"' not in raw_stored


def test_direct_telegram_bot_draft_test_and_save_rules(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_CHAT_ID", raising=False)
    monkeypatch.delenv("TELEGRAM_NOTIFY_USER_ID", raising=False)
    db = tmp_path / "forex.db"
    initialize(db)

    # 1. Draft test sends with draft credentials without persisting telegram.env
    draft_token = "888888:DraftOnlySecretToken"
    urls: list[str] = []

    def fake_post(url: str, body: bytes, timeout: float):
        urls.append(url)
        return 200, b'{"ok": true, "result": {"message_id": 77}}'

    res_test = send_owner_test_telegram(
        {"chat_id": "990011", "bot_token": draft_token},
        config_dir=tmp_path,
        post_fn=fake_post,
    )
    assert res_test["delivered"] is True and res_test["persisted"] is False
    assert draft_token in urls[0]
    assert not (tmp_path / "telegram.env").exists()

    # 2. Save stores token/chat_id without sending any message, masks token on readback
    saved = save_owner_telegram_bot(
        {"chat_id": "990011", "bot_token": draft_token},
        config_dir=tmp_path,
        db_path=db,
    )
    assert saved["saved"] is True and saved["worker_applied"] is False
    assert saved["bot_token_display"] == "••••••••••••••••"
    assert draft_token not in json.dumps(saved)

    # 3. Updating chat_id with '***' keeps stored token, never writes literal '***'
    saved2 = save_owner_telegram_bot(
        {"chat_id": "-100123456", "bot_token": "***"},
        config_dir=tmp_path,
        db_path=db,
    )
    assert saved2["chat_id"] == "-100123456" and saved2["bot_token_set"] is True
    env_text = (tmp_path / "telegram.env").read_text(encoding="utf-8")
    assert f"TELEGRAM_BOT_TOKEN={draft_token}" in env_text
    assert "***" not in env_text
    assert draft_token not in json.dumps(read_bot_settings(tmp_path))

    # 4. Invalid chat_id rejected
    with pytest.raises(SetupDenied):
        save_owner_telegram_bot({"chat_id": "not-a-number", "bot_token": ""}, config_dir=tmp_path)


def test_panel05_new_routes_in_versioned_actions_and_gateway():
    from scripts import owner_gateway

    for route in ("/api/owner/providers", "/api/owner/providers/test", "/api/owner/telegram-bot"):
        assert route in VERSIONED_ACTIONS
        assert release_blocker({"release_id": "v0.3.3"}, route, "v0.3.2") == (409, "RELEASE_MISMATCH_RELOAD_REQUIRED")
        assert route in owner_gateway.OWNER_SETUP_WRITE
    assert "/api/owner/providers" in owner_gateway.OWNER_SETUP_READ
    assert "/api/owner/telegram-bot" in owner_gateway.OWNER_SETUP_READ


def test_decision_v1_probe_payload_and_answers_schema(tmp_path: Path):
    seen_calls: list[tuple[str, dict]] = []

    def capture_post(url: str, body: bytes, headers: dict[str, str], timeout: float):
        seen_calls.append((url, json.loads(body.decode("utf-8"))))
        return 200, b'{"answers":{"action":{"type":"choice","choice":"execute","confidence":0.99}}}'

    res = probe_provider_draft(
        {
            "role": "decision",
            "slot": "primary",
            "endpoint": "https://des.selence.online/api/v1/decisions",
            "model": "d3:2b-128k",
            "api_key": "test-key",
        },
        config_dir=tmp_path,
        post_fn=capture_post,
    )
    assert res["ok"] is True and res["status"] == "PASSED"
    url, payload = seen_calls[0]
    assert url == "https://des.selence.online/api/v1/decisions"
    assert set(payload.keys()) == {"model", "state", "questions"}
    assert payload["questions"]["action"]["type"] == "choice"
    assert "instructions" in payload["questions"]["action"]
    assert "criteria" in payload["questions"]["action"]
    assert "messages" not in payload


def test_systemone_and_sse_streaming_probes(tmp_path: Path):
    seen: list[tuple[str, dict]] = []

    def fake_post(url: str, body: bytes, headers: dict[str, str], timeout: float):
        parsed = json.loads(body.decode("utf-8"))
        seen.append((url, parsed))
        if url.endswith("/systemone"):
            return 200, b'{"model":"jev-1.13-free","answers":{"action":{"type":"choice","choice":"execute"}}}'
        sse = (
            b'data: {"id":"1","choices":[{"delta":{"role":"assistant"}}]}\n\n'
            b'data: {"id":"1","choices":[{"delta":{"content":"OK"}}]}\n\n'
            b'data: [DONE]\n\n'
        )
        return 200, sse

    r_sys = probe_provider_draft(
        {
            "role": "decision",
            "slot": "fallback1",
            "endpoint": "https://router.truongcongdinh.org/v1/systemone",
            "model": "oc/jev-1.13-free",
            "api_key": "k",
        },
        config_dir=tmp_path,
        post_fn=fake_post,
    )
    assert r_sys["ok"] is True and seen[0][0] == "https://router.truongcongdinh.org/v1/systemone"

    r_reas = probe_provider_draft(
        {
            "role": "reasoning",
            "slot": "fallback1",
            "endpoint": "https://router.truongcongdinh.org/v1",
            "model": "ag/gemini-4-hydrogen-medium",
            "api_key": "k",
        },
        config_dir=tmp_path,
        post_fn=fake_post,
    )
    assert r_reas["ok"] is True and seen[1][1]["stream"] is False and seen[1][1]["max_tokens"] >= 256

    r_vis = probe_provider_draft(
        {
            "role": "vision",
            "slot": "fallback1",
            "endpoint": "https://router.truongcongdinh.org/v1",
            "model": "ag/gemini-4-hydrogen-medium",
            "api_key": "k",
        },
        config_dir=tmp_path,
        post_fn=fake_post,
    )
    assert r_vis["ok"] is True and seen[2][1]["stream"] is False and seen[2][1]["max_tokens"] >= 256
