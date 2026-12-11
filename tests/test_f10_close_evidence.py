"""F10 — ACK is not CLOSED; only attributed full exit evidence can prove it.
Wing: code | Topic: manual-watchdog | Updated: 2026-11-21 15:14
"""
from datetime import UTC, datetime

from forex_ai.execution.manual_close_evidence import assess_close_evidence

NOW = datetime(2026, 11, 21, 8, 0, tzinfo=UTC)
EXIT = {"ticket": 801, "order": 900, "position_id": 17, "symbol": "XAUUSDc",
        "volume": 0.01, "entry": 1, "time_msc": int(NOW.timestamp() * 1000)}


def check(*, positions=(), deals=(EXIT,), complete=True, order: int | None = 900, volume="0.01"):
    return assess_close_evidence(
        account_fingerprint="account-a", observed_account_fingerprint="account-a",
        ticket=17, symbol="XAUUSDc", volume=volume, close_order_ticket=order,
        positions=positions, deals=deals, history_complete=complete,
        claim_time_utc=NOW,
    )


def test_full_order_attributed_exit_with_position_absent_is_verified():
    assert check() == "CLOSED_VERIFIED"


def test_ack_or_absence_without_complete_exit_is_unknown():
    assert check(deals=()) == "UNVERIFIED"
    assert check(complete=False) == "UNVERIFIED"
    assert check(order=None) == "UNVERIFIED"
    assert check(positions=({"ticket": 17, "symbol": "XAUUSDc", "volume": 0.005},)) == "PARTIAL_OR_OPEN"


def test_partial_and_duplicate_deals_do_not_overstate_closure():
    half = {**EXIT, "volume": 0.005}
    assert check(deals=(half,)) == "UNVERIFIED"
    assert check(deals=(EXIT, EXIT)) == "UNVERIFIED"
    assert check(deals=(half, {**half, "ticket": 802})) == "CLOSED_VERIFIED"


def test_foreign_account_symbol_order_or_position_cannot_clear_quarantine():
    assert check(deals=({**EXIT, "symbol": "EURUSD"},)) == "UNVERIFIED"
    assert check(deals=({**EXIT, "order": 901},)) == "UNVERIFIED"
    assert check(deals=({**EXIT, "position_id": 18},)) == "UNVERIFIED"
    assert assess_close_evidence(
        account_fingerprint="account-a", observed_account_fingerprint="account-b",
        ticket=17, symbol="XAUUSDc", volume="0.01", close_order_ticket=900,
        positions=(), deals=(EXIT,), history_complete=True, claim_time_utc=NOW,
    ) == "UNVERIFIED"


def test_deal_time_and_volume_must_be_unambiguous():
    assert check(deals=({**EXIT, "time_msc": int(NOW.timestamp() * 1000) - 1},)) == "UNVERIFIED"
    assert check(deals=({**EXIT, "volume": float("nan")},)) == "UNVERIFIED"
    assert check(volume="nan") == "UNVERIFIED"
