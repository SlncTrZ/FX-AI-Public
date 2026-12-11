"""Verified, synthetic EURUSD package + certificate for execution-only tests.

All files and grants live in the per-test directory/database. Production
pins, registry catalog and certificate authority are not bypassed.
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json

from forex_ai.journal.integration_repository import persist_candidate
from forex_ai.strategy.config import RunMode, StrategyConfigSnapshot, StrategySpec, bundled_strategy_snapshot
from forex_ai.strategy.contracts import CandidateEnvelope, StrategyConfig, StrategyVersion

_fixture_patch = None
_fixture_registries = []


def cleanup_execution_fixture():
    for registry in _fixture_registries:
        registry.clear()
    _fixture_registries.clear()


def certified_test_config(
    db: Path,
    *,
    sid: str = "eurusd_m5_fixture",
    version: str = "1.0.0",
    symbol: str = "EURUSD",
    decision_timeframe: str = "M5",
    parameters: dict | None = None,
    instance_id: str | None = None,
    now: datetime | None = None,
    grant: bool = True,
    cert_dir: Path | None = None,
) -> StrategyConfig:
    """Register an isolated SHA-pinned package + certificate + DB grant for tests."""
    from hashlib import sha256
    import yaml
    from forex_ai.journal.db import session
    from forex_ai.strategy import certificates as certs
    from forex_ai.strategy.v3.registry import REGISTRY, StrategyRegistry

    if _fixture_patch is None:
        raise RuntimeError("certified_test_config requires isolated pytest registry")
    # The synthetic package needs the reviewed registry, not the bundled instance config.
    from forex_ai.config import PROJECT_ROOT
    REGISTRY.ensure_loaded(PROJECT_ROOT)

    import re as _re
    if not _re.fullmatch(r"[a-z][a-z0-9_]{1,79}", sid):
        sid = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in sid.lower())
        if not sid or not sid[0].isalpha():
            sid = "pkg_" + sid
    if not _re.fullmatch(r"[0-9]+(?:\.[0-9]+){2}(?:[-+][A-Za-z0-9.-]+)?", version):
        parts = [p for p in version.split(".") if p.isdigit()]
        while len(parts) < 3:
            parts.append("0")
        version = ".".join(parts[:3])

    params = dict(parameters or {"decision_timeframe": decision_timeframe, "sizing_mode": "risk_budget", "proposed_risk_pct": "1"})
    params.setdefault("decision_timeframe", decision_timeframe)
    now_dt = now or datetime.now(timezone.utc)

    base = Path(cert_dir) if cert_dir is not None else (Path(db).parent / f"{Path(db).stem}-cert-fixtures")
    pkgs = base / "packages"
    safe_folder = f"{decision_timeframe}_{''.join(ch if ch.isalnum() else '_' for ch in sid)}"
    pkg_dir = pkgs / symbol / safe_folder
    if not pkg_dir.exists():
        pkg_dir.mkdir(parents=True)
        field_lines = []
        for k, v in params.items():
            if isinstance(v, bool):
                field_lines.append(f"    {k}: bool = {v!r}")
            elif isinstance(v, int):
                field_lines.append(f"    {k}: int = {v!r}")
            elif isinstance(v, float):
                field_lines.append(f"    {k}: float = {v!r}")
            else:
                field_lines.append(f"    {k}: str = {str(v)!r}")
        params_src = (
            "from pydantic import BaseModel, ConfigDict\n"
            "class Params(BaseModel):\n"
            "    model_config = ConfigDict(extra='forbid', frozen=True)\n"
            + "\n".join(field_lines)
            + "\n"
        )
        source_src = (
            "from forex_ai.strategy.v3.base import BaseStrategy, register_strategy\n"
            "from .parameters import Params\n"
            f"@register_strategy({sid!r}, {version!r}, Params, symbols=({symbol!r},))\n"
            "class TestFixture(BaseStrategy):\n"
            f"    def history_requirements(self, params): return {{{decision_timeframe!r}: 20}}\n"
            "    def evaluate(self, snapshot, config, now_utc): raise NotImplementedError\n"
        )
        files = {
            "strategy.py": source_src.encode(),
            "parameters.py": params_src.encode(),
            "config.yaml": yaml.safe_dump({"parameters": params}, sort_keys=False).encode(),
            "tests/test_strategy.py": b"# inert fixture\n",
            "evidence/README.md": b"Test-only certified fixture.\n",
        }
        for name, data in files.items():
            p = pkg_dir / name
            p.parent.mkdir(exist_ok=True)
            p.write_bytes(data)
        manifest = {
            "schema_version": 1,
            "strategy_id": sid,
            "version": version,
            "instrument": symbol,
            "decision_timeframe": decision_timeframe,
            "signal_clock": "closed_bar",
            "files": {name: sha256(data).hexdigest() for name, data in files.items()},
        }
        manifest_bytes = yaml.safe_dump(manifest).encode()
        (pkg_dir / "manifest.yaml").write_bytes(manifest_bytes)
        pin = sha256(manifest_bytes).hexdigest()
        relative = pkg_dir.relative_to(pkgs).as_posix()
        registry = StrategyRegistry()
        pkg = registry.register_approved_packages(pkgs, {relative: pin})[0]
        _fixture_registries.append(registry)
        _fixture_patch.setitem(REGISTRY._packages, sid, pkg)
        _fixture_patch.setitem(REGISTRY._plugins, (sid, version), pkg.plugin)
        _fixture_patch.setitem(REGISTRY._canonical_version, sid, version)
    else:
        pkg = REGISTRY.registered_package(sid)
        assert pkg is not None

    desc = pkg.descriptor
    cfg = StrategyConfig(
        StrategyVersion(desc.strategy_id, desc.version),
        params,
        instance_id=instance_id,
        symbols=(desc.instrument,),
        package_fingerprint=desc.fingerprint,
        preset_fingerprint=desc.preset_fingerprint,
    )

    strat_yaml = base / "strategy.yaml"
    _fixture_patch.setenv("FOREX_AI_STRATEGY_CONFIG", str(strat_yaml))
    status = certs.certificate_status(cfg, db_path=db, now_utc=now_dt)
    assert status.reason is None, status.reason
    return cfg


def _trade_snapshot(db,now):
    from forex_ai.strategy.v3.registry import REGISTRY,StrategyRegistry
    from forex_ai.strategy import certificates as certs
    from test_p0_package_registry import package
    if _fixture_patch is None:
        raise RuntimeError("execution fixture requires isolated pytest registry")
    # Load the real reviewed catalog before adding a scoped test package.
    bundled_strategy_snapshot()
    sid="eurusd_m15_fixture"
    target=Path(db).parent/(Path(db).stem+"-verified-execution-fixture")
    pkgs=target/"packages"
    relative,pin=package(pkgs,folder="M15_ExecutionFixture",sid=sid,symbol="EURUSD")
    registry=StrategyRegistry()
    pkg=registry.register_approved_packages(pkgs,{relative:pin})[0]
    _fixture_registries.append(registry)
    _fixture_patch.setitem(REGISTRY._packages,sid,pkg)
    desc=pkg.descriptor
    cfg=StrategyConfig(StrategyVersion(desc.strategy_id,desc.version),pkg.original_parameters(),
        instance_id=sid,symbols=(desc.instrument,),package_fingerprint=desc.fingerprint,
        preset_fingerprint=desc.preset_fingerprint)
    snapshot=StrategyConfigSnapshot(schema_version=4,
        strategies={sid:StrategySpec(run_mode=RunMode.TRADE,config=cfg)},
        fingerprint="execution-fixture-snapshot",source_path=target/"strategy.yaml")
    status=certs.certificate_status(cfg,db_path=db,now_utc=now)
    assert status.reason is None,status.reason
    assert certs.entry_certificate_status(cfg,db_path=db,now_utc=now,candidate_at=now).reason is None
    return snapshot


def seed_execution_candidates(db, now, ids):
    snapshot = _trade_snapshot(db,now)
    from forex_ai.journal.db import session
    from forex_ai.risk.reservations import RiskReservationStore
    RiskReservationStore(db)
    sid = next(sid for sid in snapshot.strategies if snapshot.can_trade(sid))
    cfg = snapshot.config_for(sid)
    for cid in ids:
        persist_candidate(db, CandidateEnvelope(
            cid, cid, sid, cfg.version.version, "EURUSD", "BUY", 1.1, 1.09, 1.12,
            now, int(now.timestamp() * 1000), now + timedelta(days=365), "fixture", "fixture",
            strategy_config_fingerprint=cfg.fingerprint,
            decision_timeframe=cfg.parameters["decision_timeframe"],
            instance_id=cfg.instance_id))
        with session(db) as con:
            con.execute("""INSERT INTO risk_reservations_v1(
                reservation_id,account_fingerprint,account_currency,opportunity_id,candidate_id,
                idempotency_key,strategy_id,canonical_symbol,broker_symbol,side,correlation_group,
                volume,risk_amount,margin_required,state,created_at_utc,updated_at_utc,
                lease_expires_at_utc,lease_expires_epoch_ms,conversion_metadata_json,payload_json)
                VALUES(?, 'fixture-account','USD',?,?,?,?,'EURUSD','EURUSD','BUY','fixture',
                       '0.10','10','20','PENDING',?,?,?,?, '{}','{}')""",
                (cid, cid, cid, cid, sid, now.isoformat(), now.isoformat(),
                 (now + timedelta(days=365)).isoformat(), int((now + timedelta(days=365)).timestamp() * 1000)))
    return snapshot
