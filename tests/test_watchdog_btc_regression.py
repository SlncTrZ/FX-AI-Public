"""Isolated regression tests for WATCHDOG-BTC (manual BTCUSDm protection).

Proves:
- Unprotected manual BTCUSDm (magic=0, sl=0, tp=0) is closed on its exact ticket
  by poll_watchdog after grace, stays ACK (not CLOSED) until positive broker
  readback via reconcile_pending_claims.
- Protected manual BTCUSDm (sl>0, tp>0) and strategy-owned BTCUSDm (magic=260904
  or owned ticket/comment) are never closed.
- run_manual_watchdog_sweep delegates unprotected closes when
  allow_unprotected_close=False (execute_pending path) and closes when True.
No live broker or network access.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from forex_ai.execution.manual_close_claim import claim_state
from forex_ai.execution.manual_runner import poll_watchdog, reconcile_pending_claims
from forex_ai.execution.manual_trade_watchdog import GRACE_SECONDS
from forex_ai.execution.manual_watchdog_sweep import run_manual_watchdog_sweep
from forex_ai.journal.db import initialize
from forex_ai.mt5.contracts import SymbolContract, TickSnapshot


class _FakeWatchdogBroker:
    def __init__(self, rows: list[dict], *, fp: str = "fp-btc-test") -> None:
        self._fp = fp
        self._rows = [dict(r) for r in rows]
        self.sent_tickets: list[int] = []
        self.deals: list[dict] = []

    def fingerprint(self) -> str:
        return self._fp

    def positions(self) -> list[dict]:
        return [dict(r) for r in self._rows]

    def check(self, position: dict) -> bool:
        return True

    def send(self, position: dict) -> dict:
        ticket = int(position["ticket"])
        self.sent_tickets.append(ticket)
        return {"retcode": 10009, "deal": 900001, "order": ticket, "volume": position["volume"]}

    def close_position_on_broker(self, ticket: int, when_utc: datetime) -> None:
        self._rows = [r for r in self._rows if int(r["ticket"]) != ticket]
        self.deals.append(
            {
                "ticket": 900001,
                "order": ticket,
                "symbol": "BTCUSDm",
                "position_id": ticket,
                "entry": 1,  # DEAL_ENTRY_OUT
                "time_msc": int(when_utc.timestamp() * 1000),
                "volume": 0.01,
                "price": 96500.0,
            }
        )

    def history_deals(self, _start: float, _end: float) -> list[dict]:
        return list(self.deals)


class _FakeSweepBroker:
    def __init__(self) -> None:
        self.closed_requests: list[dict] = []
        self.modifies: list[dict] = []

    def order_check(self, request: dict) -> dict:
        return {"retcode": 0, "comment": "ok"}

    def close_position(self, request: dict) -> dict:
        self.closed_requests.append(dict(request))
        return {"retcode": 10009, "deal": 900002}

    def update_protection(self, request: dict) -> dict:
        self.modifies.append(dict(request))
        return {"retcode": 10009}


def _btc_contract(symbol: str = "BTCUSDm") -> SymbolContract:
    return SymbolContract(
        symbol=symbol,
        digits=2,
        point=Decimal("0.01"),
        trade_contract_size=Decimal("1"),
        trade_tick_size=Decimal("0.01"),
        volume_min=Decimal("0.01"),
        volume_max=Decimal("100"),
        volume_step=Decimal("0.01"),
        trade_stops_level=0,
        trade_freeze_level=0,
        trade_mode=4,
        order_mode=15,
        filling_mode=1,
        expiration_mode=15,
        trade_allowed=True,
        market_orders_allowed=True,
        session_open=True,
        currency_base="BTC",
        currency_profit="USD",
        currency_margin="USD",
    )


def _btc_tick(now_utc: datetime, symbol: str = "BTCUSDm") -> TickSnapshot:
    return TickSnapshot(
        symbol=symbol,
        bid=Decimal("96500.00"),
        ask=Decimal("96520.00"),
        time_msc=int(now_utc.timestamp() * 1000),
        captured_at_utc=now_utc,
    )


def test_poll_watchdog_closes_unprotected_btc_and_requires_readback(tmp_path: Path) -> None:
    db_path = tmp_path / "watchdog_btc.sqlite"
    initialize(db_path)

    t0 = datetime(2026, 12, 5, 5, 7, 9, tzinfo=UTC)
    now_ref = [t0]

    unprotected_ticket = 5576529389
    protected_ticket = 5576531590
    strategy_ticket = 5576539999

    broker = _FakeWatchdogBroker(
        [
            {
                "ticket": unprotected_ticket,
                "symbol": "BTCUSDm",
                "type": 0,
                "volume": 0.01,
                "price_open": 96500.0,
                "price_current": 96510.0,
                "sl": 0.0,
                "tp": 0.0,
                "magic": 0,
                "comment": "",
            },
            {
                "ticket": protected_ticket,
                "symbol": "BTCUSDm",
                "type": 0,
                "volume": 0.1,
                "price_open": 96400.0,
                "price_current": 96510.0,
                "sl": 95800.0,
                "tp": 97500.0,
                "magic": 0,
                "comment": "",
            },
            {
                "ticket": strategy_ticket,
                "symbol": "BTCUSDm",
                "type": 0,
                "volume": 0.02,
                "price_open": 96450.0,
                "price_current": 96510.0,
                "sl": 0.0,
                "tp": 0.0,
                "magic": 260904,
                "comment": "FXAI:intent-1",
            },
        ]
    )

    # First poll: records first_seen, stays in grace.
    first_outcomes = poll_watchdog(
        db_path=db_path,
        broker=broker,
        now_utc=now_ref[0],
        owned=lambda: (set(), set()),
        clock=lambda: now_ref[0],
        reconcile_due=False,
    )
    assert broker.sent_tickets == []
    assert "GRACE" in first_outcomes

    # Second poll past GRACE_SECONDS: closes ONLY unprotected manual BTC ticket.
    now_ref[0] = t0 + timedelta(seconds=GRACE_SECONDS + 0.2)
    second_outcomes = poll_watchdog(
        db_path=db_path,
        broker=broker,
        now_utc=now_ref[0],
        owned=lambda: (set(), set()),
        clock=lambda: now_ref[0],
        reconcile_due=False,
    )
    assert broker.sent_tickets == [unprotected_ticket]
    assert "ACK_NOT_CLOSED" in second_outcomes
    # ACK != CLOSED: claim must still be ACK until positive broker readback.
    st_ack = claim_state(db_path, broker.fingerprint(), unprotected_ticket)
    assert st_ack is not None and st_ack[0] == "ACK"

    # Reconcile BEFORE broker actually removes position/records deal: remains ACK.
    now_ref[0] = now_ref[0] + timedelta(seconds=1)
    reconcile_pending_claims(
        db_path=db_path,
        broker=broker,
        account_fingerprint=broker.fingerprint(),
        clock=lambda: now_ref[0],
    )
    st_still_ack = claim_state(db_path, broker.fingerprint(), unprotected_ticket)
    assert st_still_ack is not None and st_still_ack[0] == "ACK"

    # Broker confirms position gone + EXIT_OUT deal: reconcile clears claim (None = CLOSED).
    broker.close_position_on_broker(unprotected_ticket, now_ref[0])
    reconcile_outcomes = reconcile_pending_claims(
        db_path=db_path,
        broker=broker,
        account_fingerprint=broker.fingerprint(),
        clock=lambda: now_ref[0],
    )
    assert any(f"RECONCILE:{unprotected_ticket}:CLOSED_VERIFIED" in o for o in reconcile_outcomes)
    st_closed = claim_state(db_path, broker.fingerprint(), unprotected_ticket)
    assert st_closed is not None and st_closed[0] == "CLOSED_VERIFIED"


def test_sweep_respects_allow_unprotected_close_flag_for_btc(tmp_path: Path) -> None:
    db_path = tmp_path / "sweep_btc.sqlite"
    initialize(db_path)
    t0 = datetime(2026, 12, 5, 5, 7, 9, tzinfo=UTC)
    raw_positions = [
        {
            "ticket": 5576529389,
            "symbol": "BTCUSDm",
            "type": 0,
            "volume": 0.01,
            "price_open": 96500.0,
            "price_current": 96510.0,
            "sl": 0.0,
            "tp": 0.0,
            "magic": 0,
            "comment": "",
        }
    ]
    ticks = {"BTCUSDm": _btc_tick(t0)}
    contracts = {"BTCUSDm": _btc_contract()}
    constants = {
        "TRADE_RETCODE_DONE": 10009,
        "TRADE_ACTION_DEAL": 1,
        "TRADE_ACTION_SLTP": 6,
        "ORDER_TYPE_BUY": 0,
        "ORDER_TYPE_SELL": 1,
        "ORDER_TIME_GTC": 0,
        "ORDER_FILLING_FOK": 0,
        "ORDER_FILLING_IOC": 1,
        "ORDER_FILLING_RETURN": 2,
    }

    # Path A: execute_pending.py uses allow_unprotected_close=False -> skips to dedicated watchdog.
    broker_delegated = _FakeSweepBroker()
    res_delegated = run_manual_watchdog_sweep(
        db_path=db_path,
        broker=broker_delegated,
        raw_positions=raw_positions,
        ticks=ticks,
        contracts=contracts,
        constants=constants,
        now_utc=t0,
        allow_unprotected_close=False,
    )
    assert broker_delegated.closed_requests == []
    assert any(s.reason == "MANUAL_CLOSE_OWNED_BY_NEW_WORKER" for s in res_delegated.skipped)

    # Path B: sweep with allow_unprotected_close=True closes exact ticket after grace.
    broker_close = _FakeSweepBroker()
    run_manual_watchdog_sweep(
        db_path=db_path,
        broker=broker_close,
        raw_positions=raw_positions,
        ticks=ticks,
        contracts=contracts,
        constants=constants,
        now_utc=t0,
        allow_unprotected_close=True,
    )
    res_acted = run_manual_watchdog_sweep(
        db_path=db_path,
        broker=broker_close,
        raw_positions=raw_positions,
        ticks=ticks,
        contracts=contracts,
        constants=constants,
        now_utc=t0 + timedelta(seconds=1),
        allow_unprotected_close=True,
    )
    assert len(broker_close.closed_requests) == 1
    assert broker_close.closed_requests[0]["position"] == 5576529389
    assert len(res_acted.acted) == 1


def test_sweep_protected_btc_trails_015r_with_persisted_original_r(tmp_path: Path) -> None:
    db_path = tmp_path / "sweep_btc_trail.sqlite"
    initialize(db_path)
    t0 = datetime(2026, 12, 5, 5, 7, 9, tzinfo=UTC)
    base = {
        "ticket": 5576531590,
        "symbol": "BTCUSDm",
        "type": 0,
        "volume": 0.1,
        "price_open": 58000.0,
        "price_current": 58080.0,  # +0.8R of original R=100
        "sl": 57900.0,
        "tp": 58300.0,
        "magic": 0,
        "comment": "",
    }
    ticks = {"BTCUSDm": _btc_tick(t0)}
    contracts = {"BTCUSDm": _btc_contract()}
    constants = {
        "TRADE_RETCODE_DONE": 10009,
        "TRADE_ACTION_DEAL": 1,
        "TRADE_ACTION_SLTP": 6,
        "ORDER_TYPE_BUY": 0,
        "ORDER_TYPE_SELL": 1,
        "ORDER_TIME_GTC": 0,
        "ORDER_FILLING_FOK": 0,
        "ORDER_FILLING_IOC": 1,
        "ORDER_FILLING_RETURN": 2,
    }

    broker = _FakeSweepBroker()
    first = run_manual_watchdog_sweep(
        db_path=db_path, broker=broker, raw_positions=[dict(base)],
        ticks=ticks, contracts=contracts, constants=constants,
        now_utc=t0, fxai_magic=260904, allow_unprotected_close=False,
    )
    assert first.acted and first.acted[0].reason == "MANUAL_TRAIL_0_15R"
    assert broker.modifies[0]["position"] == 5576531590
    assert broker.modifies[0]["sl"] == 58065.0  # 58080 - 0.15*100
    assert broker.modifies[0]["tp"] == 58300.0  # TP untouched

    # Broker readback now carries the moved stop; original R must stay 100.
    moved = {**base, "sl": 58065.0, "price_current": 58120.0}
    second = run_manual_watchdog_sweep(
        db_path=db_path, broker=broker, raw_positions=[moved],
        ticks=ticks, contracts=contracts, constants=constants,
        now_utc=t0 + timedelta(seconds=15), fxai_magic=260904,
        allow_unprotected_close=False,
    )
    assert second.acted and second.acted[0].reason == "MANUAL_TRAIL_0_15R"
    assert broker.modifies[1]["sl"] == 58105.0  # 58120 - 15

    pullback = {**moved, "sl": 58105.0, "price_current": 58090.0}
    third = run_manual_watchdog_sweep(
        db_path=db_path, broker=broker, raw_positions=[pullback],
        ticks=ticks, contracts=contracts, constants=constants,
        now_utc=t0 + timedelta(seconds=30), fxai_magic=260904,
        allow_unprotected_close=False,
    )
    assert len(broker.modifies) == 2  # trailing never loosens on pullback
    assert third.held and third.held[0].reason == "MANUAL_TRAIL_ALREADY_TIGHT"
