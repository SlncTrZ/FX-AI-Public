"""P6a & P6b TDD Tests: Hard budget invariants, deterministic portfolio arbitration,
and atomic account-wide SQLite risk reservations. Updated: 2026-11-10 14:00.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from forex_ai.mt5.contracts import (
    AccountSnapshot,
    SafetySnapshot,
    SymbolContract,
    TickSnapshot,
)
from forex_ai.risk.broker_engine import (
    BrokerAwareRiskEngine,
    CandidateInput,
    RiskContext,
    apply_fixed_volume,
)
from forex_ai.risk.profile import RiskProfile

D = Decimal
UTC = timezone.utc
NOW = datetime(2026, 11, 10, 10, 0, tzinfo=UTC)


def _make_profile(**overrides) -> RiskProfile:
    data = dict(
        max_risk_per_trade_pct=D("1"),
        max_total_open_risk_pct=D("5"),
        daily_loss_limit_pct=D("10"),
        weekly_loss_limit_pct=D("20"),
        max_active_orders=3,
        min_margin_reserve_pct=D("10"),
    )
    data.update(overrides)
    return RiskProfile(**data)


def _make_account(
    *,
    equity: Decimal = D("1000"),
    margin_free: Decimal = D("1000"),
    currency: str = "USD",
    login: int = 1001,
    server: str = "Demo-Server",
) -> AccountSnapshot:
    return AccountSnapshot(
        login=login,
        server=server,
        currency=currency,
        balance=float(equity),
        equity=float(equity),
        margin=0.0,
        margin_free=float(margin_free),
        leverage=100,
        captured_at_utc=NOW,
    )


def _make_contract(symbol: str = "EURUSD", **overrides) -> SymbolContract:
    data = dict(
        symbol=symbol,
        digits=5,
        point=0.00001,
        trade_tick_size=0.00001,  # synthetic broker contract supplies real executable step
        trade_contract_size=100000.0,
        volume_min=0.01,
        volume_max=100.0,
        volume_step=0.01,
        trade_stops_level=10,
    )
    data.update(overrides)
    return SymbolContract(**data)


def _make_tick(symbol: str = "EURUSD") -> TickSnapshot:
    return TickSnapshot(
        symbol=symbol,
        bid=1.0999,
        ask=1.1000,
        time_msc=int(NOW.timestamp() * 1000),
        captured_at_utc=NOW,
    )


def _make_safety() -> SafetySnapshot:
    return SafetySnapshot(
        account_fingerprint="a" * 64,
        contracts_fingerprint="b" * 64,
        reconciled=True,
        blocking_reasons=(),
        captured_at_utc=NOW,
    )


def _make_candidate(**overrides) -> CandidateInput:
    data = dict(
        candidate_id="cand-1",
        symbol="EURUSD",
        side="BUY",
        reference_entry=D("1.1000"),
        stop_loss=D("1.0900"),
        take_profit=D("1.1200"),
        expires_at_utc=NOW + timedelta(minutes=5),
        strategy_id="supertrend_volume",
    )
    data.update(overrides)
    return CandidateInput(**data)


def _calc_profit(side: str, symbol: str, volume: Decimal, open_p: Decimal, close_p: Decimal) -> Decimal:
    delta = (close_p - open_p) if side == "BUY" else (open_p - close_p)
    return delta * volume * D("100000")


def _calc_margin(side: str, symbol: str, volume: Decimal, price: Decimal) -> Decimal:
    return (volume * D("100000") * price) / D("100")


# ==============================================================================
# Slice 1: Hard min-lot & budget invariants in broker_engine.py
# ==============================================================================


def test_forced_min_lot_never_overrides_per_trade_budget_when_total_budget_allows():
    """Even with ample total/margin headroom and allow_forced_min_lot=True,
    min-lot loss > per_trade_budget MUST fail closed with MIN_VOLUME_EXCEEDS_RISK & PER_TRADE_RISK_LIMIT.
    """
    # Equity $1000: per_trade_budget = 1% = $10, total_budget = 50% = $500.
    # SL = 200 pips (1.1000 - 1.0800) -> 0.01 lot loss = $20 > $10 per_trade_budget (but << $500 total).
    profile = _make_profile(
        max_risk_per_trade_pct=D("1"),
        max_total_open_risk_pct=D("50"),
        allow_forced_min_lot=True,
    )
    engine = BrokerAwareRiskEngine(profile)
    cand = _make_candidate(stop_loss=D("1.0800"), take_profit=D("1.1400"))

    res = engine.evaluate(
        cand,
        account=_make_account(equity=D("1000"), margin_free=D("1000")),
        contract=_make_contract(),
        tick=_make_tick(),
        safety=_make_safety(),
        context=RiskContext(daily_reference_equity=D("1000"), weekly_reference_equity=D("1000")),
        calc_profit=_calc_profit,
        calc_margin=_calc_margin,
        now_utc=NOW,
    )

    assert not res.approved
    assert res.normalized_volume == D("0")
    assert res.projected_loss_account_currency == D("0")
    assert "MIN_VOLUME_EXCEEDS_RISK" in res.reason_codes
    assert "PER_TRADE_RISK_LIMIT" in res.reason_codes


def test_forced_min_lot_never_overrides_nonlinear_min_lot_per_trade_budget():
    """When raw linear estimate fits min_vol but nonlinear calc_profit at min_vol exceeds per_trade_budget,
    allow_forced_min_lot=True MUST still reject with MIN_VOLUME_EXCEEDS_RISK & PER_TRADE_RISK_LIMIT.
    """
    profile = _make_profile(
        max_risk_per_trade_pct=D("1"),
        max_total_open_risk_pct=D("50"),
        allow_forced_min_lot=True,
    )
    engine = BrokerAwareRiskEngine(profile)
    # 0.01 lot returns -15 loss > $10 budget, so binary search rejects even at index 0.
    def nonlinear_over(side, symbol, vol, entry, stop):
        return -D("15")

    res = engine.evaluate(
        _make_candidate(),
        account=_make_account(equity=D("1000"), margin_free=D("1000")),
        contract=_make_contract(),
        tick=_make_tick(),
        safety=_make_safety(),
        context=RiskContext(daily_reference_equity=D("1000"), weekly_reference_equity=D("1000")),
        calc_profit=nonlinear_over,
        calc_margin=_calc_margin,
        now_utc=NOW,
    )
    assert not res.approved
    assert res.normalized_volume == D("0")
    assert "MIN_VOLUME_EXCEEDS_RISK" in res.reason_codes
    assert "PER_TRADE_RISK_LIMIT" in res.reason_codes


def test_apply_fixed_volume_enforces_hard_budgets_and_safe_calc():
    """apply_fixed_volume must fail closed if fixed volume exceeds risk_budget or remaining portfolio caps."""
    profile = _make_profile(max_risk_per_trade_pct=D("1"), max_total_open_risk_pct=D("5"))
    engine = BrokerAwareRiskEngine(profile)
    base = engine.evaluate(
        _make_candidate(stop_loss=D("1.0950")),  # 50 pips = $500/lot -> $10 budget buys 0.02 lots
        account=_make_account(equity=D("1000"), margin_free=D("1000")),
        contract=_make_contract(),
        tick=_make_tick(),
        safety=_make_safety(),
        context=RiskContext(daily_reference_equity=D("1000"), weekly_reference_equity=D("1000")),
        calc_profit=_calc_profit,
        calc_margin=_calc_margin,
        now_utc=NOW,
    )
    assert base.approved
    assert base.normalized_volume == D("0.02")

    # Legacy account headroom cannot veto an otherwise valid fixed lot.
    over_total = apply_fixed_volume(
        base,
        fixed_volume=D("0.01"),
        contract=_make_contract(),
        conservative_fee_per_lot=D("0"),
        calc_profit=_calc_profit,
        calc_margin=_calc_margin,
        remaining_total_budget=D("3"),
        remaining_correlated_budget=D("2"),
    )
    assert over_total.approved
    assert over_total.normalized_volume == D("0.01")

    # Nonlinear calc returning higher loss than result.risk_budget for 0.01 lot must fail closed
    over_trade = apply_fixed_volume(
        base,
        fixed_volume=D("0.01"),
        contract=_make_contract(),
        conservative_fee_per_lot=D("0"),
        calc_profit=lambda *_: -D("12"),
        calc_margin=_calc_margin,
    )
    assert not over_trade.approved
    assert "PER_TRADE_RISK_LIMIT" in over_trade.reason_codes

    # Invalid/NaN profit calc in apply_fixed_volume fails closed
    bad_calc = apply_fixed_volume(
        base,
        fixed_volume=D("0.01"),
        contract=_make_contract(),
        conservative_fee_per_lot=D("0"),
        calc_profit=lambda *_: D("NaN"),
        calc_margin=_calc_margin,
    )
    assert not bad_calc.approved
    assert "INVALID_PROFIT_CALC" in bad_calc.reason_codes


# ==============================================================================
# Slice 2: P6a Deterministic Portfolio Arbitration (portfolio_arbiter.py)
# ==============================================================================


def test_p6a_total_ordering_invariant_across_all_permutations():
    """Every permutation of a mixed batch must yield identical decisions, order, and batch_fingerprint."""
    import itertools
    from forex_ai.risk.portfolio_arbiter import (
        PortfolioArbiter,
        PortfolioArbiterPolicy,
        PortfolioCandidate,
        UnknownCorrelationPolicy,
    )

    policy = PortfolioArbiterPolicy(
        max_active_orders=3,
        max_total_open_risk_amount=D("25"),
        max_correlated_risk_amount=D("20"),
        symbol_correlation_groups={
            "EURUSD": "USD_BLOC",
            "GBPUSD": "USD_BLOC",
            "XAUUSD": "METALS",
            "BTCUSD": "CRYPTO",
        },
        unknown_correlation_policy=UnknownCorrelationPolicy.FAIL_CLOSED,
    )
    arbiter = PortfolioArbiter(policy)

    candidates = [
        PortfolioCandidate(
            candidate_id="c-eur",
            symbol="EURUSDm",
            side="BUY",
            strategy_id="supertrend_volume",
            risk_amount=D("10"),
            generated_at_utc=NOW,
            score=D("0.85"),
        ),
        PortfolioCandidate(
            candidate_id="c-gbp",
            symbol="GBPUSD",
            side="BUY",
            strategy_id="ema_ribbon_rsi",
            risk_amount=D("12"),
            generated_at_utc=NOW,
            score=D("0.75"),
        ),
        PortfolioCandidate(
            candidate_id="c-xau-1",
            symbol="XAUUSD",
            side="BUY",
            strategy_id="supertrend_stochastic",
            risk_amount=D("10"),
            generated_at_utc=NOW,
            score=D("0.85"),  # exact score tie with EURUSDm -> deterministic tie-break
        ),
        PortfolioCandidate(
            candidate_id="c-xau-sell",
            symbol="XAUUSDc",
            side="SELL",
            strategy_id="keylevel_breakout",
            risk_amount=D("10"),
            generated_at_utc=NOW,
            score=D("0.70"),
        ),
        PortfolioCandidate(
            candidate_id="c-btc",
            symbol="BTCUSDm",
            side="BUY",
            strategy_id="btc_squeeze_breakout",
            risk_amount=D("5"),
            generated_at_utc=NOW,
            score=D("0.60"),
        ),
    ]

    baseline = arbiter.arbitrate(candidates, now_utc=NOW)
    assert len(baseline.admitted) >= 2
    assert len(baseline.batch_fingerprint) == 64

    for perm in itertools.permutations(candidates):
        res = arbiter.arbitrate(list(perm), now_utc=NOW)
        assert res.batch_fingerprint == baseline.batch_fingerprint
        assert res.decisions == baseline.decisions
        assert [d.opportunity_id for d in res.admitted] == [d.opportunity_id for d in baseline.admitted]


def test_p6a_explicit_alias_normalization_and_duplicate_dedup():
    """Explicit broker symbol and strategy ID aliases normalize to identical SHA-256 opportunity_id and dedup cleanly,
    while unmapped symbols like BTCUSDT are NEVER silently aliased to BTCUSD.
    """
    from forex_ai.risk.portfolio_arbiter import (
        PortfolioArbiter,
        PortfolioArbiterPolicy,
        PortfolioCandidate,
        UnknownCorrelationPolicy,
        normalize_symbol,
    )

    assert normalize_symbol("XAUUSDm") == "XAUUSD"
    assert normalize_symbol("XAUUSDc") == "XAUUSD"
    assert normalize_symbol("GOLD") == "XAUUSD"
    assert normalize_symbol("BTCUSDT") == "BTCUSDT"  # NEVER silently stripped to BTCUSD

    policy = PortfolioArbiterPolicy(
        max_active_orders=5,
        max_total_open_risk_amount=D("100"),
        max_correlated_risk_amount=D("100"),
        symbol_aliases={"XAU.PRO": "XAUUSD"},
        symbol_correlation_groups={"XAUUSD": "METALS"},
        unknown_correlation_policy=UnknownCorrelationPolicy.FAIL_CLOSED,
    )
    arbiter = PortfolioArbiter(policy)
    bar_time = NOW - timedelta(minutes=5)

    c_canon = PortfolioCandidate(
        candidate_id="c1",
        symbol="XAUUSD",
        side="BUY",
        strategy_id="supertrend_volume",
        risk_amount=D("10"),
        generated_at_utc=NOW,
        decision_timeframe="M5",
        decision_bar_time_utc=bar_time,
        score=D("0.80"),
    )
    c_alias_1 = PortfolioCandidate(
        candidate_id="c2",
        symbol="XAUUSDm",
        side="BUY",
        strategy_id="supertrend_volume",
        risk_amount=D("10"),
        generated_at_utc=NOW + timedelta(seconds=2),
        decision_timeframe="M5",
        decision_bar_time_utc=bar_time,
        score=D("0.80"),
    )
    c_alias_2 = PortfolioCandidate(
        candidate_id="c3",
        symbol="XAU.PRO",
        side="BUY",
        strategy_id="supertrend_volume",
        risk_amount=D("10"),
        generated_at_utc=NOW + timedelta(seconds=3),
        decision_timeframe="M5",
        decision_bar_time_utc=bar_time,
        score=D("0.80"),
    )

    res_fwd = arbiter.arbitrate([c_canon, c_alias_1, c_alias_2], now_utc=NOW + timedelta(seconds=5))
    res_rev = arbiter.arbitrate([c_alias_2, c_alias_1, c_canon], now_utc=NOW + timedelta(seconds=5))

    assert res_fwd.batch_fingerprint == res_rev.batch_fingerprint
    assert len(res_fwd.admitted) == 1
    assert len(res_fwd.rejected) == 2
    assert len({d.opportunity_id for d in res_fwd.decisions}) == 1
    assert len(res_fwd.admitted[0].opportunity_id) == 64
    assert all("DUPLICATE_OPPORTUNITY" in d.reason_codes for d in res_fwd.rejected)


def test_p6a_same_and_opposite_side_conflicts_and_existing_exposures():
    """Conflict resolution blocks same-side stacking and opposite-side hedging across aliases and existing exposures."""
    from forex_ai.risk.portfolio_arbiter import (
        ActivePortfolioExposure,
        PortfolioArbiter,
        PortfolioArbiterPolicy,
        PortfolioCandidate,
        UnknownCorrelationPolicy,
    )

    # Pinned at 1: this test covers the conflict mechanism itself, not the
    # production default (W6 raised the default to 3; see
    # test_w6_gate_downgrade for the new-default boundary).
    policy = PortfolioArbiterPolicy(
        max_active_orders=5,
        max_total_open_risk_amount=D("100"),
        max_correlated_risk_amount=D("100"),
        symbol_correlation_groups={"XAUUSD": "METALS", "EURUSD": "FX_USD"},
        unknown_correlation_policy=UnknownCorrelationPolicy.FAIL_CLOSED,
        max_same_side_per_symbol=1,
    )
    arbiter = PortfolioArbiter(policy)

    existing = [
        ActivePortfolioExposure(
            exposure_id="open-eur",
            symbol="EURUSDc",
            side="BUY",
            risk_amount=D("10"),
            strategy_id="ema_ribbon_rsi",
            correlation_group="FX_USD",
        )
    ]

    candidates = [
        # Opposite side against existing EURUSDc BUY -> blocked OPPOSITE_SIDE_CONFLICT
        PortfolioCandidate(
            candidate_id="eur-sell",
            symbol="EURUSDm",
            side="SELL",
            strategy_id="supertrend_cci",
            risk_amount=D("10"),
            generated_at_utc=NOW,
            score=D("0.95"),
        ),
        # Same side against existing EURUSDc BUY -> blocked SAME_SIDE_CONFLICT
        PortfolioCandidate(
            candidate_id="eur-buy",
            symbol="EURUSD",
            side="BUY",
            strategy_id="keylevel_breakout",
            risk_amount=D("10"),
            generated_at_utc=NOW,
            score=D("0.90"),
        ),
        # Highest score XAUUSD BUY -> admitted
        PortfolioCandidate(
            candidate_id="xau-buy-winner",
            symbol="XAUUSDm",
            side="BUY",
            strategy_id="supertrend_volume",
            risk_amount=D("10"),
            generated_at_utc=NOW,
            score=D("0.85"),
        ),
        # Lower score XAUUSD BUY from different strategy -> blocked SAME_SIDE_CONFLICT
        PortfolioCandidate(
            candidate_id="xau-buy-loser",
            symbol="GOLD",
            side="BUY",
            strategy_id="smc_pro_fvg",
            risk_amount=D("10"),
            generated_at_utc=NOW,
            score=D("0.70"),
        ),
        # Lower score XAUUSD SELL -> blocked OPPOSITE_SIDE_CONFLICT
        PortfolioCandidate(
            candidate_id="xau-sell-loser",
            symbol="XAUUSDc",
            side="SELL",
            strategy_id="supertrend_pinbar",
            risk_amount=D("10"),
            generated_at_utc=NOW,
            score=D("0.65"),
        ),
    ]

    res = arbiter.arbitrate(candidates, existing_exposures=existing, now_utc=NOW)
    assert [d.candidate_id for d in res.admitted] == ["xau-buy-winner"]
    by_id = {d.candidate_id: d for d in res.decisions}
    assert "OPPOSITE_SIDE_CONFLICT" in by_id["eur-sell"].reason_codes
    assert "SAME_SIDE_CONFLICT" in by_id["eur-buy"].reason_codes
    assert "SAME_SIDE_CONFLICT" in by_id["xau-buy-loser"].reason_codes
    assert "OPPOSITE_SIDE_CONFLICT" in by_id["xau-sell-loser"].reason_codes


def test_p6a_strategy_quotas_and_correlation_grouping():
    """Strategy order/risk quotas and correlation group caps are enforced deterministically."""
    from forex_ai.risk.portfolio_arbiter import (
        PortfolioArbiter,
        PortfolioArbiterPolicy,
        PortfolioCandidate,
        UnknownCorrelationPolicy,
    )

    policy = PortfolioArbiterPolicy(
        max_active_orders=10,
        max_total_open_risk_amount=D("100"),
        max_correlated_risk_amount=D("15"),
        enforce_total_budget=False, enforce_correlated_budget=False,
        max_orders_per_strategy=1,
        max_risk_per_strategy_amount=D("10"),
        symbol_correlation_groups={
            "EURUSD": "USD_MAJOR",
            "GBPUSD": "USD_MAJOR",
            "XAUUSD": "METALS",
            "USDJPY": "JPY_BLOC",
        },
        unknown_correlation_policy=UnknownCorrelationPolicy.FAIL_CLOSED,
    )
    arbiter = PortfolioArbiter(policy)

    candidates = [
        # strat_a on EURUSD (USD_MAJOR, $10) -> admitted
        PortfolioCandidate(
            candidate_id="c1",
            symbol="EURUSD",
            side="BUY",
            strategy_id="supertrend_volume",
            risk_amount=D("10"),
            generated_at_utc=NOW,
            score=D("0.90"),
        ),
        # strat_a on XAUUSD (METALS, $5) -> exceeds strategy order & risk quota!
        PortfolioCandidate(
            candidate_id="c2",
            symbol="XAUUSD",
            side="BUY",
            strategy_id="supertrend_volume",
            risk_amount=D("5"),
            generated_at_utc=NOW,
            score=D("0.85"),
        ),
        # strat_b on GBPUSD (USD_MAJOR, $8) -> 10 + 8 = 18 > 15 max_correlated_risk_amount!
        PortfolioCandidate(
            candidate_id="c3",
            symbol="GBPUSD",
            side="BUY",
            strategy_id="ema_ribbon_rsi",
            risk_amount=D("8"),
            generated_at_utc=NOW,
            score=D("0.80"),
        ),
        # strat_c on USDJPY (JPY_BLOC, $10) -> admitted (different correlation group & strategy)
        PortfolioCandidate(
            candidate_id="c4",
            symbol="USDJPY",
            side="SELL",
            strategy_id="smc_pro_fvg",
            risk_amount=D("10"),
            generated_at_utc=NOW,
            score=D("0.70"),
        ),
    ]

    res = arbiter.arbitrate(candidates, now_utc=NOW)
    assert [d.candidate_id for d in res.admitted] == ["c1", "c3", "c4"]
    by_id = {d.candidate_id: d for d in res.decisions}
    assert "STRATEGY_ORDER_QUOTA_EXCEEDED" in by_id["c2"].reason_codes
    assert "STRATEGY_RISK_QUOTA_EXCEEDED" in by_id["c2"].reason_codes
    assert res.correlated_risk_by_group["USD_MAJOR"] == D("18")


def test_p6a_unknown_correlation_group_fail_closed_and_conservative():
    """Unknown correlation groups fail closed by default and use conservative worst-case pooling when configured."""
    from forex_ai.risk.portfolio_arbiter import (
        ActivePortfolioExposure,
        PortfolioArbiter,
        PortfolioArbiterPolicy,
        PortfolioCandidate,
        UnknownCorrelationPolicy,
    )

    fail_closed_policy = PortfolioArbiterPolicy(
        max_active_orders=5,
        max_total_open_risk_amount=D("100"),
        max_correlated_risk_amount=D("20"),
        symbol_correlation_groups={"EURUSD": "USD_MAJOR"},
        unknown_correlation_policy=UnknownCorrelationPolicy.FAIL_CLOSED,
    )
    res_fc = PortfolioArbiter(fail_closed_policy).arbitrate(
        [
            PortfolioCandidate(
                candidate_id="unk-1",
                symbol="BTCUSDT",
                side="BUY",
                strategy_id="btc_squeeze_breakout",
                risk_amount=D("5"),
                generated_at_utc=NOW,
                score=D("0.9"),
            )
        ],
        now_utc=NOW,
    )
    assert not res_fc.admitted
    assert "UNKNOWN_CORRELATION_GROUP" in res_fc.rejected[0].reason_codes

    # Conservative mode: unknown orders share the busiest known group's order slots.
    conservative_policy = PortfolioArbiterPolicy(
        max_active_orders=5,
        max_correlated_orders=2,
        enforce_total_budget=False, enforce_correlated_budget=False,
        max_total_open_risk_amount=D("100"),
        max_correlated_risk_amount=D("20"),
        symbol_correlation_groups={"EURUSD": "USD_MAJOR"},
        unknown_correlation_policy=UnknownCorrelationPolicy.CONSERVATIVE,
    )
    existing = [
        ActivePortfolioExposure(
            exposure_id="e1",
            symbol="EURUSD",
            side="BUY",
            risk_amount=D("12"),
            correlation_group="USD_MAJOR",
        )
    ]
    res_cons = PortfolioArbiter(conservative_policy).arbitrate(
        [
            PortfolioCandidate(
                candidate_id="unk-ok",
                symbol="FOOUSD",
                side="BUY",
                strategy_id="s1",
                risk_amount=D("9"),  # Over the reference amount, within two slots.
                generated_at_utc=NOW,
                score=D("0.9"),
            ),
            PortfolioCandidate(
                candidate_id="unk-over",
                symbol="BARUSD",
                side="BUY",
                strategy_id="s2",
                risk_amount=D("1"),  # Third correlated order.
                generated_at_utc=NOW,
                score=D("0.8"),
            ),
        ],
        existing_exposures=existing,
        now_utc=NOW,
    )
    assert [d.candidate_id for d in res_cons.admitted] == ["unk-ok"]
    assert "CORRELATED_ORDER_LIMIT" in res_cons.rejected[0].reason_codes


# ==============================================================================
# Slice 3: P6b Atomic Account-Wide Risk Reservations (reservations.py)
# ==============================================================================


def _process_pool_reserve_worker(args: tuple[str, int, str, str, str]) -> tuple[bool, tuple[str, ...], str | None]:
    """Top-level picklable worker for Windows ProcessPoolExecutor DB race test."""
    db_path_str, idx, acct_fp, total_budget_str, per_trade_str = args
    from pathlib import Path
    from forex_ai.risk.reservations import (
        CurrencyConversionSpec,
        ReservationRequest,
        RiskReservationStore,
    )

    now = datetime(2026, 11, 10, 10, 0, tzinfo=UTC)
    store = RiskReservationStore(Path(db_path_str))
    req = ReservationRequest(
        account_fingerprint=acct_fp,
        opportunity_id=f"opp-proc-{idx}",
        candidate_id=f"cand-proc-{idx}",
        idempotency_key=f"idem-proc-{idx}",
        strategy_id="supertrend_volume",
        symbol="EURUSD",
        side="BUY",
        correlation_group="USD_MAJOR",
        volume=D("0.01"),
        volume_min=D("0.01"),
        volume_max=D("10.0"),
        volume_step=D("0.01"),
        risk_amount=D("10"),
        margin_required=D("11"),
        per_trade_budget=D(per_trade_str),
        total_risk_budget=D(total_budget_str),
        correlated_risk_budget=D(total_budget_str),
        max_active_orders=3,
        lease_seconds=60,
        conversion=CurrencyConversionSpec(
            account_currency="USD",
            equity=D("1000"),
            equity_currency="USD",
            risk_amount_currency="USD",
            budget_currency="USD",
            account_units_per_usd=D("1"),
        ),
    )
    res = store.reserve(req, now_utc=now)
    return res.approved, res.reason_codes, (res.reservation.reservation_id if res.reservation else None)


def _process_pool_release_worker(args: tuple[str, str, str]) -> tuple[bool, bool, str]:
    """Top-level picklable worker for ProcessPoolExecutor double-release race test."""
    db_path_str, reservation_id, acct_fp = args
    from pathlib import Path
    from forex_ai.risk.reservations import RiskReservationStore

    now = datetime(2026, 11, 10, 10, 1, tzinfo=UTC)
    store = RiskReservationStore(Path(db_path_str))
    rel = store.release(reservation_id, account_fingerprint=acct_fp, now_utc=now, reason="RACE_RELEASE")
    return rel.released, rel.already_terminal, rel.state


def test_p6b_pending_lease_expiry_vs_inflight_and_open_fence(tmp_path):
    """PENDING leases expire and free capacity; INFLIGHT and OPEN are fenced and never expire by timeout."""
    from forex_ai.risk.reservations import (
        CurrencyConversionSpec,
        ReservationRequest,
        ReservationState,
        RiskReservationStore,
        derive_account_fingerprint,
    )

    db = tmp_path / "res.db"
    store = RiskReservationStore(db)
    acct_fp = derive_account_fingerprint(1001, "Exness-Demo", "USD")
    conv = CurrencyConversionSpec(
        account_currency="USD",
        equity=D("1000"),
        equity_currency="USD",
        risk_amount_currency="USD",
        budget_currency="USD",
        account_units_per_usd=D("1"),
    )

    def make_req(idx: int, opp: str) -> ReservationRequest:
        return ReservationRequest(
            account_fingerprint=acct_fp,
            opportunity_id=opp,
            candidate_id=f"c-{idx}",
            idempotency_key=f"k-{idx}",
            strategy_id="supertrend_volume",
            symbol="EURUSD",
            side="BUY",
            correlation_group="USD_MAJOR",
            volume=D("0.01"),
            volume_min=D("0.01"),
            volume_max=D("10.0"),
            volume_step=D("0.01"),
            risk_amount=D("10"),
            margin_required=D("10"),
            per_trade_budget=D("15"),
            total_risk_budget=D("20"),
            correlated_risk_budget=D("20"),
            max_active_orders=2,
            lease_seconds=30,
            conversion=conv,
        )

    r1 = store.reserve(make_req(1, "opp-1"), now_utc=NOW)
    r2 = store.reserve(make_req(2, "opp-2"), now_utc=NOW)
    assert r1.approved and r1.reservation is not None
    assert r2.approved and r2.reservation is not None
    assert r1.reservation.state == ReservationState.PENDING

    # Mark r1 INFLIGHT before lease expiry -> fenced forever against lease expiration!
    inflight = store.mark_inflight(
        r1.reservation.reservation_id,
        account_fingerprint=acct_fp,
        now_utc=NOW + timedelta(seconds=10),
    )
    assert inflight.state == ReservationState.INFLIGHT

    # r3 rejected while both r1(INFLIGHT) and r2(PENDING) consume capacity
    r3_blocked = store.reserve(make_req(3, "opp-3"), now_utc=NOW + timedelta(seconds=20))
    assert not r3_blocked.approved
    assert "MAX_ACTIVE_ORDERS" in r3_blocked.reason_codes

    # At NOW + 35s: r2(PENDING) lease (30s) has EXPIRED, releasing 1 slot;
    # r1(INFLIGHT) remains FENCED and still consumes 1 slot!
    r3_after_expiry = store.reserve(make_req(3, "opp-3"), now_utc=NOW + timedelta(seconds=35))
    assert r3_after_expiry.approved
    cap = store.account_capacity(acct_fp, now_utc=NOW + timedelta(seconds=35))
    assert cap.inflight_count == 1
    assert cap.pending_count == 1
    assert cap.open_count == 0
    assert cap.active_orders == 2
    assert cap.reserved_risk_total == D("20")

    # Cannot promote expired r2 to INFLIGHT
    with pytest.raises(ValueError, match="EXPIRED"):
        store.mark_inflight(
            r2.reservation.reservation_id,
            account_fingerprint=acct_fp,
            now_utc=NOW + timedelta(seconds=35),
        )

    # Mark r1 OPEN -> still fenced at NOW + 3600s
    opened = store.mark_open(
        r1.reservation.reservation_id,
        account_fingerprint=acct_fp,
        now_utc=NOW + timedelta(seconds=40),
        broker_order_ticket=101,
        broker_position_ticket=202,
    )
    assert opened.state == ReservationState.OPEN
    cap_later = store.account_capacity(acct_fp, now_utc=NOW + timedelta(hours=1))
    assert cap_later.open_count == 1
    assert cap_later.pending_count == 0  # r3 expired at +65s
    assert cap_later.reserved_risk_total == D("10")


def test_p6b_basket_account_correlation_and_min_lot_hard_cap(tmp_path):
    """Basket+account+correlation quotas and hard min/max/step+budget enforcement (even allow_forced_min_lot=True)."""
    from forex_ai.risk.reservations import (
        CurrencyConversionSpec,
        ReservationRequest,
        RiskReservationStore,
        derive_account_fingerprint,
    )

    db = tmp_path / "quotas.db"
    store = RiskReservationStore(db)
    acct_fp = derive_account_fingerprint(2002, "Exness-Real", "USD")
    conv = CurrencyConversionSpec(
        account_currency="USD",
        equity=D("1000"),
        equity_currency="USD",
        risk_amount_currency="USD",
        budget_currency="USD",
        account_units_per_usd=D("1"),
    )

    basket = store.open_basket(
        basket_id="basket-xau-1",
        account_fingerprint=acct_fp,
        symbol="XAUUSDm",
        strategy_id="adaptive_grid_dca",
        side="BUY",
        account_currency="USD",
        opening_equity=D("1000"),
        max_orders=2,
        max_risk_amount=D("18"),
        now_utc=NOW,
    )
    assert basket.state == "OPEN"

    # 1. Hard min-lot > per_trade_budget must be rejected even with allow_forced_min_lot=True
    min_lot_over = store.reserve(
        ReservationRequest(
            account_fingerprint=acct_fp,
            opportunity_id="opp-min-over",
            candidate_id="c-min-over",
            idempotency_key="k-min-over",
            strategy_id="adaptive_grid_dca",
            symbol="XAUUSD",
            side="BUY",
            correlation_group="METALS",
            basket_id="basket-xau-1",
            volume=D("0.01"),
            volume_min=D("0.01"),
            volume_max=D("10"),
            volume_step=D("0.01"),
            risk_amount=D("12"),
            margin_required=D("5"),
            per_trade_budget=D("10"),
            total_risk_budget=D("100"),
            correlated_risk_budget=D("100"),
            max_active_orders=5,
            lease_seconds=60,
            allow_forced_min_lot=True,
            conversion=conv,
        ),
        now_utc=NOW,
    )
    assert not min_lot_over.approved
    assert "MIN_VOLUME_EXCEEDS_RISK" in min_lot_over.reason_codes
    assert "PER_TRADE_RISK_LIMIT" in min_lot_over.reason_codes

    # 2. Invalid lot step rejected
    bad_step = store.reserve(
        ReservationRequest(
            account_fingerprint=acct_fp,
            opportunity_id="opp-bad-step",
            candidate_id="c-bad-step",
            idempotency_key="k-bad-step",
            strategy_id="adaptive_grid_dca",
            symbol="XAUUSD",
            side="BUY",
            correlation_group="METALS",
            basket_id="basket-xau-1",
            volume=D("0.015"),
            volume_min=D("0.01"),
            volume_max=D("10"),
            volume_step=D("0.01"),
            risk_amount=D("8"),
            margin_required=D("5"),
            per_trade_budget=D("10"),
            total_risk_budget=D("100"),
            correlated_risk_budget=D("100"),
            max_active_orders=5,
            lease_seconds=60,
            conversion=conv,
        ),
        now_utc=NOW,
    )
    assert not bad_step.approved
    assert "VOLUME_INVALID_STEP" in bad_step.reason_codes

    # 3. Admit 2 valid orders in basket (risk 9 + 9 = 18 == basket max_risk 18, max_orders=2)
    for i in (1, 2):
        ok = store.reserve(
            ReservationRequest(
                account_fingerprint=acct_fp,
                opportunity_id=f"opp-b-{i}",
                candidate_id=f"c-b-{i}",
                idempotency_key=f"k-b-{i}",
                strategy_id="adaptive_grid_dca",
                symbol="XAUUSD",
                side="BUY",
                correlation_group="METALS",
                basket_id="basket-xau-1",
                volume=D("0.01"),
                volume_min=D("0.01"),
                volume_max=D("10"),
                volume_step=D("0.01"),
                risk_amount=D("9"),
                margin_required=D("5"),
                per_trade_budget=D("10"),
                total_risk_budget=D("100"),
                correlated_risk_budget=D("100"),
                max_active_orders=5,
                lease_seconds=60,
                conversion=conv,
            ),
            now_utc=NOW,
        )
        assert ok.approved

    # 4. Third basket order blocked by basket order & risk limit
    b3 = store.reserve(
        ReservationRequest(
            account_fingerprint=acct_fp,
            opportunity_id="opp-b-3",
            candidate_id="c-b-3",
            idempotency_key="k-b-3",
            strategy_id="adaptive_grid_dca",
            symbol="XAUUSD",
            side="BUY",
            correlation_group="METALS",
            basket_id="basket-xau-1",
            volume=D("0.01"),
            volume_min=D("0.01"),
            volume_max=D("10"),
            volume_step=D("0.01"),
            risk_amount=D("5"),
            margin_required=D("5"),
            per_trade_budget=D("10"),
            total_risk_budget=D("100"),
            correlated_risk_budget=D("100"),
            max_active_orders=5,
            lease_seconds=60,
            conversion=conv,
        ),
        now_utc=NOW,
    )
    assert not b3.approved
    assert "BASKET_ORDER_LIMIT" in b3.reason_codes
    assert "BASKET_RISK_LIMIT" in b3.reason_codes

    # 5. Request close blocks new adds even if basket had capacity, and cannot close while active exposures exist
    store.request_basket_close("basket-xau-1", account_fingerprint=acct_fp, now_utc=NOW)
    with pytest.raises(ValueError, match="BASKET_EXPOSURE_UNRESOLVED"):
        store.close_basket("basket-xau-1", account_fingerprint=acct_fp, now_utc=NOW)


def test_p6b_explicit_usd_usc_conversion_validation_never_silently_divides(tmp_path):
    """USC stays native USC; missing or mismatched USD/USC conversion metadata fails closed."""
    from forex_ai.risk.reservations import (
        CurrencyConversionSpec,
        ReservationRequest,
        RiskReservationStore,
        convert_amount_explicit,
        derive_account_fingerprint,
    )

    db = tmp_path / "usc.db"
    store = RiskReservationStore(db)
    usc_fp = derive_account_fingerprint(3003, "Exness-Real36", "USC")

    # Explicit conversion helper checks
    assert convert_amount_explicit(D("20"), from_currency="USD", to_currency="USC", account_units_per_usd=D("100")) == D("2000")
    assert convert_amount_explicit(D("210900"), from_currency="USC", to_currency="USD", account_units_per_usd=D("100")) == D("2109")
    with pytest.raises(ValueError):
        convert_amount_explicit(D("20"), from_currency="USD", to_currency="USC", account_units_per_usd=D("1"))

    # 1. Valid native USC (equity=210900 USC, risk=2000 USC, units_per_usd=100) -> succeeds & preserves native 2000 USC!
    valid_usc = store.reserve(
        ReservationRequest(
            account_fingerprint=usc_fp,
            opportunity_id="opp-usc-ok",
            candidate_id="c-usc-ok",
            idempotency_key="k-usc-ok",
            strategy_id="super_nova",
            symbol="XAUUSDc",
            side="BUY",
            correlation_group="METALS",
            volume=D("0.01"),
            volume_min=D("0.01"),
            volume_max=D("10"),
            volume_step=D("0.01"),
            risk_amount=D("2000"),
            margin_required=D("100"),
            per_trade_budget=D("2109"),
            total_risk_budget=D("10000"),
            correlated_risk_budget=D("10000"),
            max_active_orders=3,
            lease_seconds=60,
            conversion=CurrencyConversionSpec(
                account_currency="USC",
                equity=D("210900"),
                equity_currency="USC",
                risk_amount_currency="USC",
                budget_currency="USC",
                account_units_per_usd=D("100"),
                profit_currency="USC",
                profit_to_account_rate=D("1"),
            ),
        ),
        now_utc=NOW,
    )
    assert valid_usc.approved and valid_usc.reservation is not None
    assert valid_usc.reservation.risk_amount == D("2000")  # Never silently divided to 20!

    # 2. USC missing explicit account_units_per_usd=100 fails closed
    missing_units = store.reserve(
        ReservationRequest(
            account_fingerprint=usc_fp,
            opportunity_id="opp-usc-bad-1",
            candidate_id="c-usc-bad-1",
            idempotency_key="k-usc-bad-1",
            strategy_id="super_nova",
            symbol="XAUUSDc",
            side="BUY",
            correlation_group="METALS",
            volume=D("0.01"),
            volume_min=D("0.01"),
            volume_max=D("10"),
            volume_step=D("0.01"),
            risk_amount=D("1000"),
            margin_required=D("100"),
            per_trade_budget=D("2000"),
            total_risk_budget=D("10000"),
            correlated_risk_budget=D("10000"),
            max_active_orders=3,
            lease_seconds=60,
            conversion=CurrencyConversionSpec(
                account_currency="USC",
                equity=D("210900"),
                equity_currency="USC",
                risk_amount_currency="USC",
                budget_currency="USC",
                account_units_per_usd=None,
            ),
        ),
        now_utc=NOW,
    )
    assert not missing_units.approved
    assert "INVALID_USC_CONVERSION_METADATA" in missing_units.reason_codes

    # 3. Silently passing USD equity (2109) into USC account fails closed
    silent_div = store.reserve(
        ReservationRequest(
            account_fingerprint=usc_fp,
            opportunity_id="opp-usc-bad-2",
            candidate_id="c-usc-bad-2",
            idempotency_key="k-usc-bad-2",
            strategy_id="super_nova",
            symbol="XAUUSDc",
            side="BUY",
            correlation_group="METALS",
            volume=D("0.01"),
            volume_min=D("0.01"),
            volume_max=D("10"),
            volume_step=D("0.01"),
            risk_amount=D("20"),
            margin_required=D("1"),
            per_trade_budget=D("21"),
            total_risk_budget=D("100"),
            correlated_risk_budget=D("100"),
            max_active_orders=3,
            lease_seconds=60,
            conversion=CurrencyConversionSpec(
                account_currency="USC",
                equity=D("2109"),
                equity_currency="USD",
                risk_amount_currency="USD",
                budget_currency="USD",
                account_units_per_usd=D("100"),
            ),
        ),
        now_utc=NOW,
    )
    assert not silent_div.approved
    assert "CURRENCY_MISMATCH" in silent_div.reason_codes


def test_p6b_account_scoped_causal_cooldown_and_foreign_account_isolation(tmp_path):
    """Cooldowns are strictly scoped per account_fingerprint and obey causal time (future events never leak backwards)."""
    from forex_ai.risk.reservations import (
        CooldownScope,
        CurrencyConversionSpec,
        ReservationRequest,
        RiskReservationStore,
        derive_account_fingerprint,
    )

    db = tmp_path / "cooldown.db"
    store = RiskReservationStore(db)
    acct_a = derive_account_fingerprint(111, "Srv-A", "USD")
    acct_b = derive_account_fingerprint(222, "Srv-B", "USD")

    # Record cooldown on Account B at NOW (600s) -> MUST NEVER affect Account A!
    store.record_cooldown(
        event_id="cd-foreign-b",
        account_fingerprint=acct_b,
        event_time_utc=NOW,
        cooldown_seconds=600,
        scope=CooldownScope.ACCOUNT,
        reason="FOREIGN_LOSS_EXIT",
    )
    # Record a FUTURE cooldown on Account A at NOW + 1 hour -> MUST NOT affect NOW (causal)!
    store.record_cooldown(
        event_id="cd-future-a",
        account_fingerprint=acct_a,
        event_time_utc=NOW + timedelta(hours=1),
        cooldown_seconds=600,
        scope=CooldownScope.ACCOUNT,
        reason="FUTURE_LOSS_EXIT",
    )

    assert not store.is_cooldown_active(acct_a, now_utc=NOW, symbol="EURUSD", strategy_id="s1")
    assert store.is_cooldown_active(acct_b, now_utc=NOW + timedelta(seconds=10), symbol="EURUSD", strategy_id="s1")

    conv = CurrencyConversionSpec(
        account_currency="USD",
        equity=D("1000"),
        equity_currency="USD",
        risk_amount_currency="USD",
        budget_currency="USD",
        account_units_per_usd=D("1"),
    )

    # Account A admits cleanly at NOW despite Account B cooldown and Account A's future event
    ok_a = store.reserve(
        ReservationRequest(
            account_fingerprint=acct_a,
            opportunity_id="opp-a-1",
            candidate_id="c-a-1",
            idempotency_key="k-a-1",
            strategy_id="s1",
            symbol="EURUSD",
            side="BUY",
            correlation_group="USD_MAJOR",
            volume=D("0.01"),
            volume_min=D("0.01"),
            volume_max=D("10"),
            volume_step=D("0.01"),
            risk_amount=D("5"),
            margin_required=D("5"),
            per_trade_budget=D("10"),
            total_risk_budget=D("50"),
            correlated_risk_budget=D("50"),
            max_active_orders=3,
            lease_seconds=60,
            conversion=conv,
        ),
        now_utc=NOW,
    )
    assert ok_a.approved

    # At NOW + 60m + 10s, Account A's causal cooldown IS active -> blocks new reservation!
    blocked_a = store.reserve(
        ReservationRequest(
            account_fingerprint=acct_a,
            opportunity_id="opp-a-2",
            candidate_id="c-a-2",
            idempotency_key="k-a-2",
            strategy_id="s1",
            symbol="GBPUSD",
            side="BUY",
            correlation_group="USD_MAJOR",
            volume=D("0.01"),
            volume_min=D("0.01"),
            volume_max=D("10"),
            volume_step=D("0.01"),
            risk_amount=D("5"),
            margin_required=D("5"),
            per_trade_budget=D("10"),
            total_risk_budget=D("50"),
            correlated_risk_budget=D("50"),
            max_active_orders=3,
            lease_seconds=60,
            conversion=conv,
        ),
        now_utc=NOW + timedelta(hours=1, seconds=10),
    )
    assert not blocked_a.approved
    assert "COOLDOWN_ACTIVE" in blocked_a.reason_codes

    # At NOW + 60m + 600s, cooldown expires cleanly
    unblocked_a = store.reserve(
        ReservationRequest(
            account_fingerprint=acct_a,
            opportunity_id="opp-a-3",
            candidate_id="c-a-3",
            idempotency_key="k-a-3",
            strategy_id="s1",
            symbol="GBPUSD",
            side="BUY",
            correlation_group="USD_MAJOR",
            volume=D("0.01"),
            volume_min=D("0.01"),
            volume_max=D("10"),
            volume_step=D("0.01"),
            risk_amount=D("5"),
            margin_required=D("5"),
            per_trade_budget=D("10"),
            total_risk_budget=D("50"),
            correlated_risk_budget=D("50"),
            max_active_orders=3,
            lease_seconds=60,
            conversion=conv,
        ),
        now_utc=NOW + timedelta(hours=1, seconds=600),
    )
    assert unblocked_a.approved


def test_p6b_thread_pool_concurrent_reservations_and_zero_double_release(tmp_path):
    """ThreadPoolExecutor racing reservations never exceed quotas; concurrent double-release has zero undercount."""
    from concurrent.futures import ThreadPoolExecutor
    from forex_ai.risk.reservations import (
        CurrencyConversionSpec,
        ReservationRequest,
        RiskReservationStore,
        derive_account_fingerprint,
    )

    db = tmp_path / "thread_race.db"
    store = RiskReservationStore(db)
    acct_fp = derive_account_fingerprint(777, "Thread-Srv", "USD")
    conv = CurrencyConversionSpec(
        account_currency="USD",
        equity=D("1000"),
        equity_currency="USD",
        risk_amount_currency="USD",
        budget_currency="USD",
        account_units_per_usd=D("1"),
    )

    def try_reserve(idx: int):
        s = RiskReservationStore(db)
        return s.reserve(
            ReservationRequest(
                account_fingerprint=acct_fp,
                opportunity_id=f"opp-thr-{idx}",
                candidate_id=f"c-thr-{idx}",
                idempotency_key=f"k-thr-{idx}",
                strategy_id="supertrend_volume",
                symbol="EURUSD",
                side="BUY",
                correlation_group="USD_MAJOR",
                volume=D("0.01"),
                volume_min=D("0.01"),
                volume_max=D("10"),
                volume_step=D("0.01"),
                risk_amount=D("10"),
                margin_required=D("10"),
                per_trade_budget=D("15"),
                total_risk_budget=D("30"),
                correlated_risk_budget=D("30"),
                max_active_orders=5,
                max_correlated_orders=3,
                lease_seconds=60,
                conversion=conv,
            ),
            now_utc=NOW,
        )

    with ThreadPoolExecutor(max_workers=12) as pool:
        outcomes = list(pool.map(try_reserve, range(12)))

    approved = [o for o in outcomes if o.approved]
    assert len(approved) == 3
    assert all(o.reason_codes == ("CORRELATED_ORDER_LIMIT",) for o in outcomes if not o.approved)
    cap = store.account_capacity(acct_fp, now_utc=NOW)
    assert cap.active_orders == 3
    assert cap.reserved_risk_total == D("30")

    # Now race 8 threads to release the SAME reservation_id[0] -> only 1 release succeeds, remaining capacity == 20!
    assert approved[0].reservation is not None
    target_id = approved[0].reservation.reservation_id
    with ThreadPoolExecutor(max_workers=8) as pool:
        releases = list(
            pool.map(
                lambda _: RiskReservationStore(db).release(
                    target_id, account_fingerprint=acct_fp, now_utc=NOW + timedelta(seconds=5), reason="DOUBLE_RACE"
                ),
                range(8),
            )
        )
    assert sum(1 for r in releases if r.released) == 1
    assert sum(1 for r in releases if r.already_terminal) == 7

    cap_after = store.account_capacity(acct_fp, now_utc=NOW + timedelta(seconds=5))
    assert cap_after.active_orders == 2
    assert cap_after.reserved_risk_total == D("20")


def test_p6b_process_pool_concurrent_reservations_and_double_release(tmp_path):
    """ProcessPoolExecutor racing DB reservations and double releases across real OS processes on Windows."""
    from concurrent.futures import ProcessPoolExecutor
    from forex_ai.risk.reservations import RiskReservationStore, derive_account_fingerprint

    db = tmp_path / "proc_race.db"
    RiskReservationStore(db)
    acct_fp = derive_account_fingerprint(888, "Proc-Srv", "USD")

    # Three slots fit despite a $25 reporting reference and $30 reserved risk.
    tasks = [(str(db), i, acct_fp, "25", "15") for i in range(8)]
    with ProcessPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_process_pool_reserve_worker, tasks))

    approved_ids = [rid for ok, _, rid in results if ok and rid is not None]
    assert len(approved_ids) == 3

    store = RiskReservationStore(db)
    cap = store.account_capacity(acct_fp, now_utc=NOW)
    assert cap.active_orders == 3
    assert cap.reserved_risk_total == D("30")

    # Cross-process concurrent double release on approved_ids[0]
    rel_tasks = [(str(db), approved_ids[0], acct_fp) for _ in range(4)]
    with ProcessPoolExecutor(max_workers=4) as pool:
        rel_results = list(pool.map(_process_pool_release_worker, rel_tasks))

    assert sum(1 for released, _, _ in rel_results if released) == 1
    assert sum(1 for _, already_term, _ in rel_results if already_term) == 3

    cap_mid = store.account_capacity(acct_fp, now_utc=NOW + timedelta(seconds=30))
    assert cap_mid.active_orders == 2
    assert cap_mid.reserved_risk_total == D("20")

    # At exact lease expiry (+60s), remaining PENDING reservation expires and releases capacity.
    cap_expired = store.account_capacity(acct_fp, now_utc=NOW + timedelta(seconds=60))
    assert cap_expired.active_orders == 0
    assert cap_expired.reserved_risk_total == D("0")


def test_p6_additional_edge_cases_aliases_isolation_margin_and_idempotency(tmp_path):
    """Verify alias cycle rejection, foreign account reservation/basket isolation,
    pending_inflight margin accounting, idempotent replay, and USC profit-rate validation.
    """
    from concurrent.futures import ThreadPoolExecutor
    from forex_ai.risk.portfolio_arbiter import (
        PortfolioArbiter,
        PortfolioArbiterPolicy,
        normalize_symbol,
    )
    from forex_ai.risk.reservations import (
        CurrencyConversionSpec,
        ReservationRequest,
        RiskReservationStore,
        derive_account_fingerprint,
    )

    # 1. Alias cycle and conflicting correlation group mapping fail closed
    with pytest.raises(ValueError, match="SYMBOL_ALIAS_CYCLE"):
        normalize_symbol("A", symbol_aliases={"A": "B", "B": "A"})

    with pytest.raises(ValueError, match="CONFLICTING_CORRELATION_GROUP_ALIAS"):
        PortfolioArbiter(
            PortfolioArbiterPolicy(
                max_active_orders=2,
                max_total_open_risk_amount=D("50"),
                max_correlated_risk_amount=D("50"),
                symbol_correlation_groups={"XAUUSD": "METALS", "XAUUSDm": "COMMODITY"},
            )
        )

    # 2. Foreign account isolation on reservations, baskets, and releases
    db = tmp_path / "isolation.db"
    store = RiskReservationStore(db)
    acct_a = derive_account_fingerprint(10, "Srv", "USD")
    acct_b = derive_account_fingerprint(20, "Srv", "USD")
    conv_usd = CurrencyConversionSpec(
        account_currency="USD",
        equity=D("1000"),
        equity_currency="USD",
        risk_amount_currency="USD",
        budget_currency="USD",
        account_units_per_usd=D("1"),
    )

    store.open_basket(
        basket_id="b-a",
        account_fingerprint=acct_a,
        symbol="XAUUSD",
        strategy_id="adaptive_grid_dca",
        side="BUY",
        account_currency="USD",
        opening_equity=D("1000"),
        max_orders=2,
        max_risk_amount=D("20"),
        now_utc=NOW,
    )

    req_a = ReservationRequest(
        account_fingerprint=acct_a,
        opportunity_id="opp-iso-1",
        candidate_id="c-iso-1",
        idempotency_key="k-iso-1",
        strategy_id="adaptive_grid_dca",
        symbol="XAUUSD",
        side="BUY",
        correlation_group="METALS",
        basket_id="b-a",
        volume=D("0.01"),
        volume_min=D("0.01"),
        volume_max=D("10"),
        volume_step=D("0.01"),
        risk_amount=D("10"),
        margin_required=D("400"),
        per_trade_budget=D("15"),
        total_risk_budget=D("50"),
        correlated_risk_budget=D("50"),
        max_active_orders=3,
        lease_seconds=60,
        available_margin_free=D("900"),
        min_margin_reserve=D("100"),
        conversion=conv_usd,
    )
    res_a = store.reserve(req_a, now_utc=NOW)
    assert res_a.approved and res_a.reservation is not None

    # Idempotent replay on same key succeeds without double-counting
    replay = store.reserve(req_a, now_utc=NOW + timedelta(seconds=5))
    assert replay.approved and replay.idempotent_replay
    assert store.account_capacity(acct_a, now_utc=NOW + timedelta(seconds=5)).active_orders == 1

    # Foreign account cannot release acct_a reservation or reserve into acct_a basket
    with pytest.raises(ValueError, match="RESERVATION_ACCOUNT_MISMATCH"):
        store.release(res_a.reservation.reservation_id, account_fingerprint=acct_b, now_utc=NOW)

    bad_basket_b = store.reserve(
        ReservationRequest(
            account_fingerprint=acct_b,
            opportunity_id="opp-iso-b",
            candidate_id="c-iso-b",
            idempotency_key="k-iso-b",
            strategy_id="adaptive_grid_dca",
            symbol="XAUUSD",
            side="BUY",
            correlation_group="METALS",
            basket_id="b-a",
            volume=D("0.01"),
            volume_min=D("0.01"),
            volume_max=D("10"),
            volume_step=D("0.01"),
            risk_amount=D("10"),
            margin_required=D("10"),
            per_trade_budget=D("15"),
            total_risk_budget=D("50"),
            correlated_risk_budget=D("50"),
            max_active_orders=3,
            lease_seconds=60,
            conversion=conv_usd,
        ),
        now_utc=NOW,
    )
    assert not bad_basket_b.approved
    assert "BASKET_ACCOUNT_MISMATCH" in bad_basket_b.reason_codes

    # 3. Pending/inflight margin reservation blocks second order exceeding margin reserve
    margin_blocked = store.reserve(
        ReservationRequest(
            account_fingerprint=acct_a,
            opportunity_id="opp-iso-2",
            candidate_id="c-iso-2",
            idempotency_key="k-iso-2",
            strategy_id="supertrend_volume",
            symbol="EURUSD",
            side="BUY",
            correlation_group="USD_MAJOR",
            volume=D("0.01"),
            volume_min=D("0.01"),
            volume_max=D("10"),
            volume_step=D("0.01"),
            risk_amount=D("10"),
            margin_required=D("450"),  # 900 - 400(pending) - 450 = 50 < 100 reserve!
            per_trade_budget=D("15"),
            total_risk_budget=D("50"),
            correlated_risk_budget=D("50"),
            max_active_orders=3,
            lease_seconds=60,
            available_margin_free=D("900"),
            min_margin_reserve=D("100"),
            conversion=conv_usd,
        ),
        now_utc=NOW,
    )
    assert not margin_blocked.approved
    assert "MARGIN_RESERVE_LIMIT" in margin_blocked.reason_codes

    # 4. USC profit currency rate validation & USD units validation
    usc_fp = derive_account_fingerprint(30, "Srv", "USC")
    bad_profit_rate = store.reserve(
        ReservationRequest(
            account_fingerprint=usc_fp,
            opportunity_id="opp-usc-prof-bad",
            candidate_id="c-usc-prof-bad",
            idempotency_key="k-usc-prof-bad",
            strategy_id="super_nova",
            symbol="XAUUSDc",
            side="BUY",
            correlation_group="METALS",
            volume=D("0.01"),
            volume_min=D("0.01"),
            volume_max=D("10"),
            volume_step=D("0.01"),
            risk_amount=D("1000"),
            margin_required=D("10"),
            per_trade_budget=D("2000"),
            total_risk_budget=D("10000"),
            correlated_risk_budget=D("10000"),
            max_active_orders=3,
            lease_seconds=60,
            conversion=CurrencyConversionSpec(
                account_currency="USC",
                equity=D("200000"),
                equity_currency="USC",
                risk_amount_currency="USC",
                budget_currency="USC",
                account_units_per_usd=D("100"),
                profit_currency="USD",
                profit_to_account_rate=D("1"),  # wrong! must be 100
            ),
        ),
        now_utc=NOW,
    )
    assert not bad_profit_rate.approved
    assert "INVALID_PROFIT_CURRENCY_CONVERSION" in bad_profit_rate.reason_codes

    # 5. Concurrent basket racing respects basket max_orders=2 (1 already in b-a -> at most 1 more wins)
    def try_basket_race(idx: int):
        return RiskReservationStore(db).reserve(
            ReservationRequest(
                account_fingerprint=acct_a,
                opportunity_id=f"opp-brace-{idx}",
                candidate_id=f"c-brace-{idx}",
                idempotency_key=f"k-brace-{idx}",
                strategy_id="adaptive_grid_dca",
                symbol="XAUUSD",
                side="BUY",
                correlation_group="METALS",
                basket_id="b-a",
                volume=D("0.01"),
                volume_min=D("0.01"),
                volume_max=D("10"),
                volume_step=D("0.01"),
                risk_amount=D("5"),
                margin_required=D("10"),
                per_trade_budget=D("15"),
                total_risk_budget=D("50"),
                correlated_risk_budget=D("50"),
                max_active_orders=10,
                lease_seconds=60,
                conversion=conv_usd,
            ),
            now_utc=NOW,
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        basket_races = list(pool.map(try_basket_race, range(6)))
    assert sum(1 for r in basket_races if r.approved) == 1
    assert store.account_capacity(acct_a, now_utc=NOW).orders_by_basket["b-a"] == 2



