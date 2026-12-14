from dataclasses import replace
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
import yaml

from forex_ai.dashboard import package_lifecycle, strategy_controls as controls
from forex_ai.dashboard.owner_controls import apply_instance_config
from forex_ai.execution.state import ExecutionState, OrderIntent
from forex_ai.integration.engine import production_strategy_bindings
from forex_ai.journal.integration_repository import SQLiteIntentRepository, persist_candidate
from forex_ai.strategy import config
from forex_ai.strategy.contracts import Candle, MarketSnapshot, TimeframeSnapshot
from forex_ai.strategy.package_release import PACKAGE_ROOT, PackageReleaseError
from forex_ai.strategy.package_transition import PROTOCOL, RUNTIME_PROTOCOL, plan_package_migration
from forex_ai.strategy.v3.simulator import ShadowSimulator
from test_p0_package_lifecycle import apply, body, env
from test_p0_package_release import package, registry, sealed_release


def write_protocol(root):
    marker = root / RUNTIME_PROTOCOL
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps(PROTOCOL), encoding='utf-8')


@pytest.fixture(autouse=True)
def prior_protocol(tmp_path):
    write_protocol(tmp_path / 'release')


def seed_exposure(db, reg, cfg):
    opened = datetime(2026, 11, 25, 12, tzinfo=timezone.utc)
    prior = Candle(opened - timedelta(minutes=15), 1.1, 1.2, 1.0, 1.1, 10)
    market = MarketSnapshot('XAUUSDm', opened, int(opened.timestamp()*1000), 1.1, 1.2,
                            {'M15': TimeframeSnapshot('M15', (prior,))},
                            metadata={'canonical_symbol': 'XAUUSD', 'broker_symbol': 'XAUUSDm'})
    candidate = reg.registered_package('example_package').plugin().evaluate(market, cfg, opened).candidate
    persist_candidate(db, candidate)
    repo = SQLiteIntentRepository(db)
    intent = OrderIntent(intent_id='unknown', candidate_id=candidate.candidate_id,
                         idempotency_key='fixture', symbol='XAUUSDm', side='BUY',
                         volume=Decimal('.01'), entry=Decimal('1.2'), stop_loss=Decimal('1.1'),
                         take_profit=Decimal('1.4'), state=ExecutionState.UNKNOWN, created_at_utc=opened)
    repo.save(intent)
    shadow = ShadowSimulator(db, account_fingerprint='a'*64, instance_id='gold_test',
                             config_fingerprint=cfg.fingerprint, decision_timeframe='M15')
    assert shadow.open_virtual_trade(candidate, volume=.01)
    return repo, intent, shadow, opened


@pytest.mark.parametrize('worker_count', [1, 2])
def test_retire_positive_drain_archive_restart(env, worker_count, monkeypatch, tmp_path):
    path, db, reg, _ = env
    raw = yaml.safe_load(path.read_bytes())
    raw['strategies']['gold_test']['run_mode'] = 'trade'
    path.write_text(yaml.safe_dump(raw), encoding='utf-8')
    before = config.load_strategy_snapshot(path, allow_last_good=True)
    old_trade = config.last_good_path(path).read_bytes()
    binding, = production_strategy_bindings(before)
    assert binding.run_mode.value == 'trade'
    cfg = binding.config
    pin = reg.registered_package('example_package').descriptor.fingerprint
    assert cfg.package_fingerprint == pin
    repo, intent, shadow, opened = seed_exposure(db, reg, cfg)

    def acknowledge(snap, active):
        actual = config.load_strategy_snapshot(active, allow_last_good=False)
        assert actual.fingerprint == snap.fingerprint
        for worker in tuple(controls.WORKERS)[:worker_count]:
            controls.record_strategy_applied(db, actual, worker=worker)
        return controls.read_strategy_controls(db_path=db, path=active)['applied'], {}

    result = apply((path, db, reg, acknowledge), body(env, 'retire'))
    state = controls.read_strategy_controls(db_path=db, path=path)
    assert result['ack_verified'] is state['applied'] is (worker_count == 2)
    assert sum(w['applied'] for w in state['workers'].values()) == worker_count
    gold = next(p for p in state['package_catalog']['packages'] if p['strategy_id'] == 'example_package')
    assert gold['state'] == 'RETIRED' and not gold['trade_allowed']
    retired = config.load_strategy_snapshot(path, allow_last_good=False)
    assert retired.fingerprint == state['revision'] != before.fingerprint
    assert production_strategy_bindings(retired) == ()
    assert repo.get(intent.intent_id).state is ExecutionState.UNKNOWN

    monkeypatch.setattr(package_lifecycle, '_verified_broker_inventory',
                        lambda db: {'positions': 0, 'pending_orders': 0})
    def preview(action):
        return apply_instance_config(body(env, action), db_path=db, path=path)

    exposed = preview('uninstall')
    assert exposed['drain_status'] == 'ACTIVE_EXPOSURE'
    assert exposed['journal_references']['unknown_intents'] == 1
    assert exposed['journal_references']['open_shadow'] == 1
    target = tmp_path / 'target/release'
    write_protocol(target)
    rel, btc_pin = package(target / PACKAGE_ROOT, 'M15_BTC', sid='btc_test_package', symbol='BTCUSD')
    sealed_release(target, {rel: btc_pin})

    def archive(status):
        return plan_package_migration(active=path, prior_root=config.PROJECT_ROOT, target_root=target,
                                      migration_map={'example_package': 'ARCHIVE'},
                                      drain_receipts={'example_package': status})

    with pytest.raises(PackageReleaseError, match='PACKAGE_TRANSITION_DRAIN_REQUIRED'):
        archive(exposed['drain_status'])
    repo.save(replace(intent, state=ExecutionState.REJECTED))
    assert preview('upgrade')['drain_status'] == 'ACTIVE_EXPOSURE'
    shadow.replay_closed_bars('XAUUSDm', [Candle(opened, 1.2, 1.5, 1.0, 1.2, 12)],
                              opened + timedelta(minutes=15))
    saved = path.read_bytes()
    for action in ('upgrade', 'uninstall'):
        plan = preview(action)
        assert plan['drain_status'] == 'DRAINED'
        assert not plan['can_apply'] and not plan['physical_uninstall_allowed']
        assert 'SEALED_RELEASE_CHANGE_REQUIRED' in plan['blockers']
    assert archive(plan['drain_status'])['archived_tombstones'] == [
        {'strategy_id': 'example_package', 'old_pin': pin, 'status': 'ARCHIVED_TOMBSTONE'}]
    assert path.read_bytes() == saved

    # Archive is a plan; restarting the prior sealed release must keep the stop revision.
    reg.clear()
    restarted = config.load_strategy_snapshot(path, allow_last_good=False)
    assert restarted.fingerprint == retired.fingerprint
    assert restarted.retired_packages['example_package'] == pin
    assert restarted.inactive_instances['gold_test'].state == 'RETIRED'
    assert production_strategy_bindings(restarted) == ()
    # Verify the actual scanner handoff, stopping before any broker access.
    from scripts import scan_candidates as scanner
    from forex_ai.strategy import certificates

    monkeypatch.setattr(scanner, 'load_runtime_config', lambda: SimpleNamespace(db_path=db))
    monkeypatch.setattr(scanner, 'load_strategy_snapshot', lambda: restarted)
    monkeypatch.setattr(scanner, 'load_market_context_snapshot', lambda: SimpleNamespace(loaded_from_last_good=False))
    monkeypatch.setattr(scanner, 'assess_runtime_health', lambda db: SimpleNamespace(healthy=True))
    monkeypatch.setattr(scanner, 'load_risk_profile', lambda: None)
    monkeypatch.setattr(scanner, 'record_strategy_applied', lambda *a, **kw: None)
    monkeypatch.setattr(certificates, 'record_expirations', lambda *a, **kw: None)
    monkeypatch.setattr(scanner, 'MT5Client', lambda *a: pytest.fail('broker access'))

    class StopAfterBindings(Exception):
        pass

    def capture(**kwargs):
        assert kwargs['strategies'] == ()
        assert kwargs['inactive_shadow_configs'] == (cfg,)
        raise StopAfterBindings

    monkeypatch.setattr(scanner, 'DecisionOrchestrator', capture)
    with pytest.raises(StopAfterBindings):
        scanner.main.__wrapped__()

    # An invalid active revision must not roll back to the pre-retirement TRADE file.
    config.last_good_path(path).write_bytes(old_trade)
    path.write_text('[broken', encoding='utf-8')
    reg.clear()
    with pytest.raises(ValueError, match='PACKAGE_LIFECYCLE_RECOVERY_REQUIRED'):
        config.load_strategy_snapshot(path, allow_last_good=True)
    path.write_bytes(saved)
    recovered = config.load_strategy_snapshot(path, allow_last_good=True)
    assert recovered.fingerprint == retired.fingerprint
    assert production_strategy_bindings(recovered) == ()
