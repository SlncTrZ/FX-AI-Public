"""F10 sweep integration — watchdog planner wired to a fake broker (NEXT_SESSION §3).

Proves the wiring, not just the planner:
  * manual position without SL/TP is closed on the second sweep (first sweep
    only records first_seen; the 0.5s grace is measured from first detection),
  * manual position with SL/TP gets breakeven / trailing via update_protection,
  * FX-AI positions (magic 260904) and intent-owned positions are never touched,
  * an unknown nonzero magic is never touched,
  * broker failure fails closed: no crash, no send, action recorded failed.

No live broker, no live DB: tmp sqlite + FakeBroker only.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from forex_ai.execution.manual_watchdog_sweep import (
    ManualWatchdogSweepError,
    load_owned_position_identity,
    run_manual_watchdog_sweep,
)
from forex_ai.execution.mt5 import intent_comment
from forex_ai.journal.db import initialize, session
from forex_ai.mt5.contracts import SymbolContract, TickSnapshot

NOW = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)
SYMBOL = "XAUUSDc"


def _constants():
    return {
        "TRADE_ACTION_DEAL": 1,
        "TRADE_ACTION_SLTP": 6,
        "ORDER_TYPE_BUY": 0,
        "ORDER_TYPE_SELL": 1,
        "ORDER_FILLING_FOK": 0,
        "ORDER_FILLING_IOC": 1,
        "ORDER_FILLING_RETURN": 2,
        "ORDER_TIME_GTC": 0,
        "TRADE_RETCODE_DONE": 10009,
        "TRADE_RETCODE_DONE_PARTIAL": 10010,
        "POSITION_TYPE_BUY": 0,
        "POSITION_TYPE_SELL": 1,
    }


def _contract():
    return SymbolContract(
        symbol=SYMBOL, digits=2, point=0.01, trade_contract_size=100.0,
        trade_tick_size=0.01, volume_min=0.01, volume_max=100.0,
        volume_step=0.01, filling_mode=3,  # FOK|IOC flags (as in test_gate3_execution)
    )


def _tick(price: float = 3700.0):
    return TickSnapshot(
        symbol=SYMBOL, bid=price, ask=price + 0.05,
        time_msc=int(NOW.timestamp() * 1000), captured_at_utc=NOW,
    )


def _raw(ticket=9001, **kwargs):
    base = {
        "ticket": ticket, "symbol": SYMBOL, "type": 0, "volume": 0.01,
        "price_open": 3700.0, "price_current": 3700.0,
        "sl": 0.0, "tp": 0.0, "profit": 0.0, "magic": 0, "comment": "",
    }
    base.update(kwargs)
    return base


class FakeBroker:
    """Records every broker call; error modes flip per test."""

    def __init__(self):
        self.order_check_result: dict | None = {"retcode": 0}
        self.close_result: dict | None = {"retcode": 10009}
        self.modify_result: dict | None = {"retcode": 10009}
        self.order_checks: list[dict] = []
        self.closes: list[dict] = []
        self.modifies: list[dict] = []
        self.raise_on_close: BaseException | None = None
        self.raise_on_modify: BaseException | None = None

    def order_check(self, request):
        self.order_checks.append(request)
        return self.order_check_result

    def close_position(self, request):
        self.closes.append(request)
        if self.raise_on_close is not None:
            raise self.raise_on_close
        return self.close_result

    def update_protection(self, request):
        self.modifies.append(request)
        if self.raise_on_modify is not None:
            raise self.raise_on_modify
        return self.modify_result


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / "watchdog.db"
    initialize(path)
    return path


def _sweep(db_path, broker, raws, now=NOW, **kwargs):
    return run_manual_watchdog_sweep(
        db_path=db_path, broker=broker, raw_positions=raws,
        ticks={SYMBOL: _tick(price=kwargs.pop("tick_price", 3700.0))},
        contracts={SYMBOL: _contract()}, constants=_constants(),
        now_utc=now, fxai_magic=260904,
        allow_unprotected_close=kwargs.pop("allow_unprotected_close", True),
        account_fingerprint=kwargs.pop("account_fingerprint", None),
    )


def _insert_live_intent(db_path, ticket, intent_id="intent-watchdog-test01"):
    with session(db_path) as con:
        con.execute(
            """INSERT INTO order_intents_v1(
                intent_id,candidate_id,idempotency_key,symbol,side,volume,
                entry,stop_loss,take_profit,state,created_at_utc,
                broker_order_ticket,broker_position_ticket,filled_volume,updated_at_utc
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (intent_id, "cand-1", "idem-1", SYMBOL, "BUY", "0.01", "3700", "3695", "3715",
             "RECONCILED", NOW.isoformat(), 111, ticket, "0.01", NOW.isoformat()),
        )
    return intent_comment(intent_id)


def test_manual_unprotected_closed_on_second_sweep(db_path):
    broker = FakeBroker()
    raw = _raw()  # no SL/TP, magic 0
    first = _sweep(db_path, broker, [raw], now=NOW)
    assert broker.closes == []  # first sighting only records first_seen (grace)
    assert first.manual == 1 and first.held and first.held[0].reason == "MANUAL_GRACE_PERIOD"

    second = _sweep(db_path, broker, [raw], now=NOW + timedelta(seconds=15))
    assert len(broker.closes) == 1
    req = broker.closes[0]
    assert req["position"] == 9001 and req["symbol"] == SYMBOL
    assert req["magic"] == 0  # watchdog close, never FX-AI magic
    assert req["comment"].startswith("WATCHDOG:close:9001")
    assert req["type"] == 1  # ORDER_TYPE_SELL closes a BUY
    assert req["volume"] == pytest.approx(0.01)
    assert second.acted and second.acted[0].action == "CLOSE_MARKET"
    assert second.acted[0].sent is True


def test_new_version_old_worker_never_closes_but_preserves_protected_management(db_path):
    broker = FakeBroker()
    raw = _raw()
    _sweep(db_path, broker, [raw], now=NOW, allow_unprotected_close=False)
    result = _sweep(db_path, broker, [raw], now=NOW + timedelta(seconds=15),
                    allow_unprotected_close=False)
    assert broker.closes == [] and broker.order_checks == []
    assert result.skipped and result.skipped[0].reason == "MANUAL_CLOSE_OWNED_BY_NEW_WORKER"
    protected = _raw(sl=3695, tp=3715, price_current=3702.5)
    held = _sweep(db_path, broker, [protected], now=NOW + timedelta(seconds=16),
                  tick_price=3702.5, allow_unprotected_close=False)
    assert broker.modifies == []  # +0.5R no longer moves to breakeven
    assert held.held[0].reason == "MANUAL_BELOW_TRIGGERS"
    protected = _raw(sl=3695, tp=3715, price_current=3704.0)
    _sweep(db_path, broker, [protected], now=NOW + timedelta(seconds=17),
           tick_price=3704.0, allow_unprotected_close=False)
    assert len(broker.modifies) == 1
    assert broker.modifies[0]["sl"] == pytest.approx(3703.25)
    assert broker.modifies[0]["tp"] == pytest.approx(3715.0)


def test_manual_protected_half_r_holds_and_eight_r_trails_015r(db_path):
    broker = FakeBroker()
    raw = _raw(sl=3695.0, tp=3715.0, price_current=3702.5)
    held = _sweep(db_path, broker, [raw], now=NOW, tick_price=3702.5)
    assert broker.closes == [] and broker.modifies == []
    assert held.held[0].reason == "MANUAL_BELOW_TRIGGERS"

    raw = _raw(sl=3695.0, tp=3715.0, price_current=3704.0)  # +0.8R, R=5
    result = _sweep(db_path, broker, [raw], now=NOW, tick_price=3704.0)
    assert broker.closes == []
    assert len(broker.modifies) == 1
    req = broker.modifies[0]
    assert req["position"] == 9001 and req["sl"] == pytest.approx(3703.25)
    assert req["tp"] == pytest.approx(3715.0)  # TP untouched
    assert result.acted[0].reason == "MANUAL_TRAIL_0_15R"


def test_manual_trail_at_eight_r(db_path):
    broker = FakeBroker()
    raw = _raw(sl=3695.0, tp=3715.0, price_current=3704.0)  # +0.8R, R=5 -> 0.75
    result = _sweep(db_path, broker, [raw], now=NOW, tick_price=3704.0)
    assert len(broker.modifies) == 1
    assert broker.modifies[0]["sl"] == pytest.approx(3703.25)
    assert result.acted[0].reason == "MANUAL_TRAIL_0_15R"


def test_sweep_uses_persisted_original_r_after_stop_moved(db_path):
    broker = FakeBroker()
    first = _raw(sl=3695.0, tp=3715.0, price_current=3704.0)
    result = _sweep(db_path, broker, [first], now=NOW, tick_price=3704.0)
    assert result.acted[0].reason == "MANUAL_TRAIL_0_15R"
    assert broker.modifies[0]["sl"] == pytest.approx(3703.25)
    moved = _raw(sl=3703.25, tp=3715.0, price_current=3705.0)
    second = _sweep(db_path, broker, [moved], now=NOW + timedelta(seconds=15),
                    tick_price=3705.0)
    assert second.acted and second.acted[0].reason == "MANUAL_TRAIL_0_15R"
    assert broker.modifies[1]["sl"] == pytest.approx(3704.25)  # 3705 - 0.15*5
    pullback = _raw(sl=3704.25, tp=3715.0, price_current=3703.5)
    third = _sweep(db_path, broker, [pullback], now=NOW + timedelta(seconds=30),
                   tick_price=3703.5)
    assert len(broker.modifies) == 2
    assert third.held and third.held[0].reason == "MANUAL_BELOW_TRIGGERS"
    with session(db_path) as con:
        anchor = con.execute(
            "SELECT initial_sl,initial_r FROM manual_initial_r_v1 WHERE ticket=9001"
        ).fetchone()
    assert tuple(anchor) == ("3695.0", "5.0")


def test_sweep_already_trailed_stop_without_anchor_fails_closed(db_path):
    broker = FakeBroker()
    raw = _raw(sl=3701.0, tp=3715.0, price_current=3720.0)
    result = _sweep(db_path, broker, [raw], now=NOW, tick_price=3720.0)
    assert broker.modifies == []
    assert result.manual == 1
    assert result.held and result.held[0].reason == "MANUAL_ORIGINAL_R_UNVERIFIED"


def test_sweep_aligns_fractional_trail_to_contract_tick_and_sends(db_path):
    broker = FakeBroker()
    raw = _raw(sl=3694.9, tp=3715.0, price_current=3704.08)  # R=5.1, offset=0.765
    result = _sweep(db_path, broker, [raw], now=NOW, tick_price=3704.08)
    assert result.acted and result.acted[0].reason == "MANUAL_TRAIL_0_15R"
    assert len(broker.modifies) == 1
    assert broker.modifies[0]["sl"] == pytest.approx(3703.31)  # floor to 0.01 tick
    assert broker.modifies[0]["tp"] == pytest.approx(3715.0)


def test_sweep_sell_side_trails_015r_of_original_r(db_path):
    broker = FakeBroker()
    raw = _raw(type=1, sl=3705.0, tp=3680.0, price_current=3696.0)
    result = _sweep(db_path, broker, [raw], now=NOW, tick_price=3696.0)
    assert len(broker.modifies) == 1
    assert broker.modifies[0]["sl"] == pytest.approx(3696.75)
    assert broker.modifies[0]["tp"] == pytest.approx(3680.0)
    assert result.acted[0].reason == "MANUAL_TRAIL_0_15R"
    moved = _raw(type=1, sl=3696.75, tp=3680.0, price_current=3695.0)
    second = _sweep(db_path, broker, [moved], now=NOW + timedelta(seconds=15),
                    tick_price=3695.0)
    assert second.acted and second.acted[0].reason == "MANUAL_TRAIL_0_15R"
    assert broker.modifies[1]["sl"] == pytest.approx(3695.75)


def test_fxai_position_never_touched(db_path):
    broker = FakeBroker()
    raw = _raw(ticket=4757622148, magic=260904, comment="FXAI:intent-746429d5211f")
    for now in (NOW, NOW + timedelta(seconds=15), NOW + timedelta(seconds=30)):
        _sweep(db_path, broker, [raw], now=now)
    assert broker.closes == [] and broker.modifies == [] and broker.order_checks == []


def test_intent_owned_magic_zero_position_never_touched(db_path):
    comment = _insert_live_intent(db_path, ticket=9002)
    broker = FakeBroker()
    raw = _raw(ticket=9002, magic=0, comment=comment)  # magic 0 but intent-owned
    _sweep(db_path, broker, [raw], now=NOW + timedelta(seconds=15))
    assert broker.closes == [] and broker.modifies == []


def test_unknown_nonzero_magic_never_touched(db_path):
    broker = FakeBroker()
    raw = _raw(ticket=9003, magic=999999)  # another EA / unknown owner
    _sweep(db_path, broker, [raw], now=NOW + timedelta(seconds=15))
    assert broker.closes == [] and broker.modifies == []


def test_broker_close_failure_fails_closed(db_path):
    broker = FakeBroker()
    broker.raise_on_close = RuntimeError("MT5_REMOTE_DOWN")
    raw = _raw()
    _sweep(db_path, broker, [raw], now=NOW)
    result = _sweep(db_path, broker, [raw], now=NOW + timedelta(seconds=15))
    assert len(broker.closes) == 1  # one attempt, recorded
    assert result.failed and result.failed[0].action == "CLOSE_MARKET"
    assert "RuntimeError" in result.failed[0].reason


def test_order_check_failure_sends_nothing(db_path):
    broker = FakeBroker()
    broker.order_check_result = {"retcode": 10015}  # invalid price
    raw = _raw()
    _sweep(db_path, broker, [raw], now=NOW)
    result = _sweep(db_path, broker, [raw], now=NOW + timedelta(seconds=15))
    assert broker.closes == []
    assert result.failed and "ORDER_CHECK_FAILED" in result.failed[0].reason


def test_first_seen_survives_runner_restart(db_path):
    broker = FakeBroker()
    raw = _raw()
    _sweep(db_path, broker, [raw], now=NOW)  # runner instance 1
    # Fresh broker + fresh call = simulated worker restart; DB keeps first_seen.
    broker2 = FakeBroker()
    result = _sweep(db_path, broker2, [raw], now=NOW + timedelta(seconds=15))
    assert len(broker2.closes) == 1
    assert result.acted[0].action == "CLOSE_MARKET"


def test_sweep_aborts_when_ownership_unreadable(tmp_path):
    broker = FakeBroker()
    missing_dir = tmp_path / "no-such-dir" / "watchdog.db"
    with pytest.raises(ManualWatchdogSweepError):
        _sweep(missing_dir, broker, [_raw()], now=NOW)
    assert broker.closes == [] and broker.modifies == []


def test_foreign_account_intent_cannot_claim_current_manual_ticket(db_path):
    """An explicitly foreign intent ticket is not ownership on this account."""
    _insert_live_intent(db_path, ticket=9917, intent_id="intent-foreign")
    with session(db_path) as con:
        con.execute(
            """INSERT INTO execution_claims_v1(
                claim_id, account_fingerprint, candidate_id, intent_id,
                idempotency_key, worker_id, fence_digest, state,
                lease_expires_at_utc, claimed_at_utc, updated_at_utc
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            ("claim-foreign", "foreign-account", "cand-1", "intent-foreign",
             "idem-claim-foreign", "test-worker", "fence", "FILLED",
             NOW.isoformat(), NOW.isoformat(), NOW.isoformat()),
        )
    tickets, _ = load_owned_position_identity(
        db_path, account_fingerprint="current-account",
    )
    assert 9917 not in tickets
    own_tickets, _ = load_owned_position_identity(
        db_path, account_fingerprint="foreign-account",
    )
    assert 9917 in own_tickets
    broker = FakeBroker()
    protected_manual = _raw(ticket=9917, sl=3695.0, tp=3715.0)
    observed = _sweep(
        db_path, broker, [protected_manual],
        allow_unprotected_close=False, account_fingerprint="current-account",
    )
    assert observed.manual == 1
    assert not observed.skipped
