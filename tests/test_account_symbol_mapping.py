"""Account symbol mapping, contract metadata validation, and fingerprint tests.
Updated: 2026-11-10 11:00.
"""
from __future__ import annotations

import json
from typing import Any
import pytest

from forex_ai.mt5.symbols import (
    parse_account_symbol_map,
    validate_contract_metadata,
    contract_fingerprint,
    account_mapping_fingerprint,
    resolve_account_symbol,
    resolve_symbol_strict,
)


VALID_ENTRY = {
    "login": 123456,
    "server": "Demo-Server",
    "currency": "USD",
    "symbols": {"XAUUSD": "XAUUSDm", "BTCUSD": "BTCUSDm"},
}


def test_other_accounts_env_map_does_not_mask_persisted_mapping(tmp_path, monkeypatch):
    from forex_ai.mt5.account_symbols import resolve_account_symbol as resolve

    path = tmp_path / "account-symbol-map.json"
    path.write_text(json.dumps([VALID_ENTRY]), encoding="utf-8")
    monkeypatch.setenv("FOREX_AI_ACCOUNT_SYMBOL_MAP_PATH", str(path))
    monkeypatch.setenv("FOREX_AI_SYMBOL_MAP", json.dumps([{**VALID_ENTRY, "login": 42}]))
    assert resolve("XAUUSD", [{"name": "XAUUSD"}, {"name": "XAUUSDm"}], VALID_ENTRY) == "XAUUSDm"


def test_parse_account_symbol_map_valid_json():
    raw = json.dumps([VALID_ENTRY])
    parsed = parse_account_symbol_map(raw)
    assert len(parsed) == 1
    assert parsed[0]["login"] == 123456
    assert parsed[0]["symbols"]["XAUUSD"] == "XAUUSDm"


def test_parse_account_symbol_map_valid_list():
    parsed = parse_account_symbol_map([VALID_ENTRY])
    assert len(parsed) == 1
    assert parsed[0]["server"] == "Demo-Server"


def test_parse_account_symbol_map_malformed_json():
    with pytest.raises(ValueError, match="MALFORMED_JSON"):
        parse_account_symbol_map("{invalid_json")


def test_parse_account_symbol_map_not_a_list():
    with pytest.raises(ValueError, match="NOT_A_LIST"):
        parse_account_symbol_map(json.dumps({"login": 123}))


@pytest.mark.parametrize("bad_entry", [
    {"server": "S", "currency": "USD", "symbols": {"A": "B"}},  # missing login
    {"login": "abc", "server": "S", "currency": "USD", "symbols": {"A": "B"}},  # non-numeric login
    {"login": 123, "server": "", "currency": "USD", "symbols": {"A": "B"}},  # empty server
    {"login": 123, "server": "S", "currency": "", "symbols": {"A": "B"}},  # empty currency
    {"login": 123, "server": "S", "currency": "USD", "symbols": []},  # symbols not dict
    {"login": 123, "server": "S", "currency": "USD", "symbols": {"": "B"}},  # empty key
    {"login": 123, "server": "S", "currency": "USD", "symbols": {"A": ""}},  # empty val
])
def test_parse_account_symbol_map_invalid_schema(bad_entry):
    with pytest.raises(ValueError, match="INVALID_ENTRY"):
        parse_account_symbol_map([bad_entry])


def test_parse_account_symbol_map_duplicate_entries():
    duplicate = [VALID_ENTRY, dict(VALID_ENTRY, symbols={"EURUSD": "EURUSDm"})]
    with pytest.raises(ValueError, match="DUPLICATE_ENTRY"):
        parse_account_symbol_map(duplicate)


VALID_CONTRACT_INFO = {
    "name": "XAUUSDm",
    "currency_base": "XAU",
    "currency_profit": "USD",
    "currency_margin": "USD",
    "trade_contract_size": 100.0,
    "digits": 2,
    "point": 0.01,
    "volume_min": 0.01,
    "volume_step": 0.01,
    "volume_max": 100.0,
    "trade_tick_size": 0.01,
    "trade_mode": 4,  # SYMBOL_TRADE_MODE_FULL
}


def test_validate_contract_metadata_valid():
    ok, reason = validate_contract_metadata(VALID_CONTRACT_INFO, check_trading=True)
    assert ok is True
    assert reason == "VALID"


@pytest.mark.parametrize("field,bad_val,expected_reason", [
    ("name", "", "EMPTY_NAME"),
    ("trade_contract_size", 0.0, "INVALID_CONTRACT_SIZE"),
    ("trade_contract_size", -10.0, "INVALID_CONTRACT_SIZE"),
    ("digits", -1, "INVALID_DIGITS"),
    ("point", 0.0, "INVALID_POINT"),
    ("point", -0.01, "INVALID_POINT"),
    ("volume_min", 0.0, "INVALID_VOLUME_MIN"),
    ("volume_step", 0.0, "INVALID_VOLUME_STEP"),
    ("volume_max", 0.005, "VOLUME_MAX_LESS_THAN_MIN"),
    ("trade_tick_size", 0.0, "INVALID_TICK_SIZE"),
])
def test_validate_contract_metadata_invalid_fields(field, bad_val, expected_reason):
    bad_info = dict(VALID_CONTRACT_INFO, **{field: bad_val})
    ok, reason = validate_contract_metadata(bad_info, check_trading=False)
    assert ok is False
    assert reason == expected_reason


def test_validate_contract_metadata_trade_mode_disabled():
    bad_info = dict(VALID_CONTRACT_INFO, trade_mode=0)  # SYMBOL_TRADE_MODE_DISABLED
    ok, reason = validate_contract_metadata(bad_info, check_trading=True)
    assert ok is False
    assert reason == "TRADE_MODE_DISABLED"
    # When check_trading is False, trade_mode=0 is acceptable for observation
    ok_observe, _ = validate_contract_metadata(bad_info, check_trading=False)
    assert ok_observe is True


def test_contract_fingerprint_deterministic_and_sensitive():
    fp1 = contract_fingerprint(VALID_CONTRACT_INFO)
    fp2 = contract_fingerprint(dict(VALID_CONTRACT_INFO))
    assert fp1 == fp2
    assert len(fp1) == 64

    # Any change causes a distinct fingerprint
    changed = dict(VALID_CONTRACT_INFO, trade_contract_size=1000.0)
    assert contract_fingerprint(changed) != fp1


def test_account_mapping_fingerprint():
    mapping = {"XAUUSD": "XAUUSDm", "BTCUSD": "BTCUSDm"}
    fp1 = account_mapping_fingerprint(mapping)
    # Order independence
    fp2 = account_mapping_fingerprint({"BTCUSD": "BTCUSDm", "XAUUSD": "XAUUSDm"})
    assert fp1 == fp2
    assert len(fp1) == 64


def test_resolve_account_symbol_with_valid_metadata(monkeypatch):
    monkeypatch.setenv("FOREX_AI_SYMBOL_MAP", json.dumps([VALID_ENTRY]))
    account = {"login": 123456, "server": "Demo-Server", "currency": "USD"}
    available = [
        VALID_CONTRACT_INFO,
        {"name": "EURUSD", "trade_contract_size": 100000, "digits": 5, "point": 0.00001, "trade_mode": 4},
    ]
    target = resolve_account_symbol("XAUUSD", available, account, check_trading=True)
    assert target == "XAUUSDm"


def test_resolve_account_symbol_rejects_invalid_metadata(monkeypatch):
    monkeypatch.setenv("FOREX_AI_SYMBOL_MAP", json.dumps([VALID_ENTRY]))
    account = {"login": 123456, "server": "Demo-Server", "currency": "USD"}
    bad_info = dict(VALID_CONTRACT_INFO, trade_mode=0)  # disabled
    available = [bad_info]
    # Under check_trading=True, target must be rejected
    target = resolve_account_symbol("XAUUSD", available, account, check_trading=True)
    assert target is None


def test_resolve_symbol_strict_distinguishes_usdt_from_account_variants():
    # Cent account: BTCUSDc must be resolved without ambiguity against BTCUSDTc
    cent_items = [{"name": "BTCUSDc"}, {"name": "BTCUSDTc"}, {"name": "XAUUSDc"}]
    assert resolve_symbol_strict("BTCUSD", cent_items) == "BTCUSDc"
    assert resolve_symbol_strict("XAUUSD", cent_items) == "XAUUSDc"

    # Standard account: BTCUSDm must be resolved without ambiguity against BTCUSDTm
    std_items = [{"name": "BTCUSDm"}, {"name": "BTCUSDTm"}, {"name": "XAUUSDm"}]
    assert resolve_symbol_strict("BTCUSD", std_items) == "BTCUSDm"
    assert resolve_symbol_strict("XAUUSD", std_items) == "XAUUSDm"

    # Ambiguous broker suffixes for the same instrument must still fail-closed
    ambig_items = [{"name": "XAUUSDm"}, {"name": "XAUUSD.pro"}]
    assert resolve_symbol_strict("XAUUSD", ambig_items) is None
