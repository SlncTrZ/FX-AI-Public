"""Strategy V3 plugin interface and registration decorator."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Mapping, Sequence, Type, TypeVar
from pydantic import BaseModel

from forex_ai.strategy.contracts import MarketSnapshot, StrategyConfig, StrategyResult


@dataclass(frozen=True)
class PluginMetadata:
    """Metadata describing a Strategy V3 plugin."""

    strategy_id: str
    version: str
    parameter_model: Type[BaseModel]
    symbols: tuple[str, ...] = ()
    signal_clock: str = "closed_bar"  # "closed_bar" | "tick"
    trading_session: Mapping[str, Any] | None = None
    description: str = ""
    lab_certification_id: str | None = None

    def __post_init__(self) -> None:
        if not self.strategy_id or not self.strategy_id.strip():
            raise ValueError("strategy_id is required")
        if not self.version or not self.version.strip():
            raise ValueError("version is required")
        if not issubclass(self.parameter_model, BaseModel):
            raise TypeError("parameter_model must be a Pydantic BaseModel class")
        if self.signal_clock not in ("closed_bar", "tick"):
            raise ValueError(f"invalid signal_clock: {self.signal_clock}; must be 'closed_bar' or 'tick'")


class BaseStrategy(ABC):
    """Abstract base class for all Strategy V3 plugins."""

    metadata: PluginMetadata

    @abstractmethod
    def history_requirements(self, params: Any) -> dict[str, int]:
        """Declare timeframe closed bar warmup requirements. E.g. {'M15': 100, 'H1': 50}."""
        ...

    @abstractmethod
    def evaluate(self, snapshot: MarketSnapshot, config: StrategyConfig, now_utc: datetime) -> StrategyResult:
        """Pure evaluation function returning StrategyResult (candidate or no-setup rejection)."""
        ...


TStrategy = TypeVar("TStrategy", bound=Type[BaseStrategy])


def register_strategy(
    strategy_id: str,
    version: str,
    parameter_model: Type[BaseModel],
    *,
    symbols: Sequence[str] = (),
    signal_clock: str = "closed_bar",
    trading_session: Mapping[str, Any] | None = None,
    description: str = "",
    lab_certification_id: str | None = None,
) -> Callable[[TStrategy], TStrategy]:
    """Decorator to declare a Strategy V3 plugin and attach immutable metadata."""

    def decorator(cls: TStrategy) -> TStrategy:
        if not issubclass(cls, BaseStrategy):
            raise TypeError(f"Class {cls.__name__} must inherit from BaseStrategy")

        meta = PluginMetadata(
            strategy_id=strategy_id.strip(),
            version=version.strip(),
            parameter_model=parameter_model,
            symbols=tuple(s.strip() for s in symbols if s.strip()),
            signal_clock=signal_clock,
            trading_session=dict(trading_session) if trading_session else None,
            description=description.strip(),
            lab_certification_id=lab_certification_id.strip() if lab_certification_id else None,
        )
        setattr(cls, "metadata", meta)
        return cls

    return decorator
