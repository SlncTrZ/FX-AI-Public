"""Tests for Nợ 2: Per-account gold contract selection (XAUUSDm vs XAUUSD247m) across consumers."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from forex_ai.mt5.account_symbols import (
    list_symbol_candidates,
    resolve_account_symbol,
    save_account_symbol_mapping,
)


def test_ambiguous_gold_candidates_and_per_account_isolation(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("FOREX_AI_SYMBOL_MAP", raising=False)
    monkeypatch.setenv("FOREX_AI_CONFIG_DIR", str(tmp_path))

    available = [
        {"name": "XAUUSDm", "digits": 2, "point": 0.01, "trade_contract_size": 100.0},
        {"name": "XAUUSD247m", "digits": 2, "point": 0.01, "trade_contract_size": 100.0},
        {"name": "BTCUSDm", "digits": 2, "point": 0.01, "trade_contract_size": 1.0},
        {"name": "EURUSDm", "digits": 5, "point": 0.00001, "trade_contract_size": 100000.0},
    ]
    demo_account = {"login": 10001, "server": "Exness-MT5Trial10", "currency": "USD"}
    live_account = {"login": 20002, "server": "Exness-MT5Real", "currency": "USD"}

    # Before selection: broker exposes both contracts; strict resolver must fail closed
    assert list_symbol_candidates("XAUUSD", available) == ["XAUUSD247m", "XAUUSDm"]
    assert resolve_account_symbol("XAUUSD", available, demo_account) is None

    # Owner selects XAUUSD247m specifically for Demo account
    save_account_symbol_mapping(demo_account, {"XAUUSD": "XAUUSD247m"})
    assert resolve_account_symbol("XAUUSD", available, demo_account) == "XAUUSD247m"
    assert resolve_account_symbol("BTCUSD", available, demo_account) == "BTCUSDm"

    # Separate account MUST NOT inherit Demo's XAUUSD247m choice
    assert resolve_account_symbol("XAUUSD", available, live_account) is None

    # Independent worker / observer subprocess sees the persisted mapping without env var
    env = dict(os.environ)
    env.pop("FOREX_AI_SYMBOL_MAP", None)
    env["FOREX_AI_CONFIG_DIR"] = str(tmp_path)
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    code = (
        f"import sys; sys.path.insert(0, {src_dir!r}); "
        "from forex_ai.mt5.account_symbols import resolve_account_symbol; "
        f"print(resolve_account_symbol('XAUUSD', {available!r}, {demo_account!r}))"
    )
    out = subprocess.check_output([sys.executable, "-I", "-B", "-c", code], env=env, text=True).strip()
    assert out == "XAUUSD247m"
