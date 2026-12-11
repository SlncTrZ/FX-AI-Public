"""P1: repeated scanner ticks must not revoke an active approved reservation.

Duplicate-key identity changes are still blocked by RiskReservationStore.reserve.
This regression prevents a scanner replay from overwriting the first valid
admission with RESERVATION_IDENTITY_MISMATCH while preserving ALL hard gates.
"""
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
import json

from forex_ai.integration.engine import DecisionOrchestrator, StrategyBinding
from forex_ai.journal.db import initialize, session
from forex_ai.risk.broker_engine import RiskContext
from forex_ai.strategy.contracts import MarketSnapshot, StrategyConfig, StrategyVersion
from tests.test_integration_phase import (
    NOW, _fixture_strategy, _profile, _account, _contract, _tick, _safety,
    _calc_profit, _calc_margin,
)


def _fixture(tmp_path):
    db = tmp_path / "p1-rescan.db"
    initialize(db)
    from tests.execution_fixture import certified_test_config
    cfg = certified_test_config(
        db, sid="fixture", version="1", symbol="EURUSD", decision_timeframe="M5",
        parameters={"sizing_mode": "risk_budget", "proposed_risk_pct": "1", "decision_timeframe": "M5"},
        now=NOW,
    )
    frozen = {}

    def repeated_candidate(snapshot, config, now):
        from dataclasses import replace as _replace
        if "initial" not in frozen:
            frozen["initial"] = _fixture_strategy(snapshot, config, now)
        res = frozen["initial"]
        if res.candidate is not None:
            return _replace(res, candidate=_replace(res.candidate, market_snapshot_fingerprint=snapshot.decision_fingerprint))
        return res

    orch = DecisionOrchestrator(
        db_path=db, risk_profile=_profile(),
        strategies=(StrategyBinding(repeated_candidate, cfg),),
    )
    arguments = {
        "account": _account(), "contract": _contract(), "safety": _safety(),
        "risk_context": RiskContext(
            daily_reference_equity=D("10000"),
            weekly_reference_equity=D("10000"),
        ),
        "calc_profit": _calc_profit, "calc_margin": _calc_margin,
    }
    return db, orch, frozen, arguments


def _scan(orch, args, *, seconds=0, gate_ok=True):
    from forex_ai.strategy.contracts import Candle, TimeframeSnapshot
    now = NOW + timedelta(seconds=seconds)
    delta = .00001 * seconds
    bar = Candle(now - timedelta(minutes=5), 1.099, 1.101, 1.098, 1.1, 100.0)
    market = MarketSnapshot(
        "EURUSD", now, int(now.timestamp() * 1000),
        1.09990 + delta, 1.10000 + delta, {"M5": TimeframeSnapshot("M5", (bar,))},
        metadata={"canonical_symbol": "EURUSD", "broker_symbol": "EURUSD"},
    )
    tick = _tick().model_copy(update={
        "bid": market.bid, "ask": market.ask,
        "time_msc": market.market_time_msc, "captured_at_utc": now,
    })
    return orch.scan(
        market, tick=tick, now_utc=now,
        deterministic_gate_ok=gate_ok,
        deterministic_gate_reason="WEEKEND_ENTRY_CUTOFF", **args,
    )[0]


def _journal(db):
    with session(db) as con:
        risks = [
            (row["approved"], tuple(json.loads(row["reason_codes_json"])))
            for row in con.execute(
                "SELECT approved,reason_codes_json FROM risk_decisions_v1"
            )
        ]
        admits = [
            (row["admissible"], row["reason"])
            for row in con.execute(
                "SELECT admissible,reason FROM admissibility_decisions_v1"
            )
        ]
        reserved = [
            (row["reservation_id"], row["state"], row["candidate_id"])
            for row in con.execute("SELECT * FROM risk_reservations_v1")
        ]
    return risks, admits, reserved


def test_active_reservation_quote_replay_preserves_original_admission(tmp_path):
    db, orch, frozen, args = _fixture(tmp_path)
    first = _scan(orch, args)
    assert first.executable and first.reservation_id
    original = _journal(db)
    assert original[0] == [(1, ())]
    assert original[1] == [(1, "APPROVED")]
    assert len(original[2]) == 1

    # Same candidate ID across moving ticks (real journal showed 29 rescans).
    replay = _scan(orch, args, seconds=3)
    assert not replay.executable  # No duplicate dispatch authorization.
    assert replay.reservation_id is None
    assert "ACTIVE_RESERVATION_ALREADY_HELD" in replay.blocked_reasons
    assert _journal(db) == original  # No new veto / overwritten approval.
    assert frozen["initial"].candidate.candidate_id == original[2][0][2]
    with session(db) as con:
        audit = con.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type='ACTIVE_RESERVATION_RESCAN_SKIPPED'"
        ).fetchone()[0]
        assert audit == 1


def test_deterministic_gate_still_overrides_active_reservation(tmp_path):
    db, orch, _, args = _fixture(tmp_path)
    first = _scan(orch, args)
    assert first.executable
    veto = _scan(orch, args, seconds=3, gate_ok=False)
    assert not veto.executable
    assert "WEEKEND_ENTRY_CUTOFF" in veto.blocked_reasons
    risks, admits, reservations = _journal(db)
    assert admits[-1] == (0, "WEEKEND_ENTRY_CUTOFF")
    assert reservations[0][0] == first.reservation_id


def test_kill_switch_does_not_use_duplicate_reservation_shortcut(tmp_path):
    db, orch, _, args = _fixture(tmp_path)
    first = _scan(orch, args)
    assert first.executable
    orch.risk_profile = _profile().model_copy(update={"kill_switch": True})
    after = _scan(orch, args, seconds=3)
    assert not after.executable
    assert after.risk_result is not None
    assert "KILL_SWITCH_ACTIVE" in after.risk_result.reason_codes
    risks, admits, reservations = _journal(db)
    assert risks[-1][0] == 0
    assert len(reservations) == 1


def test_changed_candidate_identity_is_not_treated_as_same_reservation(tmp_path):
    from dataclasses import replace
    db, orch, cache, args = _fixture(tmp_path)
    first = _scan(orch, args)
    assert first.executable
    original = cache["initial"]
    cache["initial"] = replace(
        original, candidate=replace(original.candidate, side="SELL"),
    )
    changed = _scan(orch, args, seconds=3)
    assert not changed.executable
    assert "ACTIVE_RESERVATION_ALREADY_HELD" not in changed.blocked_reasons
    assert changed.risk_result is not None
    assert "INVALID_PRICE_ORDER" in changed.risk_result.reason_codes


def test_policy_change_must_not_reuse_old_reservation_authority(tmp_path):
    db, orch, cache, args = _fixture(tmp_path)
    first = _scan(orch, args)
    assert first.executable
    orch.risk_profile = _profile().model_copy(update={"max_active_orders": 4})
    changed = _scan(orch, args, seconds=3)
    assert not changed.executable
    assert "ACTIVE_RESERVATION_ALREADY_HELD" not in changed.blocked_reasons
    assert changed.risk_result is not None
    with session(db) as con:
        assert con.execute(
            "SELECT COUNT(*) FROM risk_reservations_v1"
        ).fetchone()[0] == 1


def test_candidate_capacity_fenced_across_concurrent_policy_keys_and_accounts(tmp_path):
    """Different idempotency and opportunity hashes cannot double-reserve a candidate."""
    from concurrent.futures import ThreadPoolExecutor
    from forex_ai.risk.reservations import (
        CurrencyConversionSpec, ReservationRequest,
        RiskReservationStore, derive_account_fingerprint,
    )

    db = tmp_path / "cross-policy-atomic.db"
    acct_a = derive_account_fingerprint(777, "SYNTHETIC-A", "USD")
    acct_b = derive_account_fingerprint(778, "SYNTHETIC-B", "USD")
    conversion = CurrencyConversionSpec(
        account_currency="USD", equity=D("1000"),
        equity_currency="USD", risk_amount_currency="USD",
        budget_currency="USD", account_units_per_usd=D("1"),
    )
    def reserve(idx, account_fp=acct_a):
        request = ReservationRequest(
            account_fingerprint=account_fp,
            opportunity_id=f"opportunity-{idx}",
            candidate_id="same-candidate-p1",
            idempotency_key=f"changed-policy-{idx}",
            strategy_id="fixture",
            symbol="EURUSD", side="BUY", correlation_group="USD_MAJOR",
            volume=D("0.02"), volume_min=D("0.01"), volume_max=D("10"),
            volume_step=D("0.01"), risk_amount=D("9"), margin_required=D("12"),
            per_trade_budget=D("100"), total_risk_budget=D("500"),
            correlated_risk_budget=D("500"), max_active_orders=10,
            lease_seconds=300, conversion=conversion,
        )
        return RiskReservationStore(db).reserve(request, now_utc=NOW)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(reserve, range(8)))
    assert sum(x.approved for x in results) == 1
    assert all(
        x.approved or x.reason_codes == ("DUPLICATE_ACTIVE_CANDIDATE",)
        for x in results
    )
    store = RiskReservationStore(db)
    assert len(store.list_active_reservations(acct_a)) == 1

    other_account = reserve(100, acct_b)
    assert other_account.approved
    assert len(store.list_active_reservations(acct_a)) == 1
    assert len(store.list_active_reservations(acct_b)) == 1


def test_latest_risk_denial_never_masked_by_older_approval(tmp_path):
    """Previously approved candidate cannot override a newer persisted risk veto."""
    from dataclasses import replace
    from forex_ai.journal.integration_repository import persist_risk_result

    db, orch, _, args = _fixture(tmp_path)
    first = _scan(orch, args)
    assert first.executable and first.risk_result and first.risk_result.approved
    denied = replace(
        first.risk_result, approved=False,
        safety_snapshot_fingerprint="changed-safety-evidence",
        reason_codes=("NEWER_SAFETY_DENIAL",),
    )
    persist_risk_result(db, denied, created_at_utc=NOW + timedelta(seconds=1))
    later = _scan(orch, args, seconds=3)
    assert not later.executable
    assert "ACTIVE_RESERVATION_ALREADY_HELD" not in later.blocked_reasons
    assert later.risk_result is not None and not later.risk_result.approved
    # W6/G3 (2026-11-21): re-reserve now uses a per-round key, so the
    # candidate-level DUPLICATE_ACTIVE_CANDIDATE guard fires instead of the
    # same-key RESERVATION_IDENTITY_MISMATCH check. The entry is still
    # blocked and the newer denial still wins; only the code differs.
    assert "DUPLICATE_ACTIVE_CANDIDATE" in later.risk_result.reason_codes
    with session(db) as con:
        events = con.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type='ACTIVE_RESERVATION_RESCAN_SKIPPED'"
        ).fetchone()[0]
        assert events == 0
