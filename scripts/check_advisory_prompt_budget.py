#!/usr/bin/env python3
"""Replay condition prompts on the same model; never opens MT5 or writes a source journal.

Wing: code | Topic: market_conditions | Updated: 2026-12-03 23:09
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from forex_ai.advisory.decision_provider import UniversalDecisionProvider
from forex_ai.journal.db import initialize
from forex_ai.market.decision_market_evidence import (
    D3_EVENT,
    EVENT,
    SUPPORTED_SCHEMA_VERSIONS,
)
from forex_ai.market.strategy_conditions import SNAPSHOT_EVENT, review_conditions

MAX_CASES = 100
MAX_CORPUS_BYTES = 16 * 1024 * 1024
MAX_REPEAT_BASELINE = 3
TOKEN_CAP = 4000


def encode(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def verified_market(packet: dict, key: str, symbol: str) -> bool:
    return (packet.get('fingerprint') == key and packet.get('symbol') == symbol
            and packet.get('diagnostic_only') is True and packet.get('schema_version') in SUPPORTED_SCHEMA_VERSIONS
            and hashlib.sha256(encode({k: v for k, v in packet.items() if k != 'fingerprint'})).hexdigest() == key)


def freeze(source: Path, count: int) -> dict:
    """Read a bounded transaction snapshot; do not query account, broker or configuration tables."""
    with closing(sqlite3.connect(source.resolve(strict=True).as_uri() + '?mode=ro', uri=True, timeout=3)) as con:
        con.execute('PRAGMA query_only = ON')
        con.execute('BEGIN')
        rows = con.execute('''SELECT payload_json FROM audit_events
            WHERE event_type=? ORDER BY id DESC LIMIT ?''', (SNAPSHOT_EVENT, min(count * 20, 1000))).fetchall()
        cases, seen = [], set()
        for (payload,) in rows:
            try:
                snap = json.loads(payload)
                symbol, ref = snap['symbol'], snap.get('market_evidence_ref')
            except (TypeError, ValueError, KeyError, AttributeError):
                continue
            if not isinstance(ref, str) or len(ref) != 64 or ref in seen:
                continue
            raw = con.execute('''SELECT payload_json FROM audit_events
                WHERE event_type IN (?, ?) AND entity_id=? ORDER BY id DESC LIMIT 1''', (EVENT, D3_EVENT, ref)).fetchone()
            if raw is None:
                continue
            try:
                market = json.loads(raw[0])
                if not verified_market(market, ref, symbol):
                    continue
                fresh = sum(frame.get('status') == 'FRESH' and len(frame['bars']) == 20
                            for frame in market['timeframes'].values())
            except (TypeError, ValueError, KeyError, AttributeError):
                continue
            if fresh != 3:
                continue
            for evidence in snap['rows']:
                if not evidence.get('eligible_for_d3') or len(evidence.get('checks', [])) != 5:
                    continue
                public = {k: evidence[k] for k in ('strategy_id', 'side', 'timeframe', 'match_ratio',
                           'checks', 'evidence_fingerprint', 'eligible_for_d3')}
                cases.append({'as_of': snap['observed_at'], 'evidence': {**public, 'symbol': symbol}, 'market': market})
                seen.add(ref)
                break
            if len(cases) == count:
                break
    if len(cases) != count:
        raise ValueError('INSUFFICIENT_VERIFIED_DISTINCT_SNAPSHOTS')
    return {'schema': 'condition-budget-corpus-v1', 'cases': cases}


def review(db: Path, case: dict, provider: UniversalDecisionProvider, *, compact: bool) -> dict:
    """One measured review of a frozen case; identical inputs reuse the same audit db."""
    return review_conditions(db, evidence=case['evidence'], provider=provider,
        now_utc=datetime.fromisoformat(case['as_of']), context={'market_evidence': case['market']},
        compact_bars=compact)


def run(corpus: dict, provider: UniversalDecisionProvider, *, max_cases: int, pilot: bool = False,
        repeat_baseline: int = 1) -> dict:
    if type(repeat_baseline) is not int or not 1 <= repeat_baseline <= MAX_REPEAT_BASELINE:
        raise ValueError('REPEAT_BASELINE_OUT_OF_BOUNDS')
    cases = corpus.get('cases')
    if corpus.get('schema') != 'condition-budget-corpus-v1' or not isinstance(cases, list) or not 1 <= len(cases) <= max_cases:
        raise ValueError('CORPUS_INVALID_OR_OUT_OF_BOUNDS')
    seen = set()
    for case in cases:
        market, evidence = case['market'], case['evidence']
        key = market['fingerprint']
        if (key in seen or not verified_market(market, key, evidence['symbol']) or not evidence.get('eligible_for_d3')
                or len(evidence.get('checks', [])) != 5
                or set(market['timeframes']) != {'M5', 'M15', 'H1'}
                or any(f.get('status') != 'FRESH' or len(f['bars']) != 20 for f in market['timeframes'].values())):
            raise ValueError('CORPUS_CASE_NOT_VERIFIED')
        as_of = datetime.fromisoformat(case['as_of'])
        if as_of.tzinfo is None or any(datetime.fromisoformat(bar['closed_utc']) > as_of
                for f in market['timeframes'].values() for bar in f['bars']):
            raise ValueError('CORPUS_TIME_INVALID')
        seen.add(key)

    receipt = []
    keep = ('input_fingerprint', 'evaluation_policy', 'status', 'error_code', 'choice', 'confidence',
            'choice_probability', 'confirmed', 'input_tokens', 'output_tokens', 'cost_usd', 'usage_source',
            'used_model', 'latency_ms')
    with tempfile.TemporaryDirectory(prefix='fxai-condition-budget-') as temp:
        root = Path(temp)
        dbs: dict[str, Path] = {}

        def audit_db(tag: str) -> Path:
            # Distinct db per encoding/repeat: the audit cache must never mask a fresh model sample.
            if tag not in dbs:
                dbs[tag] = root / f'{tag}.sqlite'
                initialize(dbs[tag])
            return dbs[tag]

        def sample(tag: str, case: dict, *, compact: bool) -> dict:
            result = review(audit_db(tag), case, provider, compact=compact)
            return {key: result.get(key) for key in keep}

        def measured(result: dict) -> bool:
            return (result['status'] == 'REVIEWED' and result['used_model'] == provider.model
                    and result['usage_source'] == 'PROVIDER_REPORTED' and type(result['input_tokens']) is int)

        for index, case in enumerate(cases[:1] if pilot else cases):
            item = {'source_fingerprint': case['market']['fingerprint']}
            symbol = case.get('symbol')
            if symbol is None and isinstance(case.get('evidence'), dict):
                symbol = case['evidence'].get('symbol')
            if symbol is not None:
                item['symbol'] = symbol
            if case.get('as_of') is not None:
                item['as_of'] = case['as_of']
            # Counterbalance request order; independent prompt hashes prevent local cache reuse.
            for variant in (('baseline', 'compact') if index % 2 == 0 else ('compact', 'baseline')):
                if variant == 'compact':
                    item['compact'] = sample('compact', case, compact=True)
                    continue
                samples = [sample(f'baseline-repeat-{repeat}', case, compact=False) for repeat in range(repeat_baseline)]
                item['baseline_samples'] = samples
                item['baseline'] = samples[0]
                # Stability of the reference itself: identical choice/confirmation on identical input.
                item['baseline_repeat_consistent'] = len({(s['choice'], s['confirmed']) for s in samples}) == 1
            receipt.append(item)
            # No further provider spend until both encodings return a measured input count.
            if not all(measured(r) for r in (*item['baseline_samples'], item['compact'])):
                break
    valid = len(receipt) == len(cases) and all(measured(r) for item in receipt
                for r in (*item['baseline_samples'], item['compact']))
    baseline = [case['baseline']['input_tokens'] for case in receipt if case['baseline']['input_tokens'] is not None]
    compact = [case['compact']['input_tokens'] for case in receipt if case['compact']['input_tokens'] is not None]
    reviewed = [(case['baseline'], case['compact']) for case in receipt
                if case['baseline']['status'] == case['compact']['status'] == 'REVIEWED']
    choice_agreement = sum(b['choice'] == c['choice'] for b, c in reviewed)
    confirmation_agreement = sum(b['confirmed'] == c['confirmed'] for b, c in reviewed)
    agreement = sum((b['choice'], b['confirmed']) == (c['choice'], c['confirmed']) for b, c in reviewed)
    repeat_consistent = len(receipt) == len(cases) and all(case['baseline_repeat_consistent'] for case in receipt)
    budget = valid and max(compact) <= TOKEN_CAP
    verdict = ('INCONCLUSIVE' if not valid or not repeat_consistent else
               'FAIL' if not budget or sum(compact) >= sum(baseline) or choice_agreement != len(cases)
               or confirmation_agreement != len(cases) else 'PASS')
    return {'verdict': verdict, 'model': provider.model, 'protocol': provider.protocol, 'provider_fingerprint': provider.fingerprint,
            'checked_at': datetime.now(UTC).isoformat(), 'corpus_sha256': hashlib.sha256(encode(corpus)).hexdigest(),
            'sample_count': len(cases), 'completed_pairs': len(receipt),
            'repeat_baseline': repeat_baseline, 'baseline_repeat_consistent': repeat_consistent,
            'requests': (1 + repeat_baseline) * len(receipt),
            'token_cap': TOKEN_CAP,
            'max_baseline_input_tokens': max(baseline, default=None), 'max_compact_input_tokens': max(compact, default=None),
            'choice_agreement_count': choice_agreement, 'confirmation_agreement_count': confirmation_agreement,
            'choice_and_confirmation_agreement_count': agreement, 'results': receipt}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    export = sub.add_parser('freeze')
    export.add_argument('--journal', type=Path, required=True)
    export.add_argument('--cases', type=int, required=True)
    export.add_argument('--output', type=Path, required=True)
    replay = sub.add_parser('run')
    replay.add_argument('--corpus', type=Path, required=True)
    replay.add_argument('--output', type=Path, required=True)
    replay.add_argument('--expected-model', required=True)
    replay.add_argument('--max-cases', type=int, required=True)
    replay.add_argument('--pilot', action='store_true', help='Run just the first pair to validate provider usage telemetry')
    replay.add_argument('--repeat-baseline', type=int, default=1,
                        help=f'Reference samples per case on identical input (1-{MAX_REPEAT_BASELINE}); >1 checks stability')
    replay.add_argument('--timeout', type=float, default=12.0, help='Maximum per transport attempt in seconds (1–30)')
    args = parser.parse_args()
    try:
        if args.action == 'freeze':
            if not 1 <= args.cases <= MAX_CASES:
                raise ValueError('INVALID_CASE_LIMIT')
            result = freeze(args.journal, args.cases)
            exit_code = 0
        else:
            if not (1 <= args.max_cases <= MAX_CASES and 1 <= args.timeout <= 30
                    and 1 <= args.repeat_baseline <= MAX_REPEAT_BASELINE
                    and args.corpus.stat().st_size <= MAX_CORPUS_BYTES):
                raise ValueError('INVALID_CASE_LIMIT_OR_CORPUS_SIZE')
            if args.output.exists():
                raise FileExistsError('OUTPUT_MUST_NOT_EXIST')
            configured = UniversalDecisionProvider.from_environment()
            if configured.model != args.expected_model or configured.protocol != 'decision_v1':
                raise ValueError('EXPECTED_PROVIDER_IDENTITY_MISMATCH')
            # Reuse the configured primary; no fallback, alternate model, retries, or shared cache.
            configured.fallback_providers = ()
            configured.timeout_seconds = min(configured.timeout_seconds, args.timeout)
            result = run(json.loads(args.corpus.read_bytes()), configured, max_cases=args.max_cases,
                         pilot=args.pilot, repeat_baseline=args.repeat_baseline)
            exit_code = {'PASS': 0, 'FAIL': 1, 'INCONCLUSIVE': 2}[result['verdict']]
        output = encode(result) + b'\n'
        if len(output) > MAX_CORPUS_BYTES:
            raise ValueError('OUTPUT_LIMIT_EXCEEDED')
        with args.output.open('xb') as handle:
            handle.write(output)
        print(json.dumps({'status': result.get('verdict', 'FROZEN'), 'exit_code': exit_code}))
        return exit_code
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, RuntimeError) as exc:
        # Exception messages may contain connection details or data. Report only the class.
        print(json.dumps({'status': 'ERROR', 'error_type': type(exc).__name__}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
