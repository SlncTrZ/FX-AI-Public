"""Missed Setup Tracking & Journaling Engine.
Wing: journal | Topic: missed_tracker | Updated: 2026-12-10 15:08

Quản lý toàn bộ vòng đời mô phỏng setup không thực thi:
DETECTED -> WAITING_ENTRY -> OPEN_SIMULATED -> TP_HIT / SL_HIT / TIME_EXIT / EXPIRED_UNFILLED / AMBIGUOUS.
Lưu giữ mốc outcome_known_at_utc chống rò rỉ tương lai cho D3.
"""
from __future__ import annotations

import json
import math
from collections.abc import Callable, Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from forex_ai.journal.db import session
from forex_ai.strategy.contracts import Candle, CandidateEnvelope, fingerprint

if TYPE_CHECKING:
    from forex_ai.risk.broker_engine import ProfitCalculator

UTC = timezone.utc


class MissedSetupStatus(str, Enum):
    DETECTED = "DETECTED"
    WAITING_ENTRY = "WAITING_ENTRY"
    OPEN_SIMULATED = "OPEN_SIMULATED"
    TP_HIT = "TP_HIT"
    SL_HIT = "SL_HIT"
    TIME_EXIT = "TIME_EXIT"
    EXPIRED_UNFILLED = "EXPIRED_UNFILLED"
    DATA_PENDING = "DATA_PENDING"
    AMBIGUOUS = "AMBIGUOUS"

    @property
    def is_terminal(self) -> bool:
        return self in {
            MissedSetupStatus.TP_HIT,
            MissedSetupStatus.SL_HIT,
            MissedSetupStatus.TIME_EXIT,
            MissedSetupStatus.EXPIRED_UNFILLED,
            MissedSetupStatus.AMBIGUOUS,
        }


@dataclass(frozen=True)
class SimulationPolicy:
    """Chính sách mô phỏng khớp lệnh và chi phí cho missed trades."""
    policy_id: str = "standard_v2"
    max_slippage_pct: float = 0.05
    commission_per_lot_roundtrip: float = 7.0
    default_lot: float = 0.01
    contract_size: float = 100.0
    max_holding_minutes: int = 480

    def policy_hash(self) -> str:
        return fingerprint({
            "policy_id": self.policy_id,
            "max_slippage_pct": self.max_slippage_pct,
            "commission_per_lot_roundtrip": self.commission_per_lot_roundtrip,
            "default_lot": self.default_lot,
            "contract_size": self.contract_size,
            "max_holding_minutes": self.max_holding_minutes,
        })[:32]


@dataclass
class MissedSetup:
    """Hồ sơ theo dõi một cơ hội bị bỏ lỡ (missed setup)."""
    candidate_id: str
    simulation_policy_hash: str
    strategy_id: str
    symbol: str
    side: str
    status: MissedSetupStatus
    reason: str
    reference_entry: float
    stop_loss: float
    take_profit: float
    generated_at_utc: datetime
    expires_at_utc: datetime
    hypothetical_entry: float | None = None
    hypothetical_exit: float | None = None
    realized_r: float | None = None
    pnl_gross: float | None = None
    pnl_net: float | None = None
    total_costs: float | None = None
    entered_at_utc: datetime | None = None
    closed_at_utc: datetime | None = None
    outcome_known_at_utc: datetime | None = None
    quote_watermark: str = ""
    _loaded_watermark: str | None = field(default=None, repr=False)
    ambiguity_details: dict[str, Any] | None = None
    cost_assumptions: dict[str, Any] = field(default_factory=dict)
    payload: dict[str, Any] = field(default_factory=dict)


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str)


def persist_scan_record(
    db_path: Path,
    *,
    scan_id: str,
    strategy_id: str,
    strategy_params_hash: str,
    symbol: str,
    decision_timeframe: str,
    closed_bar_time_utc: datetime,
    observed_at_utc: datetime,
    run_mode: str,
    has_setup: bool,
    reason: str = "",
    candidate_id: str | None = None,
    data_age_seconds: float = 0.0,
    payload: dict[str, Any] | None = None,
) -> None:
    """Lưu trữ bản ghi scan thị trường (kể cả khi không có setup)."""
    with session(db_path) as con:
        con.execute(
            """INSERT INTO scan_records_v1(
                scan_id, strategy_id, strategy_params_hash, symbol, decision_timeframe,
                closed_bar_time_utc, observed_at_utc, run_mode, has_setup, reason,
                candidate_id, data_age_seconds, payload_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(scan_id) DO UPDATE SET
                has_setup=excluded.has_setup,
                reason=excluded.reason,
                candidate_id=excluded.candidate_id,
                payload_json=excluded.payload_json""",
            (
                scan_id, strategy_id, strategy_params_hash, symbol, decision_timeframe,
                closed_bar_time_utc.astimezone(UTC).isoformat(),
                observed_at_utc.astimezone(UTC).isoformat(),
                run_mode, 1 if has_setup else 0, reason, candidate_id,
                float(data_age_seconds), _json(payload or {}),
            ),
        )


def persist_admissibility_decision(
    db_path: Path,
    *,
    decision_id: str,
    candidate_id: str,
    run_mode: str,
    admissible: bool,
    reason: str,
    decision_time_utc: datetime,
    policy_hash: str,
    arbitration_status: str = "NONE",
    payload: dict[str, Any] | None = None,
) -> None:
    """Lưu trữ quyết định thẩm định thực thi lệnh."""
    with session(db_path) as con:
        con.execute(
            """INSERT INTO admissibility_decisions_v1(
                decision_id, candidate_id, run_mode, admissible, reason,
                decision_time_utc, policy_hash, arbitration_status, payload_json
            ) VALUES(?,?,?,?,?,?,?,?,?)
            ON CONFLICT(decision_id) DO UPDATE SET
                run_mode=excluded.run_mode,
                decision_time_utc=excluded.decision_time_utc,
                policy_hash=excluded.policy_hash,
                admissible=excluded.admissible,
                reason=excluded.reason,
                arbitration_status=excluded.arbitration_status,
                payload_json=excluded.payload_json""",
            (
                decision_id, candidate_id, run_mode, 1 if admissible else 0, reason,
                decision_time_utc.astimezone(UTC).isoformat(),
                policy_hash, arbitration_status, _json(payload or {}),
            ),
        )


def persist_missed_setup(db_path: Path, setup: MissedSetup) -> None:
    """Tạo mới work item missed setup (idempotent)."""
    with session(db_path) as con:
        con.execute(
            """INSERT INTO missed_setups_v1(
                candidate_id, simulation_policy_hash, strategy_id, symbol, side,
                status, reason, reference_entry, stop_loss, take_profit,
                hypothetical_entry, hypothetical_exit, realized_r, pnl_gross, pnl_net,
                total_costs, generated_at_utc, expires_at_utc, entered_at_utc, closed_at_utc,
                outcome_known_at_utc, quote_watermark, ambiguity_details_json,
                cost_assumptions_json, payload_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(candidate_id, simulation_policy_hash) DO NOTHING""",
            (
                setup.candidate_id, setup.simulation_policy_hash, setup.strategy_id,
                setup.symbol, setup.side, setup.status.value, setup.reason,
                setup.reference_entry, setup.stop_loss, setup.take_profit,
                setup.hypothetical_entry, setup.hypothetical_exit, setup.realized_r,
                setup.pnl_gross, setup.pnl_net, setup.total_costs,
                setup.generated_at_utc.astimezone(UTC).isoformat(),
                setup.expires_at_utc.astimezone(UTC).isoformat(),
                setup.entered_at_utc.astimezone(UTC).isoformat() if setup.entered_at_utc else None,
                setup.closed_at_utc.astimezone(UTC).isoformat() if setup.closed_at_utc else None,
                setup.outcome_known_at_utc.astimezone(UTC).isoformat() if setup.outcome_known_at_utc else None,
                setup.quote_watermark,
                _json(setup.ambiguity_details) if setup.ambiguity_details else None,
                _json(setup.cost_assumptions),
                _json(setup.payload),
            ),
        )


def update_missed_setup(
    db_path: Path,
    setup: MissedSetup,
    *,
    expected_status: MissedSetupStatus | tuple[MissedSetupStatus, ...] | None = None,
    allow_terminal_override: bool = False,
) -> bool:
    """Cập nhật tiến trình/kết quả mô phỏng missed setup với bảo vệ CAS chống ghi đè terminal."""
    with session(db_path) as con:
        query = """UPDATE missed_setups_v1 SET
            status=?, reason=?, hypothetical_entry=?, hypothetical_exit=?,
            realized_r=?, pnl_gross=?, pnl_net=?, total_costs=?,
            entered_at_utc=?, closed_at_utc=?, outcome_known_at_utc=?,
            quote_watermark=?, ambiguity_details_json=?, payload_json=?
        WHERE candidate_id=? AND simulation_policy_hash=?"""
        params: list[Any] = [
            setup.status.value, setup.reason, setup.hypothetical_entry,
            setup.hypothetical_exit, setup.realized_r, setup.pnl_gross,
            setup.pnl_net, setup.total_costs,
            setup.entered_at_utc.astimezone(UTC).isoformat() if setup.entered_at_utc else None,
            setup.closed_at_utc.astimezone(UTC).isoformat() if setup.closed_at_utc else None,
            setup.outcome_known_at_utc.astimezone(UTC).isoformat() if setup.outcome_known_at_utc else None,
            setup.quote_watermark,
            _json(setup.ambiguity_details) if setup.ambiguity_details else None,
            _json(setup.payload),
            setup.candidate_id, setup.simulation_policy_hash,
        ]

        if not allow_terminal_override:
            query += " AND status NOT IN ('TP_HIT', 'SL_HIT', 'TIME_EXIT', 'EXPIRED_UNFILLED', 'AMBIGUOUS')"

        if expected_status is not None:
            if isinstance(expected_status, (list, tuple)):
                placeholders = ",".join("?" for _ in expected_status)
                query += f" AND status IN ({placeholders})"
                params.extend(s.value if isinstance(s, MissedSetupStatus) else str(s) for s in expected_status)
            else:
                query += " AND status=?"
                val = expected_status.value if isinstance(expected_status, MissedSetupStatus) else str(expected_status)
                params.append(val)

        if setup._loaded_watermark is not None and not allow_terminal_override:
            query += " AND quote_watermark=?"
            params.append(setup._loaded_watermark)
        cur = con.execute(query, params)
        if cur.rowcount > 0:
            setup._loaded_watermark = setup.quote_watermark
        return cur.rowcount > 0


def get_quote_cursor(db_path: Path, consumer_id: str = "missed_quote_worker") -> int:
    """Tải cursor bền vững từ SQLite."""
    with session(db_path) as con:
        con.execute(
            """CREATE TABLE IF NOT EXISTS missed_quote_cursor_v1(
                consumer_id TEXT PRIMARY KEY,
                cursor_id INTEGER NOT NULL,
                updated_at_utc TEXT NOT NULL
            )"""
        )
        row = con.execute("SELECT cursor_id FROM missed_quote_cursor_v1 WHERE consumer_id=?", (consumer_id,)).fetchone()
        return int(row["cursor_id"]) if row else 0


def set_quote_cursor(db_path: Path, cursor_id: int, consumer_id: str = "missed_quote_worker") -> None:
    """Lưu cursor bền vững vào SQLite."""
    now_iso = datetime.now(UTC).isoformat()
    with session(db_path) as con:
        con.execute(
            """CREATE TABLE IF NOT EXISTS missed_quote_cursor_v1(
                consumer_id TEXT PRIMARY KEY,
                cursor_id INTEGER NOT NULL,
                updated_at_utc TEXT NOT NULL
            )"""
        )
        con.execute(
            """INSERT INTO missed_quote_cursor_v1(consumer_id, cursor_id, updated_at_utc)
            VALUES(?,?,?)
            ON CONFLICT(consumer_id) DO UPDATE SET
                cursor_id=excluded.cursor_id,
                updated_at_utc=excluded.updated_at_utc""",
            (consumer_id, cursor_id, now_iso),
        )


def load_missed_setup(db_path: Path, candidate_id: str, simulation_policy_hash: str) -> MissedSetup | None:
    """Đọc một missed setup theo khóa (candidate_id, simulation_policy_hash)."""
    with session(db_path) as con:
        row = con.execute(
            """SELECT * FROM missed_setups_v1
            WHERE candidate_id=? AND simulation_policy_hash=?""",
            (candidate_id, simulation_policy_hash),
        ).fetchone()
        if not row:
            return None
        return _missed_from_row(row)


def load_active_missed_setups(db_path: Path, symbol: str | None = None, *, policy_hash: str | None = None,
                             account_fingerprint: str | None = None, simulatable_only: bool = False) -> list[MissedSetup]:
    """Tải danh sách các setup chưa hoàn tất (DETECTED, WAITING_ENTRY, OPEN_SIMULATED)."""
    with session(db_path) as con:
        query = (
            "SELECT * FROM missed_setups_v1 WHERE status IN ('DETECTED', 'WAITING_ENTRY', 'OPEN_SIMULATED')"
        )
        params: list[Any] = []
        if symbol:
            query += " AND symbol=?"
            params.append(symbol)
        if policy_hash is not None:
            query += ' AND simulation_policy_hash=?'
            params.append(policy_hash)
        if account_fingerprint is not None:
            query += " AND TRIM(COALESCE(json_extract(payload_json, '$.account_identity_fingerprint'), ''))=?"
            params.append(account_fingerprint)
        if simulatable_only:
            query += " AND COALESCE(json_extract(payload_json, '$.simulation_unavailable_reason'), '')=''"
        query += " ORDER BY generated_at_utc ASC"
        rows = con.execute(query, params).fetchall()
        return [_missed_from_row(row) for row in rows]


def _setup_account_fingerprint(setup: MissedSetup) -> str:
    return str(setup.payload.get("account_identity_fingerprint") or "").strip()


def load_active_missed_symbols(
    db_path: Path,
    *,
    policy_hash: str | None = None,
    account_fingerprint: str | None = None,
) -> list[str]:
    """Distinct broker symbols with unresolved setups in the selected cohort."""
    if policy_hash is None:
        policy_hash = SimulationPolicy().policy_hash()
    sql = (
        "SELECT DISTINCT symbol FROM missed_setups_v1 WHERE simulation_policy_hash=? "
        "AND status IN ('DETECTED', 'WAITING_ENTRY', 'OPEN_SIMULATED')"
        " AND COALESCE(json_extract(payload_json, '$.simulation_unavailable_reason'), '')=''"
    )
    params: list[Any] = [policy_hash]
    if account_fingerprint is not None:
        sql += " AND json_extract(payload_json, '$.account_identity_fingerprint')=?"
        params.append(account_fingerprint)
    sql += " ORDER BY symbol"
    with session(db_path) as con:
        rows = con.execute(sql, params).fetchall()
    return [str(row[0]) for row in rows]


def count_unattributed_active_missed(db_path: Path, *, policy_hash: str | None = None) -> int:
    """Count unresolved setups missing account_identity_fingerprint (never auto-attributed)."""
    if policy_hash is None:
        policy_hash = SimulationPolicy().policy_hash()
    with session(db_path) as con:
        row = con.execute(
            "SELECT COUNT(*) FROM missed_setups_v1 WHERE simulation_policy_hash=? "
            "AND status IN ('DETECTED', 'WAITING_ENTRY', 'OPEN_SIMULATED') "
            "AND COALESCE(json_extract(payload_json, '$.account_identity_fingerprint'), '')=''",
            (policy_hash,),
        ).fetchone()
    return int(row[0]) if row else 0


def record_missed_correction(
    db_path: Path,
    *,
    correction_id: str,
    candidate_id: str,
    simulation_policy_hash: str,
    previous_status: str,
    new_status: str,
    corrected_at_utc: datetime,
    reason: str,
    details: dict[str, Any] | None = None,
) -> None:
    """Ghi nhận nhật ký hiệu chỉnh dữ liệu trễ hoặc đính chính ambiguity."""
    with session(db_path) as con:
        con.execute(
            """INSERT INTO missed_corrections_v1(
                correction_id, candidate_id, simulation_policy_hash,
                previous_status, new_status, corrected_at_utc, reason, details_json
            ) VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(correction_id) DO NOTHING""",
            (
                correction_id, candidate_id, simulation_policy_hash,
                previous_status, new_status,
                corrected_at_utc.astimezone(UTC).isoformat(),
                reason, _json(details or {}),
            ),
        )


def _missed_from_row(row: Any) -> MissedSetup:
    return MissedSetup(
        candidate_id=str(row["candidate_id"]),
        simulation_policy_hash=str(row["simulation_policy_hash"]),
        strategy_id=str(row["strategy_id"]),
        symbol=str(row["symbol"]),
        side=str(row["side"]),
        status=MissedSetupStatus(str(row["status"])),
        reason=str(row["reason"]),
        reference_entry=float(row["reference_entry"]),
        stop_loss=float(row["stop_loss"]),
        take_profit=float(row["take_profit"]),
        generated_at_utc=datetime.fromisoformat(row["generated_at_utc"]).astimezone(UTC),
        expires_at_utc=datetime.fromisoformat(row["expires_at_utc"]).astimezone(UTC),
        hypothetical_entry=float(row["hypothetical_entry"]) if row["hypothetical_entry"] is not None else None,
        hypothetical_exit=float(row["hypothetical_exit"]) if row["hypothetical_exit"] is not None else None,
        realized_r=float(row["realized_r"]) if row["realized_r"] is not None else None,
        pnl_gross=float(row["pnl_gross"]) if row["pnl_gross"] is not None else None,
        pnl_net=float(row["pnl_net"]) if row["pnl_net"] is not None else None,
        total_costs=float(row["total_costs"]) if row["total_costs"] is not None else None,
        entered_at_utc=datetime.fromisoformat(row["entered_at_utc"]).astimezone(UTC) if row["entered_at_utc"] else None,
        closed_at_utc=datetime.fromisoformat(row["closed_at_utc"]).astimezone(UTC) if row["closed_at_utc"] else None,
        outcome_known_at_utc=datetime.fromisoformat(row["outcome_known_at_utc"]).astimezone(UTC) if row["outcome_known_at_utc"] else None,
        quote_watermark=str(row["quote_watermark"] or ""),
        _loaded_watermark=str(row["quote_watermark"] or ""),
        ambiguity_details=json.loads(row["ambiguity_details_json"]) if row["ambiguity_details_json"] else None,
        cost_assumptions=json.loads(row["cost_assumptions_json"]) if row["cost_assumptions_json"] else {},
        payload=json.loads(row["payload_json"]) if row["payload_json"] else {},
    )


def _is_stale_or_duplicate_tick(
    watermark: str,
    now: datetime,
    bid: float,
    ask: float,
    quote_id: int | str | None = None,
) -> bool:
    if not watermark:
        return False
    parts = watermark.split("|", 1)
    try:
        wm_time = datetime.fromisoformat(parts[0]).astimezone(UTC)
    except Exception:
        return False
    if now < wm_time:
        return True
    if now == wm_time:
        if len(parts) > 1:
            wm_id = parts[1]
            cur_id = str(quote_id) if quote_id is not None else f"{bid:.6f}_{ask:.6f}"
            if cur_id == wm_id:
                return True
            if quote_id is not None and wm_id.isdigit() and str(quote_id).isdigit():
                return int(quote_id) <= int(wm_id)
            return False
        return False
    return False


def _make_watermark(now: datetime, bid: float, ask: float, quote_id: int | str | None = None) -> str:
    now_iso = now.astimezone(UTC).isoformat()
    qid = str(quote_id) if quote_id is not None else f"{bid:.6f}_{ask:.6f}"
    return f"{now_iso}|{qid}"


def _resolve_exit_planner(setup: MissedSetup):
    """Only run the originating sealed package, never a same-name successor."""
    from forex_ai.config import PROJECT_ROOT
    from forex_ai.strategy.contracts import StrategyConfig, StrategyVersion
    from forex_ai.strategy.scope import symbol_scope_reason
    from forex_ai.strategy.v3.registry import REGISTRY

    REGISTRY.ensure_loaded(PROJECT_ROOT)
    package = REGISTRY.registered_package(setup.strategy_id)
    if package is None:
        return None
    desc = package.descriptor
    if (desc.fingerprint != setup.payload.get('exit_package_pin')
            or desc.version != setup.payload.get('strategy_version')
            or desc.decision_timeframe != setup.payload.get('decision_timeframe')
            or not setup.payload.get('instance_id')):
        return None
    config = StrategyConfig(StrategyVersion(desc.strategy_id, desc.version), package.original_parameters(),
                            instance_id=setup.payload['instance_id'], symbols=(desc.instrument,),
                            package_fingerprint=desc.fingerprint, preset_fingerprint=desc.preset_fingerprint)
    if (config.fingerprint != setup.payload.get('strategy_config_fingerprint')
            or symbol_scope_reason(config, setup.symbol, canonical_symbol=setup.payload.get('canonical_symbol'))):
        return None
    if 'managed_stop' in setup.payload and (setup.hypothetical_entry is None
            or setup.payload['managed_stop'] != setup.hypothetical_entry):
        return None
    return getattr(package.plugin, 'plan_position_exit', None)


class MissedSetupTracker:
    """Bộ máy quản lý mô phỏng và tracking missed trades."""

    sizing_context: tuple[dict[str, Any], ProfitCalculator] | None
    fill_sizing_provider: Callable[[MissedSetup, float, datetime], dict[str, Any]] | None
    exit_profit_provider: Callable[[MissedSetup, float, float, datetime], float] | None

    def __init__(self, db_path: Path, policy: SimulationPolicy | None = None):
        self.db_path = db_path
        self.policy = policy or SimulationPolicy()
        self.policy_hash = self.policy.policy_hash()
        self.sizing_context = None
        self.fill_sizing_provider = None
        self.exit_profit_provider = None

    def register_missed_candidate(
        self,
        candidate: CandidateEnvelope,
        reason: str,
        policy: SimulationPolicy | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> MissedSetup:
        """Đăng ký candidate không được giao dịch vào hàng đợi theo dõi."""
        from forex_ai.journal.integration_repository import persist_candidate
        persist_candidate(self.db_path, candidate)

        pol = policy or self.policy
        pol_hash = pol.policy_hash()

        setup = MissedSetup(
            candidate_id=candidate.candidate_id,
            simulation_policy_hash=pol_hash,
            strategy_id=candidate.strategy_id,
            symbol=candidate.symbol,
            side=candidate.side,
            status=MissedSetupStatus.WAITING_ENTRY,
            reason=reason,
            reference_entry=candidate.reference_entry,
            stop_loss=candidate.stop_loss,
            take_profit=candidate.take_profit,
            generated_at_utc=candidate.generated_at_utc.astimezone(UTC),
            expires_at_utc=candidate.expires_at_utc.astimezone(UTC),
            cost_assumptions=asdict(pol),
            payload={
                **(metadata or {}),
                "strategy_version": candidate.strategy_version,
                "opportunity_key": candidate.opportunity_key,
                "evidence_hash": candidate.evidence_hash,
            },
        )
        if setup.payload.get("capital_policy_error"):
            policy_err = str(setup.payload["capital_policy_error"])
            setup.payload["sizing"] = {"feasible": False, "reason": policy_err, "final_volume": "0"}
            setup.payload["sizing_basis"] = "CAPITAL_POLICY_REJECTED"
            setup.payload["sizing_rejection"] = policy_err
            setup.payload.setdefault("simulation_unavailable_reason", policy_err)
        elif self.sizing_context is not None:
            from decimal import Decimal
            from forex_ai.risk.missed_sizing import MissedSizingInput, calculate_missed_sizing
            values, calculator = self.sizing_context
            result = calculate_missed_sizing(MissedSizingInput(
                **values, symbol=candidate.symbol, side=candidate.side,
                entry_price=Decimal(str(candidate.reference_entry)),
                stop_loss=Decimal(str(candidate.stop_loss)),
            ), calc_profit=calculator)
            setup.payload["sizing"] = result.to_evidence_dict()
            setup.payload["sizing_basis"] = "SETUP_EQUITY_FROZEN_CONVERSION"
            if not result.feasible:
                setup.payload["sizing_rejection"] = result.reason
        else:
            setup.payload["sizing_basis"] = "LEGACY_FIXED_LOT_NOT_COMPOUND"
        persist_missed_setup(self.db_path, setup)
        return setup

    def on_tick(
        self,
        symbol: str,
        *,
        bid: float,
        ask: float,
        time_utc: datetime,
        quote_id: int | str | None = None,
        account_fingerprint: str | None = None,
    ) -> list[MissedSetup]:
        """Cập nhật tiến trình mô phỏng bằng tick giá mới."""
        return self.on_ticks(symbol, [(bid, ask, time_utc, quote_id)], account_fingerprint=account_fingerprint)

    def on_ticks(
        self, symbol: str, ticks: Sequence[tuple[float, float, datetime, int | str | None]],
        *, account_fingerprint: str | None = None,
    ) -> list[MissedSetup]:
        for bid, ask, time_utc, _ in ticks:
            if time_utc.tzinfo is None or not all(math.isfinite(v) and v > 0 for v in (bid, ask)) or ask < bid:
                raise ValueError("INVALID_MISSED_QUOTE")
        if not ticks:
            return []
        active = load_active_missed_setups(self.db_path, symbol, policy_hash=self.policy_hash,
                                          account_fingerprint=account_fingerprint, simulatable_only=True)
        updates = []
        planners = {s.candidate_id: _resolve_exit_planner(s) for s in active if s.payload.get('exit_package_pin')}
        for setup in active:
            if setup.candidate_id in planners and planners[setup.candidate_id] is None:
                setup.payload['simulation_unavailable_reason'] = 'SHADOW_EXIT_PIN_UNAVAILABLE'
                if not update_missed_setup(self.db_path, setup, expected_status=setup.status):
                    raise RuntimeError('MISSED_REPLAY_SETUP_CHANGED')
        active = [s for s in active if not s.payload.get('simulation_unavailable_reason')]
        for bid, ask, instant, quote_id in ticks:
            if not active:
                break
            now = instant.astimezone(UTC)
            survivors = []
            for setup in active:
                previous = setup.status
                old_stop = setup.payload.get('managed_stop')
                self._evaluate_quote(setup, bid, ask, now, quote_id, planners.get(setup.candidate_id))
                if previous != setup.status or old_stop != setup.payload.get('managed_stop'):
                    if not update_missed_setup(self.db_path, setup, expected_status=previous):
                        if len(ticks) == 1:
                            continue
                        raise RuntimeError('MISSED_REPLAY_SETUP_CHANGED')
                    if previous != setup.status:
                        updates.append(deepcopy(setup) if not setup.status.is_terminal else setup)
                if not setup.status.is_terminal:
                    survivors.append(setup)
            active = survivors
        dirty = [(s.quote_watermark, s.candidate_id, s.simulation_policy_hash, s.status.value, s._loaded_watermark)
                 for s in active if s.quote_watermark != s._loaded_watermark]
        if dirty:
            with session(self.db_path) as con:
                cur = con.executemany('UPDATE missed_setups_v1 SET quote_watermark=? WHERE candidate_id=? '
                                      'AND simulation_policy_hash=? AND status=? AND quote_watermark=?', dirty)
                if cur.rowcount != len(dirty) and len(ticks) > 1:
                    raise RuntimeError('MISSED_REPLAY_SETUP_CHANGED')
        return updates

    def _evaluate_quote(self, setup, bid, ask, now, quote_id, planner=None):
        if now >= setup.generated_at_utc:
            # Never mutate from a quote older or duplicate. Same-ms different quote is accepted.
            if _is_stale_or_duplicate_tick(setup.quote_watermark, now, bid, ask, quote_id=quote_id):
                return
            watermark = _make_watermark(now, bid, ask, quote_id=quote_id)

            # 1. Giai đoạn WAITING_ENTRY:
            if setup.status in {MissedSetupStatus.DETECTED, MissedSetupStatus.WAITING_ENTRY}:
                if now > setup.expires_at_utc:
                    setup.status = MissedSetupStatus.EXPIRED_UNFILLED
                    setup.closed_at_utc = now
                    setup.outcome_known_at_utc = now
                    setup.quote_watermark = watermark
                    setup.realized_r = 0.0
                    setup.pnl_gross = 0.0
                    setup.pnl_net = 0.0
                    setup.total_costs = 0.0
                    return

                # Chỉ fill nếu tick xuất hiện sau thời điểm sinh
                if now >= setup.generated_at_utc:
                    entry_price = ask if setup.side == "BUY" else bid
                    # Chống trượt giá bất lợi quá mức cho phép
                    slippage_diff = abs(entry_price - setup.reference_entry)
                    max_allowed_slip = setup.reference_entry * (self.policy.max_slippage_pct / 100.0)
                    if slippage_diff <= max_allowed_slip:
                        if planner:
                            _, _, reason = planner(side=setup.side, entry=entry_price,
                                initial_stop=setup.stop_loss, current_stop=setup.stop_loss,
                                bid=bid, ask=ask, opened_at=now, now_utc=now)
                            if reason == 'INVALID_POSITION_DATA':
                                # A later executable quote may still permit this entry.
                                setup.quote_watermark = watermark
                                return
                        if self.fill_sizing_provider is not None:
                            setup.payload["fill_sizing_required"]=True
                            try:
                                setup.payload["sizing"]=self.fill_sizing_provider(setup,entry_price,now)
                                setup.payload["sizing_basis"]="BROKER_FILL_EQUITY"
                            except Exception as exc:
                                setup.payload["sizing"]=None
                                setup.payload["sizing_error"]=type(exc).__name__
                        setup.status = MissedSetupStatus.OPEN_SIMULATED
                        setup.hypothetical_entry = entry_price
                        setup.entered_at_utc = now
                        setup.quote_watermark = watermark
                        return
                if setup.quote_watermark != watermark:
                    setup.quote_watermark = watermark
                return

            # 2. Giai đoạn OPEN_SIMULATED:
            if setup.status == MissedSetupStatus.OPEN_SIMULATED:
                exit_price: float | None = None
                terminal_status: MissedSetupStatus | None = None
                stop = setup.payload.get('managed_stop', setup.stop_loss) if planner else setup.stop_loss

                # Kiểm tra chạm TP / SL
                if setup.side == "BUY":
                    # BUY thoát ở giá bid
                    if bid >= setup.take_profit:
                        terminal_status = MissedSetupStatus.TP_HIT
                        exit_price = setup.take_profit
                    elif bid <= stop:
                        terminal_status = MissedSetupStatus.SL_HIT
                        exit_price = bid
                else:
                    # SELL thoát ở giá ask
                    if ask <= setup.take_profit:
                        terminal_status = MissedSetupStatus.TP_HIT
                        exit_price = setup.take_profit
                    elif ask >= stop:
                        terminal_status = MissedSetupStatus.SL_HIT
                        exit_price = ask

                if terminal_status is None and planner and setup.entered_at_utc:
                    action, level, reason = planner(
                        side=setup.side, entry=setup.hypothetical_entry, initial_stop=setup.stop_loss,
                        current_stop=stop, bid=bid, ask=ask, opened_at=setup.entered_at_utc, now_utc=now)
                    if action == 'MODIFY_SL':
                        if (level is None or float(level) != setup.hypothetical_entry or
                                not (stop < float(level) < bid if setup.side == 'BUY' else ask < float(level) < stop)):
                            raise ValueError('SHADOW_EXIT_INVALID')
                        setup.payload.update(managed_stop=float(level), stop_applied_at=now.isoformat(),
                                             exit_plan_reason=reason)
                    elif action == 'CLOSE' and reason == 'TIME_EXIT':
                        terminal_status = MissedSetupStatus.TIME_EXIT
                        exit_price = bid if setup.side == 'BUY' else ask
                        setup.payload['exit_plan_reason'] = reason
                    elif action != 'HOLD' or level is not None or reason == 'INVALID_POSITION_DATA':
                        raise ValueError('SHADOW_EXIT_INVALID')

                # Kiểm tra time-exit nếu quá hạn nắm giữ
                if terminal_status is None and setup.entered_at_utc:
                    max_exit_time = setup.entered_at_utc + timedelta(minutes=self.policy.max_holding_minutes)
                    if now >= max_exit_time:
                        terminal_status = MissedSetupStatus.TIME_EXIT
                        exit_price = bid if setup.side == "BUY" else ask

                if terminal_status is not None and exit_price is not None:
                    setup.payload["exit_fill_basis"] = (
                        "LIMIT_TARGET" if terminal_status == MissedSetupStatus.TP_HIT else "EXECUTABLE_QUOTE"
                    )
                    self._finalize_terminal_trade(setup, terminal_status, exit_price, now, watermark)
                else:
                    setup.quote_watermark = watermark

    def on_candle(
        self,
        symbol: str,
        candle: Candle,
    ) -> list[MissedSetup]:
        """Cập nhật tiến trình mô phỏng bằng nến OHLC đã đóng."""
        now = candle.time_utc.astimezone(UTC)
        active_setups = load_active_missed_setups(self.db_path, symbol=symbol)
        updated_setups: list[MissedSetup] = []

        for setup in active_setups:
            if setup.simulation_policy_hash != self.policy_hash:
                continue
            # Managed fills require ordered executable quotes, not a reconstructed OHLC path.
            if setup.payload.get("simulation_unavailable_reason") or setup.payload.get('exit_package_pin'):
                continue
            # Never mutate from a quote older than the last observed event.
            if setup.quote_watermark:
                parts = setup.quote_watermark.split("|", 1)
                try:
                    wm_time = datetime.fromisoformat(parts[0]).astimezone(UTC)
                    if now <= wm_time:
                        continue
                except Exception:
                    pass
            if now < setup.generated_at_utc:
                continue
            watermark = now.isoformat()
            prev_status = setup.status

            # 1. Giai đoạn WAITING_ENTRY:
            if setup.status in {MissedSetupStatus.DETECTED, MissedSetupStatus.WAITING_ENTRY}:
                if now > setup.expires_at_utc:
                    setup.status = MissedSetupStatus.EXPIRED_UNFILLED
                    setup.closed_at_utc = now
                    setup.outcome_known_at_utc = now
                    setup.quote_watermark = watermark
                    setup.realized_r = 0.0
                    setup.pnl_gross = 0.0
                    setup.pnl_net = 0.0
                    setup.total_costs = 0.0
                    if update_missed_setup(self.db_path, setup, expected_status=prev_status):
                        updated_setups.append(setup)
                    continue

                if now >= setup.generated_at_utc:
                    # An OHLC open beyond the entry tolerance is not a fill.
                    max_slippage = setup.reference_entry * self.policy.max_slippage_pct / 100
                    if abs(candle.open - setup.reference_entry) > max_slippage:
                        setup.quote_watermark = watermark
                        update_missed_setup(self.db_path, setup, expected_status=prev_status)
                        continue
                    setup.status = MissedSetupStatus.OPEN_SIMULATED
                    setup.hypothetical_entry = candle.open
                    setup.entered_at_utc = now
                    setup.quote_watermark = watermark
                    if update_missed_setup(self.db_path, setup, expected_status=prev_status):
                        updated_setups.append(setup)
                continue

            # 2. Giai đoạn OPEN_SIMULATED:
            if setup.status == MissedSetupStatus.OPEN_SIMULATED:
                entry = setup.hypothetical_entry or setup.reference_entry
                tp_hit = False
                sl_hit = False

                if setup.side == "BUY":
                    if candle.high >= setup.take_profit:
                        tp_hit = True
                    if candle.low <= setup.stop_loss:
                        sl_hit = True
                else:
                    if candle.low <= setup.take_profit:
                        tp_hit = True
                    if candle.high >= setup.stop_loss:
                        sl_hit = True

                stop_gap = candle.open <= setup.stop_loss if setup.side == "BUY" else candle.open >= setup.stop_loss
                target_gap = candle.open >= setup.take_profit if setup.side == "BUY" else candle.open <= setup.take_profit
                if stop_gap or target_gap:
                    status = MissedSetupStatus.SL_HIT if stop_gap else MissedSetupStatus.TP_HIT
                    fill = candle.open if stop_gap else setup.take_profit
                    setup.payload["exit_fill_basis"] = "CANDLE_OPEN_GAP" if stop_gap else "LIMIT_TARGET"
                    self._finalize_terminal_trade(setup, status, fill, now, watermark)
                    if update_missed_setup(self.db_path, setup, expected_status=prev_status):
                        updated_setups.append(setup)
                    continue

                # Nếu cả TP và SL cùng bị chạm trong cùng một nến -> AMBIGUOUS
                if tp_hit and sl_hit:
                    setup.status = MissedSetupStatus.AMBIGUOUS
                    setup.ambiguity_details = {
                        "candle_time_utc": candle.time_utc.isoformat(),
                        "open": candle.open,
                        "high": candle.high,
                        "low": candle.low,
                        "close": candle.close,
                        "pessimistic_r": self._calc_r(setup, setup.stop_loss, entry),
                        "optimistic_r": self._calc_r(setup, setup.take_profit, entry),
                    }
                    self._finalize_terminal_trade(setup, MissedSetupStatus.AMBIGUOUS, None, now, watermark)
                    if update_missed_setup(self.db_path, setup, expected_status=prev_status):
                        updated_setups.append(setup)
                    continue

                if tp_hit:
                    self._finalize_terminal_trade(setup, MissedSetupStatus.TP_HIT, setup.take_profit, now, watermark)
                    if update_missed_setup(self.db_path, setup, expected_status=prev_status):
                        updated_setups.append(setup)
                    continue

                if sl_hit:
                    self._finalize_terminal_trade(setup, MissedSetupStatus.SL_HIT, setup.stop_loss, now, watermark)
                    if update_missed_setup(self.db_path, setup, expected_status=prev_status):
                        updated_setups.append(setup)
                    continue

                # Time exit kiểm tra theo nến
                if setup.entered_at_utc:
                    max_exit_time = setup.entered_at_utc + timedelta(minutes=self.policy.max_holding_minutes)
                    if now >= max_exit_time:
                        self._finalize_terminal_trade(setup, MissedSetupStatus.TIME_EXIT, candle.close, now, watermark)
                        if update_missed_setup(self.db_path, setup, expected_status=prev_status):
                            updated_setups.append(setup)

        return updated_setups

    def on_gap(
        self,
        symbol: str,
        *,
        start_time_utc: datetime | None = None,
        end_time_utc: datetime | None = None,
        reason: str = "RING_OVERFLOW",
        evidence: dict[str, Any] | None = None,
        account_fingerprint: str | None = None,
    ) -> list[MissedSetup]:
        """Mark setups that could have entered or exited during a missing interval."""
        now = (end_time_utc or datetime.now(UTC)).astimezone(UTC)
        if start_time_utc is not None and start_time_utc > now:
            raise ValueError("INVALID_MISSED_GAP_INTERVAL")
        active_setups = load_active_missed_setups(self.db_path, symbol=symbol if symbol else None)
        updated_setups: list[MissedSetup] = []

        for setup in active_setups:
            if setup.simulation_policy_hash != self.policy_hash:
                continue
            if account_fingerprint is not None and _setup_account_fingerprint(setup) != account_fingerprint:
                continue
            prev_status = setup.status
            if setup.generated_at_utc >= now or (setup.entered_at_utc and setup.entered_at_utc >= now):
                continue
            if setup.quote_watermark and datetime.fromisoformat(setup.quote_watermark.split("|", 1)[0]) >= now:
                continue
            if prev_status != MissedSetupStatus.OPEN_SIMULATED and start_time_utc and setup.expires_at_utc <= start_time_utc:
                continue
            watermark = _make_watermark(now, setup.stop_loss, setup.take_profit, quote_id=f"gap_{reason}")
            setup.reason = f"DATA_GAP: {reason}"
            setup.ambiguity_details = {
                "gap_reason": reason,
                "gap_start_utc": start_time_utc.isoformat() if start_time_utc else None,
                "gap_end_utc": now.isoformat(),
                "evidence": evidence or {},
                "prior_status": prev_status.value,
            }
            self._finalize_terminal_trade(setup, MissedSetupStatus.AMBIGUOUS, None, now, watermark)
            if update_missed_setup(self.db_path, setup, expected_status=prev_status):
                updated_setups.append(setup)

        return updated_setups

    def apply_correction(
        self,
        *,
        candidate_id: str,
        policy_hash: str,
        new_status: MissedSetupStatus,
        reason: str,
        details: dict[str, Any],
        time_utc: datetime,
    ) -> MissedSetup:
        """Đính chính kết quả khi có dữ liệu tới muộn hoặc sửa ambiguity."""
        setup = load_missed_setup(self.db_path, candidate_id, policy_hash)
        if setup is None:
            raise KeyError(f"missed setup not found: {candidate_id}")
        previous_status = setup.status.value

        corr_id = f"corr-{candidate_id}-{time_utc.timestamp()}"
        record_missed_correction(
            self.db_path,
            correction_id=corr_id,
            candidate_id=candidate_id,
            simulation_policy_hash=policy_hash,
            previous_status=previous_status,
            new_status=new_status.value,
            corrected_at_utc=time_utc,
            reason=reason,
            details=details,
        )

        setup.status = new_status
        setup.reason = f"CORRECTED: {reason}"
        if "hypothetical_exit" in details:
            setup.hypothetical_exit = float(details["hypothetical_exit"])
            entry = setup.hypothetical_entry or setup.reference_entry
            setup.realized_r = self._calc_r(setup, setup.hypothetical_exit, entry)
        setup.outcome_known_at_utc = time_utc.astimezone(UTC)
        update_missed_setup(self.db_path, setup, allow_terminal_override=True)
        return setup

    def _calc_r(self, setup: MissedSetup, exit_price: float, entry_price: float) -> float:
        risk_dist = abs(entry_price - setup.stop_loss)
        if risk_dist <= 1e-8:
            return 0.0
        if setup.side == "BUY":
            return round((exit_price - entry_price) / risk_dist, 4)
        return round((entry_price - exit_price) / risk_dist, 4)

    def _finalize_terminal_trade(
        self,
        setup: MissedSetup,
        status: MissedSetupStatus,
        exit_price: float | None,
        now: datetime,
        watermark: str,
    ) -> None:
        setup.status = status
        setup.hypothetical_exit = exit_price
        setup.closed_at_utc = now
        setup.outcome_known_at_utc = now
        setup.quote_watermark = watermark

        if exit_price is None:
            setup.realized_r = setup.pnl_gross = setup.pnl_net = setup.total_costs = None
            return

        entry = setup.hypothetical_entry or setup.reference_entry
        setup.realized_r = self._calc_r(setup, exit_price, entry)

        # Tính toán chi phí và PnL độc lập
        sizing = setup.payload.get("sizing")
        if setup.payload.get("fill_sizing_required") and sizing is None:
            setup.pnl_gross=setup.pnl_net=setup.total_costs=setup.realized_r=None
            return
        if sizing is not None:
            if not sizing["feasible"]:
                setup.pnl_gross = setup.pnl_net = setup.total_costs = None
                setup.realized_r = None
                return
            distance = abs(setup.reference_entry-setup.stop_loss)
            price_diff = exit_price-entry if setup.side == "BUY" else entry-exit_price
            gross = price_diff * float(sizing["stop_exposure"]) / distance
            if setup.payload.get("fill_sizing_required"):
                try:
                    if self.exit_profit_provider is None:
                        raise ValueError("SHADOW_EXIT_VALUATION_UNAVAILABLE")
                    gross = self.exit_profit_provider(setup,entry,exit_price,now)
                    setup.payload["exit_conversion_basis"]="BROKER_AT_EXIT"
                except Exception as exc:
                    setup.pnl_gross=setup.pnl_net=setup.total_costs=setup.realized_r=None
                    setup.payload["exit_valuation_error"]=type(exc).__name__
                    return
            # Frozen account conversion at setup, not a claim of exit-time broker conversion.
            cost = float(sizing["fee_exposure"])
            setup.pnl_gross = gross
            setup.total_costs = cost
            setup.pnl_net = gross-cost
            setup.realized_r = setup.pnl_net/float(sizing["initial_risk"])
            return
        lot = self.policy.default_lot
        contract = self.policy.contract_size
        cost = self.policy.commission_per_lot_roundtrip * lot
        price_diff = (exit_price - entry) if setup.side == "BUY" else (entry - exit_price)
        gross = price_diff * contract * lot
        net = gross - cost

        setup.total_costs = round(cost, 4)
        setup.pnl_gross = round(gross, 4)
        setup.pnl_net = round(net, 4)
