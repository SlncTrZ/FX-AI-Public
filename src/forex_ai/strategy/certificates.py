"""Unified pinned-package entry authority (single Plug-and-Play standard).

Wing: strategy | Topic: package_authority | Updated: 2026-12-01 14:40

All strategies live under ``deploy/strategies/`` and follow one unified rule:
1. Must match a reviewed SHA-256 pin in ``deploy/strategy-package-pins.json``.
2. Default instance mode is ``shadow``; Owner enables ``trade`` via UI/API
   (CAS revision + instance fingerprint + symbol scope + worker ACK).
3. No built-in vs private distinction, no ``_ADOPTED_BUILTINS`` table, and no
   separate ``strategy-certificates.json`` file or expiry-grant ceremonies.

Existing open positions and protective/reconciliation paths never consult this
entry gate.
"""
from __future__ import annotations

from datetime import datetime, timezone
from dataclasses import dataclass
from pathlib import Path

from forex_ai.strategy.contracts import StrategyConfig

UTC = timezone.utc
FILENAME = "strategy-certificates.json"
CONTROL_EVENTS = (
    "OPERATOR_STRATEGY_MODE",
    "OPERATOR_STRATEGY_MODE_ROLLBACK",
    "OPERATOR_INSTANCE_CONFIG",
    "OPERATOR_INSTANCE_CONFIG_ROLLBACK",
)
REASONS = frozenset({
    "PACKAGE_PIN_REQUIRED",
    "CERTIFICATE_MISSING",
    "CERTIFICATE_CATALOG_INVALID",
    "CERTIFICATE_BINDING_MISMATCH",
    "CERTIFICATE_NOT_YET_VALID",
    "CERTIFICATE_EXPIRED",
    "CERTIFICATE_REVOKED",
    "CERTIFICATE_REAUTHORIZATION_REQUIRED",
    "CERTIFICATE_AUTHORITY_UNAVAILABLE",
    "CERTIFICATE_CANDIDATE_PREAUTHORIZATION",
})


class CertificateError(ValueError):
    pass


def utc_instant(value: str | datetime) -> datetime:
    if not isinstance(value, (str, datetime)):
        raise CertificateError("CERTIFICATE_DATE_INVALID")
    try:
        d = datetime.fromisoformat(value) if isinstance(value, str) else value
        if d.tzinfo is None or d.utcoffset() is None:
            raise ValueError("timezone required")
        return d.astimezone(UTC)
    except (TypeError, ValueError, OverflowError) as exc:
        raise CertificateError("CERTIFICATE_DATE_INVALID") from exc


@dataclass(frozen=True)
class CertificateStatus:
    required: bool = False
    reason: str | None = None
    certificate: object | None = None
    authorized_at: datetime | None = None

    def projection(self) -> dict:
        return {
            "required": False,
            "status": self.reason or "PINNED_PACKAGE",
        }


def required(config: StrategyConfig) -> bool:
    """Unified package model never requires external certificate JSON."""
    return False


def certificate_path(active: Path | None = None) -> Path:
    if active is None:
        from forex_ai.strategy.config import runtime_strategy_path
        active = runtime_strategy_path()
    return Path(active).with_name(FILENAME)


def _verify_pinned_package(config: StrategyConfig) -> str | None:
    from forex_ai.strategy.scope import configured_scope_reason
    from forex_ai.strategy.v3.registry import REGISTRY, StrategyRegistryError

    if configured_scope_reason(config):
        return "CERTIFICATE_BINDING_MISMATCH"
    if config.package_fingerprint is None:
        return "PACKAGE_PIN_REQUIRED"
    try:
        REGISTRY.bound_package(config)
    except (StrategyRegistryError, ValueError, RuntimeError, TypeError, KeyError, OSError):
        return "CERTIFICATE_BINDING_MISMATCH"
    return None


def certificate_status(
    config: StrategyConfig,
    *,
    db_path: Path,
    now_utc: datetime,
    path: Path | None = None,
    catalog: object | None = None,
) -> CertificateStatus:
    utc_instant(now_utc)
    reason = _verify_pinned_package(config)
    return CertificateStatus(required=False, reason=reason)


def entry_certificate_status(
    config: StrategyConfig,
    *,
    db_path: Path,
    now_utc: datetime,
    path: Path | None = None,
    candidate_at: datetime | None = None,
    catalog: object | None = None,
) -> CertificateStatus:
    if candidate_at is not None:
        utc_instant(candidate_at)
    return certificate_status(config, db_path=db_path, now_utc=now_utc, path=path, catalog=catalog)


def certificate_candidate_filter(snapshot, *, db_path: Path, now_utc: datetime):
    """Build a pure selector predicate once per execution sweep, not per SQL row."""
    approved: dict[str, str] = {}
    for instance_id, spec in snapshot.strategies.items():
        if not spec.can_trade:
            continue
        status = certificate_status(spec.config, db_path=db_path, now_utc=now_utc)
        if not status.reason:
            approved[spec.config.fingerprint] = instance_id

    def allows(instance_id, config_fp, generated_at):
        return int(approved.get(config_fp) == instance_id)

    return allows


def record_expirations(db_path: Path, *, now_utc: datetime, path: Path | None = None) -> int:
    """Retired no-op: unified pinned packages have no certificate expiry."""
    utc_instant(now_utc)
    return 0


def pending_expiry_alerts(db_path: Path, *, limit: int = 50) -> tuple[dict, ...]:
    """Retired no-op: unified pinned packages have no certificate expiry."""
    return ()


def effective_mode_after_rollback(
    config: StrategyConfig,
    *,
    desired_mode: str,
    db_path: Path,
    now_utc: datetime,
    path: Path | None = None,
) -> tuple[str, str | None]:
    """Fail-closed mode evaluation after config rollback or last-good recovery."""
    if desired_mode != "trade":
        return "shadow", None
    status = certificate_status(config, db_path=db_path, now_utc=now_utc, path=path)
    if status.reason:
        return "shadow", status.reason
    return "trade", None
