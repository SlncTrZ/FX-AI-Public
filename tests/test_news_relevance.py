"""News -> D3 relevance -> read-only terminal; no fake scores or execution."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from forex_ai.dashboard import server
from forex_ai.journal.db import initialize, session
from forex_ai.market.news_relevance import (
    EVENT, POLICY, ingest_news, validate_story, _score,
)

NOW = datetime.now(timezone.utc).replace(microsecond=0)
TRUST = {"example.org"}


def article(**kw):
    return {
        "source": "Trusted Test Feed",
        "headline": "Central bank policy decision affects safe haven demand",
        "summary": "Policy statement and rate decision published by the bank.",
        "url": "https://example.org/news/123",
        "published_at": (NOW - timedelta(minutes=3)).isoformat(),
        **kw,
    }


class D3:
    fingerprint = "model-news-test"

    def __init__(self, xau=(.2, .0, .8), btc=(.5, .5, .0)):
        self.calls = 0
        self.scores = (xau, btc)

    def decide_questions(self, *, state, questions):
        self.calls += 1
        evidence = json.loads(state)
        assert "scope" in evidence and evidence["scope"] == ["XAUUSD", "BTCUSD"]
        assert "headline" in evidence and "url" not in evidence
        assert list(questions) == ["xau", "btc"]
        assert all(q["type"] == "score" for q in questions.values())
        def score(p):
            return {"type":"score", "score":p[1]+2*p[2], "confidence":.8,
                    "probabilities":{str(i):v for i,v in enumerate(p)}}
        return {"answers":{"xau":score(self.scores[0]),"btc":score(self.scores[1])}}


def test_separate_d3_scores_and_audit_idempotency(tmp_path, monkeypatch):
    db=tmp_path/"news.db"
    initialize(db)
    monkeypatch.setattr(server, "load_runtime_config", lambda: SimpleNamespace(db_path=db))
    client=D3(xau=(.0,.4,.6),btc=(.4,.6,.0))
    first=ingest_news(db,payload=article(),provider=client,
                      trusted_domains=TRUST,now_utc=NOW)
    second=ingest_news(db,payload=article(),provider=client,
                       trusted_domains=TRUST,now_utc=NOW+timedelta(seconds=5))
    assert first==second and client.calls==1
    assert first["status"]=="REVIEWED"
    assert first["relevance"]=={"xau":.8,"btc":.3}
    assert first["diagnostic_only"] and "token" not in str(first).lower()
    with session(db) as con:
        assert con.execute("SELECT COUNT(*) FROM audit_events WHERE event_type=?",(EVENT,)).fetchone()[0]==1
    ui=server.read_news_terminal()
    assert ui["thresholds"]=={"dismiss":.4,"meteor":.7}
    assert ui["source"]=="forex_ai_news_relevance_audit"
    assert len(ui["news"])==1
    assert ui["news"][0]["relevance"]=={"xau":.8,"btc":.3}
    assert "summary" not in str(ui) and "url" not in str(ui)


def test_d3_unavailable_remains_unscored_and_does_not_cross_threshold(tmp_path, monkeypatch):
    db=tmp_path/"news.db"
    initialize(db)
    monkeypatch.setattr(server, "load_runtime_config",lambda:SimpleNamespace(db_path=db))
    result=ingest_news(db,payload=article(),provider=None,trusted_domains=TRUST,now_utc=NOW)
    assert result["status"]=="D3_UNAVAILABLE"
    assert result["relevance"]=={"xau":None,"btc":None}
    assert server.read_news_terminal()["news"][0]["status"]=="D3_UNAVAILABLE"


def test_source_allowlist_date_and_text_validation():
    checks=[
        (article(url="http://example.org/123"), TRUST),
        (article(url="https://evil.example.org/123"), TRUST),
        (article(url="https://example.org.evil.test/123"), TRUST),
        (article(url="https://user:pass@example.org/123"), TRUST),
        (article(), set()),
        (article(published_at=(NOW-timedelta(days=4)).isoformat()),TRUST),
        (article(published_at=(NOW+timedelta(hours=1)).isoformat()),TRUST),
        (article(headline=" "),TRUST),
        (article(headline="x"*221),TRUST),
    ]
    for payload, allowed in checks:
        with pytest.raises(ValueError):
            validate_story(payload,trusted_domains=allowed,now_utc=NOW)


def test_scores_must_be_finite_consistent_probability_distributions():
    assert _score({"type":"score","score":1.4,"confidence":.75,
                   "probabilities":{"0":.1,"1":.4,"2":.5}})==.7
    bad=[
        {"type":"score","score":1.4,"confidence":.75,
         "probabilities":{"0":.1,"1":.4,"2":.9}},
        {"type":"score","score":1.0,"confidence":.75,
         "probabilities":{"0":0,"1":0,"2":1}},
        {"type":"score","score":float("nan"),"confidence":.75,
         "probabilities":{"0":.1,"1":.4,"2":.5}},
        {"type":"score","score":1,"confidence":True,
         "probabilities":{"0":.1,"1":.4,"2":.5}},
        {"type":"choice","score":1.4,"confidence":.75,
         "probabilities":{"0":.1,"1":.4,"2":.5}},
    ]
    for item in bad:
        with pytest.raises(ValueError):
            _score(item)


def test_invalid_or_tampered_audit_not_exported(tmp_path, monkeypatch):
    db=tmp_path/"news.db"
    initialize(db)
    monkeypatch.setattr(server,"load_runtime_config",lambda:SimpleNamespace(db_path=db))
    ingest_news(db,payload=article(),provider=D3(),trusted_domains=TRUST,now_utc=NOW)
    with session(db) as con:
        row=con.execute("SELECT payload_json FROM audit_events WHERE event_type=?",(EVENT,)).fetchone()
        obj=json.loads(row[0]);obj["relevance"]["xau"]=1.25
        con.execute("UPDATE audit_events SET payload_json=? WHERE event_type=?",(json.dumps(obj),EVENT))
    assert server.read_news_terminal()["news"]==[]


def test_old_reviews_are_not_presented_as_live_terminal_news(tmp_path, monkeypatch):
    db=tmp_path/"news.db"
    initialize(db)
    monkeypatch.setattr(server,"load_runtime_config",lambda:SimpleNamespace(db_path=db))
    then=NOW-timedelta(days=4)
    with session(db) as con:
        con.execute("INSERT INTO audit_events(timestamp_utc,epoch_ms,event_type,source,payload_json) VALUES(?,?,?,?,?)",
                    (then.isoformat(),int(then.timestamp()*1000),EVENT,"news",json.dumps({
                        "policy_version":POLICY, "fingerprint":"a"*64,"status":"REVIEWED",
                        "headline":"old", "source":"test", "published_at":then.isoformat(),
                        "reviewed_at":then.isoformat(), "relevance":{"xau":.99,"btc":.99},
                        "diagnostic_only":True
                    })))
    assert server.read_news_terminal()["news"]==[]


def test_retry_after_cooldown_and_prevent_rapid_duplicate_calls(tmp_path):
    db=tmp_path/"news.db"
    initialize(db)
    client=D3()
    # Bad response leaves the item unscored, retry only after cooldown.
    original=client.decide_questions
    client.decide_questions=lambda **kw: {"answers":{}}
    a=ingest_news(db,payload=article(),provider=client,trusted_domains=TRUST,now_utc=NOW)
    assert a["status"]=="D3_UNAVAILABLE"
    client.decide_questions=original
    b=ingest_news(db,payload=article(),provider=client,trusted_domains=TRUST,
                  now_utc=NOW+timedelta(minutes=3))
    assert b==a and client.calls==0
    c=ingest_news(db,payload=article(),provider=client,trusted_domains=TRUST,
                  now_utc=NOW+timedelta(minutes=16))
    assert c["status"]=="REVIEWED" and client.calls==1
