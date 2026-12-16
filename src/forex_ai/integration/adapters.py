from __future__ import annotations

import os
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Iterable, Mapping

from forex_ai.mt5.contracts import AccountSnapshot, Bar, BrokerPosition, SymbolContract, TickSnapshot
from forex_ai.risk.broker_engine import CandidateInput, ExistingPosition
from forex_ai.strategy.contracts import Candle, CandidateEnvelope, MarketSnapshot, TimeframeSnapshot

_BROKER_OFFSET_ENV = "FOREX_AI_BROKER_UTC_OFFSET_SECONDS"
_MAX_TICK_TIME_MSC = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z; overflow fails closed.


def quote_prices_valid(bid: Any, ask: Any) -> bool:
    """Both quote sides must be finite, strictly positive, and not crossed."""
    try:
        bid_value = Decimal(str(bid))
        ask_value = Decimal(str(ask))
    except (InvalidOperation, TypeError, ValueError):
        return False
    return (
        bid_value.is_finite() and ask_value.is_finite()
        and bid_value > 0 and ask_value > 0 and bid_value <= ask_value
    )


def broker_utc_offset_seconds(account_fingerprint: str | None = None) -> int:
    """Broker server-time offset from UTC, e.g. 7200 for a GMT+2 server.

    MT5 stamps ticks and bars in server time; FX-AI stores and evaluates UTC.
    Explicit ``FOREX_AI_BROKER_UTC_OFFSET_SECONDS`` takes precedence when set
    (tests / emergency override). Otherwise reads the shared account-scoped
    verified offset from ``broker-clock.json`` so all running, restarted, new,
    and timer workers stay synchronized. When ``account_fingerprint`` is given,
    only that account's verified offset is used. Unverified or invalid values
    fail closed to 0 (explicit UTC assumption).
    """
    raw = (os.getenv(_BROKER_OFFSET_ENV) or "").strip()
    if raw:
        try:
            value = int(raw)
        except ValueError:
            return 0
        return value if -14 * 3600 <= value <= 14 * 3600 else 0
    from forex_ai.mt5.broker_clock import resolve_verified_broker_offset_seconds

    verified = resolve_verified_broker_offset_seconds(account_fingerprint=account_fingerprint)
    return verified if verified is not None else 0


def _utc_from_epoch(seconds: int | float) -> datetime:
    return datetime.fromtimestamp(float(seconds) - broker_utc_offset_seconds(), timezone.utc)


def account_snapshot(raw: Mapping[str, Any], *, captured_at_utc: datetime) -> AccountSnapshot:
    return AccountSnapshot(
        login=int(raw["login"]),
        server=str(raw["server"]),
        currency=str(raw["currency"]),
        balance=float(raw["balance"]),
        equity=float(raw["equity"]),
        margin=float(raw.get("margin") or 0.0),
        margin_free=float(raw.get("margin_free") or 0.0),
        leverage=int(raw["leverage"]),
        captured_at_utc=captured_at_utc,
    )


def symbol_contract(
    raw: Mapping[str, Any],
    *,
    symbol: str | None = None,
    trade_allowed: bool,
    market_orders_allowed: bool,
    session_open: bool,
) -> SymbolContract:
    name = symbol or str(raw["name"])
    return SymbolContract(
        symbol=name,
        digits=int(raw["digits"]),
        point=float(raw["point"]),
        trade_contract_size=float(raw["trade_contract_size"]),
        trade_tick_size=float(raw["trade_tick_size"]) if raw.get("trade_tick_size") else None,
        volume_min=float(raw["volume_min"]),
        volume_max=float(raw["volume_max"]),
        volume_step=float(raw["volume_step"]),
        trade_stops_level=int(raw.get("trade_stops_level") or 0),
        trade_freeze_level=int(raw.get("trade_freeze_level") or 0),
        trade_mode=int(raw["trade_mode"]) if raw.get("trade_mode") is not None else None,
        order_mode=int(raw["order_mode"]) if raw.get("order_mode") is not None else None,
        filling_mode=int(raw["filling_mode"]) if raw.get("filling_mode") is not None else None,
        expiration_mode=int(raw["expiration_mode"]) if raw.get("expiration_mode") is not None else None,
        trade_allowed=trade_allowed,
        market_orders_allowed=market_orders_allowed,
        session_open=session_open,
        currency_base=str(raw["currency_base"]) if raw.get("currency_base") else None,
        currency_profit=str(raw["currency_profit"]) if raw.get("currency_profit") else None,
        currency_margin=str(raw["currency_margin"]) if raw.get("currency_margin") else None,
    )


def raw_tick_time_msc(raw: Mapping[str, Any] | None, *, account_fingerprint: str | None = None) -> int:
    """Normalize a raw MT5 tick timestamp to UTC epoch milliseconds."""
    if not raw:
        return 0
    time_msc = raw.get("time_msc")
    if time_msc is None and raw.get("time") is not None:
        try:
            time_msc = int(raw["time"]) * 1000
        except (OverflowError, TypeError, ValueError):
            return 0
    try:
        timestamp = int(time_msc) if time_msc is not None else 0
    except (OverflowError, TypeError, ValueError):
        return 0
    if timestamp <= 0 or timestamp > _MAX_TICK_TIME_MSC:
        return 0
    offset_s = (broker_utc_offset_seconds() if account_fingerprint is None
                else broker_utc_offset_seconds(account_fingerprint))
    return timestamp - offset_s * 1000


def tick_snapshot(
    raw: Mapping[str, Any], *, symbol: str, captured_at_utc: datetime,
    account_fingerprint: str | None = None,
) -> TickSnapshot:
    return TickSnapshot(
        symbol=symbol,
        bid=float(raw["bid"]),
        ask=float(raw["ask"]),
        time_msc=raw_tick_time_msc(raw, account_fingerprint=account_fingerprint),
        captured_at_utc=captured_at_utc,
    )


def _candle(raw: Mapping[str, Any], *, point_size: float | None = None) -> Candle:
    tick_volume = raw.get("tick_volume")
    tick_count = int(tick_volume) if isinstance(tick_volume, (int, float)) and not isinstance(tick_volume, bool) else None
    spread_close = None
    raw_spread = raw.get("spread")
    if point_size and point_size > 0 and isinstance(raw_spread, (int, float)) and not isinstance(raw_spread, bool):
        spread_close = float(raw_spread) * float(point_size)
    return Candle(
        time_utc=_utc_from_epoch(raw["time"]),
        open=float(raw["open"]),
        high=float(raw["high"]),
        low=float(raw["low"]),
        close=float(raw["close"]),
        volume=float(raw.get("tick_volume") or raw.get("real_volume") or 0.0),
        spread_close=spread_close,
        tick_count=tick_count,
    )


def _with_spread_stats(candles: tuple[Candle, ...], window: int) -> tuple[Candle, ...]:
    """Attach rolling closed-bar spread mean/max (price units) for bar-level filters."""
    if window < 1 or not any(candle.spread_close is not None for candle in candles):
        return candles
    enriched: list[Candle] = []
    for index, candle in enumerate(candles):
        if candle.spread_close is None:
            enriched.append(candle)
            continue
        start = max(0, index - window + 1)
        window_values = [c.spread_close for c in candles[start:index + 1] if c.spread_close is not None]
        enriched.append(replace(
            candle,
            spread_mean=sum(window_values) / len(window_values),
            spread_max=max(window_values),
        ))
    return tuple(enriched)


def timeframe_snapshot(timeframe: str, raw_bars: Iterable[Mapping[str, Any]],
                       *, point_size: float | None = None, spread_window: int = 10) -> TimeframeSnapshot:
    """Convert MT5 bars while treating the newest returned bar as forming/current.

    This preserves the closed-candle invariant even when copy_rates_from_pos starts
    from position zero and therefore includes the currently forming candle.
    ``point_size`` converts MT5 bar ``spread`` (points) into price units and enables
    rolling ``spread_mean``/``spread_max`` over ``spread_window`` closed bars.
    """
    candles = _with_spread_stats(
        tuple(_candle(row, point_size=point_size) for row in raw_bars), spread_window
    )
    if not candles:
        return TimeframeSnapshot(timeframe, ())
    return TimeframeSnapshot(timeframe, candles[:-1], candles[-1])


def market_snapshot(
    *,
    symbol: str,
    tick: TickSnapshot,
    captured_at_utc: datetime,
    timeframes: Mapping[str, TimeframeSnapshot],
    spread_cost: float = 0.0,
    commission_cost: float = 0.0,
    metadata: Mapping[str, Any] | None = None,
    context: Mapping[str, Any] | None = None,
) -> MarketSnapshot:
    return MarketSnapshot(
        symbol=symbol,
        captured_at_utc=captured_at_utc,
        market_time_msc=tick.time_msc,
        bid=tick.bid,
        ask=tick.ask,
        timeframes=timeframes,
        spread_cost=spread_cost,
        commission_cost=commission_cost,
        metadata=metadata or {},
        context=context or {},
    )


def candidate_input(
    candidate: CandidateEnvelope,
    *,
    now_utc: datetime,
    contract: SymbolContract | None = None,
    effective_capital_policy: Any | None = None,
    config_revision: str | int | None = None,
) -> CandidateInput:
    generated = candidate.generated_at_utc.astimezone(timezone.utc)
    now = now_utc.astimezone(timezone.utc)
    age_seconds = max(Decimal("0"), Decimal(str((now - generated).total_seconds())))
    ref_entry = Decimal(str(candidate.reference_entry))
    sl = Decimal(str(candidate.stop_loss))
    tp = Decimal(str(candidate.take_profit))
    # Preserve original strategy geometry for Signal Shadow; risk evaluation
    # is the only auditable broker-price normalization boundary.
    eff = effective_capital_policy if effective_capital_policy is not None else getattr(candidate, "effective_capital_policy", None)
    return CandidateInput(
        candidate_id=candidate.candidate_id,
        symbol=candidate.symbol,
        side=candidate.side,
        reference_entry=ref_entry,
        stop_loss=sl,
        take_profit=tp,
        expires_at_utc=candidate.expires_at_utc,
        age_seconds=age_seconds,
        strategy_id=candidate.strategy_id,
        proposed_volume=Decimal(str(candidate.proposed_volume)) if candidate.proposed_volume is not None else None,
        sizing_mode=candidate.sizing_mode,
        proposed_risk_pct=Decimal(str(candidate.proposed_risk_pct)) if candidate.proposed_risk_pct is not None else None,
        instance_id=candidate.instance_id,
        level_policy=candidate.level_policy,
        effective_capital_policy=eff,
        config_revision=config_revision,
    )


def broker_position(
    raw: Mapping[str, Any],
    *,
    buy_type: int,
    sell_type: int,
) -> BrokerPosition:
    position_type = int(raw["type"])
    if position_type == buy_type:
        side = "BUY"
    elif position_type == sell_type:
        side = "SELL"
    else:
        raise ValueError(f"unsupported MT5 position type {position_type}")
    return BrokerPosition(
        ticket=int(raw["ticket"]),
        identifier=int(raw["identifier"]) if raw.get("identifier") else None,
        symbol=str(raw["symbol"]),
        side=side,
        volume=float(raw["volume"]),
        price_open=float(raw["price_open"]),
        price_current=float(raw["price_current"]),
        sl=float(raw.get("sl") or 0.0),
        tp=float(raw.get("tp") or 0.0),
        profit=float(raw.get("profit") or 0.0),
        swap=float(raw.get("swap") or 0.0),
        magic=int(raw["magic"]) if raw.get("magic") is not None else None,
        comment=str(raw.get("comment") or ""),
    )


def existing_positions(
    raw_positions: Iterable[Mapping[str, Any]],
    *,
    buy_type: int,
    sell_type: int,
    intent_id_for: Callable[[Mapping[str, Any]], str],
    correlation_group_for: Callable[[Mapping[str, Any]], str | None] | None = None,
) -> tuple[ExistingPosition, ...]:
    rows: list[ExistingPosition] = []
    for raw in raw_positions:
        rows.append(
            ExistingPosition(
                intent_id=intent_id_for(raw),
                position=broker_position(raw, buy_type=buy_type, sell_type=sell_type),
                correlation_group=correlation_group_for(raw) if correlation_group_for else None,
            )
        )
    return tuple(rows)
