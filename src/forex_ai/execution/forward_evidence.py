"""Summarize a reviewed offline export. Session and package labels require independent review."""
import json
import re
from decimal import Context, Decimal, localcontext
from hashlib import sha256

from forex_ai.execution.offline_receipt import verify_execution_chain

SESSIONS = ('ASIA', 'EUROPE', 'US')
MAX_EXPORT_BYTES = 16 * 1024 * 1024


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('DUPLICATE_FIELD')
    return result


def summarize_forward(raw: bytes, *, expected_digest: str, expected_sha: str, expected_account: str,
                      expected_pin: str, not_before, as_of) -> dict:
    """Count verified single-entry/exit bot chains once. Never merge currencies or infer permission."""
    if len(raw) > MAX_EXPORT_BYTES or sha256(raw).hexdigest() != expected_digest:
        raise ValueError('EXPORT_SIZE_OR_DIGEST')
    if (not re.fullmatch('[0-9a-f]{64}', expected_pin) or not re.fullmatch('[0-9a-f]{64}', expected_account)
            or not re.fullmatch('[0-9a-f]{40}', expected_sha) or not_before.utcoffset() is None
            or as_of.utcoffset() is None or not_before >= as_of):
        raise ValueError('INVALID_SCOPE')
    rows = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(rows, list) or len(rows) > 10000:
        raise ValueError('INVALID_EXPORT')
    sessions = {name: {'accepted': 0, 'status': 'NO_SAMPLE', 'net_by_currency': {}, 'verdicts': {}} for name in SESSIONS}
    seen = set()
    for row in rows:
        if (not isinstance(row, dict) or row.get('pin') != expected_pin or row.get('session') not in SESSIONS
                or not isinstance(row.get('chain'), dict)):
            raise ValueError('INVALID_SCOPE')
        chain = row['chain']
        verdict = verify_execution_chain(chain, expected_sha=expected_sha, expected_account=expected_account,
                                         not_before=not_before, as_of=as_of)
        block = sessions[row['session']]
        counts = block['verdicts']
        counts[verdict] = counts.get(verdict, 0) + 1
        if verdict not in ('COHERENT_OFFLINE_ONLY', 'COHERENT_EXCESS_FILL_RISK'):
            continue
        keys = {('candidate', chain['request']['candidate']), ('intent', chain['request']['intent']),
                ('position', chain['entry']['position']), ('deal', chain['entry']['deal']), ('deal', chain['exit']['deal'])}
        if seen.intersection(keys):
            raise ValueError('DUPLICATE_EXECUTION')
        seen.update(keys)
        if verdict == 'COHERENT_EXCESS_FILL_RISK':
            continue
        block['accepted'] += 1
        block['status'] = 'OFFLINE_ONLY'
        currency = chain['reconcile']['currency']
        net = block['net_by_currency']
        with localcontext(Context(prec=36)):
            net[currency] = str(Decimal(net.get(currency, '0')) + Decimal(chain['reconcile']['net_after_costs']))
    return {'sessions': sessions, 'activation_allowed': False, 'field_verified': False,
            'input_sha256': expected_digest, 'revision': expected_sha, 'pin': expected_pin}
