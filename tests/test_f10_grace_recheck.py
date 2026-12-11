"""F10 — grace expiry requires fresh broker evidence before any close.
Wing: code | Topic: manual-watchdog | Updated: 2026-11-21 14:30
"""
from datetime import UTC, datetime, timedelta

from forex_ai.execution.manual_grace import decide_manual_close

FIRST = datetime(2026, 11, 21, tzinfo=UTC)
RAW = {"ticket": 17, "symbol": "XAUUSDc", "type": 0, "volume": 0.01,
       "magic": 0, "sl": 0, "tp": 0, "comment": ""}


def decide(*, elapsed=0.1, fresh=None, owned=(), comments=()):
    return decide_manual_close(
        detected=RAW, fresh=RAW if fresh is None else fresh,
        first_seen_utc=FIRST, now_utc=FIRST + timedelta(seconds=elapsed),
        owned_tickets=set(owned), owned_comments=set(comments),
    )


def test_grace_does_not_close_early():
    assert decide(elapsed=0.099) == "GRACE"
    assert decide(elapsed=0.1) == "CLOSE_ELIGIBLE"


def test_owner_can_add_protection_during_grace():
    assert decide(fresh={**RAW, "sl": 3695, "tp": 3715}) == "PROTECTED"
    assert decide(fresh={**RAW, "sl": 3695}) == "CLOSE_ELIGIBLE"


def test_absence_or_changed_identity_never_closes():
    assert decide(fresh={}) == "UNVERIFIED"
    assert decide(fresh={**RAW, "ticket": 18}) == "UNVERIFIED"
    assert decide(fresh={**RAW, "symbol": "EURUSD"}) == "UNVERIFIED"
    assert decide(fresh={**RAW, "volume": 0.02}) == "UNVERIFIED"
    assert decide(fresh={**RAW, "magic": 260904}) == "UNVERIFIED"
    assert decide(fresh={**RAW, "comment": "new-owner"}) == "UNVERIFIED"
    assert decide(owned=(17,)) == "UNVERIFIED"


def test_unparseable_or_unknown_protection_fails_closed():
    assert decide(fresh={**RAW, "sl": "bad"}) == "UNVERIFIED"
    assert decide(fresh={**RAW, "tp": float("nan")}) == "UNVERIFIED"
    assert decide(fresh={**RAW, "magic": None}) == "UNVERIFIED"
