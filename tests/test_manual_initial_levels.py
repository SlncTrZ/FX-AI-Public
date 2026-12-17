"""Pure planner tests for manual initial SL/TP geometry (offline).

Wing: code | Topic: manual-initial-levels | Updated: 2026-12-17 14:25
"""
from decimal import Decimal as D

import pytest

from forex_ai.execution.manual_initial_levels import plan_levels

STEP = D("0.1")


def buy_kwargs(*, entry=D("100"), sl=D("0"), tp=D("0"), bid=D("100"),
               ask=D("100.2"), step=STEP, min_distance=D("0"),
               risk_per_trade=D("100"), loss_at=None):
    if loss_at is None:
        def loss_at(price):
            return (entry - price) * D("100") + D("2")
    return dict(buy=True, entry=entry, sl=sl, tp=tp, bid=bid, ask=ask,
                step=step, min_distance=min_distance,
                risk_per_trade=risk_per_trade, loss_at=loss_at)


def sell_kwargs(*, entry=D("100"), sl=D("0"), tp=D("0"), bid=D("99.8"),
                ask=D("100"), step=STEP, min_distance=D("0"),
                risk_per_trade=D("100"), loss_at=None):
    if loss_at is None:
        def loss_at(price):
            return (price - entry) * D("100") + D("2")
    return dict(buy=False, entry=entry, sl=sl, tp=tp, bid=bid, ask=ask,
                step=step, min_distance=min_distance,
                risk_per_trade=risk_per_trade, loss_at=loss_at)


def test_buy_both_missing_uses_half_risk_budget_costs_and_grid():
    # max_loss = 50; all-in loss = (100 - stop) * 100 + 2.
    # 99.6 -> 42 valid, 99.5 -> 52 over budget, so furthest valid is 99.6.
    sl, tp = plan_levels(**buy_kwargs(ask=D("100.2")))
    assert sl == D("99.6")
    assert tp == D("100.8")  # 2R of original entry-stop
    assert sl % STEP == 0
    assert tp % STEP == 0


def test_sell_both_missing_is_exact_mirror():
    # Nearest quote-valid grid stop is 100.1. max_loss=50:
    # 100.4 -> 42 valid, 100.5 -> 52 over budget.
    sl, tp = plan_levels(**sell_kwargs())
    assert sl == D("100.4")
    assert tp == D("99.2")
    assert sl % STEP == 0
    assert tp % STEP == 0


def test_exact_half_risk_boundary_is_inclusive_for_both_sides():
    buy_loss = lambda price: (D("100") - price) * D("100") + D("2")
    sl, tp = plan_levels(**buy_kwargs(risk_per_trade=D("104"), loss_at=buy_loss))
    assert sl == D("99.5")  # loss exactly 50.0 + 2 = 52 = 0.5 * 104
    assert tp == D("101.0")

    sell_loss = lambda price: (price - D("100")) * D("100") + D("2")
    sl, tp = plan_levels(**sell_kwargs(risk_per_trade=D("104"), loss_at=sell_loss))
    assert sl == D("100.5")
    assert tp == D("99.0")


def test_min_distance_can_eliminate_stops_otherwise_within_risk_budget():
    # BUY bid is 98; min_distance=0.5 requires SL <= 97.5, where the
    # all-in loss is 252 > half of risk 470 (235). Without min_distance the
    # 97.7 grid stop (loss 232) is valid, proving the broker floor binds.
    with pytest.raises(ValueError):
        plan_levels(**buy_kwargs(
            bid=D("98"), ask=D("98.2"), min_distance=D("0.5"),
            risk_per_trade=D("470"),
        ))
    sl, tp = plan_levels(**buy_kwargs(
        bid=D("98"), ask=D("98.2"), min_distance=D("0"),
        risk_per_trade=D("470"),
    ))
    assert sl == D("97.7")
    assert tp == D("104.6")

    # SELL ask is 100; min_distance=0.5 requires SL >= 100.5, where loss is
    # 52 > half of risk 40 (20). Without min_distance 100.1 (loss 12) is valid.
    with pytest.raises(ValueError):
        plan_levels(**sell_kwargs(
            bid=D("99.8"), ask=D("100"), min_distance=D("0.5"),
            risk_per_trade=D("40"),
        ))
    sl, tp = plan_levels(**sell_kwargs(
        bid=D("99.8"), ask=D("100"), min_distance=D("0"),
        risk_per_trade=D("40"),
    ))
    assert sl == D("100.1")
    assert tp == D("99.8")


def test_existing_protective_sl_with_missing_tp_is_preserved_exact_without_loss_call():
    def forbidden(_price):
        raise AssertionError("loss_at must not be called when SL exists")

    sl_in = D("99.30")
    sl, tp = plan_levels(**buy_kwargs(
        sl=sl_in, bid=D("100"), ask=D("100.2"), risk_per_trade=D("0"),
        loss_at=forbidden,
    ))
    assert sl is sl_in
    assert tp == D("101.40")  # 100 + 2 * (100 - 99.30)

    sl_in = D("100.70")
    sl, tp = plan_levels(**sell_kwargs(
        sl=sl_in, bid=D("99.8"), ask=D("100"), risk_per_trade=D("0"),
        loss_at=forbidden,
    ))
    assert sl is sl_in
    assert tp == D("98.60")


@pytest.mark.parametrize(
    "buy,sl,bid,ask",
    [
        (True, D("100"), D("100"), D("100.2")),
        (True, D("100.1"), D("100.5"), D("100.7")),
        (False, D("100"), D("99.8"), D("100")),
        (False, D("99.9"), D("99.3"), D("99.5")),
    ],
)
def test_missing_tp_rejects_be_or_profitable_or_wrong_side_existing_sl(buy, sl, bid, ask):
    kwargs = buy_kwargs(sl=sl, tp=D("0"), bid=bid, ask=ask) if buy else sell_kwargs(
        sl=sl, tp=D("0"), bid=bid, ask=ask,
    )
    with pytest.raises(ValueError):
        plan_levels(**kwargs)


def test_existing_tp_missing_sl_preserves_tp_exact_and_searches_sl():
    tp_in = D("102.00")
    sl, tp = plan_levels(**buy_kwargs(tp=tp_in))
    assert sl == D("99.6")
    assert tp is tp_in

    tp_in = D("98.00")
    sl, tp = plan_levels(**sell_kwargs(tp=tp_in))
    assert sl == D("100.4")
    assert tp is tp_in


@pytest.mark.parametrize("buy", [True, False])
def test_both_existing_valid_levels_preserved_exact_without_loss_call(buy):
    def forbidden(_price):
        raise AssertionError("loss_at must not be called when both levels exist")

    if buy:
        kwargs = buy_kwargs(
            sl=D("98.5"), tp=D("103.5"), bid=D("100"), ask=D("100.2"),
            min_distance=D("0.2"), risk_per_trade=D("0"), loss_at=forbidden,
        )
    else:
        kwargs = sell_kwargs(
            sl=D("101.5"), tp=D("97.5"), bid=D("99.8"), ask=D("100"),
            min_distance=D("0.2"), risk_per_trade=D("0"), loss_at=forbidden,
        )
    sl_in, tp_in = kwargs["sl"], kwargs["tp"]
    sl, tp = plan_levels(**kwargs)
    assert sl is sl_in and tp is tp_in


@pytest.mark.parametrize(
    "buy,sl,tp,bid,ask",
    [
        # Entry-side wrong geometry (still on the executable-quote side).
        (True, D("100.1"), D("105"), D("101"), D("101.2")),
        (True, D("98"), D("99.8"), D("99.1"), D("99.3")),
        (False, D("99.9"), D("95"), D("98.3"), D("98.5")),
        (False, D("102"), D("100.3"), D("100.7"), D("100.9")),
    ],
)
def test_existing_levels_wrong_side_of_original_entry_rejected(buy, sl, tp, bid, ask):
    kwargs = buy_kwargs(sl=sl, tp=tp, bid=bid, ask=ask) if buy else sell_kwargs(
        sl=sl, tp=tp, bid=bid, ask=ask,
    )
    with pytest.raises(ValueError):
        plan_levels(**kwargs)


@pytest.mark.parametrize(
    "buy,sl,tp,bid,ask,min_distance",
    [
        # Market overrun: BUY SL at/above bid, BUY TP at/below bid.
        (True, D("99.5"), D("103"), D("99.5"), D("99.7"), D("0")),
        (True, D("98"), D("100"), D("100"), D("100.2"), D("0")),
        # Too close to executable quote.
        (True, D("99.7"), D("103"), D("99.9"), D("100.1"), D("0.3")),
        (True, D("98"), D("100.4"), D("100"), D("100.2"), D("0.5")),
        # SELL overrun / too close.
        (False, D("100.5"), D("97"), D("99.8"), D("100.5"), D("0")),
        (False, D("101"), D("100"), D("100"), D("100"), D("0")),
        (False, D("100.2"), D("97"), D("99.8"), D("100"), D("0.3")),
        (False, D("101"), D("99.7"), D("99.7"), D("100"), D("0.5")),
    ],
)
def test_existing_levels_overrun_or_too_close_to_market_rejected(
    buy, sl, tp, bid, ask, min_distance,
):
    kwargs = (buy_kwargs(sl=sl, tp=tp, bid=bid, ask=ask, min_distance=min_distance)
              if buy else sell_kwargs(sl=sl, tp=tp, bid=bid, ask=ask,
                                      min_distance=min_distance))
    with pytest.raises(ValueError):
        plan_levels(**kwargs)


def test_generated_tp_must_still_pass_quote_contract():
    # SELL stop search at ask=98.9 finds SL=100.5, but 2R target 99.0 is
    # already overrun by the executable ask (99.0 is not below 98.9).
    with pytest.raises(ValueError):
        plan_levels(**sell_kwargs(
            ask=D("98.9"), bid=D("98.7"), risk_per_trade=D("104"),
        ))


def test_no_valid_stop_when_risk_budget_below_even_nearest_grid_loss():
    with pytest.raises(ValueError):
        plan_levels(**buy_kwargs(risk_per_trade=D("10")))
    with pytest.raises(ValueError):
        plan_levels(**sell_kwargs(risk_per_trade=D("10")))


def test_no_grid_stop_when_min_distance_overruns_buy_side():
    with pytest.raises(ValueError):
        plan_levels(**buy_kwargs(min_distance=D("100.1")))


def test_loss_at_exception_is_fail_closed_value_error():
    def broken(_price):
        raise RuntimeError("broker unavailable")

    with pytest.raises(ValueError):
        plan_levels(**buy_kwargs(loss_at=broken))
    with pytest.raises(ValueError):
        plan_levels(**sell_kwargs(loss_at=broken))


@pytest.mark.parametrize(
    "bad_return",
    [D("0"), D("-1"), D("NaN"), D("Infinity"), 1, 1.0, "1"],
)
def test_loss_at_invalid_return_is_value_error(bad_return):
    loss_at = lambda _price: bad_return
    with pytest.raises(ValueError):
        plan_levels(**buy_kwargs(loss_at=loss_at))


@pytest.mark.parametrize(
    "field,bad",
    [
        ("entry", D("0")),
        ("entry", D("-100")),
        ("entry", D("NaN")),
        ("entry", D("Infinity")),
        ("bid", D("0")),
        ("bid", D("NaN")),
        ("ask", D("-1")),
        ("ask", D("Infinity")),
        ("step", D("0")),
        ("step", D("-0.1")),
        ("step", D("NaN")),
        ("min_distance", D("-0.1")),
        ("min_distance", D("Infinity")),
        ("risk_per_trade", D("0")),  # missing SL requires positive budget
        ("risk_per_trade", D("-1")),
        ("risk_per_trade", D("NaN")),
        ("sl", D("-0.1")),
        ("sl", D("NaN")),
        ("tp", D("-0.1")),
        ("tp", D("Infinity")),
    ],
)
def test_nonfinite_and_invalid_numeric_inputs_fail(field, bad):
    kwargs = buy_kwargs()
    kwargs[field] = bad
    with pytest.raises(ValueError):
        plan_levels(**kwargs)


@pytest.mark.parametrize(
    "kwargs_update",
    [
        {"buy": 1},
        {"buy": "yes"},
        {"bid": D("100.2"), "ask": D("100")},  # crossed quote
        {"entry": 100.0},
        {"step": "0.1"},
        {"loss_at": None},
    ],
)
def test_invalid_types_or_crossed_quote_fail(kwargs_update):
    kwargs = buy_kwargs()
    kwargs.update(kwargs_update)
    with pytest.raises(ValueError):
        plan_levels(**kwargs)


def test_existing_levels_must_be_aligned_to_broker_step():
    with pytest.raises(ValueError):
        plan_levels(**buy_kwargs(sl=D("99.25"), bid=D("100"), ask=D("100.2")))
    with pytest.raises(ValueError):
        plan_levels(**buy_kwargs(tp=D("102.05"), bid=D("100"), ask=D("100.2")))


def test_buy_binary_search_over_large_price_range_is_logarithmic():
    calls = []

    def loss_at(price):
        calls.append(price)
        return D("100000") - price  # linear actual loss, max 500 at 99500

    sl, tp = plan_levels(**buy_kwargs(
        entry=D("100000"), bid=D("100000"), ask=D("100000.5"),
        step=D("0.01"), risk_per_trade=D("1000"), loss_at=loss_at,
    ))
    assert sl == D("99500.00")
    assert tp == D("101000.00")
    assert len(calls) <= 40
    assert all(price % D("0.01") == 0 for price in calls)


def test_sell_exponential_bracketing_and_binary_search_are_bounded():
    calls = []

    def loss_at(price):
        calls.append(price)
        return price - D("100")  # max 10 at 110

    sl, tp = plan_levels(**sell_kwargs(
        ask=D("100"), bid=D("99.8"), step=D("0.01"),
        risk_per_trade=D("20"), loss_at=loss_at,
    ))
    assert sl == D("110.00")
    assert tp == D("80.00")
    assert len(calls) <= 40
    assert all(price % D("0.01") == 0 for price in calls)


def test_sell_unbounded_flat_loss_is_bounded_and_fails_closed():
    calls = []

    def flat_loss(price):
        calls.append(price)
        return D("1")

    with pytest.raises(ValueError):
        plan_levels(**sell_kwargs(
            risk_per_trade=D("1000000"), loss_at=flat_loss,
        ))
    assert 0 < len(calls) <= 70
