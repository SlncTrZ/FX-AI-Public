"""Research-only event-driven Bid/Ask tick replay kernel.

Does not contact MT5, emit broker orders, write files, or claim live parity.
Signals must come from point-in-time V2 evaluator snapshots; ticks are never
reconstructed from OHLC.  No production runtime imports.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP
from hashlib import sha256
import json
from typing import Callable, Iterable, Iterator, Sequence

from forex_ai.research.replay import ReplayEvent, StrategyCallable, _BAR_MINUTES
from forex_ai.strategy.contracts import CandidateEnvelope, StrategyConfig

UTC = timezone.utc
SCALE = Decimal("1000000")


class TickReplayBlocked(ValueError):
    """Causal/market data cannot be trusted for a result."""


def _dec(value: object) -> Decimal:
    val = Decimal(str(value))
    if not val.is_finite():
        raise TickReplayBlocked("NONFINITE_MONETARY_VALUE")
    return val


def _price_u6(price: float) -> int:
    value = _dec(price)
    if value <= 0:
        raise TickReplayBlocked("INVALID_STRATEGY_PRICE")
    return int((value * SCALE).to_integral_value(rounding=ROUND_HALF_UP))


def _ms(clock: datetime) -> int:
    if clock.tzinfo is None or clock.utcoffset() is None:
        raise TickReplayBlocked("CLOCK_WITHOUT_UTC_PROVENANCE")
    stamp = clock.astimezone(UTC)
    # Ceil to the next millisecond when an evaluator has microsecond precision:
    # never allow a fill before the true decision timestamp.
    delta = stamp - datetime(1970, 1, 1, tzinfo=UTC)
    us = delta.days * 86_400_000_000 + delta.seconds * 1_000_000 + delta.microseconds
    return (us + 999) // 1000


@dataclass(frozen=True)
class HistoricalTick:
    symbol: str
    time_msc: int
    bid_u6: int
    ask_u6: int
    source_sequence: int
    flags: int | None = None  # Missing in the public Exness-labeled archive.

    def __post_init__(self) -> None:
        if (not self.symbol or type(self.time_msc) is not int or
                type(self.source_sequence) is not int or self.source_sequence < 0 or
                type(self.bid_u6) is not int or type(self.ask_u6) is not int or
                self.bid_u6 <= 0 or self.ask_u6 < self.bid_u6):
            raise TickReplayBlocked("INVALID_REAL_TICK_FIELDS")
        if self.flags is not None and type(self.flags) is not int:
            raise TickReplayBlocked("INVALID_TICK_FLAGS")


@dataclass(frozen=True)
class HistoricalSignal:
    candidate_id: str
    strategy_id: str
    symbol: str
    side: str
    decision_msc: int
    expiry_msc: int
    stop_u6: int
    target_u6: int
    strategy_config_fingerprint: str
    market_snapshot_fingerprint: str
    # Router/decision is an independent veto; not permission to skip risk.
    regime_allowed: bool = True
    veto_reason: str | None = None
    # Candidate expiry is *entry admission* expiry, not a position time exit.
    # A real evaluator exit-policy adapter must supply this separately.
    position_exit_msc: int | None = None
    regime_evidence_sha256: str | None = None
    regime_decided_msc: int | None = None
    regime_source_status: str | None = None

    def __post_init__(self) -> None:
        if (not self.candidate_id or not self.strategy_id or not self.symbol or
                not self.strategy_config_fingerprint or
                not self.market_snapshot_fingerprint or
                self.side not in ("BUY", "SELL") or
                type(self.decision_msc) is not int or
                type(self.expiry_msc) is not int or
                self.expiry_msc <= self.decision_msc or
                self.stop_u6 <= 0 or self.target_u6 <= 0 or
                (self.position_exit_msc is not None and
                 (type(self.position_exit_msc) is not int or
                  self.position_exit_msc <= self.decision_msc))):
            raise TickReplayBlocked("INVALID_FROZEN_SIGNAL")


def signal_from_candidate(candidate: CandidateEnvelope) -> HistoricalSignal:
    """Reuse the native CandidateEnvelope; entry reference is NEVER used as fill."""
    if (candidate.market_time_msc > _ms(candidate.generated_at_utc) or
            _price_u6(candidate.reference_entry) <= 0):
        raise TickReplayBlocked("CANDIDATE_FUTURE_MARKET_CONTEXT")
    return HistoricalSignal(
        candidate_id=candidate.candidate_id,
        strategy_id=candidate.strategy_id,
        symbol=candidate.symbol,
        side=candidate.side,
        decision_msc=_ms(candidate.generated_at_utc),
        expiry_msc=_ms(candidate.expires_at_utc),
        stop_u6=_price_u6(candidate.stop_loss),
        target_u6=_price_u6(candidate.take_profit),
        strategy_config_fingerprint=candidate.strategy_config_fingerprint,
        market_snapshot_fingerprint=candidate.market_snapshot_fingerprint,
    )


def signals_from_frozen_snapshots(
    events: Iterable[ReplayEvent], strategy: StrategyCallable, config: StrategyConfig
) -> tuple[HistoricalSignal, ...]:
    """Call the exact strategy evaluator, validating point-in-time closed bars.

    Caller must supply true frozen broker closed-bar snapshots with dynamic
    warm-up; this function does not manufacture indicators or broker history.
    """
    outputs: list[HistoricalSignal] = []
    seen: set[str] = set()
    prior_ms: int | None = None
    for event in events:
        now = _ms(event.clock_utc)
        if prior_ms is not None and now <= prior_ms:
            raise TickReplayBlocked("NON_MONOTONIC_DECISION_CLOCK")
        prior_ms = now
        snap = event.snapshot
        if _ms(snap.captured_at_utc) > now or snap.market_time_msc > now:
            raise TickReplayBlocked("SNAPSHOT_FROM_FUTURE")
        for tf in snap.timeframes.values():
            minutes = _BAR_MINUTES.get(tf.timeframe)
            if minutes is None:
                raise TickReplayBlocked("UNSUPPORTED_TIMEFRAME")
            for bar in tf.closed_bars:
                if _ms(bar.time_utc + timedelta(minutes=minutes)) > now:
                    raise TickReplayBlocked("LOOKAHEAD_UNCLOSED_BAR")
        result = strategy(snap, config, event.clock_utc)
        candidate = result.candidate
        if candidate is None:
            continue
        if candidate.candidate_id in seen:
            continue
        if (candidate.symbol != snap.symbol or
                candidate.strategy_id != config.version.strategy_id or
                candidate.strategy_config_fingerprint != config.fingerprint or
                candidate.market_snapshot_fingerprint != snap.decision_fingerprint or
                candidate.generated_at_utc != event.clock_utc):
            raise TickReplayBlocked("CANDIDATE_LINEAGE_OR_CLOCK_MISMATCH")
        seen.add(candidate.candidate_id)
        outputs.append(signal_from_candidate(candidate))
    return tuple(outputs)


@dataclass(frozen=True)
class BrokerAssumptions:
    """Explicit research scenario. Must NOT be misrepresented as historical broker terms."""

    symbol: str
    account_currency: str
    profit_currency: str
    contract_units_per_lot: Decimal
    profit_to_account_rate: Decimal
    min_lot: Decimal
    max_lot: Decimal
    lot_step: Decimal
    margin_account_per_lot: Decimal
    commission_account_per_lot_per_side: Decimal
    swap_account_per_lot_per_day: Decimal
    provenance: str
    tick_size_u6: int | None = None
    stop_level_u6: int | None = None
    freeze_level_u6: int | None = None

    def __post_init__(self) -> None:
        vals = (
            self.contract_units_per_lot, self.profit_to_account_rate,
            self.min_lot, self.max_lot, self.lot_step, self.margin_account_per_lot,
        )
        if (not self.symbol or not self.account_currency or
                not self.profit_currency or not self.provenance or
                any(not _dec(v).is_finite() or _dec(v) <= 0 for v in vals) or
                _dec(self.min_lot) > _dec(self.max_lot) or
                _dec(self.commission_account_per_lot_per_side) < 0):
            raise TickReplayBlocked("MISSING_OR_INVALID_BROKER_CONTRACT")
        _dec(self.swap_account_per_lot_per_day)
        for field_name in ("tick_size_u6", "stop_level_u6", "freeze_level_u6"):
            value = getattr(self, field_name)
            if value is not None and (
                type(value) is not int or
                value < (1 if field_name == "tick_size_u6" else 0)
            ):
                raise TickReplayBlocked("INVALID_BROKER_EXECUTION_RULES")


@dataclass(frozen=True)
class TickReplayPolicy:
    starting_equity: Decimal
    risk_fraction: Decimal
    latency_ms: int
    slippage_u6: int
    max_tick_gap_ms: int
    allow_research_only_source: bool = False

    def __post_init__(self) -> None:
        if (not 0 < _dec(self.risk_fraction) <= Decimal("0.03") or
                _dec(self.starting_equity) <= 0 or
                type(self.latency_ms) is not int or self.latency_ms < 0 or
                type(self.slippage_u6) is not int or self.slippage_u6 < 0 or
                type(self.max_tick_gap_ms) is not int or self.max_tick_gap_ms < 1):
            raise TickReplayBlocked("INVALID_REPLAY_RISK_POLICY")


@dataclass(frozen=True)
class TickReplayTrade:
    candidate_id: str
    strategy_id: str
    symbol: str
    side: str
    open_msc: int
    close_msc: int
    lots: str
    entry_u6: int
    exit_u6: int
    stop_u6: int
    target_u6: int
    reason: str
    gross_account: str
    total_cost_account: str
    net_account: str
    net_r: str


@dataclass(frozen=True)
class TickReplayResult:
    state: str
    tick_count: int
    trade_count: int
    rejected: tuple[tuple[str, str], ...]
    trades: tuple[TickReplayTrade, ...]
    final_cash_account: str
    max_floating_drawdown_fraction: str
    unresolved_candidate: str | None
    source_provenance: str
    source_fingerprint: str
    source_status: str
    broker_assumptions_fingerprint: str
    replay_policy_fingerprint: str
    trace_fingerprint: str
    unverified_gap_count: int = 0


@dataclass
class _Position:
    signal: HistoricalSignal
    lots: Decimal
    entry_u6: int
    open_msc: int
    open_fee: Decimal


def _floor_lots(budget_lots: Decimal, contract: BrokerAssumptions) -> Decimal:
    minimum = _dec(contract.min_lot)
    step = _dec(contract.lot_step)
    maximum = _dec(contract.max_lot)
    if budget_lots < minimum:
        return Decimal("0")
    capped = min(budget_lots, maximum)
    steps = ((capped - minimum) / step).to_integral_value(rounding=ROUND_FLOOR)
    return minimum + steps * step


def _mark_to_market(position: _Position, tick: HistoricalTick, contract: BrokerAssumptions) -> Decimal:
    closing_u6 = tick.bid_u6 if position.signal.side == "BUY" else tick.ask_u6
    move_u6 = (closing_u6 - position.entry_u6) if position.signal.side == "BUY" else (position.entry_u6 - closing_u6)
    return (_dec(move_u6) / SCALE * _dec(contract.contract_units_per_lot)
            * _dec(contract.profit_to_account_rate) * position.lots)


def _validate_source(source_status: str, policy: TickReplayPolicy) -> None:
    if source_status != "BROKER_TICK_PARITY_VERIFIED":
        if not (policy.allow_research_only_source and source_status == "STRUCTURAL_QA_RESEARCH_ONLY"):
            raise TickReplayBlocked("BLOCKED_DATA_BROKER_PARITY_UNVERIFIED")


def run_tick_replay(
    ticks: Iterable[HistoricalTick],
    signals: Sequence[HistoricalSignal],
    *,
    broker: BrokerAssumptions,
    policy: TickReplayPolicy,
    source_status: str,
    source_provenance: str,
    source_fingerprint: str,
    regime_arm: bool = False,
) -> TickReplayResult:
    """Simulate one position per symbol; real ticks alone determine stop/target.

    The function intentionally never returns PASS_RESEARCH: historical broker
    parity, data QA, indicator warm-up and external advisor lineage are
    separate evidence gates.  Does not support multi-leg Grid yet.
    """
    _validate_source(source_status, policy)
    if source_status == "BROKER_TICK_PARITY_VERIFIED" and (
        broker.tick_size_u6 is None or broker.stop_level_u6 is None
    ):
        raise TickReplayBlocked("BROKER_EXECUTION_RULES_UNVERIFIED")
    if not source_fingerprint or not source_provenance:
        raise TickReplayBlocked("UNFROZEN_SOURCE_PROVENANCE")
    if not signals:
        raise TickReplayBlocked("MISSING_FROZEN_SIGNAL_STREAM")
    sigs = sorted(signals, key=lambda s: (s.decision_msc, s.candidate_id))
    if len({s.candidate_id for s in sigs}) != len(sigs):
        raise TickReplayBlocked("DUPLICATE_CANDIDATE_ID")
    if any(s.symbol != broker.symbol for s in sigs):
        raise TickReplayBlocked("SIGNAL_SYMBOL_MISMATCH")
    if regime_arm:
        from re import fullmatch
        for signal in sigs:
            if (
                signal.regime_source_status != "FROZEN_CAUSAL_ROUTER_V4"
                or not isinstance(signal.regime_evidence_sha256, str)
                or fullmatch(r"[0-9a-f]{64}", signal.regime_evidence_sha256) is None
                or type(signal.regime_decided_msc) is not int
                or signal.regime_decided_msc > signal.decision_msc
            ):
                raise TickReplayBlocked("BLOCKED_HISTORICAL_REGIME_EVIDENCE")
    cash = _dec(policy.starting_equity)
    peak = cash
    max_dd = Decimal("0")
    previous: HistoricalTick | None = None
    open_position: _Position | None = None
    position_unresolved = False
    unverified_gap_count = 0
    rejected: list[tuple[str, str]] = []
    trades: list[TickReplayTrade] = []
    sig_index = 0
    tick_count = 0
    for tick in ticks:
        if tick.symbol != broker.symbol:
            raise TickReplayBlocked("MIXED_SYMBOL_TICK_STREAM")
        if previous is not None:
            if tick.time_msc < previous.time_msc:
                raise TickReplayBlocked("TICK_TIME_REVERSED")
            if tick.time_msc == previous.time_msc and tick.source_sequence <= previous.source_sequence:
                raise TickReplayBlocked("AMBIGUOUS_SAME_MILLISECOND_SOURCE_ORDER")
            if tick.time_msc - previous.time_msc > policy.max_tick_gap_ms:
                # A market-closed interval needs an explicit broker calendar.
                # Even a gap while flat invalidates unverified full-run QA.
                unverified_gap_count += 1
                if open_position is not None:
                    position_unresolved = True
        previous = tick
        tick_count += 1
        if position_unresolved:
            break
        closed_this_tick = False
        if open_position is not None:
            pos = open_position
            side = pos.signal.side
            close_quote = tick.bid_u6 if side == "BUY" else tick.ask_u6
            stop_hit = (close_quote <= pos.signal.stop_u6 if side == "BUY"
                        else close_quote >= pos.signal.stop_u6)
            target_hit = (close_quote >= pos.signal.target_u6 if side == "BUY"
                          else close_quote <= pos.signal.target_u6)
            expired = (pos.signal.position_exit_msc is not None and
                       tick.time_msc >= pos.signal.position_exit_msc)
            if stop_hit or target_hit or expired:
                if stop_hit:  # Stop-market gap is filled at executable quote.
                    exit_u6, reason = close_quote, "STOP"
                elif target_hit:  # Do not assume unearned positive limit improvement.
                    exit_u6, reason = pos.signal.target_u6, "TARGET"
                else:
                    exit_u6, reason = close_quote, "EXPIRY"
                # Take-profit is a limit: never model a worse-than-limit fill.
                # Stop and time-exit are marketable; adverse slippage applies.
                if reason != "TARGET":
                    if side == "BUY":
                        exit_u6 -= policy.slippage_u6
                    else:
                        exit_u6 += policy.slippage_u6
                if exit_u6 <= 0:
                    raise TickReplayBlocked("INVALID_SIMULATED_EXIT")
                gross = (_dec(exit_u6 - pos.entry_u6) / SCALE if side == "BUY"
                         else _dec(pos.entry_u6 - exit_u6) / SCALE)
                gross *= _dec(broker.contract_units_per_lot) * pos.lots * _dec(broker.profit_to_account_rate)
                close_fee = _dec(broker.commission_account_per_lot_per_side) * pos.lots
                held_days = _dec(tick.time_msc - pos.open_msc) / _dec(86_400_000)
                swap = held_days * _dec(broker.swap_account_per_lot_per_day) * pos.lots
                total_cost = pos.open_fee + close_fee + swap
                net = gross - total_cost
                cash += gross - close_fee - swap
                unit_risk = (_dec(abs(pos.entry_u6 - pos.signal.stop_u6)) / SCALE *
                             _dec(broker.contract_units_per_lot) * pos.lots *
                             _dec(broker.profit_to_account_rate))
                trades.append(TickReplayTrade(
                    pos.signal.candidate_id, pos.signal.strategy_id,
                    broker.symbol, side, pos.open_msc, tick.time_msc,
                    str(pos.lots), pos.entry_u6, exit_u6,
                    pos.signal.stop_u6, pos.signal.target_u6, reason,
                    str(gross), str(total_cost), str(net),
                    str(net / unit_risk),
                ))
                open_position = None
                closed_this_tick = True
        # Update mark-to-market after protective orders, not only after exits.
        mtm = cash + (_mark_to_market(open_position, tick, broker) if open_position else Decimal("0"))
        peak = max(peak, mtm)
        if peak > 0:
            max_dd = max(max_dd, (peak - mtm) / peak)
        while sig_index < len(sigs):
            signal = sigs[sig_index]
            if tick.time_msc <= signal.decision_msc + policy.latency_ms:
                break  # Same-tick/same-millisecond fills are forbidden.
            sig_index += 1
            if tick.time_msc >= signal.expiry_msc:
                rejected.append((signal.candidate_id, "SIGNAL_EXPIRED_BEFORE_FILL"))
                continue
            if regime_arm and not signal.regime_allowed:
                rejected.append((signal.candidate_id, signal.veto_reason or "REGIME_VETO"))
                continue
            if open_position is not None or closed_this_tick:
                rejected.append((signal.candidate_id, "ONE_POSITION_OR_SAME_TICK_REENTRY"))
                continue
            entry_u6 = (tick.ask_u6 + policy.slippage_u6 if signal.side == "BUY"
                        else tick.bid_u6 - policy.slippage_u6)
            if entry_u6 <= 0:
                rejected.append((signal.candidate_id, "INVALID_EXECUTABLE_ENTRY"))
                continue
            if (signal.side == "BUY" and not (signal.stop_u6 < entry_u6 < signal.target_u6) or
                    signal.side == "SELL" and not (signal.target_u6 < entry_u6 < signal.stop_u6)):
                rejected.append((signal.candidate_id, "STOP_TARGET_NOT_EXECUTABLE"))
                continue
            if broker.tick_size_u6 is not None and (
                signal.stop_u6 % broker.tick_size_u6 or
                signal.target_u6 % broker.tick_size_u6 or
                entry_u6 % broker.tick_size_u6
            ):
                rejected.append((signal.candidate_id, "BROKER_TICK_SIZE_MISMATCH"))
                continue
            if broker.stop_level_u6 is not None:
                ref_quote = tick.bid_u6 if signal.side == "BUY" else tick.ask_u6
                stop_distance = (ref_quote - signal.stop_u6 if signal.side == "BUY"
                                 else signal.stop_u6 - ref_quote)
                target_distance = (signal.target_u6 - ref_quote if signal.side == "BUY"
                                   else ref_quote - signal.target_u6)
                if min(stop_distance, target_distance) < broker.stop_level_u6:
                    rejected.append((signal.candidate_id, "BROKER_MIN_STOP_DISTANCE"))
                    continue
            # Entry already includes adverse slippage; reserve the configured
            # stop-exit slippage too. Additional market gaps remain unbounded.
            unit_risk_per_lot = (_dec(abs(entry_u6 - signal.stop_u6) + policy.slippage_u6) / SCALE *
                                 _dec(broker.contract_units_per_lot) *
                                 _dec(broker.profit_to_account_rate))
            fee_roundtrip = _dec(broker.commission_account_per_lot_per_side) * 2
            size = _floor_lots(
                cash * _dec(policy.risk_fraction) / (unit_risk_per_lot + fee_roundtrip),
                broker,
            )
            if size <= 0:
                rejected.append((signal.candidate_id, "MIN_LOT_OVER_RISK_BUDGET"))
                continue
            required_margin = _dec(broker.margin_account_per_lot) * size
            open_fee = _dec(broker.commission_account_per_lot_per_side) * size
            proposed = _Position(signal, size, entry_u6, tick.time_msc, open_fee)
            # Conservative research admission: opening commission and the
            # immediately executable spread/slippage must leave enough equity.
            entry_equity = cash - open_fee + _mark_to_market(proposed, tick, broker)
            if required_margin > entry_equity:
                rejected.append((signal.candidate_id, "INSUFFICIENT_MARGIN"))
                continue
            cash -= open_fee
            open_position = proposed
            # A terminal entry still incurs spread and fees, even when no
            # following tick exists to mark the unresolved position.
            peak = max(peak, entry_equity)
            if peak > 0:
                max_dd = max(max_dd, (peak - entry_equity) / peak)
    if tick_count == 0:
        raise TickReplayBlocked("EMPTY_REAL_TICK_STREAM")
    for signal in sigs[sig_index:]:
        rejected.append((signal.candidate_id, "NO_EXECUTABLE_TICK_BEFORE_STREAM_END"))
    unresolved = open_position.signal.candidate_id if open_position else None
    if position_unresolved:
        state = "BLOCKED_DATA_TICK_GAP_WHILE_POSITION_OPEN"
    elif open_position is not None:
        state = "INCOMPLETE_OPEN_POSITION_NO_SYNTHETIC_CLOSE"
    elif unverified_gap_count:
        state = "BLOCKED_DATA_UNVERIFIED_TICK_GAPS"
    else:
        state = "ENGINE_PROVISIONAL_NOT_BACKTEST_ACCEPTED"
    # Trade trace hash deterministic: no current timestamps, random numbers or
    # account credentials in the replay result.
    def _fingerprint_parameters(obj: object) -> str:
        document = {key: str(value) if isinstance(value, Decimal) else value
                    for key, value in vars(obj).items()}
        return sha256(json.dumps(document, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    contract_fp = _fingerprint_parameters(broker)
    policy_fp = _fingerprint_parameters(policy)
    payload = {
        "state": state, "count": tick_count,
        "trades": [vars(x) for x in trades],
        "rejected": rejected, "unresolved": unresolved,
        "cash": str(cash), "dd": str(max_dd),
        "source": source_fingerprint,
        "source_status": source_status,
        "broker_assumptions_fingerprint": contract_fp,
        "replay_policy_fingerprint": policy_fp,
        "unverified_gap_count": unverified_gap_count,
    }
    trace = sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return TickReplayResult(
        state, tick_count, len(trades), tuple(rejected), tuple(trades),
        str(cash), str(max_dd), unresolved, source_provenance, source_fingerprint,
        source_status, contract_fp, policy_fp, trace, unverified_gap_count,
    )
