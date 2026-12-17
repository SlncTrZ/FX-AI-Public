"""Disposable browser harness. No MT5 session or broker order is opened."""
from pathlib import Path
from datetime import datetime, timezone, timedelta
from http.server import ThreadingHTTPServer
import json
import math
import os
import sys
import threading
import time
from urllib.parse import urlsplit, parse_qs

from forex_ai.dashboard import server as api
from forex_ai.dashboard.market_projection import read_research_events
from forex_ai.dashboard.strategy_controls import record_strategy_applied, record_terminal_readiness
from forex_ai.journal.db import initialize, log_audit_event, session
from forex_ai.journal.integration_repository import TradingControlState, save_trading_control, load_trading_control
from forex_ai.strategy.config import load_strategy_snapshot, bundled_strategy_snapshot

import yaml

UTC = timezone.utc

def main():
    # This process owns no systemd services or broker workers. Never wake
    # host services from a disposable browser test. A failed notification is
    # not an ACK: the POST must still wait for the explicit /fixture/ack
    # readback from both worker roles after the browser observes the YAML.
    from forex_ai.runtime import strategy_worker

    def no_host_wake(*, config_path):
        return {worker: False for worker in strategy_worker.WORKERS}

    strategy_worker.notify_workers = no_host_wake
    root = Path(sys.argv[1])
    root.mkdir(parents=True,exist_ok=True)
    expected_release = os.environ.get("FOREX_UI_EXPECT_RELEASE_ID")
    if expected_release:
        verified_root = Path(os.environ["FOREX_UI_VERIFIED_ROOT"]).resolve(strict=True)
        api.BUILT_UI = verified_root / "dashboard/ui/dist"
        from forex_ai import release_identity
        bundle = release_identity.read_running_bundle(root, api.BUILT_UI)
        if not bundle or bundle["release_id"] != expected_release:
            raise RuntimeError("FIXTURE_RELEASE_ID_MISMATCH")
        api.RUNNING_BUNDLE = bundle
        release_identity.cutover_marker = lambda: root / "release-maintenance"
    else:
        # Development mode is a control/YAML/ACK fixture, not release acceptance.
        api.release_blocker = lambda bundle, route, supplied: None
    db = root/"fixture.db"
    active = root/"strategy.yaml"
    raw = yaml.safe_load(bundled_strategy_snapshot().source_path.read_text())
    target_sid = "xauusd_m5_macro_fundamental_event"
    for sid,item in raw["strategies"].items():
        # Schema 4 has no `enabled` key; mode is the only runtime selector.
        item.pop("enabled", None)
        item["run_mode"] = "trade" if sid == target_sid else "shadow"
    raw["strategies"][target_sid]["operating_profile"] = {
        "taxonomy": "personal",
        "risk_per_trade_pct": 2,
        "sizing_mode": "risk_budget",
        "caps": {
            "max_active_orders": 3,
            "max_risk_per_trade_pct": 2,
            "max_total_open_risk_pct": 5,
            "daily_loss_limit_pct": 8,
            "weekly_loss_limit_pct": 15,
            "max_drawdown_pct": 10,
        },
    }
    active.write_text(yaml.safe_dump(raw))
    os.environ.update(FOREX_AI_DB_PATH=str(db),FOREX_AI_STRATEGY_CONFIG=str(active),FOREX_AI_EXECUTION_ENABLED="true")
    initialize(db)
    from forex_ai.mt5.contracts import canonical_fingerprint
    from forex_ai.risk.account_guard import bind_account
    fixture_account = {"login": 991, "server": "Offline-Owner", "currency": "USD"}
    bind_account(fixture_account, path=root / "account_fingerprint")
    from forex_ai.risk import account_guard
    account_guard.DEFAULT_FINGERPRINT_PATH = root / "account_fingerprint"

    def seed_capital_evidence():
        at = datetime.now(UTC).isoformat()
        with session(db) as con:
            con.execute("INSERT INTO accounts(timestamp,login,server,currency,balance,equity,raw_json) VALUES(?,?,?,?,?,?,?)",
                (at, fixture_account["login"], fixture_account["server"], fixture_account["currency"], 1000, 1000, "{}"))
            con.execute("INSERT INTO runtime_heartbeats(timestamp_utc,health_state,reason,payload_json) VALUES(?,'HEALTHY','SYNC_COMPLETE',?)",
                (at, json.dumps({"symbols": {"XAUUSD": "XAUUSDm", "BTCUSD": "BTCUSDm", "EURUSD": "EURUSDm"},
                 "account_identity_fingerprint": canonical_fingerprint(fixture_account),
                 "account_captured_at_utc": at, "account_currency": "USD"})))
    save_trading_control(db,TradingControlState(armed=True,kill_switch=False,reason="ISOLATED_BROWSER_FIXTURE"))
    def load_active_snapshot():
        # Owner controls hold a crash marker while YAML+audit commit; a probe may
        # observe it briefly. Retry bounded, then surface the real error.
        last=None
        for _ in range(200):
            try:
                return load_strategy_snapshot(active)
            except ValueError as exc:
                if "STRATEGY_CONFIG_TRANSACTION_INCOMPLETE" not in str(exc):
                    raise
                last=exc
                time.sleep(0.05)
        raise last

    def ack():
        seed_capital_evidence()
        snapshot = load_active_snapshot()
        for worker in ("candidate_scanner","execution_worker"):
            record_strategy_applied(db,snapshot,worker=worker)
    ack()
    record_terminal_readiness(db,{"connected":True,"trade_allowed":True,"tradeapi_disabled":False},
                              {"trade_allowed":True,"trade_expert":True}, account_bound=True)
    # Known synthetic outcomes solely in this isolated fixture, never live DB.
    from forex_ai.journal.missed_tracker import MissedSetupTracker,MissedSetupStatus,update_missed_setup
    from forex_ai.strategy.contracts import CandidateEnvelope
    as_of=datetime.fromtimestamp(int(time.time())//900*900,UTC)
    for n,(sid,pnl) in enumerate([("supertrend_volume_m5",3),("range_liquidity_trap_m5",8)]):
        c=CandidateEnvelope("fixture-outcome-"+str(n),"fixture",sid,"1","XAUUSDm","BUY",2000,1999,2002,
            as_of-timedelta(hours=1),1,as_of-timedelta(minutes=30),"fixture","fixture")
        setup=MissedSetupTracker(db).register_missed_candidate(c,"FIXTURE_SHADOW",metadata={
            "ranking_eligible":True,"account_currency":"USD","account_identity_fingerprint":"fixture-account"})
        setup.status=MissedSetupStatus.TP_HIT;setup.pnl_net=pnl;setup.closed_at_utc=as_of-timedelta(seconds=1);setup.outcome_known_at_utc=setup.closed_at_utc
        setup.payload["sizing"]={"feasible":True};update_missed_setup(db,setup)
    def status():
        return {"observed_at":datetime.now(UTC).isoformat(),"infrastructure":"RUNNING",
            "account":{"type":"DEMO","bound":True,"age_seconds":0,"financials":{"balance":1000,"equity":1000,"currency":"USD"},"financial_state":"LIVE"},
            "control":{"armed":True,"kill_switch":False,"maintenance":False,"entries_allowed_by_control":True,"execution_enabled":True,"reason":"FIXTURE","expiry":None},
            "health":{"healthy":True,"reasons":[],"heartbeat_age_seconds":0,"db_integrity":"ok","unresolved_intents":0},
            "metrics":{"uncertain_orders":0,"external_positions":0,"audit_24h":0,"floating_pnl":0,"realized_pnl_utc_day":0},
            "services":[],"release":{"version":expected_release.split(":",1)[0] if expected_release else "v0.0.30"},
            "ticks":api.TICK_HUB.snapshot()}
    api.read_status=status
    api.read_regimes=lambda: {"source":"forex_ai_regime_audit","regimes":[{
        "symbol":s,"regime":"UPTREND","quant_regime":"UPTREND","model_regime":"UPTREND",
        "confidence":.85,"choice_probability":.8,"closed_h1_utc":datetime.now(UTC).isoformat(),
        "observed_at":datetime.now(UTC).isoformat(),"age_seconds":0,"h1_age_seconds":0,
        "market_state":"ACTIVE","d3_state":"REVIEWED","confirmed_for_trading":False,
    } for s in ("BTCUSDm","XAUUSDm")]}
    api.TICK_HUB.set_health("CONNECTED")
    api.TICK_HUB.symbols=("BTCUSDm","XAUUSDm")
    counter=[0]
    def tick():
        counter[0]+=1
        for index,symbol in enumerate(api.TICK_HUB.symbols):
            now=int(time.time()*1000)
            mid=(100000 if index==0 else 2750)+math.sin(counter[0]/9)*2+counter[0]*.005
            api.TICK_HUB.publish("tick",{"symbol":symbol,"bid":mid,"ask":mid+.1,"spread":.1,
                "broker_time_ms":now,"received_ms":now,"age_at_receive_ms":0})
    for _ in range(160):tick()
    def feed():
        while True:time.sleep(.1);tick()
    threading.Thread(target=feed,daemon=True).start()

    class Handler(api.Handler):
        def _trusted_host(self):return True  # This ephemeral fixture binds loopback only.
        def do_POST(self):
            if urlsplit(self.path).path.startswith("/api/control/"):
                self.close_connection=True
                return self._json(409,{"error":"FIXTURE_ORDER_CONTROL_DISABLED"})
            return super().do_POST()
        def do_GET(self):
            path=urlsplit(self.path)
            if path.path=="/api/lan-capabilities" and self.headers.get("Cookie")=="fixture_viewer=1":
                return self._json(200,{"scope":"viewer","control_actions":False})
            if path.path=="/api/research-events":
                since=int(parse_qs(path.query).get("since",["0"])[0])
                return self._json(200,read_research_events(db,since=since))
            if path.path=="/api/condition-confluence":
                return self._json(200,{"source":"forex_ai_condition_confluence","observations":[
                    {"symbol":s,"score":60,"side":"BUY","strategy_count":14,"observed_at":datetime.now(UTC).isoformat()} for s in api.TICK_HUB.symbols]})
            if path.path=="/fixture/ack":
                ack()
                return self._json(200,{"ok":True})
            if expected_release and path.path=="/fixture/fence":
                marker = root / "release-maintenance"
                if path.query == "active=1":
                    marker.touch()
                else:
                    marker.unlink(missing_ok=True)
                return self._json(200,{"fenced":marker.exists()})
            if expected_release and path.path=="/fixture/ui-stamp":
                return self._json(200,json.loads((api.BUILT_UI / "build-integrity.json").read_text(encoding="utf-8")))
            if path.path=="/fixture/modes":
                return self._json(200,{s:v.run_mode.value for s,v in load_active_snapshot().strategies.items()})
            if path.path=="/fixture/profile":
                iid=parse_qs(path.query).get("instance",[""])[0]
                if not iid or len(iid)>64:
                    return self._json(400,{"error":"INVALID_INSTANCE"})
                return self._json(200,{"instance_id":iid,
                    "operating_profile":load_active_snapshot().operating_profile_for(iid)})
            if path.path=="/fixture/emit":
                ids=[]
                for n in range(3):
                    ids.append(log_audit_event(db,event_type="STRATEGY_CONDITION_REVIEW",source="isolated_fixture",
                        symbol="XAUUSDm",payload={"status":"REVIEWED","side":"BUY","passed":5,"total":5,
                            "choice":"BULLISH","confidence":.9,"completed_at":datetime.now(UTC).isoformat()}))
                return self._json(200,{"ids":ids})
            return super().do_GET()

    http=ThreadingHTTPServer(("127.0.0.1",0),Handler)
    if os.environ.get('FOREX_FIXTURE_STOP_ON_EOF') == '1':
        def stop_on_eof():
            sys.stdin.buffer.read(1)
            http.shutdown()
        threading.Thread(target=stop_on_eof, daemon=True).start()
    (root/"port").write_text(str(http.server_port))
    with http:
        http.serve_forever()

if __name__=="__main__":
    main()
