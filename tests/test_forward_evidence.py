import json
from copy import deepcopy
from hashlib import sha256

import pytest

from forex_ai.execution.forward_evidence import summarize_forward
from tests.test_offline_execution_receipt import ACCOUNT, NOW, SHA, case


def packet():
    return {'session': 'ASIA', 'pin': 'c'*64, 'chain': case()}


def summarize(rows):
    raw = json.dumps(rows).encode()
    return summarize_forward(raw, expected_digest=sha256(raw).hexdigest(), expected_sha=SHA,
                             expected_account=ACCOUNT, expected_pin='c'*64, not_before=NOW, as_of=NOW.replace(hour=7))


def test_no_empty_session_counts_as_success_and_no_raw_id_leaks():
    report = summarize([packet()])
    assert report['sessions']['ASIA']['net_by_currency'] == {'USD': '2.50'}
    assert report['sessions']['EUROPE']['status'] == 'NO_SAMPLE'
    assert report['sessions']['US']['net_by_currency'] == {}
    assert report['activation_allowed'] is False and report['field_verified'] is False
    assert ACCOUNT not in json.dumps(report)


def test_manual_and_risk_excess_separate_from_clean_samples():
    manual = packet()
    manual['chain']['exit']['actor'] = 'MANUAL'
    assert summarize([manual])['sessions']['ASIA']['accepted'] == 0
    excess = packet()
    excess['chain']['fill_risk'].update(actual_loss='13',reason='ACTUAL_FILL_RISK_EXCEEDS_APPROVAL')
    report = summarize([excess])['sessions']['ASIA']
    assert report['accepted'] == 0 and report['verdicts']['COHERENT_EXCESS_FILL_RISK'] == 1


def test_duplicate_sample_across_sessions_and_invalid_pin_are_rejected():
    row = packet()
    other = deepcopy(row)
    other['session'] = 'US'
    with pytest.raises(ValueError, match='DUPLICATE'):
        summarize([row,other])
    with pytest.raises(ValueError, match='SCOPE'):
        summarize([{**row, 'pin':'d'*64}])
    with pytest.raises(ValueError, match='DIGEST'):
        summarize_forward(b'[]',expected_digest='a'*64,expected_sha=SHA,expected_account=ACCOUNT,
                          expected_pin='c'*64,not_before=NOW,as_of=NOW.replace(hour=7))
