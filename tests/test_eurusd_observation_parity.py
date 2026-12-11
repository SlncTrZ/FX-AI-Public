import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from forex_ai.dashboard import server, strategy_ranking
from forex_ai.journal.db import initialize
from forex_ai.macro import pass1
from scripts import observe_h1_vision, observe_signal_wall


@pytest.mark.parametrize("observer", [observe_signal_wall, observe_h1_vision])
@pytest.mark.parametrize("override,expected", [
    (None, ("XAUUSD", "BTCUSD", "EURUSD")), (" BTCUSD ", ("BTCUSD",)),
])
def test_observer_requests_configured_symbols(observer, override, expected, monkeypatch, tmp_path):
    if override is None:
        monkeypatch.delenv("FOREX_AI_MONITOR_SYMBOLS", raising=False)
    else:
        monkeypatch.setenv("FOREX_AI_MONITOR_SYMBOLS", override)
    cfg = SimpleNamespace(db_path=tmp_path / "journal", symbols=("EURUSD", "BTCUSD"))
    client = Mock()
    client.constants.return_value = {"H1": 60}
    client.symbol_candidates.return_value = []
    monkeypatch.setattr(observer, "initialize", Mock())
    monkeypatch.setattr(observer, "load_runtime_config", lambda: cfg)
    monkeypatch.setattr(observer, "MT5Client", lambda _: client)
    if observer is observe_signal_wall:
        monkeypatch.setattr(observer, "load_strategy_snapshot", lambda **_: SimpleNamespace(strategies={}))
        observer.main(["--no-research"])
    else:
        monkeypatch.setattr(observer.OllamaVision, "from_environment", Mock())
        monkeypatch.setattr(observer.D3DecisionSafetyGate, "from_environment", Mock())
        observer.main()
    client.symbol_candidates.assert_called_once_with(expected)


def test_eur_only_pass1_gate():
    answers = {"eur_relevance": {"impact_score": 1}, "eur_bias": {"choice": "SELL", "confidence": 1}}
    assert answers.keys() <= pass1.QUESTIONS.keys()
    result = pass1.parse_d3_results({"answers": answers})
    eur = result["pass1"]["eur"]
    assert (eur["asset"], eur["direction"], eur["passed"]) == ("EURUSD", "SELL", True)
    assert result["is_tradable"]


def test_dashboard_reads_eur_news(monkeypatch):
    stamp = datetime.now(UTC).isoformat()
    payload = dict(policy_version="news-relevance-v2", diagnostic_only=True, fingerprint="a" * 64,
                   status="REVIEWED", headline="ECB decision", source="fixture", published_at=stamp,
                   reviewed_at=stamp, news_id="ecb", relevance={"xau": 0, "btc": 0, "eur": 0.9},
                   pass1={"eur": {"direction": "SELL", "passed": True}})
    with closing(sqlite3.connect(":memory:")) as con:
        con.row_factory = sqlite3.Row
        con.execute("CREATE TABLE audit_events(id INTEGER, event_type TEXT, payload_json TEXT)")
        con.execute("INSERT INTO audit_events VALUES (1,'NEWS_D3_RELEVANCE',?)", (json.dumps(payload),))
        monkeypatch.setattr(server, "_db", lambda: con)
        item, = server.read_news_terminal()["news"]
    assert item["relevance"]["eur"] == 0.9
    eur = item["pass1"]["eur"]
    assert (eur["asset"], eur["direction"], eur["passed"], eur["macro_flow_id"]) == ("EURUSD", "SELL", True, "ecb:EURUSD")


def test_status_counts_by_epoch_ms(tmp_path, monkeypatch):
    db = tmp_path / "journal"
    initialize(db)
    with closing(sqlite3.connect(db)) as con:
        con.execute("DELETE FROM audit_events")
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
        con.executemany(
            "INSERT INTO audit_events(timestamp_utc, epoch_ms, event_type, source, payload_json) "
            "VALUES ('2000-01-01', ?, 'TEST', 'test', '{}')", [(now_ms,), (now_ms - 25 * 3600_000,)],
        )
        con.commit()
        con.row_factory = sqlite3.Row
        monkeypatch.setattr(server, "_db", lambda: con)
        monkeypatch.setattr(server, "load_runtime_config", lambda: SimpleNamespace(db_path=db))
        monkeypatch.setattr(server, "read_services", list)
        monkeypatch.setattr(server, "load_execution_enabled", lambda: False)
        monkeypatch.setattr(server, "_risk_summary", dict)
        monkeypatch.setattr(server, "_release_info", dict)
        assert server.read_status()["metrics"]["audit_24h"] == 1


def test_missing_account_skips_journal(tmp_path, monkeypatch):
    monkeypatch.setattr(strategy_ranking.sqlite3, "connect", Mock(side_effect=AssertionError("journal accessed")))
    result = strategy_ranking.read_strategy_ranking(tmp_path / "absent", account=None)
    assert result["status"] == "ACCOUNT_IDENTITY_UNAVAILABLE"
    assert result["cohort_fingerprint"] is None
