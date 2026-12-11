from copy import deepcopy

import pytest

from scripts.install_shadow_package import PackageInstallError, add_shadow

RELEASE = 'v0.2.38:' + 'a' * 40
BEFORE, AFTER, CATALOG, PIN, PREVIEW, INSTANCE = (c * 64 for c in 'bcdef0')
STRATEGY = 'test_strategy'
ID = 'test-shadow-1'
WORKERS = ('candidate_scanner', 'execution_worker')


class Gateway:
    def __init__(self):
        self.calls = []
        self.plan = {
            'action': 'add', 'strategy_type': STRATEGY, 'package_fingerprint': PIN,
            'before_revision': BEFORE, 'proposed_revision': AFTER, 'catalog_fingerprint': CATALOG,
            'preview_fingerprint': PREVIEW, 'can_apply': True, 'blockers': [],
            'affected_instances': [{'instance_id': ID, 'instance_fingerprint': INSTANCE,
                'package_fingerprint': PIN, 'strategy_type': STRATEGY, 'state': 'NEW', 'run_mode': 'shadow'}],
        }
        self.state = {'revision': BEFORE, 'package_catalog': {'state': 'SEALED_VERIFIED_PINS',
            'fingerprint': CATALOG, 'packages': [{'strategy_id': STRATEGY, 'package_fingerprint': PIN,
                'state': 'REGISTERED', 'instances': []}]}, 'strategies': []}
        self.lost = False
        self.stale_worker = False

    def request(self, method, path, body=None, *, release_id=None):
        self.calls.append((method, path, deepcopy(body), release_id))
        if path == '/api/release':
            return {'release_id': RELEASE, 'bundle_fingerprint': '1' * 64}
        if path == '/api/strategies':
            return deepcopy(self.state)
        assert release_id == RELEASE and body is not None
        if body['preview']:
            return {'ok': True, 'result': self.plan}
        preview = self.calls[-2][2]
        assert preview is not None
        assert body == {**preview, 'preview': False, 'preview_fingerprint': PREVIEW}
        if self.lost:
            raise TimeoutError('timeout')
        self.state.update(revision=AFTER, applied=True, applied_revision=AFTER,
            workers={w: {'applied': True, 'revision': AFTER} for w in WORKERS}, strategies=[{
                'instance_id': ID, 'strategy_type': STRATEGY, 'package_fingerprint': PIN,
                'parameters_fingerprint': INSTANCE, 'saved_mode': 'shadow', 'applied_mode': 'shadow',
            }])
        if self.stale_worker:
            self.state['workers']['execution_worker']['revision'] = BEFORE
        return {'ok': True, 'result': {'lifecycle_result': 'APPLIED', 'ack_verified': True, 'revision': AFTER}}


def test_default_only_previews_the_exact_selected_pin():
    gateway = Gateway()
    result = add_shadow(gateway, strategy_type=STRATEGY, instance_id=ID, expected_pin=PIN)
    assert result['status'] == 'PREVIEW_ONLY'
    assert gateway.calls[-1][2] == {'operation': 'package_lifecycle', 'action': 'add', 'preview': True,
        'revision': BEFORE, 'catalog_fingerprint': CATALOG, 'strategy_type': STRATEGY,
        'package_fingerprint': PIN, 'instance_id': ID, 'instance_fingerprint': 'NEW'}


def test_apply_checks_live_revision_and_both_worker_acks():
    gateway = Gateway()
    result = add_shadow(gateway, strategy_type=STRATEGY, instance_id=ID, expected_pin=PIN, confirm=lambda plan: True)
    assert result['status'] == 'APPLIED_SHADOW'
    assert [p for m, p, _, _ in gateway.calls if m == 'GET'] == ['/api/release', '/api/strategies', '/api/release', '/api/strategies']


@pytest.mark.parametrize('fault', ['wrong_pin', 'unsafe_plan', 'decline', 'lost', 'stale_ack'])
def test_does_not_turn_unverified_state_into_success_or_retry_apply(fault):
    gateway = Gateway()
    pin = PIN
    if fault == 'wrong_pin':
        pin = '9' * 64
    elif fault == 'unsafe_plan':
        gateway.plan['affected_instances'][0]['run_mode'] = 'trade'
    elif fault == 'lost':
        gateway.lost = True
    elif fault == 'stale_ack':
        gateway.stale_worker = True
    if fault == 'decline':
        assert add_shadow(gateway, strategy_type=STRATEGY, instance_id=ID, expected_pin=pin,
                          confirm=lambda plan: False)['status'] == 'CANCELLED'
    else:
        with pytest.raises(PackageInstallError, match={'wrong_pin': 'PIN', 'unsafe_plan': 'PREVIEW',
                                                       'lost': 'UNCONFIRMED', 'stale_ack': 'UNCONFIRMED'}[fault]):
            add_shadow(gateway, strategy_type=STRATEGY, instance_id=ID, expected_pin=pin, confirm=lambda plan: True)
    attempts = [b for _, _, b, _ in gateway.calls if b and b['preview'] is False]
    assert len(attempts) == int(fault in {'lost', 'stale_ack'})
