"""Tests for Owner-only MT5 login endpoint and validation."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from forex_ai.dashboard.setup_v2 import SetupDenied, login_mt5_account
from forex_ai.journal.db import initialize
from forex_ai.release_identity import VERSIONED_ACTIONS
from scripts import owner_gateway


class _FakeMT5Client:
    def __init__(self, login_id: int = 416681418, server: str = "Exness-MT5Trial14"):
        self._login = login_id
        self._server = server

    def account_info(self):
        return {
            "login": self._login,
            "server": self._server,
            "currency": "USD",
            "balance": 10000.0,
            "equity": 10000.0,
        }

    def symbol_candidates(self, base: str):
        if base == "XAUUSD":
            return [{"name": "XAUUSDm"}, {"name": "XAUUSD247m"}]
        if base == "BTCUSD":
            return [{"name": "BTCUSDm"}]
        return [{"name": "EURUSDm"}]


def test_mt5_login_success_and_password_never_audited(tmp_path: Path):
    db = tmp_path / "forex.db"
    initialize(db)
    secret = "SuperSecretMT5Pass!123"
    seen: list[tuple[int, str, str]] = []

    def fake_login(login_id: int, pw: str, srv: str):
        seen.append((login_id, pw, srv))
        return True, None

    res = login_mt5_account(
        {"server": "Exness-MT5Trial14", "login": "416681418", "password": secret},
        db_path=db,
        login_fn=fake_login,
        client=_FakeMT5Client(),
    )
    assert res["logged_in"] is True
    assert res["status"] == "PREVIEW_ONLY"
    assert res["identity"]["login"] == 416681418
    assert res["identity"]["server"] == "Exness-MT5Trial14"
    assert seen == [(416681418, secret, "Exness-MT5Trial14")]

    with sqlite3.connect(db) as con:
        rows = con.execute("SELECT event_type, payload_json FROM audit_events WHERE event_type='OPERATOR_MT5_LOGIN'").fetchall()
    assert len(rows) == 1
    assert secret not in rows[0][1]
    assert json.loads(rows[0][1])["login"] == 416681418


def test_mt5_login_validation_and_error_redaction(tmp_path: Path):
    db = tmp_path / "forex.db"
    initialize(db)
    secret = "SecretShouldNeverLeak"

    with pytest.raises(SetupDenied) as e1:
        login_mt5_account({"server": "", "login": "416681418", "password": secret}, db_path=db)
    assert e1.value.status == 400

    with pytest.raises(SetupDenied) as e2:
        login_mt5_account({"server": "Exness-MT5Trial14", "login": "abc", "password": secret}, db_path=db)
    assert e2.value.status == 400

    with pytest.raises(SetupDenied) as e3:
        login_mt5_account(
            {"server": "Exness-MT5Trial14", "login": 416681418, "password": secret},
            db_path=db,
            login_fn=lambda *_: (False, (-6, "Terminal: Authorization failed")),
        )
    assert e3.value.status == 502
    assert "MT5_LOGIN_FAILED:-6" in str(e3.value)
    assert secret not in str(e3.value)


def test_mt5_login_route_wired_in_versioned_actions_and_gateway():
    assert "/api/owner/mt5-login" in VERSIONED_ACTIONS
    assert "/api/owner/mt5-login" in owner_gateway.OWNER_SETUP_WRITE


def test_symbol_candidates_prioritize_standard_suffix_before_numbered():
    from forex_ai.dashboard.setup_v2 import _symbol_candidates_by_base

    class _Client:
        def symbols_get(self):
            return [
                {"name": "XAUUSD247m"},
                {"name": "XAUUSDm"},
                {"name": "BTCUSD247m"},
                {"name": "BTCUSDm"},
                {"name": "EURUSD"},
                {"name": "EURUSDm"},
            ]

    res = _symbol_candidates_by_base(_Client())
    assert res["XAUUSD"] == ["XAUUSDm", "XAUUSD247m"]
    assert res["BTCUSD"] == ["BTCUSDm", "BTCUSD247m"]
    assert res["EURUSD"] == ["EURUSD", "EURUSDm"]
