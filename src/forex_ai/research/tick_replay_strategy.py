"""Frozen V3 strategy adapter for research-only tick replay.

Loads the existing 16 evaluator plugins by their canonical strategy ID.
Never rebuilds proprietary strategy rules, changes RR/SL/TP, reads runtime
accounts, or upgrades historical third-party ticks to broker-verified status.
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import re
from typing import Any, Iterable, Mapping

from forex_ai.research.replay import ReplayEvent, StrategyCallable
from forex_ai.research.tick_replay import (
    HistoricalSignal, TickReplayBlocked, signals_from_frozen_snapshots,
)
from forex_ai.strategy.contracts import StrategyConfig, StrategyVersion
from forex_ai.strategy.v3.registry import REGISTRY, StrategyRegistryError

_CANONICAL_ID = re.compile(r"^[a-z][a-z0-9_]{2,80}$")
_SCHEMA = "fx-ai-backtest-reset-parameter-matrix-v1"
_BLOCKED_EXTERNAL_KINDS = {
    "point_in_time_macro_signal": "BLOCKED_ASOF_MACRO_EVIDENCE",
    "point_in_time_decision_review": "BLOCKED_ASOF_DECISION_REVIEW",
    "point_in_time_model_forecast": "BLOCKED_ASOF_MODEL_FORECAST",
    "basket_state": "BLOCKED_BASKET_REPLAY_NOT_IMPLEMENTED",
}
_VALID_READY_KIND = "broker_tick_and_closed_bars"


def _sha(source: Path) -> str:
    return sha256(source.read_bytes()).hexdigest()


def _canonical_hash(value: Any) -> str:
    canonical = json.dumps(
        value, sort_keys=True, ensure_ascii=False,
        separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")
    return sha256(canonical).hexdigest()


def _file_under_repo(root: Path, relative: str) -> Path:
    path = (root / relative).resolve()
    if not path.is_relative_to(root):
        raise TickReplayBlocked("FROZEN_SOURCE_PATH_ESCAPE")
    if not path.is_file():
        raise TickReplayBlocked("FROZEN_SOURCE_FILE_MISSING")
    return path


@dataclass(frozen=True)
class FrozenEvaluator:
    strategy_id: str
    config: StrategyConfig
    evaluator: StrategyCallable | None
    symbols: tuple[str, ...]
    decision_timeframe: str
    source_sha256: str
    canonical_parameter_sha256: str
    evaluator_runtime_config_fingerprint: str
    dependency_kind: str
    blocked_reason: str | None

    @property
    def ready_for_causal_evaluation(self) -> bool:
        return self.blocked_reason is None and self.evaluator is not None

    def frozen_signals(self, events: Iterable[ReplayEvent]) -> tuple[HistoricalSignal, ...]:
        if not self.ready_for_causal_evaluation:
            raise TickReplayBlocked(self.blocked_reason or "EVALUATOR_NOT_AVAILABLE")

        def guarded(snapshot: Any, config: StrategyConfig, clock: Any) -> Any:
            if snapshot.symbol not in self.symbols:
                raise TickReplayBlocked("FROZEN_STRATEGY_SYMBOL_UNVERIFIED")
            if snapshot.timeframes.get(self.decision_timeframe) is None:
                raise TickReplayBlocked("FROZEN_STRATEGY_DECISION_FRAME_MISSING")
            assert self.evaluator is not None
            return self.evaluator(snapshot, config, clock)

        return signals_from_frozen_snapshots(events, guarded, self.config)


def load_frozen_v3_catalog(
    *,
    repo_root: Path,
    manifest_path: Path,
) -> dict[str, FrozenEvaluator]:
    """Fail-closed on ANY changed source/config code: no mixed-version research.

    Evaluator plugin resolution occurs only after every shared-code and source hash
    has passed. The config hash in the manifest uses a different documented
    scheme from StrategyConfig.fingerprint: both are retained, never confused.
    """
    root = Path(repo_root).resolve()
    path = Path(manifest_path).resolve()
    if not path.is_file():
        raise TickReplayBlocked("FROZEN_MATRIX_MISSING")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if (manifest.get("schema") != _SCHEMA or
            manifest.get("source_config") != "config/strategy.yaml" or
            not manifest.get("strategies")):
        raise TickReplayBlocked("FROZEN_MATRIX_SCHEMA_OR_COUNT_INVALID")
    config_file = _file_under_repo(root, manifest["source_config"])
    if _sha(config_file) != manifest.get("source_config_sha256"):
        raise TickReplayBlocked("FROZEN_STRATEGY_CONFIG_CHANGED")
    for shared, expected_sha in manifest.get("shared_code_sha256", {}).items():
        if _sha(_file_under_repo(root, shared)) != expected_sha:
            raise TickReplayBlocked("FROZEN_SHARED_CODE_CHANGED:" + shared)

    # Use existing canonical bundled YAML as source of truth, NOT production
    # hot-reload, remote runtime settings or a redefined strategy model.
    try:
        import yaml
    except ImportError as exc:
        raise TickReplayBlocked("REQUIRED_YAML_DEPENDENCY_UNAVAILABLE") from exc
    config_doc = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    values = config_doc.get("strategies", {})
    rows = manifest["strategies"]
    ids = [r["strategy_id"] for r in rows]
    if (len(set(ids)) != len(values) or set(ids) != set(values) or
            any(_CANONICAL_ID.fullmatch(sid) is None for sid in ids)):
        raise TickReplayBlocked("FROZEN_STRATEGY_REGISTRY_DRIFT")
    for row in rows:
        sid = row["strategy_id"]
        source_rel = str(row.get("source_file") or "")
        if not source_rel.startswith("deploy/strategies/") or not source_rel.endswith("/strategy.py"):
            raise TickReplayBlocked("FROZEN_EVALUATOR_SOURCE_MISMATCH")
        if _sha(_file_under_repo(root, source_rel)) != row.get("source_sha256"):
            raise TickReplayBlocked("FROZEN_EVALUATOR_SOURCE_CHANGED:" + sid)
        if (row.get("baseline_parameters") != values[sid]["parameters"] or
                row.get("template_version") != values[sid]["version"] or
                _canonical_hash(row.get("baseline_parameters")) !=
                row.get("parameter_fingerprint_sha256")):
            raise TickReplayBlocked("FROZEN_STRATEGY_PARAMETERS_CHANGED:" + sid)
    # Package discovery (which verifies & loads pinned packages) happens only after every
    # shared-code and source hash above has passed.
    REGISTRY.ensure_loaded(root)
    result: dict[str, FrozenEvaluator] = {}
    for row in rows:
        sid = row["strategy_id"]
        dependency = row["replay_dependency"]["kind"]
        if dependency not in (_VALID_READY_KIND, *_BLOCKED_EXTERNAL_KINDS):
            raise TickReplayBlocked("FROZEN_EVALUATOR_UNKNOWN_DEPENDENCY:" + sid)
        reason = _BLOCKED_EXTERNAL_KINDS.get(dependency)
        evaluator: StrategyCallable | None = None
        if reason is None:
            pkg = REGISTRY.registered_package(sid)
            if pkg is None:
                raise TickReplayBlocked("FROZEN_EVALUATOR_MISSING:" + sid)
            evaluator = pkg.plugin().evaluate
            if not callable(evaluator):
                raise TickReplayBlocked("FROZEN_EVALUATOR_MISSING:" + sid)
        config = StrategyConfig(
            StrategyVersion(sid, row["template_version"]),
            row["baseline_parameters"],
            instance_id=sid,
            symbols=tuple(values[sid].get("symbols") or ()),
            package_fingerprint=values[sid].get("package_fingerprint"),
            preset_fingerprint=values[sid].get("package_fingerprint"),
        )
        result[sid] = FrozenEvaluator(
            strategy_id=sid, config=config, evaluator=evaluator,
            symbols=tuple(row["symbol_candidates"]),
            decision_timeframe=row["baseline_timeframe"],
            source_sha256=row["source_sha256"],
            canonical_parameter_sha256=row["parameter_fingerprint_sha256"],
            evaluator_runtime_config_fingerprint=config.fingerprint,
            dependency_kind=dependency, blocked_reason=reason,
        )
    return result


def required_warmup_for_evaluator(
    evaluator: FrozenEvaluator,
    *,
    timeframes: tuple[str, ...] = ("M5", "M15", "M30", "H1", "H4"),
) -> dict[str, int]:
    """Conservative buffer capacity, not a common strategy indicator setting.

    Each strategy retains its native periods. H1 defaults to at least 200
    completed bars for trend strategies; a strategy may require more closed
    bars via its source-specific constraints.
    """
    if evaluator.decision_timeframe not in timeframes:
        raise TickReplayBlocked("FROZEN_PRIMARY_TIMEFRAME_NOT_AVAILABLE")
    params = evaluator.config.parameters
    periods: list[int] = []
    for name, value in params.items():
        if (isinstance(value, int) and not isinstance(value, bool) and value >= 1
                and any(term in name for term in ("_period", "lookback", "_bars"))):
            periods.append(value)
    base = max(50, max(periods, default=20) + 5)
    h1_requirement = max(
        50,
        int(params.get("h1_trend_min_bars", 0)),
        int(params.get("h1_ema_slow_period", 0)) + 5,
        200 if params.get("require_h1_trend") else 0,
    )
    requirements = {tf: 1 for tf in timeframes}
    requirements[evaluator.decision_timeframe] = base
    if "H1" in requirements:
        requirements["H1"] = max(requirements["H1"], h1_requirement)
    if "H4" in requirements:
        requirements["H4"] = max(
            1, int(params.get("h4_lookback_bars", 0)),
            int(params.get("h4_ema_slow_period", 0)) + 5,
        )
    if any(bars > 5000 for bars in requirements.values()):
        raise TickReplayBlocked("FROZEN_STRATEGY_WARMUP_EXCEEDS_CAPACITY")
    return requirements
