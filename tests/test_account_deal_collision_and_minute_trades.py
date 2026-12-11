from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
import pytest

from forex_ai.journal.db import initialize
from forex_ai.journal.repository import upsert_mt5_deals
from forex_ai.dashboard.server import read_equity_history, LIVE_ACCOUNT

UTC = timezone.utc


def test_two_accounts_same_ticket_no_collision(tmp_path, monkeypatch):
    db_file = tmp_path / "test_collision.db"
    initialize(db_file)
    monkeypatch.setattr("forex_ai.dashboard.server.load_runtime_config", lambda: type("C", (), {"db_path": db_file})())

    acc_a = (1001, "Broker-ServerA", "USD")
    deals_a = [
        {
            "ticket": 500, "order": 101, "time": 1700000000, "time_msc": 1700000000000,
            "type": 0, "entry": 0, "magic": 777, "position_id": 9001,
            "symbol": "XAUUSD", "volume": 0.1, "price": 2600.0, "commission": -1.0,
            "swap": 0.0, "profit": 0.0, "fee": 0.0, "reason": 0, "comment": "entry A"
        },
        {
            "ticket": 501, "order": 102, "time": 1700000060, "time_msc": 1700000060000,
            "type": 1, "entry": 1, "magic": 777, "position_id": 9001,
            "symbol": "XAUUSD", "volume": 0.1, "price": 2610.0, "commission": -1.0,
            "swap": 0.0, "profit": 100.0, "fee": 0.0, "reason": 0, "comment": "exit A"
        }
    ]
    upsert_mt5_deals(db_file, deals_a, account_identity=acc_a, history_window=(1700000000, 1700000100))

    # Ingest Account B with identical tickets 500 and 501 but different geometry
    acc_b = (2002, "Broker-ServerB", "EUR")
    deals_b = [
        {
            "ticket": 500, "order": 201, "time": 1700001000, "time_msc": 1700001000000,
            "type": 1, "entry": 0, "magic": 888, "position_id": 9002,
            "symbol": "EURUSD", "volume": 1.0, "price": 1.0500, "commission": -5.0,
            "swap": 0.0, "profit": 0.0, "fee": 0.0, "reason": 0, "comment": "entry B"
        },
        {
            "ticket": 501, "order": 202, "time": 1700001060, "time_msc": 1700001060000,
            "type": 0, "entry": 1, "magic": 888, "position_id": 9002,
            "symbol": "EURUSD", "volume": 1.0, "price": 1.0450, "commission": -5.0,
            "swap": 0.0, "profit": 500.0, "fee": 0.0, "reason": 0, "comment": "exit B"
        }
    ]
    upsert_mt5_deals(db_file, deals_b, account_identity=acc_b, history_window=(1700001000, 1700001100))

    # Add account snapshot for baseline
    with sqlite3.connect(db_file) as con:
        con.execute(
            "INSERT INTO accounts(snapshot_id, login, server, currency, timestamp, balance, equity, margin, free_margin, raw_json) "
            "VALUES(1, ?, ?, ?, '2023-11-14T22:13:20Z', 1000.0, 1000.0, 0.0, 1000.0, '{}')",
            acc_a
        )
        con.execute(
            "INSERT INTO accounts(snapshot_id, login, server, currency, timestamp, balance, equity, margin, free_margin, raw_json) "
            "VALUES(2, ?, ?, ?, '2023-11-14T22:30:00Z', 5000.0, 5000.0, 0.0, 5000.0, '{}')",
            acc_b
        )

    # 1. Test reading for Account A
    monkeypatch.setattr(LIVE_ACCOUNT, "snapshot", lambda: {
        "state": "LIVE", "bound": True,
        "identity": {"login": acc_a[0], "server": acc_a[1], "currency": acc_a[2]}
    })
    monkeypatch.setattr("forex_ai.dashboard.server.account_matches", lambda ident: True)
    monkeypatch.setattr("forex_ai.risk.account_guard.load_bound_fingerprint", lambda: "fp_a")
    monkeypatch.setattr("forex_ai.risk.account_guard.account_fingerprint", lambda ident: "fp_a" if ident["login"] == 1001 else "fp_b")

    res_a = read_equity_history()
    assert res_a["account"]["login"] == 1001
    assert len(res_a["trades"]) == 1
    t_a = res_a["trades"][0]
    assert t_a["symbol"] == "XAUUSD"
    assert t_a["side"] == "BUY"
    assert t_a["volume"] == 0.1
    assert t_a["price_open"] == 2600.0
    assert t_a["price_close"] == 2610.0
    assert t_a["profit"] == 100.0
    assert t_a["net_profit"] == 98.0  # 100 profit - 1 commission entry - 1 commission exit

    # 2. Test reading for Account B
    monkeypatch.setattr(LIVE_ACCOUNT, "snapshot", lambda: {
        "state": "LIVE", "bound": True,
        "identity": {"login": acc_b[0], "server": acc_b[1], "currency": acc_b[2]}
    })
    monkeypatch.setattr("forex_ai.risk.account_guard.load_bound_fingerprint", lambda: "fp_b")

    res_b = read_equity_history()
    assert res_b["account"]["login"] == 2002
    assert len(res_b["trades"]) == 1
    t_b = res_b["trades"][0]
    assert t_b["symbol"] == "EURUSD"
    assert t_b["side"] == "SELL"
    assert t_b["volume"] == 1.0
    assert t_b["price_open"] == 1.0500
    assert t_b["price_close"] == 1.0450
    assert t_b["profit"] == 500.0
    assert t_b["net_profit"] == 490.0  # 500 - 5 entry - 5 exit

    monkeypatch.setattr(LIVE_ACCOUNT, "snapshot", lambda: {"state": "UNAVAILABLE"})
    monkeypatch.setattr("forex_ai.risk.account_guard.load_bound_fingerprint", lambda: "fp_a")
    assert read_equity_history()["trades"][0]["net_profit"] == 98.0

    # A pre-migration account row lacks geometry. B owns the remaining legacy
    # ticket row, so displaying its geometry against A's PnL is invalid.
    with sqlite3.connect(db_file) as con:
        con.execute("UPDATE mt5_account_deals SET entry=NULL, symbol=NULL, position_id=NULL WHERE login=?", (acc_a[0],))
    legacy = read_equity_history()
    assert legacy["account"]["login"] == acc_a[0]
    assert legacy["trades"] == []
    assert legacy["trade_history"]["reason"] == "UNVERIFIED_DEAL_GEOMETRY"


def test_minute_trade_points_growth_curve(tmp_path, monkeypatch):
    db_file = tmp_path / "test_minute.db"
    initialize(db_file)
    monkeypatch.setattr("forex_ai.dashboard.server.load_runtime_config", lambda: type("C", (), {"db_path": db_file})())

    acc = (1001, "ServerA", "USD")
    deals = [
        # Deal 1: entry
        {"ticket": 1, "order": 10, "time": 1700000000, "time_msc": 1700000000000, "type": 0, "entry": 0, "magic": 1, "position_id": 100, "symbol": "BTCUSD", "volume": 0.1, "price": 90000.0, "profit": 0.0, "commission": 0.0, "swap": 0.0, "fee": 0.0},
        # Deal 2: exit at minute 28333333 (1700000040 s -> minute 1700000040//60*60 = 1700000040 - 40 = 1700000000), profit +20
        {"ticket": 2, "order": 11, "time": 1700000040, "time_msc": 1700000040000, "type": 1, "entry": 1, "magic": 1, "position_id": 100, "symbol": "BTCUSD", "volume": 0.05, "price": 90200.0, "profit": 10.0, "commission": 0.0, "swap": 0.0, "fee": 0.0},
        {"ticket": 22, "order": 11, "time": 1700000041, "time_msc": 1700000041000, "type": 1, "entry": 1, "magic": 1, "position_id": 100, "symbol": "BTCUSD", "volume": 0.05, "price": 90200.0, "profit": 10.0, "commission": 0.0, "swap": 0.0, "fee": 0.0},

        # Deal 3: entry
        {"ticket": 3, "order": 20, "time": 1700000010, "time_msc": 1700000010000, "type": 0, "entry": 0, "magic": 1, "position_id": 200, "symbol": "XAUUSD", "volume": 0.1, "price": 2600.0, "profit": 0.0, "commission": 0.0, "swap": 0.0, "fee": 0.0},
        # Deal 4: exit in SAME minute (time 1700000050), profit +15
        {"ticket": 4, "order": 21, "time": 1700000050, "time_msc": 1700000050000, "type": 1, "entry": 1, "magic": 1, "position_id": 200, "symbol": "XAUUSD", "volume": 0.1, "price": 2615.0, "profit": 15.0, "commission": 0.0, "swap": 0.0, "fee": 0.0},

        # Deal 5: entry
        {"ticket": 5, "order": 30, "time": 1700000110, "time_msc": 1700000110000, "type": 0, "entry": 0, "magic": 1, "position_id": 300, "symbol": "EURUSD", "volume": 1.0, "price": 1.0500, "profit": 0.0, "commission": 0.0, "swap": 0.0, "fee": 0.0},
        # Deal 6: exit in NEXT minute (time 1700000120), profit -10
        {"ticket": 6, "order": 31, "time": 1700000120, "time_msc": 1700000120000, "type": 1, "entry": 1, "magic": 1, "position_id": 300, "symbol": "EURUSD", "volume": 1.0, "price": 1.0490, "profit": -10.0, "commission": 0.0, "swap": 0.0, "fee": 0.0},
    ]
    upsert_mt5_deals(db_file, deals, account_identity=acc, history_window=(1700000000, 1700000200))

    with sqlite3.connect(db_file) as con:
        con.execute(
            "INSERT INTO accounts(snapshot_id, login, server, currency, timestamp, balance, equity, margin, free_margin, raw_json) "
            "VALUES(1, ?, ?, ?, '2023-11-14T22:13:20Z', 1000.0, 1000.0, 0.0, 1000.0, '{}')",
            acc
        )

    monkeypatch.setattr(LIVE_ACCOUNT, "snapshot", lambda: {
        "state": "LIVE", "bound": True,
        "identity": {"login": acc[0], "server": acc[1], "currency": acc[2]}
    })
    monkeypatch.setattr("forex_ai.dashboard.server.account_matches", lambda ident: True)
    monkeypatch.setattr("forex_ai.risk.account_guard.load_bound_fingerprint", lambda: "fp_a")
    monkeypatch.setattr("forex_ai.risk.account_guard.account_fingerprint", lambda ident: "fp_a")

    unbound_history = read_equity_history()
    assert unbound_history["bind_baseline"] is None
    assert unbound_history["minute_trade_points"] == []
    with sqlite3.connect(db_file) as con:
        con.execute(
            "INSERT INTO audit_events(timestamp_utc,epoch_ms,event_type,source,entity_id,payload_json) "
            "VALUES (?,?,?,?,?,?)",
            ("2023-11-14T22:13:19Z", 1699999999000, "ACCOUNT_BOUND", "fixture", "fp_a",
             json.dumps({"balance": 1000, "equity": 1002})),
        )
    res = read_equity_history()
    assert res["bind_baseline"] == 1000.0
    pts = res["minute_trade_points"]
    assert len(pts) == 3

    # Point 0: Origin at bind baseline
    assert pts[0]["cumulative_trades"] == 0
    assert pts[0]["balance"] == 1000.0
    assert pts[0]["cumulative_pnl"] == 0.0

    # Point 1: 2 trades in 1st minute with +35 USD total
    assert pts[1]["trades_in_minute"] == 2
    assert pts[1]["cumulative_trades"] == 2
    assert pts[1]["minute_net_pnl"] == 35.0
    assert pts[1]["cumulative_pnl"] == 35.0
    assert pts[1]["balance"] == 1035.0
    assert pts[1]["observed_balance"] is None
    assert pts[0]["observed_equity"] == 1002

    # Point 2: 1 trade in 2nd minute with -10 USD total
    assert pts[2]["trades_in_minute"] == 1
    assert pts[2]["cumulative_trades"] == 3
    assert pts[2]["minute_net_pnl"] == -10.0
    assert pts[2]["cumulative_pnl"] == 25.0
    assert pts[2]["balance"] == 1025.0

    # A pre-bind missing legacy row is part of the opening balance already.
    with sqlite3.connect(db_file) as con:
        con.execute(
            "INSERT INTO mt5_account_deals(login,server,currency,ticket,time,type) VALUES(?,?,?,?,?,?)",
            (*acc, 1000, 1699999900, 0),
        )
    pre_bind = read_equity_history()
    assert pre_bind["trade_history"]["state"] == "PARTIAL"
    assert pre_bind["minute_history_state"] == "AVAILABLE"
    assert pre_bind["minute_trade_points"] == pts

    # An unknown deal within the growth window still prevents a misleading line.
    with sqlite3.connect(db_file) as con:
        con.execute(
            "INSERT INTO mt5_account_deals(login,server,currency,ticket,time,type) VALUES(?,?,?,?,?,?)",
            (*acc, 1001, 1700000045, 0),
        )
    post_bind = read_equity_history()
    assert post_bind["minute_history_state"] == "PARTIAL"
    assert post_bind["minute_trade_points"] == pts[:1]
