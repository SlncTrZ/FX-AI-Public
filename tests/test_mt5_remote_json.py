"""RPyC record transport: one string by value, no per-field netrefs."""
from __future__ import annotations

from collections import namedtuple
from datetime import datetime, timezone
import json

import pytest

from forex_ai.mt5.client import MT5Client
from test_mt5_external_client import runtime_config

UTC = timezone.utc
FIELDS = (
    "ticket order time time_msc type entry magic position_id reason volume "
    "price commission swap profit fee symbol comment external_id"
)
Deal = namedtuple("Deal", FIELDS)
Order = namedtuple("Order", "ticket time_setup time_done type state volume_initial "
                   "volume_current price_open sl tp symbol comment")
Position = namedtuple("Position", "ticket time type volume price_open sl tp "
                       "price_current profit symbol comment")


def deals_250():
    out = []
    for i in range(250):
        out.append(Deal(
            ticket=700000+i, order=600000+i, time=1793700000+i,
            time_msc=1793700000000+i*1000, type=2 if i == 0 else 1,
            entry=0 if i == 0 else 1, magic=0, position_id=800000+i,
            reason=0, volume=0.01, price=2750.10, commission=-0.02,
            swap=-0.01, profit=1000000.0 if i == 0 else round((-1)**i*i*0.05, 2),
            fee=-0.01, symbol="" if i == 0 else "XAUUSDm",
            comment="finance" if i == 0 else "XAU ✦ test", external_id=f"ref-{i}",
        ))
    return out


class FakeMT5:
    def __init__(self, *, empty=False):
        self.empty = empty
        self.deals = deals_250()
        self.orders = [Order(900001, 1, 2, 0, 3, 0.01, 0, 2750.0,
                             2745.0, 2760.0, "XAUUSDm", "order")]
        self.positions = [Position(880001, 1, 0, 0.01, 2751.0, 2748.0,
                                   2759.0, 2752.0, 1.0, "XAUUSDm", "position")]
        self.history_dates = []

    def history_deals_get(self, start, end):
        assert start.tzinfo == UTC and end.tzinfo == UTC and end >= start
        self.history_dates.append(("deals", start, end))
        return None if self.empty else self.deals

    def history_orders_get(self, start, end):
        self.history_dates.append(("orders", start, end))
        return None if self.empty else self.orders

    def positions_get(self):
        return None if self.empty else self.positions


class FakeRpycConn:
    def __init__(self, mt5):
        self.mt5 = mt5
        self.requests = []

    def eval(self, expression):
        self.requests.append(expression)
        # Evaluate only the adapter's trusted static code, emulating the Wine
        # process. The type sent across this fake connection must be a string.
        assert expression.startswith("__import__('json').dumps(")
        return eval(expression, {"mt5": self.mt5, "datetime": __import__("datetime")})


def external_client(mt5):
    client = MT5Client(runtime_config())
    remote = FakeRpycConn(mt5)
    client._external_conn = remote
    return client, remote


def test_250_deals_roundtrip_without_schema_or_pnl_loss():
    mt5 = FakeMT5()
    client, conn = external_client(mt5)
    source = mt5.deals
    result = client.history_deals(1793700000.5, 1793710000.5)
    assert len(result) == 250
    assert result == [row._asdict() for row in source]
    assert all(type(row) is dict for row in result)
    assert type(result) is list
    assert len(conn.requests) == 1
    assert mt5.history_dates[0][1].microsecond == 500000
    net = lambda row: sum(row[k] for k in ("profit", "commission", "swap", "fee"))
    expected = round(sum(net(row._asdict()) for row in source if row.symbol), 4)
    observed = round(sum(net(row) for row in result if row["symbol"]), 4)
    assert observed == expected
    assert result[1]["comment"] == "XAU ✦ test"
    assert sum(row["type"] == 2 for row in result) == 1
    assert all(row["ticket"] for row in result)


def test_positions_and_orders_roundtrip_without_netref_attributes():
    mt5 = FakeMT5()
    client, conn = external_client(mt5)
    orders = client.history_orders(1793700000, 1793710000)
    positions = client.positions()
    assert orders == [r._asdict() for r in mt5.orders]
    assert positions == [r._asdict() for r in mt5.positions]
    assert len(conn.requests) == 2
    assert all("dumps(" in expression for expression in conn.requests)
    assert positions[0]["sl"] == 2748.0
    assert positions[0]["tp"] == 2759.0


def test_empty_broker_sets_preserve_prior_list_semantics():
    mt5 = FakeMT5()
    mt5.deals = mt5.orders = mt5.positions = ()
    client, conn = external_client(mt5)
    assert client.history_deals(1793700000, 1793710000) == []
    assert client.history_orders(1793700000, 1793710000) == []
    assert client.positions() == []
    assert len(conn.requests) == 3


def test_broker_none_is_not_an_empty_snapshot():
    client, _ = external_client(FakeMT5(empty=True))
    for call in (client.positions, lambda: client.history_deals(1793700000, 1793710000),
                 lambda: client.history_orders(1793700000, 1793710000)):
        with pytest.raises(RuntimeError, match="MT5_RECORD_QUERY_UNAVAILABLE"):
            call()


@pytest.mark.parametrize(
    "invalid", [[], None, 0, '{"unexpected":"payload"}', '[1,2]', "not json"]
)
def test_invalid_transport_never_falls_back_to_expensive_netref_walk(invalid):
    client, _ = external_client(FakeMT5())
    client._remote_eval = lambda expr: invalid
    with pytest.raises((ValueError, TypeError, json.JSONDecodeError)):
        client.history_deals(1793700000, 1793710000)


def test_managed_adapter_remote_eval_also_returns_plain_json():
    client = MT5Client(runtime_config())
    remote = FakeRpycConn(FakeMT5())
    class Local:
        _container = remote
    client.mt5 = Local()
    assert len(client.history_deals(1793700000, 1793710000)) == 250
    assert type(client.positions()) is list
    assert len(remote.requests) == 2
