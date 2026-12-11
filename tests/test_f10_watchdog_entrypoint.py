"""Next-version F10 entrypoint never runs on import and owns one MT5 session.
Wing: code | Topic: manual-watchdog | Updated: 2026-11-21 16:22
"""
from datetime import UTC, datetime
from pathlib import Path

from forex_ai.execution.manual_runner import run_watchdog

ROOT = Path(__file__).resolve().parents[1]


def test_new_version_cuts_legacy_close_caller():
    script = (ROOT / "scripts/execute_pending.py").read_text(encoding="utf-8")
    assert "allow_unprotected_close=False" in script
    assert "run_manual_watchdog_sweep" in script  # BE/trailing stays on existing path


def test_dedicated_entrypoint_manages_its_own_connection(monkeypatch, tmp_path):
    from scripts import run_manual_watchdog

    class FakeClient:
        def __init__(self):
            self.connected = False
            self.closed = False

        def connect(self):
            self.connected = True
            return True

        def close(self):
            self.closed = True

    fake = FakeClient()
    seen = []
    # main() imports its dependencies at call time, so patch the source modules.
    monkeypatch.setattr("forex_ai.journal.db.initialize", lambda db: seen.append("db"))
    monkeypatch.setattr("forex_ai.execution.manual_mt5_adapter.ManualMT5Adapter",
                        lambda client: client)
    monkeypatch.setattr("forex_ai.execution.manual_runner.run_watchdog",
                        lambda **kw: seen.append(kw["broker"]))
    monkeypatch.setattr("forex_ai.execution.manual_watchdog_sweep.load_owned_position_identity",
                        lambda db, **kwargs: (set(), set()))
    monkeypatch.setattr(
        "forex_ai.config.load_runtime_config",
        lambda: type("Config", (), {"db_path": tmp_path / "journal.db"})(),
    )
    assert run_manual_watchdog.main(client_factory=lambda cfg: fake, stop=lambda: True) == 0
    assert fake.connected and fake.closed
    assert seen == ["db", fake]


def test_poll_loop_is_separate_from_execution_worker(monkeypatch, tmp_path):
    from forex_ai.execution import manual_runner

    now = datetime(2026, 11, 21, tzinfo=UTC)
    calls = []
    monkeypatch.setattr(manual_runner, "poll_watchdog", lambda **kw: calls.append(kw["broker"]))
    class Broker:
        def fingerprint(self):
            return "account-a"
        def positions(self):
            return []
        def check(self, position):
            return True
        def send(self, position):
            return None

    broker = Broker()
    run_watchdog(db_path=tmp_path / "db", broker=broker, owned=lambda: (set(), set()),
                 stop=lambda: len(calls) == 1, clock=lambda: now, sleep=lambda _: None)
    assert calls == [broker]


def test_entrypoint_wires_bulk_and_protection_manager(monkeypatch, tmp_path):
    from scripts import run_manual_watchdog

    class FakeClient:
        def __init__(self, name="client"):
            self.name = name
            self.connected = False
            self.closed = False

        def connect(self):
            self.connected = True
            return True

        def close(self):
            self.closed = True

        def account_info(self):
            return {"login": 12345, "server": "Demo", "trade_mode": 0}

    spawned = []
    def factory(cfg):
        c = FakeClient(f"child-{len(spawned)}")
        spawned.append(c)
        return c

    runner_kwargs = {}
    monkeypatch.setattr("forex_ai.journal.db.initialize", lambda db: None)
    monkeypatch.setattr(
        "forex_ai.config.load_runtime_config",
        lambda: type("Config", (), {"db_path": tmp_path / "journal.db"})(),
    )
    def record_run(**kw):
        runner_kwargs.update(kw)

    monkeypatch.setattr("forex_ai.execution.manual_runner.run_watchdog", record_run)
    monkeypatch.setattr("forex_ai.execution.manual_watchdog_sweep.load_owned_position_identity",
                        lambda db, **kwargs: (set(), set()))
    monkeypatch.setattr("forex_ai.risk.account_guard.assert_account_matches",
                        lambda account, **kw: "demo-fingerprint")

    rc = run_manual_watchdog.main(client_factory=factory, stop=lambda: True)
    assert rc == 0
    # Must pass bulk=True
    assert runner_kwargs.get("bulk") is True
    # Must pass a callable protected manager
    assert callable(runner_kwargs.get("protected"))
    # Broker adapter must have callable bulk_client_factory
    broker = runner_kwargs["broker"]
    assert callable(getattr(broker, "bulk_client_factory", None))
    # Calling the factory must spawn an independent client
    child = broker.bulk_client_factory()
    assert child in spawned

