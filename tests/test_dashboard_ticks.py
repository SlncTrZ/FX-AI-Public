"""Tick-stream regression: broker history, deduplication, SSE, reconnect and gap visibility."""
from __future__ import annotations

import socket
import threading
import time
from types import SimpleNamespace
from typing import cast

from forex_ai.config import RuntimeConfig
from forex_ai.dashboard import server
from forex_ai.dashboard.ticks import (
    TickCollector,
    TickHub,
    read_tick_history,
    read_tick_history_bundle,
)
from forex_ai.mt5.client import MT5Client
from forex_ai.runtime.local_transport import LocalControlTransport


def _open_control_channel(tmp_path, name):
    """Start the real dashboard handler on this platform's local transport.

    POSIX uses the Unix socket; Windows (no AF_UNIX) uses the loopback TCP
    branch that production also uses, so the SSE wire behaviour is exercised
    on both platforms instead of being silently skipped.
    """
    if hasattr(socket, "AF_UNIX"):
        transport = LocalControlTransport(os_name="posix", socket_path=tmp_path / name, runtime_dir=tmp_path)
        family, address = vars(socket)["AF_UNIX"], str(transport.socket_path)
    else:
        transport = LocalControlTransport(os_name="nt", runtime_dir=tmp_path, port=0)
        family = socket.AF_INET
    srv = transport.make_server(server.Handler)
    if not hasattr(socket, "AF_UNIX"):
        address = srv.server_address
    bg = threading.Thread(target=srv.serve_forever, daemon=True)
    bg.start()
    client = socket.socket(family)
    client.settimeout(3)
    client.connect(address)
    return srv, bg, client


def test_broker_history_queries_incremental_ticks_not_latest_snapshot():
    class Fake:
        def _remote_eval(self, code):
            assert "mt5.copy_ticks_range(" in code
            assert "mt5.COPY_TICKS_ALL" in code
            assert "symbol_info_tick" not in code
            assert "XAUUSDm" in code
            return {"total": 3, "ticks": [[1,2.3,2.4,6]]}
    r=read_tick_history(cast(MT5Client, Fake()),"XAUUSDm",1000,3000,limit=5)
    assert r["total"] == 3 and len(r["ticks"]) == 1


def test_incremental_boundary_keeps_multiple_ticks_with_same_millisecond():
    hub=TickHub(capacity=40)
    collector=TickCollector(hub)
    ms=1_700_000_000_000
    batch=[[ms,100,101,3],[ms,100.5,101.5,6],[ms+1,101,102,1],[ms+1,101,102,1]]
    assert collector.ingest("XAUUSDm",batch,received_ms=ms+20)==4
    assert collector.ingest("XAUUSDm",batch,received_ms=ms+40)==0
    assert collector.ingest("XAUUSDm",batch+[[ms+1,101,102,1],[ms+2,102,103,3]],
                            received_ms=ms+50)==2
    events,_=hub.after(0)
    assert len([event for event in events if event["type"]=="tick"])==6
    assert hub.quotes["XAUUSDm"]["bid"]==102


def test_invalid_eurusd_quotes_do_not_publish_or_advance_cursor():
    hub = TickHub()
    collector = TickCollector(hub)
    ms = 1_700_000_000_000
    symbol = "EURUSDm"
    assert collector.ingest(symbol, [[ms, 1.085, 1.0852, 6]], received_ms=ms + 20) == 1
    bad = [[ms + 10, 0, 0, 6], [ms + 11, 1.09, 1.08, 6],
           [ms + 12, float("nan"), 1.09, 6], [ms + 13, 1.09, float("inf"), 6], ["broken"]]
    assert collector.ingest(symbol, bad, received_ms=ms + 20) == 0
    assert collector.last_ms[symbol] == ms
    assert hub.snapshot()["quotes"][0]["bid"] == 1.085
    assert collector.ingest(symbol, [[ms, 1.085, 1.0852, 6], [ms, 1.0851, 1.0852, 6],
                                     [ms + 5, 1.0852, 1.0853, 6]], received_ms=ms + 25) == 2
    assert [event["bid"] for event in hub.snapshot(include_history=True)["history"]] == [1.085, 1.0851, 1.0852]


def test_single_history_failure_does_not_abort_sequential_fallback():
    class Fake:
        _external_conn = None

        def _remote_eval(self, code):
            if "EURUSDm" in code:
                raise RuntimeError("unavailable")
            return {"total": 0, "ticks": []}

    symbols: tuple[str, ...] = ("XAUUSDm", "EURUSDm", "BTCUSDm")
    interval: tuple[int, int] = (0, 1000)
    queries = cast(dict[str, tuple[int, int]], dict.fromkeys(symbols, interval))
    assert read_tick_history_bundle(cast(MT5Client, Fake()), queries) == {
        "XAUUSDm": {"total": 0, "ticks": []}, "EURUSDm": None, "BTCUSDm": {"total": 0, "ticks": []},
    }


def test_poll_records_read_error_empty_and_recovery_without_resetting_quotes(monkeypatch):
    hub = TickHub()
    collector = TickCollector(hub)
    ms = 1_700_000_000_000
    monkeypatch.setattr(time, "time", lambda: ms / 1000)
    symbols = ("EURUSDm", "BTCUSDm", "XAUUSDm")
    batches = iter([
        {"EURUSDm": None, "BTCUSDm": {"ticks": [[ms, 90000, 90001, 6]]}, "XAUUSDm": {"ticks": []}},
        {"EURUSDm": {"ticks": []}, "BTCUSDm": {"ticks": []}, "XAUUSDm": {"ticks": []}},
        {"EURUSDm": {"ticks": [[ms, 1.08, 1.09, 6]]}, "BTCUSDm": {"ticks": []}, "XAUUSDm": {"ticks": []}},
    ])
    monkeypatch.setattr("forex_ai.dashboard.ticks.read_tick_history_bundle", lambda *_: next(batches))
    client = cast(MT5Client, object())
    assert collector.poll_once(client, symbols)
    assert {r["symbol"]: r["state"] for r in hub.snapshot()["history_status"]} == {
        "EURUSDm": "READ_ERROR", "BTCUSDm": "UPDATED", "XAUUSDm": "NO_NEW_TICKS",
    }
    assert collector.poll_once(client, symbols)
    assert collector.poll_once(client, symbols)
    assert set(hub.quotes) == {"EURUSDm", "BTCUSDm"}
    assert [e["state"] for e in hub.after(0)[0] if e["type"] == "tick_history" and e["symbol"] == "EURUSDm"] == [
        "READ_ERROR", "NO_NEW_TICKS", "UPDATED",
    ]


def test_capacity_reports_gap_and_event_order_for_slow_clients():
    hub=TickHub(capacity=3)
    for i in range(5):
        hub.publish("tick",{"symbol":"X","bid":i,"received_ms":1000+i})
    result,gap=hub.after(0)
    assert gap and [e["id"] for e in result]==[3,4,5]
    result,gap=hub.after(3)
    assert not gap and [e["id"] for e in result]==[4,5]


def test_history_overflow_emits_visible_gap_before_tail():
    hub=TickHub(capacity=20)
    collector=TickCollector(hub)
    rows=[[1_700_000_000_000,100,101,1]]
    collector.ingest("X",rows,received_ms=1_700_000_000_002,total=9999)
    events,_=hub.after(0)
    assert [e["type"] for e in events]==["gap","tick"]
    assert hub.snapshot()["overflows"]==1


def test_health_transitions_and_collector_runs_without_broker_write(monkeypatch):
    hub=TickHub()
    writes=[]
    class Fake:
        def __init__(self,cfg): pass
        def connect(self):return True
        def close(self):pass
        def order_send(self,*a):writes.append("send");raise AssertionError("order_send called")
    monkeypatch.setattr("forex_ai.dashboard.ticks._resolve_symbols",lambda *a:("XAUUSDm",))
    def fake_read(client,symbol,start,end,limit=4000):
        writes.append("read")
        return {"total":1,"ticks":[[int(time.time()*1000),100,101,1]]}
    monkeypatch.setattr("forex_ai.dashboard.ticks.read_tick_history",fake_read)
    c=TickCollector(hub,config=cast(RuntimeConfig, SimpleNamespace(symbols=("XAUUSD",))),client_factory=Fake,poll_seconds=.2)
    c.start()
    with hub.condition:
        assert hub.condition.wait_for(lambda: hub.health == "IDLE", timeout=2)
    assert writes == []
    hub.request_ticks()
    for _ in range(30):
        if hub.snapshot()["quotes"]:break
        time.sleep(.03)
    c.stop()
    assert hub.snapshot()["quotes"]
    assert "send" not in writes
    assert "read" in writes


def test_tick_requests_extend_idle_deadline(monkeypatch):
    hub = TickHub()
    now = 0
    monkeypatch.setattr("forex_ai.dashboard.ticks.time.monotonic", lambda: now)
    assert not hub.has_demand()
    hub.request_ticks()
    now = 59
    hub.request_ticks()
    now = 118
    assert hub.has_demand()
    hub.snapshot(include_history=True)
    now = 119
    assert not hub.has_demand()


def test_stream_sends_valid_sse_headers_snapshot_and_live_ticks(tmp_path,monkeypatch):
    hub=TickHub()
    monkeypatch.setattr(server,"TICK_HUB",hub)
    srv,bg,client=_open_control_channel(tmp_path,"server.sock")
    try:
        client.sendall(b"GET /api/stream/ticks HTTP/1.1\r\nHost: 127.0.0.1:8765\r\nConnection: keep-alive\r\n\r\n")
        data=client.recv(8192)
        assert b"HTTP/1.1 200 OK" in data
        assert b"text/event-stream" in data
        data+=client.recv(8192) if b"event: snapshot" not in data else b""
        assert b"event: snapshot\ndata: " in data
        hub.publish("tick",{"symbol":"XAUUSDm","bid":100.0,"ask":100.4,"received_ms":123456})
        incoming=b""
        for _ in range(5):
            incoming+=client.recv(8192)
            if b"event: tick\ndata: " in incoming:break
        assert b"id: 1\nevent: tick\ndata: " in incoming
        assert b'"symbol":"XAUUSDm"' in incoming
        hub.record_history("EURUSDm", "READ_ERROR", received_ms=123456)
        while b'"state":"READ_ERROR"' not in incoming:
            chunk = client.recv(8192)
            assert chunk, "SSE ended before symbol status"
            incoming += chunk
        assert b"event: tick_history\ndata: " in incoming
        assert b'"symbol":"EURUSDm"' in incoming
    finally:
        client.close()
        srv.shutdown()
        srv.server_close()
        bg.join(3)


def test_reconnect_after_collector_restart_resets_stale_cursor(tmp_path,monkeypatch):
    hub=TickHub()
    hub.record_history("EURUSDm", "NO_NEW_TICKS", received_ms=123456)
    monkeypatch.setattr(server,"TICK_HUB",hub)
    srv,bg,client=_open_control_channel(tmp_path,"restart.sock")
    try:
        client.sendall(
            b"GET /api/stream/ticks HTTP/1.1\r\n"
            b"Host: 127.0.0.1:8765\r\n"
            b"Last-Event-ID: 90000\r\nConnection: keep-alive\r\n\r\n"
        )
        received=b""
        for _ in range(5):
            received+=client.recv(16384)
            # SSE frames can arrive in separate TCP/unix socket reads.
            if b"STREAM_RESTART" in received and b"event: snapshot\ndata: " in received and b"NO_NEW_TICKS" in received:
                break
        assert b"event: gap\ndata: " in received
        assert b"STREAM_RESTART" in received
        assert b"event: snapshot\ndata: " in received
        assert b'"history_status"' in received and b"NO_NEW_TICKS" in received
    finally:
        client.close()
        srv.shutdown()
        srv.server_close()
        bg.join(3)


def test_status_does_not_require_stream_connection():
    hub=TickHub()
    hub.set_health("RECONNECTING","BROKER_TICK_STREAM_UNAVAILABLE")
    assert hub.snapshot()["stream_state"]=="RECONNECTING"
    assert hub.snapshot()["reason"]=="BROKER_TICK_STREAM_UNAVAILABLE"


def test_orbital_sse_sends_only_audited_changes_not_timestamp_churn(tmp_path, monkeypatch):
    snapshots = [
        {"source": "forex_ai_orbital_audit", "generated_at": "2026-11-01T00:00:00+00:00",
         "nodes": [], "min_stars": 80, "max_stars": 350, "evidence_count": 0},
        {"source": "forex_ai_orbital_audit", "generated_at": "2026-11-01T00:00:01+00:00",
         "nodes": [{"id": "signal:exact", "kind": "signal", "state": "CONFIRMED"}],
         "min_stars": 80, "max_stars": 350, "evidence_count": 1},
    ]
    which = [0]
    calls = []
    def fake_orbital():
        calls.append(1)
        return snapshots[which[0]]
    monkeypatch.setattr(server, "read_orbital_state", fake_orbital)
    srv, bg, client = _open_control_channel(tmp_path, "orbital-stream.sock")
    client.settimeout(4)
    try:
        client.sendall(b"GET /api/stream/orbital HTTP/1.1\r\nHost: localhost:8765\r\n\r\n")
        buf = b""
        while b'"nodes":[]' not in buf:
            buf += client.recv(8192)
        assert b"text/event-stream" in buf
        assert b'event: orbital\ndata: ' in buf
        assert b'"min_stars":80' in buf
        which[0] = 1
        incoming = b""
        while b"signal:exact" not in incoming:
            incoming += client.recv(8192)
        assert b'event: orbital\ndata: ' in incoming
        assert b'"max_stars":350' in incoming
        assert len(calls) >= 2
    finally:
        client.close()
        srv.shutdown()
        srv.server_close()
        bg.join(3)


def test_snapshot_warms_new_clients_with_bounded_history_and_restart_epoch():
    from forex_ai.dashboard.ticks import TickHub
    hub=TickHub(capacity=1000)
    for i in range(250):
        for symbol in ("XAUUSDm","BTCUSDm"):
            hub.publish("tick",{"symbol":symbol,"received_ms":i,"broker_time_ms":i,"bid":i,"ask":i+1})
    snapshot=hub.snapshot(include_history=True)
    assert len(snapshot["history"])==320
    assert snapshot["history"][-1]["id"]==snapshot["latest_id"]
    assert all(snapshot["history"][i]["id"]<snapshot["history"][i+1]["id"] for i in range(319))
    assert snapshot["stream_epoch"]!=TickHub().snapshot()["stream_epoch"]
    assert "history" not in hub.snapshot()  # Status polls stay compact.


def test_read_tick_history_bundle_eval_and_fallback():
    # Remote eval bundle path
    class BundleClient:
        def __init__(self):
            self._external_conn = object()
            self.eval_called = 0

        def _remote_eval(self, code):
            self.eval_called += 1
            assert "mt5.copy_ticks_range" in code
            return {
                "XAUUSDm": {"total": 1, "ticks": [[1000, 2000.0, 2000.5, 0]]},
                "BTCUSDm": {"total": 1, "ticks": [[1000, 90000.0, 90001.0, 0]]},
                "EURUSDm": {"total": 1, "ticks": [[1000, 1.0850, 1.0852, 0]]},
            }

    client = BundleClient()
    queries = {"XAUUSDm": (0, 1000), "BTCUSDm": (0, 1000), "EURUSDm": (0, 1000)}
    res = read_tick_history_bundle(cast(MT5Client, client), queries)
    assert client.eval_called == 1
    assert set(res.keys()) == {"XAUUSDm", "BTCUSDm", "EURUSDm"}
    eur_history = res["EURUSDm"]
    assert eur_history is not None and eur_history["ticks"][0][1] == 1.0850

    # Sequential fallback path (no _external_conn)
    class FallbackClient:
        def __init__(self):
            self._external_conn = None
            self.calls = []

        def _remote_eval(self, code):
            self.calls.append(code)
            return {"total": 1, "ticks": [[2000, 1.0, 1.1, 0]]}

    fclient = FallbackClient()
    res2 = read_tick_history_bundle(cast(MT5Client, fclient), queries)
    assert len(fclient.calls) == 3
    assert set(res2.keys()) == {"XAUUSDm", "BTCUSDm", "EURUSDm"}
