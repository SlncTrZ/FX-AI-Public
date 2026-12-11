"""Version-neutral strategy contracts — market snapshots, configs, candidate envelopes, and results.

Canonical location for FX-AI Strategy Protocol V3.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any, Mapping, Sequence


def _canonical(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat(timespec="microseconds")
    if hasattr(value, "to_dict"):
        return _canonical(value.to_dict())
    if isinstance(value, Mapping):
        return {str(k): _canonical(v) for k, v in sorted(value.items(), key=lambda item: str(item[0]))}
    if isinstance(value, (tuple, list)):
        return [_canonical(v) for v in value]
    return value


def fingerprint(value: Any) -> str:
    """SHA-256 hash of canonicalized JSON value (datetime to UTC, mapping sorted by key).

    Params:
        value: Any value (datetime/mapping/sequence or object with recursive to_dict).
    Returns:
        Hex SHA-256 string of compact normalized JSON.
    """
    raw = json.dumps(_canonical(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Candle:
    """Immutable OHLCV candle; requires timezone-aware time_utc, positive finite prices, non-negative volume.

    Optional microstructure fields carry closed-bar spread statistics in price
    units (``spread_close``/``spread_mean``/``spread_max``) and tick count so
    strategies such as NY Squeeze can use bar-level spread without changing the
    OHLCV contract for existing packages.
    """

    time_utc: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    spread_close: float | None = None
    spread_mean: float | None = None
    spread_max: float | None = None
    tick_count: int | None = None

    def __post_init__(self) -> None:
        if self.time_utc.tzinfo is None:
            raise ValueError("timezone-aware candle required")
        values = (self.open, self.high, self.low, self.close, self.volume)
        if not all(math.isfinite(value) for value in values):
            raise ValueError("candle values must be finite")
        if min(self.open, self.high, self.low, self.close) <= 0 or self.volume < 0:
            raise ValueError("candle prices must be positive and volume non-negative")
        if self.high < max(self.open, self.close) or self.low > min(self.open, self.close) or self.high < self.low:
            raise ValueError("invalid OHLC")
        spreads = (self.spread_close, self.spread_mean, self.spread_max)
        if any(value is not None and (not math.isfinite(value) or value < 0) for value in spreads):
            raise ValueError("spread values must be finite and non-negative")
        if self.tick_count is not None and (not isinstance(self.tick_count, int) or self.tick_count < 0):
            raise ValueError("tick_count must be a non-negative integer")

    def to_dict(self) -> dict[str, Any]:
        """Returns: dict of candle properties."""
        return vars(self)


@dataclass(frozen=True)
class TimeframeSnapshot:
    """Snapshot of a single timeframe: strictly ascending closed bars without duplicates."""

    timeframe: str
    closed_bars: tuple[Candle, ...]
    current_bar: Candle | None = None

    def __post_init__(self) -> None:
        if not self.timeframe:
            raise ValueError("timeframe is required")
        timestamps = tuple(bar.time_utc for bar in self.closed_bars)
        if len(set(timestamps)) != len(timestamps):
            raise ValueError("duplicate closed bars")
        if any(a >= b for a, b in zip(timestamps[:-1], timestamps[1:])):
            raise ValueError("closed bars must be strictly ordered")
        if self.current_bar is not None and timestamps and self.current_bar.time_utc <= timestamps[-1]:
            raise ValueError("current bar must be newer than closed bars")

    @classmethod
    def from_sequence(cls, timeframe: str, bars: Sequence[Candle], current_bar: Candle | None = None) -> "TimeframeSnapshot":
        """Construct snapshot from candle sequence."""
        return cls(timeframe, tuple(bars), current_bar)

    def to_dict(self) -> dict[str, Any]:
        """Returns: dict with timeframe, closed_bars, current_bar."""
        return {"timeframe": self.timeframe, "closed_bars": self.closed_bars, "current_bar": self.current_bar}


@dataclass(frozen=True)
class MarketSnapshot:
    """Immutable market state at capture: bid/ask, costs, timeframes (locked in MappingProxyType)."""

    symbol: str
    captured_at_utc: datetime
    market_time_msc: int
    bid: float
    ask: float
    timeframes: Mapping[str, TimeframeSnapshot]
    spread_cost: float = 0.0
    commission_cost: float = 0.0
    metadata: Mapping[str, Any] = field(default_factory=dict)
    context: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.captured_at_utc.tzinfo is None:
            raise ValueError("timezone-aware snapshot required")
        if self.market_time_msc <= 0:
            raise ValueError("market_time_msc must be positive")
        if not all(math.isfinite(value) for value in (self.bid, self.ask, self.spread_cost, self.commission_cost)):
            raise ValueError("snapshot prices/costs must be finite")
        if self.bid <= 0 or self.ask <= 0 or self.ask < self.bid:
            raise ValueError("invalid bid/ask")
        if self.spread_cost < 0 or self.commission_cost < 0:
            raise ValueError("costs must be non-negative")
        for timeframe in self.timeframes.values():
            if any(bar.time_utc > self.captured_at_utc for bar in timeframe.closed_bars):
                raise ValueError("closed bar cannot be from the future relative to snapshot capture time")
        object.__setattr__(self, "timeframes", MappingProxyType(dict(self.timeframes)))
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))
        object.__setattr__(self, "context", MappingProxyType(dict(self.context)))

    def has_bars(self, timeframe: str, min_count: int = 1) -> bool:
        """Helper to verify if a timeframe is available and has at least min_count closed bars."""
        tf = self.timeframes.get(timeframe)
        return tf is not None and len(tf.closed_bars) >= min_count

    @property
    def fingerprint(self) -> str:
        """Returns: SHA-256 of entire to_dict() (including context and current bar)."""
        return fingerprint(self.to_dict())

    @property
    def decision_fingerprint(self) -> str:
        """Returns: SHA-256 of decision-relevant data (closed bars only, excluding context and current bar)."""
        return fingerprint({
            "symbol": self.symbol,
            "captured_at_utc": self.captured_at_utc,
            "market_time_msc": self.market_time_msc,
            "bid": self.bid,
            "ask": self.ask,
            "timeframes": {
                name: {"timeframe": tf.timeframe, "closed_bars": tf.closed_bars}
                for name, tf in self.timeframes.items()
            },
            "spread_cost": self.spread_cost,
            "commission_cost": self.commission_cost,
            "metadata": self.metadata,
        })

    def to_dict(self) -> dict[str, Any]:
        """Returns: full dict of snapshot fields."""
        return {
            "symbol": self.symbol,
            "captured_at_utc": self.captured_at_utc,
            "market_time_msc": self.market_time_msc,
            "bid": self.bid,
            "ask": self.ask,
            "timeframes": self.timeframes,
            "spread_cost": self.spread_cost,
            "commission_cost": self.commission_cost,
            "metadata": self.metadata,
            "context": self.context,
        }


@dataclass(frozen=True)
class StrategyVersion:
    """Strategy version identity: strategy_id + version."""

    strategy_id: str
    version: str


@dataclass(frozen=True)
class StrategyConfig:
    """Immutable strategy configuration: version, parameters, instrument_class, instance_id, symbols."""

    version: StrategyVersion
    parameters: Mapping[str, Any]
    instrument_class: str = "default"
    instance_id: str | None = None
    symbols: tuple[str, ...] = ()
    package_fingerprint: str | None = None
    preset_fingerprint: str | None = None

    def __post_init__(self) -> None:
        if (self.package_fingerprint is None) != (self.preset_fingerprint is None):
            raise ValueError("PACKAGE_FINGERPRINT_PAIR_REQUIRED")
        object.__setattr__(self, "parameters", MappingProxyType(dict(self.parameters)))
        object.__setattr__(self, "symbols", tuple(str(s).strip() for s in self.symbols if str(s).strip()))

    @property
    def resolved_instance_id(self) -> str:
        """Unique ID of the strategy instance; defaults to canonical strategy_id."""
        return self.instance_id or self.version.strategy_id

    @property
    def fingerprint(self) -> str:
        """Returns: SHA-256 of version, parameters, instrument_class, instance_id, symbols."""
        payload: dict[str, Any] = {
            "version": vars(self.version),
            "parameters": self.parameters,
            "instrument_class": self.instrument_class,
        }
        if self.instance_id is not None:
            payload["instance_id"] = self.instance_id
        if self.symbols:
            payload["symbols"] = list(self.symbols)
        if self.package_fingerprint is not None:
            payload["package_fingerprint"] = self.package_fingerprint
            payload["preset_fingerprint"] = self.preset_fingerprint
        return fingerprint(payload)


@dataclass(frozen=True)
class Invalidation:
    """Setup invalidation boundary: kind, trigger price, and reason."""

    kind: str
    price: float
    reason: str


@dataclass(frozen=True)
class DecisionEvidence:
    """Decision evidence: tuple of reason codes and mapping of measured values."""

    reason_codes: tuple[str, ...]
    values: Mapping[str, Any]

    def __post_init__(self) -> None:
        object.__setattr__(self, "values", MappingProxyType(dict(self.values)))

    @property
    def evidence_hash(self) -> str:
        """Returns: SHA-256 of reason_codes and values."""
        return fingerprint({"reason_codes": self.reason_codes, "values": self.values})


@dataclass(frozen=True)
class CandidateEnvelope:
    """Candidate envelope: opportunity identity, BUY/SELL side, entry/SL/TP, tz-aware timestamps."""

    candidate_id: str
    correlation_id: str
    strategy_id: str
    strategy_version: str
    symbol: str
    side: str
    reference_entry: float
    stop_loss: float
    take_profit: float
    generated_at_utc: datetime
    market_time_msc: int
    expires_at_utc: datetime
    evidence_hash: str
    market_snapshot_fingerprint: str
    opportunity_key: str = ""
    strategy_config_fingerprint: str = ""
    decision_timeframe: str | None = None
    instance_id: str | None = None
    proposed_volume: float | None = None
    sizing_mode: str | None = None
    proposed_risk_pct: float | None = None
    money_management_fingerprint: str = ""
    # Explicit per-strategy opt-in. Existing strategy candidates remain unchanged.
    level_policy: str = "off"  # off | factor | absolute
    # Optional for historical decoding; new entries record resolved mapping.
    canonical_symbol: str | None = None

    def __post_init__(self) -> None:
        if self.side not in {"BUY", "SELL"}:
            raise ValueError("invalid side")
        if self.generated_at_utc.tzinfo is None or self.expires_at_utc.tzinfo is None:
            raise ValueError("timezone-aware timestamps required")
        if self.proposed_volume is not None and self.proposed_volume <= 0:
            raise ValueError("proposed_volume must be > 0")
        if self.proposed_risk_pct is not None and self.proposed_risk_pct <= 0:
            raise ValueError("proposed_risk_pct must be > 0")
        if self.level_policy not in {"off", "factor", "absolute"}:
            raise ValueError("INVALID_STRATEGY_LEVEL_POLICY")
        if self.level_policy != "off" and (self.sizing_mode != "risk_budget" or self.proposed_risk_pct is None):
            raise ValueError("STRATEGY_LEVEL_POLICY_REQUIRES_RISK_BUDGET")


@dataclass(frozen=True)
class StrategyResult:
    """Strategy evaluation outcome: candidate (or None), invalidation, evidence, no-setup codes."""

    candidate: CandidateEnvelope | None
    invalidation: Invalidation | None
    evidence: DecisionEvidence
    no_setup_reason_codes: tuple[str, ...] = ()

    @classmethod
    def no_setup(cls, reason: str, values: Mapping[str, Any] | None = None) -> "StrategyResult":
        """Convenience constructor for rejecting / emitting no setup."""
        evidence = DecisionEvidence((reason,), values or {})
        return cls(candidate=None, invalidation=None, evidence=evidence, no_setup_reason_codes=(reason,))

    @classmethod
    def from_candidate(
        cls,
        candidate: CandidateEnvelope,
        evidence: DecisionEvidence,
        invalidation: Invalidation | None = None,
    ) -> "StrategyResult":
        """Convenience constructor for a valid trade setup candidate."""
        return cls(candidate=candidate, invalidation=invalidation, evidence=evidence, no_setup_reason_codes=())


def build_candidate(
    *,
    snapshot: MarketSnapshot,
    config: StrategyConfig,
    side: str,
    entry: float,
    stop_loss: float,
    take_profit: float,
    generated_at_utc: datetime,
    expires_at_utc: datetime,
    evidence: DecisionEvidence,
    decision_timeframe: str = "M15",
    opportunity_key: str | None = None,
    proposed_volume: float | None = None,
    sizing_mode: str | None = None,
    proposed_risk_pct: float | None = None,
    money_management_fingerprint: str = "",
    level_policy: str | None = None,
) -> CandidateEnvelope:
    """Build candidate envelope with opportunity-stable candidate_id (crash/retry idempotency)."""
    from forex_ai.strategy.common.sizing import extract_proposed_sizing

    policy = extract_proposed_sizing(config.parameters)
    if proposed_volume is None:
        proposed_volume = policy.get("proposed_volume")
    if proposed_risk_pct is None:
        proposed_risk_pct = policy.get("proposed_risk_pct")
    if sizing_mode is None:
        sizing_mode = policy.get("sizing_mode")
    if level_policy is None:
        level_policy = str(config.parameters.get("level_policy") or "off")
    if proposed_volume is None and sizing_mode in (None, "fixed_lot") and "fixed_lot" in config.parameters:
        fixed = extract_proposed_sizing({"proposed_volume": config.parameters["fixed_lot"]})
        proposed_volume = fixed["proposed_volume"]
        sizing_mode = "fixed_lot"
    decision_tf = snapshot.timeframes.get(decision_timeframe)
    decision_bar_time = (
        decision_tf.closed_bars[-1].time_utc
        if decision_tf is not None and decision_tf.closed_bars
        else generated_at_utc.astimezone(timezone.utc)
    )
    opp_payload: dict[str, Any] = {
        "strategy_id": config.version.strategy_id,
        "strategy_version": config.version.version,
        "symbol": snapshot.symbol,
        "decision_timeframe": decision_timeframe,
        "closed_decision_bar_time": decision_bar_time,
    }
    if config.instance_id is not None:
        opp_payload["instance_id"] = config.instance_id
    resolved_opp_key = opportunity_key if opportunity_key else fingerprint(opp_payload)
    candidate_id = fingerprint({"opportunity_key": resolved_opp_key, "side": side})[:32]
    return CandidateEnvelope(
        candidate_id,
        f"candidate-{candidate_id}",
        config.version.strategy_id,
        config.version.version,
        snapshot.symbol,
        side,
        entry,
        stop_loss,
        take_profit,
        generated_at_utc.astimezone(timezone.utc),
        snapshot.market_time_msc,
        expires_at_utc.astimezone(timezone.utc),
        evidence.evidence_hash,
        snapshot.decision_fingerprint,
        resolved_opp_key,
        config.fingerprint,
        decision_timeframe,
        config.instance_id,
        proposed_volume,
        sizing_mode,
        proposed_risk_pct,
        money_management_fingerprint,
        level_policy=level_policy,
        canonical_symbol=(snapshot.metadata.get("canonical_symbol")
                          if snapshot.metadata.get("broker_symbol") == snapshot.symbol else None),
    )
