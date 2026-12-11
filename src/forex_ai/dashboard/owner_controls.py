"""Bounded per-instance owner controls: CAS, audit, worker ACK rollback, release & post-edit fences.

Updated: 2026-11-10 15:50.
No broker orders are placed here. Strategy YAML and SQLite audit remain isolated from session reset.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import logging
import math
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Callable, Mapping

import yaml
from pydantic import ValidationError

logger = logging.getLogger(__name__)

from forex_ai.config import load_runtime_config
from forex_ai.dashboard.control import ControlDenied
from forex_ai.journal.db import utc_now_parts
from forex_ai.strategy.config_transaction import durable_config_update
from forex_ai.strategy.v3.registry import REGISTRY, StrategyRegistryError
from forex_ai.strategy.config import (
    SCHEMA_VERSION,
    VALID_TIMEFRAMES,
    StrategyConfigSnapshot,
    _compile,
    load_strategy_snapshot,
    runtime_strategy_path,
)

UTC = timezone.utc

MAX_CONTROL_PAYLOAD_BYTES = 2048
MAX_SYMBOLS_PER_INSTANCE = 8
MAX_NUMERIC_PERIOD_OR_BARS = 1000
MAX_EXPIRY_MINUTES = 1440
MAX_MULTIPLIER_OR_RATIO = 100.0
MAX_PRICE_DISTANCE_OR_USD = 100000.0
MAX_FIXED_LOT = 10.0

INSTANCE_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{1,63}$")
SYMBOL_RE = re.compile(r"^[A-Z]{3,8}[A-Z0-9]{0,4}[mc]?$")
RELEASE_TAG_RE = re.compile(r"^v0\.[0-9]+\.[0-9]+$")  # v0.2.x and future v0.x releases; anchored, numeric only. (2026-11-16, fix-all-2.)

RESET_ONLY_FIELDS = frozenset({
    "confirmation",
    "request_id",
    "expected_account",
    "reset_session",
    "reset_baseline",
    "session_id",
    "base_v0",
})
ARM_FORBIDDEN_RESET_FIELDS = frozenset({
    "request_id",
    "expected_account",
    "reset_session",
    "reset_baseline",
    "session_id",
    "base_v0",
})
CONFIG_ONLY_FIELDS = frozenset({
    "strategy_id",
    "instance_id",
    "strategy_type",
    "run_mode",
    "enabled",
    "revision",
    "instance_fingerprint",
    "parameters",
    "symbols",
    "operations",
    "operation",
    "catalog_fingerprint",
    "package_fingerprint",
    "preview_fingerprint",
    "expected_revision",
    "expected_instance_fingerprint",
    "verify_ack",
    "ack_timeout_seconds",
})
ALLOWED_INSTANCE_CONFIG_KEYS = frozenset({
    "instance_id",
    "strategy_id",
    "strategy_type",
    "run_mode",
    "parameters",
    "operating_profile",
    "symbols",
    "revision",
    "instance_fingerprint",
    "verify_ack",
    "ack_timeout_seconds",
})


def _get_header_list(headers: Any, name: str) -> list[str]:
    """Return all header values case-insensitively without collapsing duplicates. 2026-11-10 15:50."""
    if hasattr(headers, "get_all"):
        return list(headers.get_all(name, []))
    target = name.lower()
    if hasattr(headers, "items"):
        return [str(v) for k, v in headers.items() if str(k).lower() == target]
    return []


def validate_http_request_smuggling(headers: Any, *, method: str,
                                    max_bytes: int = MAX_CONTROL_PAYLOAD_BYTES) -> int:
    """Reject Transfer-Encoding and duplicate/malformed Content-Length headers. 2026-11-10 15:50."""
    if _get_header_list(headers, "Transfer-Encoding"):
        raise ControlDenied("INVALID_BODY_FRAMING", 400)
    cl_values = _get_header_list(headers, "Content-Length")
    upper_method = method.upper()
    if upper_method == "GET":
        if not cl_values:
            return 0
        if len(cl_values) != 1 or cl_values[0].strip() != "0":
            raise ControlDenied("INVALID_BODY_FRAMING", 400)
        return 0
    if len(cl_values) != 1:
        raise ControlDenied("INVALID_BODY_FRAMING", 400)
    raw_len = cl_values[0].strip()
    if not re.fullmatch(r"[0-9]+", raw_len):
        raise ControlDenied("INVALID_BODY_FRAMING", 400)
    length = int(raw_len)
    if not 1 <= length <= max_bytes:
        raise ControlDenied("INVALID_BODY_SIZE", 413)
    return length


def read_bounded_json_body(headers: Any, rfile: Any,
                           *, max_bytes: int = MAX_CONTROL_PAYLOAD_BYTES) -> tuple[bytes, dict[str, Any]]:
    """Read and parse bounded JSON dict after strict HTTP framing checks. 2026-11-10 15:50."""
    length = validate_http_request_smuggling(headers, method="POST", max_bytes=max_bytes)
    raw = rfile.read(length)
    if not isinstance(raw, (bytes, bytearray)) or len(raw) != length:
        raise ControlDenied("INCOMPLETE_BODY", 400)
    raw_bytes = bytes(raw)
    try:
        decoded = raw_bytes.decode("utf-8")
        data = json.loads(decoded)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError):
        raise ControlDenied("INVALID_JSON", 400) from None
    if not isinstance(data, dict):
        raise ControlDenied("INVALID_BODY", 400)
    return raw_bytes, data


def validate_payload_size(payload_or_bytes: Mapping[str, Any] | bytes | bytearray) -> int:
    """Enforce <= 2048 byte control payload cap. 2026-11-10 15:50."""
    if isinstance(payload_or_bytes, (bytes, bytearray)):
        size = len(payload_or_bytes)
        if not 1 <= size <= MAX_CONTROL_PAYLOAD_BYTES:
            raise ControlDenied("INVALID_BODY_SIZE", 413)
        return size
    if not isinstance(payload_or_bytes, Mapping):
        raise ControlDenied("INVALID_BODY", 400)
    try:
        encoded = json.dumps(payload_or_bytes, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (ValueError, TypeError):
        raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400) from None
    size = len(encoded)
    if size > MAX_CONTROL_PAYLOAD_BYTES:
        raise ControlDenied("INVALID_BODY_SIZE", 413)
    return size


def _iter_dict_keys(obj: Any, *, depth: int = 0) -> set[str]:
    if depth > 6:
        raise ControlDenied("INVALID_PAYLOAD_DEPTH", 400)
    keys: set[str] = set()
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            keys.add(str(k))
            keys.update(_iter_dict_keys(v, depth=depth + 1))
    elif isinstance(obj, (list, tuple)):
        if len(obj) > 64:
            raise ControlDenied("INVALID_PAYLOAD_ARRAY_SIZE", 400)
        for item in obj:
            keys.update(_iter_dict_keys(item, depth=depth + 1))
    return keys


def assert_config_reset_isolated(payload: Mapping[str, Any], *, context: str) -> None:
    """Reject reset fields in config/ARM operations and config fields in session reset. 2026-11-10 15:50."""
    if not isinstance(payload, Mapping):
        raise ControlDenied("INVALID_BODY", 400)
    all_keys = _iter_dict_keys(payload)
    action = str(payload.get("action") or "").strip().lower()
    if context == "config":
        if (all_keys & RESET_ONLY_FIELDS) or action == "reset_session":
            raise ControlDenied("RESET_CONFIG_ISOLATION_VIOLATION", 400)
    elif context == "arm":
        if (
            (all_keys & ARM_FORBIDDEN_RESET_FIELDS)
            or payload.get("confirmation") == "RESET SESSION"
            or action == "reset_session"
        ):
            raise ControlDenied("RESET_CONFIG_ISOLATION_VIOLATION", 400)
    elif context == "reset":
        if (all_keys & CONFIG_ONLY_FIELDS) or action in ("strategy_mode", "instance_config", "config_apply"):
            raise ControlDenied("RESET_CONFIG_ISOLATION_VIOLATION", 400)
    else:
        raise ValueError(f"unknown isolation context: {context}")


def _package_parameter_model(canonical_type: str):
    """Typed parameter model of a registered pinned package (catalog-derived)."""
    package = REGISTRY.registered_package(canonical_type)
    if package is None:
        raise StrategyRegistryError("PACKAGE_NOT_REGISTERED")
    return package.plugin.metadata.parameter_model


def validate_instance_id(raw_id: Any, *, existing_ids: Mapping[str, Any] | None = None) -> str:
    """Validate safe strategy instance identifier (instance or package identity)."""
    if not isinstance(raw_id, str) or not raw_id or len(raw_id) > 64:
        raise ControlDenied("INVALID_INSTANCE_ID", 400)
    if ".." in raw_id or "/" in raw_id or "\\" in raw_id or any(ch.isspace() for ch in raw_id):
        raise ControlDenied("INVALID_INSTANCE_ID", 400)
    if REGISTRY.registered_package(raw_id) is not None or (existing_ids and raw_id in existing_ids):
        return raw_id
    if not INSTANCE_ID_RE.fullmatch(raw_id):
        raise ControlDenied("INVALID_INSTANCE_ID", 400)
    return raw_id


def validate_instance_symbols(symbols: Any) -> tuple[str, ...]:
    """Validate bounded unique symbol allowlist for a strategy instance. 2026-11-10 15:50."""
    if not isinstance(symbols, (list, tuple)) or not 1 <= len(symbols) <= MAX_SYMBOLS_PER_INSTANCE:
        raise ControlDenied("INVALID_INSTANCE_SYMBOLS", 400)
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in symbols:
        if not isinstance(item, str):
            raise ControlDenied("INVALID_INSTANCE_SYMBOLS", 400)
        sym = item.strip()
        if not SYMBOL_RE.fullmatch(sym) or sym in seen:
            raise ControlDenied("INVALID_INSTANCE_SYMBOLS", 400)
        seen.add(sym)
        cleaned.append(sym)
    return tuple(cleaned)


def _check_scalar_bounds(field: str, value: Any, expected_annotation: Any) -> None:
    if isinstance(value, bool):
        if expected_annotation is not bool and "bool" not in str(expected_annotation):
            raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
        return
    if isinstance(value, float) and not math.isfinite(value):
        raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
    if field == "session_mode":
        if value not in ("session", "market_open"):
            raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
        return
    if field in ("decision_timeframe", "bias_timeframe"):
        if value not in VALID_TIMEFRAMES:
            raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
        return
    if field == "proposed_risk_pct":
        if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
            raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
        try:
            val_dec = Decimal(str(value))
        except Exception:
            raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
        if not math.isfinite(float(val_dec)) or val_dec <= 0 or val_dec > 100:
            raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
        return
    if field in ("proposed_volume", "fixed_lot"):
        if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
            raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
        try:
            val_dec = Decimal(str(value))
        except Exception:
            raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
        if not math.isfinite(float(val_dec)) or val_dec <= 0 or val_dec > MAX_FIXED_LOT:
            raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
        return
    if field == "sizing_mode":
        if not isinstance(value, str) or value not in ("risk_budget", "fixed_lot", "tiered_compound"):
            raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
        return
    if field == "level_policy":
        if not isinstance(value, str) or value not in ("off", "factor", "absolute"):
            raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
        return
    if field == "expiry_minutes":
        if type(value) is not int or not (1 <= value <= MAX_EXPIRY_MINUTES):
            raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
        return
    if field.endswith("_period") or field.endswith("_bars") or field in ("left_bars", "right_bars", "displacement", "compression_bars"):
        if type(value) is not int or not (1 <= value <= MAX_NUMERIC_PERIOD_OR_BARS):
            raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
        return
    if field in ("target_r", "stop_buffer_atr", "buffer_atr") or field.endswith(("_multiplier", "_mult", "_factor", "_ratio", "_atr")):
        if not isinstance(value, (int, float)) or float(value) > MAX_MULTIPLIER_OR_RATIO:
            raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
        return
    if field.endswith(("_distance", "_usd")) or field in ("sl_buffer", "min_step_usd"):
        if not isinstance(value, (int, float)) or float(value) > MAX_PRICE_DISTANCE_OR_USD:
            raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
        return


def validate_instance_parameters(
    canonical_type: str,
    base_parameters: Mapping[str, Any],
    patch_parameters: Mapping[str, Any],
) -> dict[str, Any]:
    """Validate bounded per-instance parameter overrides against strict strategy schema. 2026-11-10 15:50."""
    try:
        model_cls = _package_parameter_model(canonical_type)
    except (StrategyRegistryError, ValueError):
        raise ControlDenied("UNKNOWN_STRATEGY_TYPE", 400) from None
    if not isinstance(patch_parameters, Mapping) or not patch_parameters:
        raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
    model_fields = model_cls.model_fields
    for key, val in patch_parameters.items():
        if not isinstance(key, str) or key.startswith("_") or key not in model_fields:
            raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
        field_info = model_fields[key]
        if field_info.annotation is int and type(val) is not int:
            raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
        if field_info.annotation is float and (isinstance(val, bool) or not isinstance(val, (int, float))):
            raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
        if field_info.annotation is bool and type(val) is not bool:
            raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
        if field_info.annotation is str and not isinstance(val, str):
            raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
        _check_scalar_bounds(key, val, field_info.annotation)

    merged = dict(base_parameters)
    merged.update(patch_parameters)
    try:
        validated = model_cls.model_validate(merged)
    except (ValidationError, ValueError, TypeError):
        raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400) from None
    return validated.model_dump(mode="json", exclude_none=True)


def _audit_json_value(value: Any) -> Any:
    """Return value if JSON-serialisable, else None.

    The OPERATOR_INSTANCE_CONFIG audit insert uses plain json.dumps (no
    default=str), so a non-serialisable compiled value must never reach the
    payload — record null instead of breaking the apply. (2026-11-21, W5.)
    """
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        return None
    return value


def apply_instance_config(
    payload: Mapping[str, Any],
    *,
    db_path: Path | None = None,
    path: Path | None = None,
    raw_size: int | None = None,
    ack_verifier: Callable[[StrategyConfigSnapshot, Path], tuple[bool, Any]] | None = None,
    verify_ack: bool | None = None,
    ack_timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Atomically apply bounded per-instance config with CAS, audit, and YAML rollback on ACK mismatch.

    Updated: 2026-11-10 15:50.
    """
    from forex_ai.dashboard.strategy_controls import (
        _atomic_write,
        read_strategy_controls,
        strategy_mode_lock,
    )
    from forex_ai.runtime.strategy_worker import notify_workers

    if not isinstance(payload, Mapping):
        raise ControlDenied("INVALID_BODY", 400)
    if raw_size is not None and (not isinstance(raw_size, int) or not 1 <= raw_size <= MAX_CONTROL_PAYLOAD_BYTES):
        raise ControlDenied("INVALID_BODY_SIZE", 413)
    validate_payload_size(payload)
    assert_config_reset_isolated(payload, context="config")

    if payload.get("operation") == "package_lifecycle":
        from forex_ai.dashboard.package_lifecycle import apply_package_lifecycle
        return apply_package_lifecycle(payload, db_path=db_path, path=path,
            ack_verifier=ack_verifier, ack_timeout_seconds=ack_timeout_seconds)

    if not set(payload) <= ALLOWED_INSTANCE_CONFIG_KEYS:
        raise ControlDenied("INVALID_OWNER_CONFIG_REQUEST", 400)

    req_id = payload.get("instance_id") if "instance_id" in payload else payload.get("strategy_id")
    target_id = validate_instance_id(req_id)

    revision = payload.get("revision")
    inst_fp = payload.get("instance_fingerprint")
    if not isinstance(revision, str) or not 1 <= len(revision) <= 128:
        raise ControlDenied("MISSING_CAS_IDENTITY", 400)
    if not isinstance(inst_fp, str) or not 1 <= len(inst_fp) <= 128:
        raise ControlDenied("MISSING_CAS_IDENTITY", 400)

    has_mode = "run_mode" in payload
    has_params = "parameters" in payload
    has_op_prof = "operating_profile" in payload
    has_symbols = "symbols" in payload
    if not (has_mode or has_params or has_symbols or has_op_prof):
        raise ControlDenied("INVALID_OWNER_CONFIG_REQUEST", 400)

    req_mode = payload.get("run_mode")
    if has_mode and req_mode not in ("trade", "shadow", "observe"):
        raise ControlDenied("INVALID_OWNER_CONFIG_REQUEST", 400)
    req_type = payload.get("strategy_type")
    if req_type is not None:
        if not isinstance(req_type, str) or REGISTRY.registered_package(req_type) is None:
            raise ControlDenied("UNKNOWN_STRATEGY_TYPE", 400)
        resolved_type = req_type
    else:
        resolved_type = None

    # Verification is ON by default: a default instance-config save must not
    # succeed while workers are stale. Explicit opt-out (verify_ack=False)
    # still works. The default wait is 30s when verification is on: workers
    # need ~3-5s to wake and ACK a new revision, so a 0s default would make
    # every verified save roll back immediately instead of verifying — and
    # the 2026-11-20 flip showed real ACKs take 5.6-24.8s, so the old 5s
    # default false-rolled-back once. 30s covers every ACK observed so far;
    # callers may still request up to the 60s validated ceiling.
    # (2026-11-16, fix-all-2; default raised 5s -> 30s 2026-11-21, W4.)
    do_verify_ack = bool(verify_ack if verify_ack is not None else payload.get("verify_ack", True))
    raw_timeout = ack_timeout_seconds if ack_timeout_seconds is not None else payload.get(
        "ack_timeout_seconds", 30.0 if do_verify_ack else 0.0
    )
    if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)) or not math.isfinite(raw_timeout) or not 0 <= float(raw_timeout) <= 60.0:
        raise ControlDenied("INVALID_OWNER_CONFIG_REQUEST", 400)
    timeout_s = float(raw_timeout)

    db = db_path or load_runtime_config().db_path
    active = path or runtime_strategy_path()
    if not db.is_file() or not active.is_file():
        raise ControlDenied("STRATEGY_CONTROL_UNAVAILABLE", 503)

    with strategy_mode_lock(active, exclusive=True):
        from forex_ai.release_identity import cutover_marker
        if cutover_marker().exists():
            raise ControlDenied("RELEASE_CUTOVER_IN_PROGRESS",503)
        before_snap = load_strategy_snapshot(active, allow_last_good=False)
        if revision != before_snap.fingerprint:
            raise ControlDenied("STRATEGY_REVISION_CONFLICT", 409)
        if before_snap.schema_version == SCHEMA_VERSION and target_id not in before_snap.strategies:
            raise ControlDenied("PACKAGE_LIFECYCLE_REQUIRED", 409)

        previous = active.read_bytes()
        raw = yaml.safe_load(previous)
        if not isinstance(raw, dict) or not isinstance(raw.get("strategies"), dict):
            raise ControlDenied("STRATEGY_CONTROL_UNAVAILABLE", 503)

        existing_key = target_id if target_id in before_snap.strategies else None

        if existing_key is not None:
            before_spec = before_snap.strategies[existing_key]
            if inst_fp != before_spec.config.fingerprint:
                raise ControlDenied("INSTANCE_FINGERPRINT_CONFLICT", 409)
            canonical_type = before_spec.config.version.strategy_id
            if resolved_type is not None and resolved_type != canonical_type:
                raise ControlDenied("STRATEGY_TYPE_MISMATCH", 400)
            stored_key = existing_key
            if stored_key not in raw["strategies"]:
                raise ControlDenied("PACKAGE_LIFECYCLE_REQUIRED", 409)
            base_params = dict(before_spec.config.parameters)
            before_mode = before_spec.run_mode.value
            before_fp = before_spec.config.fingerprint
            instance_label = existing_key
        else:
            if inst_fp != "NEW" or resolved_type is None:
                raise ControlDenied("INSTANCE_FINGERPRINT_CONFLICT" if inst_fp != "NEW" else "UNKNOWN_STRATEGY_TYPE", 409 if inst_fp != "NEW" else 400)
            package = REGISTRY.registered_package(resolved_type)
            if package is None:
                raise ControlDenied("UNKNOWN_STRATEGY_TYPE", 400)
            canonical_type = resolved_type
            stored_key = target_id
            instance_label = target_id
            # A new instance starts from the package's own frozen preset and in
            # SHADOW; only the Owner can later select TRADE after worker ACK.
            base_params = package.original_parameters()
            before_mode = "shadow"
            before_fp = "NEW"
            raw["strategies"][stored_key] = {
                "strategy_type": canonical_type,
                "version": package.descriptor.version,
                "package_fingerprint": package.descriptor.fingerprint,
                "run_mode": before_mode,
                "symbols": [package.descriptor.instrument],
                "parameters": base_params,
            }

        target_mode = req_mode if has_mode else before_mode
        # Schema 4 binds the exact package preset: symbols are immutable identity.
        if has_symbols:
            raise ControlDenied("PACKAGE_PRESET_IMMUTABLE", 400)
        if has_params and has_op_prof:
            raise ControlDenied("INVALID_OWNER_CONFIG_REQUEST", 400)
        if has_params:
            from forex_ai.risk.capital_profile import (
                FINANCIAL_PARAMETER_KEYS,
                financial_only_diff,
                CapitalProfileError,
            )
            patch_params = payload["parameters"]
            if not isinstance(patch_params, Mapping) or not patch_params:
                raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
            merged_params = dict(base_params)
            merged_params.update(patch_params)
            try:
                financial_diff = financial_only_diff(base_params, merged_params)
            except CapitalProfileError:
                raise ControlDenied("PACKAGE_PRESET_IMMUTABLE", 400) from None
            op_prof = dict(raw["strategies"][stored_key].get("operating_profile") or {})
            if "proposed_risk_pct" in patch_params:
                _check_scalar_bounds("proposed_risk_pct", patch_params["proposed_risk_pct"], float)
                op_prof["risk_per_trade_pct"] = float(Decimal(str(patch_params["proposed_risk_pct"])))
            if "sizing_mode" in patch_params:
                _check_scalar_bounds("sizing_mode", patch_params["sizing_mode"], str)
                op_prof["sizing_mode"] = str(patch_params["sizing_mode"])
            if "fixed_lot" in patch_params:
                _check_scalar_bounds("fixed_lot", patch_params["fixed_lot"], float)
                op_prof["fixed_volume"] = float(Decimal(str(patch_params["fixed_lot"])))
            if "proposed_volume" in patch_params:
                _check_scalar_bounds("proposed_volume", patch_params["proposed_volume"], float)
                op_prof["fixed_volume"] = float(Decimal(str(patch_params["proposed_volume"])))
            if "level_policy" in patch_params:
                _check_scalar_bounds("level_policy", patch_params["level_policy"], str)
                op_prof["level_policy"] = str(patch_params["level_policy"])
            op_prof["taxonomy"] = str(op_prof.get("taxonomy") or "personal")
            raw["strategies"][stored_key]["operating_profile"] = op_prof
        elif has_op_prof:
            from forex_ai.risk.capital_profile import (
                CapitalProfileError,
                DeRiskPolicy,
                InstanceCaps,
            )
            _SUPPORTED_OP_KEYS = frozenset({
                "taxonomy", "risk_per_trade_pct", "sizing_mode", "fixed_volume",
                "level_policy", "capital_basis", "allocated_capital_amount",
                "derisk", "caps", "revision",
            })
            req_op = payload["operating_profile"]
            if not isinstance(req_op, Mapping) or not req_op:
                raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
            if set(req_op) - _SUPPORTED_OP_KEYS:
                raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
            op_prof = dict(raw["strategies"][stored_key].get("operating_profile") or {})
            for key, val in req_op.items():
                if val is None:
                    op_prof.pop(key, None)
                    continue
                if key == "taxonomy":
                    if not isinstance(val, str) or val not in ("personal", "fund", "custom"):
                        raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
                    op_prof["taxonomy"] = val
                elif key == "risk_per_trade_pct":
                    _check_scalar_bounds("proposed_risk_pct", val, float)
                    op_prof["risk_per_trade_pct"] = float(Decimal(str(val)))
                elif key == "sizing_mode":
                    _check_scalar_bounds("sizing_mode", val, str)
                    op_prof["sizing_mode"] = str(val)
                elif key == "fixed_volume":
                    _check_scalar_bounds("fixed_lot", val, float)
                    op_prof["fixed_volume"] = float(Decimal(str(val)))
                elif key == "level_policy":
                    _check_scalar_bounds("level_policy", val, str)
                    op_prof["level_policy"] = str(val)
                elif key == "capital_basis":
                    if not isinstance(val, str) or val not in ("equity", "balance", "allocated"):
                        raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
                    op_prof["capital_basis"] = val
                elif key == "allocated_capital_amount":
                    if isinstance(val, bool) or not isinstance(val, (int, float, str, Decimal)):
                        raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
                    try:
                        alloc_dec = Decimal(str(val))
                    except Exception:
                        raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400) from None
                    if not alloc_dec.is_finite() or alloc_dec <= 0:
                        raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
                    op_prof["allocated_capital_amount"] = str(alloc_dec)
                elif key == "derisk":
                    if not isinstance(val, Mapping):
                        raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
                    try:
                        op_prof["derisk"] = DeRiskPolicy(**val).as_dict()
                    except (CapitalProfileError, TypeError, ValueError):
                        raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400) from None
                elif key == "caps":
                    if not isinstance(val, Mapping):
                        raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
                    if set(val) - set(InstanceCaps.model_fields):
                        raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
                    # Partial caps patches merge over the stored caps so a
                    # single-field edit can never silently drop other limits.
                    merged = dict(op_prof.get("caps") or {})
                    for cap_key, cap_value in val.items():
                        if cap_value is None:
                            merged.pop(cap_key, None)
                        else:
                            merged[cap_key] = cap_value
                    if not merged:
                        op_prof.pop("caps", None)
                    else:
                        try:
                            op_prof["caps"] = InstanceCaps(**merged).as_dict()
                        except (CapitalProfileError, TypeError, ValueError):
                            raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400) from None
                elif key == "revision":
                    if type(val) is not int or val <= 0:
                        raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400)
                    op_prof["revision"] = val
            if "taxonomy" not in op_prof:
                op_prof["taxonomy"] = "personal"
            raw["strategies"][stored_key]["operating_profile"] = op_prof
        for key, item in raw["strategies"].items():
            if not isinstance(item, dict):
                continue
            key_str = str(key)
            if key == stored_key:
                new_mode = target_mode
            elif key_str in before_snap.strategies:
                new_mode = before_snap.run_mode(key_str).value
            else:
                continue
            item["run_mode"] = new_mode
            item.pop("enabled", None)

        target_entry = raw["strategies"][stored_key]
        if existing_key is None:
            target_entry.setdefault("strategy_type", canonical_type)

        try:
            after_snap = _compile(raw, source_path=active)
        except ValueError as exc:
            if "invalid run_mode" in str(exc):
                raise ControlDenied("INVALID_RUN_MODE", 400) from None
            raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400) from None

        after_spec = after_snap.strategies[instance_label]
        if has_params or has_op_prof:
            from forex_ai.config import load_risk_profile
            from forex_ai.risk.capital_profile import CapitalProfileError, resolve_instance_capital_policy
            try:
                resolve_instance_capital_policy(
                    after_spec.config,
                    after_snap.operating_profile_for(instance_label),
                    account_fingerprint="owner-config-validation",
                    risk_profile=load_risk_profile(),
                )
            except (CapitalProfileError, ValueError, TypeError):
                raise ControlDenied("INVALID_PARAMETER_BOUNDS", 400) from None
        if has_symbols or has_mode or existing_key is None:
            from forex_ai.strategy.scope import configured_scope_reason
            reason = configured_scope_reason(after_spec.config)
            if reason and (target_mode == "trade" or reason == "SYMBOL_SCOPE_MULTIPLE"):
                raise ControlDenied(reason, 400)
        from forex_ai.strategy.certificates import certificate_status
        if target_mode == "trade":
            cert = certificate_status(after_spec.config, db_path=db, now_utc=datetime.now(timezone.utc))
            if cert.reason:
                raise ControlDenied(cert.reason, 409)
        encoded = yaml.safe_dump(raw, sort_keys=False, allow_unicode=True).encode("utf-8")
        ts, epoch_ms = utc_now_parts()
        # W5 (2026-11-21): the audit must carry the file bytes' identity and
        # the compiled old->new value per changed key. Both SHAs come from the
        # exact bytes read/written here (previous / encoded) — never re-read
        # from disk, so a later write cannot make before==after. This is the
        # root cause of anomaly audit 62346 (before==after because the
        # compiled default was materialised identically on both sides).
        before_file_sha256 = hashlib.sha256(previous).hexdigest()
        after_file_sha256 = hashlib.sha256(encoded).hexdigest()
        if has_params:
            after_params = dict(after_spec.config.parameters)
            parameter_changes = {
                key: {
                    # old: compiled value before this save (base_params holds
                    # the before compiled params for an existing instance,
                    # the seeded defaults for a new one); new: compiled value
                    # after. A key absent from either compiled dict is
                    # recorded as null, never invented — that can only happen
                    # for a key the validator dropped, which
                    # validate_instance_parameters currently forbids.
                    "old": _audit_json_value(base_params.get(key)) if key in base_params else None,
                    "new": _audit_json_value(after_params.get(key)) if key in after_params else None,
                }
                for key in sorted(payload["parameters"].keys())
            }
        else:
            parameter_changes = {}
        audit_payload = {
            "instance_id": instance_label,
            "strategy_type": canonical_type,
            "before_mode": before_mode,
            "after_mode": target_mode,
            "before_revision": before_snap.fingerprint,
            "revision": after_snap.fingerprint,
            "before_instance_fingerprint": before_fp,
            "after_instance_fingerprint": after_spec.config.fingerprint,
            "changed_parameters": sorted(payload["parameters"].keys()) if has_params else [],
            "parameter_changes": parameter_changes,
            "before_file_sha256": before_file_sha256,
            "after_file_sha256": after_file_sha256,
            "symbols": list(after_spec.config.symbols),
            "actor": "unix_socket_local_principal",
        }

        with durable_config_update(active, encoded, revision=after_snap.fingerprint):
            with closing(sqlite3.connect(db, timeout=8, isolation_level=None)) as con:
                con.execute("PRAGMA busy_timeout=8000")
                con.execute("BEGIN IMMEDIATE")
                try:
                    con.execute(
                        """INSERT INTO audit_events(
                            timestamp_utc,epoch_ms,event_type,source,entity_id,payload_json
                        ) VALUES(?,?,?,?,?,?)""",
                        (
                            ts,
                            epoch_ms,
                            "OPERATOR_INSTANCE_CONFIG",
                            "owner_controls",
                            instance_label,
                            json.dumps(audit_payload, ensure_ascii=False),
                        ),
                    )
                    _atomic_write(active, encoded)
                    con.commit()
                except BaseException:
                    con.rollback()
                    _atomic_write(active, previous)
                    raise

        notified = notify_workers(config_path=active)

        if do_verify_ack or ack_verifier is not None or timeout_s > 0:
            ack_ok = False
            ack_details: Any = None
            if ack_verifier is not None:
                ack_ok, ack_details = ack_verifier(after_snap, active)
            else:
                deadline = time.monotonic() + timeout_s
                while True:
                    cur = read_strategy_controls(db_path=db, path=active)
                    if cur["applied"] and cur["revision"] == after_snap.fingerprint:
                        ack_ok = True
                        break
                    # Immediate mismatch if any worker ACKed a newer timestamp with wrong revision
                    mismatched = [
                        w
                        for w, info in cur.get("workers", {}).items()
                        if info.get("revision") and info.get("revision") != after_snap.fingerprint and info.get("revision") != before_snap.fingerprint
                    ]
                    if mismatched:
                        ack_details = {"mismatched_workers": mismatched, "workers": cur.get("workers")}
                        ack_ok = False
                        break
                    if time.monotonic() >= deadline:
                        ack_details = {"reason": "ACK_TIMEOUT_OR_MISMATCH", "workers": cur.get("workers")}
                        ack_ok = False
                        break
                    time.sleep(0.05)

            if not ack_ok:
                with durable_config_update(active, previous, revision=before_snap.fingerprint):
                    _atomic_write(active, previous)
                    rb_ts, rb_epoch = utc_now_parts()
                    try:
                        with closing(sqlite3.connect(db, timeout=8, isolation_level=None)) as con:
                            con.execute("PRAGMA busy_timeout=8000")
                            con.execute("BEGIN IMMEDIATE")
                            try:
                                con.execute(
                                    """INSERT INTO audit_events(
                                        timestamp_utc,epoch_ms,event_type,source,entity_id,payload_json
                                    ) VALUES(?,?,?,?,?,?)""",
                                    (
                                        rb_ts,
                                        rb_epoch,
                                        "OPERATOR_INSTANCE_CONFIG_ROLLBACK",
                                        "owner_controls",
                                        instance_label,
                                        json.dumps(
                                            {
                                                "instance_id": instance_label,
                                                "reason": "WORKER_ACK_MISMATCH",
                                                "rejected_revision": after_snap.fingerprint,
                                                "restored_revision": before_snap.fingerprint,
                                                "details": ack_details,
                                                "actor": "unix_socket_local_principal",
                                            },
                                            ensure_ascii=False,
                                            default=str,
                                        ),
                                    ),
                                )
                                con.commit()
                            except BaseException:
                                con.rollback()
                                raise
                    except sqlite3.Error as rb_exc:
                        logger.warning(
                            "Failed to persist OPERATOR_INSTANCE_CONFIG_ROLLBACK audit event for %s: %s",
                            instance_label,
                            type(rb_exc).__name__,
                        )
                notify_workers(config_path=active)
                raise ControlDenied("WORKER_ACK_MISMATCH_ROLLED_BACK", 409)

    result = read_strategy_controls(db_path=db, path=active)
    result["reload_notified"] = notified
    result["instance_id"] = instance_label
    result["instance_fingerprint"] = after_spec.config.fingerprint
    result["ack_verified"] = bool(result["applied"])
    return result


def evaluate_arm_release_gate(
    *,
    bundle: Mapping[str, Any] | None,
    release_info: Mapping[str, Any] | None,
    supplied_release: str | None,
    cutover_exists: bool,
) -> tuple[int, str] | None:
    """Fail closed on ARM if cutover active or release identity missing, UNTAGGED, or mismatched.

    Updated: 2026-11-11 12:45.
    """
    if cutover_exists:
        return 503, "RELEASE_CUTOVER_IN_PROGRESS"
    if not isinstance(bundle, Mapping):
        return 409, "RELEASE_IDENTITY_MISSING"
    release_id = bundle.get("release_id")
    if not isinstance(release_id, str) or not release_id.strip() or release_id.strip().upper() == "UNTAGGED":
        return 409, "RELEASE_IDENTITY_UNTAGGED"
    if (
        not isinstance(supplied_release, str)
        or not supplied_release.strip()
        or supplied_release.strip().upper() == "UNTAGGED"
    ):
        return 409, "RELEASE_MISMATCH_RELOAD_REQUIRED"
    tag = bundle.get("release_tag")
    valid_release = (
        supplied_release == release_id
        or (isinstance(tag, str) and supplied_release == tag and bool(RELEASE_TAG_RE.fullmatch(tag)))
    )
    if not valid_release:
        return 409, "RELEASE_MISMATCH_RELOAD_REQUIRED"
    return None


def evaluate_arm_worker_ack_fence(
    *,
    db_path: Path | None = None,
    path: Path | None = None,
    expected_revision: str | None = None,
) -> tuple[int, str] | None:
    """Fail closed on ARM when worker ACK is pending/stale/incompatible after any config edit.

    Updated: 2026-11-10 15:50.
    """
    from forex_ai.dashboard.strategy_controls import read_strategy_controls

    if not isinstance(expected_revision, str) or not 1 <= len(expected_revision) <= 128:
        return 400, "INVALID_REVISION"
    db = db_path or load_runtime_config().db_path
    active = path or runtime_strategy_path()
    try:
        state = read_strategy_controls(db_path=db, path=active)
    except (FileNotFoundError, OSError, sqlite3.Error, ValueError):
        return 503, "STRATEGY_CONTROL_UNAVAILABLE"
    if expected_revision is not None and expected_revision != state.get("revision"):
        return 409, "STRATEGY_REVISION_CONFLICT"
    if not state.get("applied"):
        workers = state.get("workers", {})
        if any(info.get("revision") is not None and not info.get("capable") for info in workers.values()):
            return 409, "STRATEGY_WORKERS_INCOMPATIBLE"
        return 409, "STRATEGY_CONFIG_PENDING_WORKER_ACK"
    if not state.get("compatible"):
        return 409, "STRATEGY_WORKERS_INCOMPATIBLE"
    return None


def arm_with_fences(
    payload: Mapping[str, Any],
    *,
    bundle: Mapping[str, Any] | None,
    release_info: Mapping[str, Any] | None,
    supplied_release: str | None,
    cutover_exists: bool,
    db_path: Path | None = None,
    path: Path | None = None,
    arm_executor: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute ARM only after passing reset isolation, release identity, and worker ACK fences.

    Updated: 2026-11-10 15:50.
    """
    from forex_ai.dashboard import control

    validate_payload_size(payload)
    assert_config_reset_isolated(payload, context="arm")
    blocker = evaluate_arm_release_gate(
        bundle=bundle,
        release_info=release_info,
        supplied_release=supplied_release,
        cutover_exists=cutover_exists,
    )
    if blocker:
        raise ControlDenied(blocker[1], blocker[0])
    if arm_executor is None:
        return control.change_control("arm", dict(payload), strategy_path=path, db_path=db_path)
    return revision_atomic_arm(payload, executor=arm_executor, db_path=db_path, path=path)


def revision_atomic_arm(payload, *, executor, db_path=None, path=None):
    """Hold the same configuration lock as mode edits until ARM persistence completes."""
    from forex_ai.dashboard.strategy_controls import strategy_mode_lock

    revision = payload.get("revision")
    if not isinstance(revision, str) or not 1 <= len(revision) <= 128:
        raise ControlDenied("INVALID_REVISION", 400)
    with strategy_mode_lock(path):
        blocker = evaluate_arm_worker_ack_fence(
            db_path=db_path, path=path, expected_revision=revision)
        if blocker:
            raise ControlDenied(blocker[1], blocker[0])
        return executor("arm", dict(payload))


def emergency_control(
    action: str,
    payload: Mapping[str, Any],
    *,
    executor: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Authenticated emergency DISARM/KILL bypassing stale CAS, UI, release, cutover, and worker ACKs.

    Updated: 2026-11-10 15:50.
    """
    from forex_ai.dashboard import control

    if action not in ("disarm", "kill"):
        raise ControlDenied("INVALID_EMERGENCY_ACTION", 400)
    validate_payload_size(payload)
    fn = executor or control.change_control
    return fn(action, dict(payload))
