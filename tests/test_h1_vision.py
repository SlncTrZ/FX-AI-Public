import json
from types import SimpleNamespace

import pytest

from scripts import observe_h1_vision as observer


@pytest.mark.parametrize("error", [RuntimeError, OSError])
def test_failed_symbol_does_not_block_next_review(error, tmp_path, monkeypatch, capsys):
    def bars(symbol, *_):
        if symbol == "XAUUSD":
            raise error("bars unavailable")
        return []

    client = SimpleNamespace(connect=lambda: True, close=lambda: None, constants=lambda: {"H1": 60},
                             symbol_candidates=lambda names: [{"name": n} for n in names], bars=bars)
    monkeypatch.setattr(observer, "SYMBOLS", ("XAUUSD", "BTCUSD"))
    monkeypatch.setattr(observer, "load_runtime_config", lambda: SimpleNamespace(db_path=tmp_path / "test.db"))
    monkeypatch.setattr(observer, "MT5Client", lambda cfg: client)
    monkeypatch.setattr(observer.OllamaVision, "from_environment", lambda: object())
    monkeypatch.setattr(observer.D3DecisionSafetyGate, "from_environment", lambda: None)
    monkeypatch.setattr(observer, "new_entries_allowed", lambda *_: True)
    monkeypatch.setattr(observer, "analyze_h1", lambda *a, **kw: {"status": "REVIEWED"})
    assert observer.main() == 0
    assert json.loads(capsys.readouterr().out)["states"] == {"XAUUSD": "NO_VALID_H1_REVIEW", "BTCUSD": "REVIEWED"}
