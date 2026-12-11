"""Resilience — Dieu phoi resync MT5 va kiem tra an toan thanh bar.
Wing: runtime | Topic: resilience | Updated: 2026-10-08 20:11

Dong bo account/symbol/tick/bars/positions/orders/deals tu MT5RuntimePort
thanh BrokerState, MarketSnapshot, SafetySnapshot kem heartbeat journal.
"""

from __future__ import annotations

import math
import time

from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol, cast

from forex_ai.integration.adapters import (
    account_snapshot,
    broker_position,
    market_snapshot,
    symbol_contract,
    tick_snapshot,
    timeframe_snapshot,
)
from forex_ai.journal.runtime_health import RuntimeHeartbeat, persist_heartbeat
from forex_ai.market.context_config import MarketContextConfigSnapshot
from forex_ai.market.structure import build_higher_timeframe_structure
from forex_ai.market.data_clock import filter_closed_bars
from forex_ai.kernel.health import BackoffPolicy, HealthKernel, HealthState
from forex_ai.mt5.contracts import BrokerDeal, BrokerOrder, BrokerState, SafetySnapshot
from forex_ai.mt5.account_symbols import resolve_account_symbol
from forex_ai.runtime.market_closures import ClosureCatalogError, ClosureWindow, closure_covering, load_closures
from forex_ai.runtime.market_schedule import is_weekend_market_closed
from forex_ai.risk.account_guard import assert_account_matches
from forex_ai.strategy.contracts import Candle, MarketSnapshot


class MT5RuntimePort(Protocol):
    """Cong MT5 toi thieu cho resync.

    Cung cap ket noi, thong tin account/symbol/tick/bars,
    positions/orders/deals va bang constants timeframe/loai lenh.
    """
    def connect(self) -> bool: ...
    def close(self) -> None: ...
    def account_info(self) -> dict[str, Any] | None: ...
    def symbols(self) -> list[dict[str, Any]]: ...
    def symbol_info(self, symbol: str) -> dict[str, Any] | None: ...
    def tick(self, symbol: str) -> dict[str, Any] | None: ...
    def bars(self, symbol: str, timeframe: int, count: int = 100) -> list[dict[str, Any]]: ...
    def positions(self) -> list[dict[str, Any]]: ...
    def active_orders(self) -> list[dict[str, Any]]: ...
    def history_orders(self, start_ts: float, end_ts: float) -> list[dict[str, Any]]: ...
    def history_deals(self, start_ts: float, end_ts: float) -> list[dict[str, Any]]: ...
    def constants(self) -> dict[str, int]: ...


@dataclass(frozen=True)
class SyncOutcome:
    """Ket qua mot chu ky resync.

    Params:
        state: Trang thai suc khoe tu HealthKernel.
        safety: Snapshot an toan sau complete_sync, None khi loi.
        broker_state: BrokerState da hoa hop, None khi loi.
        markets: Anh xa base symbol -> MarketSnapshot.
        symbol_mapping: Anh xa base symbol -> ma broker thuc te.
        raw_account: Dict account goc tu client.
        raw_positions: Tuple dict position goc.
        raw_orders: Tuple dict history order goc dang cache.
        raw_deals: Tuple dict history deal goc dang cache.
        reason: Ma ly do (HEALTHY, SYNC_BLOCKED:..., ma loi).
    """
    state: HealthState
    safety: SafetySnapshot | None
    broker_state: BrokerState | None
    markets: Mapping[str, MarketSnapshot]
    symbol_mapping: Mapping[str, str]
    raw_account: dict[str, Any] | None = None
    raw_positions: tuple[dict[str, Any], ...] = ()
    raw_orders: tuple[dict[str, Any], ...] = ()
    raw_deals: tuple[dict[str, Any], ...] = ()
    reason: str = ""
    history_window: tuple[int, int] | None = None

    @property
    def ready(self) -> bool:
        """True khi state HEALTHY va safety.reconciled.

        Returns:
            bool dat san sang giao dich.
        """
        return self.state is HealthState.HEALTHY and self.safety is not None and self.safety.reconciled


class SyncError(RuntimeError):
    """Loi resync (account/symbol/tick/bars/gap)."""
    pass


def _order(raw: Mapping[str, Any]) -> BrokerOrder:
    raw_type = raw.get("type")
    order_type = int(raw_type) if raw_type is not None else None
    raw_side = raw.get("side")
    if isinstance(raw_side, str) and raw_side.upper() in {"BUY", "SELL"}:
        side = raw_side.upper()
    elif order_type in {0, 2, 4, 6}:
        side = "BUY"
    elif order_type in {1, 3, 5, 7}:
        side = "SELL"
    else:
        side = None
    return BrokerOrder(
        ticket=int(raw["ticket"]), symbol=str(raw["symbol"]),
        volume_initial=float(raw.get("volume_initial") or 0.0), volume_current=float(raw.get("volume_current") or 0.0),
        price_open=float(raw.get("price_open") or 0.0), sl=float(raw.get("sl") or 0.0), tp=float(raw.get("tp") or 0.0),
        state=int(raw["state"]) if raw.get("state") is not None else None,
        magic=int(raw["magic"]) if raw.get("magic") is not None else None,
        comment=str(raw.get("comment") or ""),
        side=side,
        order_type=order_type,
        time_setup=int(raw["time_setup"]) if raw.get("time_setup") is not None else None,
        time_expiration=int(raw["time_expiration"]) if raw.get("time_expiration") is not None else None,
    )


def _is_trade_deal(raw: Mapping[str, Any]) -> bool:
    return bool(raw.get("symbol")) and float(raw.get("volume") or 0.0) > 0 and float(raw.get("price") or 0.0) > 0


def _deal(raw: Mapping[str, Any]) -> BrokerDeal:
    return BrokerDeal(
        ticket=int(raw["ticket"]), order=int(raw.get("order") or 0), position_id=int(raw.get("position_id") or 0),
        symbol=str(raw["symbol"]), volume=float(raw["volume"]), price=float(raw["price"]),
        profit=float(raw.get("profit") or 0.0), time_msc=int(raw["time_msc"]),
        commission=float(raw["commission"]) if raw.get("commission") is not None else None,
        swap=float(raw["swap"]) if raw.get("swap") is not None else None,
        fee=float(raw["fee"]) if raw.get("fee") is not None else None,
        entry=int(raw["entry"]) if raw.get("entry") is not None else None,
        reason=int(raw["reason"]) if raw.get("reason") is not None else None,
        comment=str(raw.get("comment") or ""),
    )


def _expected_weekend_gap(left: datetime, right: datetime) -> bool:
    if left.weekday() == 4 and right.weekday() in {6, 0}:
        return True
    return (right - left) >= timedelta(hours=36) and left.weekday() in {4, 5} and right.weekday() in {0, 6}


def _expected_daily_rollover_gap(left: datetime, right: datetime, *,
                                 allow_weekend: bool = False) -> bool:
    """Recognize the short broker maintenance break around the daily rollover.

    Keep the window deliberately narrow: a same-day/adjacent-date gap of at most
    two hours whose endpoints sit in the 20:00-23:59 UTC rollover window, or a
    short gap crossing midnight (23:xx -> 00:xx). Crypto symbols trade through
    the weekend and use the same daily break, so ``allow_weekend`` relaxes only
    the weekday guard. Arbitrary intraday gaps remain safety failures.
    """
    delta = right - left
    if delta <= timedelta(0) or delta > timedelta(hours=2):
        return False
    if not allow_weekend and (left.weekday() >= 5 or right.weekday() >= 5):
        return False
    if (right.date() - left.date()).days not in {0, 1}:
        return False
    if left.hour in {20, 21, 22, 23} and right.hour in {20, 21, 22, 23}:
        return True
    return left.hour == 23 and right.hour == 0


def _expected_crypto_sunday_maintenance_gap(left: datetime, right: datetime) -> bool:
    """Recognize Exness-style short Sunday morning crypto maintenance breaks (07:00-08:59 UTC, <=30m)."""
    delta = right - left
    if delta <= timedelta(0) or delta > timedelta(minutes=30):
        return False
    if left.date() != right.date() or left.weekday() != 6:
        return False
    return left.hour == 7 and right.hour in {7, 8}


def validate_bar_gaps(market: MarketSnapshot, timeframe_seconds: Mapping[str, int]) -> tuple[ClosureWindow, ...]:
    """Kiem tra khoang trong thanh bar da dong theo tung timeframe.

    Bo qua khoang <= 1.5 lan timeframe, weekend gap, rollover 20-23h UTC,
    va break phien lap lai (signature trung >= 2 lan, multiples <= 8).
    Neu ca hai moc co mui gio, gap ket thuc hon 4 gio truoc snapshot khong gay loi.

    Params:
        market: MarketSnapshot can kiem tra.
        timeframe_seconds: Anh xa ten timeframe -> so giay.

    Returns:
        Tuple cac closure da xac minh va duoc chap nhan.

    Raises:
        SyncError: Ma GAPPED_BARS khi gap don le.
    """
    try:
        closures = load_closures()
    except ClosureCatalogError:
        # An invalid catalog grants no exemption; ordinary gap validation remains fail-closed.
        closures = ()
    accepted: list[ClosureWindow] = []
    for name, tf in market.timeframes.items():
        seconds = timeframe_seconds.get(name)
        if not seconds:
            continue
        gaps: list[tuple[Candle, Candle, tuple[int, int, int, int, int]]] = []
        is_crypto = market.symbol.upper().startswith(("BTC", "ETH", "LTC", "XRP"))
        for left, right in zip(tf.closed_bars[:-1], tf.closed_bars[1:]):
            delta = (right.time_utc - left.time_utc).total_seconds()
            if delta <= seconds * 1.5:
                continue
            proof = closure_covering(
                market.symbol, left.time_utc, right.time_utc, seconds, closures=closures)
            if proof is not None:
                accepted.append(proof)
                continue
            if _expected_daily_rollover_gap(left.time_utc, right.time_utc, allow_weekend=is_crypto):
                continue
            if is_crypto and _expected_crypto_sunday_maintenance_gap(left.time_utc, right.time_utc):
                continue
            if not is_crypto and _expected_weekend_gap(left.time_utc, right.time_utc):
                continue
            multiples = round(delta / seconds)
            signature = (left.time_utc.hour, left.time_utc.minute, right.time_utc.hour, right.time_utc.minute, multiples)
            gaps.append((left, right, signature))
        counts = Counter(signature for _, _, signature in gaps)
        for left, right, signature in gaps:
            # MT5 Python does not expose per-symbol trading sessions. A repeated
            # short gap at the same UTC hours across the sampled history is treated
            # as a broker session break; isolated gaps remain safety failures.
            if counts[signature] >= 2 and signature[-1] <= 8:
                continue
            proof = closure_covering(
                market.symbol, left.time_utc, right.time_utc, seconds, closures=closures)
            if proof is not None:
                accepted.append(proof)
                continue
            if (market.captured_at_utc.utcoffset() is not None
                    and right.time_utc.utcoffset() is not None
                    and market.captured_at_utc - right.time_utc > timedelta(hours=4)):
                continue
            raise SyncError(
                f"GAPPED_BARS:{market.symbol}:{name}:{left.time_utc.isoformat()}->{right.time_utc.isoformat()}"
            )
    return tuple(accepted)


def _resolve_configured_max_tick_age_seconds(default: int = 5) -> int:
    """Read max_tick_age_seconds from risk.yaml when available, else fail closed to default."""
    try:
        from forex_ai.config import load_risk_profile

        val = int(load_risk_profile().max_tick_age_seconds)
        return val if val > 0 else default
    except Exception:
        return default


class MT5ResyncCoordinator:
    """Dieu phoi ket noi, cache bars/history va resync dinh ky.

    Params:
        client: MT5RuntimePort thuc hien lenh MT5.
        symbols: Tuple base symbol can theo doi.
        db_path: Duong dan journal luu heartbeat.
        max_tick_age_seconds: Tuoi tick toi da, qua thi STALE_TICK.
        bars_count: So bar yeu cau moi timeframe.
        history_lookback_seconds: Cua so history orders/deals.
        bars_refresh_seconds: Chu ky refresh bars.
        history_refresh_seconds: Chu ky refresh history.
        load_history: True thi nap history orders/deals.
        market_context: Snapshot cau hinh higher-timeframe, None thi tat.
        backoff: BackoffPolicy, mac dinh tao moi.
        health: HealthKernel, mac dinh tao moi.
        clock: Ham tra ve now UTC, mac dinh datetime.now(timezone.utc).
    """
    def __init__(
        self,
        *,
        client: MT5RuntimePort,
        symbols: tuple[str, ...],
        db_path: Path,
        max_tick_age_seconds: int | None = None,
        bars_count: int = 200,
        history_requirements: Mapping[str, int] | None = None,
        history_lookback_seconds: int = 2 * 86400,
        bars_refresh_seconds: int = 60,
        history_refresh_seconds: int = 60,
        load_history: bool = True,
        exact_history: bool = False,
        capture_portfolio: bool = False,
        market_context: MarketContextConfigSnapshot | None = None,
        backoff: BackoffPolicy | None = None,
        health: HealthKernel | None = None,
        clock: Callable[[], datetime] | None = None,
        require_market_data: bool = True,
    ):
        self.client = client
        self.symbols = symbols
        self.require_market_data = require_market_data
        self.db_path = db_path
        self.max_tick_age_seconds = (
            int(max_tick_age_seconds)
            if max_tick_age_seconds is not None
            else _resolve_configured_max_tick_age_seconds(5)
        )
        self.history_requirements = dict(history_requirements or {})
        allowed_timeframes = {"M1", "M5", "M15", "M30", "H1", "H4", "D1"}
        if any(tf not in allowed_timeframes or type(count) is not int or not 1 <= count <= 100000
               for tf,count in self.history_requirements.items()):
            raise ValueError("INVALID_HISTORY_REQUIREMENTS")
        self.bars_count = max(bars_count, max(self.history_requirements.values(), default=0)+1)
        self.history_lookback_seconds = history_lookback_seconds
        self.bars_refresh_seconds = bars_refresh_seconds
        self.history_refresh_seconds = history_refresh_seconds
        self.load_history = load_history
        self.exact_history = exact_history
        self.capture_portfolio = capture_portfolio
        self.market_context = market_context
        self.backoff = backoff or BackoffPolicy()
        self.health = health or HealthKernel()
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.connected = False
        self._closure_logged: set[tuple[str, str]] = set()
        self._history_account: tuple[int, str, str] | None = None
        self.last_mt5_success_utc: datetime | None = None
        self.last_market_time_msc: int | None = None
        self.last_journal_success_utc: datetime | None = None
        self._mapping: dict[str, str] = {}
        self._timeframes: dict[str, dict[str, Any]] = {}
        self._context_timeframes: dict[str, dict[str, Any]] = {}
        self._last_bars_refresh_utc: datetime | None = None
        self._last_context_refresh_utc: datetime | None = None
        self._context_refresh_error: str | None = None
        self._last_history_refresh_utc: datetime | None = None
        self._raw_orders_cache: tuple[dict[str, Any], ...] = ()
        self._raw_deals_cache: tuple[dict[str, Any], ...] = ()
        self._recent_orders_cache: tuple[BrokerOrder, ...] = ()
        self._recent_deals_cache: tuple[BrokerDeal, ...] = ()
        self._skipped_market_reasons: list[str] = []
        self._last_raw_account: dict[str, Any] | None = None
        self._last_symbol_mapping: dict[str, str] = {}

    def sync_once(self, *, now_utc: datetime) -> SyncOutcome:
        """Chay mot chu ky connect/resync va ghi heartbeat.

        Params:
            now_utc: Thoi diem chuan cho chu ky.

        Returns:
            SyncOutcome voi BrokerState/markets khi thanh cong,
            SyncOutcome rong kem reason khi loi (da degrade health,
            dong client, xoa cache).
        """
        now = now_utc.astimezone(timezone.utc)
        try:
            if not self.connected:
                self.health.begin_connect()
                self._heartbeat(now, "CONNECTING")
                if not self.client.connect():
                    self.connected = False
                    try:
                        self.client.close()
                    except Exception:
                        pass
                    self.health.connection_failed()
                    self._heartbeat(now, "CONNECTION_FAILED")
                    return SyncOutcome(self.health.state, None, None, {}, {}, reason="CONNECTION_FAILED")
                self.connected = True

            self.health.begin_sync()
            self._heartbeat(now, "SYNCING")
            outcome = self._resync(now)
            self.last_mt5_success_utc = now
            self.last_market_time_msc = max((tick.time_msc for tick in outcome.broker_state.ticks), default=None) if outcome.broker_state else None
            blockers = list(outcome.safety.blocking_reasons) if outcome.safety is not None else []
            market_incomplete = (not self.require_market_data) and (bool(self._skipped_market_reasons) or not outcome.markets)
            if market_incomplete:
                heartbeat_reason = (
                    "ACCOUNT_SYNC_ONLY:" + ",".join(self._skipped_market_reasons[:3])
                    if self._skipped_market_reasons else "ACCOUNT_SYNC_ONLY"
                )
                hb_state = HealthState.DEGRADED
            else:
                heartbeat_reason = "SYNC_COMPLETE" if not blockers else "SYNC_BLOCKED:" + ",".join(blockers)
                hb_state = None
            broker = outcome.broker_state
            account = broker.account if broker is not None else None
            if broker is not None:
                inventory = self._exposure_inventory(broker, outcome.symbol_mapping)
            else:
                inventory = None
            self._heartbeat(now, heartbeat_reason, health_state=hb_state, payload={
                "symbols": dict(outcome.symbol_mapping), "blocking_reasons": blockers,
                "account_identity_fingerprint": account.identity_fingerprint if account is not None else None,
                "account_captured_at_utc": account.captured_at_utc.isoformat() if account is not None else None,
                "account_currency": account.currency if account is not None else None,
                "broker_exposure_inventory": inventory,
            })
            return outcome
        except Exception as exc:
            reason = str(exc) or exc.__class__.__name__
            self.health.degrade(reason)
            try:
                self._heartbeat(now, reason)
            except Exception:
                pass
            try:
                self.client.close()
            except Exception:
                pass
            finally:
                self.connected = False
                self._invalidate_caches()
            return SyncOutcome(
                self.health.state,
                None,
                None,
                {},
                dict(self._last_symbol_mapping),
                raw_account=dict(self._last_raw_account) if self._last_raw_account is not None else None,
                reason=reason,
            )

    def close(self) -> None:
        """Dong client, xoa cache va danh dau connection_failed.

        Returns:
            None.
        """
        try:
            self.client.close()
        except Exception:
            pass
        self.connected = False
        self._invalidate_caches()
        self.health.connection_failed()

    def _invalidate_caches(self) -> None:
        self._mapping.clear()
        self._timeframes.clear()
        self._context_timeframes.clear()
        self._last_bars_refresh_utc = None
        self._last_context_refresh_utc = None
        self._context_refresh_error = None
        self._last_history_refresh_utc = None
        self._raw_orders_cache = ()
        self._raw_deals_cache = ()
        self._recent_orders_cache = ()
        self._recent_deals_cache = ()

    def _resync(self, now: datetime) -> SyncOutcome:
        self._skipped_market_reasons = []
        self._last_raw_account = None
        self._last_symbol_mapping = {}
        raw_account = self.client.account_info()
        if not raw_account:
            raise SyncError("ACCOUNT_UNAVAILABLE")
        self._last_raw_account = dict(raw_account)
        # OBSERVE remains usable before the owner explicitly binds an account, but
        # once a persistent binding exists every reconnect/resync must match it.
        assert_account_matches(raw_account, require_binding=False)
        account = account_snapshot(raw_account, captured_at_utc=now)
        identity = (account.login, account.server, account.currency)
        if self._history_account != identity:
            self._invalidate_caches()
            self._history_account = identity

        optional = cast(Any, self.client)
        if not self._mapping:
            symbol_candidates = getattr(optional, "symbol_candidates", None)
            symbol_names = getattr(optional, "symbol_names", None)
            if callable(symbol_candidates):
                available = cast(list[dict[str, Any]], symbol_candidates(self.symbols))
            elif callable(symbol_names):
                available = cast(list[dict[str, Any]], symbol_names())
            else:
                available = self.client.symbols()
            if not available:
                raise SyncError("SYMBOL_LIST_UNAVAILABLE")
            mapping: dict[str, str] = {}
            for base in self.symbols:
                resolved = resolve_account_symbol(base, available, raw_account)
                if resolved is None:
                    raise SyncError(f"SYMBOL_MAPPING_UNRESOLVED:{base}")
                mapping[base] = resolved
            self._mapping = mapping
        mapping = dict(self._mapping)
        self._last_symbol_mapping = dict(mapping)

        constants = self.client.constants()
        required_constants = {
            "M5", "M15", "H1", "H4", "POSITION_TYPE_BUY", "POSITION_TYPE_SELL",
            "SYMBOL_TRADE_MODE_DISABLED", "SYMBOL_ORDER_MARKET",
        }
        required_constants.update(self.history_requirements)
        missing_constants = sorted(required_constants - constants.keys())
        if missing_constants:
            raise SyncError(f"MISSING_MT5_CONSTANTS:{','.join(missing_constants)}")

        timeframe_seconds = {"M5": 300, "M15": 900, "M30": 1800, "H1": 3600, "H4": 14400}
        available_seconds = {"M1": 60, "M5": 300, "M15": 900, "M30": 1800, "H1": 3600, "H4": 14400, "D1": 86400}
        timeframe_seconds.update({tf: available_seconds[tf] for tf in self.history_requirements})
        refresh_bars = (
            not self._timeframes
            or self._last_bars_refresh_utc is None
            or (now - self._last_bars_refresh_utc).total_seconds() >= self.bars_refresh_seconds
        )

        context_config = self.market_context.higher_timeframe_structure if self.market_context is not None else None
        context_enabled = bool(context_config and context_config.enabled)
        refresh_context = bool(
            context_config is not None and context_enabled
            and (
                not self._context_timeframes
                or self._last_context_refresh_utc is None
                or (now - self._last_context_refresh_utc).total_seconds() >= int(context_config.refresh_seconds)
            )
        )
        if refresh_context and context_config is not None:
            try:
                context_names = tuple(context_config.timeframes.keys())
                missing_context_constants = tuple(name for name in context_names if name not in constants)
                if missing_context_constants:
                    raise SyncError(f"CONTEXT_MISSING_MT5_CONSTANTS:{','.join(missing_context_constants)}")
                context_count = max(item.history_bars for item in context_config.timeframes.values()) + 1
                bars_universe_bundle = getattr(optional, "bars_universe_bundle", None)
                if callable(bars_universe_bundle):
                    context_bundle = cast(dict[str, Any], bars_universe_bundle(
                        tuple(mapping.values()),
                        {name: constants[name] for name in context_names},
                        context_count,
                    ))
                else:
                    context_bundle = {
                        actual: {
                            name: self.client.bars(actual, constants[name], context_count)
                            for name in context_names
                        }
                        for actual in mapping.values()
                    }
                staged_context: dict[str, dict[str, Any]] = {}
                for base, actual in mapping.items():
                    raw_by_tf = context_bundle.get(actual) or {}
                    staged_context[base] = {}
                    for name, tf_config in context_config.timeframes.items():
                        rows = tuple(raw_by_tf.get(name) or ())
                        if len(rows) < tf_config.history_bars + 1:
                            raise SyncError(f"CONTEXT_INSUFFICIENT_BARS:{actual}:{name}")
                        staged_context[base][name] = timeframe_snapshot(
                            name,
                            rows[-(tf_config.history_bars + 1):],
                        )
                self._context_timeframes = staged_context
                self._last_context_refresh_utc = now
                self._context_refresh_error = None
            except Exception as exc:
                self._context_refresh_error = str(exc) or exc.__class__.__name__

        contracts = []
        ticks = []
        markets: dict[str, MarketSnapshot] = {}
        universe_bundle = None
        scan_universe_bundle = getattr(optional, "scan_universe_bundle", None)
        if refresh_bars and callable(scan_universe_bundle):
            universe_bundle = cast(dict[str, Any], scan_universe_bundle(
                tuple(mapping.values()),
                {name: constants[name] for name in timeframe_seconds if name in constants},
                self.bars_count,
            ))
            ticks_bundle = getattr(optional, "ticks_bundle", None)
            if callable(ticks_bundle):
                fresh_ticks = cast(dict[str, Any], ticks_bundle(tuple(mapping.values())))
                for actual, raw_tick in fresh_ticks.items():
                    if actual in universe_bundle:
                        universe_bundle[actual]["tick"] = raw_tick
        for base, actual in mapping.items():
            try:
                symbol_now = self.clock().astimezone(timezone.utc)
                universe_row = (universe_bundle or {}).get(actual) or {}
                info = universe_row.get("info") if universe_bundle is not None else self.client.symbol_info(actual)
                if not info:
                    raise SyncError(f"SYMBOL_INFO_UNAVAILABLE:{actual}")
                bundled = universe_row if universe_bundle is not None else None
                scan_bundle = getattr(optional, "scan_bundle", None)
                if bundled is None and refresh_bars and callable(scan_bundle):
                    bundled = cast(dict[str, Any], scan_bundle(
                        actual,
                        {name: constants[name] for name in timeframe_seconds if name in constants},
                        self.bars_count,
                    ))
                raw_tick = bundled.get("tick") if bundled is not None else self.client.tick(actual)
                if not raw_tick:
                    raise SyncError(f"TICK_UNAVAILABLE:{actual}")
                tick = tick_snapshot(raw_tick, symbol=actual, captured_at_utc=symbol_now)
                tick_reference_utc = self.clock().astimezone(timezone.utc)
                tick_age = (tick_reference_utc.timestamp() * 1000 - tick.time_msc) / 1000.0
                if tick_age < -2:
                    raise SyncError(f"CLOCK_DRIFT_FUTURE_TICK:{actual}")
                weekend_closed = is_weekend_market_closed(tick_reference_utc, base)

                trade_mode = int(info.get("trade_mode") or 0)
                order_mode = int(info.get("order_mode") or 0)
                trade_allowed = trade_mode != int(constants["SYMBOL_TRADE_MODE_DISABLED"])
                market_orders_allowed = bool(order_mode & int(constants["SYMBOL_ORDER_MARKET"]))
                if weekend_closed and (
                    tick_age > self.max_tick_age_seconds or not trade_allowed or not market_orders_allowed
                ):
                    contracts.append(symbol_contract(
                        info, symbol=actual, trade_allowed=False,
                        market_orders_allowed=False, session_open=False,
                    ))
                    self._skipped_market_reasons.append(f"WEEKEND_CLOSED:{actual}")
                    continue
                if tick_age > self.max_tick_age_seconds:
                    raise SyncError(f"STALE_TICK:{actual}")
                contract = symbol_contract(
                    info, symbol=actual, trade_allowed=trade_allowed,
                    market_orders_allowed=market_orders_allowed, session_open=trade_allowed and market_orders_allowed,
                )
                if not trade_allowed:
                    raise SyncError(f"SYMBOL_NOT_TRADEABLE:{actual}")
                if not market_orders_allowed:
                    raise SyncError(f"MARKET_ORDERS_NOT_ALLOWED:{actual}")

                if refresh_bars or base not in self._timeframes:
                    timeframes = {}
                    bundled_bars = (bundled or {}).get("bars") or {}
                    for name in sorted(timeframe_seconds, key=timeframe_seconds.__getitem__, reverse=True):
                        if name == "M30" and name not in self.history_requirements and name not in constants:
                            continue
                        rows = bundled_bars.get(name) if bundled is not None else self.client.bars(actual, constants[name], self.bars_count)
                        rows = rows or []
                        required_count = max(51, self.history_requirements.get(name, 50) + 1)
                        if len(rows) < required_count:
                            if name == "M30" and name not in self.history_requirements:
                                continue
                            raise SyncError(f"INSUFFICIENT_BARS:{actual}:{name}")
                        snapshot = timeframe_snapshot(
                            name, rows, point_size=float(info.get("point") or 0) or None
                        )
                        timeframes[name] = replace(snapshot, closed_bars=filter_closed_bars(
                            snapshot.closed_bars, name, symbol_now))
                    self._timeframes[base] = timeframes
                timeframes = self._timeframes[base]
                context_payload: dict[str, Any] = {}
                if context_enabled and context_config is not None and self.market_context is not None:
                    context_timeframes = self._context_timeframes.get(base) or {}
                    if context_timeframes:
                        try:
                            structure = build_higher_timeframe_structure(
                                timeframes=context_timeframes,
                                reference_price=(tick.bid + tick.ask) / 2.0,
                                captured_at_utc=self._last_context_refresh_utc or symbol_now,
                                config=context_config,
                                config_fingerprint=self.market_context.fingerprint,
                            ).to_dict()
                            if self._context_refresh_error:
                                structure["status"] = "STALE_LAST_GOOD"
                                structure["error"] = self._context_refresh_error
                            context_payload["higher_timeframe_structure"] = structure
                        except Exception as exc:
                            context_payload["higher_timeframe_structure"] = {
                                "status": "UNAVAILABLE",
                                "context_only": True,
                                "error": str(exc) or exc.__class__.__name__,
                                "config_fingerprint": self.market_context.fingerprint,
                            }
                    else:
                        context_payload["higher_timeframe_structure"] = {
                            "status": "UNAVAILABLE",
                            "context_only": True,
                            "error": self._context_refresh_error or "NO_HIGHER_TIMEFRAME_DATA",
                            "config_fingerprint": self.market_context.fingerprint,
                        }
                market = market_snapshot(
                    symbol=actual,
                    tick=tick,
                    captured_at_utc=symbol_now,
                    timeframes=timeframes,
                    metadata={"canonical_symbol": base, "broker_symbol": actual},
                    context=context_payload,
                )
                accepted_closures = validate_bar_gaps(market, timeframe_seconds)
                if accepted_closures:
                    from forex_ai.journal.db import log_audit_event
                    for proof in accepted_closures:
                        key = (proof.id, market.symbol)
                        if key in self._closure_logged:
                            continue
                        self._closure_logged.add(key)
                        log_audit_event(
                            self.db_path, event_type="GAP_ACCEPTED_CLOSURE", source="mt5_resync",
                            symbol=market.symbol,
                            payload={"closure_id": proof.id, "reason": proof.reason,
                                     "source": proof.source,
                                     "start_utc": proof.start_utc.isoformat(),
                                     "end_utc": proof.end_utc.isoformat()},
                        )
                contracts.append(contract)
                ticks.append(tick)
                markets[base] = market
            except SyncError as exc:
                if self.require_market_data:
                    raise
                self._skipped_market_reasons.append(str(exc) or exc.__class__.__name__)
                continue
        if refresh_bars:
            self._last_bars_refresh_utc = now

        raw_positions = tuple(self.client.positions())
        positions = tuple(
            broker_position(raw, buy_type=constants["POSITION_TYPE_BUY"], sell_type=constants["POSITION_TYPE_SELL"])
            for raw in raw_positions
        )
        raw_active_orders = tuple(self.client.active_orders())
        pending_orders = tuple(_order(raw) for raw in raw_active_orders)
        refresh_history = self.load_history and (
            self._last_history_refresh_utc is None
            or (now - self._last_history_refresh_utc).total_seconds() >= self.history_refresh_seconds
        )
        history_window = None
        if refresh_history:
            start_ts = math.floor(now.timestamp() - self.history_lookback_seconds)
            # Ask for the whole second *after* a fractional capture, not just
            # stamp a rounded-up end on an incomplete response. Never claim an
            # endpoint the clock has not yet reached; the next refresh can fill it.
            end_ts = math.ceil(now.timestamp())
            remaining = end_ts - self.clock().timestamp()
            if self.exact_history and 0 < remaining <= 1:
                time.sleep(remaining)
            end_ts = min(end_ts, math.floor(self.clock().timestamp()))
            self._raw_orders_cache = tuple(self.client.history_orders(start_ts, end_ts))
            self._raw_deals_cache = tuple(self.client.history_deals(start_ts, end_ts))
            self._recent_orders_cache = tuple(_order(raw) for raw in self._raw_orders_cache)
            self._recent_deals_cache = tuple(_deal(raw) for raw in self._raw_deals_cache if _is_trade_deal(raw))
            self._last_history_refresh_utc = now
            if self.exact_history or self.history_lookback_seconds >= 7 * 86400:
                history_window = (start_ts, end_ts)
        confirmed = self.client.account_info() or {}
        if tuple(confirmed.get(key) for key in ("login", "server", "currency")) != identity:
            raise SyncError("ACCOUNT_CHANGED_DURING_BROKER_CAPTURE")
        raw_orders = self._raw_orders_cache
        raw_deals = self._raw_deals_cache
        recent_orders = self._recent_orders_cache
        recent_deals = self._recent_deals_cache

        broker_state = BrokerState(
            account=account, contracts=tuple(contracts), ticks=tuple(ticks), positions=positions,
            pending_orders=pending_orders, recent_orders=recent_orders, recent_deals=recent_deals,
            reconciled_at_utc=now,
        )
        safety = self.health.complete_sync(broker_state)
        return SyncOutcome(
            self.health.state, safety, broker_state, markets, mapping,
            raw_account=dict(raw_account), raw_positions=raw_positions, raw_orders=raw_orders, raw_deals=raw_deals,
            reason="HEALTHY" if safety.reconciled else ",".join(safety.blocking_reasons),
            history_window=history_window,
        )

    def _exposure_inventory(self, broker: BrokerState, mapping: Mapping[str, str]) -> dict[str, Any]:
        inventory: dict[str, Any] = {"positions": len(broker.positions), "pending_orders": len(broker.pending_orders)}
        if not self.capture_portfolio:
            return inventory
        from dataclasses import asdict
        from decimal import Decimal

        from forex_ai.config import load_risk_profile
        from forex_ai.risk.broker_engine import RiskContext
        from forex_ai.risk.exposure_capacity import build_capacity_evidence
        from forex_ai.runtime.risk_context import broker_exposure_inputs

        inventory.update(pricing_attempted=True, account=broker.account.model_dump(mode="json"))
        try:
            profile = load_risk_profile()
            existing, pending, ids = broker_exposure_inputs(broker)
            pricing = cast(Any, self.client)
            constants = self.client.constants() if ids else {}

            def calc_profit(side: str, symbol: str, volume: Decimal, entry: Decimal, stop: Decimal) -> Decimal:
                value = pricing.order_calc_profit(constants[f"ORDER_TYPE_{side}"], symbol, float(volume), float(entry), float(stop))
                return Decimal(str(value))

            evidence = build_capacity_evidence(
                account=broker.account, profile=profile,
                context=RiskContext(existing_positions=existing, pending_exposures=pending, active_intent_ids=ids),
                calc_profit=calc_profit, symbol_aliases={actual: base for base, actual in mapping.items()},
            )
            if ids:
                confirmed = self.client.account_info() or {}
                if (confirmed.get("login"), confirmed.get("server"), confirmed.get("currency")) != (
                    broker.account.login, broker.account.server, broker.account.currency,
                ):
                    raise SyncError("ACCOUNT_CHANGED_DURING_BROKER_PRICING")
            inventory.update(profile_fingerprint=profile.fingerprint, exposures=[asdict(item) for item in evidence.exposures])
        except SyncError:
            raise
        except (ValueError, KeyError, OSError, RuntimeError):
            # Inventory remains useful for drain, but unpriced is not zero risk.
            pass
        return inventory

    def _heartbeat(
        self,
        now: datetime,
        reason: str,
        *,
        payload: dict[str, Any] | None = None,
        health_state: HealthState | None = None,
    ) -> None:
        heartbeat = RuntimeHeartbeat(
            timestamp_utc=now, health_state=health_state or self.health.state, reason=reason,
            last_mt5_success_utc=self.last_mt5_success_utc, last_market_time_msc=self.last_market_time_msc,
            last_journal_success_utc=self.last_journal_success_utc, payload=payload,
        )
        persist_heartbeat(self.db_path, heartbeat)
        self.last_journal_success_utc = now
