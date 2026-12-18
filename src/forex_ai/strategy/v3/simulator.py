"""Strategy V3 SHADOW Virtual Execution Simulator.

Tracks hypothetical orders, fills, outcomes, and PnL completely isolated
from live broker order execution and real MT5 deal records.
"""
from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from forex_ai.journal.db import log_audit_event, read_session, session, write_session
from forex_ai.mt5.contracts import SymbolContract
from forex_ai.strategy.contracts import CandidateEnvelope, Candle
from forex_ai.strategy.partial_reduction import volume_on_grid

UTC = timezone.utc
TERMINAL_SHADOW_STATUSES = frozenset({
    "CLOSED_TP", "CLOSED_SL", "CLOSED_BE", "CLOSED_TIME", "CLOSED_GAP",
    "EXPIRED", "CLOSED_PIN_CHANGED",
})
PROTECTED_STOP_STATUSES = frozenset({"CLOSED_SL", "CLOSED_GAP", "CLOSED_BE", "EXPIRED"})


def scope_id_for(account_fingerprint: str, instance_id: str,
                 config_fingerprint: str, decision_timeframe: str) -> str:
    """Stable SHADOW scope identity: account + instance + config pin + timeframe."""
    return hashlib.sha256(json.dumps(
        (account_fingerprint, instance_id, config_fingerprint, decision_timeframe)
    ).encode()).hexdigest()


def _stale_shadow_rows(
    con,
    *,
    account_fingerprint: str,
    known_scopes: Iterable[tuple[str, str, str]],
    include_absent_instances: bool,
) -> list[Any]:
    """Read-only selection of OPEN rows bound to a replaced pin/scope."""
    from forex_ai.strategy.config import VALID_TIMEFRAMES

    scopes = tuple(known_scopes)
    valid = {
        scope_id_for(account_fingerprint, instance_id, config_fingerprint, timeframe)
        for instance_id, config_fingerprint, timeframe in scopes
    }
    known_instances = {instance_id for instance_id, _, _ in scopes}
    rows = con.execute(
        "SELECT candidate_id, instance_id, strategy_id, symbol, config_fingerprint, scope_id "
        "FROM shadow_simulated_trades_v1 WHERE status='OPEN' ORDER BY scope_id, candidate_id"
    ).fetchall()
    stale: list[Any] = []
    for row in rows:
        scope = row["scope_id"]
        if scope in valid:
            continue
        if not include_absent_instances and row["instance_id"] not in known_instances:
            continue
        if not any(
            scope_id_for(account_fingerprint, row["instance_id"],
                         row["config_fingerprint"], timeframe) == scope
            for timeframe in VALID_TIMEFRAMES
        ):
            continue
        stale.append(row)
    return stale


def inventory_stale_shadow_scopes(
    db_path: Path,
    *,
    account_fingerprint: str,
    known_scopes: Iterable[tuple[str, str, str]],
    include_absent_instances: bool = True,
) -> list[dict[str, Any]]:
    """Report OPEN SHADOW scopes replaced by a pin/config change without mutating rows."""
    path = Path(db_path)
    if not path.is_file():
        return []
    with read_session(path) as con:
        if con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='shadow_simulated_trades_v1'"
        ).fetchone() is None:
            return []
        rows = _stale_shadow_rows(
            con, account_fingerprint=account_fingerprint, known_scopes=known_scopes,
            include_absent_instances=include_absent_instances,
        )
    return [{
        "candidate_id": row["candidate_id"],
        "instance_id": row["instance_id"],
        "strategy_id": row["strategy_id"],
        "symbol": row["symbol"],
        "config_fingerprint": row["config_fingerprint"],
        "scope_id": row["scope_id"],
        "status": "OPEN",
    } for row in rows]


STALE_INVENTORY_EVENT = "SHADOW_STALE_SCOPE_INVENTORY"


def record_stale_shadow_scope_inventory(
    db_path: Path,
    *,
    account_fingerprint: str,
    known_scopes: Iterable[tuple[str, str, str]],
    include_absent_instances: bool = True,
) -> list[dict[str, Any]]:
    """Audit stale OPEN SHADOW scopes read-only and idempotently.

    A replaced pin/config scope must not rebind an old virtual position and
    must not close or reassign it automatically. Stale rows stay OPEN and are
    reported as inventory only; one audit record per account/scope/candidate
    is written, and repeated scans never duplicate it or mutate the position.
    """
    path = Path(db_path)
    inventory = inventory_stale_shadow_scopes(
        path, account_fingerprint=account_fingerprint, known_scopes=known_scopes,
        include_absent_instances=include_absent_instances,
    )
    if not inventory or not path.is_file():
        return inventory
    entity_ids = [f"{item['scope_id']}:{item['candidate_id']}" for item in inventory]
    with read_session(path) as con:
        if con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='audit_events'"
        ).fetchone() is None:
            return inventory
        placeholders = ",".join("?" for _ in entity_ids)
        existing = {
            row["entity_id"] for row in con.execute(
                f"SELECT entity_id FROM audit_events WHERE event_type=? AND entity_id IN ({placeholders})",
                (STALE_INVENTORY_EVENT, *entity_ids),
            )
        }
    for item, entity_id in zip(inventory, entity_ids):
        if entity_id in existing:
            continue
        log_audit_event(
            path,
            event_type=STALE_INVENTORY_EVENT,
            source="shadow_simulator",
            symbol=item["symbol"],
            entity_id=entity_id,
            payload={
                **item,
                "status": "OPEN",
                "reason": "SHADOW_PIN_OR_SCOPE_CHANGED",
                "read_only": True,
                "intervenes_positions": False,
                "intervenes_risk": False,
                "affects_pnl_or_slots": False,
            },
        )
    return inventory


@dataclass(frozen=True)
class VirtualTrade:
    """Hypothetical trade tracked in SHADOW mode."""

    candidate_id: str
    instance_id: str
    strategy_id: str
    symbol: str
    side: str
    entry_price: float
    sl_price: float
    tp_price: float
    volume: float
    status: str  # OPEN | CLOSED_TP | CLOSED_SL | CLOSED_BE | CLOSED_TIME | EXPIRED
    opened_at_utc: str
    expires_at_utc: str | None
    closed_at_utc: str | None
    close_price: float | None
    pnl_gross: float | None
    pnl_net: float | None
    config_fingerprint: str


class ShadowSimulator:
    """Virtual execution engine for Strategy V3 in SHADOW mode."""

    def __init__(self, db_path: Path, *, account_fingerprint: str | None = None,
                 instance_id: str | None = None, config_fingerprint: str | None = None,
                 decision_timeframe: str | None = None, calc_profit: Any = None,
                 strategy_id: str | None = None,
                 exit_planner: Callable[..., tuple[str, Decimal | None, str]] | None = None,
                 conservative_fee_per_lot: Decimal | None = None) -> None:
        self.db_path = db_path
        self.calc_profit = calc_profit
        self.conservative_fee_per_lot = conservative_fee_per_lot
        scope = (account_fingerprint, instance_id, config_fingerprint, decision_timeframe)
        if any(scope) and not all(scope):
            raise ValueError("SHADOW_SCOPE_INCOMPLETE")
        self.scope = scope
        self.scope_id = (
            scope_id_for(account_fingerprint, instance_id, config_fingerprint, decision_timeframe)
            if account_fingerprint and instance_id and config_fingerprint and decision_timeframe
            else None
        )
        if exit_planner is not None and not (self.scope_id and strategy_id and callable(exit_planner)):
            raise ValueError('SHADOW_EXIT_SCOPE_REQUIRED')
        self.exit_planner = exit_planner
        self.strategy_id = strategy_id
        self.table = "shadow_simulated_trades_v1" if self.scope_id else "shadow_trades_v3"
        with session(db_path) as con:
            con.execute("""CREATE TABLE IF NOT EXISTS shadow_simulated_trades_v1 (
                candidate_id TEXT NOT NULL, instance_id TEXT NOT NULL, strategy_id TEXT NOT NULL,
                symbol TEXT NOT NULL, side TEXT NOT NULL, entry_price REAL NOT NULL,
                sl_price REAL NOT NULL, tp_price REAL NOT NULL, volume REAL NOT NULL,
                status TEXT NOT NULL, opened_at_utc TEXT NOT NULL, expires_at_utc TEXT,
                closed_at_utc TEXT, close_price REAL, pnl_gross REAL, pnl_net REAL,
                config_fingerprint TEXT NOT NULL, scope_id TEXT NOT NULL,
                PRIMARY KEY(scope_id,candidate_id))""")
            con.execute("""CREATE TABLE IF NOT EXISTS shadow_simulation_watermarks_v1 (
                scope_id TEXT NOT NULL, symbol TEXT NOT NULL, last_bar TEXT,
                unavailable_reason TEXT, PRIMARY KEY(scope_id,symbol))""")
            con.execute("""CREATE TABLE IF NOT EXISTS shadow_partial_close_steps_v1 (
                scope_id TEXT NOT NULL, candidate_id TEXT NOT NULL, step_id TEXT NOT NULL,
                price TEXT NOT NULL, volume TEXT NOT NULL, filled_at_utc TEXT,
                PRIMARY KEY(scope_id,candidate_id,step_id))""")
            con.execute("""CREATE TABLE IF NOT EXISTS shadow_exit_plans_v1 (
                scope_id TEXT NOT NULL, candidate_id TEXT NOT NULL, current_sl REAL NOT NULL,
                applied_at_utc TEXT NOT NULL, reason TEXT NOT NULL,
                PRIMARY KEY(scope_id,candidate_id))""")
            con.execute("""CREATE TABLE IF NOT EXISTS shadow_exit_management_v1 (
                scope_id TEXT NOT NULL, candidate_id TEXT NOT NULL, managed INTEGER NOT NULL CHECK(managed IN (0,1)),
                PRIMARY KEY(scope_id,candidate_id))""")

    def open_virtual_trade(
        self,
        candidate: CandidateEnvelope,
        *,
        volume: float | None = None,
        spread_slippage_pips: float = 0.0,
        partial_close_steps: tuple[tuple[str, str, str], ...] = (),
        partial_close_contract: SymbolContract | None = None,
        original_risk_anchor: tuple[Decimal, Decimal] | None = None,
    ) -> bool:
        """Register a new virtual position if not already recorded (idempotent)."""
        if volume is None or isinstance(volume, bool) or not math.isfinite(volume) or volume <= 0:
            raise ValueError("SHADOW_SIZING_UNAVAILABLE")
        if self.scope_id and (candidate.instance_id or candidate.strategy_id,
                candidate.strategy_config_fingerprint, candidate.decision_timeframe) != self.scope[1:]:
            raise ValueError("SHADOW_SCOPE_MISMATCH")
        if self.strategy_id and candidate.strategy_id != self.strategy_id:
            raise ValueError('SHADOW_STRATEGY_MISMATCH')
        entry = candidate.reference_entry
        # Modeling simple spread impact on entry
        if candidate.side == "BUY":
            entry += spread_slippage_pips
        else:
            entry -= spread_slippage_pips

        opened_at = candidate.generated_at_utc.astimezone(UTC).isoformat()
        expires_at = candidate.expires_at_utc.astimezone(UTC).isoformat()
        if self.exit_planner is not None:
            _, _, reason = self.exit_planner(side=candidate.side, entry=entry,
                initial_stop=candidate.stop_loss, current_stop=candidate.stop_loss,
                bid=entry, ask=entry, opened_at=candidate.generated_at_utc, now_utc=candidate.generated_at_utc)
            if reason == 'INVALID_POSITION_DATA':
                raise ValueError('SHADOW_EXIT_INVALID')
        with session(self.db_path) as con:
            cur = con.execute(
                f"""INSERT INTO {self.table} (
                       candidate_id, instance_id, strategy_id, symbol, side,
                       entry_price, sl_price, tp_price, volume, status,
                       opened_at_utc, expires_at_utc, config_fingerprint
                       {", scope_id" if self.scope_id else ""}
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?
                       {", ?" if self.scope_id else ""})
                   ON CONFLICT DO NOTHING""",
                (
                    candidate.candidate_id,
                    candidate.instance_id or candidate.strategy_id,
                    candidate.strategy_id,
                    candidate.symbol,
                    candidate.side,
                    entry,
                    candidate.stop_loss,
                    candidate.take_profit,
                    volume,
                    opened_at,
                    expires_at,
                    candidate.strategy_config_fingerprint,
                ) + ((self.scope_id,) if self.scope_id else ()) ,
            )
            if cur.rowcount != 1:
                return False
            if self.scope_id:
                con.execute('INSERT INTO shadow_exit_management_v1 VALUES (?,?,?)',
                            (self.scope_id, candidate.candidate_id, int(self.exit_planner is not None)))
            if partial_close_steps:
                if (not self.scope_id or partial_close_contract is None
                        or partial_close_contract.symbol != candidate.symbol):
                    raise ValueError("SHADOW_PARTIAL_CLOSE_CONTRACT_REQUIRED")
                anchor_entry, anchor_sl = original_risk_anchor or (
                    Decimal(str(candidate.reference_entry)), Decimal(str(candidate.stop_loss)))
                risk = abs(anchor_entry - anchor_sl)
                sign = 1 if candidate.side == "BUY" else -1
                if not risk.is_finite() or risk <= 0 or (anchor_entry - anchor_sl) * sign <= 0:
                    raise ValueError("SHADOW_PARTIAL_CLOSE_R_INVALID")
                minimum, step, maximum = (Decimal(str(v)) for v in (partial_close_contract.volume_min,
                    partial_close_contract.volume_step, partial_close_contract.volume_max))
                initial = remaining = Decimal(str(volume))
                for step_id, trigger, fraction in partial_close_steps:
                    trigger_r = Decimal(trigger)
                    if not trigger_r.is_finite() or trigger_r <= 0:
                        raise ValueError("SHADOW_PARTIAL_CLOSE_TRIGGER_INVALID")
                    reduced = volume_on_grid(fraction=Decimal(fraction), initial=initial, remaining=remaining,
                                             minimum=minimum, step=step, maximum=maximum)
                    if reduced is not None:
                        price = anchor_entry + sign * risk * trigger_r
                        con.execute("INSERT INTO shadow_partial_close_steps_v1 VALUES (?,?,?,?,?,NULL)",
                                    (self.scope_id, candidate.candidate_id, step_id, str(price), str(reduced)))
                        remaining -= reduced
            return True

    def _open_rows(self, con, symbol: str):
        if self.scope_id:
            return con.execute("SELECT t.*, p.current_sl, p.applied_at_utc, m.managed FROM shadow_simulated_trades_v1 t "
                               "LEFT JOIN shadow_exit_plans_v1 p USING(scope_id,candidate_id) "
                               "LEFT JOIN shadow_exit_management_v1 m USING(scope_id,candidate_id) "
                               "WHERE t.symbol=? AND t.status='OPEN' AND t.scope_id=? ORDER BY t.candidate_id",
                               (symbol, self.scope_id)).fetchall()
        return con.execute("SELECT * FROM shadow_trades_v3 WHERE symbol=? AND status='OPEN' ORDER BY candidate_id",
                           (symbol,)).fetchall()

    def _bar_step(self) -> timedelta:
        tf = str(self.scope[3])
        units = {"M": 60, "H": 3600, "D": 86400, "W": 604800}
        if not tf or tf[0] not in units or not tf[1:].isdigit() or int(tf[1:]) <= 0:
            raise ValueError("SHADOW_TIMEFRAME_UNAVAILABLE")
        return timedelta(seconds=units[tf[0]] * int(tf[1:]))

    def _recovery_error(self, rows, previous: str | None, now: datetime,
                        candle_open: datetime | None = None) -> str | None:
        # Legacy rows lack a management flag, but a persisted stop proves management.
        stops = [r for r in rows if r['current_sl'] is not None]
        if self.exit_planner is None and (stops or any(r['managed'] for r in rows)):
            return 'SHADOW_EXIT_PLANNER_UNAVAILABLE'
        if not stops:
            return None
        invalid = 'SHADOW_EXIT_WATERMARK_UNAVAILABLE'
        if not previous:
            return invalid
        step = self._bar_step()
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        try:
            last = datetime.fromisoformat(previous)
            if last.tzinfo is None or (last - epoch) % step or last + step > now:
                return invalid
            for row in stops:
                applied = datetime.fromisoformat(row['applied_at_utc'])
                if (applied.tzinfo is None or (applied - epoch) % step or applied > last + step
                        or applied - step < datetime.fromisoformat(row['opened_at_utc'])):
                    return invalid
            if candle_open is not None and candle_open != last + step:
                return 'SHADOW_BAR_GAP'
        except (TypeError, ValueError, OverflowError):
            return invalid
        return None

    def _steps(self, con, cid: str):
        if not self.scope_id:
            return []
        return con.execute("SELECT * FROM shadow_partial_close_steps_v1 WHERE scope_id=? AND candidate_id=? ORDER BY step_id",
                           (self.scope_id, cid)).fetchall()

    @staticmethod
    def _partial_legs(steps, *, side: str, candle: Candle, status: str | None,
                      exit_price: float | None) -> tuple[list[str], list[tuple[Decimal, Decimal]]]:
        newly_filled = []
        legs = []
        for step in steps:
            price = Decimal(step["price"])
            if step["filled_at_utc"] is None:
                # SL/expiry wins when intrabar order is not known. If TP wins,
                # only thresholds at or before the TP can precede it.
                if status in PROTECTED_STOP_STATUSES:
                    continue
                if status == "CLOSED_TP" and exit_price is not None:
                    extreme = Decimal(str(exit_price))
                else:
                    extreme = Decimal(str(candle.high if side == "BUY" else candle.low))
                if (side == "BUY" and extreme < price) or (side == "SELL" and extreme > price):
                    continue
                newly_filled.append(step["step_id"])
            legs.append((Decimal(step["volume"]), price))
        return newly_filled, legs

    def _gross_profit(self, *, side: str, symbol: str, volume: float, entry: float, exit_price: float,
                      partial_legs: list[tuple[Decimal, Decimal]]) -> float | None:
        if self.calc_profit is None:
            return None
        try:
            residual = Decimal(str(volume)) - sum((lots for lots, _ in partial_legs), Decimal(0))
            legs = [*partial_legs, (residual, Decimal(str(exit_price)))]
            values = [Decimal(str(self.calc_profit(side, symbol, lots, Decimal(str(entry)), price)))
                      for lots, price in legs]
            if all(value.is_finite() for value in values):
                value = float(sum(values, Decimal(0)))
                return value if math.isfinite(value) else None
        except Exception:  # noqa: BLE001, S110 - unavailable evidence, not zero PnL
            pass
        return None

    def update_virtual_positions(
        self,
        symbol: str,
        current_candle: Candle,
        now_utc: datetime,
        *,
        advance_watermark: bool = False,
        previous_bar: str | None = None,
    ) -> list[VirtualTrade]:
        """Resolve virtual positions and, during replay, commit the bar with the outcome."""
        if now_utc.tzinfo is None or current_candle.time_utc.tzinfo is None:
            raise ValueError("candle and update clocks must be timezone-aware")
        if current_candle.time_utc > now_utc:
            raise ValueError("candle cannot be in the future")
        now_iso = now_utc.astimezone(UTC).isoformat(timespec="seconds")
        with read_session(self.db_path) as con:
            con.execute("BEGIN")
            rows = self._open_rows(con, symbol)
            watermark = self._last_bar(con, symbol) if self.scope_id else None
            steps = {r["candidate_id"]: self._steps(con, r["candidate_id"]) for r in rows}

        if advance_watermark and watermark != previous_bar:
            raise RuntimeError('SHADOW_REPLAY_STATE_CHANGED')
        if self.scope_id:
            error = self._recovery_error(rows, watermark, now_utc, current_candle.time_utc)
            if error:
                self.mark_unavailable(symbol, error)
                return []

        # Broker pricing may block. Do not hold even a read transaction over the call.
        resolved: list[VirtualTrade] = []
        fills: dict[str, list[str]] = {}
        adjustments: list[tuple[str, float, str]] = []
        for r in rows:
            opened = datetime.fromisoformat(r["opened_at_utc"])
            if current_candle.time_utc < opened or now_utc < opened:
                continue
            side, entry, sl, tp, volume, cid = (r[key] for key in (
                "side", "entry_price", "sl_price", "tp_price", "volume", "candidate_id"))
            status = close_price = None
            expires_at = r["expires_at_utc"]
            initial_sl = sl
            planner = self.exit_planner if self.scope_id and r['managed'] != 0 else None
            if planner is not None and r['strategy_id'] != self.strategy_id:
                raise ValueError('SHADOW_STRATEGY_MISMATCH')
            if self.scope_id and r['current_sl'] is not None:
                if current_candle.time_utc < datetime.fromisoformat(r['applied_at_utc']):
                    raise ValueError('SHADOW_EXIT_CLOCK_REGRESSION')
                sl = r['current_sl']
            # A package with its own position clock uses expiry only for entry.
            # Existing protection wins before any change at the close of this bar.
            if planner is None and expires_at and now_utc >= datetime.fromisoformat(expires_at):
                status, close_price = "EXPIRED", current_candle.close
            elif (current_candle.low <= sl if side == "BUY" else current_candle.high >= sl):
                # Gap rule applies to every stop, including the initial SL:
                # if the bar opens beyond the stop, the fill is the worse open.
                gap_fill = (min(sl, current_candle.open) if side == "BUY"
                            else max(sl, current_candle.open))
                close_price = gap_fill
                if gap_fill != sl:
                    status = "CLOSED_GAP"
                elif sl == entry:
                    status = "CLOSED_BE"
                else:
                    status = "CLOSED_SL"
            elif (current_candle.high >= tp if side == "BUY" else current_candle.low <= tp):
                status, close_price = "CLOSED_TP", tp
            elif planner is not None:
                # These packages are long-only. A short requires an observed ask.
                if side == 'SELL' and current_candle.spread_close is None:
                    raise ValueError('SHADOW_ASK_UNAVAILABLE')
                bid = Decimal(str(current_candle.close))
                ask = bid + Decimal(str(current_candle.spread_close or 0))
                action, proposed, reason = planner(
                    side=side, entry=Decimal(str(entry)), initial_stop=Decimal(str(initial_sl)),
                    current_stop=Decimal(str(sl)), bid=bid, ask=ask, opened_at=opened, now_utc=now_utc)
                if action == 'MODIFY_SL':
                    if (not isinstance(proposed, Decimal) or not proposed.is_finite()
                            or proposed != Decimal(str(entry))
                            or not (sl < entry < bid if side == 'BUY' else ask < entry < sl)):
                        raise ValueError('SHADOW_EXIT_INVALID')
                    adjustments.append((cid, float(proposed), reason))
                elif action == 'CLOSE' and proposed is None and reason == 'TIME_EXIT':
                    status, close_price = 'CLOSED_TIME', float(bid if side == 'BUY' else ask)
                elif action != 'HOLD' or proposed is not None or reason == 'INVALID_POSITION_DATA':
                    raise ValueError('SHADOW_EXIT_INVALID')

            new_fills, partial_legs = self._partial_legs(steps[cid], side=side, candle=current_candle,
                                                       status=status, exit_price=close_price)
            if new_fills:
                fills[cid] = new_fills
            if status is not None and close_price is not None:
                gross = self._gross_profit(side=side, symbol=symbol, volume=volume, entry=entry,
                                           exit_price=close_price, partial_legs=partial_legs)
                net: float | None = None
                if gross is not None and self.conservative_fee_per_lot is not None:
                    fee_val = float(self.conservative_fee_per_lot * Decimal(str(volume)))
                    cand_net = gross - fee_val
                    net = cand_net if math.isfinite(cand_net) else None
                resolved.append(VirtualTrade(cid, r["instance_id"], r["strategy_id"], symbol, side, entry, sl, tp,
                                             volume, status, r["opened_at_utc"], expires_at, now_iso,
                                             close_price, gross, net, r["config_fingerprint"]))

        if not (fills or resolved or adjustments or advance_watermark):
            return []
        with write_session(self.db_path) as con:
            if self.scope_id and self._last_bar(con, symbol) != watermark:
                raise RuntimeError("SHADOW_REPLAY_STATE_CHANGED")
            # An intervening partial fill, close or newly opened trade invalidates
            # the snapshot. The caller must not advance the replay watermark.
            if self._open_rows(con, symbol) != rows or any(
                self._steps(con, cid) != prior for cid, prior in steps.items()
            ):
                raise RuntimeError("SHADOW_REPLAY_STATE_CHANGED")
            for cid, price, reason in adjustments:
                con.execute('INSERT INTO shadow_exit_plans_v1 VALUES (?,?,?,?,?)',
                            (self.scope_id, cid, price, now_iso, reason))
            for cid, step_ids in fills.items():
                con.executemany("UPDATE shadow_partial_close_steps_v1 SET filled_at_utc=? "
                                "WHERE scope_id=? AND candidate_id=? AND step_id=? AND filled_at_utc IS NULL",
                                [(now_iso, self.scope_id, cid, step_id) for step_id in step_ids])
            for trade in resolved:
                if self.scope_id:
                    con.execute("UPDATE shadow_simulated_trades_v1 SET status=?, closed_at_utc=?, close_price=?, "
                                "pnl_gross=?, pnl_net=? WHERE candidate_id=? AND status='OPEN' AND scope_id=?",
                                (trade.status, now_iso, trade.close_price, trade.pnl_gross, trade.pnl_net, trade.candidate_id, self.scope_id))
                else:
                    con.execute("UPDATE shadow_trades_v3 SET status=?, closed_at_utc=?, close_price=?, "
                                "pnl_gross=?, pnl_net=? WHERE candidate_id=? AND status='OPEN'",
                                (trade.status, now_iso, trade.close_price, trade.pnl_gross, trade.pnl_net, trade.candidate_id))
            if advance_watermark:
                con.execute("INSERT INTO shadow_simulation_watermarks_v1 VALUES (?,?,?,NULL) "
                            "ON CONFLICT(scope_id,symbol) DO UPDATE SET last_bar=excluded.last_bar, unavailable_reason=NULL",
                            (self.scope_id, symbol, current_candle.time_utc.isoformat()))
        return resolved

    def _last_bar(self, con, symbol: str) -> str | None:
        row = con.execute("SELECT last_bar FROM shadow_simulation_watermarks_v1 WHERE scope_id=? AND symbol=?",
                          (self.scope_id, symbol)).fetchone()
        return row[0] if row else None

    def replay_closed_bars(self, symbol: str, bars: Sequence[Candle], now_utc: datetime,
                           *, max_bars: int = 512) -> list[VirtualTrade]:
        """Replay a bounded contiguous window using candle-open timestamps.

        Never award an outcome across missing evidence. A gap remains fenced
        until a complete window is supplied; no real execution ledger is read.
        """
        if not self.scope_id:
            raise ValueError("SHADOW_SCOPE_REQUIRED")
        step = self._bar_step()
        if now_utc.tzinfo is None:
            raise ValueError("timezone-aware update clock required")
        ordered = sorted(bars, key=lambda b: b.time_utc)
        if len({b.time_utc for b in ordered}) != len(ordered):
            self.mark_unavailable(symbol, "SHADOW_DUPLICATE_BAR")
            return []
        closed = [b for b in ordered if b.time_utc + step <= now_utc]
        with read_session(self.db_path) as con:
            con.execute("BEGIN")
            previous_bar = self._last_bar(con, symbol)
            opens = self._open_rows(con, symbol)
        error = self._recovery_error(opens, previous_bar, now_utc)
        if error:
            self.mark_unavailable(symbol, error)
            return []
        last = datetime.fromisoformat(previous_bar) if previous_bar else None
        # Older rows have no fractional field; compare datetimes, not ISO strings.
        start = min((datetime.fromisoformat(row['opened_at_utc']) for row in opens), default=None)
        pending = [b for b in closed if (last is None or b.time_utc > last)
                   and (start is None or b.time_utc >= start)]
        if len(pending) > max_bars:
            self.mark_unavailable(symbol, "SHADOW_REPLAY_LIMIT")
            return []
        expected = last + step if last else start
        if start is not None and expected is not None:
            # Gaps before the earliest still-open position cannot affect its
            # outcome. Do not fence new exposure on an idle scope's old clock.
            expected = max(expected, start)
        if expected is not None:
            # A position opened inside a bar cannot use that bar's full range.
            remainder = (expected - datetime(1970, 1, 1, tzinfo=UTC)) % step
            if remainder:
                expected += step - remainder
        for bar in pending:
            if expected is not None and bar.time_utc != expected:
                self.mark_unavailable(symbol, "SHADOW_BAR_GAP")
                return []
            expected = bar.time_utc + step
        if expected is not None and expected + step <= now_utc:
            self.mark_unavailable(symbol, "SHADOW_BAR_GAP")
            return []
        resolved = []
        for bar in pending:
            resolved.extend(self.update_virtual_positions(symbol, bar, bar.time_utc + step,
                            advance_watermark=True, previous_bar=previous_bar))
            previous_bar = bar.time_utc.isoformat()
        return resolved

    def mark_unavailable(self, symbol: str, reason: str) -> None:
        if self.scope_id:
            with session(self.db_path) as con:
                con.execute("INSERT INTO shadow_simulation_watermarks_v1 VALUES (?,?,NULL,?) "
                    "ON CONFLICT(scope_id,symbol) DO UPDATE SET unavailable_reason=excluded.unavailable_reason",
                    (self.scope_id, symbol, reason))

    def get_shadow_performance(
        self,
        instance_id: str | None = None,
    ) -> dict[str, Any]:
        """Aggregate virtual trade metrics for SHADOW reporting.

        Outcome buckets are disjoint: TP, SL, BE, TIME, GAP, EXPIRED and
        CLOSED_PIN_CHANGED (written only by the explicit offline operator
        migration, never by scans). Stale OPEN rows are excluded from closed
        stats and remain inventory only. Win rate uses directional outcomes
        only (TP / (TP + SL + GAP)); BE, TIME, EXPIRED and pin-changed rows
        are reported separately and never counted as losses or winners. Net
        PnL remains unavailable unless every terminal row has explicit net
        evidence (costs are never invented).
        """
        with session(self.db_path) as con:
            query = f"SELECT status, pnl_net FROM {self.table} WHERE status != 'OPEN'"
            params: tuple = ()
            unavailable = None
            if self.scope_id:
                query += " AND scope_id = ?"
                params = (self.scope_id,)
                state = con.execute("SELECT unavailable_reason FROM shadow_simulation_watermarks_v1 "
                    "WHERE scope_id=? AND unavailable_reason IS NOT NULL LIMIT 1", (self.scope_id,)).fetchone()
                unavailable = state[0] if state else None
            if instance_id is not None:
                query += " AND instance_id = ?"
                params += (instance_id,)

            rows = con.execute(query, params).fetchall()
            counts = Counter(r["status"] for r in rows)
            closed_trades = len(rows)
            tp = counts["CLOSED_TP"]
            sl = counts["CLOSED_SL"]
            gap = counts["CLOSED_GAP"]
            breakeven = counts["CLOSED_BE"]
            timed = counts["CLOSED_TIME"]
            expired = counts["EXPIRED"]
            pin_changed = counts["CLOSED_PIN_CHANGED"]
            wins = tp
            losses = sl + gap
            directional = wins + losses
            financial_available = bool(rows) and all(r["pnl_net"] is not None for r in rows)
            total_net_pnl = sum(float(r["pnl_net"]) for r in rows) if financial_available else None
            net_unavailable = sum(1 for r in rows if r["pnl_net"] is None)
            win_rate = round(wins * 100.0 / directional, 2) if directional > 0 else None

            return {
                "source": "forex_ai_v3_shadow_simulation",
                "classification": "HYPOTHETICAL",
                "execution_scope": "VIRTUAL_SHADOW_ONLY",
                "broker_outcomes_included": False,
                "simulation_state": "UNAVAILABLE" if unavailable else "AVAILABLE",
                "unavailable_reason": unavailable,
                "instance_id": instance_id,
                "closed_trades": closed_trades,
                "directional_trades": directional,
                "wins": wins,
                "losses": losses,
                "breakeven": breakeven,
                "timed": timed,
                "gap_stops": gap,
                "expired": expired,
                "pin_changed": pin_changed,
                "buckets": {
                    "TP": tp, "SL": sl, "BE": breakeven, "TIME": timed,
                    "GAP": gap, "EXPIRED": expired, "PIN_CHANGED": pin_changed,
                },
                "win_rate": win_rate,
                "total_net_pnl": round(total_net_pnl, 2) if total_net_pnl is not None else None,
                "net_pnl_unavailable_rows": net_unavailable,
                "financial_state": "AVAILABLE" if financial_available else "UNAVAILABLE",
            }
