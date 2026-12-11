"""End-to-end HTTP contract for the authenticated news webhook.

Real loopback Owner gateway (TLS replaced by plain loopback, as in
``test_owner_gateway.py``) proxying to the real dashboard handler over
loopback TCP, backed by a temporary journal DB. No external network,
model or MT5 call is exercised.

Wing: macro | Topic: news_ingest_http_tests | Updated: 2026-12-04 09:03
"""
from __future__ import annotations

import http.client
import json
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from forex_ai.dashboard import server as dashboard
from forex_ai.journal.db import initialize
from forex_ai.runtime.local_transport import ThreadingLoopbackServer
from scripts import lan_gateway as auth
from scripts import owner_gateway as owner

KEY = "fixture-news-ingest-key"
PUBLIC_ORIGIN = "https://fx.selence.online"
PUBLIC_HOST = "fx.selence.online"
LIMIT = 250 * 1024
NOW = datetime.now(UTC) - timedelta(minutes=5)


def _payload(**overrides):
    base = {
        "source_id": "fx_news",
        "external_id": "tg-http-1",
        "published_at_utc": NOW.isoformat(),
        "title": "Gold jumps on safe-haven demand",
        "text": "Gold rose sharply as investors sought safety.",
    }
    base.update(overrides)
    return base


@pytest.fixture()
def stack(tmp_path, monkeypatch):
    """Gateway -> dashboard over loopback with an isolated initialized DB."""
    with auth.STATE_LOCK:
        auth.SESSIONS.clear(); auth.LOGIN_FORMS.clear(); auth.ATTEMPTS.clear()
    with owner.OWNER_LOCK:
        owner.OWNER_SESSIONS.clear()
    monkeypatch.setenv("NEWS_INGEST_API_KEY", KEY)
    monkeypatch.delenv("FOREX_AI_TRUSTED_CLOUDFLARE_TUNNEL", raising=False)
    # Deterministic dashboard bearer: no host token file is consulted by accident.
    token_file = tmp_path / "dashboard.token"
    token_file.write_text(KEY, encoding="ascii")
    monkeypatch.setenv("FOREX_AI_DASHBOARD_TOKEN_FILE", str(token_file))
    db = tmp_path / "journal.db"
    initialize(db)
    monkeypatch.setattr(dashboard, "load_runtime_config",
                        lambda: SimpleNamespace(db_path=db))

    dash = ThreadingLoopbackServer(("127.0.0.1", 0), dashboard.Handler)
    # Direct test server: enforce the same loopback bearer as production serve().
    dash.control_token = KEY
    dash.control_transport = SimpleNamespace(
        host_header=f"127.0.0.1:{dash.server_address[1]}")
    dash_thread = threading.Thread(target=dash.serve_forever, daemon=True)
    dash_thread.start()
    gateway = owner.Gateway(("127.0.0.1", 0), origin=PUBLIC_ORIGIN,
                            user="fixture-owner",
                            password="synthetic-password-only",
                            backend=f"127.0.0.1:{dash.server_address[1]}")
    gateway_thread = threading.Thread(target=gateway.serve_forever, daemon=True)
    gateway_thread.start()
    try:
        yield gateway, db
    finally:
        gateway.shutdown(); gateway.server_close()
        dash.shutdown(); dash.server_close()


def _count(db, sql, *params):
    """Row count, treating a still-absent ingest table as zero rows."""
    con = sqlite3.connect(db)
    try:
        return con.execute(sql, params).fetchone()[0]
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return 0
        raise
    finally:
        con.close()


def post(gateway, body, *, key=KEY, content_type="application/json",
         host=PUBLIC_HOST, headers=None):
    h = {"Host": host}
    if key is not None:
        h["Authorization"] = f"Bearer {key}"
    if content_type is not None:
        h["Content-Type"] = content_type
    h.update(headers or {})
    conn = http.client.HTTPConnection("127.0.0.1", gateway.server_port, timeout=10)
    try:
        conn.request("POST", "/api/news/ingest", body=body, headers=h)
        response = conn.getresponse()
        return response.status, json.loads(response.read() or b"{}")
    finally:
        conn.close()


def _assert_counts(db, flows, pending, dedupe):
    assert _count(db, "SELECT COUNT(*) FROM macro_news_dedupe_v2") == dedupe
    assert _count(db, "SELECT COUNT(*) FROM macro_flows_v2") == flows
    assert _count(db, "SELECT COUNT(*) FROM macro_pass1_pending_v2") == pending


def test_valid_key_accepts_then_replays_idempotently(stack):
    gateway, db = stack
    body = json.dumps(_payload())
    status, first = post(gateway, body)
    assert status == 202, first
    assert first["status"] == "ACCEPTED" and first["news_id"].startswith("wb-")
    _assert_counts(db, flows=3, pending=1, dedupe=1)
    assert _count(db, "SELECT COUNT(*) FROM audit_events "
                      "WHERE event_type='NEWS_D3_RELEVANCE' AND payload_json LIKE '%INGESTED%'") == 1

    status, second = post(gateway, body)
    assert status == 202, second
    assert second["status"] == "DUPLICATE"
    assert second["news_id"] == first["news_id"]
    _assert_counts(db, flows=3, pending=1, dedupe=1)
    assert _count(db, "SELECT COUNT(*) FROM audit_events "
                      "WHERE event_type='NEWS_D3_RELEVANCE'") == 1


@pytest.mark.parametrize(("field", "value"), [
    ("source_id", " tg_macro"), ("source_id", "tg_macro "),
    ("external_id", " ext-1"), ("external_id", "ext-1 "),
])
def test_whitespace_padded_id_is_rejected(stack, field, value):
    gateway, db = stack
    status, body = post(gateway, json.dumps(_payload(**{field: value})))
    assert status == 400, body
    assert body["error"] == f"INVALID_{field.upper()}"
    _assert_counts(db, flows=0, pending=0, dedupe=0)


@pytest.mark.parametrize("key", [None, "wrong-key-of-similar-length"])
def test_missing_or_wrong_key_is_unauthorized(stack, key):
    gateway, db = stack
    status, body = post(gateway, json.dumps(_payload()), key=key)
    assert status == 401 and body["error"] == "NEWS_INGEST_UNAUTHORIZED"
    _assert_counts(db, flows=0, pending=0, dedupe=0)


def test_empty_configured_key_fails_closed(stack, monkeypatch):
    gateway, db = stack
    monkeypatch.delenv("NEWS_INGEST_API_KEY")
    status, body = post(gateway, json.dumps(_payload()))
    assert status == 503 and body["error"] == "NEWS_INGEST_UNAVAILABLE"
    _assert_counts(db, flows=0, pending=0, dedupe=0)


def test_same_key_with_different_text_is_conflict(stack):
    gateway, db = stack
    assert post(gateway, json.dumps(_payload()))[0] == 202
    status, body = post(gateway, json.dumps(_payload(text="Different verified text.")))
    assert status == 409 and body["error"] == "NEWS_INGEST_CONFLICT"
    _assert_counts(db, flows=3, pending=1, dedupe=1)
    assert _count(db, "SELECT COUNT(*) FROM audit_events "
                      "WHERE event_type='NEWS_D3_RELEVANCE'") == 1


def test_broken_json_is_rejected_before_the_backend(stack):
    gateway, db = stack
    status, body = post(gateway, "{not-json")
    assert status == 400 and body["error"] == "INVALID_JSON"
    _assert_counts(db, flows=0, pending=0, dedupe=0)


@pytest.mark.parametrize("content_type", ["text/plain", None])
def test_wrong_content_type_is_unsupported_media(stack, content_type):
    gateway, db = stack
    status, body = post(gateway, json.dumps(_payload()), content_type=content_type)
    assert status == 415 and body["error"] == "INVALID_CONTENT_TYPE"
    _assert_counts(db, flows=0, pending=0, dedupe=0)


def test_oversized_body_is_rejected_without_reading_it(stack):
    gateway, db = stack
    # Declare an over-cap length: the gateway rejects on framing before any
    # 250 KB write/read round trip, which keeps the test fast and deterministic.
    conn = http.client.HTTPConnection("127.0.0.1", gateway.server_port, timeout=10)
    try:
        conn.putrequest("POST", "/api/news/ingest", skip_host=True)
        conn.putheader("Host", PUBLIC_HOST)
        conn.putheader("Authorization", f"Bearer {KEY}")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(LIMIT + 1))
        conn.endheaders()
        conn.send(b"{}")
        response = conn.getresponse()
        status = response.status
        body = json.loads(response.read() or b"{}")
    finally:
        conn.close()
    assert status == 413 and body["error"] == "NEWS_INGEST_BODY_TOO_LARGE"
    _assert_counts(db, flows=0, pending=0, dedupe=0)


def test_wrong_host_is_denied_by_the_gateway_route(stack):
    gateway, db = stack
    status, body = post(gateway, json.dumps(_payload()), host="attacker.invalid")
    assert status == 403 and body["error"] == "OWNER_HOST_OR_SOURCE_DENIED"
    _assert_counts(db, flows=0, pending=0, dedupe=0)


@pytest.mark.parametrize("origin", [None, "https://attacker.invalid", "null"])
def test_webhook_does_not_require_origin_or_cookie(stack, origin):
    gateway, db = stack
    headers = {} if origin is None else {"Origin": origin}
    status, body = post(gateway, json.dumps(_payload()), headers=headers)
    assert status == 202, body
    assert body["status"] == "ACCEPTED"
    _assert_counts(db, flows=3, pending=1, dedupe=1)
