"""Read-only latest candidate projection, 2026-11-06 23:55.

Unknown stages are intentionally not inferred from later intent states.
The caller must supply an authoritative bound account cohort.
"""
from datetime import datetime, timezone
from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3
from forex_ai.dashboard.signal_shadow import (
    read_shadow_replay_health, read_candidate_advisory_worker_health,
)

def read_bound_execution_workflow(cfg) -> dict:
    from forex_ai.mt5.client import MT5Client
    from forex_ai.mt5.contracts import canonical_fingerprint
    from forex_ai.risk.account_guard import assert_account_matches

    cohort = None
    client = MT5Client(cfg)
    try:
        if client.connect():
            account = client.account_info()
            if (isinstance(account, dict) and type(account.get('login')) is int
                    and account['login'] > 0
                    and all(isinstance(account.get(k), str) and account[k].strip()
                            for k in ('server', 'currency'))):
                assert_account_matches(account, require_binding=True)
                cohort = canonical_fingerprint({k: account[k] for k in ('login', 'server', 'currency')})
    except Exception:
        cohort = None
    finally:
        try:
            client.close()
        except Exception:
            cohort = None
    return read_execution_workflow(cfg.db_path, cohort=cohort)


STAGES = (
    ('start', 'START'), ('confirm', 'CONFIRM SIGNAL'), ('admission', 'ADMISSION'),
    ('risk', 'RISK ENGINE'), ('queue', 'QUEUE'), ('owner', 'OWNER GUARD'),
    ('ai', 'AI ADVISORY'), ('fresh', 'FRESH RISK'),
    ('broker', 'BROKER CHECK'), ('execute', 'EXECUTE'),
)


def _candidate_advisory(con, candidate_id: str, now: datetime) -> dict | None:
    """Read candidate-scoped advisory without inferring trading authority, 2026-11-11 08:30."""
    rows = con.execute('''SELECT payload_json FROM audit_events
        WHERE event_type='CANDIDATE_ADVISORY_ASSESSMENT' AND source='candidate_advisory'
        AND entity_id=? AND julianday(timestamp_utc)<=julianday(?) ORDER BY id DESC''',
        (candidate_id, now.isoformat()))
    for row in rows:
        try:
            payload = json.loads(row[0])
        except (TypeError, ValueError):
            continue
        if (not isinstance(payload, dict) or payload.get('candidate_id') != candidate_id
                or payload.get('status') not in ('PENDING', 'COMPLETED', 'UNAVAILABLE')):
            continue
        status = payload['status']
        result = {'confidence': None, 'threshold': None, 'decision': 'UNKNOWN',
                  'assessment_status': status}
        for key, max_length in (('reason', 160), ('model_name', 100)):
            value = payload.get(key)
            if isinstance(value, str) and len(value) <= max_length and not any(ord(c) < 32 for c in value):
                result[key] = value
        assessed = payload.get('assessed_at_utc')
        if isinstance(assessed, str):
            try:
                parsed = datetime.fromisoformat(assessed)
                if parsed.tzinfo is not None and parsed <= now:
                    result['assessed_at_utc'] = assessed
            except ValueError:
                pass
        if status == 'COMPLETED':
            decision = payload.get('decision')
            if isinstance(decision, str):
                result['decision'] = decision
            for key in ('confidence', 'threshold'):
                value = payload.get(key)
                if (isinstance(value, (int, float)) and not isinstance(value, bool)
                        and math.isfinite(value) and 0 <= value <= 1):
                    result[key] = value
        return result
    return None


def read_execution_workflow(db_path: Path, *, cohort: str | None,
                            now: datetime | None = None) -> dict:
    try:
        return _read_execution_workflow(db_path, cohort=cohort, now=now)
    except (sqlite3.Error, OSError):
        result = _read_execution_workflow(db_path, cohort=None, now=now)
        result['status'] = 'TELEMETRY_UNAVAILABLE'
        return result


_FILLED_STATES = frozenset({'PARTIALLY_FILLED', 'FILLED', 'PROTECTION_VERIFIED', 'RECONCILED', 'CLOSED'})


def _table_exists(con, table_name: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def _read_macro_flows_by_candidate(con, candidate_ids: list[str], cohort: str) -> dict[str, dict]:
    if not candidate_ids or not _table_exists(con, 'macro_flows_v2'):
        return {}
    placeholders = ','.join('?' for _ in candidate_ids)
    rows = con.execute(
        f'''SELECT * FROM macro_flows_v2
            WHERE candidate_id IN ({placeholders})
              AND (account_fingerprint IS NULL OR account_fingerprint = ?)
            ORDER BY updated_at_utc DESC''',
        (*candidate_ids, cohort),
    ).fetchall()
    out: dict[str, dict] = {}
    for row in rows:
        cid = str(row['candidate_id'] or '')
        if not cid or cid in out:
            continue
        proposed = None
        if row['proposed_order_json']:
            try:
                parsed = json.loads(row['proposed_order_json'])
                if isinstance(parsed, dict):
                    proposed = parsed
            except (ValueError, TypeError):
                proposed = None
        out[cid] = {
            'macro_flow_id': row['macro_flow_id'],
            'news_id': row['news_id'],
            'asset': row['asset'],
            'meteor_id': row['meteor_id'],
            'published_at_utc': row['published_at_utc'],
            'ingested_at_utc': row['ingested_at_utc'],
            'headline': row['headline'],
            'source_title': row['source_title'],
            'pass1': {
                'direction': row['pass1_direction'],
                'impact_score': row['pass1_impact_score'],
                'direction_confidence': row['pass1_direction_confidence'],
                'status': row['pass1_status'],
                'passed': bool(row['pass1_passed']),
                'reason': row['pass1_reason'],
            },
            'proposed_order': proposed,
            'candles_sha256': row['candles_sha256'],
            'snapshot_fingerprint': row['snapshot_fingerprint'],
            'pass2': {
                'verdict': row['pass2_verdict'],
                'confidence': row['pass2_confidence'],
                'status': row['pass2_status'],
                'passed': None if row['pass2_passed'] is None else bool(row['pass2_passed']),
                'reason': row['pass2_reason'],
                'threshold': 0.70,
                'authority': 'MODEL_GATE',
                'execution_effect': True,
            },
            'stage': row['stage'],
            'stage_reason': row['stage_reason'],
            'seq': int(row['seq'] or 1),
            'updated_at_utc': row['updated_at_utc'],
        }
        # Decision-time threshold is audit-backed for new Pass 2 decisions.
        # Legacy records predate this field; 0.70 was the frozen V2 default.
        threshold = 0.70 if row['pass2_status'] else None
        basis = 'LEGACY_DEFAULT' if threshold is not None else 'NOT_REVIEWED'
        for (raw,) in con.execute(
            """SELECT payload_json FROM audit_events
               WHERE event_type='MACRO_PASS2_DECISION'
               AND source='macro_fundamental_v2' AND entity_id=?
               ORDER BY id DESC LIMIT 32""",
            (row['macro_flow_id'],),
        ):
            try:
                event = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if (not isinstance(event, dict) or event.get('candidate_id') != cid
                    or event.get('snapshot_fingerprint') != row['snapshot_fingerprint']):
                continue
            if event.get('authority') == 'ADVISORY_ONLY' and event.get('execution_effect') is False:
                out[cid]['pass2']['authority'] = 'ADVISORY_ONLY'
                out[cid]['pass2']['execution_effect'] = False
            seen = event.get('min_confidence')
            if (isinstance(seen, (int, float)) and not isinstance(seen, bool)
                    and math.isfinite(seen) and 0 <= seen <= 1):
                threshold = float(seen)
                basis = 'DECISION_AUDIT'
            break
        out[cid]['pass2']['threshold'] = threshold
        out[cid]['pass2']['threshold_basis'] = basis
    return out


def _project_single_candidate(con, row, now: datetime, macro_flow: dict | None, cohort: str) -> dict:
    candidate_id = row['candidate_id']
    stages = [{'id': key, 'label': label, 'status': 'unknown'} for key, label in STAGES]
    cand = {key: row[key] for key in ('candidate_id', 'strategy_id', 'symbol', 'generated_at_utc')}
    try:
        payload = json.loads(row['payload_json'])
    except (ValueError, TypeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    cand['side'] = row['side'] if row['side'] in ('BUY', 'SELL') else None
    for key, source in (('entry', 'reference_entry'), ('sl', 'stop_loss'), ('tp', 'take_profit')):
        value = payload.get(source)
        cand[key] = (
            value
            if isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and value > 0
            else None
        )
    ai: dict[str, float | None] = {'confidence': None, 'threshold': None}
    send_observed = False
    broker_fill_confirmed = False
    stages[0]['status'] = stages[1]['status'] = 'passed'

    admission_reason: str | None = None
    risk_reasons: list[str] = []
    price_normalization: dict | None = None
    admission = con.execute(
        '''SELECT admissible, reason FROM admissibility_decisions_v1
           WHERE candidate_id=? AND julianday(decision_time_utc)<=julianday(?)
           ORDER BY julianday(decision_time_utc) DESC LIMIT 1''',
        (candidate_id, now.isoformat()),
    ).fetchone()
    if admission:
        stages[2]['status'] = 'passed' if admission[0] else 'blocked'
        if isinstance(admission[1], str) and admission[1]:
            admission_reason = admission[1]
    risk = con.execute(
        '''SELECT approved, reason_codes_json, payload_json FROM risk_decisions_v1 WHERE candidate_id=?
           AND julianday(created_at_utc)<=julianday(?)
           ORDER BY julianday(created_at_utc) DESC LIMIT 1''',
        (candidate_id, now.isoformat()),
    ).fetchone()
    if risk:
        stages[3]['status'] = 'passed' if risk[0] else 'blocked'
        try:
            risk_record = json.loads(risk[2]) if risk[2] else {}
            grid = risk_record.get('price_normalization') if isinstance(risk_record, dict) else None
            expected = ('tick_size', 'raw_stop_loss', 'normalized_stop_loss',
                        'raw_take_profit', 'normalized_take_profit')
            if isinstance(grid, dict) and grid.get('changed') is True:
                from decimal import Decimal, InvalidOperation
                cleaned = {}
                for field in expected:
                    raw_value = grid.get(field)
                    if not isinstance(raw_value, str) or len(raw_value) > 64:
                        break
                    try:
                        value = Decimal(raw_value)
                    except InvalidOperation:
                        break
                    if not value.is_finite() or value <= 0:
                        break
                    cleaned[field] = raw_value
                if len(cleaned) == len(expected):
                    price_normalization = {'changed': True, **cleaned}
        except (ValueError, TypeError):
            pass
        if not risk[0] and risk[1]:
            try:
                parsed_reasons = json.loads(risk[1])
                if isinstance(parsed_reasons, list):
                    risk_reasons = [str(r) for r in parsed_reasons if isinstance(r, str) and r]
            except (ValueError, TypeError):
                pass
    intent = con.execute(
        '''SELECT * FROM order_intents_v1 WHERE candidate_id=?
           AND julianday(created_at_utc)<=julianday(?) ORDER BY julianday(created_at_utc) DESC LIMIT 1''',
        (candidate_id, now.isoformat()),
    ).fetchone()
    if intent:
        stages[4]['status'] = 'passed'
        if str(intent['state'] or '') in _FILLED_STATES:
            try:
                filled_vol = float(intent['filled_volume'] or 0)
            except (TypeError, ValueError):
                filled_vol = 0.0
            if filled_vol > 0 or intent['broker_position_ticket'] is not None:
                broker_fill_confirmed = True
        for audit in con.execute(
            '''SELECT payload_json FROM audit_events
               WHERE ((event_type='AI_SAFETY_GATE_DECISION'
                       AND source IN ('decision_safety_gate', 'ollama_safety_gate'))
                      OR (event_type='EXECUTION_SAFETY_ADVISORY_ASSESSMENT'
                          AND source='execution_safety_advisory'))
               AND entity_id=? AND julianday(timestamp_utc)<=julianday(?) ORDER BY id''',
            (intent['intent_id'], now.isoformat()),
        ):
            try:
                ap = json.loads(audit[0])
            except (ValueError, TypeError):
                continue
            if not isinstance(ap, dict) or ap.get('candidate_id') != candidate_id:
                continue
            decision = ap.get('decision')
            if decision not in ('ALLOW', 'BLOCK', 'UNAVAILABLE', 'PENDING'):
                continue
            stages[6]['status'] = 'passed' if decision in ('ALLOW', 'BLOCK') else 'unknown'
            for key in ('confidence', 'threshold'):
                val = ap.get(key)
                ai[key] = (
                    val
                    if isinstance(val, (int, float))
                    and not isinstance(val, bool)
                    and math.isfinite(val)
                    and 0 <= val <= 1
                    else None
                )
        for audit in con.execute(
            '''SELECT payload_json FROM audit_events
               WHERE event_type='EXECUTION_STAGE_DECISION' AND source='guarded_execution'
               AND entity_id=? AND julianday(timestamp_utc)<=julianday(?) ORDER BY id''',
            (intent['intent_id'], now.isoformat()),
        ):
            try:
                sp = json.loads(audit[0])
            except (ValueError, TypeError):
                continue
            if not isinstance(sp, dict) or sp.get('candidate_id') != candidate_id:
                continue
            stage_name = sp.get('stage')
            stage_status = sp.get('status')
            if stage_name in ('owner', 'fresh') and stage_status in ('passed', 'blocked', 'unknown'):
                stages[5 if stage_name == 'owner' else 7]['status'] = stage_status
        events = con.execute(
            '''SELECT phase,outcome_class FROM execution_broker_events_v1
               WHERE intent_id=? AND julianday(timestamp_utc)<=julianday(?) ORDER BY id''',
            (intent['intent_id'], now.isoformat()),
        ).fetchall()
        for event in events:
            if event['phase'] == 'FINAL_PREFLIGHT':
                stages[8]['status'] = {'PASSED': 'passed', 'REJECTED': 'blocked'}.get(event['outcome_class'], 'unknown')
            elif event['phase'] == 'SEND':
                send_observed = True
                stages[9]['status'] = 'passed'

    advisory = _candidate_advisory(con, candidate_id, now)
    if advisory is not None:
        ai = {key: advisory[key] for key in ('confidence', 'threshold')}
        stages[6]['status'] = 'passed' if advisory['assessment_status'] == 'COMPLETED' else 'unknown'

    return {
        'candidate': cand,
        'stages': stages,
        'ai': ai,
        'send_observed': send_observed,
        'broker_fill_confirmed': broker_fill_confirmed,
        'macro_flow': macro_flow,
        'admission_reason': admission_reason,
        'risk_reasons': risk_reasons,
        'price_normalization': price_normalization,
    }


def _read_execution_workflow(db_path: Path, *, cohort: str | None,
                             now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    stages = [{'id': key, 'label': label, 'status': 'unknown'} for key, label in STAGES]
    result = {'source': 'execution_workflow_v1', 'status': 'WAITING',
              'as_of': now.isoformat(), 'candidate': None, 'stages': stages,
              'ai': {'confidence': None, 'threshold': None}, 'send_observed': False,
              'broker_fill_confirmed': False,
              'admission_reason': None, 'risk_reasons': [],
              'price_normalization': None,
              'shadow_replay': {'worker': 'UNKNOWN', 'heartbeat_utc': None, 'cursor_symbols': 0},
              'observation_worker': {'worker': 'UNKNOWN', 'heartbeat_utc': None},
              'macro_flow': None, 'macro_flows': {}, 'candidates_by_id': {},
              'confidence_history': []}
    if not cohort:
        result['status'] = 'ACCOUNT_UNAVAILABLE'
        return result
    with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + '?mode=ro', uri=True)) as con:
        con.row_factory = sqlite3.Row
        con.execute('PRAGMA query_only=ON')
        con.execute('BEGIN')
        result['shadow_replay'] = read_shadow_replay_health(con, now)
        result['observation_worker'] = read_candidate_advisory_worker_health(con, now)
        history = con.execute('''SELECT c.*
            FROM candidate_decisions c WHERE julianday(c.generated_at_utc)<=julianday(?)
            AND EXISTS (SELECT 1 FROM missed_setups_v1 m WHERE m.candidate_id=c.candidate_id
                AND json_extract(m.payload_json,'$.account_identity_fingerprint')=?)
            ORDER BY julianday(c.generated_at_utc) DESC,c.candidate_id DESC LIMIT 50''',
            (now.isoformat(), cohort)).fetchall()
        cand_ids = [str(r['candidate_id']) for r in history]
        macro_flows_by_cid = _read_macro_flows_by_candidate(con, cand_ids, cohort)
        result['macro_flows'] = macro_flows_by_cid

        for cand_row in reversed(history):
            cid = str(cand_row['candidate_id'])
            raw_side = cand_row['side']
            point = {
                'candidate_id': cid,
                'strategy_id': cand_row['strategy_id'],
                'symbol': cand_row['symbol'],
                'side': raw_side if raw_side in ('BUY', 'SELL') else None,
                'generated_at_utc': cand_row['generated_at_utc'],
                'confidence': None,
                'threshold': None,
                'decision': 'UNKNOWN',
                'assessment_status': 'NOT_ASSESSED',
            }
            macro_flow = macro_flows_by_cid.get(cid)
            if macro_flow is not None:
                point['macro'] = macro_flow
            proj = _project_single_candidate(con, cand_row, now, macro_flow, cohort)
            result['candidates_by_id'][cid] = proj

            advisory = _candidate_advisory(con, cid, now)
            if advisory is not None:
                point.update(advisory)
                # For Macro V2, Pass 2 suitability owns the primary gauge while Pass 1 stays in macro.pass1
                if macro_flow is not None and macro_flow.get('pass2', {}).get('status') == 'REVIEWED':
                    p2 = macro_flow['pass2']
                    point['confidence'] = p2.get('confidence')
                    point['threshold'] = p2.get('threshold')
                    point['decision'] = p2.get('verdict') or 'UNKNOWN'
                    point['assessment_status'] = 'COMPLETED'
                elif macro_flow is not None and macro_flow.get('pass2', {}).get('status') == 'D3_UNAVAILABLE':
                    point['confidence'] = None
                    point['threshold'] = macro_flow['pass2'].get('threshold')
                    point['decision'] = 'UNAVAILABLE'
                    point['assessment_status'] = 'UNAVAILABLE'
                result['confidence_history'].append(point)
                continue

            if macro_flow is not None:
                p2 = macro_flow.get('pass2') or {}
                p2_status = p2.get('status')
                if p2_status == 'REVIEWED':
                    point['confidence'] = p2.get('confidence')
                    point['threshold'] = p2.get('threshold')
                    point['decision'] = p2.get('verdict') or 'UNKNOWN'
                    point['assessment_status'] = 'COMPLETED'
                elif p2_status == 'D3_UNAVAILABLE':
                    point['confidence'] = None
                    point['threshold'] = p2.get('threshold')
                    point['decision'] = 'UNAVAILABLE'
                    point['assessment_status'] = 'UNAVAILABLE'
                elif p2_status in ('ID_MISMATCH', 'INVALID_SCORE'):
                    point['confidence'] = None
                    point['threshold'] = p2.get('threshold')
                    point['decision'] = p2.get('reason') or p2_status
                    point['assessment_status'] = 'UNAVAILABLE'
                else:
                    point['threshold'] = p2.get('threshold')
                    point['assessment_status'] = 'PENDING'
                result['confidence_history'].append(point)
                continue

            audits = con.execute('''SELECT a.payload_json FROM audit_events a
                JOIN order_intents_v1 i ON i.intent_id=a.entity_id
                WHERE i.candidate_id=?
                AND ((a.event_type='AI_SAFETY_GATE_DECISION'
                       AND a.source IN ('decision_safety_gate', 'ollama_safety_gate'))
                    OR (a.event_type='EXECUTION_SAFETY_ADVISORY_ASSESSMENT'
                       AND a.source='execution_safety_advisory'))
                AND julianday(a.timestamp_utc)<=julianday(?)
                ORDER BY a.id DESC''', (cid, now.isoformat()))
            for audit in audits:
                try:
                    payload = json.loads(audit[0])
                except (ValueError, TypeError):
                    continue
                if (not isinstance(payload, dict) or payload.get('candidate_id') != cid
                        or payload.get('decision') not in ('ALLOW', 'BLOCK', 'UNAVAILABLE')):
                    continue
                point['decision'] = payload['decision']
                point['assessment_status'] = ('UNAVAILABLE' if payload['decision'] == 'UNAVAILABLE'
                                              else 'COMPLETED')
                if payload['decision'] != 'UNAVAILABLE':
                    for key in ('confidence', 'threshold'):
                        value = payload.get(key)
                        if (isinstance(value, (int, float)) and not isinstance(value, bool)
                                and math.isfinite(value) and 0 <= value <= 1):
                            point[key] = value
                break
            result['confidence_history'].append(point)
        # Shadow metadata supplies account provenance only, never execution success.
        if not history:
            return result
        latest_row = history[0]
        latest_cid = str(latest_row['candidate_id'])
        latest_proj = result['candidates_by_id'][latest_cid]
        result['status'] = 'REPLAY'
        result['candidate'] = latest_proj['candidate']
        result['stages'] = latest_proj['stages']
        result['ai'] = latest_proj['ai']
        result['send_observed'] = latest_proj['send_observed']
        result['broker_fill_confirmed'] = latest_proj['broker_fill_confirmed']
        result['admission_reason'] = latest_proj['admission_reason']
        result['risk_reasons'] = latest_proj['risk_reasons']
        result['price_normalization'] = latest_proj['price_normalization']
        result['macro_flow'] = latest_proj['macro_flow']
    return result
