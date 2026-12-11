"""Context and Error Sanitization — strip broker account/server/comment/secrets before model/audit boundaries.
Updated: 2026-11-10 14:40.
"""
from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

SAFE_ACCOUNT_FIELDS: tuple[str, ...] = (
    "currency",
    "balance",
    "equity",
    "profit",
    "margin",
    "margin_free",
    "margin_level",
    "leverage",
    "trade_allowed",
    "trade_expert",
    "balance_usd_equivalent",
    "equity_usd_equivalent",
    "profit_usd_equivalent",
    "margin_usd_equivalent",
    "margin_free_usd_equivalent",
)

SAFE_POSITION_FIELDS: tuple[str, ...] = (
    "symbol",
    "type",
    "volume",
    "price_open",
    "sl",
    "tp",
    "price_current",
    "swap",
    "profit",
)

FORBIDDEN_EXACT_KEYS: frozenset[str] = frozenset({
    "login",
    "account_login",
    "account_number",
    "account_id",
    "account_name",
    "server",
    "broker_server",
    "company",
    "comment",
    "order_comment",
    "position_comment",
    "deal_comment",
    "magic",
    "password",
    "passwd",
    "passw",
    "secret",
    "secrets",
    "api_key",
    "apikey",
    "token",
    "access_token",
    "refresh_token",
    "secret_token",
    "auth",
    "authorization",
    "credential",
    "credentials",
    "private_key",
    "endpoint_secret",
    "ollama_key",
})

_FORBIDDEN_KEY_RE = re.compile(
    r"(?:^|_)(?:passw\w*|secret\w*|api_?key|apikey|token|credential\w*|authorization|private_?key|"
    r"account_?login|account_?number|account_?id|broker_?server|comment)(?:$|_)",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_SK_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{6,}\b")
_URL_CREDS_RE = re.compile(r"(https?://)([^/\s:@]+):([^/\s@]+)@", re.IGNORECASE)
_URL_QUERY_SECRET_RE = re.compile(
    r"([?&](?:api_?key|token|secret|password|auth|key)=)[^&\s]+",
    re.IGNORECASE,
)


def is_forbidden_key(key: object) -> bool:
    if not isinstance(key, str):
        return False
    lowered = key.strip().lower()
    return lowered in FORBIDDEN_EXACT_KEYS or bool(_FORBIDDEN_KEY_RE.search(lowered))


def sanitize_text(value: str) -> str:
    text = _BEARER_RE.sub(r"\1[REDACTED]", value)
    text = _SK_KEY_RE.sub("[REDACTED_KEY]", text)
    text = _URL_CREDS_RE.sub(r"\1[REDACTED]@", text)
    text = _URL_QUERY_SECRET_RE.sub(r"\1[REDACTED]", text)
    return text


def sanitize_error_text(message: object, *, max_len: int = 300) -> str:
    cleaned = sanitize_text(str(message or ""))
    # Also strip standalone internal URLs from outward error strings
    cleaned = re.sub(r"https?://\S+", "[REDACTED_URL]", cleaned)
    return cleaned[:max_len]


def sanitize_account(account: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(account, Mapping):
        return {}
    out: dict[str, Any] = {}
    for field in SAFE_ACCOUNT_FIELDS:
        if field in account:
            val = account[field]
            out[field] = sanitize_text(val) if isinstance(val, str) else val
    if out.get("currency") == "USC":
        for key in ("balance", "equity", "profit", "margin", "margin_free"):
            value = out.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                out[f"{key}_usd_equivalent"] = value / 100.0
    return out


def sanitize_positions(positions: Sequence[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    if not positions:
        return []
    cleaned: list[dict[str, Any]] = []
    for pos in positions:
        if not isinstance(pos, Mapping):
            continue
        item: dict[str, Any] = {}
        for field in SAFE_POSITION_FIELDS:
            if field in pos:
                val = pos[field]
                item[field] = sanitize_text(val) if isinstance(val, str) else val
        cleaned.append(item)
    return cleaned


def sanitize_context(payload: Any) -> Any:
    """Recursively strip account login, broker server, comments and secrets without mutating input."""
    if isinstance(payload, Mapping):
        out: dict[Any, Any] = {}
        for k, v in payload.items():
            if is_forbidden_key(k):
                continue
            if k == "account" and isinstance(v, Mapping):
                out[k] = sanitize_account(v)
            elif k in ("positions", "all_open_positions", "positions_for_symbol") and isinstance(v, (list, tuple)):
                out[k] = sanitize_positions(v)
            else:
                out[k] = sanitize_context(v)
        return out
    if isinstance(payload, list):
        return [sanitize_context(item) for item in payload]
    if isinstance(payload, tuple):
        return tuple(sanitize_context(item) for item in payload)
    if isinstance(payload, str):
        return sanitize_text(payload)
    return payload
