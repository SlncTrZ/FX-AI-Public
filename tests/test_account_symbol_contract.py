"""Explicit account-scoped broker-symbol contracts. Updated: 2026-11-10 09:25."""
import json
from forex_ai.mt5.symbols import resolve_account_symbol


def test_mapping_disambiguates_only_exact_account(monkeypatch):
    monkeypatch.setenv('FOREX_AI_SYMBOL_MAP', json.dumps([
        {'login': 77, 'server': 'demo', 'currency': 'USC',
         'symbols': {'XAUUSD': 'XAUUSDc'}}]))
    available = [{'name': 'XAUUSDm'}, {'name': 'XAUUSDc'}]
    account = dict(login=77, server='demo', currency='USC')
    assert resolve_account_symbol('XAUUSD', available, account) == 'XAUUSDc'
    assert resolve_account_symbol('XAUUSD', available, dict(account, server='other')) is None


def test_tick_collector_uses_same_account_mapping(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from forex_ai.dashboard.ticks import _resolve_symbols
    monkeypatch.setenv('FOREX_AI_SYMBOL_MAP', json.dumps([
        {'login': 77, 'server': 'demo', 'currency': 'USC',
         'symbols': {'XAUUSD': 'XAUUSDc'}}]))
    class Fake:
        def account_info(self):
            return dict(login=77, server='demo', currency='USC')
        def symbol_candidates(self, symbols):
            return [{'name': 'XAUUSDm'}, {'name': 'XAUUSDc'}]
    assert _resolve_symbols(Fake(), SimpleNamespace(symbols=('XAUUSD',), db_path=tmp_path/'db')) == ('XAUUSDc',)


def test_mapping_never_returns_unavailable_contract(monkeypatch):
    monkeypatch.setenv('FOREX_AI_SYMBOL_MAP', json.dumps([
        {'login': 77, 'server': 'demo', 'currency': 'USD',
         'symbols': {'XAUUSD': 'XAUUSDm'}}]))
    assert resolve_account_symbol('XAUUSD', [{'name': 'XAUUSDc'}],
                                  dict(login=77, server='demo', currency='USD')) is None
