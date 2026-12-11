import uuid
from datetime import UTC, datetime

import pytest

from forex_ai.dashboard.control import ControlDenied
from forex_ai.dashboard.visual_history import read_visual_history, record_visual_receipt
from forex_ai.journal.db import initialize, log_audit_event


def test_receipt_uses_server_evidence_and_persists_with_idempotency(tmp_path):
    db=tmp_path/"fixture.db";initialize(db)
    now=datetime.now(UTC).isoformat()
    audit=log_audit_event(db,event_type="STRATEGY_CONDITION_REVIEW",source="fixture",symbol="XAUUSDm",
        payload={"status":"REVIEWED","side":"BUY","passed":3,"choice":"BULLISH","confidence":.6,"completed_at":now})
    payload={"view_id":str(uuid.uuid4()),"event":{"id":str(audit),"label":"FORGED","confidence":1},"stage":"displayed"}
    first=record_visual_receipt(payload,db)
    duplicate=record_visual_receipt(payload,db)
    assert first["receipt_id"]==duplicate["receipt_id"] and duplicate["duplicate"]
    row=read_visual_history(db)["events"][0]
    assert row["label"]=="3/5 BUY" and row["confidence"]==.6
    assert row["displayed_at"] and row["evidence_kind"]=="BROWSER_DISPLAY_REPORT"
    payload["stage"]="evicted"
    record_visual_receipt(payload,db)
    row=read_visual_history(db)["events"][0]
    assert row["stage"]=="evicted" and row["displayed_at"]

def test_macro_meteor_receipt_resolves_only_approved_server_event(tmp_path):
    db = tmp_path / 'journal.db'
    initialize(db)
    now = datetime.now(UTC).isoformat()
    news = 'wb-20261204T120000-abcdef'
    meteor = f'macro:{news}:btc'
    flow = f'{news}:BTCUSD'
    payload = {'view_id': str(uuid.uuid4()), 'event': {'id': meteor, 'label': 'FORGED'}, 'stage': 'displayed'}
    with pytest.raises(ControlDenied, match='EVIDENCE_MISSING'):
        record_visual_receipt(payload, db)
    log_audit_event(db, event_type='MACRO_PASS1_APPROVED', source='fx_news', symbol='BTCUSD',
                    entity_id=flow, payload={'news_id': news, 'asset': 'BTCUSD', 'meteor_id': meteor,
                    'macro_flow_id': flow, 'published_at_utc': now, 'direction': 'SELL', 'passed': True,
                    'direction_confidence': 0.91, 'impact_score': 0.85})
    record_visual_receipt(payload, db)
    assert record_visual_receipt(payload, db)['duplicate']
    item, = read_visual_history(db)['events']
    assert (item['id'], item['label'], item['confidence']) == (meteor, 'MACRO #1 SELL', 0.91)


def test_receipt_without_a_real_source_event_cannot_enter_history(tmp_path):
    db=tmp_path/"fixture.db";initialize(db)
    with pytest.raises(ControlDenied,match="MISSING"):
        record_visual_receipt({"view_id":str(uuid.uuid4()),"event":{"id":"999"},"stage":"displayed"},db)
    assert read_visual_history(db)["events"]==[]
