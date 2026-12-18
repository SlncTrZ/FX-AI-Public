"""Broker-inert regression tests for safe default runtime selection."""
import json
from pathlib import Path

import pytest

from forex_ai import config
from forex_ai.strategy.config import load_strategy_snapshot


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def isolated_config_environment(tmp_path, monkeypatch):
    import os

    for key in tuple(os.environ):
        if key.startswith(("FOREX_AI_", "MT5_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("FOREX_AI_CONFIG_DIR", str(ROOT / "config"))
    monkeypatch.setenv("FOREX_AI_DB_PATH", str(tmp_path / "unused.db"))
    monkeypatch.setenv("FOREX_AI_LOG_DIR", str(tmp_path / "unused-logs"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))


def test_bundled_app_defaults_to_observe():
    assert config.load_runtime_config().mode == "OBSERVE"


def test_missing_mode_defaults_to_observe(tmp_path):
    app = tmp_path / "app.yaml"
    app.write_text("symbols: [EURUSD]\n", encoding="utf-8")
    assert config.load_runtime_config(app).mode == "OBSERVE"


MODES = (
    "TRADING", "OBSERVE", "SHADOW", "DEMO", "LIVE_CANARY", "GUARDED_LIVE",
    "LIVE_EXPERIMENT", "CENT_GUARDED", "CENT_EXPERIMENT",
)


@pytest.mark.parametrize("mode", MODES)
def test_explicit_yaml_mode_is_preserved(tmp_path, mode):
    app = tmp_path / "app.yaml"
    app.write_text(f"mode: {mode.lower()}\n", encoding="utf-8")
    assert config.load_runtime_config(app).mode == mode


@pytest.mark.parametrize("mode", MODES)
def test_explicit_env_mode_overrides_yaml(tmp_path, monkeypatch, mode):
    app = tmp_path / "app.yaml"
    app.write_text("mode: invalid_yaml_mode\n", encoding="utf-8")
    monkeypatch.setenv("FOREX_AI_MODE", mode.lower())
    assert config.load_runtime_config(app).mode == mode


def test_explicit_env_mode_overrides_missing_mode(tmp_path, monkeypatch):
    app = tmp_path / "app.yaml"
    app.write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("FOREX_AI_MODE", "TRADING")
    assert config.load_runtime_config(app).mode == "TRADING"


@pytest.mark.parametrize("source", ("yaml", "env"))
def test_invalid_explicit_mode_is_rejected(tmp_path, monkeypatch, source):
    app = tmp_path / "app.yaml"
    app.write_text("mode: invalid\n" if source == "yaml" else "mode: OBSERVE\n", encoding="utf-8")
    if source == "env":
        monkeypatch.setenv("FOREX_AI_MODE", "invalid")
    with pytest.raises(ValueError, match="Unsupported FOREX_AI_MODE=INVALID"):
        config.load_runtime_config(app)


def test_bundled_execution_stays_disabled():
    assert config.load_execution_enabled() is False


# Deliberately pinned SHA-256 of the Owner-authorized bundled package pins.
# Both bundled active and last-good copies must match; update the pin only
# after reviewing and testing intentional strategy-policy changes.
# 2026-12-02: re-pinned after the 13 Tier-4 drops, the six v3 Alpha rewrites
# and the package_fingerprint sync in both copies.
# 2026-12-03: append the two parity-verified XAU trend packages in SHADOW.
# Re-seal H1/M30 after bundling their frozen replay fixtures; modes are unchanged.
# 2026-12-04: add the three remaining free-5 instances (NY Squeeze, VWAP Partial,
# Bollinger Regime Long) in SHADOW and re-seal all 25 packages for the Candle
# spread fields; existing instance parameters are unchanged.
# 2026-12-05: append btcusd_m5_macro_fundamental_event in SHADOW to both copies;
# existing 22 instances and modes are unchanged.
# 2026-12-16: remove M30/H1 decision packages and their pins.
# 2026-12-16: add the reviewed Fortress and RangeSweep M15 presets in SHADOW.
# Re-seal gold package exit geometry; original presets and modes are retained.
# Long Breakout and VWAP declare package-owned virtual position management.
# 2026-12-18: remove the five proven losing/overfit strategies from both copies.
# 2026-12-18: remove the three EURUSD strategies that failed 10-generation LAB
# evolution (2023-2025, 0/10 passed PF >= 1.20) from both copies.
STRATEGY_YAML_SHA256 = "b473dd5e0a9c5546ec711670811a6f68eb52936054b03d7f2b45a3a2a1fe99f7"


def test_strategy_bindings_are_byte_identical():
    import hashlib

    def digest(name):
        # Git stores these files with LF; a Windows checkout restores CRLF.
        data = (ROOT / "config" / name).read_bytes().replace(b"\r\n", b"\n")
        return hashlib.sha256(data).hexdigest()

    active = digest("strategy.yaml")
    assert digest("strategy.last-good.yaml") == active
    channel = json.loads((ROOT / "config/update-channel.json").read_text(encoding="utf-8"))
    if channel["edition"] == "public":
        snapshot = load_strategy_snapshot(ROOT / "config/strategy.yaml", allow_last_good=False)
        assert len(snapshot.strategies) == 3
        assert not snapshot.retired_packages
        assert all(spec.run_mode.value == "shadow" for spec in snapshot.strategies.values())
    else:
        assert active == STRATEGY_YAML_SHA256


def test_fresh_scratch_journal_control_defaults_to_disarm_and_kill(tmp_path):
    # db imports only stdlib; no integration_repository/broker dependency imports.
    from forex_ai.journal import db

    path = tmp_path / "fresh-schema16.db"
    db.initialize(path)
    with db.session(path) as con:
        assert con.execute("SELECT COUNT(*) FROM trading_control_state").fetchone()[0] == 0
        con.execute(
            "INSERT INTO trading_control_state(singleton,updated_at_utc) VALUES(1,?)",
            ("2000-01-01T00:00:00+00:00",),
        )
        state = con.execute("SELECT armed,kill_switch FROM trading_control_state").fetchone()
        assert tuple(state) == (0, 1)
