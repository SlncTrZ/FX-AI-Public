from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pandas as pd
import pytest

from forex_ai.research.mt5_backtest import BacktestRequest, run_mt5_backtest

T = datetime(2026, 1, 1, tzinfo=UTC)


def test_backtest_request_keeps_dca_hard_bound():
    request = BacktestRequest("XAUUSDm", 9, 51, 68, 9, 5, 1.0, 2, 1000, "AU_MY", True, 3, 3)
    assert request.max_dca_layers == 3


class _Broker:
    def __init__(self, overrides=None):
        self.overrides = overrides or {}

    def symbol_info(self, symbol):
        return {"point": 0.01, "volume_min": 0.01, "volume_max": 1.0, "volume_step": 0.01}

    def bars_range(self, symbol, tf, start, end):
        count = 1100 if tf == 5 else 100
        rows = []
        for index in range(count):
            row = {"open": 100.0, "high": 100.1, "low": 99.9, "close": 100.0}
            if tf == 5:
                row.update(self.overrides.get(index, {}))
            rows.append({
                "time": int((T + timedelta(minutes=tf * index)).timestamp()),
                "spread": 20,
                "tick_volume": 1,
                **row,
            })
        return rows

    def order_calc_profit(self, order_type, symbol, volume, entry, exit_price):
        return (1 if order_type == 0 else -1) * (exit_price - entry) * volume * 100


def _run(broker: _Broker, request: BacktestRequest) -> dict[str, Any]:
    return run_mt5_backtest(cast(Any, broker), request)


def _force_buy_signals(monkeypatch):
    import forex_ai.research.mt5_backtest as module

    def ema(values, period):
        if period in (2, 3):
            return values - (1 if period == 2 else 2)
        return pd.Series(
            [value + (1 if index % 2 == 0 else -1) for index, value in enumerate(values)],
            index=values.index,
        )

    monkeypatch.setattr(module, "_ema", ema)
    monkeypatch.setattr(module, "_rsi", lambda values: pd.Series(80.0, index=values.index))


def _request(**overrides: Any) -> BacktestRequest:
    values: dict[str, Any] = {
        "symbol": "XAUUSD",
        "h1_ema_fast": 2,
        "h1_ema_slow": 3,
        "rsi_threshold": 70,
        "m5_ema": 4,
        "sl_distance": 10,
        "rr_ratio": 1,
        "trades_to_levelup": 2,
        "initial_equity": 10000,
        "session_mode": "24_5",
        "enable_dca": True,
        "dca_step": 3,
        "dca_recovery": 3,
        "max_dca_layers": 2,
    }
    values.update(overrides)
    return BacktestRequest(**values)


def test_dca_max_concurrent_volume_and_marked_to_market_drawdown(monkeypatch):
    _force_buy_signals(monkeypatch)
    n = 1100
    broker = _Broker({
        n - 6: {"open": 100.0, "high": 100.1, "low": 96.9, "close": 98.0},  # DCA layer
        n - 5: {"open": 98.0, "high": 94.0, "low": 92.0, "close": 92.0},    # adverse MTM
        n - 4: {"open": 92.0, "high": 100.5, "low": 91.5, "close": 100.0},  # rebound
    })
    result = _run(broker, _request(sl_distance=100))

    trade = result["trades"][0]
    assert trade["layers"] == 2
    assert trade["volume"] == pytest.approx(0.08)
    assert trade["pnl"] == pytest.approx(10.4)
    assert trade["reason"] == "end_of_history"

    metrics = result["metrics"]
    assert metrics["final_equity"] == pytest.approx(10010.4)
    assert metrics["max_volume"] == pytest.approx(0.08)
    assert metrics["max_drawdown_pct"] == pytest.approx(0.54)
    assert metrics["max_volume_basis"] == "max_concurrent_open_basket_volume_including_dca_layers"
    assert metrics["max_drawdown_basis"] == "marked_to_market_m5_bar_close_plus_realized_exits"
    assert "bar-close" in metrics["mark_to_market_limitations"]
    assert min(point["equity"] for point in result["equity_curve"]) == pytest.approx(9946.4)
    assert result["equity_curve"][-1]["equity"] == pytest.approx(10010.4)


def test_mark_to_market_curve_does_not_use_later_bars(monkeypatch):
    _force_buy_signals(monkeypatch)
    n = 1100
    shared = {
        n - 6: {"open": 100.0, "high": 100.1, "low": 96.9, "close": 98.0},
        n - 5: {"open": 98.0, "high": 94.0, "low": 92.0, "close": 92.0},
    }
    base = _run(_Broker(shared), _request(sl_distance=100))
    altered = _run(
        _Broker({**shared, n - 4: {"open": 92.0, "high": 101.0, "low": 91.5, "close": 96.0}}),
        _request(sl_distance=100),
    )
    cutoff = (T + timedelta(minutes=5 * (n - 5))).isoformat()
    base_prefix = [point for point in base["equity_curve"] if point["time"] <= cutoff]
    altered_prefix = [point for point in altered["equity_curve"] if point["time"] <= cutoff]
    assert altered_prefix == base_prefix
