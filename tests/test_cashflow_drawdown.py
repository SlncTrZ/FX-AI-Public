"""Cashflow neutrality, stale journal gates and real trading-loss retention."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
import sqlite3
import pytest

from forex_ai.runtime.cashflow_drawdown import (
    CashflowReconciliationPending, reconciled_equity_drawdown,
)

UTC = timezone.utc
BASE = datetime(2026, 11, 3, 10, 0, tzinfo=UTC)
WEEK = BASE.replace(hour=0) - timedelta(days=BASE.weekday())
DAY = BASE.replace(hour=0)


@pytest.fixture
def ledger():
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE accounts(timestamp TEXT,login INTEGER,balance REAL,equity REAL)")
    con.execute("CREATE TABLE mt5_deals(ticket INTEGER,time INTEGER,time_msc INTEGER,"
                "type INTEGER,profit REAL,commission REAL,swap REAL,fee REAL)")
    yield con
    con.close()


def snap(db, seconds, balance, equity=None, login=31):
    at = BASE + timedelta(seconds=seconds)
    db.execute(
        "INSERT INTO accounts VALUES(?,?,?,?)",
        (at.isoformat(), login, float(balance), float(balance if equity is None else equity)),
    )


def deal(db, seconds, ticket, kind, pnl):
    at = BASE + timedelta(seconds=seconds)
    db.execute("INSERT INTO mt5_deals VALUES(?,?,?,?,?,?,?,?)",
               (ticket, int(at.timestamp()), int(at.timestamp()*1000),
                kind, float(pnl), 0, 0, 0))


def result(db, at, balance, equity=None):
    return reconciled_equity_drawdown(
        db, login=31, week_start=WEEK, day_start=DAY,
        captured_at_utc=BASE+timedelta(seconds=at),
        balance=D(str(balance)),
        equity=D(str(balance if equity is None else equity)),
    )


def test_temporary_91m_intermediate_snapshot_is_excluded_not_counted_as_loss(ledger):
    snap(ledger, 0, 2000)
    deal(ledger, 60, 1, 2, 100000000)
    snap(ledger, 65, 100002000)
    deal(ledger, 120, 2, 2, -9000000)
    snap(ledger, 125, 91002000)
    deal(ledger, 180, 3, 2, -91000000)
    snap(ledger, 185, 91002000)  # broker snapshot lagged final withdrawal
    snap(ledger, 205, 2000)
    deal(ledger, 240, 4, 1, 50)
    snap(ledger, 250, 2050)
    r = result(ledger, 251, 2050)
    assert r.drawdown_amount == D(0)
    assert r.peak_equity_adjusted == D(2050)
    assert r.skipped_inconsistent_snapshots == 1
    assert r.daily_reference_equity + r.daily_cash_after_reference == D(2000)


def test_profit_then_withdrawal_is_not_a_trading_loss(ledger):
    snap(ledger, 0, 1000)
    deal(ledger, 60, 1, 1, 250)
    snap(ledger, 70, 1250)
    deal(ledger, 120, 2, 2, -200)
    snap(ledger, 130, 1050)
    r = result(ledger, 140, 1050)
    assert r.drawdown_amount == D(0)
    assert r.weekly_reference_equity + r.weekly_cash_after_reference == D(800)


def test_real_trading_loss_after_withdrawal_remains_blockable(ledger):
    snap(ledger, 0, 1000)
    deal(ledger, 60, 1, 1, 200)
    snap(ledger, 70, 1200)
    deal(ledger, 120, 2, 2, -600)
    snap(ledger, 130, 600)
    deal(ledger, 180, 3, 1, -150)
    snap(ledger, 190, 450)
    r = result(ledger, 200, 450)
    assert r.peak_equity_adjusted == D(600)
    assert r.drawdown_amount == D(150)
    assert r.drawdown_amount > D("0.1") * D(450)


def test_floating_loss_retained_and_no_duplicate_cashflow(ledger):
    snap(ledger, 0, 1000)
    deal(ledger, 60, 1, 2, 1000)
    snap(ledger, 90, 2000, 1920)
    r = result(ledger, 100, 2000, 1920)
    assert r.drawdown_amount == D(80)
    assert r.daily_reference_equity + r.daily_cash_after_reference == D(2000)


def test_missing_cashflow_deal_fails_closed(ledger):
    snap(ledger, 0, 1000)
    snap(ledger, 60, 2000)
    with pytest.raises(CashflowReconciliationPending, match="CASHFLOW_LEDGER_INCOMPLETE"):
        result(ledger, 70, 2000)


def test_only_intermediate_broker_balance_without_settlement_fails_closed(ledger):
    snap(ledger, 0, 1000)
    deal(ledger, 60, 1, 2, 100000000)
    snap(ledger, 65, 100001000)
    deal(ledger, 120, 2, 2, -100000000)
    snap(ledger, 125, 100001000)
    with pytest.raises(CashflowReconciliationPending):
        result(ledger, 130, 1000)


def test_stale_latest_reconciled_snapshot_fails_closed(ledger):
    snap(ledger, 0, 1000)
    with pytest.raises(CashflowReconciliationPending):
        result(ledger, 300, 1000)


def test_shared_account_cohort_refuses_unattributed_deals(ledger):
    snap(ledger, 0, 1000)
    snap(ledger, 3, 1000, login=42)
    with pytest.raises(CashflowReconciliationPending, match="CASHFLOW_ACCOUNT_COHORT_AMBIGUOUS"):
        result(ledger, 15, 1000)


def test_decline_without_cashflow_is_true_drawdown(ledger):
    snap(ledger, 0, 1000, 1040)
    snap(ledger, 20, 1000, 950)
    r = result(ledger, 25, 1000, 950)
    assert r.drawdown_amount == D(90)


def test_production_builder_consumes_reconciled_cashflow_not_raw_balance(tmp_path):
    """Actual scanner/executor RiskContext builder, no broker/order API invoked."""
    from forex_ai.journal.db import initialize
    from forex_ai.mt5.contracts import AccountSnapshot, BrokerState
    from forex_ai.runtime.risk_context import build_risk_context

    db = tmp_path / "fixture.db"
    initialize(db)
    with sqlite3.connect(db) as con:
        for seconds, balance, equity in [
            (0, 1000, 1000), (70, 100001000, 100001000),
            (125, 91001000, 91001000), (190, 1000, 1000),
            (240, 1020, 1020),
        ]:
            t = BASE + timedelta(seconds=seconds)
            con.execute(
                "INSERT INTO accounts(timestamp,login,server,currency,balance,equity,raw_json)"
                " VALUES(?,?,?,?,?,?,?)",
                (t.isoformat(), 31, "test", "USD", balance, equity, "{}"),
            )
        for seconds, ticket, kind, pnl in [
            (60, 1, 2, 100000000), (120, 2, 2, -100000000),
            (230, 3, 1, 20),
        ]:
            t = BASE + timedelta(seconds=seconds)
            con.execute(
                "INSERT INTO mt5_deals(ticket,time,time_msc,type,profit,raw_json) VALUES(?,?,?,?,?,?)",
                (ticket, int(t.timestamp()), int(t.timestamp()*1000), kind, pnl, "{}"),
            )
    now = BASE + timedelta(seconds=241)
    broker = BrokerState(
        account=AccountSnapshot(login=31, server="test", currency="USD",
                                balance=1020, equity=1020, leverage=100,
                                captured_at_utc=now),
        contracts=(), ticks=(), reconciled_at_utc=now,
    )
    r = build_risk_context(db, broker, now_utc=now)
    assert r.drawdown_amount == D(0)
    assert r.high_water_mark == D(1020)
    assert r.daily_reference_equity + r.daily_net_cash_flow == D(1000)
    assert r.daily_realized_loss_amount == D(0)
    assert r.level_reference_equity is None  # no retroactive cashflow V0 reset


@pytest.mark.parametrize("gain, expected", [("3226.29", "37.94"), ("3158.773", "105.457"), ("3300", "0")])
def test_weekly_loss_nets_trading_deals_and_excludes_funding_and_future(ledger, gain, expected):
    from forex_ai.runtime.risk_context import _realized_loss, _weekly_net_realized_loss

    deal(ledger, 1, 1, 0, -3260)
    ledger.execute("UPDATE mt5_deals SET commission=-2, swap=-1, fee=-1.23 WHERE ticket=1")
    deal(ledger, 2, 2, 1, gain)
    deal(ledger, 3, 3, 2, -5000)
    deal(ledger, 5, 4, 1, -10000)

    as_of = BASE + timedelta(seconds=4)
    assert _weekly_net_realized_loss(ledger, WEEK, as_of) == D(expected)
    # Daily and weekly apply the SAME net realized accounting as-of the decision.
    assert _realized_loss(ledger, DAY, as_of) == D(expected)


def test_daily_net_realized_offsets_wins_and_ignores_future_or_funding(ledger):
    from forex_ai.runtime.risk_context import _realized_loss

    deal(ledger, 1, 1, 1, 200)
    deal(ledger, 2, 2, 1, -50)
    ledger.execute("UPDATE mt5_deals SET commission=-10 WHERE ticket=2")
    deal(ledger, 3, 3, 2, -10000)  # withdrawal, not trading
    deal(ledger, 5, 4, 1, -500)    # future loss, not yet known

    assert _realized_loss(ledger, DAY, BASE + timedelta(seconds=4)) == D(0)
    assert _realized_loss(ledger, DAY, BASE + timedelta(seconds=6)) == D(360)


def test_daily_net_realized_respects_millisecond_asof(ledger):
    from forex_ai.runtime.risk_context import _realized_loss

    deal(ledger, 2, 1, 1, -75)
    ledger.execute("UPDATE mt5_deals SET time_msc=time_msc+500 WHERE ticket=1")
    assert _realized_loss(ledger, DAY, BASE + timedelta(seconds=2)) == D(0)
    assert _realized_loss(ledger, DAY, BASE + timedelta(seconds=2, milliseconds=500)) == D(75)


def test_large_snapshot_window_preserves_weekly_reference(ledger):
    ledger.executemany(
        "INSERT INTO accounts VALUES(?,?,?,?)",
        ((BASE.isoformat(), 31, 1000, 1000) for _ in range(50001)),
    )
    replay = result(ledger, 1, 1000)
    assert replay.valid_snapshots == 50001
    assert replay.weekly_reference_equity == D(1000)


def test_same_login_on_two_servers_uses_separate_covered_deal_ledgers(tmp_path):
    from forex_ai.journal.db import initialize
    from forex_ai.journal.repository import upsert_mt5_deals
    from forex_ai.mt5.contracts import AccountSnapshot, BrokerState
    from forex_ai.runtime.risk_context import build_risk_context

    db = tmp_path / "scoped.db"
    initialize(db)
    now = BASE + timedelta(seconds=10)
    before = int(WEEK.timestamp()) - 1
    end = int(now.timestamp())
    at = BASE + timedelta(seconds=5)
    for server, currency, loss in (("Server A", "USD", 10), ("Server B", "EUR", 50)):
        with sqlite3.connect(db) as con:
            con.executemany(
                "INSERT INTO accounts(timestamp,login,server,currency,balance,equity,raw_json) VALUES(?,?,?,?,?,?,?)",
                [(BASE.isoformat(), 31, server, currency, 1000, 1000, "{}"),
                 (now.isoformat(), 31, server, currency, 1000-loss, 1000-loss, "{}")],
            )
        upsert_mt5_deals(db, [{"ticket": 7, "time": int(at.timestamp()),
                              "time_msc": int(at.timestamp() * 1000), "type": 1, "profit": -loss}],
                         account_identity=(31, server, currency), history_window=(before, end))

    for server, currency, loss in (("Server A", "USD", 10), ("Server B", "EUR", 50)):
        balance = 1000 - loss
        broker = BrokerState(account=AccountSnapshot(
            login=31, server=server, currency=currency, balance=balance,
            equity=balance, leverage=100, captured_at_utc=now,
        ), contracts=(), ticks=(), reconciled_at_utc=now)
        risk = build_risk_context(db, broker, now_utc=now)
        assert risk.daily_realized_loss_amount == D(loss)
        assert risk.weekly_realized_loss_amount == D(loss)
        assert risk.weekly_reference_equity == D(1000)
