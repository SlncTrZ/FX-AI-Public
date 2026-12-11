"""Realistic Event-Driven Backtesting Engine — Micro-path intra-bar stepping and realistic friction.
Wing: code | Topic: realistic_engine | Updated: 2026-10-28 12:05
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable, Iterable, List, Optional, Sequence

from forex_ai.research.models.dynamic_spread import DynamicSpreadModel
from forex_ai.research.models.simulated_account import SimulatedBrokerAccount
from forex_ai.research.models.slippage_impact import SlippageModel
from forex_ai.risk.tiered_compound import TieredCompoundRiskEngine
from forex_ai.strategy.contracts import CandidateEnvelope, Candle, MarketSnapshot, StrategyConfig, StrategyResult

UTC = timezone.utc
StrategyCallable = Callable[[MarketSnapshot, StrategyConfig, datetime], StrategyResult]


@dataclass(frozen=True)
class RealisticTradeRecord:
    candidate_id: str
    symbol: str
    strategy_id: str
    side: str
    entry_time_utc: datetime
    exit_time_utc: datetime
    entry_price: float
    exit_price: float
    stop_loss: float
    take_profit: float
    volume: float
    net_pnl: float
    gross_pnl: float
    spread_cost: float
    slippage_cost: float
    commission_cost: float
    swap_cost: float
    exit_reason: str
    initial_risk_amount: float = 0.0

    @property
    def realized_r(self) -> float:
        return self.net_pnl / self.initial_risk_amount if self.initial_risk_amount > 0 else 0.0


@dataclass(frozen=True)
class RealisticBacktestReport:
    initial_balance: float
    final_balance: float
    total_net_pnl: float
    total_trades: int
    winning_trades: int
    losing_trades: int
    win_rate_pct: float
    profit_factor: float
    max_drawdown_amount: float
    max_drawdown_pct: float
    total_spread_cost: float
    total_slippage_cost: float
    total_commission_cost: float
    total_swap_cost: float
    trades: tuple[RealisticTradeRecord, ...]


class RealisticEventEngine:
    """Engine mô phỏng khớp lệnh thực tế có giải quyết Intra-bar Path Ambiguity."""

    def __init__(
        self,
        strategy: StrategyCallable,
        config: StrategyConfig,
        initial_balance: float = 10_000.0,
        leverage: float = 100.0,
        spread_model: Optional[DynamicSpreadModel] = None,
        slippage_model: Optional[SlippageModel] = None,
        use_tiered_sizing: bool = False,
        max_active_orders: int = 1,
        max_risk_per_trade_pct: float | None = None,
        max_total_open_risk_pct: float | None = None,
        max_drawdown_pct: float | None = None,
    ):
        if max_active_orders < 1:
            raise ValueError("max_active_orders must be positive")
        for cap in (max_risk_per_trade_pct, max_total_open_risk_pct, max_drawdown_pct):
            if cap is not None and (not math.isfinite(cap) or not 0 < cap <= 100):
                raise ValueError("risk caps must be finite percentages in (0, 100]")
        self.strategy = strategy
        self.config = config
        self.initial_balance: float = initial_balance
        self.use_tiered_sizing: bool = use_tiered_sizing
        self.max_active_orders: int = max_active_orders
        self.risk_cap = max_risk_per_trade_pct
        self.open_risk_cap = max_total_open_risk_pct
        self.drawdown_cap = max_drawdown_pct
        self.entry_frozen = False
        self.entry_candidates = 0
        self.entry_rejections: dict[str, int] = {}
        self.candidate_records: list[dict[str, Any]] = []
        self.order_records: list[dict[str, Any]] = []
        self.account = SimulatedBrokerAccount(initial_balance=initial_balance, leverage=leverage)
        self.tiered_engine = TieredCompoundRiskEngine(Decimal(str(self.initial_balance)))
        self.spread_model = spread_model or DynamicSpreadModel()
        self.slippage_model = slippage_model or SlippageModel()
        self.closed_trades: List[RealisticTradeRecord] = []
        self._protective_clock: dict[str, datetime] = {}
        self.peak_balance: float = initial_balance
        self.max_drawdown: float = 0.0
        self.max_drawdown_pct: float = 0.0

    def _generate_synthetic_path(self, bar: Candle) -> list[float]:
        """Tái hiện chuỗi giá vi mô trong nến:
        - Bullish: Open -> Low -> High -> Close
        - Bearish: Open -> High -> Low -> Close
        """
        if bar.close >= bar.open:
            return [bar.open, bar.low, bar.high, bar.close]
        return [bar.open, bar.high, bar.low, bar.close]

    def process_snapshot(
        self,
        snapshot: MarketSnapshot,
        clock_utc: datetime,
        sub_bars: Optional[Sequence[Candle]] = None,
        is_news_window: bool = False,
    ) -> None:
        symbol = snapshot.symbol
        time_utc = clock_utc.astimezone(UTC)

        # 1. Cập nhật Swap qua đêm
        self.account.process_daily_rollover(time_utc, {symbol: {"long": -5.0, "short": 1.0}})

        # 2. Tính toán spread hiện tại
        historical_bid_bars = snapshot.metadata.get("source") == "mt5_broker_history"
        current_spread = (snapshot.ask - snapshot.bid if historical_bid_bars else
                          self.spread_model.calculate_spread(symbol, time_utc, is_news_window=is_news_window))
        half_spread = current_spread / 2.0
        mid_price = (snapshot.bid + snapshot.ask) / 2.0
        effective_bid = mid_price - half_spread
        effective_ask = mid_price + half_spread
        price_dict = {symbol: {"bid": effective_bid, "ask": effective_ask}}

        # 3. Kiểm tra Stop Out cưỡng chế
        stop_outs = self.account.check_stop_out(price_dict)
        while stop_outs:
            pid = stop_outs[0]
            pos = self.account.positions.get(pid)
            if pos:
                quotes = price_dict.get(pos.symbol, {"bid": pos.open_price, "ask": pos.open_price})
                exit_p = quotes["bid" if pos.side == "BUY" else "ask"]
                commission = self.account.commission_rate * pos.volume * 2.0
                net_pnl = self.account.close_position(pid, exit_p, time_utc) - commission / 2
                conversion = exit_p if "JPY" in pos.symbol.upper() else 1.0
                self.closed_trades.append(
                    RealisticTradeRecord(
                        candidate_id=pid,
                        symbol=pos.symbol,
                        strategy_id="SYSTEM",
                        side=pos.side,
                        entry_time_utc=pos.open_time_utc,
                        exit_time_utc=time_utc,
                        entry_price=pos.open_price,
                        exit_price=exit_p,
                        stop_loss=pos.stop_loss,
                        take_profit=pos.take_profit,
                        volume=pos.volume,
                        net_pnl=net_pnl,
                        gross_pnl=net_pnl + commission - pos.accumulated_swap,
                        spread_cost=(quotes["ask"] - quotes["bid"]) * pos.volume * pos.contract_size / conversion,
                        slippage_cost=0.0,
                        commission_cost=commission,
                        swap_cost=pos.accumulated_swap,
                        exit_reason="STOP_OUT",
                        initial_risk_amount=abs(pos.open_price-pos.stop_loss)*pos.volume*pos.contract_size/(pos.open_price if "JPY" in pos.symbol.upper() else 1),
                    )
                )

            stop_outs = self.account.check_stop_out(price_dict)

        # 4. Kiểm tra các lệnh đang mở trên thanh nến hiện tại
        tf_name = str(self.config.parameters.get("decision_timeframe", "M5"))
        primary_tf = (
            snapshot.timeframes.get(tf_name)
            or snapshot.timeframes.get("M5")
            or snapshot.timeframes.get("M15")
            or snapshot.timeframes.get("M30")
            or snapshot.timeframes.get("H1")
            or (next(iter(snapshot.timeframes.values())) if snapshot.timeframes else None)
        )
        latest_bar = primary_tf.closed_bars[-1] if primary_tf and primary_tf.closed_bars else None

        # Protective execution follows the smallest available timeframe, not the
        # strategy decision timeframe. Do not replay bars preceding position entry.
        durations = {"M1": 60, "M5": 300, "M15": 900, "M30": 1800, "H1": 3600, "H4": 14400}
        execution_tf = min(
            (tf for tf in snapshot.timeframes.values() if tf.closed_bars),
            key=lambda tf: durations.get(tf.timeframe, 86400), default=None,
        )
        execution_bars = tuple(sub_bars) if sub_bars else (execution_tf.closed_bars if execution_tf else ())
        bar_seconds = durations.get(execution_tf.timeframe, 300) if execution_tf else 300
        if execution_bars and self.account.positions:

            for pid, pos in list(self.account.positions.items()):
                if pos.symbol != symbol:
                    continue

                previous_bar = self._protective_clock.get(pid)
                eligible_bars = [bar for bar in execution_bars
                                 if bar.time_utc >= pos.open_time_utc
                                 and (previous_bar is None or bar.time_utc > previous_bar)
                                 and (bar.time_utc < time_utc if sub_bars else
                                      bar.time_utc + timedelta(seconds=bar_seconds) <= time_utc)]
                if not historical_bid_bars and previous_bar is None:
                    # Legacy synthetic snapshots label their latest bar at the
                    # update clock rather than its start; preserve that contract.
                    eligible_bars += [bar for bar in execution_bars
                                      if bar.time_utc == time_utc and bar.time_utc >= pos.open_time_utc]
                eligible_bars.sort(key=lambda bar: bar.time_utc)
                if eligible_bars:
                    self._protective_clock[pid] = eligible_bars[-1].time_utc
                path_points = [(bar, price) for bar in eligible_bars for price in self._generate_synthetic_path(bar)]
                exit_time = time_utc
                exit_triggered = False
                exit_price = 0.0
                reason = ""

                # Duyệt tuần tự qua vi cấu trúc lộ trình giá
                for point_index, (path_bar, price_point) in enumerate(path_points):
                    exit_time = min(time_utc, path_bar.time_utc + timedelta(seconds=bar_seconds))
                    # Each synthetic candle starts with a discontinuous opening
                    # quote; its remaining segments cross stop levels continuously.
                    is_opening = point_index % 4 == 0
                    if pos.side == "BUY":
                        bid_point = price_point if historical_bid_bars else price_point - half_spread
                        if bid_point <= pos.stop_loss:
                            exit_triggered = True
                            # Trượt giá âm cho Stop Loss
                            slip = self.slippage_model.calculate_slippage(symbol, "STOP", pos.volume)
                            exit_price = (bid_point if is_opening else pos.stop_loss) - slip
                            reason = "STOP_LOSS"
                            break
                        elif bid_point >= pos.take_profit:
                            exit_triggered = True
                            # Take profit limit order
                            slip = self.slippage_model.calculate_slippage(symbol, "LIMIT", pos.volume)
                            exit_price = pos.take_profit - min(slip, 0.0)
                            reason = "TAKE_PROFIT"
                            break
                    else:
                        ask_point = price_point + (current_spread if historical_bid_bars else half_spread)
                        if ask_point >= pos.stop_loss:
                            exit_triggered = True
                            slip = self.slippage_model.calculate_slippage(symbol, "STOP", pos.volume)
                            exit_price = (ask_point if is_opening else pos.stop_loss) + slip
                            reason = "STOP_LOSS"
                            break
                        elif ask_point <= pos.take_profit:
                            exit_triggered = True
                            slip = self.slippage_model.calculate_slippage(symbol, "LIMIT", pos.volume)
                            exit_price = pos.take_profit + min(slip, 0.0)
                            reason = "TAKE_PROFIT"
                            break

                if exit_triggered:
                    contract_size = pos.contract_size
                    if "JPY" in pos.symbol.upper():
                        gross = ((exit_price - pos.open_price if pos.side == "BUY" else pos.open_price - exit_price) * pos.volume * contract_size) / exit_price
                        spread_c = (current_spread * pos.volume * contract_size) / exit_price
                        slip_c = (abs(exit_price - (pos.stop_loss if reason == "STOP_LOSS" else pos.take_profit)) * pos.volume * contract_size) / exit_price
                    else:
                        gross = (exit_price - pos.open_price if pos.side == "BUY" else pos.open_price - exit_price) * pos.volume * contract_size
                        spread_c = current_spread * pos.volume * contract_size
                        slip_c = abs(exit_price - (pos.stop_loss if reason == "STOP_LOSS" else pos.take_profit)) * pos.volume * contract_size

                    comm = self.account.commission_rate * pos.volume * 2.0
                    net_pnl = self.account.close_position(pid, exit_price, exit_time) - self.account.commission_rate * pos.volume
                    self.closed_trades.append(
                        RealisticTradeRecord(
                            candidate_id=pid,
                            symbol=pos.symbol,
                            strategy_id=self.config.version.strategy_id,
                            side=pos.side,
                            entry_time_utc=pos.open_time_utc,
                            exit_time_utc=exit_time,
                            entry_price=pos.open_price,
                            exit_price=exit_price,
                            stop_loss=pos.stop_loss,
                            take_profit=pos.take_profit,
                            volume=pos.volume,
                            net_pnl=net_pnl,
                            gross_pnl=gross,
                            spread_cost=spread_c,
                            slippage_cost=slip_c,
                            commission_cost=comm,
                            swap_cost=pos.accumulated_swap,
                            exit_reason=reason,
                            initial_risk_amount=abs(pos.open_price-pos.stop_loss)*pos.volume*pos.contract_size/(pos.open_price if "JPY" in pos.symbol.upper() else 1),
                        )
                    )

        # 5. Đánh giá chiến lược để sinh tín hiệu mới
        equity_before_entry = self.account.get_equity(price_dict)
        self.peak_balance = max(self.peak_balance, equity_before_entry)
        if self.drawdown_cap is not None and equity_before_entry <= self.peak_balance * (1 - self.drawdown_cap / 100):
            self.entry_frozen = True

        result = self.strategy(snapshot, self.config, time_utc)
        candidate = result.candidate
        if candidate:
            self.entry_candidates += 1
            raw_risk = abs(candidate.reference_entry - candidate.stop_loss)
            self.candidate_records.append({
                "candidate_id": candidate.candidate_id,
                "timestamp_utc": time_utc.isoformat(),
                "symbol": symbol,
                "strategy_id": self.config.version.strategy_id,
                "side": candidate.side,
                "reference_entry": candidate.reference_entry,
                "stop_loss": candidate.stop_loss,
                "take_profit": candidate.take_profit,
                "decision_timeframe": getattr(candidate, "decision_timeframe", tf_name),
                "raw_risk_dist": raw_risk,
                "reason_codes": list(result.evidence.reason_codes) if result.evidence else [],
            })

            rejection_reason = None
            if candidate.candidate_id in self.account.positions:
                rejection_reason = "POSITION_ALREADY_OPEN"
            elif self.entry_frozen:
                rejection_reason = "DRAWDOWN_FROZEN"
            elif len(self.account.positions) >= self.max_active_orders:
                rejection_reason = "MAX_ORDERS_REACHED"

            if rejection_reason is not None:
                self.entry_rejections[rejection_reason] = self.entry_rejections.get(rejection_reason, 0) + 1
                self.order_records.append({
                    "order_id": f"ord_{len(self.order_records)+1:06d}",
                    "candidate_id": candidate.candidate_id,
                    "timestamp_utc": time_utc.isoformat(),
                    "symbol": symbol,
                    "side": candidate.side,
                    "status": "REJECTED",
                    "rejection_reason": rejection_reason,
                    "requested_volume": 0.0,
                    "actual_entry": 0.0,
                    "stop_loss": candidate.stop_loss,
                    "take_profit": candidate.take_profit,
                    "initial_risk_amount": 0.0,
                })
            else:
                if self.use_tiered_sizing:
                    current_eq = self.account.get_equity(price_dict)
                    tiered_eval = self.tiered_engine.evaluate_budget(Decimal(str(max(0.0, current_eq))))
                    risk_budget = float(tiered_eval.risk_budget)
                    if self.risk_cap is not None:
                        risk_budget = min(risk_budget, current_eq * self.risk_cap / 100)
                    entry_ref = candidate.reference_entry if candidate.reference_entry > 0 else (effective_ask if candidate.side == "BUY" else effective_bid)
                    risk_dist = abs(entry_ref - candidate.stop_loss)
                    contract_size = self.account.get_contract_size(symbol)
                    if "JPY" in symbol.upper():
                        loss_per_lot = (risk_dist * contract_size) / entry_ref
                    else:
                        loss_per_lot = risk_dist * contract_size
                    if loss_per_lot > 0:
                        raw_vol = risk_budget / loss_per_lot
                        volume = max(0.01, min(100.0, math.floor(raw_vol * 100.0) / 100.0))
                    else:
                        volume = 0.01
                else:
                    volume = 0.01  # Kích thước lot tiêu chuẩn (Canary baseline)
                entry_slip = self.slippage_model.calculate_slippage(symbol, "MARKET", volume)
                actual_entry = (effective_ask + entry_slip) if candidate.side == "BUY" else (effective_bid - entry_slip)

                entry_risk = abs(actual_entry - candidate.stop_loss) * volume * self.account.get_contract_size(symbol)
                if "JPY" in symbol.upper():
                    entry_risk /= actual_entry
                open_risk = sum(abs(pos.open_price - pos.stop_loss) * pos.volume * pos.contract_size / (pos.open_price if "JPY" in pos.symbol.upper() else 1) for pos in self.account.positions.values())
                within_trade = self.risk_cap is None or entry_risk <= equity_before_entry * self.risk_cap / 100
                within_total = self.open_risk_cap is None or open_risk + entry_risk <= equity_before_entry * self.open_risk_cap / 100
                can_open_margin = self.account.can_open(symbol, volume, actual_entry, price_dict)

                order_rej = None
                if not within_trade:
                    order_rej = "TRADE_RISK_CAP"
                elif not within_total:
                    order_rej = "TOTAL_RISK_CAP"
                elif not can_open_margin:
                    order_rej = "INSUFFICIENT_MARGIN"

                entry_risk_budget = risk_budget if self.use_tiered_sizing else (equity_before_entry * (self.risk_cap or 1.0) / 100.0)
                entry_level = self.tiered_engine.calculate_level(Decimal(str(equity_before_entry))) if self.use_tiered_sizing else 0
                symbol_contract_size = self.account.get_contract_size(symbol)

                if order_rej is not None:
                    self.entry_rejections[order_rej] = self.entry_rejections.get(order_rej, 0) + 1
                    self.order_records.append({
                        "order_id": f"ord_{len(self.order_records)+1:06d}",
                        "candidate_id": candidate.candidate_id,
                        "timestamp_utc": time_utc.isoformat(),
                        "symbol": symbol,
                        "side": candidate.side,
                        "status": "REJECTED",
                        "rejection_reason": order_rej,
                        "requested_volume": volume,
                        "actual_entry": actual_entry,
                        "stop_loss": candidate.stop_loss,
                        "take_profit": candidate.take_profit,
                        "initial_risk_amount": entry_risk,
                        "equity_before_entry": equity_before_entry,
                        "risk_budget": entry_risk_budget,
                        "level": entry_level,
                        "contract_size": symbol_contract_size,
                    })
                else:
                    self.account.open_position(
                        position_id=candidate.candidate_id,
                        symbol=symbol,
                        side=candidate.side,
                        volume=volume,
                        entry_price=actual_entry,
                        time_utc=time_utc,
                        stop_loss=candidate.stop_loss,
                        take_profit=candidate.take_profit,
                    )
                    self.order_records.append({
                        "order_id": f"ord_{len(self.order_records)+1:06d}",
                        "candidate_id": candidate.candidate_id,
                        "timestamp_utc": time_utc.isoformat(),
                        "symbol": symbol,
                        "side": candidate.side,
                        "status": "FILLED",
                        "rejection_reason": None,
                        "requested_volume": volume,
                        "actual_entry": actual_entry,
                        "stop_loss": candidate.stop_loss,
                        "take_profit": candidate.take_profit,
                        "initial_risk_amount": entry_risk,
                        "equity_before_entry": equity_before_entry,
                        "risk_budget": entry_risk_budget,
                        "level": entry_level,
                        "contract_size": symbol_contract_size,
                    })

        # 6. Cập nhật số liệu Drawdown
        current_eq = self.account.get_equity(price_dict)
        if current_eq > self.peak_balance:
            self.peak_balance = current_eq
        dd = self.peak_balance - current_eq
        dd_pct = (dd / self.peak_balance * 100.0) if self.peak_balance > 0 else 0.0
        if dd > self.max_drawdown:
            self.max_drawdown = dd
        if dd_pct > self.max_drawdown_pct:
            self.max_drawdown_pct = dd_pct

    def generate_report(self, initial_balance: Optional[float] = None) -> RealisticBacktestReport:
        init_bal = initial_balance if initial_balance is not None else self.initial_balance
        total = len(self.closed_trades)
        wins = sum(1 for t in self.closed_trades if t.net_pnl > 0)
        losses = sum(1 for t in self.closed_trades if t.net_pnl < 0)
        win_rate = (wins / total * 100.0) if total > 0 else 0.0

        gross_win = sum(t.net_pnl for t in self.closed_trades if t.net_pnl > 0)
        gross_loss = abs(sum(t.net_pnl for t in self.closed_trades if t.net_pnl < 0))
        pf = (gross_win / gross_loss) if gross_loss > 0 else (999.0 if gross_win > 0 else 0.0)

        return RealisticBacktestReport(
            initial_balance=init_bal,
            final_balance=self.account.balance,
            total_net_pnl=self.account.balance - init_bal,
            total_trades=total,
            winning_trades=wins,
            losing_trades=losses,
            win_rate_pct=win_rate,
            profit_factor=pf,
            max_drawdown_amount=self.max_drawdown,
            max_drawdown_pct=self.max_drawdown_pct,
            total_spread_cost=sum(t.spread_cost for t in self.closed_trades),
            total_slippage_cost=sum(t.slippage_cost for t in self.closed_trades),
            total_commission_cost=sum(t.commission_cost for t in self.closed_trades),
            total_swap_cost=sum(t.swap_cost for t in self.closed_trades),
            trades=tuple(self.closed_trades),
        )
