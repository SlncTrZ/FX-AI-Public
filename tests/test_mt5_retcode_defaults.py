"""Broker-inert checks for missing or partial MT5 constant maps."""

import pytest

from forex_ai.execution.controller import SendOutcome
from forex_ai.execution.mt5 import MT5RetcodeClassifier


@pytest.mark.parametrize(
    "constants",
    [
        {},
        {"TRADE_RETCODE_TIMEOUT": 10012},
        {"TRADE_RETCODE_TOO_MANY_REQUESTS": 10024},
        {"TRADE_RETCODE_TIMEOUT": 10012, "TRADE_RETCODE_TOO_MANY_REQUESTS": 10024},
    ],
)
@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (10012, SendOutcome(False, unknown=True, reason="MT5_RETCODE_10012")),
        (10024, SendOutcome(False, reason="MT5_TRANSIENT_REJECT_10024")),
        (10029, SendOutcome(False, reason="MT5_REJECT_10029")),
    ],
)
def test_server_codes_are_stable_with_partial_maps(constants, code, expected):
    assert MT5RetcodeClassifier(constants).classify({"retcode": code}) == expected


def test_explicit_constants_take_precedence_over_defaults():
    classifier = MT5RetcodeClassifier(
        {"TRADE_RETCODE_TIMEOUT": 70001, "TRADE_RETCODE_TOO_MANY_REQUESTS": 70002}
    )
    assert classifier.classify({"retcode": 70001}).unknown
    assert classifier.classify({"retcode": 70002}).reason == "MT5_TRANSIENT_REJECT_70002"
    for code in (10012, 10024):
        assert classifier.classify({"retcode": code}) == SendOutcome(False, reason=f"MT5_REJECT_{code}")
