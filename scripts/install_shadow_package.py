#!/usr/bin/env python3
"""Preview or add one pinned SHADOW instance through the HTTPS OwnerGateway."""
from __future__ import annotations

import argparse
import getpass
import http.client
import json
import re
import sys
import warnings
from collections.abc import Callable
from http.cookies import SimpleCookie
from typing import Protocol
from urllib.parse import urlencode, urlsplit

CONFIG_ROUTE = '/api/owner/instance-config'
WORKERS = ('candidate_scanner', 'execution_worker')
COOKIE = '__Host-forex_ai_owner'
HASH = re.compile(r'[a-f0-9]{64}')
MAX_RESPONSE = 8_000_000


class PackageInstallError(RuntimeError):
    """Stable operator-facing failure, without response bodies or secrets."""


class Gateway(Protocol):
    def request(self, method: str, path: str, body: dict | None = None, /, *, release_id: str | None = None) -> dict: ...


class OwnerGateway:
    """Fixed same-origin routes; never exports credentials or persists cookies."""

    def __init__(self, origin: str):
        url = urlsplit(origin)
        if (url.scheme != 'https' or not url.hostname or url.username is not None or url.password is not None
                or url.path not in ('', '/') or url.query or url.fragment
                or not re.fullmatch(r'[A-Za-z0-9.-]+(?::[0-9]+)?', url.netloc)):
            raise PackageInstallError('EXPECTED_HTTPS_OWNER_ORIGIN')
        self.origin = f'https://{url.netloc}'
        self.host = url.hostname
        self.port = url.port or 443
        self.cookie = ''

    def _exchange(self, method: str, path: str, payload: bytes | None, headers: dict) -> tuple[int, bytes, SimpleCookie]:
        conn = http.client.HTTPSConnection(self.host, self.port, timeout=40)
        try:
            authority = urlsplit(self.origin).netloc
            conn.request(method, path, body=payload, headers={**headers, 'Host': authority, 'Origin': self.origin})
            resp = conn.getresponse()
            data = resp.read(MAX_RESPONSE + 1)
            if len(data) > MAX_RESPONSE:
                raise PackageInstallError('GATEWAY_RESPONSE_TOO_LARGE')
            cookies = SimpleCookie()
            if path == '/lan/login' and method == 'POST' and resp.status == 303:
                for header, value in resp.getheaders():
                    if header.lower() == 'set-cookie':
                        cookies.load(value)
            return resp.status, data, cookies
        finally:
            conn.close()

    def login(self, username: str, password: str) -> None:
        code, page, _ = self._exchange('GET', '/lan/login', None, {})
        challenge = re.findall(rb'name="challenge" value="([A-Za-z0-9_-]{16,128})"', page)
        if code != 200 or len(challenge) != 1:
            raise PackageInstallError('OWNER_LOGIN_CHALLENGE_UNAVAILABLE')
        form = urlencode({'username': username, 'password': password, 'challenge': challenge[0].decode()}).encode()
        code, _, cookies = self._exchange('POST', '/lan/login', form,
                                          {'Content-Type': 'application/x-www-form-urlencoded'})
        token = cookies.get(COOKIE)
        if code != 303 or token is None or not re.fullmatch(r'[A-Za-z0-9_-]{16,128}', token.value):
            raise PackageInstallError('OWNER_LOGIN_REJECTED')
        self.cookie = f'{COOKIE}={token.value}'
        caps = self.request('GET', '/api/lan-capabilities')
        if not (caps.get('authenticated') is True and caps.get('scope') == 'owner'
                and caps.get('control_actions') is True and caps.get('origin') == self.origin):
            raise PackageInstallError('OWNER_SCOPE_REQUIRED')

    def request(self, method: str, path: str, body: dict | None = None, *, release_id: str | None = None) -> dict:
        headers = {'Accept': 'application/json', 'Cookie': self.cookie}
        payload = None
        if method == 'POST' and path == CONFIG_ROUTE and body is not None and release_id:
            headers.update({'X-Forex-AI-Action': 'operator-v1', 'X-Forex-AI-Release': release_id,
                            'Content-Type': 'application/json'})
            payload = json.dumps(body, separators=(',', ':')).encode()
        elif method != 'GET' or path not in {'/api/lan-capabilities', '/api/release', '/api/strategies'}:
            raise PackageInstallError('GATEWAY_ROUTE_NOT_ALLOWED')
        code, data, _ = self._exchange(method, path, payload, headers)
        try:
            result = json.loads(data)
        except ValueError as exc:
            raise PackageInstallError('GATEWAY_JSON_UNAVAILABLE') from exc
        if not isinstance(result, dict):
            raise PackageInstallError('GATEWAY_JSON_UNAVAILABLE')
        if code != 200:
            error = result.get('error')
            reason = error if isinstance(error, str) and re.fullmatch(r'[A-Z][A-Z0-9_]{2,79}', error) else f'HTTP_{code}'
            raise PackageInstallError(reason)
        return result


def _hash(value: object) -> bool:
    return isinstance(value, str) and HASH.fullmatch(value) is not None


def _release(api: Gateway) -> tuple[str, str]:
    release = api.request('GET', '/api/release')
    identity, bundle = release.get('release_id'), release.get('bundle_fingerprint')
    if not (isinstance(identity, str) and re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+:[a-f0-9]{40}', identity)
            and isinstance(bundle, str) and _hash(bundle)):
        raise PackageInstallError('SEALED_RELEASE_REQUIRED')
    return identity, bundle


def _confirm_applied(state: dict, *, revision: str, catalog: str, instance: dict) -> None:
    projections = [entry for entry in state['strategies'] if entry.get('instance_id') == instance['instance_id']]
    if not (state.get('applied') is True and state.get('revision') == state.get('applied_revision') == revision
            and state['package_catalog'].get('fingerprint') == catalog and len(projections) == 1):
        raise PackageInstallError('APPLY_READBACK_MISMATCH')
    row = projections[0]
    if not (row.get('saved_mode') == row.get('applied_mode') == 'shadow'
            and row.get('strategy_type') == instance['strategy_type']
            and row.get('package_fingerprint') == instance['package_fingerprint']
            and row.get('parameters_fingerprint') == instance['instance_fingerprint']):
        raise PackageInstallError('APPLY_INSTANCE_MISMATCH')
    if not all(state['workers'][worker].get('applied') is True
               and state['workers'][worker].get('revision') == revision for worker in WORKERS):
        raise PackageInstallError('APPLY_WORKER_ACK_MISMATCH')


def add_shadow(api: Gateway, *, strategy_type: str, instance_id: str, expected_pin: str,
               confirm: Callable[[dict], bool] | None = None) -> dict:
    if not (re.fullmatch(r'[a-z][a-z0-9_]{1,79}', strategy_type) and _hash(expected_pin)
            and re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{1,63}', instance_id)):
        raise PackageInstallError('INVALID_PACKAGE_SELECTION')
    release, bundle = _release(api)
    state = api.request('GET', '/api/strategies')
    catalog, revision = state['package_catalog'], state['revision']
    if catalog.get('state') != 'SEALED_VERIFIED_PINS' or not _hash(catalog.get('fingerprint')) or not _hash(revision):
        raise PackageInstallError('SEALED_CATALOG_REQUIRED')
    matching = [p for p in catalog['packages'] if p.get('strategy_id') == strategy_type]
    if len(matching) != 1 or matching[0].get('package_fingerprint') != expected_pin:
        raise PackageInstallError('PACKAGE_PIN_NOT_INSTALLED')
    if matching[0].get('state') not in {'REGISTERED', 'CONFIGURED'}:
        raise PackageInstallError('PACKAGE_NOT_ADDABLE')
    request = {'operation': 'package_lifecycle', 'action': 'add', 'preview': True, 'revision': revision,
               'catalog_fingerprint': catalog['fingerprint'], 'strategy_type': strategy_type,
               'package_fingerprint': expected_pin, 'instance_id': instance_id, 'instance_fingerprint': 'NEW'}
    envelope = api.request('POST', CONFIG_ROUTE, request, release_id=release)
    plan = envelope.get('result', {})
    if (envelope.get('ok') is not True or plan.get('can_apply') is not True or plan.get('blockers') != []
            or not _hash(plan.get('preview_fingerprint')) or not _hash(plan.get('proposed_revision'))
            or plan['proposed_revision'] == revision or plan.get('before_revision') != revision
            or any(plan.get(k) != request[k] for k in ('action', 'catalog_fingerprint', 'strategy_type', 'package_fingerprint'))):
        raise PackageInstallError('PACKAGE_PREVIEW_NOT_VERIFIED')
    affected = plan.get('affected_instances', [])
    if len(affected) != 1 or not _hash(affected[0].get('instance_fingerprint')) or any(
        affected[0].get(k) != v for k, v in {'instance_id': instance_id, 'strategy_type': strategy_type,
                                            'package_fingerprint': expected_pin, 'state': 'NEW', 'run_mode': 'shadow'}.items()
    ):
        raise PackageInstallError('PACKAGE_PREVIEW_SCOPE_MISMATCH')
    summary = {'release_id': release, 'bundle_fingerprint': bundle,
               **{k: plan[k] for k in ('before_revision', 'proposed_revision', 'preview_fingerprint', 'catalog_fingerprint')},
               'instance': affected[0]}
    if confirm is None:
        return {'status': 'PREVIEW_ONLY', **summary}
    if not confirm(summary):
        return {'status': 'CANCELLED', **summary}

    # After the POST, never retry a lost/ambiguous mutation. The Owner must read back.
    try:
        applied = api.request('POST', CONFIG_ROUTE, {**request, 'preview': False,
                              'preview_fingerprint': plan['preview_fingerprint']}, release_id=release)
        result = applied.get('result', {})
        if (applied.get('ok') is not True or result.get('ack_verified') is not True
                or result.get('lifecycle_result') != 'APPLIED' or result.get('revision') != plan['proposed_revision']):
            raise PackageInstallError('APPLY_RECEIPT_MISMATCH')
        if _release(api) != (release, bundle):
            raise PackageInstallError('RELEASE_CHANGED')
        _confirm_applied(api.request('GET', '/api/strategies'), revision=result['revision'],
                         catalog=catalog['fingerprint'], instance=affected[0])
    except (PackageInstallError, OSError, http.client.HTTPException, ValueError, TypeError, KeyError, AttributeError) as exc:
        reason = str(exc) if isinstance(exc, PackageInstallError) else type(exc).__name__
        raise PackageInstallError(f'APPLY_UNCONFIRMED: {reason}; read /api/strategies before any retry') from exc
    return {'status': 'APPLIED_SHADOW', **summary}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--origin', required=True)
    parser.add_argument('--username', required=True)
    parser.add_argument('--strategy', required=True)
    parser.add_argument('--instance', required=True)
    parser.add_argument('--pin', required=True, help='Exact reviewed SHA-256 of the installed package manifest')
    parser.add_argument('--apply', action='store_true', help='Prompt for confirmation of this exact preview')
    args = parser.parse_args()

    def confirm(plan: dict) -> bool:
        print(json.dumps(plan, indent=2))
        return input(f'Type {args.instance} to apply as SHADOW: ') == args.instance

    try:
        gateway = OwnerGateway(args.origin)
        with warnings.catch_warnings():
            warnings.simplefilter('error', getpass.GetPassWarning)
            gateway.login(args.username, getpass.getpass('Owner password: '))
        print(json.dumps(add_shadow(gateway, strategy_type=args.strategy, instance_id=args.instance,
                                    expected_pin=args.pin, confirm=confirm if args.apply else None), indent=2))
        return 0
    except PackageInstallError as exc:
        print(str(exc), file=sys.stderr)
    except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError, AttributeError, EOFError,
            getpass.GetPassWarning) as exc:
        print(f'PACKAGE_INSTALL_FAILED: {type(exc).__name__}', file=sys.stderr)
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
