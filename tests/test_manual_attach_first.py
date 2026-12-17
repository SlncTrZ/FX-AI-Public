"""F10 initial protection at the broker boundary, without an MT5 connection."""

from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from forex_ai.execution.manual_bulk_close import process_manual_close_batch
from forex_ai.execution.manual_coordinator import process_manual_close
from forex_ai.execution.manual_mt5_adapter import ManualMT5Adapter
from forex_ai.journal.db import initialize
from tests.test_f10_protected_manager import NOW, Broker, row


class Client(Broker):
    def account_info(self):
        return {"equity": 5000}

    def constants(self):
        return {**super().constants(), "ORDER_TYPE_BUY": 0, "ORDER_TYPE_SELL": 1}

    def symbol_info(self, symbol):
        return {
            **super().symbol_info(symbol),
            "trade_stops_level": 0,
            "trade_freeze_level": 0,
        }

    def order_calc_profit(self, side, symbol, volume, entry, stop):
        return float(
            (D(str(stop)) - D(str(entry)))
            * D(str(volume))
            * 100
            * (1 if side == 0 else -1)
        )

    def update_protection(self, request):
        self.sends.append(request)
        if self.result == "timeout":
            raise TimeoutError
        if self.result == {"retcode": 10009}:
            self.row.update(sl=request["sl"], tp=request["tp"])
        return self.result


@pytest.fixture
def setup(tmp_path, monkeypatch):
    db = tmp_path / "journal.db"
    initialize(db)
    client = Client({**row(sl=0, tp=0, current=3700), "volume": 0.1})
    adapter = ManualMT5Adapter(client, clock=lambda: NOW)
    monkeypatch.setattr(
        adapter, "_validated_account", lambda: (client.account_info(), "fixture")
    )
    profile = SimpleNamespace(
        max_risk_per_trade_pct=D(2),
        max_risk_per_trade_amount=None,
        conservative_fee_per_lot=D(0),
        max_slippage_points=0,
    )
    monkeypatch.setattr("forex_ai.config.load_risk_profile", lambda **kw: profile)
    closes = []
    monkeypatch.setattr(
        adapter, "send_many", lambda rows, fp: closes.extend(rows) or []
    )
    monkeypatch.setattr(adapter, "check", lambda position: True)
    monkeypatch.setattr(adapter, "send", lambda position: closes.append(position))

    def poll(ms=100, bulk=True):
        now = NOW + timedelta(milliseconds=ms)
        args = {"db_path": db, "broker": adapter, "account_fingerprint": "fixture",
                "owned": lambda: (set(), set()), "clock": lambda: now}
        if bulk:
            return process_manual_close_batch(**args, detected_rows=[dict(client.row)])
        return (process_manual_close(**args, detected=dict(client.row), now_utc=now),)

    return client, closes, poll, profile


@pytest.mark.parametrize("bulk", [True, False])
@pytest.mark.parametrize(
    "sl,tp,expected",
    [(0, 0, (3695, 3710)), (3697, 0, (3697, 3706)), (0, 3730, (3695, 3730))],
)
def test_attach_only_missing_sides_after_grace(setup, bulk, sl, tp, expected):
    client, closes, poll, _ = setup
    client.row.update(sl=sl, tp=tp)
    poll(0, bulk)
    assert not client.sends and not closes
    poll(100, bulk)
    assert (client.row["sl"], client.row["tp"]) == expected
    assert len(client.sends) == 1 and not closes


def test_stricter_absolute_cap_and_costs(setup):
    client, closes, poll, profile = setup
    profile.max_risk_per_trade_amount = D(60)
    profile.conservative_fee_per_lot = D(10)
    profile.max_slippage_points = 10
    poll(0)
    poll()
    assert client.row["sl"] == 3697.2 and client.row["tp"] == 3705.6
    assert not closes


@pytest.mark.parametrize(
    "result", [None, "timeout", {"retcode": 10012}, {"retcode": 10008}]
)
def test_unknown_modify_never_double_dispatches(setup, result):
    client, closes, poll, _ = setup
    client.result = result
    for ms in (0, 100, 200, 300):
        poll(ms)
    assert len(client.sends) == 1 and not closes


def test_confirmed_rejection_uses_existing_close(setup):
    client, closes, poll, _ = setup
    client.result = {"retcode": 10016}
    poll(0)
    poll()
    assert len(client.sends) == len(closes) == 1


def test_owner_edit_during_preflight_blocks_both_sends(setup):
    client, closes, poll, _ = setup
    client.mutate_after_preflight = True
    poll(0)
    poll()
    assert not client.sends and not closes


def test_sell_attaches_and_trails_only_after_original_threshold(setup, tmp_path):
    from forex_ai.execution.manual_protection_manager import protect_once

    client, closes, poll, _ = setup
    client.row.update(type=1, price_current=3699.9)
    poll(0)
    poll()
    assert (client.row["sl"], client.row["tp"]) == (3705, 3690)
    adapter = ManualMT5Adapter(client, clock=lambda: NOW)
    adapter.fingerprint = lambda: "fixture"
    for bid, expected in ((3697.4, 3705), (3695.9, 3696.75), (3694.9, 3695.75)):
        client.row["price_current"] = bid
        protect_once(
            db_path=tmp_path / "journal.db",
            broker=adapter,
            raw=dict(client.row),
            account_fingerprint="fixture",
            owned_tickets=set(),
            owned_comments=set(),
            clock=lambda: NOW,
        )
        assert client.sends[-1]["sl"] == expected
        client.row["sl"] = expected
        assert client.row["tp"] == 3690
    assert len(client.sends) == 3 and not closes


def test_confirmed_owner_protection_during_grace_is_not_replaced(setup):
    client, closes, poll, _ = setup
    poll(0)
    client.row.update(sl=3680, tp=3750)
    poll()
    assert not client.sends and not closes


def test_partial_owner_edit_during_failed_check_prevents_close(setup):
    client, closes, poll, _ = setup
    client.mutate_after_preflight = True
    client.order_check_result = {"retcode": 10016}
    poll(0)
    poll()
    assert not client.sends and not closes


def test_gap_beyond_loss_budget_falls_back_without_widening(setup):
    client, closes, poll, _ = setup
    client.row["price_current"] = 3690
    poll(0)
    poll()
    assert not client.sends and len(closes) == 1


def test_late_readback_resolves_pending_without_repeated_dispatch(setup, tmp_path):
    from forex_ai.execution.manual_initial_protection import reconcile_initial

    client, closes, poll, _ = setup
    client.result = "timeout"
    poll(0)
    poll()
    db = tmp_path / "journal.db"
    assert not reconcile_initial(db, "fixture", client.row)
    client.row.update(sl=3695, tp=3710)
    assert reconcile_initial(db, "fixture", client.row)
    assert not closes and len(client.sends) == 1


def test_restoring_tp_after_trailing_uses_anchored_r(setup):
    client, closes, poll, _ = setup
    poll(0)
    poll(100)
    client.row.update(sl=3703.25, tp=0, price_current=3704)
    poll(200)
    poll(300)
    assert not closes and len(client.sends) == 2
    assert client.row["sl"] == 3703.25 and client.row["tp"] == 3710


def test_unsupported_calculator_falls_back_after_positive_readback(setup):
    client, closes, poll, _ = setup
    client.order_calc_profit = lambda *args: None
    poll(0)
    poll(100)
    assert len(closes) == 1 and not client.sends


@pytest.mark.parametrize("magic", [123, 260904])
def test_bot_or_foreign_position_never_repaired_or_closed(setup, magic):
    client, closes, poll, _ = setup
    client.row.update(magic=magic)
    poll(0)
    poll(100)
    assert not closes and not client.sends
