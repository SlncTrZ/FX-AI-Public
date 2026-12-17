"""Offline installed-pin inventory against synthetic sealed releases."""
import json
from datetime import UTC, datetime
from hashlib import sha256

import pytest
import yaml
from test_p0_package_registry import package, sealed_release

from forex_ai.strategy import package_transition as transition
from forex_ai.strategy.config_transaction import marker_path
from forex_ai.strategy.package_release import PACKAGE_ROOT, PackageReleaseError


@pytest.fixture(params=['M30', 'H1'])
def snapshot(tmp_path, request):
    return _snapshot(tmp_path, request.param, mixed=False)[:3]


def _snapshot(tmp_path, tf, *, mixed):
    prior, target = tmp_path / 'prior', tmp_path / 'target'
    rel, _ = package(prior / PACKAGE_ROOT, tf + '_Example')
    folder = prior / PACKAGE_ROOT / rel
    preset = folder / 'config.yaml'
    preset.write_bytes(preset.read_bytes().replace(b'M15', tf.encode()))
    manifest = folder / 'manifest.yaml'
    data = yaml.safe_load(manifest.read_bytes())
    data['decision_timeframe'] = tf
    data['files']['config.yaml'] = sha256(preset.read_bytes()).hexdigest()
    manifest.write_text(yaml.safe_dump(data))
    pin = sha256(manifest.read_bytes()).hexdigest()
    changed = []
    for root, pins in ((prior, {rel: pin}), (target, {})):
        if mixed:
            path, digest = package(root / PACKAGE_ROOT, 'M15_Retained', sid='retained_package')
            if root == target:
                package_dir = root / PACKAGE_ROOT / path
                config = package_dir / 'config.yaml'
                config.write_bytes(config.read_bytes().replace(b'risk: 2.0', b'risk: 1.5'))
                new_manifest = package_dir / 'manifest.yaml'
                values = yaml.safe_load(new_manifest.read_bytes())
                values['files']['config.yaml'] = sha256(config.read_bytes()).hexdigest()
                new_manifest.write_text(yaml.safe_dump(values))
                digest = sha256(new_manifest.read_bytes()).hexdigest()
            pins[path] = digest
            changed.append(digest)
        (root / 'deploy').mkdir(parents=True, exist_ok=True)
        (root / transition.RUNTIME_PROTOCOL).write_text(json.dumps(transition.PROTOCOL))
        sealed_release(root, pins)
    spec = {'strategy_type': 'example_package', 'version': '1.0.0', 'package_fingerprint': pin,
            'run_mode': 'trade', 'symbols': ['XAUUSD'], 'parameters': {'decision_timeframe': tf, 'risk': 2.0}}
    active = tmp_path / 'strategy.yaml'
    active.write_text(yaml.safe_dump({'schema_version': 4, 'strategies': {}, 'lifecycle': {
        'inactive_instances': {'former': {'state': 'RETIRED', 'spec': spec}},
        'retired_packages': {'example_package': pin}}}))
    backup = tmp_path / 'strategy.last-good.yaml'
    backup.write_text(yaml.safe_dump({'schema_version': 4, 'strategies': {'older': spec}}))
    if mixed:
        raw = yaml.safe_load(active.read_bytes())
        retained = {**spec, 'strategy_type': 'retained_package', 'package_fingerprint': changed[0],
                    'parameters': {'decision_timeframe': 'M15', 'risk': 2.0}}
        raw['strategies']['kept'] = retained
        raw['lifecycle']['inactive_instances']['paused'] = {'state': 'PAUSED', 'spec': dict(retained)}
        # No YAML aliases in installed configs.
        active.write_text(yaml.safe_dump(json.loads(json.dumps(raw))))
    return {'active': active, 'prior_root': prior, 'target_root': target}, backup, pin, changed


def test_inventory_preserves_stale_rollback_and_blocks_cutover(snapshot, capsys):
    from forex_ai.strategy.archive_preflight import main

    args, backup, pin = snapshot
    active = args['active']
    before = active.read_bytes(), backup.read_bytes()
    assert main(['--active', str(active), '--prior-root', str(args['prior_root']),
                 '--target-root', str(args['target_root'])]) == 2
    report = json.loads(capsys.readouterr().out)
    assert report['state'] == 'ARCHIVE_REQUIRED'
    assert report['drain_status'] == report['worker_acks'] == 'UNVERIFIED'
    item, = report['removed']
    assert item['old_pin'] == pin
    assert item['active'] == {'retired': True, 'instances': {'former': 'RETIRED'}}
    assert item['last_good'] == {'retired': False, 'instances': {'older': 'ACTIVE'}}
    with pytest.raises(PackageReleaseError, match='ARCHIVE_OR_UPGRADE_REQUIRED'):
        transition.check_package_release_transition(**args)
    assert (active.read_bytes(), backup.read_bytes()) == before


@pytest.mark.parametrize('backup_only', [True, False])
def test_upgrade_opt_in_cannot_remove_even_unconfigured_pin(snapshot, backup_only):
    args, backup, _ = snapshot
    active = args['active']
    active.write_text('schema_version: 4\nstrategies: {}\n')
    if not backup_only:
        backup.unlink()
    with pytest.raises(PackageReleaseError, match='ARCHIVE_OR_UPGRADE_REQUIRED'):
        transition.plan_installed_upgrade(**args, apply=True,
                                          drain_receipts={'example_package': 'DRAINED'})


def test_invalid_backup_and_pending_audit_fail_closed(snapshot):
    from forex_ai.strategy.archive_preflight import inventory

    args, backup, pin = snapshot
    backup.write_text(backup.read_text().replace(pin, 'a' * 64))
    with pytest.raises(PackageReleaseError, match='PIN_REFERENCE_MISSING'):
        inventory(**args)
    marker_path(backup).write_text('{}')
    with pytest.raises(ValueError, match='TRANSACTION_INCOMPLETE'):
        inventory(**args)


def test_cli_distinguishes_unchanged_catalog_from_invalid_snapshot(snapshot, capsys):
    from forex_ai.strategy.archive_preflight import main

    args, backup, _ = snapshot
    prior = str(args['prior_root'])
    argv = ['--active', str(args['active']), '--prior-root', prior, '--target-root', prior]
    assert main(argv) == 0
    assert json.loads(capsys.readouterr().out)['state'] == 'NO_PIN_LOSS'
    backup.write_text('invalid: [example-private-value')
    assert main(argv) == 1
    output = capsys.readouterr().out
    assert 'example-private-value' not in output
    assert json.loads(output)['state'] == 'INVALID_SNAPSHOT'


@pytest.mark.parametrize("tf", ["M30", "H1"])
@pytest.mark.parametrize("mixed", [False, True])
def test_isolated_roundtrip(tmp_path, monkeypatch, mixed, tf):
    from forex_ai.dashboard import strategy_controls as controls
    from forex_ai.journal.db import initialize, session
    from forex_ai.mt5.contracts import canonical_fingerprint
    from forex_ai.risk import account_guard
    from forex_ai.strategy import config
    from forex_ai.strategy.archive_preflight import rehearse_archive
    from forex_ai.strategy.v3 import registry

    args, backup, pin, changed = _snapshot(tmp_path, tf, mixed=mixed)
    active = args['active']
    monkeypatch.setattr(config, 'PROJECT_ROOT', args['prior_root'])
    isolated = registry.StrategyRegistry()
    monkeypatch.setattr(registry, 'REGISTRY', isolated)
    isolated.load_release_packages(args['prior_root'])
    snap = config.load_strategy_snapshot(active, allow_last_good=False)
    db = tmp_path / 'journal.db'
    initialize(db)
    inputs = {**args, 'db': db, 'pins': {'example_package': pin}}
    with pytest.raises(PackageReleaseError, match='PIN_SCOPE_MISMATCH'):
        rehearse_archive(**{**inputs, 'pins': {'example_package': '0' * 64}})
    with pytest.raises(PackageReleaseError, match='PIN_SCOPE_MISMATCH' if mixed else 'RETIREMENT_REQUIRED'):
        rehearse_archive(**inputs)
    original = active.read_bytes()
    if mixed:
        from forex_ai.strategy.archive_preflight import inventory
        report = inventory(**args)
        assert report["mixed"] and report["changed_pins"] == ["retained_package"]
        change, = report["changes"]
        assert (change["old_pin"], change["new_pin"]) == tuple(changed)
        assert change["active"]["instances"] == {"kept": "ACTIVE", "paused": "PAUSED"}
        with pytest.raises(PackageReleaseError, match="PIN_SCOPE_MISMATCH"):
            rehearse_archive(**inputs, upgrade_pins={"retained_package": tuple(reversed(changed))})
        inputs["upgrade_pins"] = {"retained_package": tuple(changed)}
    backup.write_bytes(original)
    controls.record_strategy_applied(db, snap, worker=controls.WORKERS[0])
    with pytest.raises(PackageReleaseError, match='ACK_REQUIRED'):
        rehearse_archive(**inputs)
    controls.record_strategy_applied(db, snap, worker=controls.WORKERS[1])
    with session(db) as con:
        con.execute("UPDATE audit_events SET payload_json='{}' WHERE source=?", (controls.WORKERS[1],))
    with pytest.raises(PackageReleaseError, match='ACK_REQUIRED'):
        rehearse_archive(**inputs)
    controls.record_strategy_applied(db, snap, worker=controls.WORKERS[1])
    with pytest.raises(PackageReleaseError, match='DRAIN_REQUIRED'):
        rehearse_archive(**inputs)
    identity = {'login': 123, 'server': 'fixture', 'currency': 'USD'}
    account_guard.DEFAULT_FINGERPRINT_PATH.write_text(account_guard.account_fingerprint(identity))
    now = datetime.now(UTC).isoformat()
    with session(db) as con:
        con.execute("INSERT INTO accounts(timestamp,login,server,currency,balance,equity,raw_json) "
                    "VALUES(?,123,'fixture','USD',100,100,'{}')", (now,))
        for count in (1, 0):
            payload = {'account_identity_fingerprint': canonical_fingerprint(identity),
                       'account_currency': 'USD', 'account_captured_at_utc': now,
                       'symbols': {'XAUUSD': 'XAUUSDm'},
                       'broker_exposure_inventory': {'positions': 0, 'pending_orders': count}}
            con.execute("INSERT INTO runtime_heartbeats(timestamp_utc,health_state,reason,payload_json) "
                        "VALUES(?,'HEALTHY','SYNC_COMPLETE',?)", (now, json.dumps(payload)))
            con.commit()
            if count:
                with pytest.raises(PackageReleaseError, match='DRAIN_REQUIRED'):
                    rehearse_archive(**inputs)
    with session(db) as con:
        con.execute("INSERT INTO shadow_trades_v3(candidate_id,instance_id,strategy_id,symbol,side,"
                    "entry_price,sl_price,tp_price,status,opened_at_utc,config_fingerprint) "
                    "VALUES('sample','former','example_package','XAUUSD','BUY',2,1,3,'OPEN',?,?)",
                    (now, snap.fingerprint))
    with pytest.raises(PackageReleaseError, match='DRAIN_REQUIRED'):
        rehearse_archive(**inputs)
    with session(db) as con:
        con.execute("UPDATE shadow_trades_v3 SET status='CLOSED' WHERE candidate_id='sample'")
    if mixed:
        from forex_ai.strategy.archive_transaction import stage_archive
        # No implicit opt-in, even with both ACKs, an exact retire pair and a positive drain.
        with pytest.raises(PackageReleaseError, match="PIN_SCOPE_MISMATCH"):
            stage_archive(**{k: v for k, v in inputs.items() if k != "upgrade_pins"},
                          stage_dir=tmp_path / "no-mixed-stage")
        with session(db) as con:
            con.execute("UPDATE shadow_trades_v3 SET instance_id='kept', strategy_id='retained_package', "
                        "status='OPEN' WHERE candidate_id='sample'")
        with pytest.raises(PackageReleaseError, match="DRAIN_REQUIRED"):
            rehearse_archive(**inputs)
        with session(db) as con:
            con.execute("UPDATE shadow_trades_v3 SET status='CLOSED' WHERE candidate_id='sample'")
    result = rehearse_archive(**inputs)
    staged = tmp_path / 'staged'
    staged.mkdir()
    for path, encoded in zip((active, backup), result.staged, strict=True):
        (staged / path.name).write_bytes(encoded)
        assert path.read_bytes() == original
        assert b'example_package' not in encoded
        if mixed:
            source = yaml.safe_load(encoded)
            paused = source['lifecycle']['inactive_instances']['paused']
            assert paused['state'] == 'PAUSED'
            for item in (source['strategies']['kept'], paused['spec']):
                assert item['package_fingerprint'] == changed[1]
                assert item['run_mode'] == 'shadow'
                assert item['parameters']['risk'] == 1.5
    target = args['target_root']
    transition.check_package_release_transition(active=staged / active.name, prior_root=target, target_root=target)
    with pytest.raises(PackageReleaseError, match='STAGE_CHANGED'):
        result.rollback((result.staged[0], b'changed'))
    restored = result.rollback(tuple((staged / path.name).read_bytes() for path in (active, backup)))
    for path, encoded in zip((active, backup), restored, strict=True):
        assert encoded == original
        copy = staged / path.name
        copy.write_bytes(encoded)
        restarted = config.load_strategy_snapshot(copy, allow_last_good=False)
        assert restarted.fingerprint == snap.fingerprint and bool(restarted.strategies) == mixed
    isolated.clear()
