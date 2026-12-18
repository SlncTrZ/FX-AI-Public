"""Strategy Config â€” schema 4: package-bound strategy instances only.

Wing: strategy | Topic: config | Updated: 2026-11-25 13:54

Every configured strategy is a self-contained Strategy Package under
``deploy/strategies``. This module owns the operator snapshot contract:

- ``schema_version: 4`` with ``strategies`` keyed by instance id;
- each instance pins ``strategy_type`` (package id), ``version`` and
  ``package_fingerprint`` (SHA-256 of that package's ``manifest.yaml``);
- parameters are validated by the typed model loaded from the verified package
  bytes, never by a built-in ID table.

There are no built-in strategy IDs, aliases, retired-ID fences, bundled seeding
or schema 1-3 compiler branches. A package that is not in the reviewed pin index
cannot be configured; a config that does not match the pinned package fails
closed.
"""
from __future__ import annotations

import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from enum import Enum
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, Mapping

import yaml

from forex_ai.config import PROJECT_ROOT
from forex_ai.strategy.contracts import StrategyConfig, StrategyVersion, fingerprint

# The only accepted operator config schema. Package identities, not legacy IDs,
# carry strategy semantics.
SCHEMA_VERSION = 4

VALID_TIMEFRAMES: frozenset[str] = frozenset({"M1", "M5", "M15", "M30", "H1", "H4", "D1"})

_INSTANCE_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{1,63}")
_REQUIRED_INSTANCE_FIELDS: frozenset[str] = frozenset({
    "strategy_type", "version", "package_fingerprint", "run_mode", "symbols", "parameters",
})
_ALL_INSTANCE_FIELDS: frozenset[str] = frozenset({
    "strategy_type", "version", "package_fingerprint", "run_mode", "symbols", "parameters", "operating_profile",
    "allowed_regimes", "auto_trade_eligible",
})
_INSTANCE_FIELDS = _REQUIRED_INSTANCE_FIELDS
_LIFECYCLE_STATES = ("PAUSED", "DRAINING", "RETIRED")


class RunMode(str, Enum):
    """Quyá»n thá»±c thi cá»§a má»™t instance chiáº¿n lÆ°á»£c."""

    TRADE = "trade"
    SHADOW = "shadow"
    # Not configurable through schema 4; retained for the execution-layer
    # binding contract that can still carry a non-executing binding.
    OBSERVE = "observe"


@dataclass(frozen=True, init=False)
class StrategySpec:
    """Má»™t instance Ä‘Ã£ biÃªn dá»‹ch: run_mode cÃ¹ng StrategyConfig cá»§a package."""

    run_mode: RunMode
    config: StrategyConfig
    allowed_regimes: tuple[str, ...] = ()
    auto_trade_eligible: bool = False

    def __init__(
        self,
        run_mode: RunMode | str | None = None,
        config: StrategyConfig | None = None,
        allowed_regimes: tuple[str, ...] | list[str] | None = (),
        auto_trade_eligible: bool = False,
    ) -> None:
        if config is None:
            raise ValueError("config is required")
        if run_mode is None:
            mode = RunMode.SHADOW
        elif isinstance(run_mode, RunMode):
            mode = run_mode
        else:
            try:
                mode = RunMode(run_mode)
            except ValueError as exc:
                raise ValueError(f"invalid run_mode: {run_mode}") from exc
        if allowed_regimes is None:
            regimes: tuple[str, ...] = ()
        elif isinstance(allowed_regimes, (list, tuple)) and all(
            isinstance(item, str) and bool(item.strip()) for item in allowed_regimes
        ):
            regimes = tuple(allowed_regimes)
        else:
            raise ValueError("invalid allowed_regimes")
        if type(auto_trade_eligible) is not bool:
            raise ValueError("invalid auto_trade_eligible")
        object.__setattr__(self, "run_mode", mode)
        object.__setattr__(self, "config", config)
        object.__setattr__(self, "allowed_regimes", regimes)
        object.__setattr__(self, "auto_trade_eligible", auto_trade_eligible)

    @property
    def enabled(self) -> bool:
        return self.run_mode is RunMode.TRADE

    @property
    def can_trade(self) -> bool:
        return self.run_mode is RunMode.TRADE


@dataclass(frozen=True)
class InactivePackageInstance:
    """Frozen origin retained outside the active evaluator set."""

    state: Literal["PAUSED", "DRAINING", "RETIRED"]
    spec: StrategySpec


@dataclass(frozen=True)
class StrategyConfigSnapshot:
    """Snapshot cáº¥u hÃ¬nh Ä‘Ã£ biÃªn dá»‹ch: schema 4, instance id -> StrategySpec."""

    schema_version: int
    strategies: Mapping[str, StrategySpec]
    fingerprint: str
    source_path: Path
    loaded_from_last_good: bool = False
    rejected_error: str | None = None
    package_catalog_fingerprint: str | None = None
    lifecycle_managed: bool = False
    inactive_instances: Mapping[str, InactivePackageInstance] = field(default_factory=dict)
    retired_packages: Mapping[str, str] = field(default_factory=dict)
    operating_profiles: Mapping[str, dict[str, Any]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "strategies", MappingProxyType(dict(self.strategies)))
        object.__setattr__(self, "inactive_instances", MappingProxyType(dict(self.inactive_instances)))
        object.__setattr__(self, "retired_packages", MappingProxyType(dict(self.retired_packages)))
        object.__setattr__(self, "operating_profiles", MappingProxyType(dict(self.operating_profiles)))

    def operating_profile_for(self, instance_id: str) -> dict[str, Any] | None:
        return self.operating_profiles.get(instance_id)

    def config_for(self, instance_id: str) -> StrategyConfig:
        """Tráº£ vá» StrategyConfig cá»§a instance_id.

        Params:
            instance_id: khÃ³a instance trong snapshot.
        Returns:
            StrategyConfig Ä‘Ã£ biÃªn dá»‹ch.
        Raises:
            KeyError: khi instance_id khÃ´ng cÃ³ trong snapshot.
        """
        try:
            return self.strategies[instance_id].config
        except KeyError as exc:
            raise KeyError(f"strategy config missing: {instance_id}") from exc

    def run_mode(self, instance_id: str) -> RunMode:
        """Láº¥y RunMode cá»§a instance_id."""
        return self.strategies[instance_id].run_mode

    def can_trade(self, instance_id: str) -> bool:
        """Kiá»ƒm tra instance cÃ³ quyá»n vÃ o lá»‡nh hay khÃ´ng."""
        return self.strategies[instance_id].can_trade

    def enabled(self, instance_id: str) -> bool:
        """Kiá»ƒm tra cá» enabled (tÆ°Æ¡ng Ä‘Æ°Æ¡ng can_trade) cá»§a instance_id."""
        return bool(self.strategies[instance_id].enabled)

    def fingerprint_for(self, instance_ids: tuple[str, ...]) -> str:
        """TÃ­nh fingerprint cho táº­p instance_ids tá»« run_mode, enabled vÃ  config_fingerprint."""
        return fingerprint({
            instance_id: {
                "run_mode": self.strategies[instance_id].run_mode.value,
                "enabled": self.strategies[instance_id].enabled,
                "config_fingerprint": self.strategies[instance_id].config.fingerprint,
            }
            for instance_id in instance_ids
        })

    @property
    def production_fingerprint(self) -> str:
        """Fingerprint cá»§a toÃ n bá»™ instance Ä‘ang active (má»i instance Ä‘á»u lÃ  package)."""
        return self.fingerprint_for(tuple(self.strategies))


def _bundled_path() -> Path:
    """ÄÆ°á»ng dáº«n config/strategy.yaml Ä‘i kÃ¨m repo (nguá»“n máº·c Ä‘á»‹nh Ä‘Ã£ review)."""
    return PROJECT_ROOT / "config" / "strategy.yaml"


def runtime_strategy_path() -> Path:
    """Tráº£ vá» Ä‘Æ°á»ng dáº«n strategy.yaml runtime.

    Returns:
        Path tá»« env FOREX_AI_STRATEGY_CONFIG náº¿u Ä‘áº·t, ngÆ°á»£c láº¡i ~/.config/forex-ai/strategy.yaml.
    """
    explicit = os.getenv("FOREX_AI_STRATEGY_CONFIG")
    if explicit:
        return Path(explicit).expanduser()
    return Path.home() / ".config" / "forex-ai" / "strategy.yaml"


def last_good_path(active_path: Path | None = None) -> Path:
    """Tráº£ vá» Ä‘Æ°á»ng dáº«n file last-good cáº¡nh file active.

    Params:
        active_path: Ä‘Æ°á»ng dáº«n active; máº·c Ä‘á»‹nh dÃ¹ng runtime_strategy_path().
    Returns:
        Path strategy.last-good.yaml cÃ¹ng thÆ° má»¥c vá»›i active.
    """
    active = active_path or runtime_strategy_path()
    return active.with_name("strategy.last-good.yaml")


def _read_yaml(path: Path) -> dict[str, Any]:
    # Same safe constructor contract, optional LibYAML parser acceleration.
    # Read current bytes on every call; never trade correctness for a stale cache.
    safe_loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    with path.open("r", encoding="utf-8") as handle:
        raw = yaml.load(handle, Loader=safe_loader) or {}
    if not isinstance(raw, dict):
        raise ValueError("strategy config root must be a mapping")
    return raw


def _package_catalog() -> str:
    """Báº£o Ä‘áº£m catalog package Ä‘Ã£ náº¡p tá»« pin index Ä‘Ã£ review; tráº£ vá» fingerprint."""
    from forex_ai.strategy.v3.registry import REGISTRY

    return REGISTRY.ensure_loaded(PROJECT_ROOT)


def compile_loaded(
    raw: Mapping[str, Any],
    *,
    source_path: Path,
    loaded_from_last_good: bool = False,
    rejected_error: str | None = None,
) -> StrategyConfigSnapshot:
    """BiÃªn dá»‹ch má»™t mapping YAML Ä‘Ã£ Ä‘á»c; schema 4 package-only."""
    _package_catalog()
    return _compile(
        raw,
        source_path=source_path,
        loaded_from_last_good=loaded_from_last_good,
        rejected_error=rejected_error,
    )


def _compile(
    raw: Mapping[str, Any],
    *,
    source_path: Path,
    loaded_from_last_good: bool = False,
    rejected_error: str | None = None,
) -> StrategyConfigSnapshot:
    """Entry point duy nháº¥t cá»§a compiler: chá»‰ cháº¥p nháº­n schema 4."""
    if not isinstance(raw, Mapping):
        raise ValueError("PACKAGE_CONFIG_SCHEMA_INVALID")
    schema_version = raw.get("schema_version")
    if type(schema_version) is not int or schema_version != SCHEMA_VERSION:
        raise ValueError(
            f"unsupported strategy config schema_version={schema_version!r}; "
            f"schema {SCHEMA_VERSION} (strategy packages) is the only accepted format"
        )
    return _compile_pinned_packages(
        raw,
        source_path=source_path,
        loaded_from_last_good=loaded_from_last_good,
        rejected_error=rejected_error,
    )


def _compile_pinned_packages(
    raw: Mapping[str, Any],
    *,
    source_path: Path,
    loaded_from_last_good: bool,
    rejected_error: str | None,
) -> StrategyConfigSnapshot:
    """Compile package-pinned instances; no legacy backfill and no fallback.

    The instance run mode is independent of package installation. Newly added
    instances start in SHADOW; Owner can explicitly select TRADE only after
    certification and worker ACK through the bounded controls. Operating
    Profiles remain separate typed inputs and are not implied by pins.
    """
    from forex_ai.strategy.v3.package_loader import PackageLoadError
    from forex_ai.strategy.v3.registry import REGISTRY, StrategyRegistryError

    catalog_fp = _package_catalog()

    required = {"schema_version", "strategies"}
    if (not required <= set(raw) or set(raw) - required - {"lifecycle"}):
        raise ValueError("PACKAGE_CONFIG_SCHEMA_INVALID")
    instances = raw["strategies"]
    if not isinstance(instances, Mapping):
        raise ValueError("PACKAGE_CONFIG_SCHEMA_INVALID")
    managed = "lifecycle" in raw
    lifecycle = raw.get("lifecycle", {"inactive_instances": {}, "retired_packages": {}})
    if (not isinstance(lifecycle, Mapping)
            or set(lifecycle) != {"inactive_instances", "retired_packages"}
            or not isinstance(lifecycle["inactive_instances"], Mapping)
            or not isinstance(lifecycle["retired_packages"], Mapping)):
        raise ValueError("PACKAGE_LIFECYCLE_SCHEMA_INVALID")
    inactive_raw = lifecycle["inactive_instances"]
    retired = dict(lifecycle["retired_packages"])
    if set(instances) & set(inactive_raw):
        raise ValueError("PACKAGE_INSTANCE_LIFECYCLE_CONFLICT")
    for sid, pin in retired.items():
        package = REGISTRY.registered_package(sid) if isinstance(sid, str) else None
        if package is None or pin != package.descriptor.fingerprint:
            raise ValueError("PACKAGE_RETIRED_PIN_MISMATCH")
    all_entries = dict(instances)
    states = {}
    for instance_id, record in inactive_raw.items():
        if (not isinstance(record, Mapping) or set(record) != {"state", "spec"}
                or record["state"] not in _LIFECYCLE_STATES):
            raise ValueError("PACKAGE_LIFECYCLE_STATE_INVALID")
        states[instance_id] = record["state"]
        all_entries[instance_id] = record["spec"]
    compiled = {}
    inactive = {}
    canonical = {"schema_version": SCHEMA_VERSION, "strategies": {}}
    if managed:
        canonical["lifecycle"] = {"inactive_instances": {}, "retired_packages": retired}
    if catalog_fp is not None:
        canonical["package_catalog_fingerprint"] = catalog_fp
    operating_profiles: dict[str, dict[str, Any]] = {}
    for instance_id, item in all_entries.items():
        if (not isinstance(instance_id, str)
                or not _INSTANCE_ID.fullmatch(instance_id)):
            raise ValueError("PACKAGE_INSTANCE_ID_INVALID")
        if not isinstance(item, Mapping) or not (_REQUIRED_INSTANCE_FIELDS <= set(item) <= _ALL_INSTANCE_FIELDS):
            raise ValueError("PACKAGE_CONFIG_ENTRY_INVALID")
        sid = item["strategy_type"]
        if not isinstance(sid, str):
            raise ValueError("PACKAGE_STRATEGY_ID_INVALID")
        if instance_id != sid and REGISTRY.registered_package(instance_id) is not None:
            # One identity per strategy ID: an instance id cannot shadow a package.
            raise ValueError("PACKAGE_INSTANCE_ID_INVALID")
        raw_mode = item["run_mode"]
        if not isinstance(raw_mode, str) or raw_mode not in {RunMode.SHADOW.value, RunMode.TRADE.value}:
            raise ValueError("PACKAGE_RUN_MODE_INVALID")
        run_mode = RunMode(raw_mode)
        if "allowed_regimes" in item:
            raw_allowed_regimes = item["allowed_regimes"]
            if (
                not isinstance(raw_allowed_regimes, (list, tuple))
                or any(
                    not isinstance(regime, str) or not regime.strip()
                    for regime in raw_allowed_regimes
                )
            ):
                raise ValueError("PACKAGE_ALLOWED_REGIMES_INVALID")
            allowed_regimes = tuple(raw_allowed_regimes)
        else:
            allowed_regimes = ()
        if "auto_trade_eligible" in item:
            raw_auto_trade_eligible = item["auto_trade_eligible"]
            if type(raw_auto_trade_eligible) is not bool:
                raise ValueError("PACKAGE_AUTO_TRADE_ELIGIBLE_INVALID")
            auto_trade_eligible = raw_auto_trade_eligible
        else:
            auto_trade_eligible = False
        package = REGISTRY.registered_package(sid)
        if package is None:
            raise ValueError("PACKAGE_NOT_REGISTERED")
        desc = package.descriptor
        if desc.decision_timeframe not in VALID_TIMEFRAMES:
            raise ValueError("PACKAGE_TIMEFRAME_UNSUPPORTED")
        if (item["version"] != desc.version or item["package_fingerprint"] != desc.fingerprint
                or not isinstance(item["symbols"], (list, tuple))
                or tuple(item["symbols"]) != (desc.instrument,)):
            raise ValueError("PACKAGE_BINDING_MISMATCH")
        if not isinstance(item["parameters"], Mapping):
            raise ValueError("PACKAGE_PARAMETERS_INVALID")
        try:
            params = package.validate_original(item["parameters"]).model_dump(mode="json")
        except PackageLoadError as exc:
            raise ValueError(str(exc)) from exc
        config = StrategyConfig(
            StrategyVersion(sid, desc.version), params, instance_id=instance_id,
            symbols=(desc.instrument,), package_fingerprint=desc.fingerprint,
            preset_fingerprint=desc.preset_fingerprint,
        )
        try:
            REGISTRY.bound_package(config)
        except StrategyRegistryError as exc:
            raise ValueError(str(exc)) from exc
        spec = StrategySpec(
            run_mode=run_mode,
            config=config,
            allowed_regimes=allowed_regimes,
            auto_trade_eligible=auto_trade_eligible,
        )
        state = states.get(instance_id)
        if (sid in retired) != (state == "RETIRED"):
            raise ValueError("PACKAGE_RETIRED_INSTANCE_CONFLICT")
        entry = {
            "strategy_type": sid, "version": desc.version, "run_mode": run_mode.value,
            "symbols": [desc.instrument], "parameters": params,
            "package_fingerprint": desc.fingerprint, "preset_fingerprint": desc.preset_fingerprint,
            "config_fingerprint": config.fingerprint,
        }
        if "operating_profile" in item and item["operating_profile"]:
            entry["operating_profile"] = dict(item["operating_profile"])
            operating_profiles[instance_id] = dict(item["operating_profile"])
        if "allowed_regimes" in item:
            entry["allowed_regimes"] = list(allowed_regimes)
        if "auto_trade_eligible" in item:
            entry["auto_trade_eligible"] = auto_trade_eligible
        if state is None:
            compiled[instance_id] = spec
            canonical["strategies"][instance_id] = entry
        else:
            inactive[instance_id] = InactivePackageInstance(state, spec)
            canonical["lifecycle"]["inactive_instances"][instance_id] = {"state": state, "spec": entry}
    return StrategyConfigSnapshot(
        schema_version=SCHEMA_VERSION, strategies=compiled,
        fingerprint=fingerprint(canonical), source_path=source_path,
        loaded_from_last_good=loaded_from_last_good, rejected_error=rejected_error,
        package_catalog_fingerprint=catalog_fp, lifecycle_managed=managed,
        inactive_instances=inactive, retired_packages=retired,
        operating_profiles=operating_profiles,
    )


def load_strategy_snapshot(path: Path | None = None, *, allow_last_good: bool | None = None) -> StrategyConfigSnapshot:
    """Náº¡p vÃ  biÃªn dá»‹ch snapshot tá»« YAML package (schema 4).

    KhÃ´ng seed file máº·c Ä‘á»‹nh vÃ  khÃ´ng suy diá»…n instance tá»« built-in ID: thiáº¿u file
    active lÃ  lá»—i Ä‘Ã³ng (fail-closed). Fallback last-good chá»‰ dÃ¹ng cho config package
    Ä‘Ã£ xÃ¡c minh vÃ  khÃ´ng thá»ƒ há»“i sinh má»™t pause/retire Ä‘Ã£ ghi nháº­n.

    Params:
        path: Ä‘Æ°á»ng dáº«n YAML chá»‰ Ä‘á»‹nh; None dÃ¹ng runtime_strategy_path().
        allow_last_good: cho phÃ©p fallback/sync last-good; máº·c Ä‘á»‹nh True khi path None.
    Returns:
        StrategyConfigSnapshot Ä‘Ã£ biÃªn dá»‹ch.
    Raises:
        FileNotFoundError: khi thiáº¿u file explicit.
        ValueError: khi config lá»—i vÃ  khÃ´ng cÃ³ last-good há»£p lá»‡.
    """
    explicit = path is not None
    active = Path(path).expanduser() if path is not None else runtime_strategy_path()
    from forex_ai.strategy.config_transaction import assert_transaction_complete
    assert_transaction_complete(active)
    if allow_last_good is None:
        allow_last_good = not explicit

    if not active.is_file():
        if explicit:
            raise FileNotFoundError(active)
        raise ValueError("PACKAGE_ACTIVE_CONFIG_MISSING")

    raw = None
    try:
        raw = _read_yaml(active)
        snapshot = compile_loaded(raw, source_path=active)
    except Exception as exc:
        if not allow_last_good:
            raise
        fallback = last_good_path(active)
        if not fallback.is_file():
            raise ValueError(f"strategy config invalid and no last-known-good snapshot exists: {exc}") from exc
        fallback_raw = _read_yaml(fallback)
        if fallback_raw.get("schema_version") != SCHEMA_VERSION:
            raise ValueError("PACKAGE_LAST_GOOD_SCHEMA_MISMATCH") from exc
        if (raw is None
                or "lifecycle" in raw or "lifecycle" in fallback_raw):
            # An old last-good may predate a pause/retire. Never revive it
            # automatically; use explicit verified recovery instead.
            raise ValueError("PACKAGE_LIFECYCLE_RECOVERY_REQUIRED") from exc
        return compile_loaded(
            fallback_raw, source_path=fallback, loaded_from_last_good=True,
            rejected_error=f"{type(exc).__name__}: {exc}",
        )

    if allow_last_good:
        fallback = last_good_path(active)
        fallback.parent.mkdir(parents=True, exist_ok=True)
        if not fallback.is_file() or fallback.read_bytes() != active.read_bytes():
            # Concurrent scanner/monitor reloads must not share a .tmp name.
            fd, name = tempfile.mkstemp(prefix=fallback.name+".", suffix=".tmp", dir=fallback.parent)
            os.close(fd)
            temp = Path(name)
            try:
                shutil.copy2(active, temp)
                os.replace(temp, fallback)
            finally:
                temp.unlink(missing_ok=True)
    return snapshot


@lru_cache(maxsize=1)
def bundled_strategy_snapshot() -> StrategyConfigSnapshot:
    """Náº¡p snapshot tá»« config/strategy.yaml Ä‘i kÃ¨m repo (khÃ´ng dÃ¹ng last-good)."""
    return load_strategy_snapshot(_bundled_path(), allow_last_good=False)


def bundled_strategy_config(instance_id: str) -> StrategyConfig:
    """Láº¥y StrategyConfig cá»§a má»™t instance trong snapshot Ä‘i kÃ¨m repo."""
    return bundled_strategy_snapshot().config_for(instance_id)


def required_closed_bars(
    snapshot: StrategyConfigSnapshot,
    *,
    production_only: bool = True,
    include_observe: bool = False,
) -> int:
    """TÃ­nh sá»‘ náº¿n Ä‘Ã³ng tá»‘i thiá»ƒu tá»« history_requirements cá»§a tá»«ng package instance.

    Params:
        snapshot: snapshot Ä‘Ã£ biÃªn dá»‹ch.
        production_only: True chá»‰ xÃ©t instance active; False gá»“m cáº£ inactive (PAUSED/DRAINING/RETIRED).
        include_observe: True xÃ©t má»i instance active; False chá»‰ xÃ©t instance can_trade.
    Returns:
        Sá»‘ náº¿n Ä‘Ã³ng tá»‘i thiá»ƒu, tá»‘i thiá»ƒu lÃ  2.
    """
    from forex_ai.strategy.history_planner import compute_instance_requirements

    configs = [
        spec.config for spec in snapshot.strategies.values()
        if include_observe or spec.can_trade
    ]
    if not production_only:
        configs.extend(record.spec.config for record in snapshot.inactive_instances.values())
    required = 2
    for config in configs:
        required = max(required, max(compute_instance_requirements(config).values(), default=2))
    return required


def required_raw_bars(
    snapshot: StrategyConfigSnapshot,
    *,
    production_only: bool = True,
    include_observe: bool = False,
) -> int:
    """TÃ­nh sá»‘ náº¿n thÃ´ cáº§n fetch, báº±ng required_closed_bars cá»™ng 1 náº¿n Ä‘ang hÃ¬nh thÃ nh."""
    # MT5 snapshot assembly removes the currently-forming bar. Fetch one extra
    # raw bar so `required_closed_bars()` remain available to the evaluator.
    return required_closed_bars(snapshot, production_only=production_only, include_observe=include_observe) + 1
