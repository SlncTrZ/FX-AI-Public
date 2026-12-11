"""F10 adapter — guarded MT5 request must be the one checked before send.
Wing: code | Topic: manual-watchdog | Updated: 2026-11-21 15:55
"""
from datetime import UTC, datetime

import pytest

from forex_ai.execution.manual_close_claim import DefinitelyNotSent
from forex_ai.execution.manual_mt5_adapter import ManualMT5Adapter

NOW = datetime(2026, 11, 21, 8, tzinfo=UTC)
RAW = {"ticket": 17, "symbol": "XAUUSDc", "type": 0, "magic": 0,
       "volume": 0.01, "sl": 0.0, "tp": 0.0, "comment": "", "price_open": 3700.0,
       "price_current": 3700.0, "profit": 0.0}


class Client:
    def __init__(self):
        self.rows = [RAW]
        self.requests = []
        self.checked = []
        self.price = 3700.0

    def account_info(self):
        return {"server": "demo", "login": 1, "currency": "USD"}

    def positions(self):
        return self.rows

    def symbol_info(self, symbol):
        return {"name": symbol, "digits": 2, "point": 0.01, "trade_tick_size": 0.01,
                "trade_contract_size": 100, "volume_min": 0.01, "volume_max": 100,
                "volume_step": 0.01, "trade_mode": 4, "order_mode": 1, "filling_mode": 3}

    def tick(self, symbol):
        return {"bid": self.price, "ask": self.price + 0.05,
                "time_msc": int(NOW.timestamp() * 1000)}

    def constants(self):
        return {"POSITION_TYPE_BUY": 0, "POSITION_TYPE_SELL": 1,
                "SYMBOL_TRADE_MODE_DISABLED": 0, "SYMBOL_ORDER_MARKET": 1}

    def execution_constants(self):
        return {"TRADE_ACTION_DEAL": 1, "ORDER_TYPE_BUY": 0, "ORDER_TYPE_SELL": 1,
                "ORDER_TIME_GTC": 0, "ORDER_FILLING_FOK": 0, "ORDER_FILLING_IOC": 1,
                "ORDER_FILLING_RETURN": 2}

    def order_check(self, request):
        self.checked.append(dict(request))
        return {"retcode": 0}

    def close_position(self, request):
        self.requests.append(dict(request))
        return {"retcode": 10009, "order": 900, "volume": 0.01}


def test_adapter_uses_real_request_builder_and_bound_account(monkeypatch):
    client = Client()
    monkeypatch.setattr("forex_ai.execution.manual_mt5_adapter.assert_account_matches",
                        lambda account, require_binding: "account-a")
    adapter = ManualMT5Adapter(client, clock=lambda: NOW)
    assert adapter.fingerprint() == "account-a"
    assert adapter.check(RAW)
    response = adapter.send(RAW)
    assert response is not None and response["order"] == 900
    assert client.requests == client.checked
    assert client.requests[0]["position"] == 17
    assert client.requests[0]["magic"] == 0


def test_adapter_rejects_protection_added_after_check(monkeypatch):
    client = Client()
    monkeypatch.setattr("forex_ai.execution.manual_mt5_adapter.assert_account_matches",
                        lambda account, require_binding: "account-a")
    adapter = ManualMT5Adapter(client, clock=lambda: NOW)
    assert adapter.check(RAW)
    client.rows = [{**RAW, "sl": 3695.0, "tp": 3715.0}]
    with pytest.raises(DefinitelyNotSent):
        adapter.send(RAW)
    assert client.requests == []


def test_adapter_rejects_invalid_protection_and_stale_quote(monkeypatch):
    client = Client()
    monkeypatch.setattr("forex_ai.execution.manual_mt5_adapter.assert_account_matches",
                        lambda account, require_binding: "account-a")
    adapter = ManualMT5Adapter(client, clock=lambda: NOW)
    assert adapter.check(RAW)
    client.rows = [{**RAW, "sl": float("nan")}]
    with pytest.raises(DefinitelyNotSent):
        adapter.send(RAW)
    assert client.requests == []

    client.rows = [RAW]
    client.tick = lambda symbol: {"bid": 3700.0, "ask": 3700.05,
                                  "time_msc": int(NOW.timestamp() * 1000) - 60_000}
    with pytest.raises(RuntimeError, match="MANUAL_TICK_STALE_OR_FUTURE"):
        adapter.check(RAW)
    assert client.requests == []


def test_adapter_refuses_stale_checked_quote_before_send(monkeypatch):
    client = Client()
    monkeypatch.setattr("forex_ai.execution.manual_mt5_adapter.assert_account_matches",
                        lambda account, require_binding: "account-a")
    adapter = ManualMT5Adapter(client, clock=lambda: NOW)
    assert adapter.check(RAW)
    client.tick = lambda symbol: {"bid": 3700.0, "ask": 3700.05,
                                  "time_msc": int(NOW.timestamp() * 1000) - 60_000}
    with pytest.raises(DefinitelyNotSent):
        adapter.send(RAW)
    assert client.requests == []


def test_adapter_refuses_send_without_exact_preflight(monkeypatch):
    client = Client()
    monkeypatch.setattr("forex_ai.execution.manual_mt5_adapter.assert_account_matches",
                        lambda account, require_binding: "account-a")
    adapter = ManualMT5Adapter(client, clock=lambda: NOW)
    assert adapter.check(RAW)
    client.price = 3701.0
    with pytest.raises(DefinitelyNotSent, match="PREFLIGHT_MISMATCH"):
        adapter.send({**RAW, "volume": 0.02})
    assert client.requests == []

def test_adapter_reprices_and_rechecks_before_send_after_valid_quote_drift(monkeypatch):
    client = Client()
    monkeypatch.setattr("forex_ai.execution.manual_mt5_adapter.assert_account_matches",
                        lambda account, require_binding: "account-a")
    adapter = ManualMT5Adapter(client, clock=lambda: NOW)
    assert adapter.check(RAW)
    client.price = 3701.0  # BTC-like price movement, greater than 20-point tolerance
    result = adapter.send(RAW)
    assert result is not None and result["retcode"] == 10009
    assert len(client.checked) == 2  # Exact replacement request was preflighted
    assert len(client.requests) == 1
    assert client.requests[0] == client.checked[-1]
    assert client.requests[0]["price"] == 3701.0


def test_adapter_never_sends_if_refreshed_quote_preflight_is_rejected(monkeypatch):
    client = Client()
    monkeypatch.setattr("forex_ai.execution.manual_mt5_adapter.assert_account_matches",
                        lambda account, require_binding: "account-a")
    adapter = ManualMT5Adapter(client, clock=lambda: NOW)
    assert adapter.check(RAW)
    client.price = 3701.0
    client.order_check = lambda request: {"retcode": 10030}
    with pytest.raises(DefinitelyNotSent, match="QUOTE_RECHECK_REJECTED"):
        adapter.send(RAW)
    assert not client.requests
