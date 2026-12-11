"""LLM_TRANS — Financial news English translation provider with chunking & fallback.

Wing: advisory | Topic: translator | Updated: 2026-12-01 11:30
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlsplit

import httpx

from forex_ai.intelligence.sanitization import sanitize_text

_MODEL_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,160}$")
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?;])\s+")

DEFAULT_PRIMARY_MODEL = "ocg/deepseek-v4.1-flash"
DEFAULT_FALLBACK_MODEL = "cx/gpt-5.6-luna"
DEFAULT_TIMEOUT_SECONDS = 6.0
DEFAULT_TOTAL_BUDGET_SECONDS = 18.0
DEFAULT_MAX_CHUNK_CHARS = 900
DEFAULT_MAX_CHUNKS = 6
GLOSSARY_MODEL_ID = "local-glossary-v1"
_MAX_RESPONSE_BYTES = 32768
_MAX_OUTPUT_CHARS = 4000

# Lightweight deterministic financial/macro Vietnamese -> English glossary (~130 phrases).
# Zero external dependencies; used only as last-resort fallback when all LLMs fail.
_VI_EN_GLOSSARY: tuple[tuple[str, str], ...] = (
    # Central banks & monetary policy
    ("cục dự trữ liên bang mỹ", "US Federal Reserve"),
    ("cục dự trữ liên bang", "Federal Reserve"),
    ("ngân hàng trung ương châu âu", "European Central Bank"),
    ("ngân hàng trung ương anh", "Bank of England"),
    ("ngân hàng trung ương nhật bản", "Bank of Japan"),
    ("ngân hàng trung ương", "central bank"),
    ("chính sách tiền tệ", "monetary policy"),
    ("cắt giảm lãi suất", "cuts interest rates"),
    ("giữ nguyên lãi suất", "keeps interest rates unchanged"),
    ("hạ lãi suất", "cuts interest rates"),
    ("tăng lãi suất", "raises interest rates"),
    ("nâng lãi suất", "hikes interest rates"),
    ("biên bản cuộc họp", "meeting minutes"),
    ("phát tín hiệu", "signals"),
    ("lãi suất cơ bản", "benchmark interest rate"),
    ("lãi suất", "interest rate"),
    ("nới lỏng định lượng", "quantitative easing"),
    ("thắt chặt định lượng", "quantitative tightening"),
    ("thắt chặt", "tightening"),
    ("nới lỏng", "easing"),
    ("diều hâu", "hawkish"),
    ("bồ câu", "dovish"),
    # Macro indicators & surprises
    ("chỉ số giá tiêu dùng", "CPI"),
    ("bảng lương phi nông nghiệp", "Non-Farm Payrolls"),
    ("tổng sản phẩm quốc nội", "GDP"),
    ("doanh số bán lẻ", "retail sales"),
    ("tỷ lệ thất nghiệp", "unemployment rate"),
    ("đơn xin trợ cấp thất nghiệp", "jobless claims"),
    ("lợi suất trái phiếu", "bond yields"),
    ("trái phiếu kho bạc", "Treasury bonds"),
    ("trái phiếu", "bonds"),
    ("lạm phát cơ bản", "core inflation"),
    ("lạm phát", "inflation"),
    ("giảm phát", "deflation"),
    ("suy thoái kinh tế", "economic recession"),
    ("suy thoái", "recession"),
    ("tăng trưởng kinh tế", "economic growth"),
    ("tăng trưởng", "growth"),
    ("cao hơn dự báo", "higher than expected"),
    ("thấp hơn dự báo", "lower than expected"),
    ("vượt dự báo", "beats forecast"),
    ("dưới dự báo", "misses forecast"),
    ("đúng như kỳ vọng", "in line with expectations"),
    ("vượt kỳ vọng", "exceeds expectations"),
    ("điểm cơ bản", "bps"),
    ("điểm %", "percentage points"),
    # Assets & price action
    ("đồng đô la mỹ", "US dollar"),
    ("đô la mỹ", "US dollar"),
    ("đồng usd", "USD"),
    ("giá vàng thế giới", "global gold price"),
    ("giá vàng", "gold price"),
    ("vàng", "gold"),
    ("tiền điện tử", "crypto"),
    ("tiền mã hóa", "crypto"),
    ("dầu thô", "crude oil"),
    ("giá dầu", "oil price"),
    ("chứng khoán mỹ", "US stocks"),
    ("trú ẩn an toàn", "safe haven"),
    ("tài sản rủi ro", "risk assets"),
    ("thanh khoản", "liquidity"),
    ("dòng vốn", "capital flows"),
    ("mua ròng", "net buying"),
    ("bán ròng", "net selling"),
    ("chốt lời", "profit-taking"),
    ("bán tháo", "sell-off"),
    ("xả hàng", "sell-off"),
    ("bắt đáy", "dip-buying"),
    ("bật tăng mạnh", "surges sharply"),
    ("tăng đột biến", "spikes sharply"),
    ("tăng vọt", "surges"),
    ("tăng mạnh", "rises sharply"),
    ("bật tăng", "rebounds"),
    ("phục hồi", "recovers"),
    ("tăng nhẹ", "edges higher"),
    ("giảm mạnh", "drops sharply"),
    ("lao dốc", "plunges"),
    ("sụt giảm", "declines"),
    ("giảm nhẹ", "edges lower"),
    ("điều chỉnh", "pulls back"),
    ("đi ngang", "trades sideways"),
    ("biến động mạnh", "volatile"),
    ("vượt đỉnh lịch sử", "breaks all-time high"),
    ("vượt đỉnh", "breaks above peak"),
    ("phá vỡ", "breaks out"),
    ("kháng cự", "resistance"),
    ("hỗ trợ", "support"),
    ("tích cực", "bullish"),
    ("tiêu cực", "bearish"),
    ("lạc quan", "optimistic"),
    ("thận trọng", "cautious"),
    ("áp lực bán", "selling pressure"),
    ("áp lực lạm phát", "inflation pressure"),
    ("áp lực", "pressure"),
    # Geopolitics & news verbs
    ("tấn công quân sự", "military strike"),
    ("tấn công", "attack"),
    ("xung đột", "conflict"),
    ("chiến tranh", "war"),
    ("ngừng bắn", "ceasefire"),
    ("trừng phạt", "sanctions"),
    ("thuế quan", "tariffs"),
    ("áp thuế", "imposes tariffs"),
    ("đàm phán", "negotiations"),
    ("khẩn cấp", "emergency"),
    ("cảnh báo", "warns"),
    ("thông báo", "announces"),
    ("tuyên bố", "declares"),
    ("công bố", "releases"),
    ("xác nhận", "confirms"),
    ("dự kiến", "expected"),
    ("khả năng cao", "likely"),
    ("bất ngờ", "unexpectedly"),
    ("mạnh mẽ", "strongly"),
    ("hôm nay", "today"),
    ("tối nay", "tonight"),
    ("tuần này", "this week"),
    ("tháng này", "this month"),
    ("quý này", "this quarter"),
    ("năm nay", "this year"),
)

_GLOSSARY_MAP: dict[str, str] = {src.lower(): dst for src, dst in _VI_EN_GLOSSARY}
_GLOSSARY_PATTERN = re.compile(
    r"(?<!\w)("
    + "|".join(re.escape(src) for src, _ in sorted(_VI_EN_GLOSSARY, key=lambda item: len(item[0]), reverse=True))
    + r")(?!\w)",
    re.IGNORECASE,
)


def glossary_translate(text: str) -> tuple[str, int]:
    """Translate core Vietnamese macro/financial terms to English using a zero-dep glossary."""
    raw = str(text or "")
    if not raw.strip():
        return "", 0
    hits = 0

    def _repl(match: re.Match[str]) -> str:
        nonlocal hits
        hits += 1
        return _GLOSSARY_MAP.get(match.group(1).lower(), match.group(0))

    translated = _GLOSSARY_PATTERN.sub(_repl, raw)
    lines = [" ".join(line.split()) for line in translated.splitlines()]
    cleaned = "\n".join(line for line in lines if line)
    return sanitize_text(cleaned), hits


class TranslationUnavailable(RuntimeError):
    """Raised when LLM_TRANS configuration or transport is unavailable."""


@dataclass(frozen=True)
class TranslationResult:
    """Result of translating (or skipping/falling back) one Telegram news text."""

    text: str
    status: str  # SKIPPED_ENGLISH | TRANSLATED | PARTIAL_FALLBACK | FALLBACK_RAW
    model: str
    fallback_used: bool
    chunks_total: int
    chunks_translated: int
    latency_ms: int
    reason: str = ""


@runtime_checkable
class TranslationProviderProtocol(Protocol):
    def translate_to_english(self, text: str) -> TranslationResult: ...


def needs_translation(text: str) -> bool:
    """Return True when text contains non-ASCII characters (e.g. Vietnamese)."""
    return any(ord(ch) > 127 for ch in str(text or ""))


def chunk_text(
    text: str,
    *,
    max_chunk_chars: int = DEFAULT_MAX_CHUNK_CHARS,
    max_chunks: int = DEFAULT_MAX_CHUNKS,
) -> tuple[str, ...]:
    """Split long or multi-item news cleanly along lines, sentences, or word bounds."""
    raw = str(text or "").strip()
    if not raw:
        return ()
    if max_chunk_chars < 100 or max_chunks < 1:
        raise ValueError("INVALID_TRANSLATION_CHUNK_CONFIG")
    if len(raw) <= max_chunk_chars:
        return (raw,)

    units: list[str] = []
    for line in raw.splitlines():
        clean_line = " ".join(line.split())
        if not clean_line:
            continue
        if len(clean_line) <= max_chunk_chars:
            units.append(clean_line)
            continue
        for sent in _SENTENCE_SPLIT_RE.split(clean_line):
            sent = sent.strip()
            if not sent:
                continue
            if len(sent) <= max_chunk_chars:
                units.append(sent)
                continue
            # Hard-split oversized single sentence on word boundaries.
            cur = ""
            for word in sent.split(" "):
                if not word:
                    continue
                if len(word) > max_chunk_chars:
                    if cur:
                        units.append(cur)
                        cur = ""
                    for i in range(0, len(word), max_chunk_chars):
                        units.append(word[i : i + max_chunk_chars])
                elif not cur:
                    cur = word
                elif len(cur) + 1 + len(word) <= max_chunk_chars:
                    cur = f"{cur} {word}"
                else:
                    units.append(cur)
                    cur = word
            if cur:
                units.append(cur)

    chunks: list[str] = []
    buf = ""
    for unit in units:
        if not buf:
            buf = unit
        elif len(buf) + 1 + len(unit) <= max_chunk_chars:
            buf = f"{buf}\n{unit}"
        else:
            chunks.append(buf)
            if len(chunks) >= max_chunks:
                buf = ""
                break
            buf = unit
    if buf and len(chunks) < max_chunks:
        chunks.append(buf)
    return tuple(chunks)


def _validate_endpoint(endpoint: str, protocol: str) -> str:
    proto = str(protocol or "openai_chat").strip().lower()
    if proto not in ("openai_chat", "ollama_chat"):
        raise TranslationUnavailable("LLM_TRANS_INVALID_PROTOCOL")
    expected_path = "/v1/chat/completions" if proto == "openai_chat" else "/api/chat"
    try:
        parsed = urlsplit(str(endpoint or "").strip())
    except ValueError as exc:
        raise TranslationUnavailable("LLM_TRANS_INVALID_ENDPOINT") from exc
    if (
        not parsed.hostname
        or parsed.scheme not in ("http", "https")
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/", expected_path)
    ):
        raise TranslationUnavailable("LLM_TRANS_INVALID_ENDPOINT")
    base = str(endpoint).strip().rstrip("/")
    if parsed.path in ("", "/"):
        return base + expected_path
    return base


def _extract_translated_text(raw_content: str) -> str:
    text = str(raw_content or "").strip()
    if not text:
        raise TranslationUnavailable("LLM_TRANS_EMPTY_RESPONSE")
    fence = _JSON_FENCE_RE.search(text)
    candidate = fence.group(1).strip() if fence else text
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(candidate[start : end + 1])
            if isinstance(parsed, dict):
                for key in ("english_text", "translation", "text"):
                    val = parsed.get(key)
                    if isinstance(val, str) and val.strip():
                        return sanitize_text(val.strip())
        except ValueError:
            pass
    # Accept plain translated text if JSON mode returned plain English prose.
    if not candidate.startswith("{"):
        return sanitize_text(candidate)
    raise TranslationUnavailable("LLM_TRANS_INVALID_JSON")


class LLMTranslationProvider:
    """Protocol-neutral translator via 9router (OpenAI-compatible) or Ollama chat."""

    def __init__(
        self,
        *,
        endpoint: str,
        model: str = DEFAULT_PRIMARY_MODEL,
        api_key: str = "",
        protocol: str = "openai_chat",
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        total_budget_seconds: float = DEFAULT_TOTAL_BUDGET_SECONDS,
        max_chunk_chars: int = DEFAULT_MAX_CHUNK_CHARS,
        max_chunks: int = DEFAULT_MAX_CHUNKS,
        fallback_providers: tuple[LLMTranslationProvider, ...] | list[LLMTranslationProvider] = (),
    ) -> None:
        self.protocol = str(protocol or "openai_chat").strip().lower()
        self.endpoint = _validate_endpoint(endpoint, self.protocol)
        if not _MODEL_RE.fullmatch(model):
            raise TranslationUnavailable("LLM_TRANS_INVALID_MODEL")
        if not 1.0 <= float(timeout_seconds) <= 30.0:
            raise TranslationUnavailable("LLM_TRANS_INVALID_TIMEOUT")
        if not 1.0 <= float(total_budget_seconds) <= 45.0:
            raise TranslationUnavailable("LLM_TRANS_INVALID_TIMEOUT")
        self.model = model
        self._api_key = str(api_key or "")
        if any(ch in self._api_key for ch in "\r\n"):
            raise TranslationUnavailable("LLM_TRANS_INVALID_KEY")
        self.timeout_seconds = float(timeout_seconds)
        self.total_budget_seconds = float(total_budget_seconds)
        self.max_chunk_chars = int(max_chunk_chars)
        self.max_chunks = int(max_chunks)
        self.endpoint_digest = hashlib.sha256(self.endpoint.encode("utf-8")).hexdigest()[:16]
        self.fallback_providers: tuple[LLMTranslationProvider, ...] = tuple(fallback_providers)

    @classmethod
    def from_environment(cls) -> LLMTranslationProvider:
        def _env(name: str) -> str:
            return (os.getenv(name) or "").strip()

        endpoint = _env("LLM_TRANS_URL") or _env("LLM_TRANS_MODEL_URL")
        if not endpoint:
            raise TranslationUnavailable("LLM_TRANS_NOT_CONFIGURED")
        protocol = (_env("LLM_TRANS_PROVIDER_TYPE") or "openai_chat").lower()
        model = _env("LLM_TRANS_MODEL") or _env("LLM_TRANS_MODEL_NAME") or DEFAULT_PRIMARY_MODEL
        api_key = _env("LLM_TRANS_API_KEY") or _env("LLM_TRANS_KEY")
        try:
            timeout = float(_env("LLM_TRANS_TIMEOUT_SECONDS") or DEFAULT_TIMEOUT_SECONDS)
            budget = float(_env("LLM_TRANS_TOTAL_BUDGET_SECONDS") or DEFAULT_TOTAL_BUDGET_SECONDS)
            max_chunk_chars = int(_env("LLM_TRANS_MAX_CHUNK_CHARS") or DEFAULT_MAX_CHUNK_CHARS)
            max_chunks = int(_env("LLM_TRANS_MAX_CHUNKS") or DEFAULT_MAX_CHUNKS)
        except ValueError as exc:
            raise TranslationUnavailable("LLM_TRANS_INVALID_CONFIG") from exc

        fallbacks: list[LLMTranslationProvider] = []
        fb_model = _env("LLM_TRANS_FALLBACK_MODEL") or _env("LLM_TRANS_FALLBACK_MODEL_NAME")
        fb_url = _env("LLM_TRANS_FALLBACK_URL") or endpoint
        if fb_model or (_env("LLM_TRANS_FALLBACK_URL") and fb_url != endpoint):
            fb_proto = (_env("LLM_TRANS_FALLBACK_PROVIDER_TYPE") or protocol).lower()
            fb_resolved_model = fb_model or model
            fb_key = (
                _env("LLM_TRANS_FALLBACK_API_KEY")
                or _env("LLM_TRANS_FALLBACK_KEY")
                or (api_key if urlsplit(fb_url).hostname == urlsplit(endpoint).hostname else "")
            )
            try:
                fb_timeout = float(_env("LLM_TRANS_FALLBACK_TIMEOUT_SECONDS") or timeout)
            except ValueError as exc:
                raise TranslationUnavailable("LLM_TRANS_INVALID_TIMEOUT") from exc
            if (fb_url, fb_resolved_model, fb_proto) != (endpoint, model, protocol):
                fallbacks.append(
                    cls(
                        endpoint=fb_url,
                        model=fb_resolved_model,
                        api_key=fb_key,
                        protocol=fb_proto,
                        timeout_seconds=fb_timeout,
                        total_budget_seconds=budget,
                        max_chunk_chars=max_chunk_chars,
                        max_chunks=max_chunks,
                    )
                )
        return cls(
            endpoint=endpoint,
            model=model,
            api_key=api_key,
            protocol=protocol,
            timeout_seconds=timeout,
            total_budget_seconds=budget,
            max_chunk_chars=max_chunk_chars,
            max_chunks=max_chunks,
            fallback_providers=tuple(fallbacks),
        )

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def _build_payload(self, chunk: str) -> dict[str, Any]:
        sys_msg = (
            "You are a financial and macroeconomic news translator. "
            "Translate the user's Telegram message into concise, accurate English. "
            "Preserve all numbers, percentages, prices, asset tickers, dates, and central bank or person names verbatim. "
            "Keep bullet points or numbered items intact. Do not add commentary or trading advice. "
            'Reply strictly with JSON: {"english_text": "..."}'
        )
        messages = [
            {"role": "system", "content": sys_msg},
            {"role": "user", "content": chunk},
        ]
        if self.protocol == "ollama_chat":
            return {
                "model": self.model,
                "messages": messages,
                "stream": False,
                "format": "json",
                "options": {"temperature": 0, "num_predict": 450},
            }
        return {
            "model": self.model,
            "messages": messages,
            "temperature": 0,
            "max_tokens": 450,
            "stream": False,
            "response_format": {"type": "json_object"},
        }

    def _translate_chunk_once(self, chunk: str, *, timeout_override: float | None = None) -> str:
        eff_timeout = (
            self.timeout_seconds
            if timeout_override is None
            else max(1.0, min(self.timeout_seconds, float(timeout_override)))
        )
        payload = self._build_payload(chunk)
        try:
            with httpx.Client(
                timeout=httpx.Timeout(eff_timeout, connect=min(2.0, eff_timeout)),
                follow_redirects=False,
                trust_env=False,
            ) as client:
                response = client.post(self.endpoint, json=payload, headers=self._headers())
                if response.status_code == 429:
                    raise TranslationUnavailable("LLM_TRANS_RATE_LIMITED")
                if response.status_code in (401, 403):
                    raise TranslationUnavailable("LLM_TRANS_AUTH_FAILED")
                if response.status_code >= 400:
                    raise TranslationUnavailable(f"LLM_TRANS_HTTP_{response.status_code}")
                if len(response.content) > _MAX_RESPONSE_BYTES:
                    raise TranslationUnavailable("LLM_TRANS_RESPONSE_TOO_LARGE")
                raw = response.json()
        except TranslationUnavailable:
            raise
        except httpx.TimeoutException as exc:
            raise TranslationUnavailable("LLM_TRANS_TIMEOUT") from exc
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            raise TranslationUnavailable("LLM_TRANS_UNAVAILABLE") from exc

        if not isinstance(raw, dict):
            raise TranslationUnavailable("LLM_TRANS_INVALID_RESPONSE")
        if self.protocol == "ollama_chat":
            msg = raw.get("message")
            content = msg.get("content") if isinstance(msg, dict) else raw.get("response")
        else:
            choices = raw.get("choices")
            if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                raise TranslationUnavailable("LLM_TRANS_INVALID_RESPONSE")
            msg = choices[0].get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, str):
            raise TranslationUnavailable("LLM_TRANS_INVALID_RESPONSE")
        return _extract_translated_text(content)

    def translate_to_english(self, text: str) -> TranslationResult:
        """Translate non-ASCII / Vietnamese text to English with chunking and fallback."""
        start = time.monotonic()
        clean_src = sanitize_text(str(text or "").strip())
        if not clean_src or not needs_translation(clean_src):
            return TranslationResult(
                text=clean_src[:_MAX_OUTPUT_CHARS],
                status="SKIPPED_ENGLISH",
                model="NONE",
                fallback_used=False,
                chunks_total=0,
                chunks_translated=0,
                latency_ms=0,
            )

        chunks = chunk_text(
            clean_src,
            max_chunk_chars=self.max_chunk_chars,
            max_chunks=self.max_chunks,
        )
        deadline = start + self.total_budget_seconds
        translated_parts: list[str] = []
        chunks_translated = 0
        chunks_glossary = 0
        chunks_needed = 0
        fallback_used = False
        used_model = self.model
        last_reason = ""

        for chunk in chunks:
            if not needs_translation(chunk):
                translated_parts.append(chunk)
                continue
            chunks_needed += 1
            remaining = deadline - time.monotonic()
            if remaining < 1.0:
                gl_text, gl_hits = glossary_translate(chunk)
                if gl_hits > 0:
                    translated_parts.append(gl_text)
                    chunks_glossary += 1
                else:
                    translated_parts.append(chunk)
                last_reason = "LLM_TRANS_BUDGET_EXHAUSTED"
                continue
            try:
                out = self._translate_chunk_once(chunk, timeout_override=remaining)
                translated_parts.append(out)
                chunks_translated += 1
            except TranslationUnavailable as primary_exc:
                last_reason = str(primary_exc)
                fb_done = False
                for fb in self.fallback_providers:
                    fb_rem = deadline - time.monotonic()
                    if fb_rem < 1.0:
                        break
                    try:
                        out = fb._translate_chunk_once(chunk, timeout_override=fb_rem)
                        translated_parts.append(out)
                        chunks_translated += 1
                        fallback_used = True
                        used_model = fb.model
                        fb_done = True
                        break
                    except TranslationUnavailable as fb_exc:
                        last_reason = str(fb_exc)
                if not fb_done:
                    gl_text, gl_hits = glossary_translate(chunk)
                    if gl_hits > 0:
                        translated_parts.append(gl_text)
                        chunks_glossary += 1
                        fallback_used = True
                    else:
                        translated_parts.append(chunk)

        latency_ms = int((time.monotonic() - start) * 1000)
        joined = "\n".join(part for part in translated_parts if part).strip()[:_MAX_OUTPUT_CHARS]
        if chunks_needed == 0:
            status = "SKIPPED_ENGLISH"
            final_model = "NONE"
        elif chunks_translated == chunks_needed:
            status = "TRANSLATED"
            final_model = used_model
        elif chunks_translated > 0:
            status = "PARTIAL_FALLBACK"
            final_model = used_model
        elif chunks_glossary > 0:
            status = "FALLBACK_GLOSSARY"
            final_model = GLOSSARY_MODEL_ID
            fallback_used = True
        else:
            status = "FALLBACK_RAW"
            final_model = self.model
        return TranslationResult(
            text=joined or clean_src[:_MAX_OUTPUT_CHARS],
            status=status,
            model=final_model,
            fallback_used=fallback_used,
            chunks_total=len(chunks),
            chunks_translated=chunks_translated,
            latency_ms=latency_ms,
            reason=last_reason if status in ("PARTIAL_FALLBACK", "FALLBACK_GLOSSARY", "FALLBACK_RAW") else "",
        )


NewsTranslationProvider = LLMTranslationProvider
LLMTransProvider = LLMTranslationProvider

__all__ = [
    "DEFAULT_FALLBACK_MODEL",
    "DEFAULT_PRIMARY_MODEL",
    "GLOSSARY_MODEL_ID",
    "LLMTransProvider",
    "LLMTranslationProvider",
    "NewsTranslationProvider",
    "TranslationProviderProtocol",
    "TranslationResult",
    "TranslationUnavailable",
    "chunk_text",
    "glossary_translate",
    "needs_translation",
]
