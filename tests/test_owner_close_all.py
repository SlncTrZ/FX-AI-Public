"""Exercise Owner CLOSE ALL using broker fakes and a disposable journal."""
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from forex_ai.dashboard import close_all as lane
from forex_ai.dashboard.setup_v2 import SetupDenied
from forex_ai.execution.manual_close_claim import pending_close_claims
from forex_ai.journal.db import initialize
from forex_ai.mt5.client import MT5Client
from forex_ai.risk.account_guard import bind_account
from scripts.release_account_preflight import _verify_drained_journal


class Broker:
    account = {"login": 42, "server": "fixture", "currency": "USD", "margin_mode": 2,
               "trade_allowed": True, "trade_expert": True}

    def __init__(self):
        self.account = self.account.copy()
        self.rows = [
            dict(ticket=17, identifier=71, symbol="EURUSDm", type=0, volume=.1,
                 price_open=1.04, price_current=1.05, magic=0, sl=1.03, tp=1.06),
            dict(ticket=18, identifier=81, symbol="BTCUSDm", type=1, volume=.2,
                 price_open=90000, price_current=89000, magic=260904, sl=91000, tp=88000),
        ]
        self.sends = []
        self.deals = []
        self.lost = None
        self.drift = False

    def account_info(self):
        return self.account.copy()

    def terminal_info(self):
        return {"connected": True, "trade_allowed": True, "tradeapi_disabled": False}

    def positions(self):
        return [row.copy() for row in self.rows]

    def symbol_info(self, symbol):
        return {"name": symbol, "digits": 5, "point": .00001, "trade_contract_size": 100000.,
                "volume_min": .01, "volume_step": .01, "volume_max": 100., "filling_mode": 2,
                "trade_mode": 4, "order_mode": 1}

    def tick(self, symbol):
        return {"bid": 1.05, "ask": 1.0501, "time_msc": int(datetime.now(UTC).timestamp() * 1000)}

    def constants(self):
        return {"POSITION_TYPE_BUY": 0, "POSITION_TYPE_SELL": 1, "SYMBOL_TRADE_MODE_DISABLED": 0,
                "SYMBOL_ORDER_MARKET": 1}

    def execution_constants(self):
        return {"TRADE_ACTION_DEAL": 1, "ORDER_TYPE_BUY": 0, "ORDER_TYPE_SELL": 1,
                "ORDER_TIME_GTC": 0, "ORDER_FILLING_IOC": 1}

    def order_check(self, request):
        return {"retcode": 0}

    def close_position_if_unchanged(self, request, *, account, position, max_price_change):
        assert account == (42, "fixture", "USD")
        ticket, symbol, side, volume, identifier = position
        assert (request["position"], request["symbol"], request["type"], request["volume"]) == (ticket, symbol, 1 - side, volume)
        assert max_price_change > 0
        self.sends.append(ticket)
        if ticket == self.lost:
            raise TimeoutError
        self.rows = [row for row in self.rows if row["ticket"] != ticket]
        self.deals.append(dict(position_id=identifier, entry=1, symbol=symbol, order=ticket+100,
                               time_msc=int(datetime.now(UTC).timestamp()*1000), ticket=ticket+200, volume=volume))
        return {"sent": True, "response": {"retcode": 10009, "order": ticket+100, "volume": volume}}

    def history_deals(self, start, end):
        if self.drift:
            self.account["login"] = 99
        return self.deals


@pytest.fixture
def case(tmp_path, monkeypatch):
    from forex_ai.integration import adapters

    db = tmp_path / "forex.db"
    initialize(db)
    broker = Broker()
    binding = tmp_path / "account_fingerprint"
    fingerprint = bind_account(broker.account, path=binding)
    monkeypatch.setattr(adapters, "broker_utc_offset_seconds", lambda: 0)
    monkeypatch.setattr(lane, "cutover_marker", lambda: tmp_path / "cutover")
    monkeypatch.setattr(lane, "load_execution_enabled", lambda: False)
    monkeypatch.setattr(lane, "load_reduce_only_enabled", lambda: True)
    return broker, db, binding, fingerprint


def preview(case):
    broker, _, binding, _ = case
    return lane.preview_close_all(client=broker, binding_path=binding)


def submit(case, snapshot):
    broker, db, binding, _ = case
    return lane.close_all({"confirmation": "CLOSE ALL", "snapshot": snapshot},
                          client=broker, db_path=db, binding_path=binding)


def test_closes_protected_manual_and_strategy_positions_with_broker_evidence(case):
    broker, db, _, fingerprint = case
    before = preview(case)
    assert before["count"] == 2 and before["account"]["login"] == "42"
    assert broker.sends == []
    receipt = submit(case, before["snapshot"])
    assert broker.sends == [17, 18]
    assert receipt["status"] == "CLOSED_ALL_VERIFIED" and receipt["remaining"] == []
    assert receipt["closed_count"] == 2 and pending_close_claims(db, fingerprint) == ()
    with pytest.raises(SetupDenied, match="CLOSE_ALL_SNAPSHOT_CHANGED"):
        submit(case, before["snapshot"])
    assert broker.sends == [17, 18]


def test_changed_positions_or_account_do_not_dispatch(case):
    broker, _, _, _ = case
    before = preview(case)
    broker.rows[0]["volume"] = .3
    with pytest.raises(SetupDenied, match="CLOSE_ALL_SNAPSHOT_CHANGED"):
        submit(case, before["snapshot"])
    broker.account["login"] = 21
    with pytest.raises(SetupDenied, match="ACCOUNT"):
        submit(case, before["snapshot"])
    assert broker.sends == []


def test_lost_response_quarantines_ticket_and_retry_does_not_resend(case):
    broker, db, _, fingerprint = case
    broker.lost = 18
    first = submit(case, preview(case)["snapshot"])
    assert first["status"] == "INCOMPLETE" and first["remaining"] == ["18"] and first["closed_count"] == 1
    assert pending_close_claims(db, fingerprint)[0]["state"] == "SEND_STARTED"
    broker.rows[0]["ticket"] = 19  # Stable broker lineage survives a changed position ticket.
    second = submit(case, preview(case)["snapshot"])
    assert second["positions"][0]["status"] == "RECONCILE_REQUIRED"
    assert broker.sends == [17, 18]
    with pytest.raises(RuntimeError, match="SCHEDULED_UPDATE_UNRESOLVED_EXECUTION"):
        _verify_drained_journal(db)


def test_ack_without_same_account_history_cannot_certify_closed(case):
    broker, _, _, _ = case
    broker.drift = True
    receipt = submit(case, preview(case)["snapshot"])
    assert receipt["status"] == "INCOMPLETE" and receipt["remaining"] is None
    assert receipt["closed_count"] == 0


def test_netting_or_disabled_reduce_only_do_not_dispatch(case, monkeypatch):
    broker, _, _, _ = case
    snapshot = preview(case)["snapshot"]
    broker.account["margin_mode"] = 0
    with pytest.raises(SetupDenied, match="CLOSE_ALL_HEDGING_REQUIRED"):
        submit(case, snapshot)
    monkeypatch.setattr(lane, "load_reduce_only_enabled", lambda: False)
    with pytest.raises(SetupDenied, match="CLOSE_ALL_EXECUTION_DISABLED"):
        submit(case, snapshot)
    assert broker.sends == []


def test_bridge_hedging_guard_sends_only_the_confirmed_live_position(monkeypatch):
    from forex_ai.integration import adapters

    monkeypatch.setattr(adapters, "broker_utc_offset_seconds", lambda: 0)
    sent = []
    account = SimpleNamespace(**Broker.account)
    row = SimpleNamespace(ticket=17, identifier=71, symbol="EURUSDm", type=0, volume=.1)
    terminal = SimpleNamespace(**Broker().terminal_info())
    mt5 = SimpleNamespace(ACCOUNT_MARGIN_MODE_RETAIL_HEDGING=2, account_info=lambda: account,
                          terminal_info=lambda: terminal, positions_get=lambda **_: (row,),
                          symbol_info_tick=lambda _: SimpleNamespace(bid=1.05, ask=1.0501,
                              time_msc=int(datetime.now(UTC).timestamp()*1000)),
                          order_send=lambda request: sent.append(request))
    bridge = SimpleNamespace(_remote_json=lambda code: eval(code, {"mt5": mt5}))
    def send():
        return MT5Client.close_position_if_unchanged(bridge, {"price": 1.05, "position": 17},
            account=(42, "fixture", "USD"), position=(17, "EURUSDm", 0, .1, 71), max_price_change=.001)

    row.volume = .05
    assert send() == {"sent": False}
    row.volume = .1
    account.login = 33
    assert send() == {"sent": False}
    account.login = 42
    assert send() == {"sent": True, "response": None}
    assert len(sent) == 1


def test_close_all_requires_matching_release_and_unfenced_runtime(tmp_path, monkeypatch):
    from forex_ai import release_identity

    marker = tmp_path / "release-maintenance"
    monkeypatch.setattr(release_identity, "cutover_marker", lambda: marker)
    path = "/api/owner/close-all"
    bundle = {"release_id": "v0.3.20:fixture"}
    assert release_identity.release_blocker(bundle, path, None) == (409, "RELEASE_MISMATCH_RELOAD_REQUIRED")
    assert release_identity.release_blocker(bundle, path, bundle["release_id"]) is None
    marker.touch()
    assert release_identity.release_blocker(bundle, path, bundle["release_id"]) == (503, "RELEASE_CUTOVER_IN_PROGRESS")
