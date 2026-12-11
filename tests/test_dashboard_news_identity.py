from datetime import UTC, datetime
from types import SimpleNamespace

from forex_ai.dashboard import server
from forex_ai.journal.db import initialize
from forex_ai.market.news_relevance import EVENT

NOW = datetime.now(UTC)

def test_terminal_v2_uses_story_id_across_ingest_and_review(tmp_path, monkeypatch):
    from forex_ai.journal.db import log_audit_event

    db = tmp_path / 'news.db'
    initialize(db)
    monkeypatch.setattr(server, 'load_runtime_config', lambda: SimpleNamespace(db_path=db))
    for news_id, status, fp in [('one', 'INGESTED', 'a'), ('one', 'REVIEWED', 'b'), ('two', 'REVIEWED', 'b')]:
        scores = dict.fromkeys(('xau', 'btc'), 0.5 if status == 'REVIEWED' else None)
        log_audit_event(db, event_type=EVENT, source='fixture', symbol='MACRO', payload={
            'news_id': news_id, 'fingerprint': fp * 64, 'status': status, 'source': 'fx_news',
            'policy_version': 'news-relevance-v2', 'diagnostic_only': True, 'headline': 'Test',
            'published_at': NOW.isoformat(), 'reviewed_at': NOW.isoformat(), 'relevance': scores,
        })
    assert sorted((x['news_id'], x['status']) for x in server.read_news_terminal()['news']) == [
        ('one', 'REVIEWED'), ('two', 'REVIEWED'),
    ]
