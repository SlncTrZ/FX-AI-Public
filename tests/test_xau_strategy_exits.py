from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from forex_ai.strategy.common.xau_exits import plan_gold_exit
from forex_ai.strategy.contracts import (
    Candle,
    DecisionEvidence,
    Invalidation,
    MarketSnapshot,
    StrategyConfig,
    StrategyResult,
    StrategyVersion,
    TimeframeSnapshot,
    build_candidate,
)


def proposal(side, distance, width=4., step=.01):
    now = datetime(2026, 3, 3, 12, tzinfo=UTC)
    bars = tuple(Candle(now - timedelta(minutes=15*i), 3000., 3000.+width, 3000.-width, 3000., 10.)
                 for i in range(15, 0, -1))
    market = MarketSnapshot('XAUUSDm', now, int(now.timestamp()*1000), 2999.95, 3000.05,
                            {'M15': TimeframeSnapshot('M15', bars)}, context={'contract': {'trade_tick_size': step}})
    config = StrategyConfig(StrategyVersion('fixture', '1.0.0'), {'decision_timeframe': 'M15'}, symbols=('XAUUSD',))
    direction = 1 if side == 'BUY' else -1
    entry = market.ask if side == 'BUY' else market.bid
    stop = entry - direction * distance
    evidence = DecisionEvidence(('SETUP',), {'risk': distance, 'stop': stop})
    candidate = build_candidate(snapshot=market, config=config, side=side, entry=entry,
                                stop_loss=stop, take_profit=entry + direction * distance * 2,
                                generated_at_utc=now, expires_at_utc=now + timedelta(minutes=5), evidence=evidence)
    return market, StrategyResult(candidate, Invalidation('SWING', stop, 'fixture'), evidence)


@pytest.mark.parametrize('side', ['BUY', 'SELL'])
@pytest.mark.parametrize('distance', [12., 12.01, 161.52])
def test_reanchor_wide_exit_to_price_action(side, distance):
    market, raw = proposal(side, distance)
    result = plan_gold_exit(market, raw, swing_bars=3)
    c = result.candidate
    assert c and result.invalidation and result.invalidation.price == c.stop_loss
    assert 4 < abs(c.stop_loss - c.reference_entry) < 12
    # The observed 8-price range is shorter than the original 2R projection.
    assert abs(c.take_profit - c.reference_entry) == pytest.approx(8.)
    assert c.evidence_hash == result.evidence.evidence_hash
    assert raw.candidate and c.candidate_id == raw.candidate.candidate_id
    assert result.evidence.values['stop'] == c.stop_loss
    wider = plan_gold_exit(*proposal(side, distance, width=5), swing_bars=3).candidate
    assert wider and abs(wider.take_profit - wider.reference_entry) > abs(c.take_profit - c.reference_entry)


def test_no_invented_stop_inside_structure_and_no_rounding_to_ceiling():
    assert plan_gold_exit(*proposal('BUY', 20, width=13), swing_bars=2).candidate is None
    assert plan_gold_exit(*proposal('SELL', 11.99, step=.1), swing_bars=0).candidate is None
    market, raw = proposal('BUY', 8)
    assert plan_gold_exit(market, raw, swing_bars=3) is raw
    assert raw.candidate is not None
    assert Decimal(str(raw.candidate.reference_entry)) - Decimal(str(raw.candidate.stop_loss)) == 8


def test_observe_only_closed_candles_and_respect_broker_floor():
    market, raw = proposal('BUY', 16)
    early = replace(market, captured_at_utc=market.captured_at_utc - timedelta(seconds=1))
    assert plan_gold_exit(early, raw, swing_bars=1).no_setup_reason_codes == ('XAU_EXIT_BAR_NOT_CLOSED',)
    restricted = replace(market, context={'contract': {'point': .01, 'trade_stops_level': 1200}})
    assert plan_gold_exit(restricted, raw, swing_bars=1).candidate is None


@pytest.mark.parametrize(('folder', 'field'), [('M15_Super_Nova', 'xau_sl_usd'),
                                               ('M5_Macro_Fundamental_Event', 'max_risk_usd')])
def test_event_strategy_presets_cannot_raise_gold_ceiling(folder, field):
    from tests.package_fixture import load_parameters_model

    model = load_parameters_model('deploy/strategies/XAUUSD/' + folder)
    for value in (12, 12.01):
        with pytest.raises(ValueError, match=field):
            model.model_validate({field: value})
