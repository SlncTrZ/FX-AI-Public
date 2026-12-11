from __future__ import annotations

import hashlib
import json
import os
from typing import Any, Mapping
from types import MappingProxyType


# Explicit broker suffix/alias map matching config/risk.yaml and config/symbols.yaml.
# Never guess unmapped symbols (e.g., BTCUSDT must never become BTCUSD).
DEFAULT_SYMBOL_ALIASES: Mapping[str, str] = MappingProxyType({
    "XAUUSDM": "XAUUSD",
    "XAUUSDC": "XAUUSD",
    "GOLD": "XAUUSD",
    "EURUSDM": "EURUSD",
    "EURUSDC": "EURUSD",
    "USDJPYM": "USDJPY",
    "USDJPYC": "USDJPY",
    "BTCUSDM": "BTCUSD",
    "BTCUSDC": "BTCUSD",
    "GBPUSDM": "GBPUSD",
    "GBPUSDC": "GBPUSD",
})

def normalize_symbol(
    symbol: str,
    *,
    symbol_aliases: Mapping[str, str] | None = None,
    use_defaults: bool = True,
) -> str:
    """Resolve explicit broker/alias symbol names acyclically without suffix guessing.

    Updated: 2026-11-10 11:58
    """
    raw = str(symbol or "").strip().upper()
    if not raw:
        raise ValueError("SYMBOL_REQUIRED")

    merged: dict[str, str] = dict(DEFAULT_SYMBOL_ALIASES) if use_defaults else {}
    if symbol_aliases:
        for k, v in symbol_aliases.items():
            key = str(k or "").strip().upper()
            val = str(v or "").strip().upper()
            if not key or not val:
                raise ValueError("INVALID_SYMBOL_ALIAS_ENTRY")
            merged[key] = val

    seen: set[str] = set()
    cur = raw
    while cur in merged and merged[cur] != cur:
        if cur in seen:
            raise ValueError(f"SYMBOL_ALIAS_CYCLE:{raw}")
        seen.add(cur)
        cur = merged[cur]
    return cur


# Canonical instruments the platform understands. Longest-first matching keeps
# e.g. ``XAUUSD`` from being shadowed by a shorter root.
CANONICAL_INSTRUMENTS: tuple[str, ...] = (
    "XAUUSD",
    "XAGUSD",
    "BTCUSD",
    "ETHUSD",
    "EURUSD",
    "GBPUSD",
    "AUDUSD",
    "NZDUSD",
    "USDCAD",
    "USDCHF",
    "USDJPY",
    "US30",
    "NAS100",
    "SPX500",
)

# Broker names that do not carry the canonical root (metals shorthand).
INSTRUMENT_ALIASES: Mapping[str, str] = {
    "GOLD": "XAUUSD",
    "SILVER": "XAGUSD",
}

# Longest broker decoration we accept after the canonical root ("m", "c",
# ".a", "-5", "SC", "RAW", ...). Anything longer is a different contract.
_MAX_BROKER_SUFFIX = 4


def canonical_instrument(symbol: str | None) -> str | None:
    """Return the canonical instrument for a broker symbol, or ``None``."""
    raw = str(symbol or "").strip().upper()
    if not raw:
        return None
    if raw in INSTRUMENT_ALIASES:
        return INSTRUMENT_ALIASES[raw]
    for instrument in sorted(CANONICAL_INSTRUMENTS, key=len, reverse=True):
        if not raw.startswith(instrument):
            continue
        tail = raw[len(instrument):]
        if not tail:
            return instrument
        if len(tail) > _MAX_BROKER_SUFFIX:
            continue
        # A USDT pair is a different instrument, not a USD-account variant.
        if instrument.endswith("USD") and tail.startswith("T"):
            continue
        return instrument
    return None




def parse_account_symbol_map(raw_map: str | list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Parse and rigorously validate account symbol mapping schema."""
    if isinstance(raw_map, str):
        try:
            entries = json.loads(raw_map)
        except (json.JSONDecodeError, ValueError) as err:
            raise ValueError(f"INVALID_ACCOUNT_SYMBOL_MAP:MALFORMED_JSON:{err}") from err
    elif isinstance(raw_map, list):
        entries = raw_map
    else:
        raise ValueError("INVALID_ACCOUNT_SYMBOL_MAP:NOT_A_LIST")

    if not isinstance(entries, list):
        raise ValueError("INVALID_ACCOUNT_SYMBOL_MAP:NOT_A_LIST")

    seen_accounts: set[tuple[int, str, str]] = set()
    validated: list[dict[str, Any]] = []

    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(f"INVALID_ACCOUNT_SYMBOL_MAP:INVALID_ENTRY:idx_{idx}_not_a_dict")

        raw_login = entry.get("login")
        try:
            if raw_login is None or isinstance(raw_login, bool):
                raise ValueError("missing_login")
            login = int(str(raw_login).strip())
        except (ValueError, TypeError):
            raise ValueError(f"INVALID_ACCOUNT_SYMBOL_MAP:INVALID_ENTRY:idx_{idx}_invalid_login")

        server = str(entry.get("server") or "").strip()
        if not server:
            raise ValueError(f"INVALID_ACCOUNT_SYMBOL_MAP:INVALID_ENTRY:idx_{idx}_empty_server")

        currency = str(entry.get("currency") or "").strip().upper()
        if not currency:
            raise ValueError(f"INVALID_ACCOUNT_SYMBOL_MAP:INVALID_ENTRY:idx_{idx}_empty_currency")

        symbols_raw = entry.get("symbols")
        if not isinstance(symbols_raw, dict):
            raise ValueError(f"INVALID_ACCOUNT_SYMBOL_MAP:INVALID_ENTRY:idx_{idx}_symbols_not_dict")

        clean_symbols: dict[str, str] = {}
        for k, v in symbols_raw.items():
            base_sym = str(k or "").strip()
            broker_sym = str(v or "").strip()
            if not base_sym or not broker_sym:
                raise ValueError(f"INVALID_ACCOUNT_SYMBOL_MAP:INVALID_ENTRY:idx_{idx}_empty_symbol_mapping")
            clean_symbols[base_sym] = broker_sym

        account_key = (login, server, currency)
        if account_key in seen_accounts:
            raise ValueError(f"DUPLICATE_ACCOUNT_SYMBOL_MAP:DUPLICATE_ENTRY:{account_key}")
        seen_accounts.add(account_key)

        validated.append({
            "login": login,
            "server": server,
            "currency": currency,
            "symbols": clean_symbols,
        })

    return validated


def validate_contract_metadata(info: Mapping[str, Any], *, check_trading: bool = False) -> tuple[bool, str]:
    """Verify that contract metadata satisfies exchange constraints and sanity rules."""
    name = str(info.get("name") or "").strip()
    if not name:
        return False, "EMPTY_NAME"

    contract_size = info.get("trade_contract_size")
    if contract_size is not None:
        try:
            cs = float(contract_size)
            if cs <= 0 or not (cs == cs):  # NaN check
                return False, "INVALID_CONTRACT_SIZE"
        except (ValueError, TypeError):
            return False, "INVALID_CONTRACT_SIZE"

    digits = info.get("digits")
    if digits is not None:
        try:
            d = int(digits)
            if d < 0:
                return False, "INVALID_DIGITS"
        except (ValueError, TypeError):
            return False, "INVALID_DIGITS"

    point = info.get("point")
    if point is not None:
        try:
            p = float(point)
            if p <= 0 or not (p == p):
                return False, "INVALID_POINT"
        except (ValueError, TypeError):
            return False, "INVALID_POINT"

    if "volume_min" in info:
        try:
            vmin = float(info["volume_min"])
            if vmin <= 0 or not (vmin == vmin):
                return False, "INVALID_VOLUME_MIN"
        except (ValueError, TypeError):
            return False, "INVALID_VOLUME_MIN"

    if "volume_step" in info:
        try:
            vstep = float(info["volume_step"])
            if vstep <= 0 or not (vstep == vstep):
                return False, "INVALID_VOLUME_STEP"
        except (ValueError, TypeError):
            return False, "INVALID_VOLUME_STEP"

    if "volume_max" in info and "volume_min" in info:
        try:
            vmax = float(info["volume_max"])
            vmin = float(info["volume_min"])
            if vmax < vmin:
                return False, "VOLUME_MAX_LESS_THAN_MIN"
        except (ValueError, TypeError):
            pass

    raw_tick_size = info.get("trade_tick_size") if "trade_tick_size" in info else info.get("tick_size")
    if raw_tick_size is not None:
        try:
            ts = float(raw_tick_size)
            if ts <= 0 or not (ts == ts):
                return False, "INVALID_TICK_SIZE"
        except (ValueError, TypeError):
            return False, "INVALID_TICK_SIZE"

    if check_trading and "trade_mode" in info:
        try:
            mode = int(info["trade_mode"])
            if mode == 0:  # SYMBOL_TRADE_MODE_DISABLED
                return False, "TRADE_MODE_DISABLED"
        except (ValueError, TypeError):
            return False, "TRADE_MODE_DISABLED"

    return True, "VALID"


def contract_fingerprint(info: Mapping[str, Any]) -> str:
    """Compute deterministic SHA-256 fingerprint of critical contract specifications."""
    tick_size = info.get("trade_tick_size") or info.get("tick_size") or ""
    fields = [
        str(info.get("name") or ""),
        str(info.get("currency_base") or ""),
        str(info.get("currency_profit") or ""),
        str(info.get("currency_margin") or ""),
        str(info.get("trade_contract_size") or ""),
        str(info.get("digits") or ""),
        str(info.get("point") or ""),
        str(info.get("volume_min") or ""),
        str(info.get("volume_step") or ""),
        str(info.get("volume_max") or ""),
        str(tick_size),
        str(info.get("trade_mode") or ""),
    ]
    raw = "|".join(fields).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def account_mapping_fingerprint(mapping: Mapping[str, str]) -> str:
    """Compute deterministic SHA-256 fingerprint of canonical symbol mapping."""
    pairs = [f"{k}:{mapping[k]}" for k in sorted(mapping.keys())]
    raw = ",".join(pairs).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def resolve_symbol(base: str, available: list[dict[str, Any]]) -> str | None:
    names = [str(item.get("name", "")) for item in available]
    if base in names:
        return base

    base_upper = base.upper()
    candidates = [name for name in names if name.upper().startswith(base_upper)]
    if not candidates:
        candidates = [name for name in names if base_upper in name.upper()]
    if not candidates:
        return None

    # Prefer shortest broker suffix/prefix variant, then lexical stability.
    candidates.sort(key=lambda name: (abs(len(name) - len(base)), len(name), name))
    return candidates[0]


def resolve_account_symbol(
    base: str,
    available: list[dict[str, Any]],
    account: dict[str, Any],
    *,
    check_trading: bool = False,
) -> str | None:
    """Resolve only explicit exact-account mappings or unambiguous aliases."""
    raw_env = os.getenv("FOREX_AI_SYMBOL_MAP", "[]")
    entries = parse_account_symbol_map(raw_env)

    acc_login = None
    if account.get("login") is not None:
        try:
            acc_login = int(str(account["login"]).strip())
        except (ValueError, TypeError):
            pass

    acc_server = str(account.get("server") or "").strip()
    acc_currency = str(account.get("currency") or "").strip().upper()

    matches = [
        entry for entry in entries
        if entry["login"] == acc_login
        and entry["server"] == acc_server
        and entry["currency"] == acc_currency
    ]

    mapping = matches[0]["symbols"] if matches else {}
    if base in mapping:
        target = mapping[base]
        for item in available:
            if item.get("name") == target:
                if any(k in item for k in ("trade_contract_size", "digits", "point", "trade_mode")):
                    ok, _ = validate_contract_metadata(item, check_trading=check_trading)
                    if not ok:
                        return None
                return target
        return None

    candidate = resolve_symbol_strict(base, available)
    if candidate is not None:
        for item in available:
            if item.get("name") == candidate:
                if any(k in item for k in ("trade_contract_size", "digits", "point", "trade_mode")):
                    ok, _ = validate_contract_metadata(item, check_trading=check_trading)
                    if not ok:
                        return None
                return candidate
    return None


def resolve_symbol_strict(base: str, available: list[dict[str, Any]]) -> str | None:
    """Fail closed when broker aliases are ambiguous.

    Exact match always wins. Otherwise exactly one suffix/prefix/substring candidate
    must exist; guessing between multiple live broker symbols is unsafe.
    """
    names = [str(item.get("name", "")) for item in available if item.get("name")]
    if base in names:
        return base
    base_upper = base.upper()
    canonical = base_upper
    for sfx in ("M", "C", "SC", "PRO", "RAW", "ZERO", "_I", ".A", ".R", ".PRO"):
        if canonical.endswith(sfx) and len(canonical) > len(sfx) + 4:
            canonical = canonical[:-len(sfx)]
            break

    prefix: list[str] = []
    for name in sorted({n for n in names if n.upper().startswith(canonical)}):
        suffix = name[len(canonical):]
        # If base ends in USD and suffix starts with T/t, it's a USDT instrument, not a USD account variant
        if canonical.endswith("USD") and suffix.upper().startswith("T"):
            continue
        prefix.append(name)
    candidates = prefix or sorted({name for name in names if canonical in name.upper()})
    if len(candidates) != 1:
        return None
    return candidates[0]
