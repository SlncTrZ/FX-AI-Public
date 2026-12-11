import os
import stat

import pytest

from scripts import first_install
from scripts import owner_gateway as owner


@pytest.mark.parametrize(('bind', 'advertised'), [
    (None, '127.0.0.1'), ('192.168.1.20', '192.168.1.20'), ('0.0.0.0', '192.168.1.21'),
])
def test_auto_origin(monkeypatch, bind, advertised):
    for key in ('ORIGIN', 'PORT', 'BIND'):
        monkeypatch.delenv('FOREX_AI_OWNER_' + key, raising=False)
    if bind:
        monkeypatch.setenv('FOREX_AI_OWNER_BIND', bind)
    monkeypatch.setattr(owner, 'primary_ipv4', lambda: '192.168.1.21')
    assert owner.endpoint() == ((bind or '127.0.0.1', 8765), f'http://{advertised}:8765')


def test_invalid_bind(monkeypatch):
    monkeypatch.setenv('FOREX_AI_OWNER_BIND', 'localhost')
    with pytest.raises(SystemExit, match='^OWNER_BIND_INVALID$'):
        owner.endpoint()


@pytest.mark.parametrize('origin', ['http://example.com', 'http://example.com:8765',
                                    'http://127.0.0.1:443', 'http://127.0.0.1:8765/'])
def test_invalid_origin(origin):
    with pytest.raises(ValueError):
        owner.Gateway(('127.0.0.1', 8765), origin=origin, user='test', password='test', backend=None)


@pytest.mark.parametrize('secure', [True, False])
def test_cookie_policy(monkeypatch, secure):
    monkeypatch.setattr(owner.auth.Gateway, '__init__', lambda *a, **kw: None)
    origin = 'https://example.com' if secure else 'http://127.0.0.1:8765'
    srv = owner.Gateway(('127.0.0.1', 8765), origin=origin, user='test', password='test', backend=None)
    flags = srv.cookie_flags.strip().split('; ')
    assert flags == (['Secure'] if secure else []) + ['HttpOnly', 'SameSite=Strict']
    assert srv.cookie_name.startswith('__Host-') is secure


def test_provision_once(tmp_path, monkeypatch):
    first_install._seed_owner_gateway(tmp_path)
    path = tmp_path / 'owner-gateway.env'
    values = dict(line.split('=', 1) for line in path.read_text().splitlines() if not line.startswith('#'))
    assert values['FOREX_AI_OWNER_USERNAME'] == 'owner'
    assert len(values['FOREX_AI_OWNER_PASSWORD']) == 24
    assert values['FOREX_AI_OWNER_BIND'] == '0.0.0.0'
    assert 'FOREX_AI_OWNER_ORIGIN' not in values
    if os.name == 'posix':
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    monkeypatch.setenv('FOREX_AI_OWNER_BIND', values['FOREX_AI_OWNER_BIND'])
    monkeypatch.delenv('FOREX_AI_OWNER_ORIGIN', raising=False)
    monkeypatch.delenv('FOREX_AI_OWNER_PORT', raising=False)
    monkeypatch.setattr(owner, 'primary_ipv4', lambda: '192.168.1.22')
    assert owner.endpoint() == (('0.0.0.0', 8765), 'http://192.168.1.22:8765')
    path.write_bytes(b'operator-managed\n')
    first_install._seed_owner_gateway(tmp_path)
    assert path.read_bytes() == b'operator-managed\n'
