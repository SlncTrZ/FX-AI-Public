"""Shared per-account symbol mapping persistence and ambiguity listing.

Updated: 2026-12-05 00:16
Kept separate from ``forex_ai.mt5.symbols`` so sealed strategy package pins
remain bit-for-bit untouched while all runtime consumers (observer, dashboard
ticks, candle export, context builder, bind CLI) share one account-scoped
mapping file without manual per-unit systemd environment overrides.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any, Mapping

from forex_ai.mt5.symbols import (
    parse_account_symbol_map,
    resolve_symbol_strict,
    validate_contract_metadata,
)

_SYMBOL_MAP_PATH_ENV = "FOREX_AI_ACCOUNT_SYMBOL_MAP_PATH"
_smap_cache_lock = threading.Lock()
_smap_cached_key: tuple[str, int, int] | None = None
_smap_cached_entries: list[dict[str, Any]] | None = None


def account_symbol_map_path(path: Path | None = None) -> Path:
    if path is not None:
        return Path(path).expanduser()
    explicit = (os.getenv(_SYMBOL_MAP_PATH_ENV) or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    cfg_dir = (os.getenv("FOREX_AI_CONFIG_DIR") or "").strip()
    if cfg_dir:
        return Path(cfg_dir).expanduser() / "account-symbol-map.json"
    return Path.home() / ".config" / "forex-ai" / "account-symbol-map.json"


def load_persisted_account_symbol_map(path: Path | None = None) -> list[dict[str, Any]]:
    """Read shared per-account symbol mappings (cached by mtime/size)."""
    global _smap_cached_key, _smap_cached_entries
    target = account_symbol_map_path(path)
    try:
        st = target.stat()
    except OSError:
        return []
    key = (str(target), st.st_mtime_ns, st.st_size)
    with _smap_cache_lock:
        if _smap_cached_key == key and _smap_cached_entries is not None:
            return _smap_cached_entries
    try:
        raw = target.read_text(encoding="utf-8")
        entries = parse_account_symbol_map(raw)
    except (OSError, ValueError):
        return []
    with _smap_cache_lock:
        _smap_cached_key = key
        _smap_cached_entries = entries
    return entries


def save_account_symbol_mapping(
    account: Mapping[str, Any],
    symbols_map: Mapping[str, str],
    *,
    path: Path | None = None,
) -> Path:
    """Persist symbol mapping scoped strictly to (login, server, currency)."""
    global _smap_cached_key, _smap_cached_entries
    target = account_symbol_map_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    login = int(str(account["login"]).strip())
    server = str(account["server"]).strip()
    currency = str(account["currency"]).strip().upper()
    clean = {str(k).strip(): str(v).strip() for k, v in symbols_map.items() if str(k).strip() and str(v).strip()}

    existing = load_persisted_account_symbol_map(target)
    updated: list[dict[str, Any]] = []
    replaced = False
    for entry in existing:
        if (entry["login"], entry["server"], entry["currency"]) == (login, server, currency):
            merged = dict(entry["symbols"])
            merged.update(clean)
            updated.append({"login": login, "server": server, "currency": currency, "symbols": merged})
            replaced = True
        else:
            updated.append(entry)
    if not replaced:
        updated.append({"login": login, "server": server, "currency": currency, "symbols": clean})
    validated = parse_account_symbol_map(updated)
    encoded = json.dumps(validated, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".account-symbol-map.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(encoded)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    with _smap_cache_lock:
        _smap_cached_key = None
        _smap_cached_entries = None
    return target


def list_symbol_candidates(base: str, available: list[dict[str, Any]]) -> list[str]:
    """Return all broker symbols matching canonical ``base`` without guessing."""
    names = [str(item.get("name", "")) for item in available if item.get("name")]
    if base in names:
        return [base]
    base_upper = base.upper()
    canonical = base_upper
    for sfx in ("M", "C", "SC", "PRO", "RAW", "ZERO", "_I", ".A", ".R", ".PRO"):
        if canonical.endswith(sfx) and len(canonical) > len(sfx) + 4:
            canonical = canonical[:-len(sfx)]
            break
    prefix: list[str] = []
    for name in sorted({n for n in names if n.upper().startswith(canonical)}):
        suffix = name[len(canonical):]
        if canonical.endswith("USD") and suffix.upper().startswith("T"):
            continue
        prefix.append(name)
    return prefix or sorted({name for name in names if canonical in name.upper()})


def resolve_account_symbol(
    base: str,
    available: list[dict[str, Any]],
    account: dict[str, Any],
    *,
    check_trading: bool = False,
) -> str | None:
    """Resolve explicit env mapping, then persisted per-account mapping, then strict unambiguous alias."""
    # 1. Explicit env override takes precedence when configured for this account.
    raw_env = (os.getenv("FOREX_AI_SYMBOL_MAP") or "").strip()
    env_entries = parse_account_symbol_map(raw_env) if raw_env else []
    if base.upper().endswith("USD"):
        available = [item for item in available if base.upper() + "T" not in str(item.get("name", "")).upper()]

    # 2. Shared persisted per-account mapping (never crosses accounts).
    acc_login = None
    if account.get("login") is not None:
        try:
            acc_login = int(str(account["login"]).strip())
        except (ValueError, TypeError):
            pass
    acc_server = str(account.get("server") or "").strip()
    acc_currency = str(account.get("currency") or "").strip().upper()
    def mapped_targets():
        yield from env_entries
        yield from load_persisted_account_symbol_map()

    for entry in mapped_targets():
        if (entry["login"], entry["server"], entry["currency"]) == (acc_login, acc_server, acc_currency):
            if base in entry["symbols"]:
                target = entry["symbols"][base]
                for item in available:
                    if item.get("name") == target:
                        if any(k in item for k in ("trade_contract_size", "digits", "point", "trade_mode")):
                            ok, _ = validate_contract_metadata(item, check_trading=check_trading)
                            if not ok:
                                return None
                        return target
                return None

    # 3. Strict unambiguous broker alias fallback (fail closed if ambiguous).
    candidate = resolve_symbol_strict(base, available)
    for item in available:
        if candidate is not None and item.get("name") == candidate:
            if any(k in item for k in ("trade_contract_size", "digits", "point", "trade_mode")):
                if not validate_contract_metadata(item, check_trading=check_trading)[0]:
                    return None
            return candidate
    return None
