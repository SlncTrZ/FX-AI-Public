"""TDD tests for LLM_TRANS (9router) and multi-item chunking."""
from __future__ import annotations

import json

import httpx

from forex_ai.advisory.translator import (
    GLOSSARY_MODEL_ID,
    LLMTranslationProvider,
    chunk_text,
    glossary_translate,
    needs_translation,
)


def test_needs_translation_and_chunk_text_multi_item():
    assert needs_translation("Fed keeps rates unchanged at 4.5%") is False
    assert needs_translation("Fed giữ nguyên lãi suất ở mức 4.5%") is True

    items = [f"- Mục {i}: Ngân hàng trung ương giữ lãi suất ổn định ở mức {4 + i * 0.1:.1f}% trong quý này." for i in range(1, 35)]
    long_news = "\n".join(items)
    assert len(long_news) > 2000
    chunks = chunk_text(long_news, max_chunk_chars=900, max_chunks=6)
    assert len(chunks) >= 3
    assert all(len(c) <= 900 for c in chunks)
    # Preserves line/item boundaries (no mid-word splits)
    assert chunks[0].startswith("- Mục 1:")


def test_llm_trans_from_environment_inherits_9router_endpoint_and_key(monkeypatch):
    monkeypatch.setenv("LLM_TRANS_URL", "http://127.0.0.1:20128/v1/chat/completions")
    monkeypatch.setenv("LLM_TRANS_MODEL", "ocg/deepseek-v4.1-flash")
    monkeypatch.setenv("LLM_TRANS_FALLBACK_MODEL", "cx/gpt-5.6-luna")
    monkeypatch.setenv("LLM_TRANS_API_KEY", "router-secret-token")

    provider = LLMTranslationProvider.from_environment()
    assert provider.model == "ocg/deepseek-v4.1-flash"
    assert provider.endpoint == "http://127.0.0.1:20128/v1/chat/completions"
    assert len(provider.fallback_providers) == 1
    fb = provider.fallback_providers[0]
    assert fb.model == "cx/gpt-5.6-luna"
    assert fb.endpoint == "http://127.0.0.1:20128/v1/chat/completions"
    assert fb._api_key == "router-secret-token"


def test_llm_trans_skips_english_and_chunks_long_vietnamese(monkeypatch):
    provider = LLMTranslationProvider(
        endpoint="http://127.0.0.1:20128/v1/chat/completions",
        model="ocg/deepseek-v4.1-flash",
        api_key="tok",
        max_chunk_chars=300,
        max_chunks=6,
    )
    called_models: list[str] = []

    def fake_post(self, url, json=None, headers=None):  # noqa: A002
        called_models.append(json["model"])
        idx = len(called_models)
        body = {"choices": [{"message": {"content": json_dumps({"english_text": f"Translated item {idx}"})}}]}
        return httpx.Response(200, json=body)

    def json_dumps(obj):
        return json.dumps(obj)

    monkeypatch.setattr(httpx.Client, "post", fake_post)

    # 1. Pure English skips HTTP completely
    skipped = provider.translate_to_english("US CPI cools to 2.4% YoY, Gold rallies.")
    assert skipped.status == "SKIPPED_ENGLISH"
    assert called_models == []

    # 2. Multi-item Vietnamese text is chunked and translated in order
    long_vi = "\n".join(f"- Mục {i}: Giá vàng biến động mạnh sau phát biểu của Fed." for i in range(1, 15))
    res = provider.translate_to_english(long_vi)
    assert res.status == "TRANSLATED"
    assert res.chunks_total >= 3
    assert res.chunks_translated == res.chunks_total
    assert res.fallback_used is False
    assert res.model == "ocg/deepseek-v4.1-flash"
    assert "Translated item 1" in res.text
    assert f"Translated item {res.chunks_total}" in res.text


def test_llm_trans_fallback_and_fail_open(monkeypatch):
    fb = LLMTranslationProvider(
        endpoint="http://127.0.0.1:20128/v1/chat/completions",
        model="cx/gpt-5.6-luna",
        api_key="tok",
    )
    primary = LLMTranslationProvider(
        endpoint="http://127.0.0.1:20128/v1/chat/completions",
        model="ocg/deepseek-v4.1-flash",
        api_key="tok",
        fallback_providers=(fb,),
    )

    def post_primary_fail_fb_ok(self, url, json=None, headers=None):  # noqa: A002
        if json["model"] == "ocg/deepseek-v4.1-flash":
            return httpx.Response(503, json={"error": "overloaded"})
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"english_text": "Fed signals rate cut in December"}'}}]},
        )

    monkeypatch.setattr(httpx.Client, "post", post_primary_fail_fb_ok)
    res = primary.translate_to_english("Fed phát tín hiệu cắt giảm lãi suất tháng 12")
    assert res.status == "TRANSLATED"
    assert res.fallback_used is True
    assert res.model == "cx/gpt-5.6-luna"
    assert res.text == "Fed signals rate cut in December"

    # Both fail -> lightweight glossary translates macro/financial terms when matched
    def post_all_fail(self, url, json=None, headers=None):  # noqa: A002
        raise httpx.ConnectTimeout("timeout")

    monkeypatch.setattr(httpx.Client, "post", post_all_fail)
    glossary_fb = primary.translate_to_english("Fed hạ lãi suất 50 điểm cơ bản, giá vàng bật tăng mạnh")
    assert glossary_fb.status == "FALLBACK_GLOSSARY"
    assert glossary_fb.model == GLOSSARY_MODEL_ID
    assert glossary_fb.fallback_used is True
    assert "cuts interest rates" in glossary_fb.text
    assert "gold price" in glossary_fb.text
    assert "rebounds" in glossary_fb.text or "surges" in glossary_fb.text

    # Unmatched text still falls back cleanly to raw text
    raw_fb = primary.translate_to_english("Xin chào buổi sáng mọi người")
    assert raw_fb.status == "FALLBACK_RAW"
    assert raw_fb.text == "Xin chào buổi sáng mọi người"

    # Direct glossary_translate check
    g_out, g_hits = glossary_translate("Chỉ số giá tiêu dùng cao hơn dự báo, USD tăng mạnh, Bitcoin giảm mạnh")
    assert g_hits >= 4
    assert "CPI" in g_out and "higher than expected" in g_out and "drops sharply" in g_out
