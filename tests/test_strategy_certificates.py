"""Unified pinned-package entry authority tests (single Plug-and-Play standard)."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import asyncio
from pathlib import Path

import pytest
import yaml

from forex_ai.dashboard import strategy_controls as controls
from forex_ai.dashboard.control import ControlDenied
from forex_ai.journal.db import initialize
from forex_ai.notifications.certificate_alerts import deliver_expiry_alerts
from forex_ai.strategy import certificates as certs
from forex_ai.strategy.config import bundled_strategy_snapshot, load_strategy_snapshot
from forex_ai.strategy.contracts import StrategyConfig, StrategyVersion
from forex_ai.strategy.v3.registry import REGISTRY, StrategyRegistry

UTC = timezone.utc
SID = "unified_pkg_fixture"
PARAMS_SRC = """from pydantic import BaseModel, ConfigDict
class Params(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    decision_timeframe: str = "M5"
    sizing_mode: str = "risk_budget"
    proposed_risk_pct: str = "0.5"
"""
SOURCE = """from forex_ai.strategy.v3.base import BaseStrategy, register_strategy
from .parameters import Params
@register_strategy("unified_pkg_fixture", "1.0.0", Params, symbols=("EURUSD",))
class Fixture(BaseStrategy):
    def history_requirements(self, params): return {"M5": 20}
    def evaluate(self, snapshot, config, now_utc): raise NotImplementedError("test")
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    from forex_ai.strategy import config as config_module

    pkg_root = tmp_path / "pkgs"
    pkg_dir = pkg_root / "EURUSD" / "M5_UnifiedFixture"
    pkg_dir.mkdir(parents=True)
    files = {
        "strategy.py": SOURCE.encode(),
        "parameters.py": PARAMS_SRC.encode(),
        "config.yaml": b'parameters:\n  decision_timeframe: M5\n  sizing_mode: risk_budget\n  proposed_risk_pct: "0.5"\n',
        "tests/test_strategy.py": b"# inert\n",
        "evidence/README.md": b"Test fixture.\n",
    }
    for name, data in files.items():
        p = pkg_dir / name
        p.parent.mkdir(exist_ok=True)
        p.write_bytes(data)
    manifest = {
        "schema_version": 1,
        "strategy_id": SID,
        "version": "1.0.0",
        "instrument": "EURUSD",
        "decision_timeframe": "M5",
        "signal_clock": "closed_bar",
        "files": {name: sha256(data).hexdigest() for name, data in files.items()},
    }
    manifest_bytes = yaml.safe_dump(manifest).encode()
    (pkg_dir / "manifest.yaml").write_bytes(manifest_bytes)
    relative = pkg_dir.relative_to(pkg_root).as_posix()
    pin = sha256(manifest_bytes).hexdigest()

    bundled_strategy_snapshot()
    saved_plugins = dict(REGISTRY._plugins)
    saved_packages = dict(REGISTRY._packages)
    saved_versions = dict(REGISTRY._canonical_version)
    saved_fp = REGISTRY._catalog_fingerprint
    saved_root = REGISTRY._catalog_root
    saved_failures = dict(REGISTRY._catalog_failures)

    tmp_registry = StrategyRegistry()
    pkg = tmp_registry.register_approved_packages(pkg_root, {relative: pin})[0]
    REGISTRY.register(pkg.plugin)
    REGISTRY._packages[SID] = pkg
    REGISTRY._catalog_fingerprint = "unified-test-catalog"
    REGISTRY._catalog_root = config_module.PROJECT_ROOT

    strat_path = tmp_path / "strategy.yaml"
    strat_path.write_text(
        yaml.safe_dump({
            "schema_version": 4,
            "strategies": {SID: pkg.shadow_instance_spec()},
        }),
        encoding="utf-8",
    )
    db = tmp_path / "journal.db"
    initialize(db)
    monkeypatch.setenv("FOREX_AI_STRATEGY_CONFIG", str(strat_path))
    try:
        yield strat_path, db, pkg
    finally:
        REGISTRY.clear()
        REGISTRY._plugins.update(saved_plugins)
        REGISTRY._packages.update(saved_packages)
        REGISTRY._canonical_version.update(saved_versions)
        REGISTRY._catalog_fingerprint = saved_fp
        REGISTRY._catalog_root = saved_root
        REGISTRY._catalog_failures = saved_failures
        bundled_strategy_snapshot.cache_clear()


def test_all_pinned_packages_share_single_standard(env):
    strat_path, db, pkg = env
    now = datetime.now(UTC)
    cfg = load_strategy_snapshot(strat_path, allow_last_good=False).config_for(SID)
    assert not certs.required(cfg)
    st = certs.certificate_status(cfg, db_path=db, now_utc=now)
    assert st.reason is None
    assert st.projection() == {"required": False, "status": "PINNED_PACKAGE"}

    # Missing package pin -> fail closed
    unpinned = replace(cfg, package_fingerprint=None, preset_fingerprint=None)
    st_unpinned = certs.certificate_status(unpinned, db_path=db, now_utc=now)
    assert st_unpinned.reason == "PACKAGE_PIN_REQUIRED"

    # Tampered package fingerprint or scope -> fail closed
    bad_pin = replace(cfg, package_fingerprint="0" * 64)
    assert certs.certificate_status(bad_pin, db_path=db, now_utc=now).reason == "CERTIFICATE_BINDING_MISMATCH"
    bad_sym = replace(cfg, symbols=("XAUUSD",))
    assert certs.certificate_status(bad_sym, db_path=db, now_utc=now).reason == "CERTIFICATE_BINDING_MISMATCH"


def test_owner_toggle_to_trade_succeeds_with_ack_and_fails_without_ack(env):
    strat_path, db, _ = env
    snap = load_strategy_snapshot(strat_path, allow_last_good=False)
    fp = snap.config_for(SID).fingerprint

    # Without ACK -> rolled back
    with pytest.raises(ControlDenied, match="WORKER_ACK_MISMATCH_ROLLED_BACK"):
        controls.change_strategy_mode(
            {"strategy_id": SID, "run_mode": "trade", "revision": snap.fingerprint, "instance_fingerprint": fp},
            db_path=db, path=strat_path, ack_verifier=lambda revised, path: (False, {"reason": "timeout"}),
        )
    assert load_strategy_snapshot(strat_path, allow_last_good=False).run_mode(SID).value == "shadow"

    # With ACK -> promoted to trade without any certificate JSON
    res = controls.change_strategy_mode(
        {"strategy_id": SID, "run_mode": "trade", "revision": snap.fingerprint, "instance_fingerprint": fp},
        db_path=db, path=strat_path, ack_verifier=lambda revised, path: (True, {}),
    )
    row = next(s for s in res["strategies"] if s["id"] == SID)
    assert row["saved_mode"] == "trade"
    assert row["trade_allowed"] is True
    assert row["certificate"]["status"] == "PINNED_PACKAGE"


def test_candidate_filter_and_retired_expiry_alerts(env):
    strat_path, db, _ = env
    now = datetime.now(UTC)
    snap = load_strategy_snapshot(strat_path, allow_last_good=False)

    # SHADOW instance cannot trade
    flt_shadow = certs.certificate_candidate_filter(snap, db_path=db, now_utc=now)
    assert flt_shadow(SID, snap.config_for(SID).fingerprint, now.isoformat()) == 0

    # TRADE instance with valid pin is allowed
    controls.change_strategy_mode(
        {"strategy_id": SID, "run_mode": "trade", "revision": snap.fingerprint, "instance_fingerprint": snap.config_for(SID).fingerprint},
        db_path=db, path=strat_path, ack_verifier=lambda revised, path: (True, {}),
    )
    snap_trade = load_strategy_snapshot(strat_path, allow_last_good=False)
    flt_trade = certs.certificate_candidate_filter(snap_trade, db_path=db, now_utc=now)
    assert flt_trade(SID, snap_trade.config_for(SID).fingerprint, now.isoformat()) == 1
    assert flt_trade("other_instance", snap_trade.config_for(SID).fingerprint, now.isoformat()) == 0

    sent = []
    async def _send(msg):
        sent.append(msg)
        return True
    assert asyncio.run(deliver_expiry_alerts(db, send=_send, now_utc=now)) == 0
    assert sent == []
